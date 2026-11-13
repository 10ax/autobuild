from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

from autobuild.config import Config
from autobuild.governor import Pace
from autobuild.result import BuildResult
from autobuild.runner import build_runner

# The worktree lanes' prompts. `prompts/<lane>.md` is the source of truth when present; these
# constants keep a lane working (and unit-testable) if the file is missing.
_LANE_PROMPTS = {
    "document": (
        "Document the existing repo: {REPO}. Read and write ONLY inside the worktree "
        "{WORKTREE} (a git worktree of that repo — cd there first). Brief: {BRIEF_PATH}. "
        "Follow the process in {ROOT}/AUTODOC.md exactly."
    ),
    "improve": (
        "Bring the existing repo {REPO} up to the quality standard in the brief {BRIEF_PATH}. "
        "Read and write ONLY inside the worktree {WORKTREE} (a git worktree of that repo — "
        "cd there first). Follow the process in {ROOT}/IMPROVE.md exactly."
    ),
    "implement": (
        "Carry out the implementation plan named by the brief {BRIEF_PATH}, in the existing "
        "repo {REPO}. Read and write ONLY inside the worktree {WORKTREE} (a git worktree of "
        "that repo — cd there first). Follow the process in {ROOT}/IMPLEMENT.md exactly."
    ),
    "review": (
        "Check the finished build of the brief {BRIEF_PATH} in {REPO}. You did not write any "
        "of it: read the repo, run nothing that writes, and follow the process in "
        "{ROOT}/prompts/review.md exactly."
    ),
}
_LANE_PROMPT_FILES = {"document": "autodoc.md", "improve": "improve.md",
                      "implement": "implement.md", "review": "review.md"}


def _lane_prompt(mode: str, brief_path: Path, repo_root: Path, work_dir: Path,
                 cfg: Config) -> str:
    template = _LANE_PROMPTS[mode]
    f = Path(cfg.root) / "prompts" / _LANE_PROMPT_FILES[mode]
    try:
        text = f.read_text().strip()
        if text:
            template = text
    except OSError:
        pass
    return (template.replace("{REPO}", str(repo_root))
                    .replace("{WORKTREE}", str(work_dir))
                    .replace("{BRIEF_PATH}", str(brief_path))
                    .replace("{ROOT}", str(Path(cfg.root))))


def _build_prompt(brief_path: Path, repo_root: Path, cfg: Config, mode: str = "build",
                  work_dir: Path | None = None) -> str:
    """The prompt for one run. A lane's prompts/<lane>.md is the source of truth when
    present; the constants keep a lane working (and unit-testable) if it is missing."""
    if mode in _LANE_PROMPTS:
        return _lane_prompt(mode, brief_path, repo_root, Path(work_dir or repo_root), cfg)
    return (f"Build backlog item: {brief_path}. Target repo dir: {repo_root}. "
            f"Follow the process in {Path(cfg.root)}/CLAUDE.md exactly.")


def build_argv(brief_path: Path, repo_root: Path, model: str, cfg: Config,
               mode: str = "build", work_dir: Path | None = None) -> list[str]:
    """Build the agent argv through the provider seam in runner.py."""
    prompt = _build_prompt(brief_path, repo_root, cfg, mode=mode, work_dir=work_dir)
    return build_runner(getattr(cfg, "provider", "opencode"), cfg).argv(
        prompt, str(repo_root), model, work_dir=str(work_dir) if work_dir else None)


