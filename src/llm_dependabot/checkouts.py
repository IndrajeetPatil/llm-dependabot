"""Worktrees for agent runs, and their cleanup once pull requests finish."""

import datetime as dt
import re
import shutil
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Final, Literal

from llm_dependabot.github import FINISHED_PR_STATES, branch_prs, pr_state
from llm_dependabot.paths import ROOT, WORKTREE_ROOT
from llm_dependabot.shell import log, sh
from llm_dependabot.state import Checkout, Pending, save_state

if TYPE_CHECKING:
    from llm_dependabot.config import Config, Prompt
    from llm_dependabot.github import Repo
    from llm_dependabot.state import State


# Local work must stay; pushed work may be on GitHub as a pull request.
type Work = Literal["local", "pushed"] | None
PUSHED: Final = "pushed"


class SkipRepoError(Exception):
    """A repository cannot be processed this run."""


def default_branch(clone: Path) -> str:
    """The default branch of the clone's origin, or main when unrecorded."""
    git = ("git", "-C", clone)
    head = sh(*git, "symbolic-ref", "--short", "refs/remotes/origin/HEAD", check=False)
    return head.removeprefix("origin/") or "main"


def stale_checkout(root: Path) -> str | None:
    """Why the tool's own checkout may not hold the latest merged code, if so.

    The launchd agents run the CLI from this checkout, so a merged pull
    request takes effect only once it is pulled here, and a feature branch
    left checked out is what the scheduled runs execute.
    """
    if not (root / ".git").exists():
        return None
    git = ("git", "-C", root)
    default = default_branch(root)
    branch = sh(*git, "branch", "--show-current", check=False) or "a detached HEAD"
    if branch != default:
        return (
            f"{root} has {branch} checked out, not {default}, and scheduled runs"
            f" use that code; run `git switch {default}`, then `make self-update`"
        )
    sh(*git, "fetch", "--quiet", "origin", default, check=False)
    behind = sh(*git, "rev-list", "--count", f"HEAD..origin/{default}", check=False)
    if behind in {"", "0"}:
        return None
    return (
        f"{root} is {behind} commit(s) behind origin/{default};"
        " run `make self-update` to use them"
    )


def fast_forward(clone: Path) -> None:
    """Bring the clone's local default branch up to its fetched remote one.

    Git itself refuses anything that would lose work: a diverged branch, one
    checked out in another worktree, or uncommitted changes to the same files.
    The branch is then left alone until a later run or cleanup tries again.
    """
    git = ("git", "-C", clone)
    default = default_branch(clone)
    remote = f"refs/remotes/origin/{default}"
    local = f"refs/heads/{default}"
    behind = sh(*git, "rev-list", "--count", f"{local}..{remote}", check=False)
    # The count is empty when the clone has no local default branch.
    if behind in {"", "0"}:
        return
    if sh(*git, "branch", "--show-current", check=False) == default:
        # Autostash could leave conflicts behind with nobody there to fix them.
        update = ("merge", "--ff-only", "--no-autostash", "--quiet", remote)
    else:
        update = ("fetch", ".", f"{remote}:{local}")
    try:
        sh(*git, *update)
    except subprocess.CalledProcessError as exc:
        log(f"{clone}: cannot fast-forward {default}: {exc.stderr}")
        return
    log(f"{clone}: fast-forwarded {default} by {behind} commit(s)")
    if clone.resolve() == ROOT:
        log("run `make self-update` if the app, schedule, or Brewfile changed")


def update_clones(clones: set[Path]) -> None:
    """Pull merged pull requests into the default branch of each remaining clone."""
    for clone in sorted(clones):
        if not clone.exists():
            continue
        try:
            sh("git", "-C", clone, "fetch", "--prune", "--quiet", "origin")
        except subprocess.CalledProcessError as exc:
            log(f"{clone}: cannot fetch: {exc.stderr}")
            continue
        fast_forward(clone)


def remote_matches(clone: Path, repo: Repo) -> bool:
    """Whether the clone's origin is the repository on GitHub."""
    url = sh("git", "-C", clone, "remote", "get-url", "origin", check=False)
    return url.lower().removesuffix(".git").endswith(repo.full_name.lower())


def local_branches(clone: Path) -> set[str]:
    """Every local branch name in `clone`, or empty when `clone` is absent."""
    if not (clone / ".git").exists():
        return set()
    output = sh("git", "-C", clone, "for-each-ref", "--format=%(refname:short)",
                "refs/heads")  # fmt: skip
    return set(output.splitlines())


