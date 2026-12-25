#!/usr/bin/env sh
# Point this repository's git hooks at .githooks (staged-file UBS pre-commit).
set -eu
repo_root="$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd -P)"
chmod +x "$repo_root/.githooks/pre-commit" 2>/dev/null || true
toplevel="$(git -C "$repo_root" rev-parse --show-toplevel 2>/dev/null || true)"
toplevel_real=""
[ -z "$toplevel" ] || toplevel_real="$(CDPATH='' cd -- "$toplevel" && pwd -P)"
if [ -n "$toplevel_real" ] && [ "$toplevel_real" = "$repo_root" ]; then
	common_dir="$(git -C "$repo_root" rev-parse --path-format=absolute --git-common-dir)"
	current="$(git -C "$repo_root" config --local --get core.hooksPath || true)"
	offline_hooks="$common_dir/softwareco-offline-hooks-v1"
	ubs_chain="$common_dir/ubs-chain-hooks"
	case "$current" in
	.git/*)
		rel_sub="${current#.git/}"
		rel_sub="${rel_sub%/}"
		if [ -d "$common_dir/$rel_sub" ]; then
			target="$common_dir/$rel_sub"
			git -C "$repo_root" config --local core.hooksPath "$target"
			echo "Configured git hooks path (absolute): $target"
		else
			echo "Keeping existing git hooks path: $current"
		fi
		;;
	"" | ".githooks")
		if [ -x "$offline_hooks/pre-commit" ]; then
			git -C "$repo_root" config --local core.hooksPath "$offline_hooks"
			echo "Configured git hooks path (offline chain): $offline_hooks"
		elif [ -x "$ubs_chain/pre-commit" ]; then
			git -C "$repo_root" config --local core.hooksPath "$ubs_chain"
			echo "Configured git hooks path (ubs chain): $ubs_chain"
		else
			git -C "$repo_root" config --local core.hooksPath .githooks
			echo "Configured git hooks path: .githooks"
		fi
		;;
	*)
		# Template refreshes rerun this task; never replace a hooks path the repo chose itself.
		echo "Keeping existing git hooks path: $current (run: git config core.hooksPath .githooks to switch)"
		;;
	esac
else
	echo "warning: $repo_root is not the root of its own git repository; hook path not configured" >&2
fi
