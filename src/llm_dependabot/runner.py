"""Plan which prompts are due, and run the agent for each of them."""

import datetime as dt
import os
import signal
import subprocess
import threading
import time
from contextlib import contextmanager, suppress
from typing import TYPE_CHECKING

import filelock
from pydantic import ConfigDict, NonNegativeInt, TypeAdapter, ValidationError

from llm_dependabot.checkouts import (
    SkipRepoError,
    cleanup_finished,
    discovery_incomplete,
    git,
    prepare_checkout,
    processes_in,
    remove_checkout,
    sync_branches,
    worktree_branches,
)
from llm_dependabot.github import add_label, branch_prs
from llm_dependabot.paths import LOCK_FILE, LOG_DIR
from llm_dependabot.shell import log, sh
from llm_dependabot.state import load_state, save_state

# How often to look for the run's pull request while the agent works.
LABEL_POLL_SECONDS = 180
# Give agents time to flush their logs before forcing the process group to stop.
TERMINATE_GRACE_SECONDS = 30
# How long processes an agent left behind get to act on each signal.
LEFTOVER_GRACE_SECONDS = 5
_GIT_CONFIG_COUNT = TypeAdapter(NonNegativeInt, config=ConfigDict(strict=True))

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

    from llm_dependabot.config import Agent, Config, Group, Prompt, PullRequestLabel
    from llm_dependabot.github import PullRequest, Repo
    from llm_dependabot.state import Checkout, State


def planned_runs(
    config: Config,
    group: Group,
    repos: list[Repo],
    state: State,
    forced: list[str],
) -> list[tuple[Repo, Prompt]]:
    """The (repository, prompt) pairs to run, in order.

    Prompts named with --prompt always run; otherwise each prompt runs when
    its cadence makes it due.
    """
    prompts = [config.prompt(name) for name in forced] or config.prompts
    return [
        (repo, prompt)
        for repo in repos
        for prompt in prompts
        if prompt.name in repo.prompts
        and (forced or state.is_due(prompt, repo, group.cadence_for(prompt)))
    ]


def agent_env() -> dict[str, str]:
    """Subprocess environment forcing git reflogs in the agent's worktrees."""
    env = dict(os.environ)
    raw_count = env.get("GIT_CONFIG_COUNT", "0")
    try:
        count = _GIT_CONFIG_COUNT.validate_json(raw_count)
    except ValidationError as exc:
        msg = f"invalid GIT_CONFIG_COUNT: {raw_count!r}"
        raise ValueError(msg) from exc
    env["GIT_CONFIG_COUNT"] = str(count + 1)
    env[f"GIT_CONFIG_KEY_{count}"] = "core.logAllRefUpdates"
    env[f"GIT_CONFIG_VALUE_{count}"] = "always"
    return env


def run_agent(
    agent: Agent,
    worktree: Path,
    prompt: str,
    log_path: Path,
    timeout_hours: float,
) -> int:
    """Run the agent in a worktree, logging its output; return its exit code.

    A run that outlasts its timeout is stopped and returns -1.
    """
    argv, via_stdin = agent.argv(prompt, timeout_hours)
    with log_path.open("w", encoding="utf-8") as out:
        proc = subprocess.Popen(
            argv,
            cwd=worktree,
            env=agent_env(),
            stdin=subprocess.PIPE if via_stdin else subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            encoding="utf-8",
        )
        try:
            # Agents with a timeout of their own stop first; this stops the rest.
            proc.communicate(
                prompt if via_stdin else None,
                timeout=timeout_hours * 3600 + 600,
            )
        except subprocess.TimeoutExpired:
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGTERM)
            with suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=TERMINATE_GRACE_SECONDS)
            # The leader may exit while its children keep running. Stop the
            # whole group even when waiting for the leader succeeded.
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
            return -1
        return proc.wait()