def run_worktrees(checkout: Checkout) -> list[Path]:
    """`checkout.worktree` and any worktrees created inside it for this run."""
    if not checkout.worktree.exists():
        return []
    root = checkout.worktree.resolve()
    output = sh("git", "-C", checkout.clone, "worktree", "list", "--porcelain",
                check=False)  # fmt: skip
    found = [
        Path(line.removeprefix("worktree "))
        for line in output.splitlines()
        if line.startswith("worktree ")
    ]
    owned = [
        wt
        for wt in found
        if (resolved := wt.resolve()) == root or root in resolved.parents
    ]
    return owned or [checkout.worktree]


def worktree_branches(checkout: Checkout) -> set[str]:
    """Local branches checked out or renamed in `checkout`'s worktrees."""
    if not checkout.worktree.exists() or not (heads := local_branches(checkout.clone)):
        return set()
    seen: set[str] = set()
    for wt in run_worktrees(checkout):
        if current := sh("git", "-C", wt, "branch", "--show-current", check=False):
            seen.add(current)
        reflog = sh("git", "-C", wt, "reflog", "--format=%gs", check=False)
        for line in reflog.splitlines():
            if line.startswith("checkout: moving from "):
                parts = line.split()
                seen.update((parts[3], parts[5]))
    return (seen & heads) - set(checkout.baseline_branches)


def discovery_incomplete(checkout: Checkout) -> bool:
    """Whether missing worktree reflogs hide newly created clone branches."""
    if not checkout.worktree.exists() or not (heads := local_branches(checkout.clone)):
        return False
    unrecorded = (
        heads - set(checkout.baseline_branches) - set(checkout.recorded_branches)
    )
    if not unrecorded:
        return False
    return any(
        (wt / ".git").exists()
        and not sh("git", "-C", wt, "reflog", "--format=%gs", check=False)
        for wt in run_worktrees(checkout)
    )


def sync_branches(checkout: Checkout) -> None:
    """Record extra local branches created in `checkout.worktree` during this run."""
    known = {checkout.branch}
    if checkout.final_branch is not None:
        known.add(checkout.final_branch)
    checkout.extra_branches = sorted(
        (worktree_branches(checkout) | set(checkout.extra_branches)) - known,
    )


def prepare_checkout(
    repo: Repo,
    prompt: Prompt,
    config: Config,
    state: State,
    log_path: Path,
) -> Checkout:
    """Create a worktree on a fresh branch off the default branch.

    The agent works in a separate worktree so an existing clone's checked-out
    branch and uncommitted work never get in its way. The clone's own default
    branch is fast-forwarded, to catch up with merges no cleanup has seen.
    """
    clone = config.clone_root / repo.name
    if (clone / ".git").exists():
        if not remote_matches(clone, repo):
            msg = f"{clone} is a clone of a different repository"
            raise SkipRepoError(msg)
    elif clone.exists():
        msg = f"{clone} exists but is not a git clone"
        raise SkipRepoError(msg)
    else:
        log(f"{repo.name}: no local copy, cloning into {clone}")
        sh("gh", "repo", "clone", repo.full_name, clone, "--", "--quiet")
        state.managed_clones.append(clone)
        save_state(state)

    sh("git", "-C", clone, "fetch", "--prune", "--quiet", "origin")
    fast_forward(clone)
    baseline = sorted(local_branches(clone))
    started = dt.datetime.now(dt.UTC).replace(microsecond=0)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M")
    checkout = Checkout(
        repo=repo.full_name,
        clone=clone,
        worktree=WORKTREE_ROOT / f"{repo.name}-{prompt.name}-{stamp}",
        branch=f"chore/{prompt.name}-{stamp}",
        baseline_branches=baseline,
        log=log_path,
        started=started,
    )
    WORKTREE_ROOT.mkdir(parents=True, exist_ok=True)
    sh(
        "git",
        "-C",
        clone,
        "worktree",
        "add",
        "--quiet",
        "--no-track",
        "-b",
        checkout.branch,
        checkout.worktree,
        f"origin/{repo.default_branch}",
    )
    return checkout


def remove_checkout(checkout: Checkout) -> None:
    """Remove a checkout's worktree and its local branches, if the clone remains."""
    clone = checkout.clone
    if not clone.exists():
        return
    if checkout.worktree.exists():
        sh("git", "-C", clone, "worktree", "remove", "--force", checkout.worktree,
           check=False)  # fmt: skip
    sh("git", "-C", clone, "worktree", "prune", check=False)
    for branch in checkout.recorded_branches:
        sh("git", "-C", clone, "branch", "-D", branch, check=False)


