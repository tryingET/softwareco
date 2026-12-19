#!/usr/bin/env python3
"""Qualification gates for the UBS service promotion engine (AK6924 / AK8189)."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

from . import pin as pin_mod

REQUIRED_TOOLS = ("bash", "jq", "rg", "python3", "shellcheck", "git", "unshare")
DEFAULT_SENTINELS = Path(__file__).resolve().parent / "sentinels" / "manifest.json"
SAFE_PATH = "/usr/bin:/bin"


def _clean_scan_env(empty_home: Path, tmpdir: Path) -> dict[str, str]:
    empty_home.mkdir(parents=True, exist_ok=True)
    tmpdir.mkdir(parents=True, exist_ok=True)
    return {
        "PATH": SAFE_PATH,
        "HOME": str(empty_home),
        "TMPDIR": str(tmpdir),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "UBS_NO_CACHE": "1",
        "UBS_NO_AUTO_UPDATE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    }


def preflight_tools() -> dict[str, object]:
    """Gate 0: verify mandatory runtime tools before running qualification."""
    found: dict[str, str] = {}
    missing: list[str] = []
    for tool in REQUIRED_TOOLS:
        resolved = shutil.which(tool, path=SAFE_PATH) or shutil.which(tool)
        if resolved:
            found[tool] = resolved
        else:
            missing.append(tool)
    return {"ok": not missing, "missing": missing, "tools": found}


def run_sentinels(
    gen_dir: Path,
    expected_ubs_sha256: str,
    *,
    manifest_path: Path = DEFAULT_SENTINELS,
    scratch_root: Path | None = None,
    timeout: int = 120,
) -> dict[str, object]:
    """Gate 1: run regression sentinels on the exact immutable read-only generation."""
    scanner = gen_dir / "ubs"
    module_dir = gen_dir / "modules"
    actual_before = pin_mod.sha256_file(scanner)
    if actual_before != expected_ubs_sha256:
        return {
            "ok": False,
            "error": f"scanner digest drift before sentinels ({actual_before} != {expected_ubs_sha256})",
            "scanner_sha256": actual_before,
            "cases": [],
        }

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("schema") != "ubs-service-sentinels/v1":
        return {"ok": False, "error": "unsupported sentinel manifest schema", "scanner_sha256": actual_before, "cases": []}

    results: list[dict[str, object]] = []
    all_ok = True
    with tempfile.TemporaryDirectory(prefix="ubs-sentinels-", dir=str(scratch_root) if scratch_root else None) as work:
        work_path = Path(work)
        env = _clean_scan_env(work_path / "home", work_path / "tmp")
        for case in manifest.get("cases", []):
            name = str(case["name"])
            case_dir = work_path / name
            case_dir.mkdir(parents=True, exist_ok=True)
            target = case_dir / str(case["filename"])
            target.write_text(str(case["content"]), encoding="utf-8")

            cmd = [str(scanner), f"--module-dir={module_dir}", "--ci", "--no-cargo", "--format=json"]
            if case.get("lang"):
                cmd.append(f"--only={case['lang']}")
            cmd.append(str(target))
            try:
                proc = subprocess.run(cmd, cwd=case_dir, env=env, capture_output=True, text=True, timeout=timeout)
            except subprocess.TimeoutExpired:
                all_ok = False
                results.append({"name": name, "ok": False, "reason": f"timeout after {timeout}s"})
                continue

            rc = proc.returncode
            parsed: dict[str, object] | None = None
            try:
                parsed = json.loads(proc.stdout) if proc.stdout.strip() else None
            except ValueError:
                parsed = None

            reasons: list[str] = []
            if rc != int(case["expected_exit"]):
                reasons.append(f"exit {rc} != expected {case['expected_exit']}")
            if case.get("no_supported_languages"):
                if not (isinstance(parsed, dict) and parsed.get("result") == "no-supported-languages"):
                    reasons.append("missing JSON result=no-supported-languages")
            else:
                if not isinstance(parsed, dict):
                    reasons.append("stdout is not valid JSON")
                else:
                    if case.get("expected_status") and parsed.get("status") != case["expected_status"]:
                        reasons.append(f"status {parsed.get('status')!r} != {case['expected_status']!r}")
                    if parsed.get("failed_modules"):
                        reasons.append(f"failed_modules={parsed.get('failed_modules')!r}")
                    min_crit = int(case.get("min_critical", 0))
                    if min_crit > 0:
                        crit = sum(
                            1
                            for f in parsed.get("findings", [])
                            if isinstance(f, dict) and f.get("severity") == "critical" and not f.get("suppressed")
                        )
                        if crit < min_crit:
                            reasons.append(f"criticals {crit} < min_critical {min_crit}")

            case_ok = not reasons
            if not case_ok:
                all_ok = False
            results.append({
                "name": name,
                "ok": case_ok,
                "exit": rc,
                "status": parsed.get("status") if isinstance(parsed, dict) else None,
                "reasons": reasons,
            })

    actual_after = pin_mod.sha256_file(scanner)
    if actual_after != expected_ubs_sha256:
        all_ok = False
    return {
        "ok": all_ok,
        "scanner_sha256": actual_after,
        "cases": results,
    }


def _copy_tree_writable(src: Path, dst: Path) -> None:
    shutil.copytree(src, dst, symlinks=False)
    for root, dirs, files in os.walk(dst):
        os.chmod(root, 0o700)
        for fname in files:
            fpath = Path(root) / fname
            st = fpath.stat().st_mode
            os.chmod(fpath, (st | 0o200) & 0o755)


def run_integrity_and_suite(
    gen_dir: Path,
    expected_tree_sha256: str,
    *,
    full_suite: bool = False,
    scratch_root: Path | None = None,
    timeout: int = 1200,
) -> dict[str, object]:
    """Gate 2: verify checksums/lint/docs on a verified copy, plus optional full test-suite/run_all.sh."""
    actual_tree = pin_mod.compute_tree_sha256(gen_dir)
    if actual_tree != expected_tree_sha256:
        return {"ok": False, "error": f"tree_sha256 mismatch ({actual_tree} != {expected_tree_sha256})", "steps": []}

    steps: list[dict[str, object]] = []
    with tempfile.TemporaryDirectory(prefix="ubs-g2-", dir=str(scratch_root) if scratch_root else None) as work:
        work_path = Path(work)
        tree = work_path / "tree"
        _copy_tree_writable(gen_dir, tree)
        if pin_mod.compute_tree_sha256(tree) != expected_tree_sha256:
            return {"ok": False, "error": "copied gate-2 tree hash mismatch", "steps": []}

        env = _clean_scan_env(work_path / "home", work_path / "t")
        checks: list[tuple[str, list[str]]] = []
        if (tree / "scripts" / "verify_checksums.sh").is_file():
            checks.append(("verify_checksums", ["bash", "./scripts/verify_checksums.sh"]))
        if (tree / "scripts" / "verify_sha256sums.sh").is_file():
            checks.append(("verify_sha256sums", ["bash", "./scripts/verify_sha256sums.sh"]))
        shell_targets = ["ubs"]
        shell_targets.extend(sorted(str(p.relative_to(tree)) for p in (tree / "modules").glob("ubs-*.sh")))
        if (tree / "modules" / "lib" / "ubs-common.sh").is_file():
            shell_targets.append("modules/lib/ubs-common.sh")
        shell_targets.extend(sorted(str(p.relative_to(tree)) for p in (tree / "scripts").glob("*.sh")))
        checks.append(("shellcheck", ["shellcheck", *shell_targets]))
        if (tree / "scripts" / "check_docs_claims.py").is_file():
            checks.append(("check_docs_claims", ["python3", "scripts/check_docs_claims.py"]))

        for label, cmd in checks:
            try:
                proc = subprocess.run(cmd, cwd=tree, env=env, capture_output=True, text=True, timeout=180)
            except subprocess.TimeoutExpired:
                steps.append({"step": label, "ok": False, "exit": 124, "tail": "timeout"})
                return {"ok": False, "steps": steps, "tree_sha256": actual_tree}
            ok = proc.returncode == 0
            tail = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()[-400:]
            steps.append({"step": label, "ok": ok, "exit": proc.returncode, "tail": tail if not ok else ""})
            if not ok:
                return {"ok": False, "steps": steps, "tree_sha256": actual_tree}

        if full_suite and (tree / "test-suite" / "run_all.sh").is_file():
            suite_env = dict(env, UBS_TEST_HYGIENE="strict")
            try:
                proc = subprocess.run(
                    ["bash", "./run_all.sh"],
                    cwd=tree / "test-suite",
                    env=suite_env,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                )
            except subprocess.TimeoutExpired:
                steps.append({"step": "run_all", "ok": False, "exit": 124, "tail": f"timeout after {timeout}s"})
                return {"ok": False, "steps": steps, "tree_sha256": actual_tree}
            ok = proc.returncode == 0
            tail = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()[-600:]
            steps.append({"step": "run_all", "ok": ok, "exit": proc.returncode, "tail": tail if not ok else ""})
            if not ok:
                return {"ok": False, "steps": steps, "tree_sha256": actual_tree}

    return {"ok": True, "steps": steps, "tree_sha256": actual_tree}


def run_canary_and_smoke(
    incumbent_scanner: Path,
    incumbent_sha256: str,
    candidate_gen: Path,
    candidate_sha256: str,
    *,
    owner_root: Path,
    report_path: Path,
    scratch_root: Path | None = None,
    skip_canary: bool = False,
    canary_repos: list[Path] | None = None,
    canary_timeout: int = 300,
) -> dict[str, object]:
    """Gate 3: consumer canary (set-diff criticals_dropped & criticals_added) + scratch wrapper smoke."""
    candidate_scanner = candidate_gen / "ubs"
    candidate_modules = candidate_gen / "modules"
    canary_summary: dict[str, object] = {
        "skipped": skip_canary,
        "verdict": "skipped" if skip_canary else "setup_error",
        "executed_pairs": 0,
        "refusals": 0,
        "criticals_dropped": 0,
        "criticals_added": 0,
        "report_path": str(report_path),
        "report_sha256": None,
    }

    if not skip_canary:
        canary_script = owner_root / "scripts" / "ubs-adoption-canary.py"
        report_path.parent.mkdir(parents=True, exist_ok=True)
        cmd = [
            "python3",
            str(canary_script),
            "--incumbent",
            str(incumbent_scanner),
            "--candidate",
            str(candidate_scanner),
            "--timeout",
            str(canary_timeout),
            "--report",
            str(report_path),
        ]
        if scratch_root:
            canary_scratch = scratch_root / f"canary-{candidate_gen.name[:12]}-{os.getpid()}"
            canary_scratch.mkdir(parents=True, exist_ok=True)
            cmd.extend(["--scratch", str(canary_scratch)])
        for repo in canary_repos or ():
            cmd.extend(["--repo", str(repo)])
        proc = subprocess.run(cmd, cwd=owner_root, capture_output=True, text=True, timeout=max(600, canary_timeout * 10))
        if not report_path.is_file():
            canary_summary["error"] = f"canary wrote no report (exit {proc.returncode}): {proc.stderr[-300:]}"
            return {"ok": False, "infra_error": True, "canary": canary_summary, "smoke": None}
        report_bytes = report_path.read_bytes()
        data = json.loads(report_bytes.decode("utf-8"))
        canary_summary["report_sha256"] = hashlib.sha256(report_bytes).hexdigest()
        canary_summary["verdict"] = data.get("verdict")
        canary_summary["executed_pairs"] = int(data.get("executed_pairs", 0))
        canary_summary["incumbent_sha256"] = data.get("incumbent_sha256")
        canary_summary["candidate_sha256"] = data.get("candidate_sha256")
        scans = data.get("scans", [])
        canary_summary["refusals"] = sum(1 for row in scans if row.get("refusals"))
        canary_summary["criticals_dropped"] = sum(int(row.get("criticals_dropped", 0)) for row in scans)
        canary_summary["criticals_added"] = sum(int(row.get("criticals_added", 0)) for row in scans)
        if data.get("incumbent_sha256") != incumbent_sha256 or data.get("candidate_sha256") != candidate_sha256:
            canary_summary["error"] = "canary executed unexpected scanner SHA-256"
            return {"ok": False, "infra_error": True, "canary": canary_summary, "smoke": None}
        if proc.returncode == 2 or data.get("verdict") == "setup_error":
            canary_summary["error"] = str(data.get("error") or proc.stderr[-300:])
            return {"ok": False, "infra_error": True, "canary": canary_summary, "smoke": None}
        if proc.returncode != 0 or data.get("verdict") != "pass" or canary_summary["refusals"] > 0:
            return {"ok": False, "infra_error": False, "canary": canary_summary, "smoke": None}

    smoke = _run_wrapper_smoke(owner_root / "scripts" / "ubs-staged.sh", candidate_scanner, candidate_modules, scratch_root)
    return {
        "ok": bool(smoke["ok"]),
        "infra_error": False,
        "canary": canary_summary,
        "smoke": smoke,
    }


def _run_wrapper_smoke(
    wrapper: Path,
    scanner: Path,
    module_dir: Path,
    scratch_root: Path | None,
) -> dict[str, object]:
    """Exercise ubs-staged.sh directly on clean, buggy, and docs-only staged commits + tamper check."""
    checks: list[dict[str, object]] = []
    with tempfile.TemporaryDirectory(prefix="ubs-smoke-", dir=str(scratch_root) if scratch_root else None) as work:
        work_path = Path(work)
        repo = work_path / "repo"
        repo.mkdir()
        env = _clean_scan_env(work_path / "home", work_path / "tmp")
        env.update(GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, env=env, check=True)

        def stage_and_run(rel: str, text: str, expected_rc: int, label: str) -> None:
            for existing in list(repo.iterdir()):
                if existing.name != ".git":
                    if existing.is_dir():
                        shutil.rmtree(existing)
                    else:
                        existing.unlink()
            subprocess.run(["git", "read-tree", "--empty"], cwd=repo, env=env, check=True)
            target = repo / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
            subprocess.run(["git", "add", "--", rel], cwd=repo, env=env, check=True)
            proc = subprocess.run(
                ["/bin/sh", str(wrapper), "--scanner", str(scanner), "--module-dir", str(module_dir)],
                cwd=repo,
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            checks.append({
                "case": label,
                "ok": proc.returncode == expected_rc,
                "exit": proc.returncode,
                "expected": expected_rc,
            })

        stage_and_run("clean.py", "def add(a, b):\n    return a + b\n", 0, "clean_python")
        stage_and_run("buggy.py", "def bad(x):\n    return eval(x)\n", 1, "buggy_python")
        stage_and_run("notes.md", "# Docs only\n", 0, "docs_only")

        # Negative control: 1-byte tampered scanner copy fails pin validation.
        tamper_root = work_path / "tamper-state"
        commit = "a" * 40
        tamper_gen = tamper_root / "generations" / commit
        tamper_gen.mkdir(parents=True)
        (tamper_gen / "modules").mkdir()
        tamper_ubs = tamper_gen / "ubs"
        original_bytes = scanner.read_bytes()
        expected_sha = hashlib.sha256(original_bytes).hexdigest()
        tamper_ubs.write_bytes(original_bytes + b"\n# tampered\n")
        tamper_ubs.chmod(0o755)
        tamper_doc = {
            "schema": pin_mod.SCHEMA,
            "commit": commit,
            "version": "tamper-test",
            "ubs_sha256": expected_sha,
            "tree_sha256": "0" * 64,
            "previous_commit": None,
            "evidence_ref": "smoke",
            "promoted_at": "2026-01-01T00:00:00Z",
        }
        tamper_refused = False
        try:
            pin_mod.validate_pin_document(tamper_doc, state_root=tamper_root)
        except pin_mod.PinError:
            tamper_refused = True
        checks.append({"case": "one_byte_tamper_refused", "ok": tamper_refused})

    return {"ok": all(c["ok"] for c in checks), "checks": checks}


def evaluate_candidate(
    incumbent: pin_mod.ResolvedPin,
    gen: dict[str, str],
    *,
    owner_root: Path,
    state_root: Path,
    sentinels_path: Path,
    scratch_root: Path,
    full_suite: bool,
    skip_canary: bool,
    canary_repos: list[Path] | None,
    canary_timeout: int,
) -> tuple[str, str, dict[str, object], dict[str, object] | None, dict[str, object] | None]:
    gen_dir = Path(gen["generation_dir"])
    g1 = run_sentinels(gen_dir, gen["ubs_sha256"], manifest_path=sentinels_path, scratch_root=scratch_root)
    if not g1["ok"]:
        return "REGRESSION", "gate1_sentinels_failed", g1, None, None
    g2 = run_integrity_and_suite(
        gen_dir, gen["tree_sha256"], full_suite=full_suite, scratch_root=scratch_root
    )
    if not g2["ok"]:
        return "REGRESSION", "gate2_integrity_or_suite_failed", g1, g2, None
    report_path = state_root / "reports" / f"canary-{gen['commit'][:12]}-{incumbent.commit[:12]}.json"
    g3 = run_canary_and_smoke(
        incumbent.scanner,
        incumbent.ubs_sha256,
        gen_dir,
        gen["ubs_sha256"],
        owner_root=owner_root,
        report_path=report_path,
        scratch_root=scratch_root,
        skip_canary=skip_canary,
        canary_repos=canary_repos,
        canary_timeout=canary_timeout,
    )
    if g3.get("infra_error"):
        return "INFRA_ERROR", "gate3_canary_setup_error", g1, g2, g3
    if not g3["ok"]:
        return "REGRESSION", "gate3_canary_or_smoke_failed", g1, g2, g3
    canary = g3["canary"]
    dropped = int(canary.get("criticals_dropped", 0))
    added = int(canary.get("criticals_added", 0))
    if dropped > 0 or added > 0:
        return "PASS_WITH_FINDING_DIFF", f"criticals_dropped={dropped},criticals_added={added}", g1, g2, g3
    return "PASS", "all_gates_green", g1, g2, g3
