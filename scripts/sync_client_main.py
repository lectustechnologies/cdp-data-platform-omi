#!/usr/bin/env python3
"""Selectively synchronize upstream Client main changes into a sync branch from `origin/main`.

Default remotes and branches:
  Client source : https://github.com/BasedHardware/omi.git (branch: main)
  Target repo   : https://github.com/lectustechnologies/cdp-data-platform-omi.git (branch: main)

Behavior:
  - Always compares Client `main` against our `origin/main` branch and NEVER
    modifies or checks out local `main` or unrelated feature branches.
  - Configures a read-only `client-upstream` remote (`pushurl = no_push`)
    without altering `origin` or creating a separate local Client clone.
  - Fetches Client `main` and Target `main` directly via Git.
  - Under `--dry-run`: previews net changes between `origin/main` and Client
    `main` without creating branches, modifying any files, or switching branches.
  - Under live execution: verifies the working tree has no uncommitted changes,
    creates and switches to a new sync branch based directly on `origin/main`,
    applies 3-way merges (`git merge-file`) ONLY to non-excluded regular
    files already existing in `origin/main`, stages only those sync-modified
    files, creates a commit (skipping if no changes or conflicts exist), and
    pushes only the sync branch to `origin` (never pushing to `origin/main`
    or `client-upstream`, and never force-pushing).
  - Protects fork-specific paths via `--exclude`, separates fork-deleted files
    from genuinely new Client files, preserves executable file mode changes
    (`100644` <-> `100755`), flags rename destination conflicts and mode/binary
    changes for manual review without overwriting, and never auto-creates or
    auto-merges a PR.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import difflib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from types import TracebackType
from urllib.parse import quote, urlparse


DEFAULT_CLIENT_URL = "https://github.com/BasedHardware/omi.git"
DEFAULT_CLIENT_REMOTE = "client-upstream"
DEFAULT_CLIENT_BRANCH = "main"

DEFAULT_TARGET_URL = "https://github.com/lectustechnologies/cdp-data-platform-omi.git"
DEFAULT_TARGET_REMOTE = "origin"
DEFAULT_TARGET_BRANCH = "main"

DEFAULT_MAX_DIFF_FILES = 15

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_CONFLICTS = 2


class SyncError(RuntimeError):
    """Raised when a precondition, remote configuration, or Git command fails."""


@dataclass(frozen=True)
class SyncConfig:
    repo_root: Path
    client_url: str = DEFAULT_CLIENT_URL
    client_remote: str = DEFAULT_CLIENT_REMOTE
    client_branch: str = DEFAULT_CLIENT_BRANCH
    target_url: str = DEFAULT_TARGET_URL
    target_remote: str = DEFAULT_TARGET_REMOTE
    target_branch: str = DEFAULT_TARGET_BRANCH
    sync_branch: str | None = None
    exclude_patterns: tuple[str, ...] = ()
    dry_run: bool = False
    no_fetch: bool = False
    json_output: bool = False
    verify_target_url: bool = False
    all_diffs: bool = False


@dataclass(frozen=True)
class DiffEntry:
    status: str
    score: int | None
    src_mode: str
    dst_mode: str
    src_sha: str
    dst_sha: str
    src_path: str
    dst_path: str | None = None
    is_binary: bool = False

    @property
    def primary_path(self) -> str:
        return self.dst_path if self.dst_path is not None else self.src_path


@dataclass
class SyncReport:
    client_url: str
    client_remote: str
    client_branch: str
    target_url: str
    target_remote: str
    target_branch: str
    client_commit: str = ""
    target_commit: str = ""
    started_on_branch: str = ""
    applied_to_branch: str = ""
    sync_branch: str = ""
    merge_base: str = ""
    dry_run: bool = False
    working_tree_clean: bool = True
    exclude_patterns: list[str] = field(default_factory=list)
    client_commits_count: int = 0
    client_commits_preview: list[str] = field(default_factory=list)
    total_files_compared: int = 0
    existing_files_modified: list[str] = field(default_factory=list)
    files_successfully_merged: list[str] = field(default_factory=list)
    files_already_up_to_date: list[str] = field(default_factory=list)
    excluded_paths_skipped: list[str] = field(default_factory=list)
    new_client_files_skipped: list[str] = field(default_factory=list)
    new_client_folders_skipped: list[str] = field(default_factory=list)
    deleted_files_skipped: list[str] = field(default_factory=list)
    fork_deleted_files_skipped: list[str] = field(default_factory=list)
    mode_changes_applied: list[dict[str, str]] = field(default_factory=list)
    merge_conflicts: list[dict[str, object]] = field(default_factory=list)
    files_requiring_manual_review: list[dict[str, str]] = field(default_factory=list)
    dry_run_diffs: dict[str, str] = field(default_factory=dict)
    suggested_commit_message: str = ""
    suggested_pr_title: str = ""
    suggested_pr_body: str = ""
    commit_hash: str = ""
    commit_message: str = ""
    commit_status: str = ""
    push_status: str = ""
    push_error: str = ""
    pr_url: str = ""

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


class BlobReader:
    """Persistent `git cat-file --batch` reader to avoid per-file process spawns."""

    def __init__(self, repo_root: Path) -> None:
        self.repo_root = repo_root
        self._proc: subprocess.Popen[bytes] | None = None

    def __enter__(self) -> BlobReader:
        self._proc = subprocess.Popen(
            ["git", "--no-pager", "cat-file", "--batch"],
            cwd=self.repo_root,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if self._proc is None:
            return
        try:
            if self._proc.stdin and not self._proc.stdin.closed:
                self._proc.stdin.close()
            if self._proc.stdout and not self._proc.stdout.closed:
                self._proc.stdout.close()
            if self._proc.stderr and not self._proc.stderr.closed:
                self._proc.stderr.close()
            self._proc.wait(timeout=5)
        except Exception:
            self._proc.kill()
            self._proc.wait(timeout=5)
        finally:
            self._proc = None

    def read(self, object_spec: str) -> bytes:
        assert self._proc is not None
        assert self._proc.stdin is not None
        assert self._proc.stdout is not None
        self._proc.stdin.write(f"{object_spec}\n".encode("utf-8"))
        self._proc.stdin.flush()

        header_line = self._proc.stdout.readline().decode("utf-8", errors="replace").rstrip("\r\n")
        if not header_line:
            stderr = self._proc.stderr.read().decode("utf-8", errors="replace") if self._proc.stderr else ""
            raise SyncError(f"git cat-file --batch returned EOF for '{object_spec}': {stderr}")
        parts = header_line.split()
        if len(parts) == 2 and parts[1] == "missing":
            raise SyncError(f"Git object not found: {object_spec}")
        if len(parts) < 3:
            raise SyncError(f"Unexpected git cat-file header for '{object_spec}': {header_line}")
        size = int(parts[2])
        data = self._proc.stdout.read(size)
        trailing = self._proc.stdout.read(1)
        if len(data) != size or trailing != b"\n":
            raise SyncError(f"Incomplete blob read for '{object_spec}' (expected {size} bytes)")
        return data


def log_progress(config: SyncConfig, message: str) -> None:
    """Emit immediate flushed progress output on stderr unless JSON output is enabled."""
    if config.json_output:
        return
    print(message, file=sys.stderr, flush=True)


def normalize_git_url(url: str) -> str:
    """Normalize HTTPS, SSH, SCP-style Git remotes, or local paths for equality comparison."""
    cleaned = url.strip().rstrip("/")
    if cleaned.endswith(".git"):
        cleaned = cleaned[:-4]
    if not cleaned:
        return ""

    # SCP-style SSH URL: [user@]host:owner/repo (avoid matching Windows drive paths like C:\...)
    scp_match = re.match(r"^(?:[^@/\s]+@)?([^:/\s\\]+):(.+)$", cleaned)
    if "://" not in cleaned and scp_match and not (
        len(scp_match.group(1)) == 1 and scp_match.group(1).isalpha()
    ):
        host = scp_match.group(1).lower()
        path = scp_match.group(2).strip("/")
        return f"{host}/{path}".lower()

    if "://" in cleaned:
        parsed = urlparse(cleaned)
        if parsed.scheme.lower() in {"http", "https", "ssh", "git"} and parsed.hostname:
            host = parsed.hostname.lower()
            path = parsed.path.strip("/")
            if path.endswith(".git"):
                path = path[:-4]
            return f"{host}/{path}".lower() if path else host

    if "://" not in cleaned:
        try:
            return str(Path(cleaned).resolve()).replace("\\", "/").lower()
        except OSError:
            return cleaned.lower()
    return cleaned.lower()


_GLOB_META_CHARS = frozenset("*?[")


def normalize_repo_rel_path(path: str) -> str:
    """Normalize a repository-relative POSIX path for matching."""
    norm = path.replace("\\", "/").strip()
    while norm.startswith("./"):
        norm = norm[2:]
    return norm.strip("/")


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Convert a POSIX path glob (supporting `**`, `*`, `?`, `[...]`) into a regex."""
    idx = 0
    length = len(pattern)
    parts: list[str] = ["^"]
    while idx < length:
        ch = pattern[idx]
        if ch == "*":
            if idx + 1 < length and pattern[idx + 1] == "*":
                if idx + 2 < length and pattern[idx + 2] == "/":
                    parts.append("(?:.+/)?")
                    idx += 3
                    continue
                parts.append(".*")
                idx += 2
                continue
            parts.append("[^/]*")
            idx += 1
        elif ch == "?":
            parts.append("[^/]")
            idx += 1
        elif ch == "[":
            end = pattern.find("]", idx + 1)
            if end == -1:
                parts.append(re.escape(ch))
                idx += 1
            else:
                body = pattern[idx + 1 : end]
                if body.startswith("!"):
                    body = "^" + body[1:]
                parts.append(f"[{body}]")
                idx = end + 1
        else:
            parts.append(re.escape(ch))
            idx += 1
    parts.append("$")
    return re.compile("".join(parts))