# Lists every untracked file, whatever status.showUntrackedFiles is set to.
STATUS = ("status", "--porcelain", "--untracked-files=all")


def stashed_on(branches: list[str], stashes: str) -> bool:
    """Whether any stash, listed by reflog subject, was made on one of the branches.

    Git names the branch in each subject, as `WIP on <branch>: ...` or
    `On <branch>: ...`, and uses `(no branch)` for a detached HEAD.
    """
    prefixes = tuple(
        f"{kind}{branch}:" for kind in ("WIP on ", "On ") for branch in branches
    )
    return any(line.startswith(prefixes) for line in stashes.splitlines())


def find_work(checkout: Checkout) -> Work:
    """What work a checkout holds, if any.

    Changes, stashes, and unpushed commits are local work. A branch pushed to
    `origin`, with nothing else, is pushed work, which a pull request may hold.

    Every git command must succeed: a failure, such as a corrupt index, says
    nothing about the work inside, so it raises rather than reading as empty.
    """
    git = ("git", "-C", checkout.clone)
    branches = set(checkout.recorded_branches)
    revisions = []
    for wt in run_worktrees(checkout):
        wt_git = ("git", "-C", wt)
        if sh(*wt_git, *STATUS):
            return "local"
        # The agent may have committed on a detached HEAD, or on a branch it
        # switched to before an interruption could record it as final_branch.
        if current := sh(*wt_git, "branch", "--show-current"):
            branches.add(current)
        if wt == checkout.worktree:
            git = wt_git
            revisions.append("HEAD")
        elif sh(*wt_git, "log", "--oneline", "HEAD", "--not", "--remotes"):
            return "local"
    names = sorted(branches)
    # Stashes are shared by all of a clone's worktrees; keep only the run's.
    if stashed_on([*names, "(no branch)"], sh(*git, "stash", "list", "--format=%gs")):
        return "local"
    heads = ("for-each-ref", "--format=%(refname)", *(f"refs/heads/{b}" for b in names))
    revisions += sh(*git, *heads).split()
    unpushed = ("log", "--oneline", *revisions, "--not", "--remotes")
    # Without revisions, git log would fall back to the clone's own HEAD.
    if revisions and sh(*git, *unpushed):
        return "local"
    if sh(*git, "for-each-ref", *(f"refs/remotes/origin/{b}" for b in names)):
        return PUSHED
    return None


def processes_in(worktree: Path) -> list[int] | None:
    """The processes working inside the worktree, or None if that is unknown."""
    try:
        listing = sh("lsof", "-a", "-d", "cwd", "-Fn")
    except FileNotFoundError:
        return None
    except subprocess.CalledProcessError as exc:
        # lsof also exits 1 when it cannot read some other user's processes.
        listing = exc.stdout or ""
        if not listing:
            return None
    root = worktree.resolve()
    # Each process is its ID, "fcwd" in some lsof versions, and its directory.
    found = re.findall(r"^p(\d+)\n(?:fcwd\n)?n(.*)$", listing, re.MULTILINE)
    return [int(pid) for pid, cwd in found if Path(cwd).is_relative_to(root)]


def in_use(worktree: Path) -> bool:
    """Whether any process runs inside the worktree, or that cannot be told.

    An agent outlives a runner that is killed, and keeps working in its
    worktree, which may look clean until it next writes a file.
    """
    return processes_in(worktree) != []


def recovery_work(checkout: Checkout) -> Work:
    """What work a recovery checkout may hold, so cleanup must keep it.

    An agent that fails before changing anything, such as one refused by a
    usage quota, leaves a checkout with nothing to recover. A pushed branch
    counts as work: its pull request may exist. A checkout that a process
    still runs in, or that git cannot inspect, holds local work as far as
    cleanup can tell, as does a worktree that outlived its clone.
    """
    worktree, clone = checkout.worktree.exists(), checkout.clone.exists()
    if not (worktree or clone):
        return None
    # The worktree lives outside its clone, so it may outlive it.
    reason = (
        "its clone is gone"
        if not clone
        else "a process may still be using it"
        if worktree and in_use(checkout.worktree)
        else None
    )
    if reason:
        log(f"{checkout.worktree}: {reason}, so keeping it")
        return "local"
    try:
        sync_branches(checkout)
        if discovery_incomplete(checkout):
            log(f"{checkout.worktree}: worktree reflog is empty; keeping it")
            return "local"
        return find_work(checkout)
    except subprocess.CalledProcessError as exc:
        log(f"{checkout.worktree}: cannot inspect it, so keeping it: {exc.stderr}")
        return "local"