def without_terminal(pids: list[int]) -> list[int]:
    """The processes with no controlling terminal, which excludes the user's shells."""
    if not pids:
        return []
    listing = sh("ps", "-o", "pid=,tty=", "-p", ",".join(map(str, pids)), check=False)
    # Without a terminal, macOS prints "??" and Linux "?".
    rows = map(str.split, listing.splitlines())
    return [int(pid) for pid, tty in rows if tty.startswith("?")]


def stop_leftovers(worktree: Path, label: str) -> None:
    """Stop processes the agent left running in its worktree.

    Preview servers and watchers started in a session of their own outlive the
    agent and its process group, and would use up memory run after run.
    """
    for stop in (signal.SIGTERM, signal.SIGKILL):
        found = processes_in(worktree)
        if found is None or not (pids := without_terminal(found)):
            return
        log(f"{label}: sending {stop.name} to {len(pids)} leftover process(es)")
        for pid in pids:
            with suppress(ProcessLookupError):
                os.kill(pid, stop)
        time.sleep(LEFTOVER_GRACE_SECONDS)


def current_branch(checkout: Checkout) -> str:
    """The branch checked out in the worktree, which the agent may have changed."""
    current = git(checkout.worktree, "branch", "--show-current", check=False)
    return current or checkout.branch


def label_pr(
    repo: Repo,
    pr: PullRequest,
    pr_label: PullRequestLabel,
    label: str,
) -> bool:
    """Label a pull request; return whether that worked, logging why not."""
    try:
        add_label(repo, pr.number, pr_label)
    except subprocess.CalledProcessError as exc:
        log(f"{label}: cannot label {pr.url}: {exc.stderr}")
        return False
    return True


def run_branches(checkout: Checkout) -> list[str]:
    """Every branch owned by this run, including ones created in its worktree."""
    return sorted({
        *checkout.recorded_branches,
        current_branch(checkout),
        *worktree_branches(checkout),
    })


@contextmanager
def labelling_early(
    checkout: Checkout,
    repo: Repo,
    pr_label: PullRequestLabel | None,
    label: str,
) -> Generator[set[int]]:
    """While the agent works, label its pull requests as soon as each exists.

    Agents often keep working for hours after opening a pull request, for
    example while they wait for CI and review, or open several pull requests in
    one run. Yields the numbers of the pull requests labelled so far, so the
    check after the agent exits can skip them.
    """
    labelled: set[int] = set()
    if pr_label is None:
        yield labelled
        return
    stop = threading.Event()

    def watch(pr_label: PullRequestLabel) -> None:
        while not stop.wait(LABEL_POLL_SECONDS):
            try:
                prs = branch_prs(repo.full_name, run_branches(checkout))
            except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] (retry at the next poll)
                log(f"{label}: cannot look for the pull request yet: {exc}")
                continue
            for pr in prs:
                if pr.number not in labelled and label_pr(repo, pr, pr_label, label):
                    labelled.add(pr.number)
                    log(f"{label}: labelled {pr.url}")

    watcher = threading.Thread(target=watch, args=(pr_label,), daemon=True)
    watcher.start()
    try:
        yield labelled
    finally:
        stop.set()
        watcher.join()


def agent_pass(
    checkout: Checkout,
    repo: Repo,
    prompt: Prompt,
    config: Config,
    label: str,
) -> tuple[int, list[PullRequest], set[int]]:
    """Run the agent in a prepared checkout, then find the pull requests it opened.

    Also returns the pull requests labelled while the agent ran.
    """
    # The prompt is passed verbatim, exactly as committed in the repository.
    text = (checkout.worktree / prompt.path).read_text(encoding="utf-8")
    log(f"{label}: running agent in {checkout.worktree} (log: {checkout.log})")
    with labelling_early(checkout, repo, config.label, label) as labelled:
        code = run_agent(
            config.agent,
            checkout.worktree,
            text,
            checkout.log,
            config.agent_timeout_hours,
        )
    log(f"{label}: agent exited with code {code}")
    stop_leftovers(checkout.worktree, label)
    checkout.final_branch = current_branch(checkout)
    sync_branches(checkout)
    prs = branch_prs(repo.full_name, checkout.recorded_branches)
    return code, prs, labelled


