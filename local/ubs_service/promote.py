#!/usr/bin/env python3
"""Declarative UBS service pin & automated promotion workflow (AK6924 / AK8189)."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
OWNER_ROOT = HERE.parents[1]
DEFAULT_UBS_REPO = OWNER_ROOT / "contrib" / "ultimate_bug_scanner"
DEFAULT_SCRATCH_ROOT = Path("/scratch/ai-society-scratch/ubs-promote")

if __package__ in (None, ""):
    sys.path.insert(0, str(HERE.parent))
    from ubs_service import gates as gates_mod  # type: ignore[import-not-found]
    from ubs_service import pin as pin_mod  # type: ignore[import-not-found]
    from ubs_service import store as store_mod  # type: ignore[import-not-found]
else:
    from . import gates as gates_mod
    from . import pin as pin_mod
    from . import store as store_mod

# Re-export storage helpers used by tests and callers.
append_ledger = store_mod.append_ledger
denylisted_sets = store_mod.denylisted_sets
materialize_generation = store_mod.materialize_generation
read_ledger = store_mod.read_ledger
write_pin_atomic = store_mod.write_pin_atomic


class PromoteError(store_mod.StoreError):
    """Raised on refused promotion, approval, or rollback operations."""


def select_candidate(
    repo_dir: Path,
    entries: list[dict[str, object]],
    *,
    ref: str | None,
    soak_hours: float,
    state_root: Path,
) -> tuple[str, str]:
    """Select candidate commit; avoid starvation on busy main via first-parent walk."""
    if ref:
        commit = store_mod.git_out(repo_dir, "rev-parse", "--verify", f"{ref}^{{commit}}")
        return commit, "explicit"

    tip_ref = "origin/main"
    try:
        tip = store_mod.git_out(repo_dir, "rev-parse", "--verify", f"{tip_ref}^{{commit}}")
    except store_mod.StoreError:
        tip_ref = "main"
        tip = store_mod.git_out(repo_dir, "rev-parse", "--verify", f"{tip_ref}^{{commit}}")

    tip_tree = store_mod.git_out(repo_dir, "rev-parse", f"{tip}^{{tree}}")
    seen = store_mod.first_seen_map(entries)
    now = datetime.now(timezone.utc)
    if tip_tree not in seen:
        store_mod.append_ledger(state_root, {"event": "observe", "commit": tip, "git_tree_oid": tip_tree})
        seen[tip_tree] = now

    if soak_hours <= 0:
        return tip, tip_ref

    deny_commits, _ = store_mod.denylisted_sets(entries)
    if tip not in deny_commits and (now - seen[tip_tree]).total_seconds() >= soak_hours * 3600:
        return tip, tip_ref

    cutoff = int(now.timestamp() - soak_hours * 3600)
    raw = store_mod.git_out(repo_dir, "log", "--first-parent", "-n", "60", "--format=%H %ct", tip_ref)
    for line in raw.splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        sha_hex, ts_str = parts
        if sha_hex not in deny_commits and int(ts_str) <= cutoff:
            return sha_hex, f"{tip_ref}:soak>={soak_hours:g}h"
    return tip, f"{tip_ref}:unsoaked"


def _policy_hash(full_suite: bool, skip_canary: bool, manifest_path: Path) -> str:
    h = hashlib.sha256()
    h.update(f"full_suite={int(full_suite)};skip_canary={int(skip_canary)}\n".encode("utf-8"))
    h.update(manifest_path.read_bytes())
    return h.hexdigest()[:16]


def cmd_bootstrap(args: argparse.Namespace) -> int:
    state_root = Path(args.state_root) if args.state_root else pin_mod.default_state_root()
    repo_dir = Path(args.repo)
    with store_mod.writer_lock(state_root):
        gen = store_mod.materialize_generation(repo_dir, args.ref, state_root)
        prev_commit: str | None = None
        if (state_root / "pin.json").exists():
            current = pin_mod.resolve_pin(state_root=state_root)
            if current.commit != gen["commit"]:
                prev_commit = current.commit
        doc = {
            "schema": pin_mod.SCHEMA,
            "commit": gen["commit"],
            "version": gen["version"],
            "ubs_sha256": gen["ubs_sha256"],
            "tree_sha256": gen["tree_sha256"],
            "previous_commit": prev_commit,
            "evidence_ref": args.evidence_ref,
            "promoted_at": store_mod.utc_now(),
        }
        resolved = store_mod.write_pin_atomic(doc, state_root)
        store_mod.append_ledger(state_root, {
            "event": "bootstrap",
            "commit": resolved.commit,
            "version": resolved.version,
            "ubs_sha256": resolved.ubs_sha256,
            "tree_sha256": resolved.tree_sha256,
            "previous_commit": resolved.previous_commit,
            "evidence_ref": resolved.evidence_ref,
        })
    print(json.dumps(resolved.as_dict(), indent=2, sort_keys=True))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    state_root = Path(args.state_root) if args.state_root else pin_mod.default_state_root()
    repo_dir = Path(args.repo)
    entries = store_mod.read_ledger(state_root)
    deny_commits, deny_trees = store_mod.denylisted_sets(entries)
    pin_info: dict[str, object] | None = None
    pin_error: str | None = None
    try:
        pin_info = pin_mod.resolve_pin(state_root=state_root).as_dict()
    except pin_mod.PinError as exc:
        pin_error = str(exc)

    upstream_main: str | None = None
    if (repo_dir / ".git").exists():
        for ref_name in ("origin/main^{commit}", "main^{commit}"):
            try:
                upstream_main = store_mod.git_out(repo_dir, "rev-parse", "--verify", ref_name)
                break
            except store_mod.StoreError:
                continue

    last_qualify = next((r for r in reversed(entries) if r.get("event") == "qualify"), None)
    summary = {
        "state_root": str(state_root),
        "pin": pin_info,
        "pin_error": pin_error,
        "upstream_main": upstream_main,
        "aligned_with_upstream": bool(pin_info and upstream_main and pin_info["commit"] == upstream_main),
        "denylisted_commits": sorted(deny_commits),
        "denylisted_trees": sorted(deny_trees),
        "last_qualify": last_qualify,
        "ledger_entries": len(entries),
    }
    if args.json:
        print(json.dumps(summary, indent=2, sort_keys=True))
    else:
        if pin_info:
            print(
                f"live pin:  {str(pin_info['commit'])[:12]} ({pin_info['version']}) "
                f"prev={str(pin_info['previous_commit'] or 'none')[:12]}"
            )
            print(f"scanner:   {pin_info['scanner']} sha256={str(pin_info['ubs_sha256'])[:16]}")
        else:
            print(f"live pin:  MISSING ({pin_error})")
        print(f"upstream:  {upstream_main[:12] if upstream_main else 'unavailable'}")
        if last_qualify:
            print(
                f"last run:  {last_qualify.get('verdict')} "
                f"commit={str(last_qualify.get('commit', ''))[:12]} at={last_qualify.get('at')}"
            )
        print(f"denylist:  {len(deny_commits)} commit(s), ledger={len(entries)} event(s)")
    return 0


def _evaluate_candidate(
    incumbent: pin_mod.ResolvedPin,
    gen: dict[str, str],
    *,
    state_root: Path,
    sentinels_path: Path,
    scratch_root: Path,
    full_suite: bool,
    skip_canary: bool,
    canary_repos: list[Path] | None,
    canary_timeout: int,
) -> tuple[str, str, dict[str, object], dict[str, object] | None, dict[str, object] | None]:
    gen_dir = Path(gen["generation_dir"])
    g1 = gates_mod.run_sentinels(gen_dir, gen["ubs_sha256"], manifest_path=sentinels_path, scratch_root=scratch_root)
    if not g1["ok"]:
        return "REGRESSION", "gate1_sentinels_failed", g1, None, None
    g2 = gates_mod.run_integrity_and_suite(
        gen_dir, gen["tree_sha256"], full_suite=full_suite, scratch_root=scratch_root
    )
    if not g2["ok"]:
        return "REGRESSION", "gate2_integrity_or_suite_failed", g1, g2, None
    report_path = state_root / "reports" / f"canary-{gen['commit'][:12]}-{incumbent.commit[:12]}.json"
    g3 = gates_mod.run_canary_and_smoke(
        incumbent.scanner,
        incumbent.ubs_sha256,
        gen_dir,
        gen["ubs_sha256"],
        owner_root=OWNER_ROOT,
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


def cmd_qualify(args: argparse.Namespace) -> int:
    state_root = Path(args.state_root) if args.state_root else pin_mod.default_state_root()
    repo_dir = Path(args.repo)
    scratch_root = Path(args.scratch_root) if args.scratch_root else DEFAULT_SCRATCH_ROOT
    scratch_root.mkdir(parents=True, exist_ok=True)
    sentinels_path = Path(args.sentinels) if args.sentinels else gates_mod.DEFAULT_SENTINELS

    with store_mod.writer_lock(state_root):
        incumbent = pin_mod.resolve_pin(state_root=state_root)
        entries = store_mod.read_ledger(state_root)
        deny_commits, deny_trees = store_mod.denylisted_sets(entries)

        commit, source_label = select_candidate(
            repo_dir, entries, ref=args.ref, soak_hours=args.soak_hours, state_root=state_root
        )
        if source_label.endswith(":unsoaked"):
            print(json.dumps({"verdict": "WAITING_SOAK", "commit": commit, "source": source_label,
                              "live_commit": incumbent.commit}, indent=2, sort_keys=True))
            return 0
        if commit == incumbent.commit and not args.force:
            print(json.dumps({"verdict": "CURRENT", "commit": commit, "live_commit": incumbent.commit},
                             indent=2, sort_keys=True))
            return 0
        if commit in deny_commits:
            print(json.dumps({"verdict": "DENYLISTED", "commit": commit, "live_commit": incumbent.commit},
                             indent=2, sort_keys=True))
            return 0

        g0 = gates_mod.preflight_tools()
        if not g0["ok"]:
            rec = store_mod.append_ledger(state_root, {
                "event": "qualify", "verdict": "ENV_BLOCKED",
                "commit": commit, "incumbent_commit": incumbent.commit, "gate0": g0,
            })
            store_mod.notify_doorbell(entries, state_root, f"env:{','.join(g0['missing'])}",
                                      "UBS autopromote blocked by host tools", f"Missing: {g0['missing']}")
            print(json.dumps(rec, indent=2, sort_keys=True))
            return 2

        gen = store_mod.materialize_generation(repo_dir, commit, state_root)
        if gen["tree_sha256"] in deny_trees:
            print(json.dumps({"verdict": "DENYLISTED_TREE", "commit": commit, "tree_sha256": gen["tree_sha256"]},
                             indent=2, sort_keys=True))
            return 0

        pol_hash = _policy_hash(args.full_suite, args.skip_canary, sentinels_path)
        if not args.force:
            for row in reversed(entries):
                if (row.get("event") == "qualify"
                        and row.get("tree_sha256") == gen["tree_sha256"]
                        and row.get("incumbent_tree_sha256") == incumbent.tree_sha256
                        and row.get("policy_hash") == pol_hash
                        and row.get("verdict") in ("PASS", "PASS_WITH_FINDING_DIFF", "REGRESSION")):
                    if row["verdict"] == "PASS" and args.auto_promote:
                        break
                    print(json.dumps({"verdict": "CACHED_" + str(row["verdict"]), "cached": row},
                                     indent=2, sort_keys=True))
                    return 0 if row["verdict"] in ("PASS", "PASS_WITH_FINDING_DIFF") else 1

        canary_repos = [Path(r) for r in args.canary_repo] if args.canary_repo else None
        verdict, reason, g1, g2, g3 = _evaluate_candidate(
            incumbent, gen, state_root=state_root, sentinels_path=sentinels_path,
            scratch_root=scratch_root, full_suite=args.full_suite, skip_canary=args.skip_canary,
            canary_repos=canary_repos, canary_timeout=args.canary_timeout,
        )
        evidence_payload = json.dumps(
            {"commit": commit, "incumbent": incumbent.commit, "verdict": verdict, "g1": g1, "g2": g2, "g3": g3},
            sort_keys=True,
        ).encode("utf-8")
        evidence_sha256 = hashlib.sha256(evidence_payload).hexdigest()
        qual_rec = store_mod.append_ledger(state_root, {
            "event": "qualify", "verdict": verdict, "reason": reason,
            "commit": commit, "version": gen["version"],
            "ubs_sha256": gen["ubs_sha256"], "tree_sha256": gen["tree_sha256"],
            "incumbent_commit": incumbent.commit, "incumbent_tree_sha256": incumbent.tree_sha256,
            "policy_hash": pol_hash, "evidence_sha256": evidence_sha256,
            "gate1": g1, "gate2": g2, "gate3": g3,
        })

        promoted = False
        if verdict == "PASS" and args.auto_promote:
            doc = {
                "schema": pin_mod.SCHEMA, "commit": commit, "version": gen["version"],
                "ubs_sha256": gen["ubs_sha256"], "tree_sha256": gen["tree_sha256"],
                "previous_commit": incumbent.commit, "evidence_ref": f"ledger:{evidence_sha256}",
                "promoted_at": store_mod.utc_now(),
            }
            store_mod.write_pin_atomic(doc, state_root)
            store_mod.append_ledger(state_root, {
                "event": "promote", "mode": "auto", "commit": commit, "version": gen["version"],
                "previous_commit": incumbent.commit, "evidence_sha256": evidence_sha256,
            })
            promoted = True
            store_mod.notify_doorbell(entries, state_root, f"promoted:{commit}",
                                      f"UBS auto-promoted to {gen['version']}",
                                      f"{incumbent.commit[:10]} -> {commit[:10]} (rollback: ubs-promote rollback)")
        elif verdict == "PASS_WITH_FINDING_DIFF":
            store_mod.notify_doorbell(entries, state_root, f"approve:{commit}:{evidence_sha256[:12]}",
                                      f"UBS {gen['version']} ready for approval ({reason})",
                                      f"Run: ubs-promote approve {commit} --evidence {evidence_sha256}")
        elif verdict in ("REGRESSION", "INFRA_ERROR"):
            failed_names = [c["name"] for c in g1.get("cases", []) if not c.get("ok")]
            sig = f"{verdict}:{reason}:{','.join(failed_names)}"
            store_mod.notify_doorbell(entries, state_root, sig,
                                      f"UBS candidate {gen['version']} held ({verdict})",
                                      f"Commit {commit[:10]} held ({reason}); live pin {incumbent.commit[:10]} unchanged.")

        print(json.dumps({"promoted": promoted, "qualify": qual_rec}, indent=2, sort_keys=True))
        return 0 if verdict in ("PASS", "PASS_WITH_FINDING_DIFF") else 1


def cmd_approve(args: argparse.Namespace) -> int:
    state_root = Path(args.state_root) if args.state_root else pin_mod.default_state_root()
    commit = args.commit
    if not pin_mod.HEX40_RE.fullmatch(commit):
        raise PromoteError(f"approve requires a full 40-hex commit SHA, got {commit!r}")
    if not pin_mod.HEX64_RE.fullmatch(args.evidence):
        raise PromoteError(f"approve requires a full 64-hex --evidence digest, got {args.evidence!r}")

    with store_mod.writer_lock(state_root):
        incumbent = pin_mod.resolve_pin(state_root=state_root)
        entries = store_mod.read_ledger(state_root)
        deny_commits, deny_trees = store_mod.denylisted_sets(entries)
        if commit in deny_commits:
            raise PromoteError(f"refusing to approve denylisted commit {commit}")

        match = next(
            (r for r in reversed(entries)
             if r.get("event") == "qualify" and r.get("commit") == commit
             and r.get("evidence_sha256") == args.evidence
             and r.get("verdict") in ("PASS", "PASS_WITH_FINDING_DIFF")),
            None,
        )
        if match is None:
            raise PromoteError("no matching PASS / PASS_WITH_FINDING_DIFF qualification record for commit + evidence")
        if match.get("incumbent_commit") != incumbent.commit:
            raise PromoteError(
                f"stale approval: qualified against incumbent {match.get('incumbent_commit')}, "
                f"but live pin is {incumbent.commit}"
            )
        if str(match.get("tree_sha256")) in deny_trees:
            raise PromoteError(f"refusing to approve denylisted tree {match.get('tree_sha256')}")

        doc = {
            "schema": pin_mod.SCHEMA, "commit": commit, "version": str(match["version"]),
            "ubs_sha256": str(match["ubs_sha256"]), "tree_sha256": str(match["tree_sha256"]),
            "previous_commit": incumbent.commit, "evidence_ref": f"approved:{args.evidence}",
            "promoted_at": store_mod.utc_now(),
        }
        resolved = store_mod.write_pin_atomic(doc, state_root)
        store_mod.append_ledger(state_root, {
            "event": "promote", "mode": "approved", "commit": resolved.commit,
            "version": resolved.version, "previous_commit": resolved.previous_commit,
            "evidence_sha256": args.evidence,
        })
    print(json.dumps(resolved.as_dict(), indent=2, sort_keys=True))
    return 0


def cmd_rollback(args: argparse.Namespace) -> int:
    state_root = Path(args.state_root) if args.state_root else pin_mod.default_state_root()
    with store_mod.writer_lock(state_root):
        current = pin_mod.resolve_pin(state_root=state_root)
        prev_commit = current.previous_commit
        if not prev_commit:
            raise PromoteError("current pin has no previous_commit to roll back to")
        entries = store_mod.read_ledger(state_root)
        deny_commits, deny_trees = store_mod.denylisted_sets(entries)
        if prev_commit in deny_commits:
            raise PromoteError(f"refusing rollback to denylisted commit {prev_commit}")

        prev_gen = state_root / "generations" / prev_commit
        pin_mod.assert_no_symlinks(prev_gen, kind="dir")
        prev_ubs = prev_gen / "ubs"
        pin_mod.assert_no_symlinks(prev_ubs, kind="file")
        prev_tree_sha = pin_mod.compute_tree_sha256(prev_gen)
        if prev_tree_sha in deny_trees:
            raise PromoteError(f"refusing rollback to denylisted tree {prev_tree_sha}")

        prev_ubs_sha = pin_mod.sha256_file(prev_ubs)
        version_file = prev_gen / "VERSION"
        prev_version = version_file.read_text(encoding="utf-8").strip() if version_file.is_file() else prev_commit[:12]

        older_prev: str | None = None
        for row in reversed(entries):
            if row.get("event") in ("bootstrap", "promote") and row.get("commit") == prev_commit:
                cand_prev = row.get("previous_commit")
                if isinstance(cand_prev, str) and cand_prev != current.commit and cand_prev not in deny_commits:
                    older_prev = cand_prev
                break

        doc = {
            "schema": pin_mod.SCHEMA, "commit": prev_commit, "version": prev_version,
            "ubs_sha256": prev_ubs_sha, "tree_sha256": prev_tree_sha,
            "previous_commit": older_prev, "evidence_ref": f"rollback-from:{current.commit}",
            "promoted_at": store_mod.utc_now(),
        }
        pin_mod.validate_pin_document(doc, state_root=state_root, verify_tree=True)
        store_mod.append_ledger(state_root, {
            "event": "rollback", "denylisted_commit": current.commit,
            "denylisted_tree_sha256": current.tree_sha256, "restored_commit": prev_commit,
            "restored_tree_sha256": prev_tree_sha, "reason": args.reason,
        })
        resolved = store_mod.write_pin_atomic(doc, state_root)
    print(json.dumps(resolved.as_dict(), indent=2, sort_keys=True))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Manage declarative UBS service generations and promotions.")
    parser.add_argument("--state-root", default=None, help="Override state root (testing/isolated runs only)")
    parser.add_argument("--repo", default=str(DEFAULT_UBS_REPO), help="Path to ultimate_bug_scanner git repository")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_boot = sub.add_parser("bootstrap", help="Materialize an immutable generation and write initial pin.json")
    p_boot.add_argument("ref", help="Git ref or commit SHA to bootstrap (e.g. d8b262ed)")
    p_boot.add_argument("--evidence-ref", default="bootstrap:incumbent", help="Evidence reference string")
    p_boot.set_defaults(func=cmd_bootstrap)

    p_stat = sub.add_parser("status", help="Show live pin, upstream tip, and recent qualification status")
    p_stat.add_argument("--json", action="store_true", help="Emit JSON output")
    p_stat.set_defaults(func=cmd_status)

    p_qual = sub.add_parser("qualify", help="Qualify a candidate commit and optionally auto-promote on strict PASS")
    p_qual.add_argument("ref", nargs="?", default=None, help="Explicit ref/SHA (default: starvation-free origin/main)")
    p_qual.add_argument("--auto-promote", action="store_true", help="Atomically promote if verdict == PASS")
    p_qual.add_argument("--full-suite", action="store_true", help="Also run test-suite/run_all.sh in Gate 2")
    p_qual.add_argument("--skip-canary", action="store_true", help="Skip multi-repo consumer canary (smoke still runs)")
    p_qual.add_argument("--soak-hours", type=float, default=24.0, help="Soak window for automatic selection (hours)")
    p_qual.add_argument("--force", action="store_true", help="Ignore cached verdict / same-commit short-circuit")
    p_qual.add_argument("--scratch-root", default=None, help="Scratch directory for gate runs")
    p_qual.add_argument("--sentinels", default=None, help="Path to sentinels manifest.json")
    p_qual.add_argument("--canary-repo", action="append", default=[], help="Restrict canary to specific consumer repo(s)")
    p_qual.add_argument("--canary-timeout", type=int, default=300, help="Per-scan canary timeout seconds")
    p_qual.set_defaults(func=cmd_qualify)

    p_app = sub.add_parser("approve", help="Promote a qualified generation after reviewing finding diffs")
    p_app.add_argument("commit", help="Full 40-hex commit SHA")
    p_app.add_argument("--evidence", required=True, help="Full 64-hex qualification evidence_sha256")
    p_app.set_defaults(func=cmd_approve)

    p_rb = sub.add_parser("rollback", help="Durably denylist current generation and restore previous_commit")
    p_rb.add_argument("--reason", default="operator rollback", help="Reason recorded in ledger.jsonl")
    p_rb.set_defaults(func=cmd_rollback)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (store_mod.StoreError, pin_mod.PinError) as exc:
        print(f"ubs-promote: REFUSED: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