def recovered_prs(checkout: Checkout) -> list[Pending]:
    """Pending entries for every pull request an interrupted run opened.

    A run interrupted after its agent opened pull requests, but before the
    runner looked them up, leaves a recovery checkout whose work is already on
    GitHub. A failed lookup keeps the checkout for recovery.
    """
    try:
        prs = branch_prs(checkout.repo, checkout.recorded_branches)
    except subprocess.CalledProcessError as exc:
        log(f"{checkout.worktree}: cannot look up its pull requests: {exc.stderr}")
        return []
    if not prs:
        return []
    for pr in prs:
        log(f"{checkout.worktree}: found {pr.url}; tracking it like any other")
    return [
        Pending(**checkout.model_dump(), pr_number=pr.number, pr_url=pr.url)
        for pr in prs
    ]


def sort_recovery(state: State) -> None:
    """Remove recovery checkouts that hold no work, and track any with PRs.

    Removing empty ones keeps them from piling up. Tracking those whose only
    work is pushed branches with pull requests lets cleanup remove them once
    every pull request is merged or closed; local work is never put at risk
    that way.
    """
    kept = []
    for checkout in state.recovery:
        work = recovery_work(checkout)
        if work is None:
            log(f"{checkout.worktree}: recovery checkout holds no work; removing it")
            remove_checkout(checkout)
        elif work == PUSHED and (pending := recovered_prs(checkout)):
            state.pending.extend(pending)
        else:
            kept.append(checkout)
    state.recovery = kept
    save_state(state)


def find_clone_work(clone: Path) -> str:
    """What local work a clone holds, if any; git failures raise."""
    git = ("git", "-C", clone)
    if sh(*git, *STATUS):
        return "has uncommitted changes"
    if sh(*git, "stash", "list"):
        return "has stashed changes"
    if sh(*git, "worktree", "list", "--porcelain").count("worktree ") > 1:
        return "has other worktrees"
    if sh(*git, "log", "--branches", "--not", "--remotes", "--oneline"):
        return "has local commits that are not on the remote"
    return ""


def clone_is_disposable(clone: Path) -> tuple[bool, str]:
    """Whether a clone holds no local work; if not, a reason saying why.

    A clone git cannot inspect, such as one with a corrupt index, is kept.
    """
    try:
        reason = find_clone_work(clone)
    except subprocess.CalledProcessError as exc:
        return False, f"cannot be inspected: {exc.stderr}"
    return not reason, reason


def delete_unused_managed_clones(state: State) -> None:
    """Delete managed clones once no pending PR or recovery checkout needs them."""
    in_use = {entry.clone for entry in [*state.pending, *state.recovery]}
    kept = []
    for clone in state.managed_clones:
        if clone in in_use:
            kept.append(clone)
            continue
        if not clone.exists():
            continue
        disposable, reason = clone_is_disposable(clone)
        if disposable:
            log(f"deleting {clone}: it did not exist before its agent run")
            shutil.rmtree(clone)
        else:
            log(f"keeping {clone} for now: it {reason}")
            kept.append(clone)
    state.managed_clones = kept
    save_state(state)


def cleanup_finished(state: State) -> None:
    """Remove finished and empty checkouts and unused clones, and update the rest.

    Finished checkouts are those whose pull requests were merged or closed,
    including recovery checkouts whose pull requests are found first; empty
    ones are recovery checkouts that hold no work. Clones that outlive their
    finished checkouts get the merged work on their local default branch.
    """
    sort_recovery(state)
    remaining = []
    finished = []
    for entry in state.pending:
        pr_ref = f"{entry.repo}#{entry.pr_number}"
        try:
            current = pr_state(entry.repo, entry.pr_number)
        except subprocess.CalledProcessError as exc:
            log(f"{pr_ref}: cannot check state: {exc.stderr}")
            remaining.append(entry)
            continue
        if current in FINISHED_PR_STATES:
            log(f"{pr_ref} is {current.lower()}; cleaning up")
            finished.append(entry)
        else:
            remaining.append(entry)
    in_use = {entry.worktree for entry in [*remaining, *state.recovery]}
    for entry in finished:
        if entry.worktree not in in_use:
            remove_checkout(entry)
            in_use.add(entry.worktree)
    state.pending = remaining
    save_state(state)
    delete_unused_managed_clones(state)
    update_clones({entry.clone for entry in finished})
