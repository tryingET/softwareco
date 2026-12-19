#!/usr/bin/env python3
"""Durable ledger, locking, and immutable generation storage for ubs-service (AK6924 / AK8189)."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import pwd
import shutil
import stat
import subprocess

from . import pin as pin_mod


class StoreError(RuntimeError):
    """Raised when generation storage, locking, or git archive fails."""


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc(stamp: str) -> datetime:
    return datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def fsync_dir(directory: Path) -> None:
    fd = os.open(str(directory), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def writer_lock(state_root: Path):
    state_root.mkdir(mode=0o755, parents=True, exist_ok=True)
    lock_path = state_root / "promote.lock"
    with lock_path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def ledger_path(state_root: Path) -> Path:
    return state_root / "ledger.jsonl"


def read_ledger(state_root: Path) -> list[dict[str, object]]:
    path = ledger_path(state_root)
    if not path.is_file():
        return []
    rows: list[dict[str, object]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def append_ledger(state_root: Path, record: dict[str, object]) -> dict[str, object]:
    state_root.mkdir(mode=0o755, parents=True, exist_ok=True)
    path = ledger_path(state_root)
    row = dict(record)
    row.setdefault("at", utc_now())
    encoded = (json.dumps(row, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        os.write(fd, encoded)
        os.fsync(fd)
    finally:
        os.close(fd)
    fsync_dir(state_root)
    return row


def denylisted_sets(entries: list[dict[str, object]]) -> tuple[set[str], set[str]]:
    commits: set[str] = set()
    trees: set[str] = set()
    for row in entries:
        if row.get("event") == "rollback":
            if isinstance(row.get("denylisted_commit"), str):
                commits.add(str(row["denylisted_commit"]))
            if isinstance(row.get("denylisted_tree_sha256"), str):
                trees.add(str(row["denylisted_tree_sha256"]))
    return commits, trees


def first_seen_map(entries: list[dict[str, object]]) -> dict[str, datetime]:
    seen: dict[str, datetime] = {}
    for row in entries:
        tree = row.get("git_tree_oid")
        at = row.get("at")
        if isinstance(tree, str) and isinstance(at, str) and tree not in seen:
            try:
                seen[tree] = parse_utc(at)
            except ValueError:
                pass
    return seen


def _doorbell_binary() -> Path | None:
    pw_dir = pwd.getpwuid(os.getuid()).pw_dir
    candidates = [
        Path(pw_dir) / ".local" / "bin" / "nodecode-doorbell",
        Path("/usr/local/bin/nodecode-doorbell"),
        Path("/usr/bin/nodecode-doorbell"),
    ]
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


def notify_doorbell(entries: list[dict[str, object]], state_root: Path, alert_key: str, title: str, body: str) -> None:
    if os.environ.get("UBS_PROMOTE_DOORBELL", "1") == "0":
        return
    for row in reversed(entries):
        if row.get("event") == "alert":
            if row.get("alert_key") == alert_key:
                return
            break
    append_ledger(state_root, {"event": "alert", "alert_key": alert_key, "title": title, "body": body})
    bell = _doorbell_binary()
    if bell is None:
        return
    try:
        subprocess.run(
            [str(bell), "event", "--title", title, "--body", body],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
    except OSError:
        pass


def git_out(repo_dir: Path, *args: str) -> str:
    proc = subprocess.run(
        ["/usr/bin/git", "--no-lazy-fetch", "-C", str(repo_dir), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise StoreError(f"git {' '.join(args)} failed in {repo_dir}: {proc.stderr.strip()}")
    return proc.stdout.strip()


def _chmod_readonly(root_dir: Path) -> None:
    for root, dirs, files in os.walk(root_dir, topdown=False):
        for fname in files:
            fpath = os.path.join(root, fname)
            st = os.lstat(fpath).st_mode
            if stat.S_ISREG(st):
                os.chmod(fpath, st & ~0o222)
        for dname in dirs:
            dpath = os.path.join(root, dname)
            st = os.lstat(dpath).st_mode
            if stat.S_ISDIR(st):
                os.chmod(dpath, st & ~0o222)
    st = os.lstat(root_dir).st_mode
    os.chmod(root_dir, st & ~0o222)


def _remove_staging(path: Path) -> None:
    if not path.exists():
        return
    for root, dirs, files in os.walk(path, topdown=True):
        os.chmod(root, 0o700)
        for fname in files:
            fpath = os.path.join(root, fname)
            if not os.path.islink(fpath):
                os.chmod(fpath, 0o600)
    shutil.rmtree(path, ignore_errors=True)


def materialize_generation(repo_dir: Path, ref: str, state_root: Path) -> dict[str, str]:
    """Export an immutable, read-only `git archive` generation on the same filesystem."""
    commit = git_out(repo_dir, "rev-parse", "--verify", f"{ref}^{{commit}}")
    if not pin_mod.HEX40_RE.fullmatch(commit):
        raise StoreError(f"resolved commit is not 40-hex: {commit!r}")
    generations = state_root / "generations"
    generations.mkdir(mode=0o755, parents=True, exist_ok=True)
    pin_mod.assert_no_symlinks(state_root, kind="dir")
    pin_mod.assert_no_symlinks(generations, kind="dir")

    final_dir = generations / commit
    stage_dir = generations / f".stage-{commit[:12]}-{os.getpid()}"
    _remove_staging(stage_dir)
    stage_dir.mkdir(mode=0o755)
    try:
        arch = subprocess.Popen(
            ["/usr/bin/git", "--no-lazy-fetch", "-C", str(repo_dir), "archive", "--format=tar", commit],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        untar = subprocess.Popen(
            ["/usr/bin/tar", "-xf", "-", "-C", str(stage_dir)],
            stdin=arch.stdout,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert arch.stdout is not None
        arch.stdout.close()
        _, untar_err = untar.communicate(timeout=120)
        _, arch_err = arch.communicate(timeout=120)
        if arch.returncode != 0 or untar.returncode != 0:
            raise StoreError(
                f"git archive/tar failed: {arch_err.decode('utf-8', 'replace')} {untar_err.decode('utf-8', 'replace')}"
            )

        ubs_path = stage_dir / "ubs"
        if not ubs_path.is_file() or not (stage_dir / "modules").is_dir():
            raise StoreError(f"archived commit {commit} lacks ubs or modules/")
        if not os.access(ubs_path, os.X_OK):
            os.chmod(ubs_path, 0o755)

        version_file = stage_dir / "VERSION"
        version = version_file.read_text(encoding="utf-8").strip() if version_file.is_file() else commit[:12]
        ubs_sha256 = pin_mod.sha256_file(ubs_path)
        tree_sha256 = pin_mod.compute_tree_sha256(stage_dir)
        _chmod_readonly(stage_dir)

        if final_dir.exists():
            pin_mod.assert_no_symlinks(final_dir, kind="dir")
            existing_tree = pin_mod.compute_tree_sha256(final_dir)
            if existing_tree != tree_sha256:
                raise StoreError(
                    f"existing generation {final_dir} tree_sha256 {existing_tree} != archived {tree_sha256}"
                )
            _remove_staging(stage_dir)
        else:
            os.replace(stage_dir, final_dir)
            fsync_dir(generations)
    except Exception:
        _remove_staging(stage_dir)
        raise

    return {
        "commit": commit,
        "version": version,
        "generation_dir": str(final_dir),
        "ubs_sha256": ubs_sha256,
        "tree_sha256": tree_sha256,
    }


def write_pin_atomic(doc: dict[str, object], state_root: Path) -> pin_mod.ResolvedPin:
    """Validate via the hook's own validator, then durably atomic-replace `pin.json`."""
    resolved = pin_mod.validate_pin_document(doc, state_root=state_root, verify_tree=True)
    tmp_path = state_root / f".pin.json.tmp.{os.getpid()}"
    payload = (json.dumps(doc, indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o444)
    try:
        os.write(fd, payload)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(tmp_path, 0o444)
    os.replace(tmp_path, state_root / "pin.json")
    fsync_dir(state_root)
    return resolved