def matches_exclude_pattern(rel_path: str, raw_pattern: str) -> bool:
    """Return True when `rel_path` matches a protected `--exclude` file, dir, or glob."""
    path = normalize_repo_rel_path(rel_path)
    pattern = normalize_repo_rel_path(raw_pattern)
    if not pattern:
        return False

    if not any(ch in pattern for ch in _GLOB_META_CHARS):
        return path == pattern or path.startswith(f"{pattern}/")

    if "/" not in pattern:
        basename = path.rsplit("/", 1)[-1]
        if _glob_to_regex(pattern).match(basename):
            return True

    if _glob_to_regex(pattern).match(path):
        return True

    if pattern.endswith("/**"):
        prefix = pattern[:-3].rstrip("/")
        if prefix and (path == prefix or path.startswith(f"{prefix}/")):
            return True

    return False


def is_path_excluded(rel_path: str, exclude_patterns: tuple[str, ...]) -> bool:
    """Check whether `rel_path` matches any configured `--exclude` rule."""
    return any(matches_exclude_pattern(rel_path, pattern) for pattern in exclude_patterns)


def run_git(
    repo_root: Path,
    args: list[str],
    *,
    check: bool = True,
    stream_progress: bool = False,
    input_bytes: bytes | None = None,
) -> subprocess.CompletedProcess[bytes]:
    """Execute a git command inside `repo_root` returning raw bytes stdout/stderr."""
    cmd = ["git", "--no-pager", *args]
    if stream_progress:
        proc = subprocess.run(cmd, cwd=repo_root, check=False)
    else:
        proc = subprocess.run(
            cmd,
            cwd=repo_root,
            input=input_bytes,
            capture_output=True,
            check=False,
        )
    if check and proc.returncode != 0:
        stderr = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
        stdout = (proc.stdout or b"").decode("utf-8", errors="replace").strip()
        detail = stderr or stdout or f"exit code {proc.returncode}"
        raise SyncError(f"Git command failed ({' '.join(cmd)}): {detail}")
    return proc


def run_git_text(repo_root: Path, args: list[str], *, check: bool = True) -> str:
    """Execute a git command and return stripped UTF-8 stdout."""
    proc = run_git(repo_root, args, check=check)
    return proc.stdout.decode("utf-8", errors="replace").strip()