def finish_empty_run(
    checkout: Checkout,
    state: State,
    label: str,
    code: int,
    *,
    incomplete: bool,
) -> str:
    """Dispose of or retain a checkout when no pull requests were found."""
    if code != 0:
        save_state(state)
        msg = (
            f"agent exited with code {code}; retained {checkout.worktree} for recovery"
        )
        raise RuntimeError(msg)
    if incomplete:
        save_state(state)
        log(f"{label}: worktree reflog is empty; retaining {checkout.worktree}")
        return f"{label}: retained (exit {code})"
    log(f"{label}: no pull request was opened; removing the worktree")
    remove_checkout(checkout)
    state.recovery.remove(checkout)
    save_state(state)
    return f"{label}: no PR (exit {code})"


def process_repo(
    repo: Repo,
    prompt: Prompt,
    config: Config,
    state: State,
    run_dir: Path,
) -> str:
    """Run one prompt in one repository; return a one-line summary."""
    label = f"{repo.name} {prompt.name}"
    log_path = run_dir / f"{repo.name}-{prompt.name}.log"
    checkout = prepare_checkout(repo, prompt, config, state, log_path)
    # Persist before running: an interruption or uncertain PR lookup must not
    # leave useful work untracked or let cleanup delete its managed clone.
    state.recovery.append(checkout)
    save_state(state)
    try:
        code, prs, labelled = agent_pass(checkout, repo, prompt, config, label)
    except Exception:
        save_state(state)
        log(f"{label}: retaining {checkout.worktree} for recovery (see `status`)")
        raise

    incomplete = discovery_incomplete(checkout)
    if not prs:
        return finish_empty_run(checkout, state, label, code, incomplete=incomplete)

    for pr in prs:
        log(f"{label}: {pr.state.lower()} pull request {pr.url}")
    state.pending.extend(checkout.pending(prs))
    if incomplete:
        log(f"{label}: worktree reflog is empty; retaining {checkout.worktree}")
    else:
        state.recovery.remove(checkout)
    save_state(state)
    if config.label is not None:
        for pr in prs:
            if pr.number not in labelled:
                label_pr(repo, pr, config.label, label)
    if code != 0:
        urls = ", ".join(str(pr.url) for pr in prs)
        msg = f"agent exited with code {code}; tracking {urls} for cleanup"
        raise RuntimeError(msg)
    refs = ", ".join(f"#{pr.number}" for pr in prs)
    return f"{label}: PR {refs}" if len(prs) == 1 else f"{label}: PRs {refs}"


def run_plan(config: Config, group: str, plan: list[tuple[Repo, Prompt]]) -> list[str]:
    """Run each planned prompt in turn, then clean up; return one-line summaries."""
    with filelock.FileLock(LOCK_FILE):
        # Keep the Mac awake (idle sleep) for as long as this process runs.
        caffeinate = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])
        run_dir = LOG_DIR / f"{dt.datetime.now():%Y-%m-%d-%H%M}-{group}"
        run_dir.mkdir(parents=True, exist_ok=True)
        state = load_state()
        results = []
        for item, task in plan:
            label = f"{item.name} {task.name}"
            try:
                results.append(process_repo(item, task, config, state, run_dir))
                state.record_run(task, item)
            except SkipRepoError as exc:
                log(f"{label}: skipped: {exc}")
                results.append(f"{label}: skipped")
            except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] (keep going with the other repos)
                failed_command = isinstance(exc, subprocess.CalledProcessError)
                detail = exc.stderr if failed_command and exc.stderr else exc
                log(f"{label}: failed: {detail}")
                results.append(f"{label}: failed")
        cleanup_finished(state)
        caffeinate.terminate()
        # Reap it, so it does not linger as a zombie until this process exits.
        caffeinate.wait()
    return results


def cleanup() -> None:
    """Clean up after finished pull requests, unless a run holds the lock."""
    try:
        with filelock.FileLock(LOCK_FILE, timeout=0):
            cleanup_finished(load_state())
    except filelock.Timeout:
        log("a run is in progress; skipping cleanup")
