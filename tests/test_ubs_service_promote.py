"""Feature: declarative UBS service pin and automated promotion engine (AK6924 / AK8189)."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

OWNER = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(OWNER / "local"))

from ubs_service import gates as gates_mod  # noqa: E402
from ubs_service import pin as pin_mod  # noqa: E402
from ubs_service import promote as promote_mod  # noqa: E402
from ubs_service import store as store_mod  # noqa: E402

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


class UbsErgonomicsAndShimTests(unittest.TestCase):
    """Steady-state ergonomics: finding diff, bounded GC, >30d staleness heartbeat, and ubs-pin-shim."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="ubs-ergo-test-"))
        self.addCleanup(_writable_rmtree, self.tmp)
        self.state = self.tmp / "state"
        self.scratch = self.tmp / "scratch"
        self.repo = self.tmp / "ubs-repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-q", "-b", "main")
        _git(self.repo, "config", "user.name", "ubs test")
        _git(self.repo, "config", "user.email", "ubs@example.invalid")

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

    def _run_capture(self, *args: str, doorbell: str = "0") -> tuple[int, str, str]:
        old = os.environ.get("UBS_PROMOTE_DOORBELL")
        os.environ["UBS_PROMOTE_DOORBELL"] = doorbell
        out, err = io.StringIO(), io.StringIO()
        try:
            with redirect_stdout(out), redirect_stderr(err):
                rc = promote_mod.main(["--state-root", str(self.state), "--repo", str(self.repo), *args])
            return rc, out.getvalue(), err.getvalue()
        finally:
            if old is None:
                os.environ.pop("UBS_PROMOTE_DOORBELL", None)
            else:
                os.environ["UBS_PROMOTE_DOORBELL"] = old

    def test_diff_prints_added_and_dropped_findings_and_approve_command(self) -> None:
        now = datetime.now(timezone.utc)
        fmt = lambda dt: dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        c1 = self._commit_ubs("5.5.200", "# d1\n", date=fmt(now - timedelta(days=6)))
        c2 = self._commit_ubs("5.5.201", "# d2\n", date=fmt(now - timedelta(days=2)))
        rc, _, err = self._run_capture("bootstrap", c1)
        self.assertEqual(rc, 0, err)
        g2 = promote_mod.materialize_generation(self.repo, c2, self.state)

        reports_dir = self.state / "reports"
        reports_dir.mkdir(parents=True, exist_ok=True)
        report_path = reports_dir / f"canary-{c2[:12]}-{c1[:12]}.json"
        report_doc = {
            "verdict": "pass",
            "executed_pairs": 2,
            "scans": [
                {
                    "repo": "/home/tryinget/ai-society/softwareco",
                    "lang": "python",
                    "files": 12,
                    "refusals": [],
                    "criticals_added": 2,
                    "added_examples": [
                        ["scripts/new.py", "py.security.eval", 18],
                        ["local/app.py", "py.security.exec", 42],
                    ],
                    "criticals_dropped": 1,
                    "dropped_examples": [
                        ["scripts/old.py", "py.security.shell", 7],
                    ],
                },
            ],
        }
        report_bytes = (json.dumps(report_doc, indent=2) + "\n").encode("utf-8")
        report_path.write_bytes(report_bytes)
        ev = hashlib.sha256(b"diff-test-evidence").hexdigest()
        promote_mod.append_ledger(self.state, {
            "event": "qualify",
            "verdict": "PASS_WITH_FINDING_DIFF",
            "reason": "criticals_dropped=1,criticals_added=2",
            "commit": c2,
            "version": g2["version"],
            "ubs_sha256": g2["ubs_sha256"],
            "tree_sha256": g2["tree_sha256"],
            "incumbent_commit": c1,
            "incumbent_tree_sha256": pin_mod.resolve_pin(state_root=self.state).tree_sha256,
            "policy_hash": "0123456789abcdef",
            "evidence_sha256": ev,
            "gate1": {"ok": True, "cases": []},
            "gate2": {"ok": True, "steps": []},
            "gate3": {
                "ok": True,
                "canary": {
                    "skipped": False,
                    "verdict": "pass",
                    "executed_pairs": 2,
                    "criticals_added": 2,
                    "criticals_dropped": 1,
                    "report_path": str(report_path),
                    "report_sha256": hashlib.sha256(report_bytes).hexdigest(),
                },
            },
        })

        # Short commit prefix resolves cleanly and shows added, dropped, and exact approve command.
        rc, out, err = self._run_capture("diff", c2[:12])
        self.assertEqual(rc, 0, err)
        self.assertIn("scripts/new.py:18 py.security.eval", out)
        self.assertIn("local/app.py:42 py.security.exec", out)
        self.assertIn("scripts/old.py:7 py.security.shell", out)
        self.assertIn(f"ubs-promote approve {c2} --evidence {ev}", out)

        # After approval, diff no longer suggests approving the now-active generation.
        rc_app, _, err_app = self._run_capture("approve", c2, "--evidence", ev)
        self.assertEqual(rc_app, 0, err_app)
        rc2, out2, err2 = self._run_capture("diff", c2)
        self.assertEqual(rc2, 0, err2)
        self.assertNotIn(f"ubs-promote approve {c2} --evidence {ev}", out2)
        self.assertIn("not eligible", out2)

        # Unknown commit refuses cleanly with exit 2.
        rc_bad, _, _ = self._run_capture("diff", "deadbeefcafe")
        self.assertEqual(rc_bad, 2)

    def test_gc_preserves_active_previous_recent_and_cleans_expired_readonly_archives(self) -> None:
        base = datetime.now(timezone.utc) - timedelta(days=20)
        commits = [
            self._commit_ubs(f"5.5.{300 + i}", f"# g{i}\n",
                             date=(base + timedelta(days=i)).strftime("%Y-%m-%dT%H:%M:%SZ"))
            for i in range(8)
        ]
        self.assertEqual(self._run_capture("bootstrap", commits[0])[0], 0)
        # Auto-promote commits[1..6] -> triggers automatic safe post-promote GC once >5 promoted exist.
        for idx in range(1, 7):
            rc, _, err = self._run_capture(
                "qualify", commits[idx], "--auto-promote", "--skip-canary", "--scratch-root", str(self.scratch)
            )
            self.assertEqual(rc, 0, err)

        live = pin_mod.resolve_pin(state_root=self.state, verify_tree=True)
        self.assertEqual(live.commit, commits[6])
        self.assertEqual(live.previous_commit, commits[5])
        gens = self.state / "generations"
        # Active + previous + 5 most recent promoted (commits[2..6]) kept; commits[0..1] auto-GC'd.
        for kept in commits[2:7]:
            self.assertTrue((gens / kept).is_dir(), f"expected kept generation {kept}")
            self.assertEqual(os.stat(gens / kept / "ubs").st_mode & 0o222, 0)
        for expired in commits[:2]:
            self.assertFalse((gens / expired).exists(), f"expected expired generation {expired} removed")

        entries = promote_mod.read_ledger(self.state)
        self.assertTrue(any(r.get("event") == "gc" and r.get("mode") == "auto" for r in entries))

        # Materialize an unreferenced read-only archive (commits[7]), a pending approvable
        # candidate (protected while incumbent == commits[6]), and a stray symlink (skipped).
        extra = promote_mod.materialize_generation(self.repo, commits[7], self.state)
        self.assertEqual(os.stat(Path(extra["generation_dir"])).st_mode & 0o222, 0)
        pending_commit = self._commit_ubs(
            "5.5.399", "# pending\n", date=(base + timedelta(days=9)).strftime("%Y-%m-%dT%H:%M:%SZ")
        )
        pending_gen = promote_mod.materialize_generation(self.repo, pending_commit, self.state)
        promote_mod.append_ledger(self.state, {
            "event": "qualify", "verdict": "PASS_WITH_FINDING_DIFF", "reason": "criticals_added=1",
            "commit": pending_commit, "version": pending_gen["version"],
            "ubs_sha256": pending_gen["ubs_sha256"], "tree_sha256": pending_gen["tree_sha256"],
            "incumbent_commit": commits[6], "incumbent_tree_sha256": live.tree_sha256,
            "policy_hash": "fedcba9876543210", "evidence_sha256": "1" * 64,
        })
        outside_dir = self.tmp / "outside-target"
        outside_dir.mkdir()
        (outside_dir / "keep.txt").write_text("safe", encoding="utf-8")
        stray_link = gens / ("f" * 40)
        stray_link.symlink_to(outside_dir)

        # Dry-run leaves everything untouched and writes no new manual gc event.
        rc_dry, out_dry, err_dry = self._run_capture("gc", "--dry-run", "--json")
        self.assertEqual(rc_dry, 0, err_dry)
        dry_doc = json.loads(out_dry)
        self.assertIn(commits[7], dry_doc["removed"])
        self.assertNotIn(pending_commit, dry_doc["removed"])
        self.assertIn("f" * 40, dry_doc["skipped"])
        self.assertTrue((gens / commits[7]).is_dir())

        # Real manual gc chmods +w ONLY the expired unreferenced archive, deletes it, and logs gc event.
        rc_gc, out_gc, err_gc = self._run_capture("gc", "--json")
        self.assertEqual(rc_gc, 0, err_gc)
        gc_doc = json.loads(out_gc)
        self.assertIn(commits[7], gc_doc["removed"])
        self.assertFalse((gens / commits[7]).exists())
        self.assertTrue((gens / pending_commit).is_dir(), "pending approvable generation must be kept")
        self.assertTrue((outside_dir / "keep.txt").is_file(), "symlink target must never be touched")
        stray_link.unlink()
        for kept in commits[2:7]:
            self.assertTrue((gens / kept).is_dir())
            self.assertEqual(os.stat(gens / kept).st_mode & 0o222, 0)
        entries_after = promote_mod.read_ledger(self.state)
        manual_gcs = [r for r in entries_after if r.get("event") == "gc" and r.get("mode") == "manual"]
        self.assertEqual(len(manual_gcs), 1)
        self.assertIn(commits[7], manual_gcs[0]["removed"])

        # Even if active+previous are older than 5 other history entries (e.g. via pin swap),
        # gc never deletes active or previous_commit.
        promote_mod.materialize_generation(self.repo, commits[0], self.state)
        promote_mod.materialize_generation(self.repo, commits[1], self.state)
        pin_doc = {
            "schema": pin_mod.SCHEMA,
            "commit": commits[1],
            "version": "5.5.301",
            "ubs_sha256": pin_mod.sha256_file(gens / commits[1] / "ubs"),
            "tree_sha256": pin_mod.compute_tree_sha256(gens / commits[1]),
            "previous_commit": commits[0],
            "evidence_ref": "test:older-active-prev",
            "promoted_at": store_mod.utc_now(),
        }
        promote_mod.write_pin_atomic(pin_doc, self.state)
        rc_gc2, _, err_gc2 = self._run_capture("gc", "--keep", "1", "--json")
        self.assertEqual(rc_gc2, 0, err_gc2)
        self.assertTrue((gens / commits[1]).is_dir())
        self.assertTrue((gens / commits[0]).is_dir())

    def test_staleness_status_and_weekly_deduplicated_heartbeat(self) -> None:
        now = datetime.now(timezone.utc)
        fmt = lambda dt: dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        c_old = self._commit_ubs("5.5.400", "# old\n", date=fmt(now - timedelta(days=40)))
        c_bad = self._commit_ubs(
            "5.5.401", "# bad251\n", date=fmt(now - timedelta(days=2)),
            stub=STUB_UBS.replace('os.environ.get("STUB_UBS_MODE", "good")', '"break_251"'),
        )
        self.assertEqual(self._run_capture("bootstrap", c_old)[0], 0)

        # Status reports >30-day staleness in both JSON and text output.
        rc_s, out_s, err_s = self._run_capture("status", "--json")
        self.assertEqual(rc_s, 0, err_s)
        status_doc = json.loads(out_s)
        self.assertTrue(status_doc["staleness"]["stale"])
        self.assertGreater(status_doc["staleness"]["lag_days"], 30.0)
        rc_txt, out_txt, _ = self._run_capture("status")
        self.assertEqual(rc_txt, 0)
        self.assertIn("STALE", out_txt)

        # Fake doorbell script records every notification invocation.
        bell_log = self.tmp / "doorbell.log"
        fake_bell = self.tmp / "nodecode-doorbell"
        fake_bell.write_text(
            "#!/usr/bin/env sh\nprintf '%s\\n' \"$*\" >> " + repr(str(bell_log)) + "\n",
            encoding="utf-8",
        )
        fake_bell.chmod(0o755)

        with patch.object(store_mod, "_doorbell_binary", return_value=fake_bell):
            # Day 0: qualify fails sentinels -> emits 1 staleness heartbeat naming commit + sentinel.
            rc1, _, _ = self._run_capture(
                "qualify", "--skip-canary", "--soak-hours", "0", "--scratch-root", str(self.scratch),
                doorbell="1",
            )
            self.assertEqual(rc1, 1)
            lines1 = bell_log.read_text(encoding="utf-8").splitlines()
            stale_lines1 = [ln for ln in lines1 if "UBS pin stale" in ln]
            self.assertEqual(len(stale_lines1), 1, lines1)
            self.assertIn(c_bad[:12], stale_lines1[0])
            self.assertIn("issue-251-python-argparse-dunder-doc", stale_lines1[0])

            # Same week (cached regression): staleness alert is deduplicated (no 2nd heartbeat).
            rc2, _, _ = self._run_capture(
                "qualify", "--skip-canary", "--soak-hours", "0", "--scratch-root", str(self.scratch),
                doorbell="1",
            )
            self.assertEqual(rc2, 1)
            lines2 = bell_log.read_text(encoding="utf-8").splitlines()
            stale_lines2 = [ln for ln in lines2 if "UBS pin stale" in ln]
            self.assertEqual(len(stale_lines2), 1, lines2)

            # Backdate the recorded staleness alert by 8 days -> next qualify emits a 2nd weekly alert.
            ledger_file = store_mod.ledger_path(self.state)
            aged_rows = []
            eight_days_ago = fmt(now - timedelta(days=8))
            for row in promote_mod.read_ledger(self.state):
                if row.get("event") == "alert" and str(row.get("alert_key", "")).startswith("staleness:"):
                    row = dict(row, at=eight_days_ago)
                aged_rows.append(json.dumps(row, sort_keys=True, separators=(",", ":")))
            ledger_file.write_text("\n".join(aged_rows) + "\n", encoding="utf-8")

            rc3, _, _ = self._run_capture(
                "qualify", "--skip-canary", "--soak-hours", "0", "--scratch-root", str(self.scratch),
                doorbell="1",
            )
            self.assertEqual(rc3, 1)
            lines3 = bell_log.read_text(encoding="utf-8").splitlines()
            stale_lines3 = [ln for ln in lines3 if "UBS pin stale" in ln]
            self.assertEqual(len(stale_lines3), 2, lines3)

            # Non-stale pin (lag <= 30d) reports stale=False and emits zero staleness alerts.
            fresh_state = self.tmp / "fresh-state"
            c_recent = self._commit_ubs("5.5.402", "# recent\n", date=fmt(now - timedelta(days=10)))
            self._commit_ubs(
                "5.5.403", "# recent-bad\n", date=fmt(now - timedelta(days=2)),
                stub=STUB_UBS.replace('os.environ.get("STUB_UBS_MODE", "good")', '"break_251"'),
            )
            old_state = self.state
            self.state = fresh_state
            try:
                self.assertEqual(self._run_capture("bootstrap", c_recent)[0], 0)
                rc_fs, out_fs, _ = self._run_capture("status", "--json")
                self.assertEqual(rc_fs, 0)
                self.assertFalse(json.loads(out_fs)["staleness"]["stale"])
                self._run_capture(
                    "qualify", "--skip-canary", "--soak-hours", "0", "--scratch-root", str(self.scratch),
                    doorbell="1",
                )
            finally:
                self.state = old_state
            lines4 = bell_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len([ln for ln in lines4 if "UBS pin stale" in ln]), 2, lines4)

    def test_ubs_pin_shim_resolves_via_symlink_and_fails_closed(self) -> None:
        shim_src = OWNER / "scripts" / "ubs-pin-shim"
        self.assertTrue(shim_src.is_file(), f"missing shim script: {shim_src}")
        fake_repo = self.tmp / "fake-softwareco"
        (fake_repo / "scripts").mkdir(parents=True)
        (fake_repo / "local" / "ubs_service").mkdir(parents=True)
        shim_copy = fake_repo / "scripts" / "ubs-pin-shim"
        shutil.copy2(shim_src, shim_copy)
        shim_copy.chmod(0o755)

        gen_dir = self.tmp / "gen"
        mod_dir = gen_dir / "modules"
        mod_dir.mkdir(parents=True)
        scanner = gen_dir / "ubs"
        scanner.write_text(
            "#!/usr/bin/env sh\nprintf 'PINNED:'\nprintf ' [%s]' \"$@\"\nprintf '\\n'\nexit 7\n",
            encoding="utf-8",
        )
        scanner.chmod(0o755)

        pin_py = fake_repo / "local" / "ubs_service" / "pin.py"
        pin_py.write_text(
            "import sys\n"
            "assert sys.flags.isolated == 1, 'must run python3 -I'\n"
            "assert sys.argv[1:] == ['resolve', '--lines'], sys.argv\n"
            f"print({str(scanner)!r})\n"
            f"print({str(mod_dir)!r})\n",
            encoding="utf-8",
        )

        # Decoy ubs earlier on PATH must never be executed.
        decoy_dir = self.tmp / "decoy-bin"
        decoy_dir.mkdir()
        (decoy_dir / "ubs").write_text("#!/usr/bin/env sh\necho DECOY\nexit 0\n", encoding="utf-8")
        (decoy_dir / "ubs").chmod(0o755)

        link_dir = self.tmp / "user-bin"
        link_dir.mkdir()
        link_ubs = link_dir / "ubs"
        link_ubs.symlink_to(shim_copy)

        env = {"PATH": f"{decoy_dir}:/usr/bin:/bin"}
        res = subprocess.run([str(link_ubs), "--version", "arg with space"], env=env, capture_output=True, text=True)
        self.assertEqual(res.returncode, 7, res.stdout + res.stderr)
        self.assertIn(f"[--module-dir={mod_dir}] [--version] [arg with space]", res.stdout)
        self.assertNotIn("DECOY", res.stdout)

        # Fail closed when resolver fails (exit 2).
        pin_py.write_text("import sys\nsys.exit(2)\n", encoding="utf-8")
        r_fail = subprocess.run([str(link_ubs), "--version"], env=env, capture_output=True, text=True)
        self.assertEqual(r_fail.returncode, 2, r_fail.stdout + r_fail.stderr)
        self.assertNotIn("DECOY", r_fail.stdout)

        # Fail closed when module directory is missing.
        pin_py.write_text(f"print({str(scanner)!r})\nprint({str(self.tmp / 'no-modules')!r})\n", encoding="utf-8")
        r_nomod = subprocess.run([str(link_ubs), "--version"], env=env, capture_output=True, text=True)
        self.assertEqual(r_nomod.returncode, 2, r_nomod.stdout + r_nomod.stderr)

        # Fail closed when resolver emits unexpected extra output.
        pin_py.write_text(f"print({str(scanner)!r})\nprint({str(mod_dir)!r})\nprint('extra')\n", encoding="utf-8")
        r_extra = subprocess.run([str(link_ubs), "--version"], env=env, capture_output=True, text=True)
        self.assertEqual(r_extra.returncode, 2, r_extra.stdout + r_extra.stderr)

        # Fail closed when pin.py is missing.
        pin_py.unlink()
        r_missing = subprocess.run([str(link_ubs), "--version"], env=env, capture_output=True, text=True)
        self.assertEqual(r_missing.returncode, 2, r_missing.stdout + r_missing.stderr)


if __name__ == "__main__":
    unittest.main()