def resolve_repo_root(start_dir: Path) -> Path:
    """Return the Git top-level directory for `start_dir`."""
    proc = subprocess.run(
        ["git", "--no-pager", "rev-parse", "--show-toplevel"],
        cwd=start_dir,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", errors="replace").strip()
        raise SyncError(f"Not inside a Git repository ({start_dir}): {stderr}")
    return Path(proc.stdout.decode("utf-8", errors="replace").strip())


def list_remotes(repo_root: Path) -> dict[str, str]:
    """Return a mapping of remote_name -> fetch_url."""
    out = run_git_text(repo_root, ["remote"])
    remotes: dict[str, str] = {}
    for name in [line.strip() for line in out.splitlines() if line.strip()]:
        url = run_git_text(repo_root, ["remote", "get-url", name])
        remotes[name] = url
    return remotes

# Task: Fix Remaining make preflight Failures – OMI Repository

Repository: `cdp-data-platform-omi`

Current branch: `feature/omi-repository-code-cleanup`

**Objective:** Resolve all failures shown in the latest `make preflight` execution and make the affected tests pass without weakening existing security or CI checks.

## 1. First Inspect Repository State

Before modifying anything:

- Verify current branch is `feature/omi-repository-code-cleanup`.
- Run `git status`.
- Inspect all existing uncommitted changes.
- Preserve existing user changes.
- Do not switch branches.
- Identify the exact implementation and tests responsible for each failure.

## 2. Fix Release Process Guard Tests

File:

`.github/scripts/test_check_release_process_guards.py`

Latest result:

- 9 failed
- 95 passed
- 1 skipped

### Issue A: Codemagic source hash mismatch

Affected tests:

- `test_normal_release_gcp_authority_guard_ignores_harmless_source_comments`
- `test_fixture_independently_hashes_only_current_codemagic_source`

Errors show expected source hashes do not match actual source hashes.

Requirements:

1. Inspect the Codemagic source hashing implementation.
2. Understand how comments and source normalization are handled.
3. Verify whether expected hashes or source fixtures are outdated.
4. Update the correct source contract or fixtures.
5. Ensure harmless comments do not incorrectly affect the intended hash calculation.
6. Preserve source-integrity validation.

### Issue B: Windows symlink permission errors

Affected tests:

- `test_global_document_lock_rejects_codemagic_symlink_even_when_target_is_approved`
- `test_global_document_lock_rejects_security_bound_path_replacement_at_every_read_seam`

Windows error:

`OSError: [WinError 1314] A required privilege is not held by the client`

Requirements:

- Inspect symlink-based test fixtures.
- Make tests compatible with Windows environments where symlink creation requires elevated privileges or Developer Mode.
- Use an appropriate Windows-compatible test strategy where necessary.
- Do not silently skip the actual security assertions.
- Preserve symlink rejection and path-replacement protections.

### Issue C: Missing O_NOFOLLOW on Windows

Affected test:

`test_global_document_lock_rejects_path_replacement_without_o_nofollow`

Error:

`AttributeError: <module 'os'> has no attribute 'O_NOFOLLOW'`

Requirements:

1. Inspect the document-lock implementation.
2. Handle platform-specific availability of `os.O_NOFOLLOW`.
3. Preserve safe file-opening and path validation on Windows.
4. Do not simply remove the security check.
5. Add platform-specific tests for the supported security behaviour.

## 3. Fix Manifest Check Failures

Latest output:

`Manifest checks failed: nightly-main-contract-tests, batch-policy-boundary, ui-evidence`

Inspect:

- `.github/checks-manifest.yaml`
- Relevant manifest validation scripts.
- Their associated tests.
- Actual current repository paths and active workflows.

### A. nightly-main-contract-tests

Find the exact manifest validation error.

Ensure workflow inventory and test references match the currently supported repository architecture.

### B. batch-policy-boundary

Inspect batch policy definitions, active workflows and corresponding test contracts.

Fix stale paths or incorrect policy references without weakening batch-policy protections.

### C. ui-evidence

Inspect UI evidence path definitions and tests.

Ensure manifest globs match currently supported UI directories.

Do not reintroduce deleted desktop paths just to make tests pass.

## 4. Preserve Security and Existing Functionality

Strict requirements:

- Do not remove meaningful tests.
- Do not bypass failing assertions.
- Do not weaken release protection.
- Do not weaken document-lock security.
- Do not add unconditional skips.
- Do not modify unrelated application functionality.
- Preserve Linux/macOS and Windows Git Bash compatibility.

## 5. Run Verification

First run the affected release guard tests:

`python -m pytest .github/scripts/test_check_release_process_guards.py -v`

Then run the relevant manifest checks and associated tests.

Finally execute:

`make preflight`

Resolve all failures introduced by the current changes.

If a check cannot run because of unavailable host-specific tools, report it explicitly.

## 6. Final Report

Provide:

1. Root cause of each failure.
2. Files modified.
3. Fixes implemented.
4. Tests passed and failed.
5. Final `make preflight` result.
6. Any remaining blockers.
7. Confirmation of current branch.
8. Confirmation that no unrelated changes were discarded.

## STRICT GIT RULES

- Work only on `feature/omi-repository-code-cleanup`.
- Do not commit.
- Do not push.
- Do not create a PR.
- Do not run destructive Git commands.
- Do not discard existing changes.

**Important:** Do not stop after explaining the failures. Implement the actual fixes, run the tests, inspect any new failures and continue until verification is complete. Do not claim success unless the commands actually pass.
def ensure_readonly_client_remote(config: SyncConfig) -> str:
    """Ensure a read-only remote exists for the Client repository without modifying origin."""
    if config.client_remote == config.target_remote:
        raise SyncError(
            f"Refusing to use target remote '{config.target_remote}' as the Client upstream remote."
        )

    remotes = list_remotes(config.repo_root)
    if config.target_remote not in remotes:
        raise SyncError(
            f"Target remote '{config.target_remote}' is not configured in this repository."
        )

    if config.verify_target_url:
        actual_target = normalize_git_url(remotes[config.target_remote])
        expected_target = normalize_git_url(config.target_url)
        if actual_target != expected_target:
            raise SyncError(
                f"Remote '{config.target_remote}' points to '{remotes[config.target_remote]}', "
                f"expected '{config.target_url}'."
            )

    expected_client = normalize_git_url(config.client_url)
    selected_remote: str | None = None

    if config.client_remote in remotes:
        if normalize_git_url(remotes[config.client_remote]) != expected_client:
            raise SyncError(
                f"Remote '{config.client_remote}' already exists with URL "
                f"'{remotes[config.client_remote]}' (expected '{config.client_url}'). "
                "Pass --client-remote with an unused name instead of overwriting it."
            )
        selected_remote = config.client_remote
    else:
        for name, url in remotes.items():
            if name != config.target_remote and normalize_git_url(url) == expected_client:
                selected_remote = name
                break

    if selected_remote is None:
        run_git(config.repo_root, ["remote", "add", config.client_remote, config.client_url])
        selected_remote = config.client_remote

    push_proc = run_git(
        config.repo_root,
        ["remote", "get-url", "--push", selected_remote],
        check=False,
    )
    current_push_url = push_proc.stdout.decode("utf-8", errors="replace").strip()
    if current_push_url != "no_push":
        run_git(config.repo_root, ["remote", "set-url", "--push", selected_remote, "no_push"])
    return selected_remote


def check_worktree_state(config: SyncConfig) -> tuple[str, bool]:
    """Inspect current HEAD and working-tree cleanliness without switching branches.

    Live execution uses an isolated temporary Git worktree, so uncommitted edits
    in the user's main working directory remain untouched and are never staged.
    """
    proc = run_git(config.repo_root, ["symbolic-ref", "--short", "-q", "HEAD"], check=False)
    current_branch = (
        proc.stdout.decode("utf-8", errors="replace").strip()
        if proc.returncode == 0
        else "(detached HEAD)"
    )

    status_out = run_git_text(config.repo_root, ["status", "--porcelain"])
    is_clean = len(status_out.strip()) == 0
    return current_branch, is_clean


def fetch_histories(config: SyncConfig, client_remote: str) -> None:
    """Fetch latest Client main and Target main directly from remotes."""
    if config.no_fetch:
        log_progress(config, "[2/5] Skipping fetch (--no-fetch specified)...")
        return

    stream = not config.json_output
    progress_flags = ["--progress"] if stream else []

    log_progress(config, f"[2/5] Fetching {config.target_remote}/{config.target_branch}...")
    run_git(
        config.repo_root,
        ["fetch", "--no-tags", *progress_flags, config.target_remote, config.target_branch],
        stream_progress=stream,
    )

    log_progress(
        config,
        f"[3/5] Fetching {client_remote}/{config.client_branch} from {config.client_url}...",
    )
    run_git(
        config.repo_root,
        ["fetch", "--no-tags", *progress_flags, client_remote, config.client_branch],
        stream_progress=stream,
    )


def _branch_exists(repo_root: Path, branch_name: str) -> bool:
    proc = run_git(
        repo_root,
        ["rev-parse", "--verify", f"refs/heads/{branch_name}"],
        check=False,
    )
    return proc.returncode == 0


def resolve_sync_branch_name(config: SyncConfig) -> str:
    """Resolve and validate the dedicated sync branch name (never `main` / target branch)."""
    if config.sync_branch is not None:
        candidate = config.sync_branch.strip()
        if not candidate:
            raise SyncError("--sync-branch cannot be empty.")
        if candidate in {config.target_branch, f"refs/heads/{config.target_branch}"}:
            raise SyncError(
                f"--sync-branch cannot be '{config.target_branch}'; direct updates to local "
                f"'{config.target_branch}' are disabled. Use a dedicated sync branch for PR review."
            )
        check_proc = run_git(
            config.repo_root,
            ["check-ref-format", "--branch", candidate],
            check=False,
        )
        if check_proc.returncode != 0:
            raise SyncError(f"Invalid --sync-branch name: '{candidate}'.")
        if _branch_exists(config.repo_root, candidate):
            raise SyncError(
                f"Sync branch '{candidate}' already exists. Choose a new --sync-branch name "
                "or delete the existing branch first."
            )
        return candidate

    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    base_name = f"sync/client-main-{timestamp}"
    candidate = base_name
    suffix = 1
    while _branch_exists(config.repo_root, candidate) or candidate == config.target_branch:
        suffix += 1
        candidate = f"{base_name}-{suffix}"
    return candidate


class IsolatedSyncWorktree:
    """Manage a temporary Git worktree for `sync_branch` without touching main HEAD."""

    def __init__(
        self,
        repo_root: Path,
        *,
        sync_branch: str,
        base_sha: str,
        target_remote_ref: str,
    ) -> None:
        self.repo_root = repo_root
        self.sync_branch = sync_branch
        self.base_sha = base_sha
        self.target_remote_ref = target_remote_ref
        self.worktree_dir: Path | None = None

    def __enter__(self) -> Path:
        wt_path = Path(tempfile.mkdtemp(prefix="omi-sync-wt-"))
        self.worktree_dir = wt_path
        try:
            run_git(
                self.repo_root,
                ["worktree", "add", "-b", self.sync_branch, str(wt_path), self.base_sha],
            )
            head_sha = run_git_text(wt_path, ["rev-parse", "HEAD"])
            if head_sha != self.base_sha:
                raise SyncError(
                    f"Sync branch '{self.sync_branch}' HEAD ({head_sha}) does not match "
                    f"'{self.target_remote_ref}' ({self.base_sha})."
                )
        except Exception:
            self._cleanup()
            raise
        return wt_path

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._cleanup()

    def _cleanup(self) -> None:
        wt_path = self.worktree_dir
        if wt_path is None:
            return
        try:
            run_git(
                self.repo_root,
                ["worktree", "remove", "--force", str(wt_path)],
                check=False,
            )
        finally:
            if wt_path.exists():
                shutil.rmtree(wt_path, ignore_errors=True)
            run_git(self.repo_root, ["worktree", "prune"], check=False)
            self.worktree_dir = None


def resolve_target_base_and_branch(
    config: SyncConfig,
    *,
    target_remote_ref: str,
) -> tuple[str, str]:
    """Resolve `<target_remote>/<target_branch>` SHA and validate a new sync branch name."""
    remote_proc = run_git(
        config.repo_root,
        ["rev-parse", "--verify", f"{target_remote_ref}^{{commit}}"],
        check=False,
    )
    if remote_proc.returncode != 0:
        raise SyncError(f"Target remote ref '{target_remote_ref}' is unavailable.")
    remote_sha = remote_proc.stdout.decode("utf-8", errors="replace").strip()
    sync_branch = resolve_sync_branch_name(config)
    return remote_sha, sync_branch


def compute_merge_base(
    repo_root: Path,
    *,
    target_sha: str,
    target_label: str,
    client_ref: str,
) -> tuple[str, str]:
    """Resolve client SHA and common ancestor (merge base) with our target main."""
    client_proc = run_git(repo_root, ["rev-parse", "--verify", f"{client_ref}^{{commit}}"], check=False)
    if client_proc.returncode != 0:
        raise SyncError(f"Client source ref '{client_ref}' is unavailable.")
    client_sha = client_proc.stdout.decode("utf-8", errors="replace").strip()

    mb_proc = run_git(repo_root, ["merge-base", target_sha, client_sha], check=False)
    if mb_proc.returncode != 0:
        raise SyncError(
            f"Could not find a common ancestor (merge base) between '{target_label}' and '{client_ref}'."
        )
    merge_base = mb_proc.stdout.decode("utf-8", errors="replace").strip()
    if not merge_base:
        raise SyncError(f"No common ancestor exists between '{target_label}' and '{client_ref}'.")
    return client_sha, merge_base


def get_tree_inventory(
    repo_root: Path, tree_ref: str
) -> tuple[dict[str, str], dict[str, str], set[str]]:
    """Return `(file_path -> blob_sha, file_path -> git_mode, dir_paths)` existing in `tree_ref`."""
    raw = run_git(repo_root, ["ls-tree", "-r", "-z", tree_ref]).stdout
    files: dict[str, str] = {}
    modes: dict[str, str] = {}
    dirs: set[str] = set()
    for token in raw.split(b"\x00"):
        if not token:
            continue
        meta_bytes, _, path_bytes = token.partition(b"\t")
        if not path_bytes:
            continue
        meta_fields = meta_bytes.decode("utf-8", errors="replace").split()
        if len(meta_fields) < 3:
            continue
        git_mode = meta_fields[0]
        blob_sha = meta_fields[2]
        path = path_bytes.decode("utf-8", errors="surrogateescape")
        files[path] = blob_sha
        modes[path] = git_mode
        parts = path.split("/")
        for idx in range(1, len(parts)):
            dirs.add("/".join(parts[:idx]))
    return files, modes, dirs


def get_tree_index(repo_root: Path, tree_ref: str) -> tuple[dict[str, str], set[str]]:
    """Return `(file_path -> blob_sha, dir_paths)` existing in `tree_ref`."""
    files, _, dirs = get_tree_inventory(repo_root, tree_ref)
    return files, dirs


def find_new_top_folder(file_path: str, existing_dirs: set[str]) -> str | None:
    """Return the shallowest ancestor folder of `file_path` missing from `existing_dirs`."""
    parts = file_path.split("/")
    if len(parts) <= 1:
        return None
    for idx in range(1, len(parts)):
        candidate = "/".join(parts[:idx])
        if candidate not in existing_dirs:
            return candidate
    return None


def parse_binary_paths(repo_root: Path, base_sha: str, client_sha: str) -> set[str]:
    """Identify files marked binary in git diff --numstat between `base_sha` and `client_sha`."""
    raw = run_git(
        repo_root,
        ["diff", "--numstat", "-z", "-M", "--no-ext-diff", base_sha, client_sha],
    ).stdout
    binaries: set[str] = set()
    tokens = raw.split(b"\x00")
    i = 0
    while i < len(tokens):
        entry = tokens[i]
        i += 1
        if not entry:
            continue
        parts = entry.split(b"\t", 2)
        if len(parts) < 3:
            continue
        added, deleted, path_part = parts
        if path_part == b"":
            if i + 1 < len(tokens):
                dst_path = tokens[i + 1].decode("utf-8", errors="surrogateescape")
                i += 2
                if added == b"-" and deleted == b"-":
                    binaries.add(dst_path)
        else:
            decoded_path = path_part.decode("utf-8", errors="surrogateescape")
            if added == b"-" and deleted == b"-":
                binaries.add(decoded_path)
    return binaries


def parse_diff_entries(repo_root: Path, base_sha: str, client_sha: str) -> list[DiffEntry]:
    """Parse git diff --raw -z entries between `base_sha` and `client_sha`."""
    raw = run_git(
        repo_root,
        ["diff", "--raw", "-z", "-M", "--no-ext-diff", base_sha, client_sha],
    ).stdout
    binary_paths = parse_binary_paths(repo_root, base_sha, client_sha)
    tokens = raw.split(b"\x00")
    entries: list[DiffEntry] = []
    i = 0
    while i < len(tokens):
        header_bytes = tokens[i]
        i += 1
        if not header_bytes:
            continue
        header = header_bytes.decode("utf-8", errors="surrogateescape")
        if not header.startswith(":"):
            continue
        fields = header[1:].split()
        if len(fields) < 5:
            continue
        src_mode, dst_mode, src_sha, dst_sha, raw_status = fields[:5]
        status_code = raw_status[0]
        score = int(raw_status[1:]) if len(raw_status) > 1 and raw_status[1:].isdigit() else None

        if status_code in {"R", "C"}:
            if i + 1 >= len(tokens):
                break
            src_path = tokens[i].decode("utf-8", errors="surrogateescape")
            dst_path = tokens[i + 1].decode("utf-8", errors="surrogateescape")
            i += 2
        else:
            if i >= len(tokens):
                break
            src_path = tokens[i].decode("utf-8", errors="surrogateescape")
            dst_path = None
            i += 1

        primary = dst_path if dst_path is not None else src_path
        entries.append(
            DiffEntry(
                status=status_code,
                score=score,
                src_mode=src_mode,
                dst_mode=dst_mode,
                src_sha=src_sha,
                dst_sha=dst_sha,
                src_path=src_path,
                dst_path=dst_path,
                is_binary=(primary in binary_paths),
            )
        )
    return entries


_BARE_LF_RE = re.compile(rb"(?<!\r)\n")


def convert_lf_to_crlf(data: bytes) -> bytes:
    """Convert bare LF endings to CRLF without turning existing CRLF into CR-CR-LF."""
    return _BARE_LF_RE.sub(b"\r\n", data)


def read_target_ours_canonical(
    repo_root: Path,
    *,
    blobs: BlobReader,
    ours_sha: str,
    rel_path: str,
    dry_run: bool,
    is_binary: bool,
) -> tuple[bytes, bool]:
    """Read our target file in canonical Git blob form plus CRLF preservation flag."""
    target_blob = blobs.read(ours_sha)
    if dry_run or is_binary:
        return target_blob, False

    full_path = repo_root / rel_path
    if not full_path.is_file():
        raise SyncError(f"Expected existing target branch file is missing on disk: {rel_path}")

    disk_bytes = full_path.read_bytes()
    disk_uses_crlf = b"\r\n" in disk_bytes and b"\n" not in disk_bytes.replace(b"\r\n", b"")
    blob_has_crlf = b"\r\n" in target_blob
    if disk_uses_crlf and not blob_has_crlf:
        return disk_bytes.replace(b"\r\n", b"\n"), True
    return disk_bytes, disk_uses_crlf


def detect_disk_crlf(repo_root: Path, rel_path: str, canonical_blob: bytes) -> bool:
    """Check whether our existing working file uses CRLF line endings."""
    full_path = repo_root / rel_path
    if not full_path.is_file():
        raise SyncError(f"Expected existing target branch file is missing on disk: {rel_path}")
    disk_bytes = full_path.read_bytes()
    disk_uses_crlf = b"\r\n" in disk_bytes and b"\n" not in disk_bytes.replace(b"\r\n", b"")
    if disk_uses_crlf:
        return True
    return b"\r\n" in canonical_blob and b"\n" not in canonical_blob.replace(b"\r\n", b"")


def merge_file_modes(
    *,
    ours_mode: str,
    base_mode: str,
    theirs_mode: str,
) -> tuple[str, bool]:
    """Compute a three-way Git regular-file mode merge (`100644` vs `100755`).

    Returns `(resolved_mode, has_conflict)`.
    """
    if base_mode == theirs_mode:
        return ours_mode, False
    if ours_mode == base_mode or ours_mode == theirs_mode:
        return theirs_mode, False
    return ours_mode, True


def apply_file_mode(
    repo_root: Path,
    rel_path: str,
    desired_mode: str,
) -> str | None:
    """Apply and verify `desired_mode` (`100644` / `100755`) in worktree and Git index.

    Returns `None` on success or an explanatory error reason if the mode cannot be preserved.
    """
    if desired_mode not in {"100644", "100755"}:
        return f"Unsupported target file mode '{desired_mode}'."

    dest_file = repo_root / rel_path
    if not dest_file.is_file():
        return f"Cannot apply mode {desired_mode}; target file missing on disk: {rel_path}."

    make_exec = desired_mode == "100755"
    try:
        current_stat = dest_file.stat().st_mode
        if make_exec:
            new_stat = current_stat | stat.S_IXUSR
            if current_stat & stat.S_IRGRP:
                new_stat |= stat.S_IXGRP
            if current_stat & stat.S_IROTH:
                new_stat |= stat.S_IXOTH
        else:
            new_stat = current_stat & ~(stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        os.chmod(dest_file, new_stat)
    except OSError as exc:
        return f"Failed to update filesystem permissions to {desired_mode}: {exc}"

    chmod_flag = "--chmod=+x" if make_exec else "--chmod=-x"
    proc = run_git(repo_root, ["update-index", chmod_flag, "--", rel_path], check=False)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip() or proc.stdout.decode(
            "utf-8", errors="replace"
        ).strip()
        return f"Failed to record mode {desired_mode} in Git index via git update-index: {err}"

    ls_proc = run_git(repo_root, ["ls-files", "-s", "--", rel_path], check=False)
    ls_out = ls_proc.stdout.decode("utf-8", errors="replace").strip()
    actual_mode = ls_out.split()[0] if ls_out else ""
    if actual_mode != desired_mode:
        return (
            f"Git index mode mismatch after update-index: expected {desired_mode}, "
            f"got '{actual_mode or 'unknown'}'."
        )

    if os.name != "nt":
        after_exec = bool(dest_file.stat().st_mode & stat.S_IXUSR)
        if after_exec != make_exec:
            return (
                f"POSIX executable bit mismatch on disk after chmod: expected {desired_mode}, "
                f"owner exec bit is {after_exec}."
            )

    return None


def three_way_merge_bytes(
    *,
    ours: bytes,
    base: bytes,
    theirs: bytes,
    ours_label: str,
    base_label: str,
    theirs_label: str,
) -> tuple[bool, int, bytes]:
    """Perform a 3-way merge using `git merge-file -p`.

    Returns `(clean, conflict_count, merged_bytes)`.
    """
    with tempfile.TemporaryDirectory(prefix="omi-sync-merge-") as tmpdir:
        tmp = Path(tmpdir)
        ours_file = tmp / "ours"
        base_file = tmp / "base"
        theirs_file = tmp / "theirs"
        ours_file.write_bytes(ours)
        base_file.write_bytes(base)
        theirs_file.write_bytes(theirs)

        proc = subprocess.run(
            [
                "git",
                "merge-file",
                "-p",
                "-L",
                ours_label,
                "-L",
                base_label,
                "-L",
                theirs_label,
                str(ours_file),
                str(base_file),
                str(theirs_file),
            ],
            capture_output=True,
            check=False,
        )
        if proc.returncode == 0:
            return True, 0, proc.stdout
        if 0 < proc.returncode < 128:
            return False, proc.returncode, proc.stdout
        stderr = proc.stderr.decode("utf-8", errors="replace").strip()
        raise SyncError(f"git merge-file failed (exit {proc.returncode}): {stderr}")


def build_unified_diff(rel_path: str, before: bytes, after: bytes) -> str:
    """Return a concise unified diff for dry-run output without quadratic slowdowns."""
    max_diff_input_bytes = 200_000
    if len(before) > max_diff_input_bytes or len(after) > max_diff_input_bytes:
        return (
            f"[diff omitted for large file '{rel_path}': "
            f"{len(before)} bytes -> {len(after)} bytes]"
        )
    before_lines = before.decode("utf-8", errors="replace").splitlines(keepends=True)
    after_lines = after.decode("utf-8", errors="replace").splitlines(keepends=True)
    diff_lines = list(
        difflib.unified_diff(
            before_lines,
            after_lines,
            fromfile=f"a/{rel_path}",
            tofile=f"b/{rel_path}",
            n=3,
        )
    )
    return "".join(diff_lines)


def get_untracked_paths(repo_root: Path) -> set[str]:
    """Return the set of untracked file/directory entries currently in working tree."""
    raw = run_git(repo_root, ["ls-files", "--others", "--exclude-standard", "-z"]).stdout
    return {
        token.decode("utf-8", errors="surrogateescape")
        for token in raw.split(b"\x00")
        if token
    }


def is_regular_blob_mode(mode: str) -> bool:
    return mode in {"100644", "100755"}


def classify_and_merge(
    config: SyncConfig,
    report: SyncReport,
    *,
    entries: list[DiffEntry],
    target_files: dict[str, str],
    target_modes: dict[str, str],
    target_dirs: set[str],
    work_root: Path | None = None,
) -> None:
    """Apply selective sync rules and three-way merges onto the dedicated sync branch."""
    effective_root = work_root if work_root is not None else config.repo_root
    skipped_folders_set: set[str] = set()
    client_ref = f"{report.client_remote}/{report.client_branch}"
    total_entries = len(entries)

    with BlobReader(config.repo_root) as blobs:
        for idx, entry in enumerate(entries, start=1):
            if idx % 200 == 0 or idx == total_entries:
                log_progress(config, f"    Processed {idx}/{total_entries} upstream diff entries...")

            report.total_files_compared += 1

            excluded_matches: list[str] = []
            if is_path_excluded(entry.src_path, config.exclude_patterns):
                excluded_matches.append(entry.src_path)
            if (
                entry.dst_path is not None
                and entry.dst_path != entry.src_path
                and is_path_excluded(entry.dst_path, config.exclude_patterns)
            ):
                excluded_matches.append(entry.dst_path)
            if excluded_matches:
                report.excluded_paths_skipped.extend(excluded_matches)
                continue

            if entry.status == "A":
                if entry.src_path in target_files:
                    report.files_requiring_manual_review.append(
                        {
                            "path": entry.src_path,
                            "reason": (
                                f"Client added '{entry.src_path}', which already exists in our "
                                "fork; existing file preserved untouched for manual review."
                            ),
                        }
                    )
                    continue
                report.new_client_files_skipped.append(entry.src_path)
                new_folder = find_new_top_folder(entry.src_path, target_dirs)
                if new_folder:
                    skipped_folders_set.add(new_folder)
                continue

            if entry.status == "D":
                report.deleted_files_skipped.append(entry.src_path)
                continue

            if entry.status == "C":
                dest = entry.primary_path
                if dest in target_files:
                    report.files_requiring_manual_review.append(
                        {
                            "path": dest,
                            "reason": (
                                f"Client copied '{entry.src_path}' -> '{dest}', which already "
                                "exists in our fork; existing file preserved untouched for manual review."
                            ),
                        }
                    )
                    continue
                report.new_client_files_skipped.append(dest)
                new_folder = find_new_top_folder(dest, target_dirs)
                if new_folder:
                    skipped_folders_set.add(new_folder)
                continue

            if entry.status == "R":
                assert entry.dst_path is not None
                if entry.dst_path in target_files:
                    report.files_requiring_manual_review.append(
                        {
                            "path": entry.src_path,
                            "dst_path": entry.dst_path,
                            "reason": (
                                f"Rename conflict: Client renamed '{entry.src_path}' -> '{entry.dst_path}', "
                                f"but '{entry.dst_path}' already exists in target branch; "
                                "existing fork files preserved untouched."
                            ),
                        }
                    )
                    continue
                if entry.src_path not in target_files:
                    report.fork_deleted_files_skipped.append(entry.src_path)
                    continue
                report.files_requiring_manual_review.append(
                    {
                        "path": entry.src_path,
                        "dst_path": entry.dst_path,
                        "reason": (
                            f"Client renamed '{entry.src_path}' -> '{entry.dst_path}', "
                            "which does not exist in our target branch; skipped to avoid creating "
                            "Client-only path."
                        ),
                    }
                )
                continue

            if entry.status in {"M", "T"}:
                target_path = entry.src_path
            else:
                report.files_requiring_manual_review.append(
                    {
                        "path": entry.primary_path,
                        "reason": f"Unsupported git diff status '{entry.status}'.",
                    }
                )
                continue

            if target_path not in target_files:
                report.fork_deleted_files_skipped.append(target_path)
                continue

            report.existing_files_modified.append(target_path)

            ours_mode = target_modes[target_path]
            if (
                entry.status == "T"
                or not is_regular_blob_mode(entry.src_mode)
                or not is_regular_blob_mode(entry.dst_mode)
                or not is_regular_blob_mode(ours_mode)
            ):
                report.files_requiring_manual_review.append(
                    {
                        "path": target_path,
                        "reason": (
                            f"File mode/type changed upstream ({entry.src_mode} -> {entry.dst_mode}, "
                            f"fork mode {ours_mode}); requires manual review."
                        ),
                    }
                )
                continue

            desired_mode, mode_conflict = merge_file_modes(
                ours_mode=ours_mode,
                base_mode=entry.src_mode,
                theirs_mode=entry.dst_mode,
            )
            if mode_conflict:
                report.files_requiring_manual_review.append(
                    {
                        "path": target_path,
                        "reason": (
                            f"Conflicting executable mode change: fork has {ours_mode}, "
                            f"upstream changed {entry.src_mode} -> {entry.dst_mode}."
                        ),
                    }
                )
                continue

            mode_changed = desired_mode != ours_mode
            ours_sha = target_files[target_path]
            base_sha = entry.src_sha
            theirs_sha = entry.dst_sha
            same_content_blob = base_sha == theirs_sha or ours_sha == theirs_sha

            if entry.is_binary and not same_content_blob:
                report.files_requiring_manual_review.append(
                    {
                        "path": target_path,
                        "reason": "Binary file modified upstream; three-way text merge not possible.",
                    }
                )
                continue

            ours_bytes = b""
            merged_bytes = b""
            write_crlf = False
            content_changed = False

            if not same_content_blob:
                # Fast path: when our target did not modify the file since the common ancestor,
                # the 3-way merge equals `theirs_bytes` with zero conflicts.
                if ours_sha == base_sha:
                    base_bytes = blobs.read(base_sha)
                    merged_bytes = blobs.read(theirs_sha)
                    ours_bytes = base_bytes
                    content_changed = merged_bytes != ours_bytes
                    if not config.dry_run:
                        write_crlf = detect_disk_crlf(effective_root, target_path, base_bytes)
                else:
                    base_bytes = blobs.read(base_sha)
                    theirs_bytes = blobs.read(theirs_sha)
                    ours_bytes, write_crlf = read_target_ours_canonical(
                        effective_root,
                        blobs=blobs,
                        ours_sha=ours_sha,
                        rel_path=target_path,
                        dry_run=config.dry_run,
                        is_binary=entry.is_binary,
                    )

                    clean, conflict_count, merged_bytes = three_way_merge_bytes(
                        ours=ours_bytes,
                        base=base_bytes,
                        theirs=theirs_bytes,
                        ours_label=f"ours ({config.target_branch})",
                        base_label=f"common-ancestor ({report.merge_base[:10]})",
                        theirs_label=f"client ({client_ref}@{report.client_commit[:10]})",
                    )

                    if not clean:
                        preview = (
                            build_unified_diff(target_path, ours_bytes, merged_bytes)
                            if (
                                config.all_diffs
                                or len(report.merge_conflicts) < DEFAULT_MAX_DIFF_FILES
                            )
                            else ""
                        )
                        report.merge_conflicts.append(
                            {
                                "path": target_path,
                                "conflict_regions": conflict_count,
                                "preview": preview,
                            }
                        )
                        report.files_requiring_manual_review.append(
                            {
                                "path": target_path,
                                "reason": (
                                    f"{conflict_count} overlapping merge conflict(s) detected; "
                                    "existing file left unchanged (not overwritten)."
                                ),
                            }
                        )
                        continue
                    content_changed = merged_bytes != ours_bytes

            if not content_changed and not mode_changed:
                report.files_already_up_to_date.append(target_path)
                continue

            if config.dry_run:
                report.files_successfully_merged.append(target_path)
                if mode_changed:
                    report.mode_changes_applied.append(
                        {
                            "path": target_path,
                            "from_mode": ours_mode,
                            "to_mode": desired_mode,
                        }
                    )
                if config.all_diffs or len(report.dry_run_diffs) < DEFAULT_MAX_DIFF_FILES:
                    diff_parts: list[str] = []
                    if mode_changed:
                        diff_parts.append(f"old mode {ours_mode}\nnew mode {desired_mode}")
                    if content_changed:
                        diff_parts.append(
                            build_unified_diff(target_path, ours_bytes, merged_bytes).rstrip()
                        )
                    report.dry_run_diffs[target_path] = "\n".join(diff_parts) + "\n"
            else:
                if content_changed:
                    dest_file = effective_root / target_path
                    out_bytes = (
                        convert_lf_to_crlf(merged_bytes) if write_crlf else merged_bytes
                    )
                    dest_file.write_bytes(out_bytes)

                mode_error: str | None = None
                if mode_changed or (content_changed and desired_mode == "100755"):
                    mode_error = apply_file_mode(effective_root, target_path, desired_mode)

                if mode_error is not None:
                    report.files_requiring_manual_review.append(
                        {
                            "path": target_path,
                            "reason": (
                                f"File permission change ({ours_mode} -> {desired_mode}) could "
                                f"not be safely preserved: {mode_error}"
                            ),
                        }
                    )
                    if content_changed:
                        report.files_successfully_merged.append(target_path)
                else:
                    report.files_successfully_merged.append(target_path)
                    if mode_changed:
                        report.mode_changes_applied.append(
                            {
                                "path": target_path,
                                "from_mode": ours_mode,
                                "to_mode": desired_mode,
                            }
                        )

    report.new_client_folders_skipped = sorted(skipped_folders_set)


def build_github_pr_url(remote_url: str, target_branch: str, sync_branch: str) -> str:
    """Return a GitHub compare/PR creation URL when `remote_url` points to GitHub."""
    normalized = normalize_git_url(remote_url)
    if not normalized.startswith("github.com/"):
        return ""
    repo_path = normalized[len("github.com/") :].strip("/")
    if repo_path.count("/") < 1:
        return ""
    base_ref = quote(target_branch, safe="/")
    head_ref = quote(sync_branch, safe="/")
    return f"https://github.com/{repo_path}/compare/{base_ref}...{head_ref}?expand=1"


def _parse_porcelain_paths(status_output: str) -> list[str]:
    """Extract repository-relative paths from `git status --porcelain -z` output."""
    paths: list[str] = []
    tokens = status_output.split("\x00")
    idx = 0
    while idx < len(tokens):
        entry = tokens[idx]
        idx += 1
        if not entry:
            continue
        if len(entry) < 4:
            continue
        xy = entry[:2]
        path = entry[3:]
        paths.append(path)
        if xy[0] in {"R", "C"} or xy[1] in {"R", "C"}:
            if idx < len(tokens) and tokens[idx]:
                paths.append(tokens[idx])
            idx += 1
    return paths


def commit_sync_changes(
    config: SyncConfig,
    report: SyncReport,
    *,
    work_root: Path | None = None,
) -> tuple[str, str]:
    """Stage only sync-modified files and create a commit on the sync branch.

    Returns `(commit_hash, commit_status)`. Never creates an empty commit or
    stages unrelated files.
    """
    effective_root = work_root if work_root is not None else config.repo_root
    if report.merge_conflicts:
        return "", "skipped (merge conflicts)"
    if not report.files_successfully_merged:
        return "", "skipped (no changes)"

    allowed_paths = set(report.files_successfully_merged)
    status_proc = run_git(effective_root, ["status", "--porcelain", "-z"])
    dirty_paths = _parse_porcelain_paths(
        status_proc.stdout.decode("utf-8", errors="surrogateescape")
    )
    if not dirty_paths:
        return "", "skipped (no changes)"

    unexpected_paths = sorted(p for p in dirty_paths if p not in allowed_paths)
    if unexpected_paths:
        raise SyncError(
            "Safety guard triggered before commit: unexpected modified/untracked path(s) "
            "outside synced files: " + ", ".join(unexpected_paths)
        )

    staged_targets = sorted(allowed_paths & set(dirty_paths))
    if not staged_targets:
        return "", "skipped (no changes)"

    pathspec_bytes = (
        b"\x00".join(
            path.encode("utf-8", errors="surrogateescape") for path in staged_targets
        )
        + b"\x00"
    )
    run_git(
        effective_root,
        ["add", "--pathspec-from-file=-", "--pathspec-file-nul"],
        input_bytes=pathspec_bytes,
    )

    diff_cached = run_git(effective_root, ["diff", "--cached", "--quiet"], check=False)
    if diff_cached.returncode == 0:
        return "", "skipped (no changes)"
    if diff_cached.returncode not in {0, 1}:
        stderr = (diff_cached.stderr or b"").decode("utf-8", errors="replace").strip()
        raise SyncError(f"Failed to inspect staged sync changes: {stderr}")

    commit_msg = report.suggested_commit_message
    run_git(effective_root, ["commit", "-m", commit_msg])
    commit_hash = run_git_text(effective_root, ["rev-parse", "HEAD"])
    return commit_hash, "committed"


def push_sync_branch(
    config: SyncConfig,
    report: SyncReport,
    *,
    work_root: Path | None = None,
) -> tuple[str, str]:
    """Push the committed sync branch to `config.target_remote` without force.

    Never pushes to `config.target_branch` (`main`) or `report.client_remote`.
    Returns `(push_status, push_error)`.
    """
    effective_root = work_root if work_root is not None else config.repo_root
    if not report.sync_branch or report.sync_branch in {
        config.target_branch,
        f"refs/heads/{config.target_branch}",
    }:
        raise SyncError(
            f"Refusing to push protected target branch '{config.target_branch}'."
        )
    if config.target_remote == report.client_remote:
        raise SyncError(
            f"Refusing to push to client upstream remote '{report.client_remote}'."
        )

    current_head = run_git_text(effective_root, ["symbolic-ref", "--short", "HEAD"])
    if current_head != report.sync_branch:
        raise SyncError(
            f"Safety guard triggered before push: HEAD is '{current_head}', "
            f"expected sync branch '{report.sync_branch}'."
        )

    if not report.commit_hash:
        return "skipped (no commit)", ""

    refspec = f"refs/heads/{report.sync_branch}:refs/heads/{report.sync_branch}"
    proc = run_git(
        effective_root,
        ["push", "-u", config.target_remote, refspec],
        check=False,
    )
    if proc.returncode != 0:
        stderr = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
        stdout = (proc.stdout or b"").decode("utf-8", errors="replace").strip()
        detail = stderr or stdout or f"exit code {proc.returncode}"
        return "failed", detail
    return "pushed", ""


def build_pr_preparation(report: SyncReport) -> tuple[str, str, str]:
    """Generate suggested commit message and PR metadata (without committing or opening a PR)."""
    client_ref = f"{report.client_remote}/{report.client_branch}"
    short_client = report.client_commit[:10]
    short_base = report.merge_base[:10]
    title = f"sync: merge upstream {client_ref} ({short_client}) into {report.target_branch}"
    body_lines = [
        "## Summary",
        f"- Selectively synced existing files from `{client_ref}` (`{short_client}`, common ancestor `{short_base}`) onto `{report.sync_branch}` branched from `{report.target_remote}/{report.target_branch}` (`{report.target_commit[:10]}`).",
        f"- Local `{report.target_branch}` was not modified or checked out.",
        "",
        "## Sync Counts",
        f"- Files merged: {len(report.files_successfully_merged)}",
        f"- Mode changes preserved: {len(report.mode_changes_applied)}",
        f"- Excluded paths untouched: {len(report.excluded_paths_skipped)}",
        f"- Fork-deleted files skipped: {len(report.fork_deleted_files_skipped)}",
        f"- New upstream files skipped: {len(report.new_client_files_skipped)}",
        f"- Upstream deletions skipped: {len(report.deleted_files_skipped)}",
        f"- Merge conflicts: {len(report.merge_conflicts)}",
        f"- Manual review items: {len(report.files_requiring_manual_review)}",
    ]
    if report.files_requiring_manual_review:
        body_lines.extend(["", "## Manual Review Required"])
        for item in report.files_requiring_manual_review[:25]:
            label = (
                f"{item['path']} -> {item['dst_path']}"
                if "dst_path" in item
                else item["path"]
            )
            body_lines.append(f"- `{label}`: {item['reason']}")
        if len(report.files_requiring_manual_review) > 25:
            body_lines.append(
                f"- ... and {len(report.files_requiring_manual_review) - 25} more item(s)"
            )
    return title, title, "\n".join(body_lines)


def sync_client_main(config: SyncConfig) -> tuple[int, SyncReport]:
    """Execute the full Client-to-Target selective sync pipeline on a dedicated sync branch."""
    log_progress(config, "[1/5] Verifying repository state and read-only Client remote...")
    client_remote = ensure_readonly_client_remote(config)
    started_branch, is_clean = check_worktree_state(config)
    fetch_histories(config, client_remote)

    client_ref = f"{client_remote}/{config.client_branch}"
    target_remote_ref = f"{config.target_remote}/{config.target_branch}"

    log_progress(config, "[4/5] Creating/validating sync branch from origin/main and analyzing net Client changes...")
    target_sha, sync_branch = resolve_target_base_and_branch(
        config,
        target_remote_ref=target_remote_ref,
    )
    client_sha, merge_base = compute_merge_base(
        config.repo_root,
        target_sha=target_sha,
        target_label=target_remote_ref,
        client_ref=client_ref,
    )

    commit_count_str = run_git_text(config.repo_root, ["rev-list", "--count", f"{merge_base}..{client_sha}"])
    commits_count = int(commit_count_str) if commit_count_str else 0
    commits_preview_raw = run_git_text(
        config.repo_root,
        ["log", "--oneline", "-n", "25", f"{merge_base}..{client_sha}"],
    )
    commits_preview = [line for line in commits_preview_raw.splitlines() if line.strip()]

    applied_branch = started_branch if config.dry_run else sync_branch
    report = SyncReport(
        client_url=config.client_url,
        client_remote=client_remote,
        client_branch=config.client_branch,
        target_url=config.target_url,
        target_remote=config.target_remote,
        target_branch=config.target_branch,
        client_commit=client_sha,
        target_commit=target_sha,
        started_on_branch=started_branch,
        applied_to_branch=applied_branch,
        sync_branch=sync_branch,
        merge_base=merge_base,
        dry_run=config.dry_run,
        working_tree_clean=is_clean,
        exclude_patterns=list(config.exclude_patterns),
        client_commits_count=commits_count,
        client_commits_preview=commits_preview,
    )

    target_files, target_modes, target_dirs = get_tree_inventory(config.repo_root, target_sha)
    entries = parse_diff_entries(config.repo_root, merge_base, client_sha)
    log_progress(
        config,
        f"    Common ancestor {merge_base[:10]} -> {len(entries)} changed file(s) across {commits_count} Client commit(s).",
    )

    origin_url = run_git_text(config.repo_root, ["remote", "get-url", config.target_remote], check=False)

    if config.dry_run:
        classify_and_merge(
            config,
            report,
            entries=entries,
            target_files=target_files,
            target_modes=target_modes,
            target_dirs=target_dirs,
            work_root=config.repo_root,
        )
        commit_msg, pr_title, pr_body = build_pr_preparation(report)
        report.suggested_commit_message = commit_msg
        report.suggested_pr_title = pr_title
        report.suggested_pr_body = pr_body
        report.pr_url = build_github_pr_url(
            origin_url or config.target_url,
            config.target_branch,
            report.sync_branch,
        )
        log_progress(config, "[5/5] Verifying safety guards, committing, and pushing sync branch...")
        report.commit_status = "skipped (dry-run)"
        report.push_status = "skipped (dry-run)"
        return EXIT_OK, report

    with IsolatedSyncWorktree(
        config.repo_root,
        sync_branch=sync_branch,
        base_sha=target_sha,
        target_remote_ref=target_remote_ref,
    ) as wt_root:
        untracked_before = get_untracked_paths(wt_root)

        classify_and_merge(
            config,
            report,
            entries=entries,
            target_files=target_files,
            target_modes=target_modes,
            target_dirs=target_dirs,
            work_root=wt_root,
        )

        commit_msg, pr_title, pr_body = build_pr_preparation(report)
        report.suggested_commit_message = commit_msg
        report.suggested_pr_title = pr_title
        report.suggested_pr_body = pr_body
        report.pr_url = build_github_pr_url(
            origin_url or config.target_url,
            config.target_branch,
            report.sync_branch,
        )

        log_progress(config, "[5/5] Verifying safety guards, committing, and pushing sync branch...")
        untracked_after = get_untracked_paths(wt_root)
        created_paths = sorted(untracked_after - untracked_before)
        if created_paths:
            raise SyncError(
                "Safety guard triggered: unexpected untracked files/folders were created: "
                + ", ".join(created_paths)
            )

        if report.merge_conflicts:
            report.commit_status = "skipped (merge conflicts)"
            report.push_status = "skipped (merge conflicts)"
            return EXIT_CONFLICTS, report

        commit_hash, commit_status = commit_sync_changes(config, report, work_root=wt_root)
        report.commit_hash = commit_hash
        report.commit_status = commit_status
        if commit_hash:
            report.commit_message = report.suggested_commit_message

        if not commit_hash:
            report.push_status = "skipped (no changes)"
            return EXIT_OK, report

        push_status, push_error = push_sync_branch(config, report, work_root=wt_root)
        report.push_status = push_status
        report.push_error = push_error
        if push_status == "failed":
            return EXIT_ERROR, report

    return EXIT_OK, report


def format_report(report: SyncReport, *, max_diff_files: int = DEFAULT_MAX_DIFF_FILES) -> str:
    """Format a human-readable summary matching all reporting requirements."""
    if report.dry_run:
        mode = f"DRY RUN (planned sync branch: {report.sync_branch}; no working tree files modified)"
    elif report.push_status == "pushed":
        mode = f"COMMITTED & PUSHED TO '{report.target_remote}/{report.applied_to_branch}'"
    elif report.commit_hash:
        mode = f"COMMITTED ON '{report.applied_to_branch}' (push: {report.push_status or 'not pushed'})"
    else:
        mode = f"APPLIED TO SYNC BRANCH '{report.applied_to_branch}' ({report.commit_status or 'not committed'})"
    lines = [
        "=" * 72,
        f"Selective Client-to-Main Sync Summary [{mode}]",
        "=" * 72,
        f"Client Repository       : {report.client_url} ({report.client_remote}/{report.client_branch} @ {report.client_commit[:10]})",
        f"Target Base Ref         : {report.target_url} ({report.target_remote}/{report.target_branch} @ {report.target_commit[:10]})",
        f"Started On Branch       : {report.started_on_branch}",
        f"Sync Branch             : {report.sync_branch} (local '{report.target_branch}' untouched)",
        f"Common Ancestor (Base)  : {report.merge_base[:10]}",
        f"Working Tree Clean      : {'yes' if report.working_tree_clean else 'no (warn-only in dry-run)'}",
        f"Exclude Patterns        : {', '.join(report.exclude_patterns) if report.exclude_patterns else '(none)'}",
        f"Client Commits Included : {report.client_commits_count}",
    ]
    if report.client_commits_preview:
        for c in report.client_commits_preview:
            lines.append(f"    {c}")
        if report.client_commits_count > len(report.client_commits_preview):
            remaining = report.client_commits_count - len(report.client_commits_preview)
            lines.append(f"    ... and {remaining} more commit(s)")

    merge_label = "Files eligible to merge " if report.dry_run else "Files successfully merged"
    mode_label = "Mode changes planned    " if report.dry_run else "Mode changes applied    "
    lines.extend(
        [
            "-" * 72,
            f"Total files compared         : {report.total_files_compared}",
            f"Existing files modified      : {len(report.existing_files_modified)}",
            f"{merge_label:28s} : {len(report.files_successfully_merged)}",
            f"{mode_label:28s} : {len(report.mode_changes_applied)}",
            f"Already up-to-date           : {len(report.files_already_up_to_date)}",
            f"Excluded paths skipped       : {len(report.excluded_paths_skipped)}",
            f"Fork-deleted files skipped   : {len(report.fork_deleted_files_skipped)}",
            f"New Client files skipped     : {len(report.new_client_files_skipped)}",
            f"New Client folders skipped   : {len(report.new_client_folders_skipped)}",
            f"Deleted files skipped        : {len(report.deleted_files_skipped)}",
            f"Merge conflicts              : {len(report.merge_conflicts)}",
            f"Files requiring manual review: {len(report.files_requiring_manual_review)}",
        ]
    )

    def _add_list_section(title: str, items: list[str]) -> None:
        if not items:
            return
        lines.append(f"\n{title} ({len(items)}):")
        for item in items:
            lines.append(f"  - {item}")

    _add_list_section(
        (
            f"Files to merge on sync branch '{report.sync_branch}' (dry-run)"
            if report.dry_run
            else f"Files successfully merged on sync branch '{report.sync_branch}'"
        ),
        report.files_successfully_merged,
    )
    if report.mode_changes_applied:
        title = "Mode changes (dry-run)" if report.dry_run else "Mode changes preserved"
        lines.append(f"\n{title} ({len(report.mode_changes_applied)}):")
        for mc in report.mode_changes_applied:
            lines.append(f"  - {mc['path']}: {mc['from_mode']} -> {mc['to_mode']}")
    _add_list_section("Excluded paths skipped (--exclude)", report.excluded_paths_skipped)
    _add_list_section("Fork-deleted files skipped (deleted in fork)", report.fork_deleted_files_skipped)
    _add_list_section("New Client folders skipped", report.new_client_folders_skipped)
    _add_list_section("New Client files skipped", report.new_client_files_skipped)
    _add_list_section("Deleted files skipped", report.deleted_files_skipped)

    if report.merge_conflicts:
        lines.append(f"\nMerge conflicts ({len(report.merge_conflicts)}):")
        for conflict in report.merge_conflicts:
            lines.append(
                f"  - {conflict['path']} ({conflict['conflict_regions']} conflict region(s)) "
                "[existing file preserved untouched]"
            )

    if report.files_requiring_manual_review:
        lines.append(
            f"\nFiles requiring manual review ({len(report.files_requiring_manual_review)}):"
        )
        for item in report.files_requiring_manual_review:
            label = (
                f"{item['path']} -> {item['dst_path']}"
                if "dst_path" in item
                else item["path"]
            )
            lines.append(f"  - {label}: {item['reason']}")

    if report.dry_run and report.dry_run_diffs:
        diff_items = list(report.dry_run_diffs.items())
        shown = diff_items if max_diff_files <= 0 else diff_items[:max_diff_files]
        lines.append("\nProposed changes preview (dry-run):")
        for path, diff_text in shown:
            lines.append(f"\n--- Proposed merge for {path} ---")
            lines.append(diff_text.rstrip())
        if max_diff_files > 0 and len(diff_items) > max_diff_files:
            lines.append(
                f"\n... showing {max_diff_files} of {len(diff_items)} proposed diffs "
                "(pass --all-diffs to print every file diff)."
            )

    lines.extend(
        [
            "\nCommit & Push Status:",
            f"  Original branch    : {report.started_on_branch} (preserved; never switched)",
            f"  Sync branch        : {report.sync_branch} (from {report.target_remote}/{report.target_branch})",
            f"  Client commit      : {report.client_commit}",
            f"  Our main commit    : {report.target_commit}",
            f"  Files changed      : {len(report.files_successfully_merged)}",
            f"  Commit status      : {report.commit_status or ('dry-run' if report.dry_run else 'not committed')}",
            f"  Commit hash        : {report.commit_hash or '(none)'}",
            f"  Commit message     : {report.commit_message or '(none)'}",
            f"  Push status        : {report.push_status or ('dry-run' if report.dry_run else 'not pushed')}",
        ]
    )
    if report.push_error:
        lines.append(f"  Push error         : {report.push_error}")
        lines.append(
            f"  Recovery           : Local commit {report.commit_hash[:10]} on '{report.sync_branch}' "
            f"was preserved. Run: git push -u {report.target_remote} {report.sync_branch}"
        )

    lines.append("\nPR Preparation (manual PR creation/merge; never auto-merged):")
    lines.append(f"  Suggested PR title : {report.suggested_pr_title}")
    if report.pr_url:
        lines.append(f"  GitHub PR URL      : {report.pr_url}")
    if report.dry_run:
        lines.extend(
            [
                "  Next steps (dry-run):",
                "    Re-run without --dry-run to apply, commit, and push the sync branch.",
            ]
        )
    elif report.push_status == "pushed":
        lines.extend(
            [
                "  Next steps (open PR manually when ready):",
                f"    gh pr create --base {report.target_branch} --head {report.sync_branch} --title \"{report.suggested_pr_title}\"",
            ]
        )
    elif report.commit_hash:
        lines.extend(
            [
                "  Next steps (push preserved commit, then open PR):",
                f"    git push -u {report.target_remote} {report.sync_branch}",
                f"    gh pr create --base {report.target_branch} --head {report.sync_branch} --title \"{report.suggested_pr_title}\"",
            ]
        )
    else:
        lines.extend(
            [
                "  Next steps:",
                "    git status && git diff",
            ]
        )

    lines.append("=" * 72)
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Selectively merge net upstream Client main changes into a new sync branch "
            "created from `<target-remote>/<target-branch>` without modifying local `main`."
        )
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Analyze and preview eligible changes against origin/main without modifying files or branches.",
    )
    parser.add_argument(
        "--all-diffs",
        action="store_true",
        help=f"In --dry-run, print all proposed file diffs instead of capping at {DEFAULT_MAX_DIFF_FILES}.",
    )
    parser.add_argument(
        "--sync-branch",
        default=None,
        help=(
            "New sync branch name to create from `<target-remote>/<target-branch>` "
            "(default: sync/client-main-<UTC-timestamp>). Cannot be `main` or an existing branch."
        ),
    )
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        help=(
            "Protected fork file, directory, or glob pattern to leave untouched during sync "
            "(can be passed multiple times, e.g. `--exclude backend/config/ --exclude '*.lock'`)."
        ),
    )
    parser.add_argument(
        "--client-url",
        default=DEFAULT_CLIENT_URL,
        help=f"Read-only Client source Git URL (default: {DEFAULT_CLIENT_URL}).",
    )
    parser.add_argument(
        "--client-remote",
        default=DEFAULT_CLIENT_REMOTE,
        help=f"Git remote name used for Client source (default: {DEFAULT_CLIENT_REMOTE}).",
    )
    parser.add_argument(
        "--client-branch",
        default=DEFAULT_CLIENT_BRANCH,
        help=f"Client source branch name (default: {DEFAULT_CLIENT_BRANCH}).",
    )
    parser.add_argument(
        "--target-url",
        default=DEFAULT_TARGET_URL,
        help=f"Target repository URL for reporting/verification (default: {DEFAULT_TARGET_URL}).",
    )
    parser.add_argument(
        "--target-remote",
        default=DEFAULT_TARGET_REMOTE,
        help=f"Target repository remote name (default: {DEFAULT_TARGET_REMOTE}).",
    )
    parser.add_argument(
        "--target-branch",
        default=DEFAULT_TARGET_BRANCH,
        help=f"Target base branch name (default: {DEFAULT_TARGET_BRANCH}).",
    )
    parser.add_argument(
        "--verify-target-url",
        action="store_true",
        help="Require target remote URL to match --target-url (normalizing HTTPS and SSH GitHub URLs).",
    )
    parser.add_argument(
        "--no-fetch",
        action="store_true",
        help="Use already-fetched remote refs without querying remotes (useful for offline dry runs).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print structured JSON summary instead of formatted text.",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        help="Path inside target repository (defaults to current working directory).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        start_dir = args.repo_root.resolve() if args.repo_root else Path.cwd()
        repo_root = resolve_repo_root(start_dir)
        config = SyncConfig(
            repo_root=repo_root,
            client_url=args.client_url,
            client_remote=args.client_remote,
            client_branch=args.client_branch,
            target_url=args.target_url,
            target_remote=args.target_remote,
            target_branch=args.target_branch,
            sync_branch=args.sync_branch,
            exclude_patterns=tuple(args.exclude),
            dry_run=args.dry_run,
            no_fetch=args.no_fetch,
            json_output=args.json,
            verify_target_url=args.verify_target_url,
            all_diffs=args.all_diffs,
        )
        exit_code, report = sync_client_main(config)
    except SyncError as exc:
        if args.json:
            print(json.dumps({"error": str(exc)}), file=sys.stderr)
        else:
            print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_ERROR

    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        max_diffs = 0 if config.all_diffs else DEFAULT_MAX_DIFF_FILES
        print(format_report(report, max_diff_files=max_diffs), flush=True)
    if report.push_error:
        print(
            f"ERROR: Failed to push sync branch '{report.sync_branch}' to '{config.target_remote}': "
            f"{report.push_error}. Local commit {report.commit_hash} has been preserved.",
            file=sys.stderr,
        )
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
