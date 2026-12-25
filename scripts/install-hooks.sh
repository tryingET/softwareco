#!/usr/bin/env sh
set -eu

repo_root="$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)"
cd "$repo_root"

need_cmd() {
	command -v "$1" >/dev/null 2>&1 || {
		echo "error: missing dependency: $1" >&2
		exit 2
	}
}

need_cmd git

chmod +x \
	"$repo_root/scripts/new-repo-from-copier.sh" \
	"$repo_root/scripts/bootstrap-lane-root.sh" \
	"$repo_root/scripts/rocs.sh" \
	"$repo_root/scripts/check-task-scope-snapshots.sh" \
	"$repo_root/scripts/check-template-ci.sh" \
	"$repo_root/scripts/install-hooks.sh" \
	"$repo_root/scripts/lib/check-template-ak.py" \
	"$repo_root/scripts/lib/run-local-hook.sh" \
	"$repo_root/scripts/ci/smoke.sh" \
	"$repo_root/scripts/ci/full.sh" \
	"$repo_root/.githooks/pre-commit" \
	"$repo_root/.githooks/pre-push" \
	"$repo_root/copier/tpl-agent-repo/scripts/check-task-scope-snapshots.sh" \
	"$repo_root/copier/tpl-agent-repo/scripts/compile-system-prompt.py" \
	"$repo_root/copier/tpl-agent-repo/scripts/lib/propagate_template.py" \
	"$repo_root/copier/tpl-agent-repo/scripts/propagate-template.sh" \
	"$repo_root/copier/tpl-agent-repo/scripts/rocs.sh.j2" \
	"$repo_root/copier/tpl-agent-repo/scripts/ci/smoke.sh" \
	"$repo_root/copier/tpl-agent-repo/scripts/ci/full.sh" \
	"$repo_root/copier/tpl-org-repo/scripts/check-task-scope-snapshots.sh" \
	"$repo_root/copier/tpl-org-repo/scripts/rocs.sh.j2" \
	"$repo_root/copier/tpl-org-repo/scripts/ci/smoke.sh" \
	"$repo_root/copier/tpl-org-repo/scripts/ci/full.sh" \
	"$repo_root/copier/tpl-project-repo/scripts/install-hooks.sh" \
	"$repo_root/copier/tpl-project-repo/.githooks/pre-commit.j2" \
	"$repo_root/copier/tpl-project-repo/scripts/check-task-scope-snapshots.sh" \
	"$repo_root/copier/tpl-project-repo/scripts/rocs.sh.j2" \
	"$repo_root/copier/tpl-project-repo/scripts/ci/smoke.sh" \
	"$repo_root/copier/tpl-project-repo/scripts/ci/fast.sh" \
	"$repo_root/copier/tpl-project-repo/scripts/ci/full.sh" \
	"$repo_root/copier/tpl-monorepo/scripts/install-hooks.sh" \
	"$repo_root/copier/tpl-monorepo/.githooks/pre-commit.j2" \
	"$repo_root/copier/tpl-monorepo/scripts/check-task-scope-snapshots.sh" \
	"$repo_root/copier/tpl-monorepo/scripts/rocs.sh.j2" \
	"$repo_root/copier/tpl-monorepo/scripts/ci/smoke.sh" \
	"$repo_root/copier/tpl-monorepo/scripts/ci/full.sh" \
	"$repo_root/copier/tpl-package/scripts/rocs.sh.j2" \
	"$repo_root/copier/tpl-package/scripts/ci/smoke.sh" \
	"$repo_root/copier/tpl-package/scripts/ci/full.sh"

if git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
	common_dir="$(git rev-parse --path-format=absolute --git-common-dir)"
	current="$(git config --local --get core.hooksPath || true)"
	offline_hooks="$common_dir/softwareco-offline-hooks-v1"
	ubs_chain="$common_dir/ubs-chain-hooks"
	case "$current" in
	.git/*)
		rel_sub="${current#.git/}"
		rel_sub="${rel_sub%/}"
		if [ -d "$common_dir/$rel_sub" ]; then
			target="$common_dir/$rel_sub"
			git config --local core.hooksPath "$target"
			echo "Configured git hooks path (absolute): $target"
		else
			echo "Keeping existing git hooks path: $current"
		fi
		;;
	"" | ".githooks")
		if [ -x "$offline_hooks/pre-commit" ]; then
			git config --local core.hooksPath "$offline_hooks"
			echo "Configured git hooks path (offline chain): $offline_hooks"
		elif [ -x "$ubs_chain/pre-commit" ]; then
			git config --local core.hooksPath "$ubs_chain"
			echo "Configured git hooks path (ubs chain): $ubs_chain"
		else
			git config --local core.hooksPath .githooks
			echo "Configured git hooks path: .githooks"
		fi
		;;
	*)
		echo "Keeping existing git hooks path: $current"
		;;
	esac
else
	echo "warning: not inside a git repository; hook path not configured" >&2
fi

# Company-owned extension point (never touched by template refresh).
"$repo_root/scripts/lib/run-local-hook.sh" local/install-hooks.sh
