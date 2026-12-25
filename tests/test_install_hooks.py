#!/usr/bin/env python3
"""Tests for chain-aware, absolute-path-preserving install-hooks.sh scripts (AK11319)."""
from pathlib import Path
import os
import shutil
import stat
import subprocess
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
ROOT_INSTALLER = REPO_ROOT / "scripts/install-hooks.sh"
TPL_INSTALLERS = (
    REPO_ROOT / "copier/tpl-project-repo/scripts/install-hooks.sh",
    REPO_ROOT / "copier/tpl-monorepo/scripts/install-hooks.sh",
)


def _git(cwd: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    out = subprocess.check_output(["git", "-C", str(cwd), *args], env=env, text=True)
    return out.strip()


def _make_executable(path: Path, body: str = "#!/usr/bin/env sh\nexit 0\n") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    path.chmod(0o755)


def _populate_root_fixture(repo: Path) -> None:
    """Create the minimal executable file layout expected by softwareco/scripts/install-hooks.sh."""
    rel_paths = [
        "scripts/new-repo-from-copier.sh",
        "scripts/bootstrap-lane-root.sh",
        "scripts/rocs.sh",
        "scripts/check-task-scope-snapshots.sh",
        "scripts/check-template-ci.sh",
        "scripts/lib/check-template-ak.py",
        "scripts/lib/run-local-hook.sh",
        "scripts/ci/smoke.sh",
        "scripts/ci/full.sh",
        ".githooks/pre-commit",
        ".githooks/pre-push",
        "copier/tpl-agent-repo/scripts/check-task-scope-snapshots.sh",
        "copier/tpl-agent-repo/scripts/compile-system-prompt.py",
        "copier/tpl-agent-repo/scripts/lib/propagate_template.py",
        "copier/tpl-agent-repo/scripts/propagate-template.sh",
        "copier/tpl-agent-repo/scripts/rocs.sh.j2",
        "copier/tpl-agent-repo/scripts/ci/smoke.sh",
        "copier/tpl-agent-repo/scripts/ci/full.sh",
        "copier/tpl-org-repo/scripts/check-task-scope-snapshots.sh",
        "copier/tpl-org-repo/scripts/rocs.sh.j2",
        "copier/tpl-org-repo/scripts/ci/smoke.sh",
        "copier/tpl-org-repo/scripts/ci/full.sh",
        "copier/tpl-project-repo/scripts/install-hooks.sh",
        "copier/tpl-project-repo/.githooks/pre-commit.j2",
        "copier/tpl-project-repo/scripts/check-task-scope-snapshots.sh",
        "copier/tpl-project-repo/scripts/rocs.sh.j2",
        "copier/tpl-project-repo/scripts/ci/smoke.sh",
        "copier/tpl-project-repo/scripts/ci/fast.sh",
        "copier/tpl-project-repo/scripts/ci/full.sh",
        "copier/tpl-monorepo/scripts/install-hooks.sh",
        "copier/tpl-monorepo/.githooks/pre-commit.j2",
        "copier/tpl-monorepo/scripts/check-task-scope-snapshots.sh",
        "copier/tpl-monorepo/scripts/rocs.sh.j2",
        "copier/tpl-monorepo/scripts/ci/smoke.sh",
        "copier/tpl-monorepo/scripts/ci/full.sh",
        "copier/tpl-package/scripts/rocs.sh.j2",
        "copier/tpl-package/scripts/ci/smoke.sh",
        "copier/tpl-package/scripts/ci/full.sh",
    ]
    for rel in rel_paths:
        _make_executable(repo / rel)
    shutil.copy2(ROOT_INSTALLER, repo / "scripts/install-hooks.sh")
    (repo / "scripts/install-hooks.sh").chmod(0o755)


def _populate_tpl_fixture(repo: Path, installer: Path) -> None:
    _make_executable(repo / ".githooks/pre-commit")
    target = repo / "scripts/install-hooks.sh"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(installer, target)
    target.chmod(0o755)


def _init_git_repo(repo: Path) -> Path:
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "init")
    return Path(_git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))


