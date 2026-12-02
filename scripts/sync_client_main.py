#!/usr/bin/env python3
"""Selectively synchronize upstream Client main changes into our target `main` branch.

Default remotes and branches:
  Client source : https://github.com/BasedHardware/omi.git (branch: main)
  Target repo   : https://github.com/lectustechnologies/cdp-data-platform-omi.git (branch: main)

Behavior:
  - Always compares Client `main` against our `main` branch (never targets or
    modifies feature branches).
  - Configures a read-only `client-upstream` remote (`pushurl = no_push`)
    without altering `origin` or creating a separate local Client clone.
  - Fetches Client `main` and Target `main` directly via Git.
  - Under `--dry-run`: previews net changes between our `main` and Client `main`
    without modifying any files or switching branches.
  - Under live execution: verifies the working tree has no uncommitted changes,
    switches cleanly to `main` (if not already on `main`), fast-forwards `main`
    to `origin/main` if behind (stopping safely if diverged), and applies 3-way
    merges (`git merge-file`) ONLY to regular files already existing in our
    `main` branch.
  - Excludes new Client files, new Client directories, deleted files, and
    unsafe renames/binaries. Conflicts are reported without overwriting files.
  - Never auto-commits or auto-pushes.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
import difflib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import TracebackType
from typing import Iterable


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
    merge_base: str = ""
    dry_run: bool = False
    working_tree_clean: bool = True
    client_commits_count: int = 0
    client_commits_preview: list[str] = field(default_factory=list)
    total_files_compared: int = 0
    existing_files_modified: list[str] = field(default_factory=list)
    files_successfully_merged: list[str] = field(default_factory=list)
    files_already_up_to_date: list[str] = field(default_factory=list)
    new_client_files_skipped: list[str] = field(default_factory=list)
    new_client_folders_skipped: list[str] = field(default_factory=list)
    deleted_files_skipped: list[str] = field(default_factory=list)
    merge_conflicts: list[dict[str, object]] = field(default_factory=list)
    files_requiring_manual_review: list[dict[str, str]] = field(default_factory=list)
    dry_run_diffs: dict[str, str] = field(default_factory=dict)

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
            if self._proc.stdin:
                self._proc.stdin.close()
            self._proc.wait(timeout=5)
        except Exception:
            self._proc.kill()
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
    """Normalize a Git remote URL or local path for equality comparison."""
    cleaned = url.strip().rstrip("/")
    if cleaned.endswith(".git"):
        cleaned = cleaned[:-4]
    if "://" not in cleaned and not cleaned.startswith("git@"):
        try:
            return str(Path(cleaned).resolve()).replace("\\", "/").lower()
        except OSError:
            return cleaned.lower()
    return cleaned.lower()


def run_git(
    repo_root: Path,
    args: list[str],
    *,
    check: bool = True,
    stream_progress: bool = False,
) -> subprocess.CompletedProcess[bytes]:
    """Execute a git command inside `repo_root` returning raw bytes stdout/stderr."""
    cmd = ["git", "--no-pager", *args]
    if stream_progress:
        proc = subprocess.run(cmd, cwd=repo_root, check=False)
    else:
        proc = subprocess.run(
            cmd,
            cwd=repo_root,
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
    """Inspect current HEAD and ensure working tree is clean for live target sync."""
    proc = run_git(config.repo_root, ["symbolic-ref", "--short", "-q", "HEAD"], check=False)
    current_branch = (
        proc.stdout.decode("utf-8", errors="replace").strip()
        if proc.returncode == 0
        else "(detached HEAD)"
    )

    status_out = run_git_text(config.repo_root, ["status", "--porcelain"])
    is_clean = len(status_out.strip()) == 0
    if not is_clean and not config.dry_run:
        raise SyncError(
            "Working tree has uncommitted or untracked changes. Commit or stash your "
            f"changes before syncing into '{config.target_branch}' (or pass --dry-run to preview)."
        )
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


def prepare_target_branch(
    config: SyncConfig,
    *,
    current_branch: str,
    target_remote_ref: str,
) -> str:
    """Validate and prepare target branch (`main`), switching onto it cleanly in live mode.

    Returns the authoritative target commit SHA to compare and merge against.
    """
    remote_proc = run_git(
        config.repo_root,
        ["rev-parse", "--verify", f"{target_remote_ref}^{{commit}}"],
        check=False,
    )
    if remote_proc.returncode != 0:
        raise SyncError(f"Target remote ref '{target_remote_ref}' is unavailable.")
    remote_sha = remote_proc.stdout.decode("utf-8", errors="replace").strip()

    local_ref = f"refs/heads/{config.target_branch}"
    local_proc = run_git(config.repo_root, ["rev-parse", "--verify", local_ref], check=False)
    local_exists = local_proc.returncode == 0
    local_sha = local_proc.stdout.decode("utf-8", errors="replace").strip() if local_exists else ""

    if local_exists:
        local_behind_or_eq = (
            run_git(
                config.repo_root,
                ["merge-base", "--is-ancestor", local_sha, remote_sha],
                check=False,
            ).returncode
            == 0
        )
        local_ahead_or_eq = (
            run_git(
                config.repo_root,
                ["merge-base", "--is-ancestor", remote_sha, local_sha],
                check=False,
            ).returncode
            == 0
        )
        if not local_behind_or_eq and not local_ahead_or_eq:
            raise SyncError(
                f"Local '{config.target_branch}' ({local_sha[:10]}) has diverged from "
                f"'{target_remote_ref}' ({remote_sha[:10]}). Reconcile '{config.target_branch}' "
                "manually first (this script will not reset or force-overwrite main)."
            )

    if config.dry_run:
        if local_exists and local_sha != remote_sha:
            local_ahead = (
                run_git(
                    config.repo_root,
                    ["merge-base", "--is-ancestor", remote_sha, local_sha],
                    check=False,
                ).returncode
                == 0
            )
            if local_ahead:
                return local_sha
        return remote_sha

    if not local_exists:
        run_git(
            config.repo_root,
            ["checkout", "-b", config.target_branch, target_remote_ref],
        )
    elif current_branch != config.target_branch:
        run_git(config.repo_root, ["checkout", config.target_branch])

    run_git(config.repo_root, ["merge", "--ff-only", target_remote_ref])
    return run_git_text(config.repo_root, ["rev-parse", "HEAD"])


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


def get_tree_index(repo_root: Path, tree_ref: str) -> tuple[dict[str, str], set[str]]:
    """Return `(file_path -> blob_sha, dir_paths)` existing in `tree_ref`."""
    raw = run_git(repo_root, ["ls-tree", "-r", "-z", tree_ref]).stdout
    files: dict[str, str] = {}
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
        blob_sha = meta_fields[2]
        path = path_bytes.decode("utf-8", errors="surrogateescape")
        files[path] = blob_sha
        parts = path.split("/")
        for idx in range(1, len(parts)):
            dirs.add("/".join(parts[:idx]))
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


def read_target_ours_canonical(
    repo_root: Path,
    *,
    blobs: BlobReader,
    ours_sha: str,
    rel_path: str,
    dry_run: bool,
    is_binary: bool,
) -> tuple[bytes, bool]:
    """Read our target `main` file in canonical Git blob form plus CRLF write flag."""
    target_blob = blobs.read(ours_sha)
    if dry_run or is_binary:
        return target_blob, False

    full_path = repo_root / rel_path
    if not full_path.is_file():
        raise SyncError(f"Expected existing target main file is missing on disk: {rel_path}")

    disk_bytes = full_path.read_bytes()
    use_crlf = b"\r\n" in disk_bytes and b"\r\n" not in target_blob
    if use_crlf:
        return disk_bytes.replace(b"\r\n", b"\n"), True
    return disk_bytes, False


def detect_disk_crlf(repo_root: Path, rel_path: str, canonical_blob: bytes) -> bool:
    """Check whether clean disk checkout converted LF -> CRLF via core.autocrlf."""
    full_path = repo_root / rel_path
    if not full_path.is_file():
        raise SyncError(f"Expected existing target main file is missing on disk: {rel_path}")
    disk_bytes = full_path.read_bytes()
    return b"\r\n" in disk_bytes and b"\r\n" not in canonical_blob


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
    target_dirs: set[str],
) -> None:
    """Apply selective sync rules and three-way merges targeting our `main` branch."""
    skipped_folders_set: set[str] = set()
    client_ref = f"{report.client_remote}/{report.client_branch}"
    total_entries = len(entries)

    with BlobReader(config.repo_root) as blobs:
        for idx, entry in enumerate(entries, start=1):
            if idx % 200 == 0 or idx == total_entries:
                log_progress(config, f"    Processed {idx}/{total_entries} upstream diff entries...")

            report.total_files_compared += 1

            if entry.status == "A":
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
                report.new_client_files_skipped.append(dest)
                new_folder = find_new_top_folder(dest, target_dirs)
                if new_folder:
                    skipped_folders_set.add(new_folder)
                continue

            if entry.status == "R":
                assert entry.dst_path is not None
                if entry.dst_path not in target_files:
                    new_folder = find_new_top_folder(entry.dst_path, target_dirs)
                    if new_folder:
                        skipped_folders_set.add(new_folder)
                    report.files_requiring_manual_review.append(
                        {
                            "path": entry.src_path,
                            "reason": (
                                f"Client renamed '{entry.src_path}' -> '{entry.dst_path}', "
                                "which does not exist in our main branch; skipped to avoid creating Client-only path."
                            ),
                        }
                    )
                    continue
                target_path = entry.dst_path
            elif entry.status in {"M", "T"}:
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
                report.new_client_files_skipped.append(target_path)
                new_folder = find_new_top_folder(target_path, target_dirs)
                if new_folder:
                    skipped_folders_set.add(new_folder)
                continue

            report.existing_files_modified.append(target_path)

            if entry.status == "T" or not (
                is_regular_blob_mode(entry.src_mode) and is_regular_blob_mode(entry.dst_mode)
            ):
                report.files_requiring_manual_review.append(
                    {
                        "path": target_path,
                        "reason": (
                            f"File mode/type changed upstream ({entry.src_mode} -> {entry.dst_mode}); "
                            "requires manual review."
                        ),
                    }
                )
                continue

            ours_sha = target_files[target_path]
            base_sha = entry.src_sha
            theirs_sha = entry.dst_sha

            if base_sha == theirs_sha or ours_sha == theirs_sha:
                report.files_already_up_to_date.append(target_path)
                continue

            if entry.is_binary:
                report.files_requiring_manual_review.append(
                    {
                        "path": target_path,
                        "reason": "Binary file modified upstream; three-way text merge not possible.",
                    }
                )
                continue

            # Fast path: when our main did not modify the file since the common ancestor,
            # the 3-way merge equals `theirs_bytes` with zero conflicts.
            if ours_sha == base_sha:
                if config.dry_run:
                    report.files_successfully_merged.append(target_path)
                    if config.all_diffs or len(report.dry_run_diffs) < DEFAULT_MAX_DIFF_FILES:
                        ours_bytes = blobs.read(base_sha)
                        merged_bytes = blobs.read(theirs_sha)
                        report.dry_run_diffs[target_path] = build_unified_diff(
                            target_path, ours_bytes, merged_bytes
                        )
                    continue

                base_bytes = blobs.read(base_sha)
                merged_bytes = blobs.read(theirs_sha)
                ours_bytes = base_bytes
                write_crlf = detect_disk_crlf(config.repo_root, target_path, base_bytes)
            else:
                base_bytes = blobs.read(base_sha)
                theirs_bytes = blobs.read(theirs_sha)
                ours_bytes, write_crlf = read_target_ours_canonical(
                    config.repo_root,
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
                        if (config.all_diffs or len(report.merge_conflicts) < DEFAULT_MAX_DIFF_FILES)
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

            if merged_bytes == ours_bytes:
                report.files_already_up_to_date.append(target_path)
                continue

            report.files_successfully_merged.append(target_path)
            if config.dry_run:
                if config.all_diffs or len(report.dry_run_diffs) < DEFAULT_MAX_DIFF_FILES:
                    report.dry_run_diffs[target_path] = build_unified_diff(
                        target_path, ours_bytes, merged_bytes
                    )
            else:
                dest_file = config.repo_root / target_path
                out_bytes = merged_bytes.replace(b"\n", b"\r\n") if write_crlf else merged_bytes
                dest_file.write_bytes(out_bytes)

    report.new_client_folders_skipped = sorted(skipped_folders_set)


def sync_client_main(config: SyncConfig) -> tuple[int, SyncReport]:
    """Execute the full Client-to-Target `main` selective sync pipeline."""
    log_progress(config, "[1/5] Verifying repository state and read-only Client remote...")
    client_remote = ensure_readonly_client_remote(config)
    started_branch, is_clean = check_worktree_state(config)
    fetch_histories(config, client_remote)

    client_ref = f"{client_remote}/{config.client_branch}"
    target_remote_ref = f"{config.target_remote}/{config.target_branch}"

    log_progress(config, "[4/5] Computing common ancestor and analyzing net Client changes...")
    target_sha = prepare_target_branch(
        config,
        current_branch=started_branch,
        target_remote_ref=target_remote_ref,
    )
    client_sha, merge_base = compute_merge_base(
        config.repo_root,
        target_sha=target_sha,
        target_label=config.target_branch,
        client_ref=client_ref,
    )

    commit_count_str = run_git_text(config.repo_root, ["rev-list", "--count", f"{merge_base}..{client_sha}"])
    commits_count = int(commit_count_str) if commit_count_str else 0
    commits_preview_raw = run_git_text(
        config.repo_root,
        ["log", "--oneline", "-n", "25", f"{merge_base}..{client_sha}"],
    )
    commits_preview = [line for line in commits_preview_raw.splitlines() if line.strip()]

    applied_branch = started_branch if config.dry_run else config.target_branch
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
        merge_base=merge_base,
        dry_run=config.dry_run,
        working_tree_clean=is_clean,
        client_commits_count=commits_count,
        client_commits_preview=commits_preview,
    )

    target_files, target_dirs = get_tree_index(config.repo_root, target_sha)
    entries = parse_diff_entries(config.repo_root, merge_base, client_sha)
    log_progress(
        config,
        f"    Common ancestor {merge_base[:10]} -> {len(entries)} changed file(s) across {commits_count} Client commit(s).",
    )

    untracked_before = get_untracked_paths(config.repo_root)

    classify_and_merge(
        config,
        report,
        entries=entries,
        target_files=target_files,
        target_dirs=target_dirs,
    )

    log_progress(config, "[5/5] Verifying safety guards and formatting summary...")
    if not config.dry_run:
        untracked_after = get_untracked_paths(config.repo_root)
        created_paths = sorted(untracked_after - untracked_before)
        if created_paths:
            raise SyncError(
                "Safety guard triggered: unexpected untracked files/folders were created: "
                + ", ".join(created_paths)
            )

    exit_code = EXIT_CONFLICTS if report.merge_conflicts else EXIT_OK
    return exit_code, report


def format_report(report: SyncReport, *, max_diff_files: int = DEFAULT_MAX_DIFF_FILES) -> str:
    """Format a human-readable summary matching all reporting requirements."""
    mode = (
        "DRY RUN (no working tree files modified)"
        if report.dry_run
        else f"APPLIED TO '{report.target_branch}' WORKING TREE (not committed)"
    )
    lines = [
        "=" * 72,
        f"Selective Client-to-Main Sync Summary [{mode}]",
        "=" * 72,
        f"Client Repository       : {report.client_url} ({report.client_remote}/{report.client_branch} @ {report.client_commit[:10]})",
        f"Target Repository       : {report.target_url} ({report.target_remote}/{report.target_branch} @ {report.target_commit[:10]})",
        f"Started On Branch       : {report.started_on_branch}",
        f"Target Main Branch      : {report.target_branch}"
        + ("" if report.dry_run else f" (checked out: {report.applied_to_branch})"),
        f"Common Ancestor (Base)  : {report.merge_base[:10]}",
        f"Working Tree Clean      : {'yes' if report.working_tree_clean else 'no (warn-only in dry-run)'}",
        f"Client Commits Included : {report.client_commits_count}",
    ]
    if report.client_commits_preview:
        for c in report.client_commits_preview:
            lines.append(f"    {c}")
        if report.client_commits_count > len(report.client_commits_preview):
            remaining = report.client_commits_count - len(report.client_commits_preview)
            lines.append(f"    ... and {remaining} more commit(s)")

    merge_label = "Files eligible to merge " if report.dry_run else "Files successfully merged"
    lines.extend(
        [
            "-" * 72,
            f"Total files compared         : {report.total_files_compared}",
            f"Existing files modified      : {len(report.existing_files_modified)}",
            f"{merge_label:28s} : {len(report.files_successfully_merged)}",
            f"Already up-to-date           : {len(report.files_already_up_to_date)}",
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
        "Files to merge into main (dry-run)" if report.dry_run else "Files successfully merged into main",
        report.files_successfully_merged,
    )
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
            lines.append(f"  - {item['path']}: {item['reason']}")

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

    lines.append("=" * 72)
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Selectively merge net upstream Client main changes into existing "
            "files on our target `main` branch using Git three-way merges."
        )
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Analyze and preview eligible changes against our `main` branch without modifying files.",
    )
    parser.add_argument(
        "--all-diffs",
        action="store_true",
        help=f"In --dry-run, print all proposed file diffs instead of capping at {DEFAULT_MAX_DIFF_FILES}.",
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
        help=f"Target branch to sync into (default: {DEFAULT_TARGET_BRANCH}).",
    )
    parser.add_argument(
        "--verify-target-url",
        action="store_true",
        help="Require target remote URL to strictly match --target-url.",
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
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
