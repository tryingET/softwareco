#!/usr/bin/env python3
"""Human-readable status, canary finding-diff, and staleness reporting for ubs-service."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
import stat

from . import pin as pin_mod
from . import store as store_mod

DEFAULT_STALE_DAYS = 30
WEEKLY_ALERT_SECONDS = 7 * 86400
COMMIT_QUERY_RE = re.compile(r"^[0-9a-f]{4,40}$")


def resolve_upstream_main(repo_dir: Path) -> str | None:
    if not (repo_dir / ".git").exists():
        return None
    for ref_name in ("origin/main^{commit}", "main^{commit}"):
        try:
            return store_mod.git_out(repo_dir, "rev-parse", "--verify", ref_name)
        except store_mod.StoreError:
            continue
    return None


def _git_commit_dt(repo_dir: Path, commit: str) -> datetime | None:
    if not (repo_dir / ".git").exists():
        return None
    try:
        raw = store_mod.git_out(repo_dir, "show", "-s", "--format=%ct", commit)
        return datetime.fromtimestamp(int(raw), tz=timezone.utc)
    except (store_mod.StoreError, ValueError):
        return None


def _git_commits_behind(repo_dir: Path, pin_commit: str, upstream_commit: str) -> int | None:
    if not (repo_dir / ".git").exists():
        return None
    try:
        raw = store_mod.git_out(repo_dir, "rev-list", "--count", f"{pin_commit}..{upstream_commit}")
        return int(raw)
    except (store_mod.StoreError, ValueError):
        return None


def failing_sentinels_from_record(record: dict[str, object] | None) -> list[str]:
    if not isinstance(record, dict):
        return []
    gate1 = record.get("gate1")
    if not isinstance(gate1, dict):
        return []
    cases = gate1.get("cases")
    if not isinstance(cases, list):
        return []
    names: list[str] = []
    for case in cases:
        if isinstance(case, dict) and not case.get("ok") and isinstance(case.get("name"), str):
            names.append(case["name"])
    return names


def compute_pin_staleness(
    repo_dir: Path,
    pin_info: dict[str, object] | None,
    upstream_main: str | None,
    entries: list[dict[str, object]],
    *,
    stale_days: int = DEFAULT_STALE_DAYS,
    now: datetime | None = None,
) -> dict[str, object]:
    """Check whether live pin lags origin/main by more than `stale_days`."""
    current = now or datetime.now(timezone.utc)
    held_record: dict[str, object] | None = None
    if upstream_main:
        held_record = next(
            (r for r in reversed(entries) if r.get("event") == "qualify" and r.get("commit") == upstream_main),
            None,
        )
    if held_record is None:
        held_record = next(
            (
                r
                for r in reversed(entries)
                if r.get("event") == "qualify"
                and r.get("verdict") in ("REGRESSION", "INFRA_ERROR", "PASS_WITH_FINDING_DIFF")
            ),
            None,
        )
    held_commit = upstream_main or (str(held_record["commit"]) if held_record and held_record.get("commit") else None)
    failing_sentinels = failing_sentinels_from_record(held_record)
    base: dict[str, object] = {
        "stale": False,
        "threshold_days": stale_days,
        "lag_days": None,
        "commit_lag_days": None,
        "promoted_age_days": None,
        "commits_behind": None,
        "held_commit": held_commit,
        "held_verdict": held_record.get("verdict") if held_record else None,
        "held_reason": held_record.get("reason") if held_record else None,
        "failing_sentinels": failing_sentinels,
    }
    if not pin_info or not upstream_main:
        return base

    pin_commit = str(pin_info["commit"])
    if pin_commit == upstream_main:
        base.update({"lag_days": 0.0, "commit_lag_days": 0.0, "commits_behind": 0})
        return base

    commits_behind = _git_commits_behind(repo_dir, pin_commit, upstream_main)
    base["commits_behind"] = commits_behind
    if commits_behind == 0:
        base.update({"lag_days": 0.0, "commit_lag_days": 0.0})
        return base

    pin_dt = _git_commit_dt(repo_dir, pin_commit)
    upstream_dt = _git_commit_dt(repo_dir, upstream_main)
    promoted_dt: datetime | None = None
    if isinstance(pin_info.get("promoted_at"), str):
        try:
            promoted_dt = store_mod.parse_utc(str(pin_info["promoted_at"]))
        except ValueError:
            promoted_dt = None

    commit_lag_days: float | None = None
    if pin_dt is not None and upstream_dt is not None:
        commit_lag_days = max(0.0, (upstream_dt - pin_dt).total_seconds() / 86400.0)
    promoted_age_days: float | None = None
    if promoted_dt is not None:
        promoted_age_days = max(0.0, (current - promoted_dt).total_seconds() / 86400.0)

    candidates = [val for val in (commit_lag_days, promoted_age_days) if val is not None]
    lag_days = round(max(candidates), 1) if candidates else None
    base.update({
        "stale": bool(lag_days is not None and lag_days > stale_days),
        "lag_days": lag_days,
        "commit_lag_days": round(commit_lag_days, 1) if commit_lag_days is not None else None,
        "promoted_age_days": round(promoted_age_days, 1) if promoted_age_days is not None else None,
    })
    return base


def maybe_alert_staleness(
    repo_dir: Path,
    incumbent: pin_mod.ResolvedPin,
    entries: list[dict[str, object]],
    state_root: Path,
    *,
    stale_days: int = DEFAULT_STALE_DAYS,
    now: datetime | None = None,
) -> tuple[dict[str, object], bool]:
    """Emit at most one weekly deduplicated doorbell alert when live pin lags origin/main by >30d."""
    upstream_main = resolve_upstream_main(repo_dir)
    staleness = compute_pin_staleness(
        repo_dir, incumbent.as_dict(), upstream_main, entries, stale_days=stale_days, now=now
    )
    if not staleness["stale"]:
        return staleness, False
    held = str(staleness["held_commit"] or "unknown")
    sentinels = [str(name) for name in staleness["failing_sentinels"]] if isinstance(staleness["failing_sentinels"], list) else []
    lag_days = float(staleness["lag_days"] or 0.0)
    sentinel_detail = ", ".join(sentinels) if sentinels else str(staleness["held_reason"] or "none recorded")
    title = f"UBS pin stale: {lag_days:.1f}d behind {held[:12]}"
    body = (
        f"Live pin {incumbent.commit[:12]} ({incumbent.version}) lags origin/main {held} "
        f"by {lag_days:.1f}d (>{stale_days}d). Failing sentinels: {sentinel_detail}."
    )
    alert_key = f"staleness:{incumbent.commit[:12]}:{held[:12]}"
    emitted = store_mod.notify_doorbell(
        entries,
        state_root,
        alert_key,
        title,
        body,
        cooldown_seconds=WEEKLY_ALERT_SECONDS,
        dedup_prefix="staleness:",
        now=now,
    )
    return staleness, emitted


def build_status_summary(
    state_root: Path,
    repo_dir: Path,
    entries: list[dict[str, object]],
    *,
    stale_days: int = DEFAULT_STALE_DAYS,
    now: datetime | None = None,
) -> dict[str, object]:
    deny_commits, deny_trees = store_mod.denylisted_sets(entries)
    pin_info: dict[str, object] | None = None
    pin_error: str | None = None
    try:
        pin_info = pin_mod.resolve_pin(state_root=state_root).as_dict()
    except pin_mod.PinError as exc:
        pin_error = str(exc)

    upstream_main = resolve_upstream_main(repo_dir)
    last_qualify = next((r for r in reversed(entries) if r.get("event") == "qualify"), None)
    staleness = compute_pin_staleness(repo_dir, pin_info, upstream_main, entries, stale_days=stale_days, now=now)
    return {
        "state_root": str(state_root),
        "pin": pin_info,
        "pin_error": pin_error,
        "upstream_main": upstream_main,
        "aligned_with_upstream": bool(pin_info and upstream_main and pin_info["commit"] == upstream_main),
        "staleness": staleness,
        "denylisted_commits": sorted(deny_commits),
        "denylisted_trees": sorted(deny_trees),
        "last_qualify": last_qualify,
        "ledger_entries": len(entries),
    }


def format_status_lines(summary: dict[str, object]) -> list[str]:
    lines: list[str] = []
    pin_info = summary.get("pin")
    if isinstance(pin_info, dict):
        lines.append(
            f"live pin:  {str(pin_info['commit'])[:12]} ({pin_info['version']}) "
            f"prev={str(pin_info['previous_commit'] or 'none')[:12]}"
        )
        lines.append(f"scanner:   {pin_info['scanner']} sha256={str(pin_info['ubs_sha256'])[:16]}")
    else:
        lines.append(f"live pin:  MISSING ({summary.get('pin_error')})")

    upstream_main = summary.get("upstream_main")
    lines.append(f"upstream:  {str(upstream_main)[:12] if upstream_main else 'unavailable'}")

    staleness = summary.get("staleness")
    if isinstance(staleness, dict):
        threshold = staleness.get("threshold_days", DEFAULT_STALE_DAYS)
        lag = staleness.get("lag_days")
        behind = staleness.get("commits_behind")
        behind_str = f"; {behind} commit(s) behind" if isinstance(behind, int) and behind > 0 else ""
        if summary.get("aligned_with_upstream"):
            lines.append("staleness: ok (aligned with upstream)")
        elif staleness.get("stale"):
            sentinels = staleness.get("failing_sentinels") or []
            sent_str = f"; failing_sentinels={','.join(str(s) for s in sentinels)}" if sentinels else ""
            held = str(staleness.get("held_commit") or "")[:12]
            held_str = f"; held={held}" if held else ""
            lines.append(f"staleness: STALE (lag {lag}d > {threshold}d{behind_str}{held_str}{sent_str})")
        elif lag is not None:
            lines.append(f"staleness: ok (lag {lag}d <= {threshold}d{behind_str})")
        else:
            lines.append("staleness: unavailable")

    last_qualify = summary.get("last_qualify")
    if isinstance(last_qualify, dict):
        lines.append(
            f"last run:  {last_qualify.get('verdict')} "
            f"commit={str(last_qualify.get('commit', ''))[:12]} at={last_qualify.get('at')}"
        )
    deny_commits = summary.get("denylisted_commits")
    deny_count = len(deny_commits) if isinstance(deny_commits, list) else 0
    lines.append(f"denylist:  {deny_count} commit(s), ledger={summary.get('ledger_entries', 0)} event(s)")
    return lines


def find_qualify_record(entries: list[dict[str, object]], commit_query: str) -> dict[str, object] | None:
    query = commit_query.strip().lower()
    if not COMMIT_QUERY_RE.fullmatch(query):
        raise store_mod.StoreError(f"commit must be 4-40 hex characters, got {commit_query!r}")
    matches: list[dict[str, object]] = []
    matched_commits: set[str] = set()
    for row in entries:
        if row.get("event") != "qualify":
            continue
        commit = str(row.get("commit", "")).lower()
        if commit == query or commit.startswith(query):
            matches.append(row)
            matched_commits.add(commit)
    if len(matched_commits) > 1:
        raise store_mod.StoreError(
            f"ambiguous commit prefix {commit_query!r}: matches {', '.join(sorted(c[:12] for c in matched_commits))}"
        )
    return matches[-1] if matches else None


def _is_regular_non_symlink(path: Path) -> bool:
    try:
        st = path.lstat()
    except OSError:
        return False
    return not stat.S_ISLNK(st.st_mode) and stat.S_ISREG(st.st_mode)


def _find_canary_report(
    state_root: Path,
    commit_prefix: str,
    record: dict[str, object] | None,
    live_pin: pin_mod.ResolvedPin | None,
) -> Path | None:
    reports_dir = state_root / "reports"
    if reports_dir.is_symlink():
        raise store_mod.StoreError(f"refusing symlinked reports directory: {reports_dir}")
    if isinstance(record, dict):
        gate3 = record.get("gate3")
        if isinstance(gate3, dict) and isinstance(gate3.get("canary"), dict):
            raw_path = gate3["canary"].get("report_path")
            if isinstance(raw_path, str) and raw_path:
                cand = Path(raw_path)
                if _is_regular_non_symlink(cand) and not any(p.is_symlink() for p in cand.parents):
                    return cand
                fallback = reports_dir / cand.name
                if _is_regular_non_symlink(fallback):
                    return fallback
    if not reports_dir.is_dir():
        return None
    short = commit_prefix.lower()[:12]
    if live_pin is not None and len(short) == 12:
        direct = reports_dir / f"canary-{short}-{live_pin.commit[:12]}.json"
        if _is_regular_non_symlink(direct):
            return direct
    matches = [p for p in reports_dir.glob(f"canary-{short}*-*.json") if _is_regular_non_symlink(p)]
    if not matches:
        return None
    matches.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
    return matches[0]


def _normalize_finding(item: object) -> tuple[str, object, str] | None:
    if isinstance(item, (list, tuple)) and len(item) >= 3:
        return str(item[0]), item[2], str(item[1])
    if isinstance(item, dict):
        return str(item.get("file", "")), item.get("line", "?"), str(item.get("rule_id", ""))
    return None


def _approval_eligibility(
    record: dict[str, object] | None,
    entries: list[dict[str, object]],
    live_pin: pin_mod.ResolvedPin | None,
) -> tuple[bool, str | None, str | None]:
    if record is None:
        return False, None, "no qualification record in ledger"
    commit = str(record.get("commit", ""))
    evidence = str(record.get("evidence_sha256", ""))
    verdict = str(record.get("verdict", ""))
    if not pin_mod.HEX40_RE.fullmatch(commit) or not pin_mod.HEX64_RE.fullmatch(evidence):
        return False, None, "incomplete commit or evidence digest in ledger"
    if verdict not in ("PASS", "PASS_WITH_FINDING_DIFF"):
        return False, None, f"verdict={verdict}"
    deny_commits, deny_trees = store_mod.denylisted_sets(entries)
    if commit in deny_commits:
        return False, None, "denylisted commit"
    if str(record.get("tree_sha256", "")) in deny_trees:
        return False, None, "denylisted tree"
    if live_pin is None:
        return False, None, "no valid live pin"
    if commit == live_pin.commit:
        return False, None, "already live pin"
    if record.get("incumbent_commit") != live_pin.commit:
        inc_short = str(record.get("incumbent_commit", ""))[:12]
        return False, None, f"stale incumbent (qualified against {inc_short}, live pin is {live_pin.commit[:12]})"
    return True, f"ubs-promote approve {commit} --evidence {evidence}", None


def build_finding_diff(
    state_root: Path,
    commit_query: str,
    entries: list[dict[str, object]],
    live_pin: pin_mod.ResolvedPin | None,
) -> dict[str, object]:
    """Assemble finding-diff summary from canary report and/or ledger reference."""
    record = find_qualify_record(entries, commit_query)
    resolved_commit = str(record["commit"]) if record and record.get("commit") else commit_query.strip().lower()
    report_path = _find_canary_report(state_root, resolved_commit, record, live_pin)
    if record is None and report_path is None:
        raise store_mod.StoreError(f"no qualification record or canary report found for commit {commit_query}")

    added_items: list[dict[str, object]] = []
    dropped_items: list[dict[str, object]] = []
    omitted_added = 0
    omitted_dropped = 0
    total_added = 0
    total_dropped = 0
    executed_pairs = 0
    canary_skipped = False

    if isinstance(record, dict):
        g3 = record.get("gate3")
        if isinstance(g3, dict) and isinstance(g3.get("canary"), dict):
            canary_skipped = bool(g3["canary"].get("skipped"))
            total_added = int(g3["canary"].get("criticals_added", 0))
            total_dropped = int(g3["canary"].get("criticals_dropped", 0))
            executed_pairs = int(g3["canary"].get("executed_pairs", 0))

    if report_path is not None:
        try:
            report_data = json.loads(report_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise store_mod.StoreError(f"cannot read canary report {report_path}: {exc}") from exc
        scans = report_data.get("scans", []) if isinstance(report_data, dict) else []
        executed_pairs = int(report_data.get("executed_pairs", len(scans))) if isinstance(report_data, dict) else 0
        total_added = 0
        total_dropped = 0
        for row in scans:
            if not isinstance(row, dict):
                continue
            repo_name = Path(str(row.get("repo", "unknown"))).name
            lang = str(row.get("lang", "?"))
            row_added = int(row.get("criticals_added", 0))
            row_dropped = int(row.get("criticals_dropped", 0))
            total_added += row_added
            total_dropped += row_dropped
            a_ex = row.get("added_examples", []) if isinstance(row.get("added_examples"), list) else []
            d_ex = row.get("dropped_examples", []) if isinstance(row.get("dropped_examples"), list) else []
            omitted_added += max(0, row_added - len(a_ex))
            omitted_dropped += max(0, row_dropped - len(d_ex))
            for item in a_ex:
                norm = _normalize_finding(item)
                if norm is not None:
                    added_items.append({"repo": repo_name, "lang": lang, "file": norm[0], "line": norm[1], "rule_id": norm[2]})
            for item in d_ex:
                norm = _normalize_finding(item)
                if norm is not None:
                    dropped_items.append({"repo": repo_name, "lang": lang, "file": norm[0], "line": norm[1], "rule_id": norm[2]})

    eligible, approve_cmd, ineligible_reason = _approval_eligibility(record, entries, live_pin)
    return {
        "commit": resolved_commit,
        "version": str(record.get("version")) if record and record.get("version") else None,
        "incumbent_commit": str(record.get("incumbent_commit")) if record and record.get("incumbent_commit") else None,
        "verdict": str(record.get("verdict")) if record and record.get("verdict") else None,
        "reason": str(record.get("reason")) if record and record.get("reason") else None,
        "failing_sentinels": failing_sentinels_from_record(record),
        "report_path": str(report_path) if report_path else None,
        "canary_skipped": canary_skipped,
        "executed_pairs": executed_pairs,
        "criticals_added": total_added,
        "criticals_dropped": total_dropped,
        "added_examples": added_items,
        "dropped_examples": dropped_items,
        "omitted_added": omitted_added,
        "omitted_dropped": omitted_dropped,
        "eligible": eligible,
        "approve_command": approve_cmd,
        "ineligible_reason": ineligible_reason,
    }


def format_finding_diff(diff_info: dict[str, object]) -> list[str]:
    commit = str(diff_info["commit"])
    version = diff_info.get("version") or "unknown"
    inc = str(diff_info.get("incumbent_commit") or "unknown")
    lines = [
        f"candidate:  {commit[:12]} ({version}) vs incumbent {inc[:12]}",
        f"verdict:    {diff_info.get('verdict') or 'report-only'}"
        + (f" ({diff_info['reason']})" if diff_info.get("reason") else ""),
    ]
    sentinels = diff_info.get("failing_sentinels")
    if isinstance(sentinels, list) and sentinels:
        lines.append(f"sentinels:  failed={', '.join(str(s) for s in sentinels)}")
    report_path = diff_info.get("report_path")
    if report_path:
        lines.append(f"report:     {report_path}")
    elif diff_info.get("canary_skipped"):
        lines.append("report:     canary skipped (--skip-canary)")
    else:
        lines.append("report:     none (gate 3 canary did not run)")

    added_n = int(diff_info.get("criticals_added", 0))
    dropped_n = int(diff_info.get("criticals_dropped", 0))
    lines.append(f"summary:    criticals_added={added_n}, criticals_dropped={dropped_n} (pairs={diff_info.get('executed_pairs', 0)})")

    for label, key, total, omitted_key in (
        ("criticals_added", "added_examples", added_n, "omitted_added"),
        ("criticals_dropped", "dropped_examples", dropped_n, "omitted_dropped"),
    ):
        items = diff_info.get(key)
        lines.append(f"{label} ({total}):")
        if isinstance(items, list) and items:
            for item in items:
                lines.append(f"  [{item['repo']}/{item['lang']}] {item['file']}:{item['line']} {item['rule_id']}")
            omitted = int(diff_info.get(omitted_key, 0))
            if omitted > 0:
                lines.append(f"  ... (+{omitted} more not shown in canary examples)")
        else:
            lines.append("  none")

    if diff_info.get("eligible") and diff_info.get("approve_command"):
        lines.append(f"approve:    {diff_info['approve_command']}")
    else:
        lines.append(f"approve:    not eligible ({diff_info.get('ineligible_reason') or 'unknown'})")
    return lines
