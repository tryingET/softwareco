#!/usr/bin/env python3
"""Install the qualified AK7597 / AK8189 chain in ONE allowed repository's Git metadata."""
from pathlib import Path
import argparse
import hashlib
import importlib.util
import json
import os
import shlex
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
OWNER = HERE.parents[1]
PROTOCOL = "softwareco-offline-index-v1"
PIN_PROTOCOL = "ubs-service-pin/v1"
GIT_BIN = "/usr/bin/git"
UNSHARE_BIN = "/usr/bin/unshare"
PYTHON_BIN = "/usr/bin/python3"
ROOT_CONTRACTS = {
    ".githooks/pre-commit": "84032adb16acd572fce7ad9055b03d2768113d671767fb1bf78e8f1188b0eee4",
    "local/githooks/pre-commit": "c6a3c78596dcb57baea465b6e9af0882a69e7dcc558853c9c65b3e7478a04ecd",
}


def git(root, *args, input=None):
    # Installer must target the named repository even when called inside a hook.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.check_output([GIT_BIN, "--no-lazy-fetch", "-C", str(root), *args], env=env, input=input)


def sha(path):
    path = Path(path)
    if path.is_symlink() or any(p.is_symlink() for p in path.parents) or not path.is_file():
        raise RuntimeError(f"required regular source missing or symlinked: {path}")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_pin_module(pin_path):
    spec = importlib.util.spec_from_file_location("_ubs_service_pin_install", str(pin_path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load trusted pin module: {pin_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def index_file(root, rel):
    entries = [entry for entry in git(root, "ls-files", "--stage", "-z", "--", rel).split(b"\0") if entry]
    if len(entries) != 1:
        raise RuntimeError(f"native entry must be one executable stage-0 blob: {rel}")
    header, path = entries[0].split(b"\t", 1)
    mode, oid, stage = header.split()
    if mode != b"100755" or stage != b"0" or path != os.fsencode(rel):
        raise RuntimeError(f"native entry must be executable and stage-0 in index: {rel}")
    if git(root, "cat-file", "-t", os.fsdecode(oid)).strip() != b"blob":
        raise RuntimeError(f"native entry object must actually be a blob: {rel}")
    # Type/size probes alone can accept a truncated loose object. Read all bytes
    # and require successful Git completion before hashing or installing it.
    content = git(root, "cat-file", "blob", os.fsdecode(oid))
    if not content:
        raise RuntimeError(f"native entry must be nonempty: {rel}")
    if git(root, "hash-object", "--no-filters", "--stdin", input=content).strip() != oid:
        raise RuntimeError(f"native blob content does not match its indexed object identity: {rel}")
    return content


def atomic(path, data, executable=False):
    path = Path(path)
    if path.is_symlink():
        raise RuntimeError(f"refusing generated metadata symlink: {path}")
    if path.exists() and path.read_bytes() == data and (not executable or os.access(path, os.X_OK)):
        return
    fd, temporary = tempfile.mkstemp(prefix=".install-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.chmod(temporary, 0o755 if executable else 0o600)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def install(args):
    # AK8189 D3: derive allowed workspace scope strictly from this qualified shared source
    # (`OWNER`), never from install-time `$HOME` (a fake HOME with symlinks cannot widen scope).
    if OWNER.is_symlink() or any(p.is_symlink() for p in OWNER.parents):
        raise RuntimeError(f"refusing symlinked shared source root: {OWNER}")
    root = Path(git(args.repo, "rev-parse", "--show-toplevel").decode().strip()).resolve()
    common = Path(git(root, "rev-parse", "--path-format=absolute", "--git-common-dir").decode().strip()).resolve()
    allowed_repos = [OWNER, *(OWNER / "owned" / name for name in
                              ("dep-viz", "dep-diet", "dep-surgeon", "dep-redteam"))]
    allowed_commons = []
    for candidate in allowed_repos:
        git_meta = candidate / ".git"
        if not git_meta.exists() or candidate.is_symlink() or git_meta.is_symlink():
            continue
        allowed_commons.append(git_meta.resolve())
    if common not in allowed_commons:
        raise RuntimeError("target is outside exact AK7597 root/four-repository adoption scope")
    if args.mode == "softwareco" and common != (OWNER / ".git").resolve():
        raise RuntimeError("Softwareco native mode is root-only")

    runner = HERE / "offline_commit.py"
    pin_module_path = OWNER / "local/ubs_service/pin.py"
    ubs = OWNER / "scripts/ubs-staged.sh"
    hashes = {str(path): sha(path) for path in (Path(__file__).resolve(), runner, pin_module_path, ubs)}
    if not os.access(ubs, os.X_OK):
        raise RuntimeError("real UBS staged wrapper unavailable")

    # Verify the live declarative UBS service pin before installing (AK6924 / AK8189).
    pin_mod = load_pin_module(pin_module_path)
    resolved_pin = pin_mod.resolve_pin()

    # Refuse before changing any config if this host cannot enforce offline use.
    subprocess.run([UNSHARE_BIN, "--user", "--map-current-user", "--net", "--", PYTHON_BIN,
                    "-c", "import socket; assert all(n == 'lo' for _, n in socket.if_nameindex())"], check=True)
    git(root, "merge-base", "HEAD", args.base_ref)
    smoke_sha = hashlib.sha256(index_file(root, "scripts/ci/smoke.sh")).hexdigest()
    native_hook_sha = hashlib.sha256(index_file(root, ".githooks/pre-commit")).hexdigest()
    if args.mode == "native-v1" and (smoke_sha != args.native_sha256 or native_hook_sha != args.native_hook_sha256):
        raise RuntimeError("native SHA arguments must match independently qualified indexed smoke AND pre-commit")
    if args.mode == "softwareco":
        for rel, expected in ROOT_CONTRACTS.items():
            if hashlib.sha256(index_file(root, rel)).hexdigest() != expected:
                raise RuntimeError(f"unrecognized Softwareco native contract: {rel}")
    destination = common / "softwareco-offline-hooks-v1"
    if destination.is_symlink():
        raise RuntimeError("refusing symlinked managed hook directory")
    existing = subprocess.run([GIT_BIN, "-C", str(root), "config", "--get", "core.hooksPath"],
                              capture_output=True, text=True,
                              env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")})
    if existing.returncode not in (0, 1):
        raise RuntimeError("cannot inspect existing hooks configuration")
    prior = existing.stdout.strip()
    if prior not in ("", ".githooks", ".git/ubs-chain-hooks", str(destination)):
        raise RuntimeError(f"unrecognized prior hooksPath; preserve and seek owner disposition: {prior}")
    worktree_config = subprocess.run([GIT_BIN, "-C", str(root), "config", "--bool", "--get", "extensions.worktreeConfig"],
                                     capture_output=True, text=True,
                                     env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")})
    worktrees = []
    for block in git(root, "worktree", "list", "--porcelain", "-z").decode().split("\0\0"):
        fields = [field for field in block.split("\0") if field]
        if (fields and fields[0].startswith("worktree ") and not any(f.startswith("prunable") for f in fields)
                and Path(fields[0][9:]).is_dir()):
            worktrees.append(Path(fields[0][9:]))
    if worktree_config.stdout.strip() == "true":
        for worktree in worktrees:
            override = subprocess.run([GIT_BIN, "-C", str(worktree), "config", "--worktree", "--get", "core.hooksPath"],
                                      capture_output=True, text=True,
                                      env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")})
            if override.returncode not in (0, 1) or (override.returncode == 0 and override.stdout.strip() != str(destination)):
                raise RuntimeError(f"conflicting worktree hooks override; owner disposition required: {worktree}")
    prior_dir = common / "ubs-chain-hooks" if prior == ".git/ubs-chain-hooks" else root / (prior or str(common / "hooks"))
    if prior != str(destination) and prior_dir.is_dir():
        extras = [p.name for p in prior_dir.iterdir()
                  if not p.name.endswith(".sample") and p.name not in ("pre-commit", "pre-push")]
        if extras:
            raise RuntimeError(f"additional hooks require owner integration: {extras}")
    if not prior and ((prior_dir / "pre-commit").exists() or (prior_dir / "pre-commit").is_symlink()):
        raise RuntimeError("unknown default pre-commit obligation; owner integration required")
    if prior == ".git/ubs-chain-hooks" and (prior_dir / "pre-commit").exists():
        canonical = common.parent
        original_ubs = OWNER / "scripts/ubs-staged.sh"
        old = (f'#!/usr/bin/env sh\nset -eu\n"{original_ubs}" || exit $?\n'
               f'if [ -x "{canonical}/.githooks/pre-commit" ]; then\n'
               f'  exec "{canonical}/.githooks/pre-commit"\nfi\nexit 0\n')
        if (prior_dir / "pre-commit").read_text() != old:
            raise RuntimeError("unrecognized legacy pre-commit obligations; owner integration required")
    prepush = root / ".githooks/pre-push"
    preserve_push = prepush.is_file() and os.access(prepush, os.X_OK)
    prior_push = prior_dir / "pre-push"
    if (prior_push.exists() or prior_push.is_symlink()) and not preserve_push:
        raise RuntimeError("existing pre-push obligation has no executable worktree-native counterpart")
    if prior != str(destination) and prior_push.exists() and prior_push.resolve() != prepush.resolve():
        canonical_push = common.parent / ".githooks/pre-push"
        if not (prior == ".git/ubs-chain-hooks" and prior_push.is_symlink()
                and prior_push.resolve() == canonical_push.resolve()
                and prior_push.read_bytes() == prepush.read_bytes()):
            raise RuntimeError("non-native existing pre-push requires owner integration")

    # AK8189 D3 + AK6924: no mutable scanner path or digest in per-repo config.json.
    # offline_commit.py resolves the pinned generation once from trusted pin.py.
    metadata = {
        "protocol": PROTOCOL, "pin_protocol": PIN_PROTOCOL, "common_dir": str(common),
        "base_ref": args.base_ref, "native_mode": args.mode,
        "native_sha256": smoke_sha, "native_hook_sha256": native_hook_sha,
        "ubs_staged": str(ubs), "source_hashes": hashes,
        "root_contracts": ROOT_CONTRACTS if args.mode == "softwareco" else {},
        "preserve_pre_push": preserve_push,
    }
    destination.mkdir(mode=0o700, exist_ok=True)
    config = destination / "config.json"
    # -I: PYTHON* variables and the runner's directory cannot inject modules (AK7597 D1).
    hook = ("#!/bin/sh\nset -eu\nexec " + shlex.quote(PYTHON_BIN) + " -I " +
            shlex.quote(str(runner)) + " " + shlex.quote(str(config)) + "\n")
    atomic(config, (json.dumps(metadata, indent=2, sort_keys=True) + "\n").encode())
    atomic(destination / "pre-commit", hook.encode(), True)
    if preserve_push:
        push = (f'#!/bin/sh\nset -eu\nroot="$({GIT_BIN} rev-parse --show-toplevel)"\n'
                'test -x "$root/.githooks/pre-push" || exit 2\n'
                'exec "$root/.githooks/pre-push" "$@"\n')
        atomic(destination / "pre-push", push.encode(), True)
    elif (destination / "pre-push").exists():
        raise RuntimeError("prior installed pre-push obligation cannot be removed implicitly")
    git(root, "config", "--local", "core.hooksPath", str(destination))
    try:
        expected = destination / "pre-commit"
        for worktree in worktrees:
            discovered = git(worktree, "rev-parse", "--path-format=absolute", "--git-path", "hooks/pre-commit")
            if Path(os.fsdecode(discovered.strip())) != expected:
                raise RuntimeError(f"Git hook discovery did not activate qualified chain: {worktree}")
        for admin in sorted(p for p in (common / "worktrees").glob("*") if (p / "commondir").is_file()):
            discovered = subprocess.check_output(
                [GIT_BIN, "--no-lazy-fetch", f"--git-dir={admin}", "rev-parse", "--path-format=absolute",
                 "--git-path", "hooks/pre-commit"],
                env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")})
            if Path(os.fsdecode(discovered.strip())) != expected:
                raise RuntimeError(f"Git hook discovery did not activate qualified chain: {admin}")
    except Exception:
        if prior:
            git(root, "config", "--local", "core.hooksPath", prior)
        else:
            git(root, "config", "--local", "--unset", "core.hooksPath")
        raise
    print(json.dumps({"protocol": PROTOCOL, "pin_protocol": PIN_PROTOCOL, "hooks_path": str(destination),
                      "config_sha256": sha(config), "source_hashes": hashes,
                      "live_pin_commit": resolved_pin.commit, "live_pin_ubs_sha256": resolved_pin.ubs_sha256,
                      "native_sha256": smoke_sha, "native_hook_sha256": native_hook_sha,
                      "worktree": str(root)}, indent=2, sort_keys=True))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Install qualified offline commit hooks in one allowed repo.")
    parser.add_argument("--repo", required=True)
    parser.add_argument("--mode", choices=("native-v1", "softwareco"), required=True)
    parser.add_argument("--native-sha256")
    parser.add_argument("--native-hook-sha256")
    parser.add_argument("--base-ref", default="refs/heads/main")
    try:
        install(parser.parse_args())
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"offline-install: REFUSED: {exc}", file=sys.stderr)
        sys.exit(2)
