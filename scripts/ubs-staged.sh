#!/usr/bin/env sh
# Scan git-staged files with the declaratively pinned UBS service generation (AK6924 / AK8189).
# Uses `ubs --staged` rather than an explicit file list so `.ubsignore` applies at commit time.
# Exit 0 if nothing staged or UBS confirms no supported language in staged files.
# Exit 1 if UBS reports new criticals. Missing/invalid scanner or pin -> exit 2 (fail closed).
set -eu

script_dir="$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)"
pin_resolver="$script_dir/../local/ubs_service/pin.py"

explicit_scanner=""
explicit_module_dir=""
while [ "$#" -gt 0 ]; do
	case "$1" in
	--scanner)
		[ "$#" -ge 2 ] || { echo "ubs-staged: --scanner requires an argument" >&2; exit 2; }
		explicit_scanner="$2"
		shift 2
		;;
	--scanner=*)
		explicit_scanner="${1#--scanner=}"
		shift
		;;
	--module-dir)
		[ "$#" -ge 2 ] || { echo "ubs-staged: --module-dir requires an argument" >&2; exit 2; }
		explicit_module_dir="$2"
		shift 2
		;;
	--module-dir=*)
		explicit_module_dir="${1#--module-dir=}"
		shift
		;;
	--)
		shift
		break
		;;
	*)
		echo "ubs-staged: unexpected argument: $1" >&2
		exit 2
		;;
	esac
done

ubs_bin=""
ubs_module_dir=""
if [ -n "$explicit_scanner" ]; then
	ubs_bin="$explicit_scanner"
	ubs_module_dir="$explicit_module_dir"
elif [ -n "${UBS_BIN:-}" ]; then
	ubs_bin="$UBS_BIN"
	ubs_module_dir="$explicit_module_dir"
else
	if [ ! -f "$pin_resolver" ]; then
		echo "ubs-staged: pinned UBS resolver missing: $pin_resolver (fail closed; run ubs-promote bootstrap)" >&2
		exit 2
	fi
	pin_lines="$(/usr/bin/python3 -I "$pin_resolver" resolve --lines)" || {
		echo "ubs-staged: cannot resolve pinned UBS generation (fail closed; run ubs-promote bootstrap)" >&2
		exit 2
	}
	ubs_bin="$(printf '%s\n' "$pin_lines" | sed -n '1p')"
	ubs_module_dir="$(printf '%s\n' "$pin_lines" | sed -n '2p')"
fi

if [ -z "$ubs_bin" ] || [ ! -x "$ubs_bin" ]; then
	echo "ubs-staged: scanner not executable: ${ubs_bin:-<empty>}" >&2
	exit 2
fi

if [ -n "$ubs_module_dir" ] && [ ! -d "$ubs_module_dir" ]; then
	echo "ubs-staged: module directory missing: $ubs_module_dir" >&2
	exit 2
fi

if [ -z "$ubs_module_dir" ]; then
	candidate_modules="$(dirname -- "$ubs_bin")/modules"
	if [ -d "$candidate_modules" ]; then
		ubs_module_dir="$candidate_modules"
	fi
fi

run_ubs() {
	if [ -n "$ubs_module_dir" ]; then
		"$ubs_bin" "--module-dir=$ubs_module_dir" "$@"
	else
		"$ubs_bin" "$@"
	fi
}

git rev-parse --is-inside-work-tree >/dev/null 2>&1 || {
	echo "ubs-staged: not a git work tree" >&2
	exit 2
}

cd "$(git rev-parse --show-toplevel)" || exit 2
# The comparison rescans run outside this checkout. Name this checkout's scan policy
# explicitly: UBS would otherwise take the .ubs.json of whatever repo encloses TMPDIR.
if [ -f .ubs.json ]; then
	config_arg="--config=$PWD/.ubs.json"
else
	config_arg="--no-config"
fi

staged_count="$(git diff --cached --name-only --diff-filter=ACMR | grep -c . || true)"
if [ "$staged_count" -eq 0 ]; then
	exit 0
fi

