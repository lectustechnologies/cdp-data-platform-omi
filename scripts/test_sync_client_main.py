#!/usr/bin/env python3
"""Isolated temporary-repository tests for scripts/sync_client_main.py."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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


def init_bare_repo(path: Path, *, branch: str = "main") -> None:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "--bare", f"--initial-branch={branch}")


def publish_origin(repo: Path, origin_repo: Path, branch: str = "main") -> None:
    """Push `branch` from `repo` to the isolated bare `origin` repository."""
    git(repo, "push", "--force", str(origin_repo), f"refs/heads/{branch}:refs/heads/{branch}")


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


def git_mode(repo: Path, rel_path: str) -> str:
    """Return the staged Git index mode (`100644`, `100755`, etc.) for `rel_path`."""
    out = git(repo, "ls-files", "-s", "--", rel_path).stdout.strip()
    return out.split()[0] if out else ""


def branch_file_text(repo: Path, branch: str, rel_path: str) -> str:
    """Read a file's text content directly from `refs/heads/<branch>`."""
    return git(repo, "show", f"refs/heads/{branch}:{rel_path}").stdout


def branch_file_bytes(repo: Path, branch: str, rel_path: str) -> bytes:
    """Read raw bytes directly from `refs/heads/<branch>` without CRLF translation."""
    proc = subprocess.run(
        ["git", *GIT_ISOLATION, "cat-file", "blob", f"refs/heads/{branch}:{rel_path}"],
        cwd=repo,
        env=clean_git_env(),
        capture_output=True,
        check=True,
    )
    return proc.stdout


def branch_has_path(repo: Path, branch: str, rel_path: str) -> bool:
    """Return True if `rel_path` exists in `refs/heads/<branch>`."""
    return bool(git(repo, "ls-tree", "-r", f"refs/heads/{branch}", "--", rel_path).stdout.strip())


def branch_mode(repo: Path, branch: str, rel_path: str) -> str:
    """Return the Git tree mode (`100644`, `100755`, etc.) on `refs/heads/<branch>`."""
    out = git(repo, "ls-tree", f"refs/heads/{branch}", "--", rel_path).stdout.strip()
    return out.split()[0] if out else ""


