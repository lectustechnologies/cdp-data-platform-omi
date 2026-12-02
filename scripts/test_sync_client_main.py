#!/usr/bin/env python3
"""Isolated temporary-repository tests for scripts/sync_client_main.py."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from git_test_env import clean_git_env
import sync_client_main as sync_mod


GIT_ISOLATION = [
    "-c",
    "commit.gpgsign=false",
    "-c",
    "maintenance.auto=false",
    "-c",
    "gc.auto=0",
]


def publish_bundle(repo: Path, bundle_path: Path, branch: str = "main") -> None:
    """Export `branch` from an isolated repo into a bundle acting as remote storage."""
    git(repo, "bundle", "create", str(bundle_path), branch)


def git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    cmd = ["git", *GIT_ISOLATION, *args]
    proc = subprocess.run(
        cmd,
        cwd=cwd,
        env=clean_git_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    if check and proc.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} failed in {cwd} (exit {proc.returncode}):\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return proc


def init_repo(path: Path, *, branch: str = "main") -> None:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", f"--initial-branch={branch}")
    git(path, "config", "user.email", "test@example.com")
    git(path, "config", "user.name", "Sync Test")


def write_and_commit(repo: Path, files: dict[str, str], message: str) -> str:
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", message)
    return git(repo, "rev-parse", "HEAD").stdout.strip()


def delete_and_commit(repo: Path, paths: list[str], message: str) -> str:
    for rel in paths:
        git(repo, "rm", "-f", rel)
    git(repo, "commit", "-m", message)
    return git(repo, "rev-parse", "HEAD").stdout.strip()


class SelectiveClientToMainSyncTests(unittest.TestCase):
    """Verify selective sync directly into our `main` branch across all scenarios."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory(prefix="omi-sync-test-")
        self.root = Path(self.tmpdir.name)

        self.client_remote_bundle = self.root / "client_remote.bundle"
        self.client_work = self.root / "client_work"
        self.origin_remote_bundle = self.root / "origin_remote.bundle"
        self.fork_work = self.root / "fork_work"
        self.local_repo = self.root / "local_repo"

        init_repo(self.client_work)
        init_repo(self.fork_work)
        init_repo(self.local_repo)

        # Common ancestor commit shared by Client and Fork
        self.base_files = {
            "README.md": "# Omi\nline a\nline b\nline c\nline d\n",
            "app/config.py": "line1 = 1\nline2 = 2\nline3 = 3\nline4 = 4\nline5 = 5\n",
            "shared/common.py": "a = 1\nb = 2\nc = 3\nd = 4\ne = 5\nf = 6\n",
            "shared/keep_me.py": "def helper():\n    return 'keep'\n",
            "shared/conflict.py": "mode = 'base'\ntimeout = 10\n",
        }
        write_and_commit(self.client_work, self.base_files, "chore: initial common ancestor")
        publish_bundle(self.client_work, self.client_remote_bundle)
        publish_bundle(self.client_work, self.origin_remote_bundle)

        # Fork customizes top of shared/common.py on origin/main
        git(self.fork_work, "remote", "add", "origin", str(self.origin_remote_bundle))
        git(self.fork_work, "fetch", "--no-tags", "origin", "main")
        git(self.fork_work, "reset", "--hard", "origin/main")
        write_and_commit(
            self.fork_work,
            {
                "shared/common.py": "a = 100  # fork custom\nb = 2\nc = 3\nd = 4\ne = 5\nf = 6\n",
                "fork_only.txt": "private config\n",
            },
            "feat: fork customization on main",
        )
        publish_bundle(self.fork_work, self.origin_remote_bundle)

        # Developer local repo synced to origin/main, currently on a feature branch
        git(self.local_repo, "remote", "add", "origin", str(self.origin_remote_bundle))
        git(self.local_repo, "fetch", "--no-tags", "origin", "main")
        git(self.local_repo, "reset", "--hard", "origin/main")
        git(self.local_repo, "checkout", "-b", "feature/other-work")
        write_and_commit(
            self.local_repo,
            {"feature_branch_only.txt": "feature work\n"},
            "chore: separate feature branch work",
        )

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def run_cli(self, *extra_args: str) -> subprocess.CompletedProcess[str]:
        script = SCRIPTS_DIR / "sync_client_main.py"
        cmd = [
            sys.executable,
            str(script),
            "--repo-root",
            str(self.local_repo),
            "--client-url",
            str(self.client_remote_bundle),
            *extra_args,
        ]
        return subprocess.run(
            cmd,
            cwd=self.local_repo,
            env=clean_git_env(),
            capture_output=True,
            text=True,
            check=False,
        )

    def push_client_changes(self) -> None:
        write_and_commit(
            self.client_work,
            {
                # Existing file modified solely by Client (Test 1)
                "app/config.py": "line1 = 1\nline2 = 20\nline3 = 3\nline4 = 4\nline5 = 5\n",
                # Existing file modified at BOTTOM by Client while fork main modified TOP (Test 5)
                "shared/common.py": "a = 1\nb = 2\nc = 3\nd = 4\ne = 5\nf = 600  # upstream fix\n",
                # New Client file in existing dir (Test 2)
                "app/client_only.py": "client_new = True\n",
                # New Client folder + nested files (Test 3)
                "new_client_module/service.py": "def run(): pass\n",
                "new_client_module/sub/util.py": "UTIL = 1\n",
            },
            "feat: upstream feature and bugfix",
        )
        # Client deletes an existing file (Test 4)
        delete_and_commit(self.client_work, ["shared/keep_me.py"], "chore: upstream delete keep_me")
        publish_bundle(self.client_work, self.client_remote_bundle)

    def test_1_to_5_and_9_syncs_into_main_not_feature_branch_and_is_idempotent(self) -> None:
        self.push_client_changes()
        feature_sha_before = git(self.local_repo, "rev-parse", "feature/other-work").stdout.strip()

        # Run while started on feature/other-work -> must switch to main and update main ONLY
        proc = self.run_cli("--json")
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        data = json.loads(proc.stdout)

        self.assertEqual(git(self.local_repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip(), "main")
        self.assertEqual(data["started_on_branch"], "feature/other-work")
        self.assertEqual(data["applied_to_branch"], "main")
        self.assertEqual(data["client_commits_count"], 2)
        self.assertEqual(sorted(data["files_successfully_merged"]), ["app/config.py", "shared/common.py"])
        self.assertIn("app/client_only.py", data["new_client_files_skipped"])
        self.assertEqual(data["new_client_folders_skipped"], ["new_client_module"])
        self.assertEqual(data["deleted_files_skipped"], ["shared/keep_me.py"])
        self.assertEqual(data["merge_conflicts"], [])

        # Feature branch remained completely untouched
        self.assertEqual(
            git(self.local_repo, "rev-parse", "feature/other-work").stdout.strip(),
            feature_sha_before,
        )
        self.assertFalse((self.local_repo / "feature_branch_only.txt").exists())

        # Test 1: Existing file modified by Client -> integrated on main
        self.assertEqual(
            (self.local_repo / "app/config.py").read_text(encoding="utf-8"),
            "line1 = 1\nline2 = 20\nline3 = 3\nline4 = 4\nline5 = 5\n",
        )
        # Test 2 & 3: New Client file & folder NOT created on main
        self.assertFalse((self.local_repo / "app/client_only.py").exists())
        self.assertFalse((self.local_repo / "new_client_module").exists())
        # Test 4: File deleted by Client is preserved on main
        self.assertTrue((self.local_repo / "shared/keep_me.py").exists())
        # Test 5: Both main branches modified different lines -> both preserved
        self.assertEqual(
            (self.local_repo / "shared/common.py").read_text(encoding="utf-8"),
            "a = 100  # fork custom\nb = 2\nc = 3\nd = 4\ne = 5\nf = 600  # upstream fix\n",
        )
        # origin untouched & client-upstream push disabled
        self.assertEqual(
            git(self.local_repo, "remote", "get-url", "origin").stdout.strip(),
            str(self.origin_remote_bundle),
        )
        self.assertEqual(
            git(self.local_repo, "remote", "get-url", "--push", "client-upstream").stdout.strip(),
            "no_push",
        )

        # Test 9: Commit synced changes on main and re-run -> idempotent (no duplicate edits)
        git(self.local_repo, "add", "-A")
        git(self.local_repo, "commit", "-m", "chore: integrate selective client sync")
        before_common = (self.local_repo / "shared/common.py").read_text(encoding="utf-8")

        rerun = self.run_cli("--json")
        self.assertEqual(rerun.returncode, 0, msg=rerun.stderr)
        rerun_data = json.loads(rerun.stdout)
        self.assertEqual(rerun_data["files_successfully_merged"], [])
        self.assertEqual(sorted(rerun_data["files_already_up_to_date"]), ["app/config.py", "shared/common.py"])
        self.assertEqual((self.local_repo / "shared/common.py").read_text(encoding="utf-8"), before_common)
        self.assertEqual(git(self.local_repo, "status", "--porcelain").stdout.strip(), "")

    def test_6_overlapping_edits_on_main_report_conflict_without_overwriting(self) -> None:
        # Modify same line on fork origin/main and client main
        write_and_commit(
            self.fork_work,
            {"shared/conflict.py": "mode = 'our-fork'\ntimeout = 10\n"},
            "feat: fork conflict line on main",
        )
        publish_bundle(self.fork_work, self.origin_remote_bundle)

        write_and_commit(
            self.client_work,
            {
                "shared/conflict.py": "mode = 'client-upstream'\ntimeout = 10\n",
                "app/config.py": "line1 = 1\nline2 = 99\nline3 = 3\nline4 = 4\nline5 = 5\n",
            },
            "fix: client mode and config",
        )
        publish_bundle(self.client_work, self.client_remote_bundle)

        proc = self.run_cli("--json")
        self.assertEqual(proc.returncode, sync_mod.EXIT_CONFLICTS, msg=proc.stderr)
        data = json.loads(proc.stdout)

        self.assertEqual(git(self.local_repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip(), "main")
        self.assertEqual(data["files_successfully_merged"], ["app/config.py"])
        self.assertEqual(len(data["merge_conflicts"]), 1)
        self.assertEqual(data["merge_conflicts"][0]["path"], "shared/conflict.py")
        # Conflicted file on main must NOT be overwritten
        self.assertEqual(
            (self.local_repo / "shared/conflict.py").read_text(encoding="utf-8"),
            "mode = 'our-fork'\ntimeout = 10\n",
        )

    def test_7_uncommitted_changes_stop_safely(self) -> None:
        self.push_client_changes()
        # Dirty file on feature/other-work -> live run must block without switching to main
        (self.local_repo / "app/config.py").write_text("dirty = True\n", encoding="utf-8")

        proc = self.run_cli()
        self.assertEqual(proc.returncode, sync_mod.EXIT_ERROR)
        self.assertIn("uncommitted", proc.stderr.lower())
        self.assertEqual(
            git(self.local_repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip(),
            "feature/other-work",
        )
        self.assertEqual((self.local_repo / "app/config.py").read_text(encoding="utf-8"), "dirty = True\n")

    def test_8_dry_run_previews_main_without_switching_branches_or_modifying_files(self) -> None:
        self.push_client_changes()
        before_config = (self.local_repo / "app/config.py").read_text(encoding="utf-8")

        proc = self.run_cli("--dry-run")
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("DRY RUN", proc.stdout)
        self.assertIn("Target Main Branch      : main", proc.stdout)
        self.assertIn("app/config.py", proc.stdout)
        self.assertIn("shared/common.py", proc.stdout)
        # Still on original feature branch, working tree clean
        self.assertEqual(
            git(self.local_repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip(),
            "feature/other-work",
        )
        self.assertEqual((self.local_repo / "app/config.py").read_text(encoding="utf-8"), before_config)
        self.assertEqual(git(self.local_repo, "status", "--porcelain").stdout.strip(), "")

    def test_diverged_local_main_stops_safely_without_resetting(self) -> None:
        self.push_client_changes()
        # Create a diverged commit on local main AND a different commit on origin/main
        git(self.local_repo, "checkout", "main")
        write_and_commit(self.local_repo, {"local_only_main.txt": "diverged\n"}, "chore: local main diverge")
        write_and_commit(self.fork_work, {"fork_only.txt": "remote main\n"}, "chore: remote main advance")
        publish_bundle(self.fork_work, self.origin_remote_bundle)

        proc = self.run_cli()
        self.assertEqual(proc.returncode, sync_mod.EXIT_ERROR)
        self.assertIn("diverged", proc.stderr.lower())
        self.assertTrue((self.local_repo / "local_only_main.txt").exists())

    def test_upstream_rename_does_not_create_client_only_path(self) -> None:
        git(self.client_work, "mv", "README.md", "README_CLIENT.md")
        write_and_commit(
            self.client_work,
            {"README_CLIENT.md": "# Omi Updated\nline a\nline b\nline c\nline d\n"},
            "docs: rename README",
        )
        publish_bundle(self.client_work, self.client_remote_bundle)

        proc = self.run_cli("--json")
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        data = json.loads(proc.stdout)

        self.assertEqual(git(self.local_repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip(), "main")
        self.assertFalse((self.local_repo / "README_CLIENT.md").exists())
        self.assertTrue((self.local_repo / "README.md").exists())
        review_paths = {item["path"] for item in data["files_requiring_manual_review"]}
        self.assertIn("README.md", review_paths)


if __name__ == "__main__":
    unittest.main(verbosity=2)
