"""Feature: declarative UBS service pin and automated promotion engine (AK6924 / AK8189)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

OWNER = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(OWNER / "local"))

from ubs_service import gates as gates_mod  # noqa: E402
from ubs_service import pin as pin_mod  # noqa: E402
from ubs_service import promote as promote_mod  # noqa: E402

REAL_UBS_REPO = OWNER / "contrib" / "ultimate_bug_scanner"
STUB_UBS = """#!/usr/bin/env bash
set -eu
exec python3 - "$@" <<'PY'
import json, os, subprocess, sys
args = sys.argv[1:]
target = args[-1] if args else ""
mode = os.environ.get("STUB_UBS_MODE", "good")
if "--staged" in args:
    files = subprocess.check_output(
        ["git", "diff", "--cached", "--name-only", "--diff-filter=ACMR"], text=True
    ).splitlines()
    if files == ["notes.md"]:
        if "--format=json" in args:
            print(json.dumps({"result": "no-supported-languages"}))
        sys.exit(3)
    for rel in files:
        if rel.endswith(".py") and "eval(" in open(rel, encoding="utf-8").read():
            sys.exit(1)
    sys.exit(0)
if target.endswith(".md"):
    print(json.dumps({"result": "no-supported-languages"}))
    sys.exit(3)
if target.endswith(".py") and os.path.isfile(target):
    text = open(target, encoding="utf-8").read()
    if "eval(" in text:
        print(json.dumps({"status": "ok", "failed_modules": [], "findings": [
            {"severity": "critical", "suppressed": False, "file": target, "rule_id": "py.eval", "line": 2}
        ]}))
        sys.exit(1)
    if mode == "break_251" and "__doc__" in text:
        print(json.dumps({"status": "partial", "failed_modules": ["python"], "findings": []}))
        sys.exit(2)
    print(json.dumps({"status": "ok", "failed_modules": [], "findings": []}))
    sys.exit(0)
if target.endswith(".mjs") and os.path.isfile(target):
    if mode == "break_7525":
        print(json.dumps({"status": "partial", "failed_modules": ["js"], "findings": []}))
        sys.exit(2)
    print(json.dumps({"status": "ok", "failed_modules": [], "findings": [
        {"severity": "critical", "suppressed": False, "file": target, "rule_id": "js.taint.command", "line": 3}
    ]}))
    sys.exit(1)
