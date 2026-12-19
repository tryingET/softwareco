#!/usr/bin/env python3
"""Trusted resolver and validator for the pinned UBS service generation (AK6924 / AK8189).

Runs under `python3 -I` with stdlib only. Resolves the state root from the
process UID's passwd entry (never `$HOME` or environment variables) and derives
generation paths purely from the validated 40-hex commit SHA.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import shlex
import stat
import sys

SCHEMA = "ubs-service-pin/v1"
HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
ALLOWED_KEYS = frozenset({
    "schema",
    "commit",
    "version",
    "ubs_sha256",
    "tree_sha256",
    "previous_commit",
    "evidence_ref",
    "promoted_at",
})
REQUIRED_KEYS = frozenset({
    "schema",
    "commit",
    "version",
    "ubs_sha256",
    "tree_sha256",
    "previous_commit",
    "evidence_ref",
    "promoted_at",
})


class PinError(RuntimeError):
    """Raised whenever the UBS service pin or generation fails fail-closed verification."""


@dataclass(frozen=True)
class ResolvedPin:
    commit: str
    version: str
    state_root: Path
    generation_dir: Path
    scanner: Path
    module_dir: Path
    ubs_sha256: str
    tree_sha256: str
    previous_commit: str | None
    evidence_ref: str
    promoted_at: str

    def as_dict(self) -> dict[str, object]:
        return {
            "schema": SCHEMA,
            "commit": self.commit,
            "version": self.version,
            "state_root": str(self.state_root),
            "generation_dir": str(self.generation_dir),
            "scanner": str(self.scanner),
            "module_dir": str(self.module_dir),
            "ubs_sha256": self.ubs_sha256,
            "tree_sha256": self.tree_sha256,
            "previous_commit": self.previous_commit,
            "evidence_ref": self.evidence_ref,
            "promoted_at": self.promoted_at,
        }


def default_state_root() -> Path:
    """Return the fixed per-UID state root without consulting $HOME or env vars."""
    pw_dir = pwd.getpwuid(os.getuid()).pw_dir
    if not pw_dir:
        raise PinError("cannot determine user home directory from passwd entry")
    return Path(pw_dir) / ".local" / "state" / "ubs-service"


def assert_no_symlinks(path: Path, *, kind: str) -> Path:
    """Require `path` and every ancestor to be free of symlinks and match `kind`."""
    if not path.is_absolute():
        raise PinError(f"path must be absolute: {path}")
    for ancestor in (path, *path.parents):
        try:
            st = ancestor.lstat()
        except OSError as exc:
            raise PinError(f"required {kind} missing or unreadable: {path}") from exc
        if stat.S_ISLNK(st.st_mode):
            raise PinError(f"symlink refused in trusted path: {ancestor}")
    real = os.path.realpath(path)
    if real != str(path):
        raise PinError(f"path canonical mismatch (expected {path}, realpath {real})")
    st = path.lstat()
    if kind == "file" and not stat.S_ISREG(st.st_mode):
        raise PinError(f"expected regular file: {path}")
    if kind == "dir" and not stat.S_ISDIR(st.st_mode):
        raise PinError(f"expected directory: {path}")
    return path


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1 << 16)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def compute_tree_sha256(gen_dir: Path) -> str:
    """Deterministic manifest SHA-256 over all regular files in an immutable generation."""
    assert_no_symlinks(gen_dir, kind="dir")
    entries: list[tuple[str, int, str]] = []
    for root, dirs, files in os.walk(gen_dir, followlinks=False):
        dirs.sort()
        files.sort()
        root_path = Path(root)
        for dname in dirs:
            if dname == "__pycache__" or dname == ".git":
                raise PinError(f"forbidden directory inside generation: {root_path / dname}")
            dpath = root_path / dname
            if stat.S_ISLNK(dpath.lstat().st_mode):
                raise PinError(f"symlink directory forbidden inside generation: {dpath}")
        for fname in files:
            if fname.endswith((".pyc", ".pyo")):
                raise PinError(f"forbidden bytecode inside generation: {root_path / fname}")
            fpath = root_path / fname
            st = fpath.lstat()
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                raise PinError(f"non-regular file forbidden inside generation: {fpath}")
            rel = fpath.relative_to(gen_dir).as_posix()
            is_exec = 1 if (st.st_mode & 0o111) else 0
            entries.append((rel, is_exec, sha256_file(fpath)))
    if not entries:
        raise PinError(f"empty generation directory: {gen_dir}")
    entries.sort(key=lambda item: item[0])
    manifest = hashlib.sha256()
    for rel, is_exec, digest in entries:
        manifest.update(f"{is_exec} {digest}  {rel}\n".encode("utf-8"))
    return manifest.hexdigest()


def validate_pin_document(
    doc: object,
    *,
    state_root: Path | None = None,
    verify_tree: bool = False,
) -> ResolvedPin:
    """Validate a pin dict against the fixed state root and live generation bytes."""
    if not isinstance(doc, dict):
        raise PinError("pin document must be a JSON object")
    keys = set(doc.keys())
    extra = keys - ALLOWED_KEYS
    missing = REQUIRED_KEYS - keys
    if extra:
        raise PinError(f"unexpected pin key(s): {sorted(extra)}")
    if missing:
        raise PinError(f"missing pin key(s): {sorted(missing)}")

    if doc["schema"] != SCHEMA:
        raise PinError(f"unsupported pin schema: {doc['schema']!r}")

    commit = doc["commit"]
    if not isinstance(commit, str) or not HEX40_RE.fullmatch(commit):
        raise PinError(f"invalid pin commit SHA: {commit!r}")

    previous_commit = doc["previous_commit"]
    if previous_commit is not None:
        if not isinstance(previous_commit, str) or not HEX40_RE.fullmatch(previous_commit):
            raise PinError(f"invalid previous_commit SHA: {previous_commit!r}")
        if previous_commit == commit:
            raise PinError("previous_commit must not equal commit")

    ubs_sha256 = doc["ubs_sha256"]
    if not isinstance(ubs_sha256, str) or not HEX64_RE.fullmatch(ubs_sha256):
        raise PinError(f"invalid ubs_sha256: {ubs_sha256!r}")

    tree_sha256 = doc["tree_sha256"]
    if not isinstance(tree_sha256, str) or not HEX64_RE.fullmatch(tree_sha256):
        raise PinError(f"invalid tree_sha256: {tree_sha256!r}")

    version = doc["version"]
    if not isinstance(version, str) or not version.strip():
        raise PinError(f"invalid version: {version!r}")

    evidence_ref = doc["evidence_ref"]
    if not isinstance(evidence_ref, str) or not evidence_ref.strip():
        raise PinError(f"invalid evidence_ref: {evidence_ref!r}")

    promoted_at = doc["promoted_at"]
    if not isinstance(promoted_at, str) or not promoted_at.strip():
        raise PinError(f"invalid promoted_at: {promoted_at!r}")

    root = default_state_root() if state_root is None else Path(state_root)
    assert_no_symlinks(root, kind="dir")
    generations_dir = root / "generations"
    assert_no_symlinks(generations_dir, kind="dir")
    gen_dir = generations_dir / commit
    assert_no_symlinks(gen_dir, kind="dir")
    scanner = gen_dir / "ubs"
    assert_no_symlinks(scanner, kind="file")
    if not os.access(scanner, os.X_OK):
        raise PinError(f"pinned scanner is not executable: {scanner}")
    module_dir = gen_dir / "modules"
    assert_no_symlinks(module_dir, kind="dir")

    actual_ubs = sha256_file(scanner)
    if actual_ubs != ubs_sha256:
        raise PinError(
            f"pinned scanner digest mismatch for {commit}: expected {ubs_sha256}, got {actual_ubs}"
        )
    if verify_tree:
        actual_tree = compute_tree_sha256(gen_dir)
        if actual_tree != tree_sha256:
            raise PinError(
                f"pinned generation tree mismatch for {commit}: expected {tree_sha256}, got {actual_tree}"
            )

    return ResolvedPin(
        commit=commit,
        version=version,
        state_root=root,
        generation_dir=gen_dir,
        scanner=scanner,
        module_dir=module_dir,
        ubs_sha256=ubs_sha256,
        tree_sha256=tree_sha256,
        previous_commit=previous_commit,
        evidence_ref=evidence_ref,
        promoted_at=promoted_at,
    )


def resolve_pin(*, state_root: Path | None = None, verify_tree: bool = False) -> ResolvedPin:
    """Read and validate `pin.json` from the fixed state root."""
    root = default_state_root() if state_root is None else Path(state_root)
    assert_no_symlinks(root, kind="dir")
    pin_path = root / "pin.json"
    assert_no_symlinks(pin_path, kind="file")
    try:
        raw = pin_path.read_text(encoding="utf-8")
        doc = json.loads(raw)
    except (OSError, ValueError) as exc:
        raise PinError(f"cannot read or parse {pin_path}: {exc}") from exc
    return validate_pin_document(doc, state_root=root, verify_tree=verify_tree)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Resolve and verify the pinned UBS service generation.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    res = sub.add_parser("resolve", help="Verify pin.json and print resolved generation metadata")
    res.add_argument("--lines", action="store_true", help="Emit scanner path on line 1 and module_dir on line 2")
    res.add_argument("--shell", action="store_true", help="Emit POSIX shell assignments")
    res.add_argument("--verify-tree", action="store_true", help="Also verify full tree_sha256 manifest")
    args = parser.parse_args(argv)
    try:
        resolved = resolve_pin(verify_tree=args.verify_tree)
    except PinError as exc:
        print(f"ubs-pin: REFUSED: {exc}", file=sys.stderr)
        return 2
    if args.lines:
        scanner_s = str(resolved.scanner)
        module_s = str(resolved.module_dir)
        if "\n" in scanner_s or "\n" in module_s:
            print("ubs-pin: REFUSED: newline in resolved path", file=sys.stderr)
            return 2
        print(scanner_s)
        print(module_s)
    elif args.shell:
        pairs = (
            ("UBS_PIN_SCANNER", str(resolved.scanner)),
            ("UBS_PIN_MODULE_DIR", str(resolved.module_dir)),
            ("UBS_PIN_COMMIT", resolved.commit),
            ("UBS_PIN_VERSION", resolved.version),
            ("UBS_PIN_SHA256", resolved.ubs_sha256),
            ("UBS_PIN_TREE_SHA256", resolved.tree_sha256),
        )
        for key, value in pairs:
            print(f"{key}={shlex.quote(value)}")
    else:
        print(json.dumps(resolved.as_dict(), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