def _run_installer(worktree: Path) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    return subprocess.run(
        [str(worktree / "scripts/install-hooks.sh")],
        cwd=worktree,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )


class InstallHooksTest(unittest.TestCase):
    def _assert_scenarios(self, populate_fn) -> None:
        with tempfile.TemporaryDirectory(prefix="test-install-hooks-") as tmp:
            base = Path(tmp).resolve()
            repo = base / "repo"
            repo.mkdir()
            populate_fn(repo)
            common = _init_git_repo(repo)
            wt = base / "wt"
            _git(repo, "worktree", "add", "-q", "-b", "feat", str(wt))

            # 1. Fresh repo with no chain configures .githooks (works in main and linked worktree).
            _run_installer(repo)
            self.assertEqual(_git(repo, "config", "--local", "--get", "core.hooksPath"), ".githooks")
            self.assertEqual(
                Path(_git(wt, "rev-parse", "--path-format=absolute", "--git-path", "hooks/pre-commit")),
                wt / ".githooks/pre-commit",
            )

            # 2. Relative .git/ubs-chain-hooks is upgraded to absolute <common>/ubs-chain-hooks.
            chain_dir = common / "ubs-chain-hooks"
            _make_executable(chain_dir / "pre-commit")
            _git(repo, "config", "--local", "core.hooksPath", ".git/ubs-chain-hooks")
            _run_installer(repo)
            self.assertEqual(_git(repo, "config", "--local", "--get", "core.hooksPath"), str(chain_dir))
            self.assertEqual(
                Path(_git(wt, "rev-parse", "--path-format=absolute", "--git-path", "hooks/pre-commit")),
                chain_dir / "pre-commit",
            )

            # 3. Re-running from a linked worktree preserves absolute <common>/ubs-chain-hooks.
            _run_installer(wt)
            self.assertEqual(_git(wt, "config", "--local", "--get", "core.hooksPath"), str(chain_dir))

            # 4. Previously clobbered .githooks (or unset) restores absolute <common>/ubs-chain-hooks.
            _git(repo, "config", "--local", "core.hooksPath", ".githooks")
            _run_installer(repo)
            self.assertEqual(_git(repo, "config", "--local", "--get", "core.hooksPath"), str(chain_dir))

            _git(repo, "config", "--local", "--unset", "core.hooksPath")
            _run_installer(wt)
            self.assertEqual(_git(repo, "config", "--local", "--get", "core.hooksPath"), str(chain_dir))

            # 5. Installed softwareco-offline-hooks-v1 is preserved and takes precedence when unset/.githooks.
            offline_dir = common / "softwareco-offline-hooks-v1"
            _make_executable(offline_dir / "pre-commit")
            _git(repo, "config", "--local", "core.hooksPath", str(offline_dir))
            _run_installer(repo)
            self.assertEqual(_git(repo, "config", "--local", "--get", "core.hooksPath"), str(offline_dir))

            _git(repo, "config", "--local", "core.hooksPath", ".githooks")
            _run_installer(repo)
            self.assertEqual(_git(repo, "config", "--local", "--get", "core.hooksPath"), str(offline_dir))

            # 6. Custom hooksPath is never overwritten.
            custom_dir = base / "custom-hooks"
            _make_executable(custom_dir / "pre-commit")
            _git(repo, "config", "--local", "core.hooksPath", str(custom_dir))
            _run_installer(repo)
            self.assertEqual(_git(repo, "config", "--local", "--get", "core.hooksPath"), str(custom_dir))

    def test_root_install_hooks_sh(self) -> None:
        self._assert_scenarios(_populate_root_fixture)

    def test_template_install_hooks_sh(self) -> None:
        for installer in TPL_INSTALLERS:
            with self.subTest(installer=str(installer)):
                self._assert_scenarios(lambda repo, src=installer: _populate_tpl_fixture(repo, src))
                # Verify executable bit is preserved on template installer scripts.
                self.assertTrue(bool(installer.stat().st_mode & stat.S_IXUSR))


if __name__ == "__main__":
    unittest.main()