print(json.dumps({"status": "ok", "failed_modules": [], "findings": []}))
sys.exit(0)
PY
"""


def _writable_rmtree(path: Path) -> None:
    if not path.exists():
        return
    for root, dirs, files in os.walk(path, topdown=True):
        os.chmod(root, 0o700)
        for fname in files:
            fpath = os.path.join(root, fname)
            if not os.path.islink(fpath):
                os.chmod(fpath, 0o600)
    shutil.rmtree(path, ignore_errors=True)


def _git(repo: Path, *args: str, env: dict[str, str] | None = None) -> str:
    base = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    base.update(GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")
    if env:
        base.update(env)
    return subprocess.check_output(["/usr/bin/git", "-C", str(repo), *args], env=base, text=True).strip()


class UbsPinValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="ubs-pin-test-"))
        self.addCleanup(_writable_rmtree, self.tmp)
        self.state = self.tmp / "state"
        self.commit = "a" * 40
        self.gen = self.state / "generations" / self.commit
        (self.gen / "modules").mkdir(parents=True)
        (self.gen / "ubs").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (self.gen / "ubs").chmod(0o755)
        self.ubs_sha = pin_mod.sha256_file(self.gen / "ubs")
        self.tree_sha = pin_mod.compute_tree_sha256(self.gen)
        self.doc = {
            "schema": pin_mod.SCHEMA,
            "commit": self.commit,
            "version": "5.5.test",
            "ubs_sha256": self.ubs_sha,
            "tree_sha256": self.tree_sha,
            "previous_commit": None,
            "evidence_ref": "test",
            "promoted_at": "2026-12-19T00:00:00Z",
        }

    def test_valid_minimal_pin_resolves_derived_paths(self) -> None:
        resolved = pin_mod.validate_pin_document(self.doc, state_root=self.state, verify_tree=True)
        self.assertEqual(resolved.scanner, self.gen / "ubs")
        self.assertEqual(resolved.module_dir, self.gen / "modules")

    def test_redundant_scanner_or_module_dir_keys_are_refused(self) -> None:
        for bad_key in ("scanner", "module_dir", "previous"):
            doc = dict(self.doc)
            doc[bad_key] = "/tmp/evil"
            with self.subTest(bad_key=bad_key), self.assertRaises(pin_mod.PinError):
                pin_mod.validate_pin_document(doc, state_root=self.state)

    def test_one_byte_scanner_tamper_is_refused(self) -> None:
        (self.gen / "ubs").write_text("#!/bin/sh\nexit 0\n#x\n", encoding="utf-8")
        with self.assertRaises(pin_mod.PinError):
            pin_mod.validate_pin_document(self.doc, state_root=self.state)

    def test_symlink_in_generation_or_pin_is_refused(self) -> None:
        link_state = self.tmp / "link-state"
        link_state.symlink_to(self.state)
        with self.assertRaises(pin_mod.PinError):
            pin_mod.validate_pin_document(self.doc, state_root=link_state)

    def test_default_state_root_ignores_fake_home(self) -> None:
        old_home = os.environ.get("HOME")
        try:
            os.environ["HOME"] = str(self.tmp / "fake-home")
            root = pin_mod.default_state_root()
            self.assertNotIn("fake-home", str(root))
        finally:
            if old_home is not None:
                os.environ["HOME"] = old_home


class UbsPromoteWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="ubs-promote-test-"))
        self.addCleanup(_writable_rmtree, self.tmp)
        self.state = self.tmp / "state"
        self.scratch = self.tmp / "scratch"
        self.repo = self.tmp / "ubs-repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-q", "-b", "main")
        _git(self.repo, "config", "user.name", "ubs test")
        _git(self.repo, "config", "user.email", "ubs@example.invalid")
        now = datetime.now(timezone.utc)
        fmt = lambda dt: dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        self.c1 = self._commit_ubs("5.5.100", "# gen1\n", date=fmt(now - timedelta(days=10)))
        self.c2 = self._commit_ubs("5.5.101", "# gen2\n", date=fmt(now - timedelta(days=5)))
        self.c3 = self._commit_ubs("5.5.102", "# gen3\n", date=fmt(now - timedelta(minutes=15)))

    def _commit_ubs(self, version: str, marker: str, *, date: str, stub: str = STUB_UBS) -> str:
        (self.repo / "VERSION").write_text(version + "\n", encoding="utf-8")
        (self.repo / "ubs").write_text(stub.replace("\nPY\n", f"\n{marker}PY\n"), encoding="utf-8")
        (self.repo / "ubs").chmod(0o755)
        (self.repo / "modules").mkdir(exist_ok=True)
        (self.repo / "modules" / "ubs-python.sh").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        (self.repo / "modules" / "ubs-python.sh").chmod(0o755)
        (self.repo / "scripts").mkdir(exist_ok=True)
        (self.repo / "scripts" / "verify_checksums.sh").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        (self.repo / "scripts" / "verify_checksums.sh").chmod(0o755)
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-qm", f"release {version}",
             env={"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date})
        return _git(self.repo, "rev-parse", "HEAD")

    def _run_promote(self, *args: str, env_extra: dict[str, str] | None = None) -> int:
        old = {k: os.environ.get(k) for k in ("UBS_PROMOTE_DOORBELL", "STUB_UBS_MODE")}
        os.environ["UBS_PROMOTE_DOORBELL"] = "0"
        if env_extra:
            os.environ.update(env_extra)
        try:
            return promote_mod.main(["--state-root", str(self.state), "--repo", str(self.repo), *args])
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_bootstrap_auto_promote_rollback_denylist_and_double_rollback_refusal(self) -> None:
        # 1. Bootstrap c1 -> immutable chmod a-w generation without .git
        self.assertEqual(self._run_promote("bootstrap", self.c1), 0)
        p1 = pin_mod.resolve_pin(state_root=self.state, verify_tree=True)
        self.assertEqual(p1.commit, self.c1)
        self.assertFalse((p1.generation_dir / ".git").exists())
        self.assertEqual(os.stat(p1.scanner).st_mode & 0o222, 0)

        # 2. Auto-promote c2 (skip canary for fast unit test; sentinels + smoke run real)
        self.assertEqual(
            self._run_promote("qualify", self.c2, "--auto-promote", "--skip-canary",
                              "--scratch-root", str(self.scratch)),
            0,
        )
        p2 = pin_mod.resolve_pin(state_root=self.state, verify_tree=True)
        self.assertEqual(p2.commit, self.c2)
        self.assertEqual(p2.previous_commit, self.c1)

        # 3. Rollback restores c1 and durably denylists c2
        self.assertEqual(self._run_promote("rollback", "--reason", "bad regression"), 0)
        p_back = pin_mod.resolve_pin(state_root=self.state, verify_tree=True)
        self.assertEqual(p_back.commit, self.c1)
        entries = promote_mod.read_ledger(self.state)
        deny_commits, _ = promote_mod.denylisted_sets(entries)
        self.assertIn(self.c2, deny_commits)

        # 4. Qualifying c2 again is refused/skipped as DENYLISTED (no zombie re-promotion)
        self.assertEqual(
            self._run_promote("qualify", self.c2, "--auto-promote", "--skip-canary",
                              "--scratch-root", str(self.scratch)),
            0,
        )
        self.assertEqual(pin_mod.resolve_pin(state_root=self.state).commit, self.c1)

        # 5. Double rollback with no previous_commit refuses cleanly
        self.assertEqual(self._run_promote("rollback"), 2)

    def test_starvation_free_soak_selects_older_first_parent_when_tip_is_fresh(self) -> None:
        entries = promote_mod.read_ledger(self.state)
        chosen, label = promote_mod.select_candidate(
            self.repo, entries, ref=None, soak_hours=24.0, state_root=self.state
        )
        # c3 is brand new (<24h), c2 is 9 days old -> c2 must be selected, never starved!
        self.assertEqual(chosen, self.c2, label)

    def test_broken_sentinel_holds_live_pin_untouched(self) -> None:
        self.assertEqual(self._run_promote("bootstrap", self.c1), 0)
        c_bad = self._commit_ubs(
            "5.5.103", "# bad251\n", date="2026-12-05T00:00:00Z",
            stub=STUB_UBS.replace('os.environ.get("STUB_UBS_MODE", "good")', '"break_251"'),
        )
        rc = self._run_promote("qualify", c_bad, "--auto-promote", "--skip-canary",
                               "--scratch-root", str(self.scratch))
        self.assertEqual(rc, 1)
        self.assertEqual(pin_mod.resolve_pin(state_root=self.state).commit, self.c1)

    def test_tomorrow_morning_upstream_advance_leaves_live_pin_intact(self) -> None:
        self.assertEqual(self._run_promote("bootstrap", self.c1), 0)
        before = pin_mod.resolve_pin(state_root=self.state, verify_tree=True)
        # Simulate tomorrow morning's contrib-integrate advancing repo main without promotion.
        self._commit_ubs("5.5.999", "# tomorrow upstream push\n", date="2026-12-20T04:40:00Z")
        after = pin_mod.resolve_pin(state_root=self.state, verify_tree=True)
        self.assertEqual(before.commit, after.commit)
        self.assertEqual(before.ubs_sha256, after.ubs_sha256)
        self.assertEqual(before.tree_sha256, after.tree_sha256)

    def test_approve_rejects_stale_incumbent_and_bad_evidence(self) -> None:
        self.assertEqual(self._run_promote("bootstrap", self.c1), 0)
        self.assertEqual(
            self._run_promote("qualify", self.c2, "--skip-canary", "--scratch-root", str(self.scratch)),
            0,
        )
        entries = promote_mod.read_ledger(self.state)
        qual = next(r for r in reversed(entries) if r.get("event") == "qualify")
        ev = str(qual["evidence_sha256"])
        # Wrong evidence hash refused
        self.assertEqual(self._run_promote("approve", self.c2, "--evidence", "0" * 64), 2)
        # Valid evidence succeeds
        self.assertEqual(self._run_promote("approve", self.c2, "--evidence", ev), 0)
        self.assertEqual(pin_mod.resolve_pin(state_root=self.state).commit, self.c2)
        # Re-approving with now-stale incumbent refused
        self.assertEqual(self._run_promote("approve", self.c2, "--evidence", ev), 2)


@unittest.skipUnless(REAL_UBS_REPO.is_dir(), "real ultimate_bug_scanner repo not present")
class RealUbsSentinelRegressionTests(unittest.TestCase):
    def test_real_d8b262ed_passes_all_sentinels_and_71bb56db_is_held_by_224_251_7525(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="ubs-real-sentinel-"))
        self.addCleanup(_writable_rmtree, tmp)
        state = tmp / "state"
        scratch = tmp / "scratch"
        scratch.mkdir()
        legacy = promote_mod.materialize_generation(REAL_UBS_REPO, "d8b262ed0f6466edb1f679b66546d2a12d11b210", state)
        g1_legacy = gates_mod.run_sentinels(Path(legacy["generation_dir"]), legacy["ubs_sha256"], scratch_root=scratch)
        self.assertTrue(g1_legacy["ok"], g1_legacy)

        main_gen = promote_mod.materialize_generation(REAL_UBS_REPO, "71bb56db994496afa67e180d7702d28ae3ac0afa", state)
        g1_main = gates_mod.run_sentinels(Path(main_gen["generation_dir"]), main_gen["ubs_sha256"], scratch_root=scratch)
        self.assertFalse(g1_main["ok"], "71bb56db should fail open blockers #224 / #251 / AK7525")
        failed = {c["name"] for c in g1_main["cases"] if not c["ok"]}
        self.assertIn("issue-224-python-generator-predicate-clean", failed)
        self.assertIn("issue-251-python-argparse-dunder-doc", failed)
        self.assertIn("ak7525-js-nested-finalizers-taint", failed)


class AK8189HardeningTests(unittest.TestCase):
    """AK8189 D3 regressions: no $HOME scope trust, no per-repo scanner override,
    pinned pin.py + scanner digest, scrubbed UBS_* env, pinned absolute binaries."""

    def setUp(self) -> None:
        from tests import test_offline_hooks as oh  # noqa: PLC0415

        self.oh = oh
        self.fx = oh.OfflineHookFeature("runTest")
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)

    def test_real_installer_refuses_fake_home_repo(self) -> None:
        fx = self.fx
        result = subprocess.run(
            [sys.executable, str(self.oh.INSTALLER), "--repo", str(fx.repo), "--mode", "native-v1",
             "--native-sha256", self.oh.sha(fx.repo / "scripts/ci/smoke.sh"),
             "--native-hook-sha256", self.oh.sha(fx.repo / ".githooks/pre-commit")],
            env=fx.env, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("outside exact AK7597", result.stderr)

    def test_config_json_scanner_override_and_missing_pin_protocol_refused(self) -> None:
        fx = self.fx
        fx.install()
        config = fx.common / "softwareco-offline-hooks-v1/config.json"
        orig = json.loads(config.read_text())
        self.assertNotIn("scanner", orig)
        self.assertNotIn("scanner_sha256", orig)
        config.write_text(json.dumps(dict(orig, scanner="/bin/true", scanner_sha256="0" * 64)))
        r1 = fx.hook()
        self.assertEqual(r1.returncode, 2, r1.stdout + r1.stderr)
        self.assertIn("per-repo scanner override", r1.stderr)
        stale = dict(orig)
        stale.pop("pin_protocol")
        config.write_text(json.dumps(stale))
        r2 = fx.hook()
        self.assertEqual(r2.returncode, 2, r2.stdout + r2.stderr)
        self.assertIn("stale installed hook config", r2.stderr)

    def test_pin_module_drift_and_pinned_scanner_tamper_refused(self) -> None:
        fx = self.fx
        fx.install()
        fx.pin_py.write_text(fx.pin_py.read_text(encoding="utf-8") + "\n# drift\n", encoding="utf-8")
        r1 = fx.hook()
        self.assertEqual(r1.returncode, 2, r1.stdout + r1.stderr)
        self.assertIn("qualified hook source drift", r1.stderr)
        fx._stage_isolated_shared_sources()
        fx.install()
        fx.scanner.write_text(fx.scanner.read_text(encoding="utf-8") + "\n# tamper\n", encoding="utf-8")
        r2 = fx.hook()
        self.assertEqual(r2.returncode, 2, r2.stdout + r2.stderr)
        self.assertIn("pinned scanner digest mismatch", r2.stderr)

    def test_caller_ubs_env_cannot_bypass_real_scanner(self) -> None:
        fx = self.fx
        fx.stage("app.py", "def risky(x):\n return eval(x)\n")
        fx.use_real_scanner()
        refused = fx.hook(UBS_BIN="/bin/true", UBS_ALLOW_NO_SCAN="1", UBS_ENABLE_AUTO_UPDATE="1")
        self.assertNotEqual(refused.returncode, 0, refused.stdout[-2000:] + refused.stderr[-2000:])
        self.assertNotIn("native", fx.events())

    def test_caller_path_fake_git_sh_unshare_are_never_invoked(self) -> None:
        fx = self.fx
        fx.stage("app.py", "print('clean')\n")
        fx.install()
        hostile = fx.work / "hostile-tools"
        hostile.mkdir()
        marker = fx.work / "hostile-tool-ran"
        for name in ("git", "sh", "unshare", "python3"):
            fake = hostile / name
            fake.write_text(f"#!/bin/sh\ntouch {marker}\nexit 99\n", encoding="utf-8")
            fake.chmod(0o755)
        hook_bin = fx.common / "softwareco-offline-hooks-v1/pre-commit"
        res = subprocess.run(
            [str(hook_bin)], cwd=fx.repo,
            env={**fx.env, "PATH": f"{hostile}:{os.environ['PATH']}"},
            capture_output=True, text=True,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertFalse(marker.exists(), "a hostile binary from caller PATH ran")
        self.assertEqual(fx.events(), ["ubs", "native"])


if __name__ == "__main__":
    unittest.main()