class SelectiveClientToMainSyncTests(unittest.TestCase):
    """Verify selective Client sync onto dedicated sync branches across all scenarios."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory(prefix="omi-sync-test-")
        self.root = Path(self.tmpdir.name)

        self.client_remote_bundle = self.root / "client_remote.bundle"
        self.client_work = self.root / "client_work"
        self.origin_remote_repo = self.root / "origin_remote.git"
        self.fork_work = self.root / "fork_work"
        self.local_repo = self.root / "local_repo"

        init_repo(self.client_work)
        init_bare_repo(self.origin_remote_repo)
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
        git(self.client_work, "bundle", "create", str(self.client_remote_bundle), "main")
        publish_origin(self.client_work, self.origin_remote_repo)

        # Fork customizes top of shared/common.py on origin/main
        git(self.fork_work, "remote", "add", "origin", str(self.origin_remote_repo))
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
        publish_origin(self.fork_work, self.origin_remote_repo)

        # Developer local repo synced to origin/main, currently on a feature branch
        git(self.local_repo, "remote", "add", "origin", str(self.origin_remote_repo))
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
        git(self.client_work, "bundle", "create", str(self.client_remote_bundle), "main")

    def test_1_to_5_and_9_syncs_onto_new_sync_branch_not_local_main_and_is_idempotent(self) -> None:
        self.push_client_changes()
        feature_sha_before = git(self.local_repo, "rev-parse", "feature/other-work").stdout.strip()
        local_main_sha_before = git(self.local_repo, "rev-parse", "refs/heads/main").stdout.strip()

        # Run while started on feature/other-work -> must create a new sync branch from origin/main
        proc = self.run_cli("--sync-branch", "sync/test-run-1", "--json")
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        data = json.loads(proc.stdout)

        # Main working tree MUST remain on original feature branch (never switched to sync branch)
        self.assertEqual(
            git(self.local_repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip(),
            "feature/other-work",
        )
        self.assertTrue((self.local_repo / "feature_branch_only.txt").exists())
        self.assertEqual(data["started_on_branch"], "feature/other-work")
        self.assertEqual(data["applied_to_branch"], "sync/test-run-1")
        self.assertEqual(data["sync_branch"], "sync/test-run-1")
        self.assertEqual(data["client_commits_count"], 2)
        self.assertEqual(sorted(data["files_successfully_merged"]), ["app/config.py", "shared/common.py"])
        self.assertIn("app/client_only.py", data["new_client_files_skipped"])
        self.assertEqual(data["new_client_folders_skipped"], ["new_client_module"])
        self.assertEqual(data["deleted_files_skipped"], ["shared/keep_me.py"])
        self.assertEqual(data["merge_conflicts"], [])
        self.assertTrue(data["suggested_commit_message"])
        self.assertTrue(data["suggested_pr_title"])
        self.assertIn("sync/test-run-1", data["suggested_pr_body"])

        # Local `main` and started feature branch remained completely untouched
        self.assertEqual(
            git(self.local_repo, "rev-parse", "refs/heads/main").stdout.strip(),
            local_main_sha_before,
        )
        self.assertEqual(
            git(self.local_repo, "rev-parse", "feature/other-work").stdout.strip(),
            feature_sha_before,
        )
        # Main working directory files were NOT modified by the sync
        self.assertEqual(
            (self.local_repo / "app/config.py").read_text(encoding="utf-8"),
            "line1 = 1\nline2 = 2\nline3 = 3\nline4 = 4\nline5 = 5\n",
        )

        # Test 1: Existing file modified by Client -> integrated on sync branch
        self.assertEqual(
            branch_file_text(self.local_repo, "sync/test-run-1", "app/config.py"),
            "line1 = 1\nline2 = 20\nline3 = 3\nline4 = 4\nline5 = 5\n",
        )
        # Test 2 & 3: New Client file & folder NOT created on sync branch
        self.assertFalse(branch_has_path(self.local_repo, "sync/test-run-1", "app/client_only.py"))
        self.assertFalse(branch_has_path(self.local_repo, "sync/test-run-1", "new_client_module"))
        # Test 4: File deleted by Client is preserved on sync branch
        self.assertTrue(branch_has_path(self.local_repo, "sync/test-run-1", "shared/keep_me.py"))
        # Test 5: Both branches modified different lines -> both preserved
        self.assertEqual(
            branch_file_text(self.local_repo, "sync/test-run-1", "shared/common.py"),
            "a = 100  # fork custom\nb = 2\nc = 3\nd = 4\ne = 5\nf = 600  # upstream fix\n",
        )
        # Changes are automatically committed on sync branch and pushed to origin/<sync_branch>
        self.assertEqual(git(self.local_repo, "status", "--porcelain").stdout.strip(), "")
        self.assertEqual(data["commit_status"], "committed")
        self.assertEqual(data["commit_message"], data["suggested_commit_message"])
        self.assertEqual(
            data["commit_hash"],
            git(self.local_repo, "rev-parse", "refs/heads/sync/test-run-1").stdout.strip(),
        )
        self.assertEqual(data["push_status"], "pushed")
        self.assertEqual(data["push_error"], "")
        self.assertEqual(
            git(self.origin_remote_repo, "rev-parse", "refs/heads/sync/test-run-1").stdout.strip(),
            data["commit_hash"],
        )
        # Temporary worktree was cleanly removed
        self.assertEqual(len(git(self.local_repo, "worktree", "list", "--porcelain").stdout.strip().split("\n\n")), 1)
        # origin/main was NOT modified
        self.assertEqual(
            git(self.origin_remote_repo, "rev-parse", "refs/heads/main").stdout.strip(),
            local_main_sha_before,
        )
        # origin untouched & client-upstream push disabled
        self.assertEqual(
            git(self.local_repo, "remote", "get-url", "origin").stdout.strip(),
            str(self.origin_remote_repo),
        )
        self.assertEqual(
            git(self.local_repo, "remote", "get-url", "--push", "client-upstream").stdout.strip(),
            "no_push",
        )

        # Test 9: Simulate merged sync PR landing on origin/main and re-run -> idempotent (no empty commit/push)
        git(self.fork_work, "fetch", "origin", "sync/test-run-1")
        git(self.fork_work, "merge", "--no-edit", "FETCH_HEAD")
        publish_origin(self.fork_work, self.origin_remote_repo)
        before_common = (self.local_repo / "shared/common.py").read_text(encoding="utf-8")

        rerun = self.run_cli("--sync-branch", "sync/test-run-2", "--json")
        self.assertEqual(rerun.returncode, 0, msg=rerun.stderr)
        rerun_data = json.loads(rerun.stdout)
        self.assertEqual(
            git(self.local_repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip(),
            "feature/other-work",
        )
        self.assertEqual(rerun_data["files_successfully_merged"], [])
        self.assertEqual(
            sorted(rerun_data["files_already_up_to_date"]),
            ["app/config.py", "shared/common.py"],
        )
        self.assertEqual(rerun_data["commit_hash"], "")
        self.assertEqual(rerun_data["commit_status"], "skipped (no changes)")
        self.assertEqual(rerun_data["push_status"], "skipped (no changes)")
        self.assertNotEqual(
            git(self.origin_remote_repo, "rev-parse", "--verify", "refs/heads/sync/test-run-2", check=False).returncode,
            0,
        )
        self.assertEqual((self.local_repo / "shared/common.py").read_text(encoding="utf-8"), before_common)
        self.assertEqual(git(self.local_repo, "status", "--porcelain").stdout.strip(), "")
        self.assertEqual(
            git(self.local_repo, "rev-parse", "refs/heads/main").stdout.strip(),
            local_main_sha_before,
        )
        self.assertEqual(len(git(self.local_repo, "worktree", "list", "--porcelain").stdout.strip().split("\n\n")), 1)

    def test_6_overlapping_edits_report_conflict_without_overwriting(self) -> None:
        local_main_sha_before = git(self.local_repo, "rev-parse", "refs/heads/main").stdout.strip()
        # Modify same line on fork origin/main and client main
        write_and_commit(
            self.fork_work,
            {"shared/conflict.py": "mode = 'our-fork'\ntimeout = 10\n"},
            "feat: fork conflict line on main",
        )
        publish_origin(self.fork_work, self.origin_remote_repo)

        write_and_commit(
            self.client_work,
            {
                "shared/conflict.py": "mode = 'client-upstream'\ntimeout = 10\n",
                "app/config.py": "line1 = 1\nline2 = 99\nline3 = 3\nline4 = 4\nline5 = 5\n",
            },
            "fix: client mode and config",
        )
        git(self.client_work, "bundle", "create", str(self.client_remote_bundle), "main")

        proc = self.run_cli("--sync-branch", "sync/conflict-check", "--json")
        self.assertEqual(proc.returncode, sync_mod.EXIT_CONFLICTS, msg=proc.stderr)
        data = json.loads(proc.stdout)

        self.assertEqual(
            git(self.local_repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip(),
            "feature/other-work",
        )
        self.assertEqual(
            git(self.local_repo, "rev-parse", "refs/heads/main").stdout.strip(),
            local_main_sha_before,
        )
        self.assertEqual(data["files_successfully_merged"], ["app/config.py"])
        self.assertEqual(len(data["merge_conflicts"]), 1)
        self.assertEqual(data["merge_conflicts"][0]["path"], "shared/conflict.py")
        # Conflicted file on sync branch must NOT be overwritten, and nothing committed/pushed
        self.assertEqual(
            branch_file_text(self.local_repo, "sync/conflict-check", "shared/conflict.py"),
            "mode = 'our-fork'\ntimeout = 10\n",
        )
        self.assertEqual(data["commit_hash"], "")
        self.assertEqual(data["commit_status"], "skipped (merge conflicts)")
        self.assertEqual(data["push_status"], "skipped (merge conflicts)")
        self.assertNotEqual(
            git(self.origin_remote_repo, "rev-parse", "--verify", "refs/heads/sync/conflict-check", check=False).returncode,
            0,
        )
        self.assertEqual(len(git(self.local_repo, "worktree", "list", "--porcelain").stdout.strip().split("\n\n")), 1)

    def test_7_uncommitted_changes_in_main_worktree_are_preserved_and_not_staged(self) -> None:
        self.push_client_changes()
        # Dirty tracked + untracked files on feature/other-work must remain untouched & unstaged
        (self.local_repo / "app/config.py").write_text("dirty = True\n", encoding="utf-8")
        (self.local_repo / "user_untracked.txt").write_text("keep me\n", encoding="utf-8")

        proc = self.run_cli("--sync-branch", "sync/isolated-with-dirty-main", "--json")
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        data = json.loads(proc.stdout)

        self.assertEqual(
            git(self.local_repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip(),
            "feature/other-work",
        )
        self.assertEqual((self.local_repo / "app/config.py").read_text(encoding="utf-8"), "dirty = True\n")
        self.assertEqual((self.local_repo / "user_untracked.txt").read_text(encoding="utf-8"), "keep me\n")
        self.assertEqual(data["commit_status"], "committed")
        self.assertEqual(data["push_status"], "pushed")
        # User's unrelated dirty/untracked files were NOT committed on the sync branch
        self.assertFalse(branch_has_path(self.local_repo, "sync/isolated-with-dirty-main", "user_untracked.txt"))
        self.assertEqual(
            branch_file_text(self.local_repo, "sync/isolated-with-dirty-main", "app/config.py"),
            "line1 = 1\nline2 = 20\nline3 = 3\nline4 = 4\nline5 = 5\n",
        )

    def test_8_dry_run_previews_sync_without_switching_branches_or_modifying_files(self) -> None:
        self.push_client_changes()
        before_config = (self.local_repo / "app/config.py").read_text(encoding="utf-8")
        local_main_sha_before = git(self.local_repo, "rev-parse", "refs/heads/main").stdout.strip()

        proc = self.run_cli("--dry-run")
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("DRY RUN", proc.stdout)
        self.assertIn("Sync Branch             : sync/client-main-", proc.stdout)
        self.assertIn("app/config.py", proc.stdout)
        self.assertIn("shared/common.py", proc.stdout)
        # Still on original feature branch, working tree clean, local main untouched
        self.assertEqual(
            git(self.local_repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip(),
            "feature/other-work",
        )
        self.assertEqual(
            git(self.local_repo, "rev-parse", "refs/heads/main").stdout.strip(),
            local_main_sha_before,
        )
        self.assertEqual((self.local_repo / "app/config.py").read_text(encoding="utf-8"), before_config)
        self.assertEqual(git(self.local_repo, "status", "--porcelain").stdout.strip(), "")
        self.assertIn("skipped (dry-run)", proc.stdout)

    def test_sync_branch_validation_and_local_main_stays_untouched_when_diverged(self) -> None:
        self.push_client_changes()
        # Diverge local `main` from `origin/main` - sync branch from origin/main must NOT touch local main
        git(self.local_repo, "checkout", "main")
        diverged_main_sha = write_and_commit(
            self.local_repo, {"local_only_main.txt": "diverged\n"}, "chore: local main diverge"
        )
        write_and_commit(self.fork_work, {"fork_only.txt": "remote main\n"}, "chore: remote main advance")
        publish_origin(self.fork_work, self.origin_remote_repo)

        # Explicitly passing `--sync-branch main` must fail safely
        bad_main = self.run_cli("--sync-branch", "main")
        self.assertEqual(bad_main.returncode, sync_mod.EXIT_ERROR)
        self.assertIn("disabled", bad_main.stderr.lower())

        # Valid auto-generated or explicit sync branch branches cleanly from origin/main
        ok_proc = self.run_cli("--json")
        self.assertEqual(ok_proc.returncode, 0, msg=ok_proc.stderr)
        data = json.loads(ok_proc.stdout)
        self.assertTrue(data["sync_branch"].startswith("sync/client-main-"))
        # Main working tree remained on `main` (never switched to the sync branch)
        self.assertEqual(
            git(self.local_repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip(),
            "main",
        )
        # Re-passing existing branch name fails cleanly
        dup_proc = self.run_cli("--sync-branch", data["sync_branch"], "--dry-run")
        self.assertEqual(dup_proc.returncode, sync_mod.EXIT_ERROR)
        self.assertIn("already exists", dup_proc.stderr.lower())

        # Local `main` still points to the untouched diverged commit
        self.assertEqual(
            git(self.local_repo, "rev-parse", "refs/heads/main").stdout.strip(),
            diverged_main_sha,
        )
        self.assertTrue((self.local_repo / "local_only_main.txt").exists())
        self.assertFalse(branch_has_path(self.local_repo, data["sync_branch"], "local_only_main.txt"))

    def test_upstream_rename_when_destination_missing_in_fork_flags_manual_review(self) -> None:
        git(self.client_work, "mv", "README.md", "README_CLIENT.md")
        write_and_commit(
            self.client_work,
            {"README_CLIENT.md": "# Omi Updated\nline a\nline b\nline c\nline d\n"},
            "docs: rename README",
        )
        git(self.client_work, "bundle", "create", str(self.client_remote_bundle), "main")

        proc = self.run_cli("--sync-branch", "sync/rename-missing", "--json")
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        data = json.loads(proc.stdout)

        self.assertEqual(
            git(self.local_repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip(),
            "feature/other-work",
        )
        self.assertFalse(branch_has_path(self.local_repo, "sync/rename-missing", "README_CLIENT.md"))
        self.assertTrue(branch_has_path(self.local_repo, "sync/rename-missing", "README.md"))
        review_pairs = {(item["path"], item.get("dst_path")) for item in data["files_requiring_manual_review"]}
        self.assertIn(("README.md", "README_CLIENT.md"), review_pairs)
        self.assertNotIn("README_CLIENT.md", data["new_client_files_skipped"])

    def test_rename_conflict_when_destination_exists_in_fork_preserves_both_files(self) -> None:
        # Add a multi-line file shared with upstream so `git diff -M` detects a true rename (R)
        base_doc = "\n".join(f"shared paragraph line {i}" for i in range(1, 20)) + "\n"
        write_and_commit(
            self.client_work,
            {"shared/original_doc.txt": base_doc},
            "chore: add shared original doc",
        )
        git(self.client_work, "bundle", "create", str(self.client_remote_bundle), "main")
        git(self.fork_work, "pull", "--no-edit", str(self.client_remote_bundle), "main")
        publish_origin(self.fork_work, self.origin_remote_repo)

        # Upstream renames shared/original_doc.txt -> fork_only.txt (which already exists in our fork)
        git(self.client_work, "mv", "shared/original_doc.txt", "fork_only.txt")
        write_and_commit(
            self.client_work,
            {"fork_only.txt": base_doc + "upstream appended line\n"},
            "docs: rename original_doc to fork_only",
        )
        git(self.client_work, "bundle", "create", str(self.client_remote_bundle), "main")

        proc = self.run_cli("--sync-branch", "sync/rename-conflict", "--json")
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        data = json.loads(proc.stdout)

        # Both fork files on the sync branch must remain untouched
        self.assertEqual(
            branch_file_text(self.local_repo, "sync/rename-conflict", "fork_only.txt"),
            "private config\n",
        )
        self.assertEqual(
            branch_file_text(self.local_repo, "sync/rename-conflict", "shared/original_doc.txt"),
            base_doc,
        )
        self.assertNotIn("fork_only.txt", data["files_successfully_merged"])
        review = [
            item
            for item in data["files_requiring_manual_review"]
            if item["path"] == "shared/original_doc.txt" and item.get("dst_path") == "fork_only.txt"
        ]
        self.assertEqual(len(review), 1)
        self.assertIn("already exists", review[0]["reason"])
        text_report = sync_mod.format_report(
            sync_mod.SyncReport(**{k: v for k, v in data.items() if k != "dry_run_diffs"})
        )
        self.assertIn("shared/original_doc.txt -> fork_only.txt", text_report)

    def test_exclude_paths_and_fork_deleted_file_classification(self) -> None:
        # Seed protected files in fork & upstream ancestor, and delete one shared file in fork
        write_and_commit(
            self.client_work,
            {
                "config/protected.yaml": "key: base\n",
                "docs/fork_guide.md": "guide base\n",
                "scripts/build.lock": "lock=1\n",
                "legacy/removed_in_fork.py": "v = 1\n",
            },
            "chore: add files for exclude and fork deletion test",
        )
        git(self.client_work, "bundle", "create", str(self.client_remote_bundle), "main")

        # Fork pulls upstream common base, deletes legacy/removed_in_fork.py, and customizes protected files
        git(self.fork_work, "pull", "--no-edit", str(self.client_remote_bundle), "main")
        git(self.fork_work, "rm", "-f", "legacy/removed_in_fork.py")
        write_and_commit(
            self.fork_work,
            {
                "config/protected.yaml": "key: fork-custom\n",
                "docs/fork_guide.md": "fork guide only\n",
                "scripts/build.lock": "lock=fork\n",
            },
            "chore: fork customization and delete legacy file",
        )
        publish_origin(self.fork_work, self.origin_remote_repo)

        # Client modifies all of them + README.md + adds genuinely new file
        write_and_commit(
            self.client_work,
            {
                "README.md": "# Omi\nline a\nline b\nline c\nline d updated\n",
                "config/protected.yaml": "key: upstream-change\n",
                "docs/fork_guide.md": "upstream guide change\n",
                "scripts/build.lock": "lock=upstream\n",
                "legacy/removed_in_fork.py": "v = 2  # edited upstream\n",
                "brand_new_client_only.py": "NEW = True\n",
            },
            "feat: upstream edits across protected and fork-deleted files",
        )
        git(self.client_work, "bundle", "create", str(self.client_remote_bundle), "main")

        proc = self.run_cli(
            "--sync-branch",
            "sync/exclude-test",
            "--exclude",
            "config/protected.yaml",
            "--exclude",
            "docs/",
            "--exclude",
            "*.lock",
            "--json",
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        data = json.loads(proc.stdout)

        self.assertEqual(data["files_successfully_merged"], ["README.md"])
        self.assertEqual(
            sorted(data["excluded_paths_skipped"]),
            ["config/protected.yaml", "docs/fork_guide.md", "scripts/build.lock"],
        )
        self.assertEqual(data["fork_deleted_files_skipped"], ["legacy/removed_in_fork.py"])
        self.assertEqual(data["new_client_files_skipped"], ["brand_new_client_only.py"])
        self.assertNotIn("legacy/removed_in_fork.py", data["new_client_files_skipped"])

        # Excluded files untouched & fork-deleted file not recreated on sync branch
        self.assertEqual(
            branch_file_text(self.local_repo, "sync/exclude-test", "config/protected.yaml"),
            "key: fork-custom\n",
        )
        self.assertEqual(
            branch_file_text(self.local_repo, "sync/exclude-test", "docs/fork_guide.md"),
            "fork guide only\n",
        )
        self.assertEqual(
            branch_file_text(self.local_repo, "sync/exclude-test", "scripts/build.lock"),
            "lock=fork\n",
        )
        self.assertFalse(branch_has_path(self.local_repo, "sync/exclude-test", "legacy/removed_in_fork.py"))

    def test_executable_mode_preservation_and_failure_fallback(self) -> None:
        # Base has three scripts: mode-only upgrade, content+mode upgrade, and already-exec edited
        write_and_commit(
            self.client_work,
            {
                "scripts/chmod_only.sh": "#!/bin/sh\necho one\n",
                "scripts/both.sh": "#!/bin/sh\necho base\n",
                "scripts/already_exec.sh": "#!/bin/sh\necho keep-x\n",
            },
            "chore: add script fixtures",
        )
        git(self.client_work, "update-index", "--chmod=+x", "--", "scripts/already_exec.sh")
        git(self.client_work, "commit", "--amend", "--no-edit")
        git(self.client_work, "bundle", "create", str(self.client_remote_bundle), "main")
        publish_origin(self.client_work, self.origin_remote_repo)
        git(self.fork_work, "fetch", "--no-tags", "origin", "main")
        git(self.fork_work, "reset", "--hard", "origin/main")

        # Upstream changes chmod_only.sh -> +x (mode only), both.sh -> +x + content, already_exec.sh content
        write_and_commit(
            self.client_work,
            {
                "scripts/both.sh": "#!/bin/sh\necho updated\n",
                "scripts/already_exec.sh": "#!/bin/sh\necho keep-x-v2\n",
            },
            "feat: update scripts and set executable permissions",
        )
        git(self.client_work, "update-index", "--chmod=+x", "--", "scripts/chmod_only.sh", "scripts/both.sh")
        git(self.client_work, "commit", "--amend", "--no-edit")
        git(self.client_work, "bundle", "create", str(self.client_remote_bundle), "main")

        # Preview dry-run shows mode changes
        dry_proc = self.run_cli("--dry-run", "--json")
        self.assertEqual(dry_proc.returncode, 0, msg=dry_proc.stderr)
        dry_data = json.loads(dry_proc.stdout)
        self.assertEqual(
            {(m["path"], m["from_mode"], m["to_mode"]) for m in dry_data["mode_changes_applied"]},
            {
                ("scripts/chmod_only.sh", "100644", "100755"),
                ("scripts/both.sh", "100644", "100755"),
            },
        )
        self.assertIn("new mode 100755", dry_data["dry_run_diffs"]["scripts/chmod_only.sh"])

        # Live sync applies +x into Git index (and worktree on POSIX)
        live_proc = self.run_cli("--sync-branch", "sync/chmod-live", "--json")
        self.assertEqual(live_proc.returncode, 0, msg=live_proc.stderr)
        live_data = json.loads(live_proc.stdout)
        self.assertEqual(
            sorted(live_data["files_successfully_merged"]),
            ["scripts/already_exec.sh", "scripts/both.sh", "scripts/chmod_only.sh"],
        )
        self.assertEqual(
            git(self.local_repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip(),
            "feature/other-work",
        )
        self.assertEqual(branch_mode(self.local_repo, "sync/chmod-live", "scripts/chmod_only.sh"), "100755")
        self.assertEqual(branch_mode(self.local_repo, "sync/chmod-live", "scripts/both.sh"), "100755")
        self.assertEqual(branch_mode(self.local_repo, "sync/chmod-live", "scripts/already_exec.sh"), "100755")
        self.assertEqual(live_data["files_requiring_manual_review"], [])

        # Verify fallback: simulate mode-preservation failure in isolated worktree
        cfg = sync_mod.SyncConfig(
            repo_root=self.local_repo,
            client_url=str(self.client_remote_bundle),
            sync_branch="sync/chmod-fail-fallback",
            no_fetch=True,
        )
        with mock.patch.object(sync_mod, "apply_file_mode", return_value="simulated chmod failure"):
            _, fallback_report = sync_mod.sync_client_main(cfg)
        manual_paths = {item["path"] for item in fallback_report.files_requiring_manual_review}
        self.assertIn("scripts/chmod_only.sh", manual_paths)
        self.assertNotIn("scripts/chmod_only.sh", fallback_report.files_successfully_merged)

    def test_crlf_preservation_does_not_create_cr_cr_lf(self) -> None:
        # Unit check on convert_lf_to_crlf
        self.assertEqual(
            sync_mod.convert_lf_to_crlf(b"a\r\nb\nc\r\n"),
            b"a\r\nb\r\nc\r\n",
        )
        self.assertNotIn(b"\r\r\n", sync_mod.convert_lf_to_crlf(b"x\r\ny\r\n"))

        # Integration check with core.autocrlf=true where upstream blob has CRLF or mixed endings
        (self.local_repo / "app/win_crlf.txt").parent.mkdir(parents=True, exist_ok=True)
        write_and_commit(
            self.client_work,
            {"app/win_crlf.txt": "line1\nline2\nline3\n"},
            "chore: add text file",
        )
        git(self.client_work, "bundle", "create", str(self.client_remote_bundle), "main")
        publish_origin(self.client_work, self.origin_remote_repo)
        git(self.fork_work, "fetch", "--no-tags", "origin", "main")
        git(self.fork_work, "reset", "--hard", "origin/main")

        # Upstream writes CRLF bytes inside blob directly
        win_upstream = self.client_work / "app/win_crlf.txt"
        win_upstream.write_bytes(b"line1\r\nline2 updated\r\nline3\r\n")
        git(self.client_work, "add", "app/win_crlf.txt")
        git(self.client_work, "commit", "-m", "fix: upstream CRLF edit")
        git(self.client_work, "bundle", "create", str(self.client_remote_bundle), "main")

        # Configure local_repo with core.autocrlf=true so clean checkout produces CRLF on disk
        git(self.local_repo, "config", "core.autocrlf", "true")
        proc = self.run_cli("--sync-branch", "sync/crlf-check", "--json")
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)

        result_bytes = branch_file_bytes(self.local_repo, "sync/crlf-check", "app/win_crlf.txt")
        self.assertEqual(result_bytes, b"line1\nline2 updated\nline3\n")
        self.assertNotIn(b"\r\r\n", result_bytes)

    def test_verify_target_url_https_and_ssh_equivalence(self) -> None:
        canonical = "github.com/lectus-cdp/cdp-data-platform-omi"
        for variant in (
            "https://github.com/Lectus-CDP/cdp-data-platform-omi.git",
            "https://github.com/lectus-cdp/cdp-data-platform-omi/",
            "https://x-access-token@github.com/lectus-cdp/cdp-data-platform-omi.git",
            "git@github.com:lectus-cdp/cdp-data-platform-omi.git",
            "git@github.com:lectus-cdp/cdp-data-platform-omi/",
            "ssh://git@github.com/lectus-cdp/cdp-data-platform-omi.git",
        ):
            self.assertEqual(sync_mod.normalize_git_url(variant), canonical, msg=variant)

        # End-to-end --verify-target-url matching origin HTTPS URL against SSH --target-url
        git(
            self.local_repo,
            "remote",
            "set-url",
            "origin",
            "https://github.com/lectus-cdp/cdp-data-platform-omi.git",
        )
        git(self.local_repo, "remote", "add", "client-upstream", str(self.client_remote_bundle))
        git(self.local_repo, "fetch", "--no-tags", "client-upstream", "main")
        ok_proc = self.run_cli(
            "--dry-run",
            "--no-fetch",
            "--verify-target-url",
            "--target-url",
            "git@github.com:lectus-cdp/cdp-data-platform-omi.git",
        )
        self.assertEqual(ok_proc.returncode, 0, msg=ok_proc.stderr)

        bad_proc = self.run_cli(
            "--dry-run",
            "--no-fetch",
            "--verify-target-url",
            "--target-url",
            "git@github.com:lectus-cdp/some-other-repo.git",
        )
        self.assertEqual(bad_proc.returncode, sync_mod.EXIT_ERROR)
        self.assertIn("points to", bad_proc.stderr.lower())
        self.assertIn("some-other-repo", bad_proc.stderr.lower())

    def test_push_failure_preserves_local_commit_and_returns_error(self) -> None:
        self.push_client_changes()
        # Disable pushing on origin so `git push` fails while fetch still succeeds
        git(self.local_repo, "remote", "set-url", "--push", "origin", "no_push")

        proc = self.run_cli("--sync-branch", "sync/push-fail", "--json")
        self.assertEqual(proc.returncode, sync_mod.EXIT_ERROR, msg=proc.stderr)
        data = json.loads(proc.stdout)

        self.assertEqual(data["commit_status"], "committed")
        self.assertTrue(data["commit_hash"])
        self.assertEqual(data["push_status"], "failed")
        self.assertTrue(data["push_error"])
        self.assertIn("preserved", proc.stderr.lower())
        # Main working tree stays on feature/other-work; local commit is preserved on sync/push-fail
        self.assertEqual(
            git(self.local_repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip(),
            "feature/other-work",
        )
        self.assertEqual(
            git(self.local_repo, "rev-parse", "refs/heads/sync/push-fail").stdout.strip(),
            data["commit_hash"],
        )
        self.assertEqual(git(self.local_repo, "status", "--porcelain").stdout.strip(), "")
        self.assertEqual(len(git(self.local_repo, "worktree", "list", "--porcelain").stdout.strip().split("\n\n")), 1)
        self.assertNotEqual(
            git(self.origin_remote_repo, "rev-parse", "--verify", "refs/heads/sync/push-fail", check=False).returncode,
            0,
        )

    def test_push_guard_refuses_main_and_client_remote(self) -> None:
        report = sync_mod.SyncReport(
            client_url=str(self.client_remote_bundle),
            client_remote="client-upstream",
            client_branch="main",
            target_url=str(self.origin_remote_repo),
            target_remote="origin",
            target_branch="main",
            sync_branch="main",
            commit_hash="deadbeef",
        )
        cfg = sync_mod.SyncConfig(repo_root=self.local_repo, client_url=str(self.client_remote_bundle))
        with self.assertRaises(sync_mod.SyncError):
            sync_mod.push_sync_branch(cfg, report)

        bad_remote_cfg = sync_mod.SyncConfig(
            repo_root=self.local_repo,
            client_url=str(self.client_remote_bundle),
            target_remote="client-upstream",
        )
        report.sync_branch = "sync/valid-name"
        with self.assertRaises(sync_mod.SyncError):
            sync_mod.push_sync_branch(bad_remote_cfg, report)

    def test_commit_guard_blocks_unrelated_modified_files(self) -> None:
        self.push_client_changes()
        cfg = sync_mod.SyncConfig(
            repo_root=self.local_repo,
            client_url=str(self.client_remote_bundle),
            sync_branch="sync/unrelated-guard",
        )
        # Simulate an unexpected tracked file modification during sync before commit
        original_classify = sync_mod.classify_and_merge

        def inject_unrelated_edit(*args, **kwargs):
            original_classify(*args, **kwargs)
            wt = kwargs["work_root"]
            (wt / "fork_only.txt").write_text("unrelated user edit\n", encoding="utf-8")

        with mock.patch.object(sync_mod, "classify_and_merge", side_effect=inject_unrelated_edit):
            with self.assertRaises(sync_mod.SyncError) as ctx:
                sync_mod.sync_client_main(cfg)
        self.assertIn("fork_only.txt", str(ctx.exception))
        self.assertEqual(len(git(self.local_repo, "worktree", "list", "--porcelain").stdout.strip().split("\n\n")), 1)
        self.assertNotEqual(
            git(self.origin_remote_repo, "rev-parse", "--verify", "refs/heads/sync/unrelated-guard", check=False).returncode,
            0,
        )

    def test_github_pr_url_and_final_report_output(self) -> None:
        url = sync_mod.build_github_pr_url(
            "git@github.com:lectustechnologies/cdp-data-platform-omi.git",
            "main",
            "sync/client-main-20261204",
        )
        self.assertEqual(
            url,
            "https://github.com/lectustechnologies/cdp-data-platform-omi/compare/main...sync/client-main-20261204?expand=1",
        )
        report = sync_mod.SyncReport(
            client_url=sync_mod.DEFAULT_CLIENT_URL,
            client_remote="client-upstream",
            client_branch="main",
            target_url=sync_mod.DEFAULT_TARGET_URL,
            target_remote="origin",
            target_branch="main",
            client_commit="11111111112222222222",
            target_commit="33333333334444444444",
            started_on_branch="feature/work",
            applied_to_branch="sync/client-main-20261204",
            sync_branch="sync/client-main-20261204",
            merge_base="55555555556666666666",
            files_successfully_merged=["app/config.py"],
            commit_hash="abcdef1234567890",
            commit_message="sync: merge upstream client-upstream/main (1111111111) into main",
            commit_status="committed",
            push_status="pushed",
            pr_url=url,
            suggested_pr_title="sync: merge upstream client-upstream/main (1111111111) into main",
        )
        rendered = sync_mod.format_report(report)
        for expected in (
            "sync/client-main-20261204",
            "11111111112222222222",
            "33333333334444444444",
            "Files changed      : 1",
            "abcdef1234567890",
            "Commit message     : sync: merge upstream client-upstream/main (1111111111) into main",
            "Push status        : pushed",
            url,
        ):
            self.assertIn(expected, rendered)

    def test_commit_sync_changes_handles_5100_paths_spaces_and_unicode(self) -> None:
        wt_repo = self.root / "bulk_stage_repo"
        init_repo(wt_repo)
        git(wt_repo, "config", "core.quotepath", "false")

        special_paths = [
            "dir with spaces/my synced file.txt",
            "docs/résumé_日本語.md",
            "scripts/v1_(test)$file.py",
        ]
        bulk_paths = [f"bulk/sub_{i // 200}/file_{i:04d}.txt" for i in range(5100)]
        all_paths = special_paths + bulk_paths

        initial_files = {p: "v1\n" for p in all_paths}
        write_and_commit(wt_repo, initial_files, "chore: seed 5103 files")

        # Modify all 5,103 files on disk without staging
        for p in all_paths:
            (wt_repo / p).write_text("v2\n", encoding="utf-8", newline="\n")

        cfg = sync_mod.SyncConfig(
            repo_root=wt_repo,
            client_url=str(self.client_remote_bundle),
        )
        report = sync_mod.SyncReport(
            client_url=str(self.client_remote_bundle),
            client_remote="client-upstream",
            client_branch="main",
            target_url=str(self.origin_remote_repo),
            target_remote="origin",
            target_branch="main",
            sync_branch="main",
            files_successfully_merged=all_paths,
            suggested_commit_message="sync: merge upstream client-upstream/main into main",
        )

        commit_hash, commit_status = sync_mod.commit_sync_changes(cfg, report, work_root=wt_repo)
        self.assertEqual(commit_status, "committed")
        self.assertTrue(commit_hash)
        self.assertEqual(git(wt_repo, "status", "--porcelain").stdout.strip(), "")
        committed_files = git(wt_repo, "diff-tree", "--no-commit-id", "--name-only", "-r", commit_hash).stdout.splitlines()
        self.assertEqual(len(committed_files), len(all_paths))
        self.assertEqual(branch_file_text(wt_repo, "main", "dir with spaces/my synced file.txt"), "v2\n")
        self.assertEqual(branch_file_text(wt_repo, "main", "docs/résumé_日本語.md"), "v2\n")

    def test_staging_failure_prevents_commit_and_push(self) -> None:
        self.push_client_changes()
        cfg = sync_mod.SyncConfig(
            repo_root=self.local_repo,
            client_url=str(self.client_remote_bundle),
            sync_branch="sync/stage-fail",
        )
        original_run_git = sync_mod.run_git

        def fail_on_add(repo_root, args, **kwargs):
            if args and args[0] == "add":
                raise sync_mod.SyncError("simulated git add failure")
            return original_run_git(repo_root, args, **kwargs)

        with mock.patch.object(sync_mod, "run_git", side_effect=fail_on_add):
            with self.assertRaises(sync_mod.SyncError) as ctx:
                sync_mod.sync_client_main(cfg)
        self.assertIn("simulated git add failure", str(ctx.exception))
        # No commit was created on sync/stage-fail (still at origin/main) and nothing was pushed
        origin_main_sha = git(self.origin_remote_repo, "rev-parse", "refs/heads/main").stdout.strip()
        self.assertEqual(
            git(self.local_repo, "rev-parse", "refs/heads/sync/stage-fail").stdout.strip(),
            origin_main_sha,
        )
        self.assertNotEqual(
            git(self.origin_remote_repo, "rev-parse", "--verify", "refs/heads/sync/stage-fail", check=False).returncode,
            0,
        )
        self.assertEqual(len(git(self.local_repo, "worktree", "list", "--porcelain").stdout.strip().split("\n\n")), 1)
        self.assertEqual(
            git(self.local_repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip(),
            "feature/other-work",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