# --no-cargo: the cargo phases (fmt, clippy, check, test, audit) cannot run on staged files alone.
# A staged Cargo.toml made the Rust module report a partial scan (exit 2) and blocked every
# dependency change (agent-kernel AK5021, 2026-09-28). Builds, lints and tests are the repo's own
# validation; the hook keeps the static rules.
echo "ubs-staged: scanning $staged_count staged file(s) with $ubs_bin --staged --no-cargo"
# UBS exits 3 for "nothing scanned: no supported language detected", which for
# staged files is the same case as nothing staged (e.g. a docs-only commit).
# But 3 can also propagate from a failing module or tool, so pass only when
# UBS's machine-readable result confirms that no language was detected.
rc=0
run_ubs --ci --staged --no-cargo || rc=$?
# UBS scans whole staged files, so a one-line change to a large file failed on criticals nobody
# introduced (agent-kernel main.rs carried 93 in untouched code, 2026-09-28). When the staged scan
# reports criticals, compare per-file, per-rule critical counts between HEAD's versions and the staged
# versions, and fail on any increase. Counts, not `--new-only`: that flag also hides a new instance of
# a rule the file already had. UBS_STAGED_STRICT=1 keeps the whole-file result; without HEAD, TMPDIR
# or a parseable report it stays strict.
if [ "$rc" -eq 1 ] && [ "${UBS_STAGED_STRICT:-0}" != "1" ] && [ -n "${TMPDIR:-}" ] \
	&& git rev-parse --verify --quiet HEAD >/dev/null; then
	work="$(mktemp -d "$TMPDIR/ubs-staged.XXXXXX")"
	trap 'rm -rf "$work"' EXIT
	mkdir -p "$work/head" "$work/staged"
	if [ -f .ubsignore ]; then
		cp .ubsignore "$work/head/.ubsignore"
		cp .ubsignore "$work/staged/.ubsignore"
	fi
	git diff --cached --name-only --diff-filter=ACMR | while IFS= read -r path; do
		mkdir -p "$work/head/$(dirname "$path")" "$work/staged/$(dirname "$path")"
		git show ":$path" >"$work/staged/$path"
		git show "HEAD:$path" >"$work/head/$path" 2>/dev/null || rm -f "$work/head/$path"
	done
	# A failed or partial HEAD rescan can only undercount pre-existing criticals, which
	# makes more staged criticals count as new: the safe direction.
	(cd "$work/head" && run_ubs --ci --no-cargo "$config_arg" --format=json . >"$work/head.json" 2>/dev/null) || true
	staged_rc=0
	(cd "$work/staged" && run_ubs --ci --no-cargo "$config_arg" --format=json . >"$work/staged.json" 2>/dev/null) || staged_rc=$?
	echo "ubs-staged: comparing critical counts per file and rule with HEAD's versions of the staged files"
	new_rc=0
	/usr/bin/python3 -I - "$work" "$staged_rc" <<'PY' || new_rc=$?
import collections, json, os, sys
work, staged_rc = sys.argv[1], int(sys.argv[2])
def keep(reason):
    print(f"ubs-staged: {reason}; keeping the whole-file result", file=sys.stderr)
    sys.exit(1)
def criticals(side):
    try:
        with open(os.path.join(work, side + ".json"), encoding="utf-8") as handle:
            report = json.load(handle)
    except (OSError, ValueError):
        if side == "head":
            return collections.Counter()  # no HEAD versions to scan: every staged critical is new
        keep("the staged scan produced no readable report")
    # AK7597 D2: an incomplete staged rescan could miss the criticals that failed the
    # --staged scan; only a complete one (exit 0/1, status ok, no failed module) may compare.
    if side == "staged" and (staged_rc not in (0, 1) or report.get("status") != "ok"
                             or report.get("failed_modules")):
        keep(f"the staged rescan is incomplete (exit {staged_rc}, status {report.get('status')!r})")
    root = os.path.join(work, side)
    counts = collections.Counter()
    for finding in report.get("findings", []):
        if finding.get("severity") == "critical" and not finding.get("suppressed"):
            counts[(os.path.relpath(finding["file"], root), finding["rule_id"])] += 1
    return counts
head, staged = criticals("head"), criticals("staged")
# The --staged scan failed; a comparison that sees no critical cannot explain why
# (for example a warning-only failure), so it may not turn that failure into a pass.
if not staged:
    keep("the staged rescan shows no critical finding to compare")
added = {key: staged[key] - head[key] for key in staged if staged[key] > head[key]}
for (path, rule), count in sorted(added.items()):
    print(f"ubs-staged: new critical: {path} {rule} (+{count})", file=sys.stderr)
if added:
    sys.exit(1)
print(f"ubs-staged: all {sum(staged.values())} critical findings are pre-existing in the staged files; "
      "none is new (UBS_STAGED_STRICT=1 restores the whole-file result)")
PY
	exit "$new_rc"
fi
if [ "$rc" -eq 3 ]; then
	result="$(run_ubs --ci --staged --no-cargo --format=json 2>/dev/null || true)"
	case "$result" in
	*'"result":"no-supported-languages"'* | *'"result": "no-supported-languages"'*)
		echo "ubs-staged: UBS detected no language to scan in the staged files; nothing to check"
		exit 0
		;;
	esac
fi
exit "$rc"
