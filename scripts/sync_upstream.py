"""Check and safely sync upstream fribbels/Fribbels-Epic-7-Optimizer updates.

Designed for the forked personal-development workflow (`Fribbels-Epic-7-Optimizer-plus`):
- upstream = https://github.com/fribbels/Fribbels-Epic-7-Optimizer.git (branch: main)
- origin   = https://github.com/Weicoz/Fribbels-Epic-7-Optimizer-plus.git (branches: main, plus, local-dev)

Usage:
    python scripts/sync_upstream.py check [--json] [--no-fetch]
    python scripts/sync_upstream.py sync [--push] [--skip-tests]
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parents[1]

HERO_DATA_FILE = "data/cache/herodata.json"
ARTIFACT_DATA_FILE = "data/cache/artifactdata.json"
LOCALE_PREFIX = "data/locales/"
CACHED_IMAGES_PREFIX = "data/cachedimages/"
BACKEND_PREFIXES = ("backend/", "data/jar/")
FRONTEND_PREFIX = "app/"


def _git_env() -> dict[str, str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "never"
    return env


def _run_git(
    args: list[str],
    *,
    repo_dir: Path = ROOT_DIR,
    check: bool = True,
    timeout: int = 60,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo_dir),
        env=_git_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=check,
    )


def categorize_upstream_files(upstream_files: list[str]) -> dict[str, Any]:
    hero_data_updated = HERO_DATA_FILE in upstream_files
    artifact_data_updated = ARTIFACT_DATA_FILE in upstream_files
    locale_updates = [f for f in upstream_files if f.startswith(LOCALE_PREFIX)]
    image_updates = [f for f in upstream_files if f.startswith(CACHED_IMAGES_PREFIX)]
    backend_updates = [f for f in upstream_files if any(f.startswith(p) for p in BACKEND_PREFIXES)]
    frontend_updates = [f for f in upstream_files if f.startswith(FRONTEND_PREFIX)]
    return {
        "hero_data_updated": hero_data_updated,
        "artifact_data_updated": artifact_data_updated,
        "locale_updates": locale_updates,
        "cached_images_count": len(image_updates),
        "backend_updates": backend_updates,
        "frontend_updates": frontend_updates,
    }


def check_upstream(
    *,
    fetch: bool = True,
    upstream: str = "upstream",
    branch: str = "main",
    repo_dir: Path = ROOT_DIR,
) -> dict[str, Any]:
    remote_ref = f"{upstream}/{branch}"
    if fetch:
        _run_git(["fetch", upstream, branch], repo_dir=repo_dir, timeout=60)

    current_branch = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], repo_dir=repo_dir).stdout.strip()
    head_sha = _run_git(["rev-parse", "--short", "HEAD"], repo_dir=repo_dir).stdout.strip()
    up_probe = _run_git(["rev-parse", "--short", remote_ref], repo_dir=repo_dir, check=False)
    if up_probe.returncode != 0:
        raise RuntimeError(
            f"Remote ref '{remote_ref}' not found locally. Run without --no-fetch (or `git fetch {upstream} {branch}`)."
        )
    upstream_sha = up_probe.stdout.strip()
    dirty = bool(_run_git(["status", "--porcelain"], repo_dir=repo_dir).stdout.strip())

    # Commits present in upstream/main but not yet in HEAD
    log_out = _run_git(
        ["log", f"HEAD..{remote_ref}", "--date=short", "--pretty=format:%h|%ad|%an|%s"],
        repo_dir=repo_dir,
    ).stdout.strip()
    incoming_commits: list[dict[str, str]] = []
    for line in log_out.splitlines():
        if not line.strip():
            continue
        parts = line.split("|", 3)
        if len(parts) == 4:
            incoming_commits.append(
                {"sha": parts[0], "date": parts[1], "author": parts[2], "subject": parts[3]}
            )

    # Commits only on local branch (not in upstream/main)
    local_log = _run_git(
        ["log", f"{remote_ref}..HEAD", "--date=short", "--pretty=format:%h|%ad|%s"],
        repo_dir=repo_dir,
    ).stdout.strip()
    local_commits: list[dict[str, str]] = []
    for line in local_log.splitlines():
        if not line.strip():
            continue
        parts = line.split("|", 2)
        if len(parts) == 3:
            local_commits.append({"sha": parts[0], "date": parts[1], "subject": parts[2]})

    # Files changed upstream vs files changed locally since merge-base
    upstream_files_out = _run_git(["diff", "--name-only", f"HEAD...{remote_ref}"], repo_dir=repo_dir).stdout.strip()
    local_files_out = _run_git(["diff", "--name-only", f"{remote_ref}...HEAD"], repo_dir=repo_dir).stdout.strip()
    upstream_files = sorted(f for f in upstream_files_out.splitlines() if f.strip())
    local_files = sorted(f for f in local_files_out.splitlines() if f.strip())

    categories = categorize_upstream_files(upstream_files)
    overlap_files = sorted(set(upstream_files) & set(local_files))

    return {
        "repo": str(repo_dir),
        "branch": current_branch,
        "head": head_sha,
        "upstream_ref": remote_ref,
        "upstream_head": upstream_sha,
        "working_tree_dirty": dirty,
        "has_updates": len(incoming_commits) > 0,
        "behind_count": len(incoming_commits),
        "ahead_count": len(local_commits),
        "incoming_commits": incoming_commits,
        "local_commits": local_commits,
        "upstream_changed_files_count": len(upstream_files),
        "local_changed_files_count": len(local_files),
        "data_updates": categories,
        "conflict_risk": "overlap" if overlap_files else "none",
        "overlap_files": overlap_files,
    }


def sync_upstream(
    *,
    upstream: str = "upstream",
    origin: str = "origin",
    branch: str = "main",
    push: bool = False,
    run_tests: bool = True,
    repo_dir: Path = ROOT_DIR,
) -> dict[str, Any]:
    info = check_upstream(fetch=True, upstream=upstream, branch=branch, repo_dir=repo_dir)
    if info["working_tree_dirty"]:
        raise RuntimeError("Working tree has uncommitted changes. Commit or stash before syncing.")
    if not info["has_updates"]:
        return {"status": "up_to_date", "synced": False, "details": info}

    remote_ref = f"{upstream}/{branch}"
    rebase = _run_git(["rebase", remote_ref], repo_dir=repo_dir, check=False, timeout=90)
    if rebase.returncode != 0:
        conflict_files = _run_git(
            ["diff", "--name-only", "--diff-filter=U"], repo_dir=repo_dir, check=False
        ).stdout.splitlines()
        _run_git(["rebase", "--abort"], repo_dir=repo_dir, check=False)
        raise RuntimeError(
            f"Rebase onto {remote_ref} hit conflicts and was aborted cleanly. "
            f"Conflicting files: {conflict_files or info['overlap_files']}"
        )

    # Fast-forward local mirror branch (main) if checked-out branch is different (e.g. plus / local-dev)
    if info["branch"] != branch:
        _run_git(["fetch", upstream, f"{branch}:{branch}"], repo_dir=repo_dir, check=False)

    test_summary = "skipped"
    if run_tests:
        test_proc = subprocess.run(
            [sys.executable, "-m", "unittest", "discover", "-s", "tests_mcp", "-p", "test_offline*.py"],
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        if test_proc.returncode != 0:
            raise RuntimeError(
                f"Post-rebase offline tests failed (exit {test_proc.returncode}):\n{test_proc.stderr[-800:]}"
            )
        test_summary = "passed (tests_mcp/test_offline*.py)"

    pushed_refs: list[str] = []
    if push:
        if info["branch"] != branch:
            res_m = _run_git(["push", origin, f"{remote_ref}:refs/heads/{branch}"], repo_dir=repo_dir, check=False)
            if res_m.returncode == 0:
                pushed_refs.append(f"{origin}/{branch}")
        _run_git(["push", "--force-with-lease", origin, info["branch"]], repo_dir=repo_dir)
        pushed_refs.append(f"{origin}/{info['branch']}")

    new_head = _run_git(["rev-parse", "--short", "HEAD"], repo_dir=repo_dir).stdout.strip()
    return {
        "status": "synced",
        "synced": True,
        "new_head": new_head,
        "upstream_head": info["upstream_head"],
        "applied_upstream_commits": info["behind_count"],
        "data_updates": info["data_updates"],
        "tests": test_summary,
        "pushed_refs": pushed_refs,
    }


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(description="Check and safely sync upstream Fribbels updates.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_check = sub.add_parser("check", help="Check upstream for new commits, hero/artifact data, and conflict risk")
    p_check.add_argument("--no-fetch", action="store_true", help="Skip git fetch (inspect local refs only)")
    p_check.add_argument("--json", dest="as_json", action="store_true", help="Print JSON output")

    p_sync = sub.add_parser("sync", help="Safely rebase local branch onto upstream/main (auto-aborts on conflict)")
    p_sync.add_argument("--push", action="store_true", help="Push updated main and local branch to origin")
    p_sync.add_argument("--skip-tests", action="store_true", help="Skip post-rebase unit tests")

    args = parser.parse_args(argv)
    try:
        if args.cmd == "check":
            res = check_upstream(fetch=not args.no_fetch)
            if args.as_json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                print(f"Branch: {res['branch']} ({res['head']}) vs {res['upstream_ref']} ({res['upstream_head']})")
                print(f"Behind upstream: {res['behind_count']} | Local commits ahead: {res['ahead_count']}")
                if res["incoming_commits"]:
                    print("Incoming upstream commits:")
                    for c in res["incoming_commits"][:20]:
                        print(f"  - {c['sha']} ({c['date']}) {c['subject']}")
                du = res["data_updates"]
                if du["hero_data_updated"] or du["artifact_data_updated"] or du["locale_updates"]:
                    print(
                        f"Game data updates: herodata={du['hero_data_updated']}, "
                        f"artifactdata={du['artifact_data_updated']}, locales={len(du['locale_updates'])}, "
                        f"images={du['cached_images_count']}"
                    )
                if res["overlap_files"]:
                    print(f"WARNING: Overlaps with local changes: {res['overlap_files']}")
                elif not res["has_updates"]:
                    print("Already up to date with upstream.")
        else:
            res = sync_upstream(push=args.push, run_tests=not args.skip_tests)
            print(json.dumps(res, ensure_ascii=False, indent=2))
    except Exception as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