def run_build(brief_path: Path, repo_root: Path, model: str, pace: Pace,
              cfg: Config, mode: str = "build", work_dir: Path | None = None,
              runner=subprocess.run, clock=time.monotonic,
              provider_runner=None, timeout_min: float | None = None) -> BuildResult:
    # `runner` is the injectable process runner tests stand in for; `provider_runner` is
    # the backend (seat vs metered). Keeping them separate means every existing test that
    # fakes the process call keeps working, and the backend stays swappable.
    if provider_runner is None:
        provider_runner = build_runner(getattr(cfg, "provider", "opencode"), cfg)
    prompt = _build_prompt(brief_path, repo_root, cfg, mode=mode, work_dir=work_dir)
    argv = provider_runner.argv(prompt, str(repo_root), model,
                                work_dir=str(work_dir) if work_dir else None)
    # AUTOBUILD_NO_NOTIFY marks THIS build's headless agent (and any subagents) so its Stop hook
    # stays quiet — the daemon sends its own richer ✅/⚠️. Scoped to the build env only, never the
    # daemon, so the daemon's own notify path is unaffected.
    env = dict(os.environ, PACE=("high" if pace.subagents else "low"), AUTOBUILD_NO_NOTIFY="1")
    start = clock()
    try:
        cp = runner(argv, capture_output=True, text=True,
                    timeout=(timeout_min or cfg.per_project_timeout_min) * 60, env=env,
                    **({"cwd": str(work_dir)} if work_dir else {}))
    except subprocess.TimeoutExpired as e:
        # A killed build's captured stdout may still carry cost / a rate_limit_event — recover what
        # we can (keeps weekly spend + the oracle warm) but the run is incomplete, so flag error.
        partial = e.stdout or e.output or ""
        if isinstance(partial, bytes):
            partial = partial.decode("utf-8", "replace")
        result = provider_runner.parse(partial)
        result.is_error = True
        result.duration_s = clock() - start
        result.raw = {**(result.raw or {}), "timeout": True}
        return result
    except OSError as e:
        return BuildResult(is_error=True, cost_usd=0.0,
                           duration_s=clock() - start, raw={"error": str(e)})
    result = provider_runner.parse(cp.stdout or "")
    result.duration_s = clock() - start
    rc = getattr(cp, "returncode", 0)
    if rc != 0:
        result.is_error = True
        result.raw = {**(result.raw or {}), "returncode": rc}
    # A metered backend prints no cost, so read it back from the finished session; the
    # governor's budget is built on that number. An unreadable cost must NEVER be reported
    # as 0.0: record_spend would bank a free build and the learned ceiling would never
    # advance, so real money could be spent while the governor believed nothing was. Treat
    # it as an errored run and say so, rather than inventing a number.
    if provider_runner.metered:
        usage = None
        if result.session_id:
            usage = getattr(provider_runner, "session_usage", lambda *_: None)(result.session_id)
        cost = usage.get("cost") if isinstance(usage, dict) else None
        if not isinstance(cost, (int, float)) or isinstance(cost, bool):
            result.is_error = True
            result.raw = {**(result.raw or {}),
                          "cost_unreadable": (usage if usage is None else "not a number")}
            return result
        provider_runner.apply_usage(usage)
        result.cost_usd = float(cost)
        tokens = usage.get("tokens")
        if isinstance(tokens, dict):
            result.usage = dict(tokens)
    return result


# The verify commands, per package manager. pnpm is what the playbook scaffolds with
# now; npm stays for any repo that still carries a package-lock.json (the six projects
# built before the switch were moved to pnpm on 2026-09-25), because verifying one of
# those with pnpm fails on a lockfile it will not read — an infrastructure failure
# reported as a broken build.
_VERIFY_CMDS = {
    "pnpm": (["pnpm", "test"], ["pnpm", "exec", "tsc", "--noEmit"]),
    "npm": (["npm", "test", "--silent"], ["npx", "tsc", "--noEmit"]),
}


def package_manager(repo_root: Path) -> str:
    """Which package manager this repo speaks, read off its lockfile.

    pnpm wins when both are present: that is a migration in progress, and the pnpm
    lockfile is the newer intent. No lockfile at all means a build died before its
    first install, and pnpm is what the next one will produce.
    """
    if (repo_root / "pnpm-lock.yaml").exists():
        return "pnpm"
    if (repo_root / "package-lock.json").exists():
        return "npm"
    return "pnpm"


def verify_repo(repo_root: Path, runner=subprocess.run, timeout: int = 600) -> bool:
    for cmd in _VERIFY_CMDS[package_manager(repo_root)]:
        try:
            cp = runner(cmd, cwd=str(repo_root), capture_output=True, text=True, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired):
            return False  # missing tool or hung test → treat as failed verify
        if cp.returncode != 0:
            return False
    return True
