"""Checkouts against real git repositories, with a local bare repository as origin."""

import datetime as dt
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, NamedTuple, override

import pytest
from pydantic import HttpUrl

from llm_dependabot import checkouts, runner
from llm_dependabot.checkouts import (
    SkipRepoError,
    cleanup_finished,
    clone_is_disposable,
    prepare_checkout,
    remove_checkout,
    stale_checkout,
)
from llm_dependabot.config import Prompt
from llm_dependabot.github import PullRequest
from llm_dependabot.state import Checkout, Pending, State, load_state, save_state

if TYPE_CHECKING:
    from collections.abc import Callable

    from llm_dependabot.config import Config
    from llm_dependabot.github import Repo
    from tests.conftest import FakeCommands, Spy


pytestmark: pytest.MarkDecorator = pytest.mark.usefixtures("no_processes")


def git(*args: str | Path) -> str:
    """Run git with a fixed identity and return its output."""
    return subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def clone(tmp_path: Path, config: Config) -> Path:
    """A clone of octo/project, whose origin is a local bare repository."""
    origin = tmp_path / "remote/octo/project.git"
    git("init", "--quiet", "--bare", "--initial-branch=main", origin)
    clone = config.clone_root / "project"
    git("clone", "--quiet", origin, clone)
    (clone / "README.md").write_text("hello\n")
    git("-C", clone, "add", "README.md")
    git("-C", clone, "commit", "--quiet", "-m", "initial")
    git("-C", clone, "push", "--quiet", "origin", "HEAD:main")
    return clone


def test_prepare_checkout_adds_a_worktree_off_the_default_branch(
    clone: Path,
    config: Config,
    make_repo: Callable[..., Repo],
    tmp_path: Path,
) -> None:
    """A run works in its own worktree and leaves the clone alone."""
    git("-C", clone, "checkout", "--quiet", "-b", "my-work")
    (clone / "notes.txt").write_text("uncommitted\n")
    prompt = config.prompt("update-deps")
    checkout = prepare_checkout(
        make_repo(),
        prompt,
        config,
        State(),
        tmp_path / "a.log",
    )

    assert checkout.worktree.parent == checkouts.WORKTREE_ROOT
    assert checkout.branch.startswith("chore/update-deps-")
    assert (checkout.worktree / "README.md").read_text() == "hello\n"
    assert git("-C", checkout.worktree, "branch", "--show-current") == checkout.branch
    # The clone's own branch and uncommitted work are left alone.
    assert git("-C", clone, "branch", "--show-current") == "my-work"
    assert (clone / "notes.txt").exists()
    assert checkout.started.tzinfo is dt.UTC

    remove_checkout(checkout)
    assert not checkout.worktree.exists()
    assert checkout.branch not in git("-C", clone, "branch", "--list")


class FixedClock(dt.datetime):
    """A datetime whose now is 26 November 2026, 10:30:15.5 local, 09:30 UTC."""

    @override
    @classmethod
    def now(cls, tz: dt.tzinfo | None = None) -> FixedClock:
        """The fixed time, in UTC if asked, else as naive local time."""
        if tz is None:
            return cls(2026, 11, 26, 10, 30, 15, 500000)
        return cls(2026, 11, 26, 9, 30, 15, 500000, tzinfo=tz)


def test_prepare_checkout_commands(
    clone: Path,
    config: Config,
    make_repo: Callable[..., Repo],
    monkeypatch: pytest.MonkeyPatch,
    spy: Callable[[Any, str], Spy],
) -> None:
    """The worktree is named after the local minute, and the start is in UTC.

    An existing worktree folder, from an earlier run, is reused.
    """
    monkeypatch.setattr(
        checkouts,
        "dt",
        SimpleNamespace(datetime=FixedClock, UTC=dt.UTC),
    )
    checkouts.WORKTREE_ROOT.mkdir(parents=True)
    updated = spy(checkouts, "fast_forward")
    monkeypatch.setattr(checkouts, "default_branch", lambda _clone: "none")
    sh = spy(checkouts, "sh")
    exists = spy(Path, "exists")
    log = clone.parent / "a.log"
    checkout = prepare_checkout(
        make_repo(),
        config.prompt("update-deps"),
        config,
        State(),
        log,
    )
    assert exists.calls[0] == ((clone / ".git",), {})
    worktree = checkouts.WORKTREE_ROOT / "project-update-deps-20261126-1030"
    assert checkout == Checkout(
        repo="octo/project",
        clone=clone,
        worktree=worktree,
        branch="chore/update-deps-20261126-1030",
        baseline_branches=["main"],
        log=log,
        started=dt.datetime(2026, 11, 26, 9, 30, 15, tzinfo=dt.UTC),
    )
    assert updated.calls == [((clone,), {})]
    assert [args for args, _ in sh.calls] == [
        ("git", "-C", clone, "remote", "get-url", "origin"),
        ("git", "-C", clone, "fetch", "--prune", "--quiet", "origin"),
        (
            "git",
            "-C",
            clone,
            "rev-list",
            "--count",
            "refs/heads/none..refs/remotes/origin/none",
        ),
        ("git", "-C", clone, "for-each-ref", "--format=%(refname:short)", "refs/heads"),
        (
            "git",
            "-C",
            clone,
            "worktree",
            "add",
            "--quiet",
            "--no-track",
            "-b",
            "chore/update-deps-20261126-1030",
            worktree,
            "origin/main",
        ),
    ]
    assert [options for _, options in sh.calls] == [
        {"check": False},
        {"check": True},
        {"check": False},
        {"check": True},
        {"check": True},
    ]


def test_remove_checkout_commands(
    clone: Path,
    spy: Callable[[Any, str], Spy],
    tmp_path: Path,
) -> None:
    """The worktree is forced out, then the run's and the agent's branches go."""
    worktree = tmp_path / "wt"
    git("-C", clone, "worktree", "add", "--quiet", "-b", "run", worktree)
    (worktree / "README.md").write_text("unsaved\n")
    git("-C", clone, "branch", "agent")
    git("-C", clone, "switch", "--quiet", "-c", "unmerged")
    git("-C", clone, "commit", "--quiet", "--allow-empty", "-m", "unmerged")
    git("-C", clone, "switch", "--quiet", "main")
    checkout = Checkout(
        repo="octo/project",
        clone=clone,
        worktree=worktree,
        branch="run",
        final_branch="unmerged",
        log=tmp_path / "l",
        started=dt.datetime(2026, 11, 26, tzinfo=dt.UTC),
    )
    sh = spy(checkouts, "sh")
    remove_checkout(checkout)
    assert not worktree.exists()
    assert git("-C", clone, "branch", "--format=%(refname:short)").split() == [
        "agent",
        "main",
    ]
    calls = [(args, options) for args, options in sh.calls]
    check = {"check": False}
    assert calls[:2] == [
        (("git", "-C", clone, "worktree", "remove", "--force", worktree), check),
        (("git", "-C", clone, "worktree", "prune"), check),
    ]
    assert sorted(calls[2:]) == [
        (("git", "-C", clone, "branch", "-D", "run"), check),
        (("git", "-C", clone, "branch", "-D", "unmerged"), check),
    ]


def foreign_clone(project: Path) -> None:
    """Make the project directory a clone of another repository."""
    git("init", "--quiet", project)
    git("-C", project, "remote", "add", "origin", "https://example.com/x/y.git")


def plain_directory(project: Path) -> None:
    """Make the project directory an ordinary directory."""
    project.mkdir(parents=True)


@pytest.mark.parametrize(
    ("occupy", "match"),
    [
        pytest.param(foreign_clone, "different repository", id="foreign clone"),
        pytest.param(plain_directory, "not a git clone", id="plain directory"),
    ],
)
def test_a_directory_in_the_way_is_skipped(
    config: Config,
    make_repo: Callable[..., Repo],
    tmp_path: Path,
    occupy: Callable[[Path], None],
    match: str,
) -> None:
    """Anything in the clone's place other than its own clone is left alone."""
    occupy(config.clone_root / "project")
    with pytest.raises(SkipRepoError, match=match):
        prepare_checkout(
            make_repo(),
            config.prompt("update-deps"),
            config,
            State(),
            tmp_path / "l",
        )


def leave_clean(_clone: Path) -> None:
    """Change nothing."""


def edit_a_file(clone: Path) -> None:
    """Leave an uncommitted change."""
    (clone / "README.md").write_text("changed\n")


def commit_locally(clone: Path) -> None:
    """Commit a change that is not pushed."""
    edit_a_file(clone)
    git("-C", clone, "commit", "--quiet", "-am", "local")


def stash_a_change(clone: Path) -> None:
    """Stash an uncommitted change, leaving the working tree clean."""
    edit_a_file(clone)
    git("-C", clone, "stash", "--quiet")


def hide_untracked_files(clone: Path) -> None:
    """Add an untracked file that the clone's config hides from git status."""
    git("-C", clone, "config", "status.showUntrackedFiles", "no")
    (clone / "new.txt").write_text("untracked\n")


def add_a_worktree(clone: Path) -> None:
    """Add a worktree of the clone's own."""
    git("-C", clone, "worktree", "add", "--quiet", "--detach", clone.parent / "wt")


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        pytest.param(leave_clean, (True, ""), id="clean"),
        pytest.param(edit_a_file, (False, "has uncommitted changes"), id="edited"),
        pytest.param(
            hide_untracked_files,
            (False, "has uncommitted changes"),
            id="hidden untracked file",
        ),
        pytest.param(stash_a_change, (False, "has stashed changes"), id="stash"),
        pytest.param(
            commit_locally,
            (False, "has local commits that are not on the remote"),
            id="unpushed commit",
        ),
        pytest.param(add_a_worktree, (False, "has other worktrees"), id="worktree"),
    ],
)
def test_clone_is_disposable(
    clone: Path,
    change: Callable[[Path], None],
    expected: tuple[bool, str],
) -> None:
    """Only a clean clone without local commits or other worktrees may be deleted."""
    change(clone)
    assert clone_is_disposable(clone) == expected


def test_clone_is_disposable_commands(
    clone: Path,
    spy: Callable[[Any, str], Spy],
) -> None:
    """Each check runs git in the clone and fails on a git error."""
    sh = spy(checkouts, "sh")
    assert clone_is_disposable(clone) == (True, "")
    check: dict[str, bool] = {"check": True}
    assert sh.calls == [
        (("git", "-C", clone, *checkouts.STATUS), check),
        (("git", "-C", clone, "stash", "list"), check),
        (("git", "-C", clone, "worktree", "list", "--porcelain"), check),
        (
            (
                "git",
                "-C",
                clone,
                "log",
                "--branches",
                "--not",
                "--remotes",
                "--oneline",
            ),
            check,
        ),
    ]


def test_cleanup_removes_finished_pull_requests_and_their_managed_clones(
    clone: Path,
    config: Config,
    make_repo: Callable[..., Repo],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Cleanup keeps open pull requests and deletes clones nothing needs."""
    state = State(managed_clones=[clone])
    checkout = prepare_checkout(
        make_repo(),
        config.prompt("update-deps"),
        config,
        state,
        tmp_path / "l",
    )
    # Two pull requests from one checkout: worktree names have minute precision.
    pending = [
        Pending(
            **checkout.model_dump(),
            pr_number=number,
            pr_url=HttpUrl(f"https://github.com/octo/project/pull/{number}"),
        )
        for number in (1, 2)
    ]
    state.pending = pending
    states = {1: "OPEN", 2: "MERGED"}
    monkeypatch.setattr(checkouts, "pr_state", lambda _repo, number: states[number])

    cleanup_finished(state)
    assert [entry.pr_number for entry in load_state().pending] == [1]
    assert checkout.worktree.exists()  # pull request 1 still needs it
    assert clone.exists()  # pull request 1 still needs it

    states[1] = "CLOSED"
    cleanup_finished(state)
    assert load_state().pending == []
    assert load_state().managed_clones == []
    assert not checkout.worktree.exists()
    assert not clone.exists()


@pytest.mark.usefixtures("clone")
def test_cleanup_removes_a_shared_worktree_once_when_all_prs_finish(
    config: Config,
    make_repo: Callable[..., Repo],
    monkeypatch: pytest.MonkeyPatch,
    spy: Callable[[Any, str], Spy],
    tmp_path: Path,
) -> None:
    """When every PR sharing a worktree finishes together, it is removed once."""
    state = State()
    checkout = prepare_checkout(
        make_repo(),
        config.prompt("update-deps"),
        config,
        state,
        tmp_path / "l",
    )
    state.pending = [
        Pending(
            **checkout.model_dump(),
            pr_number=number,
            pr_url=HttpUrl(f"https://github.com/octo/project/pull/{number}"),
        )
        for number in (1, 2)
    ]
    monkeypatch.setattr(checkouts, "pr_state", lambda _repo, _number: "MERGED")
    removed = spy(checkouts, "remove_checkout")
    cleanup_finished(state)
    assert len(removed.calls) == 1
    assert not checkout.worktree.exists()


def test_a_missing_clone_is_cloned_and_managed(
    clone: Path,
    config: Config,
    make_repo: Callable[..., Repo],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Without a local copy, gh clones one, and cleanup may later delete it."""
    origin = clone.parents[1] / "remote/octo/project.git"
    shutil.rmtree(clone)
    real_sh = checkouts.sh

    cloned: list[tuple[str | Path, ...]] = []

    def sh(*args: str | Path, check: bool = True) -> str:
        """Clone from the local origin where gh would clone from GitHub."""
        if args[0] == "gh":
            cloned.append(args)
            return real_sh("git", "clone", "--quiet", origin, args[4])
        return real_sh(*args, check=check)

    monkeypatch.setattr(checkouts, "sh", sh)
    state = State()
    checkout = prepare_checkout(
        make_repo(),
        config.prompt("update-deps"),
        config,
        state,
        clone.parent / "l",
    )
    assert (checkout.worktree / "README.md").exists()
    assert state.managed_clones == [clone]
    assert load_state().managed_clones == [clone]
    assert cloned == [("gh", "repo", "clone", "octo/project", clone, "--", "--quiet")]
    assert capsys.readouterr().out.endswith(
        f"] project: no local copy, cloning into {clone}\n",
    )


def test_removing_a_checkout_of_a_deleted_clone_does_nothing(tmp_path: Path) -> None:
    """A checkout whose clone the user deleted is simply forgotten."""
    gone = tmp_path / "gone"
    remove_checkout(
        Checkout(
            repo="octo/project",
            clone=gone,
            worktree=gone / "wt",
            branch="b",
            log=tmp_path / "l",
            started=dt.datetime(2026, 11, 26, tzinfo=dt.UTC),
        ),
    )
    assert not gone.exists()


def test_cleanup_goes_through_every_entry(
    clone: Path,
    config: Config,
    make_repo: Callable[..., Repo],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A pull request or clone that must stay does not stop the rest's cleanup."""
    tmp_path = clone.parents[1]
    in_use = tmp_path / "in-use"
    vanished = tmp_path / "vanished"
    checkout = prepare_checkout(
        make_repo(),
        config.prompt("update-deps"),
        config,
        State(),
        tmp_path / "l",
    )
    entries = [
        Pending(
            **checkout.model_dump(),
            pr_number=number,
            pr_url=HttpUrl(f"https://github.com/octo/project/pull/{number}"),
        )
        for number in (1, 2)
    ]
    entries[0].clone = in_use
    entries[0].worktree = in_use / "wt"
    asked: list[tuple[str, int]] = []

    def pr_state(repo: str, number: int) -> str:
        """Fail for the first pull request; the second is merged."""
        asked.append((repo, number))
        if number == 1:
            raise subprocess.CalledProcessError(1, "gh", stderr="offline")
        return "MERGED"

    monkeypatch.setattr(checkouts, "pr_state", pr_state)
    state = State(pending=entries, managed_clones=[in_use, vanished, clone])
    capsys.readouterr()
    cleanup_finished(state)
    assert asked == [("octo/project", 1), ("octo/project", 2)]
    assert [entry.pr_number for entry in load_state().pending] == [1]
    assert load_state().managed_clones == [in_use]
    assert not clone.exists()
    assert [
        line.partition("] ")[2] for line in capsys.readouterr().out.splitlines()
    ] == [
        "octo/project#1: cannot check state: offline",
        "octo/project#2 is merged; cleaning up",
        f"deleting {clone}: it did not exist before its agent run",
    ]


def test_cleanup_keeps_what_it_cannot_safely_remove(
    clone: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Unknown PR states and clones with local work survive; vanished clones go."""
    (clone / "README.md").write_text("local work\n")
    vanished = tmp_path / "vanished"
    elsewhere = tmp_path / "elsewhere"
    pending = Pending(
        repo="octo/project",
        clone=elsewhere,
        worktree=elsewhere / "wt",
        branch="b",
        log=tmp_path / "l",
        started=dt.datetime(2026, 11, 26, tzinfo=dt.UTC),
        pr_number=1,
        pr_url=HttpUrl("https://github.com/octo/project/pull/1"),
    )
    state = State(pending=[pending], managed_clones=[vanished, clone])

    def pr_state(_repo: str, _number: int) -> str:
        """Fail like gh does when GitHub cannot be reached."""
        raise subprocess.CalledProcessError(1, "gh", stderr="offline")

    monkeypatch.setattr(checkouts, "pr_state", pr_state)
    cleanup_finished(state)
    assert load_state().pending == [pending]
    assert load_state().managed_clones == [clone]
    out = capsys.readouterr().out
    assert "octo/project#1: cannot check state: offline" in out
    assert f"keeping {clone} for now: it has uncommitted changes" in out


def stay_current(_clone: Path) -> None:
    """Leave the clone on main, level with origin."""


def switch_branch(clone: Path) -> None:
    """Check out a feature branch."""
    git("-C", clone, "switch", "--quiet", "-c", "feat/x")


def detach(clone: Path) -> None:
    """Detach HEAD at the current commit."""
    git("-C", clone, "switch", "--quiet", "--detach")


def fall_behind(clone: Path) -> None:
    """Push a commit to origin, then step the local main back before it."""
    git("-C", clone, "commit", "--quiet", "--allow-empty", "-m", "merged")
    git("-C", clone, "push", "--quiet", "origin", "HEAD:main")
    git("-C", clone, "reset", "--quiet", "--hard", "HEAD~1")


def follow_origin_head(clone: Path) -> None:
    """Record origin's default branch, as a fresh clone of a non-empty repo does."""
    git("-C", clone, "fetch", "--quiet", "origin")
    git("-C", clone, "remote", "set-head", "origin", "main")


@pytest.mark.parametrize(
    ("arrange", "expected"),
    [
        pytest.param(stay_current, None, id="current"),
        pytest.param(follow_origin_head, None, id="current with origin/HEAD"),
        pytest.param(switch_branch, "has feat/x checked out, not main", id="branch"),
        pytest.param(detach, "has a detached HEAD checked out", id="detached"),
        pytest.param(
            fall_behind,
            "is 1 commit(s) behind origin/main; run `make self-update` to use them",
            id="behind",
        ),
    ],
)
def test_stale_checkout_flags_code_scheduled_runs_would_miss(
    clone: Path,
    arrange: Callable[[Path], None],
    expected: str | None,
) -> None:
    """The tool's checkout is flagged when off the default branch or behind it."""
    arrange(clone)
    warning = stale_checkout(clone)
    if expected is None:
        assert warning is None
    else:
        assert warning is not None
        assert expected in warning


def test_stale_checkout_ignores_a_directory_that_is_not_a_clone(
    tmp_path: Path,
    spy: Callable[[Any, str], Spy],
) -> None:
    """Outside a git checkout, such as an unpacked copy, there is nothing to check."""
    exists = spy(Path, "exists")
    assert stale_checkout(tmp_path) is None
    assert exists.calls == [((tmp_path / ".git",), {})]


def test_stale_checkout_without_a_remote(tmp_path: Path) -> None:
    """A clone without a remote cannot be behind it."""
    git("init", "--quiet", "--initial-branch=main", tmp_path)
    git("-C", tmp_path, "commit", "--quiet", "--allow-empty", "-m", "initial")
    assert stale_checkout(tmp_path) is None


@pytest.mark.parametrize(
    ("arrange", "count"),
    [
        pytest.param(switch_branch, 2, id="branch"),
        pytest.param(fall_behind, 4, id="behind"),
    ],
)
def test_stale_checkout_commands(
    clone: Path,
    spy: Callable[[Any, str], Spy],
    arrange: Callable[[Path], None],
    count: int,
) -> None:
    """The checks read git's output whatever its exit code; the branch check stops."""
    arrange(clone)
    git("-C", clone, "remote", "set-head", "origin", "main")
    sh = spy(checkouts, "sh")
    stale_checkout(clone)
    git_in = ("git", "-C", clone)
    assert (
        sh.calls
        == [
            (
                (*git_in, "symbolic-ref", "--short", "refs/remotes/origin/HEAD"),
                {"check": False},
            ),
            ((*git_in, "branch", "--show-current"), {"check": False}),
            ((*git_in, "fetch", "--quiet", "origin", "main"), {"check": False}),
            ((*git_in, "rev-list", "--count", "HEAD..origin/main"), {"check": False}),
        ][:count]
    )


def test_stale_checkout_follows_origins_default_branch(clone: Path) -> None:
    """The default branch is origin's, whatever its name."""
    git("-C", clone, "push", "--quiet", "origin", "HEAD:trunk")
    git("-C", clone, "fetch", "--quiet", "origin")
    git("-C", clone, "remote", "set-head", "origin", "trunk")
    assert stale_checkout(clone) == (
        f"{clone} has main checked out, not trunk, and scheduled runs use that"
        " code; run `git switch trunk`, then `make self-update`"
    )


def merge_on_github(clone: Path) -> None:
    """Change README.md on origin's main, leaving the clone's main behind."""
    (clone / "README.md").write_text("merged\n")
    git("-C", clone, "commit", "--quiet", "-am", "merged")
    git("-C", clone, "push", "--quiet", "origin", "HEAD:main")
    git("-C", clone, "reset", "--quiet", "--hard", "HEAD~1")


def edit_another_file(clone: Path) -> None:
    """Leave an uncommitted file that the merged change does not touch."""
    (clone / "notes.txt").write_text("unfinished\n")
    git("-C", clone, "add", "notes.txt")


def hold_main_in_a_worktree(clone: Path) -> None:
    """Check main out in another worktree, and a feature branch in the clone."""
    switch_branch(clone)
    git("-C", clone, "worktree", "add", "--quiet", clone.parent / "wt", "main")


def diverge_out_of_sight(clone: Path) -> None:
    """Commit to the local main, then check out a feature branch."""
    commit_locally(clone)
    switch_branch(clone)


@pytest.mark.parametrize(
    "arrange",
    [
        pytest.param(leave_clean, id="main checked out"),
        pytest.param(edit_another_file, id="unrelated uncommitted work"),
        pytest.param(switch_branch, id="another branch checked out"),
        pytest.param(detach, id="detached"),
    ],
)
def test_fast_forward_updates_the_local_default_branch(
    clone: Path,
    capsys: pytest.CaptureFixture[str],
    arrange: Callable[[Path], None],
) -> None:
    """The local main catches up; the checked-out branch and local work stay."""
    merge_on_github(clone)
    arrange(clone)
    branch = git("-C", clone, "branch", "--show-current")
    status = git("-C", clone, "status", "--porcelain")
    checkouts.fast_forward(clone)
    assert git("-C", clone, "rev-parse", "main") == (
        git("-C", clone, "rev-parse", "origin/main")
    )
    assert git("-C", clone, "branch", "--show-current") == branch
    assert git("-C", clone, "status", "--porcelain") == status
    text = "merged\n" if branch == "main" else "hello\n"
    assert (clone / "README.md").read_text() == text
    assert capsys.readouterr().out.partition("] ")[2] == (
        f"{clone}: fast-forwarded main by 1 commit(s)\n"
    )


@pytest.mark.parametrize(
    "arrange",
    [
        pytest.param(edit_a_file, id="conflicting uncommitted work"),
        pytest.param(commit_locally, id="diverged"),
        pytest.param(diverge_out_of_sight, id="diverged and not checked out"),
        pytest.param(hold_main_in_a_worktree, id="checked out in another worktree"),
    ],
)
def test_fast_forward_never_loses_local_work(
    clone: Path,
    capsys: pytest.CaptureFixture[str],
    arrange: Callable[[Path], None],
) -> None:
    """A branch that cannot simply catch up is left alone, and the log says so."""
    merge_on_github(clone)
    arrange(clone)
    main = git("-C", clone, "rev-parse", "main")
    text = (clone / "README.md").read_text()
    checkouts.fast_forward(clone)
    assert git("-C", clone, "rev-parse", "main") == main
    assert (clone / "README.md").read_text() == text
    prefix = f"{clone}: cannot fast-forward main: "
    message = capsys.readouterr().out.partition("] ")[2]
    assert message.startswith(prefix)
    assert message.removeprefix(prefix).strip() not in {"", "None"}


@pytest.mark.parametrize(
    ("branch", "update"),
    [
        pytest.param(
            "main",
            (
                "merge",
                "--ff-only",
                "--no-autostash",
                "--quiet",
                "refs/remotes/origin/main",
            ),
            id="checked out",
        ),
        pytest.param(
            "feat/x",
            ("fetch", ".", "refs/remotes/origin/main:refs/heads/main"),
            id="not checked out",
        ),
    ],
)
def test_fast_forward_commands(
    clone: Path,
    spy: Callable[[Any, str], Spy],
    branch: str,
    update: tuple[str, ...],
) -> None:
    """Only the update itself must succeed; the checks read whatever git prints."""
    merge_on_github(clone)
    git("-C", clone, "switch", "--quiet", "-C", branch)
    sh = spy(checkouts, "sh")
    checkouts.fast_forward(clone)
    git_in = ("git", "-C", clone)
    span = "refs/heads/main..refs/remotes/origin/main"
    assert sh.calls == [
        (
            (*git_in, "symbolic-ref", "--short", "refs/remotes/origin/HEAD"),
            {"check": False},
        ),
        ((*git_in, "rev-list", "--count", span), {"check": False}),
        ((*git_in, "branch", "--show-current"), {"check": False}),
        ((*git_in, *update), {"check": True}),
    ]


def drop_main(clone: Path) -> None:
    """Fall behind, then keep only a feature branch locally."""
    merge_on_github(clone)
    switch_branch(clone)
    git("-C", clone, "branch", "--quiet", "-D", "main")


@pytest.mark.parametrize(
    "arrange",
    [
        pytest.param(stay_current, id="current"),
        pytest.param(drop_main, id="no local main"),
    ],
)
def test_fast_forward_with_nothing_to_update(
    clone: Path,
    capsys: pytest.CaptureFixture[str],
    arrange: Callable[[Path], None],
) -> None:
    """A current or absent local default branch is neither changed nor logged."""
    arrange(clone)
    branches = checkouts.local_branches(clone)
    checkouts.fast_forward(clone)
    assert checkouts.local_branches(clone) == branches
    assert not capsys.readouterr().out


def test_fast_forwarding_the_tools_own_checkout_mentions_self_update(
    clone: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Pulling alone does not rebuild the app or reload the agents."""
    merge_on_github(clone)
    monkeypatch.setattr(checkouts, "ROOT", clone.resolve())
    checkouts.fast_forward(clone)
    lines = [line.partition("] ")[2] for line in capsys.readouterr().out.splitlines()]
    assert lines == [
        f"{clone}: fast-forwarded main by 1 commit(s)",
        "run `make self-update` if the app, schedule, or Brewfile changed",
    ]


def test_update_clones_goes_through_every_clone(
    clone: Path,
    spy: Callable[[Any, str], Spy],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A deleted clone or a failed fetch does not stop the rest being updated."""
    fall_behind(clone)
    # Forget the merge, so that only a fetch can find it.
    git("-C", clone, "update-ref", "refs/remotes/origin/main", "main")
    gone = clone.parent / "a-gone"
    broken = clone.parent / "b-broken"
    broken.mkdir()
    sh = spy(checkouts, "sh")
    checkouts.update_clones({clone, gone, broken})
    fetch = ("fetch", "--prune", "--quiet", "origin")
    assert sh.calls[:2] == [
        (("git", "-C", broken, *fetch), {"check": True}),
        (("git", "-C", clone, *fetch), {"check": True}),
    ]
    out = capsys.readouterr().out
    assert f"] {broken}: cannot fetch: fatal: not a git repository" in out
    assert out.endswith(f"] {clone}: fast-forwarded main by 1 commit(s)\n")


@pytest.mark.parametrize("state", ["OPEN", "MERGED"])
def test_cleanup_pulls_merged_work_into_the_owners_clone(
    clone: Path,
    config: Config,
    make_repo: Callable[..., Repo],
    monkeypatch: pytest.MonkeyPatch,
    state: str,
) -> None:
    """Once a pull request merges, the clone's own main has its changes.

    The agent may have left main checked out in its worktree, which is removed
    first so that it does not block the update.
    """
    switch_branch(clone)
    checkout = prepare_checkout(
        make_repo(),
        config.prompt("update-deps"),
        config,
        State(),
        clone.parent / "l",
    )
    git("-C", checkout.worktree, "commit", "--quiet", "--allow-empty", "-m", "work")
    git("-C", checkout.worktree, "push", "--quiet", "origin", "HEAD:main")
    git("-C", checkout.worktree, "switch", "--quiet", "main")
    entry = Pending(
        **checkout.model_dump(),
        pr_number=1,
        pr_url=HttpUrl("https://github.com/octo/project/pull/1"),
    )
    monkeypatch.setattr(checkouts, "pr_state", lambda _repo, _number: state)
    cleanup_finished(State(pending=[entry]))
    subject = git("-C", clone, "log", "-1", "--format=%s", "main")
    assert subject == ("work" if state == "MERGED" else "initial")


def test_a_failed_final_lookup_preserves_agent_work_and_its_managed_clone(
    clone: Path,
    config: Config,
    commands: FakeCommands,
    make_repo: Callable[..., Repo],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An API outage preserves committed and uncommitted work through cleanup."""
    commands.install("caffeinate")
    updated = config.model_copy(update={"label": None})
    save_state(State(managed_clones=[clone]))

    def agent(_agent: object, worktree: Path, *_args: object) -> int:
        """Leave both a local commit and an uncommitted file."""
        assert load_state().recovery[0].worktree == worktree
        (worktree / "README.md").write_text("agent commit\n")
        git("-C", worktree, "commit", "--quiet", "-am", "agent work")
        (worktree / "notes.txt").write_text("unfinished work\n")
        git("-C", worktree, "switch", "--quiet", "-c", "agent/own-branch")
        return 0

    def offline(*_args: object) -> None:
        """Fail the final PR lookup as a transient GitHub outage would."""
        raise subprocess.CalledProcessError(1, "gh", stderr="offline")

    monkeypatch.setattr(runner, "run_agent", agent)
    monkeypatch.setattr(runner, "branch_prs", offline)
    prompt = Prompt(name="p", path="README.md", cadence="monthly")
    repo = make_repo()
    assert runner.run_plan(updated, "python", [(repo, prompt)]) == ["project p: failed"]

    saved = load_state()
    [checkout] = saved.recovery
    assert checkout.final_branch == "agent/own-branch"
    assert (checkout.worktree / "notes.txt").read_text() == "unfinished work\n"
    assert git("-C", checkout.worktree, "log", "-1", "--format=%s") == "agent work"
    assert saved.managed_clones == [clone]
    assert saved.is_due(prompt, repo, "monthly")

    # Even a user removing the worktree must not make cleanup discard the
    # clone containing the retained local branches.
    git("-C", clone, "worktree", "remove", "--force", checkout.worktree)
    cleanup_finished(saved)
    assert clone.exists()
    assert load_state().recovery == [checkout]


def change_nothing(_worktree: Path, _clone: Path) -> None:
    """Fail before touching the checkout, as an agent refused by a quota does."""


def leave_a_change(worktree: Path, _clone: Path) -> None:
    """Leave an uncommitted change in the worktree."""
    (worktree / "notes.txt").write_text("unfinished\n")


def commit_on_an_own_branch(worktree: Path, _clone: Path) -> None:
    """Commit on a branch of the agent's own, without pushing."""
    git("-C", worktree, "switch", "--quiet", "-c", "agent/own-branch")
    git("-C", worktree, "commit", "--quiet", "--allow-empty", "-m", "agent work")


def commit_on_a_detached_head(worktree: Path, _clone: Path) -> None:
    """Commit on a detached HEAD, which no branch records."""
    git("-C", worktree, "switch", "--quiet", "--detach")
    git("-C", worktree, "commit", "--quiet", "--allow-empty", "-m", "agent work")


def leave_a_hidden_untracked_file(worktree: Path, _clone: Path) -> None:
    """Leave a new file that the configuration hides from git status."""
    git("-C", worktree, "config", "status.showUntrackedFiles", "no")
    (worktree / "new.txt").write_text("unfinished\n")


def stash_the_work(worktree: Path, _clone: Path) -> None:
    """Stash an edit, leaving the worktree clean and the branch unchanged."""
    (worktree / "README.md").write_text("unfinished\n")
    git("-C", worktree, "stash", "--quiet")


def stash_on_a_detached_head(worktree: Path, _clone: Path) -> None:
    """Stash an edit made on a detached HEAD."""
    git("-C", worktree, "switch", "--quiet", "--detach")
    stash_the_work(worktree, _clone)


def stash_in_the_clone_elsewhere(_worktree: Path, clone: Path) -> None:
    """Stash unrelated work on another branch of the clone the run shares."""
    git("-C", clone, "switch", "--quiet", "-c", "my-work")
    (clone / "README.md").write_text("mine\n")
    git("-C", clone, "stash", "--quiet")


def push_the_branch(worktree: Path, _clone: Path) -> None:
    """Push the run's branch unchanged, as an agent opening a pull request might."""
    git("-C", worktree, "push", "--quiet", "origin", "HEAD")


def remove_worktree_and_branch(worktree: Path, clone: Path) -> None:
    """Leave nothing behind, as a user tidying up by hand would."""
    branch = git("-C", worktree, "branch", "--show-current")
    git("-C", clone, "worktree", "remove", worktree)
    git("-C", clone, "branch", "-D", branch)


class RecoveryCase(NamedTuple):
    """What a failed agent left in its checkout, and whether cleanup keeps it."""

    act: Callable[[Path, Path], None]
    kept: bool


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(RecoveryCase(change_nothing, kept=False), id="untouched"),
        pytest.param(
            RecoveryCase(remove_worktree_and_branch, kept=False),
            id="already removed",
        ),
        pytest.param(
            RecoveryCase(stash_in_the_clone_elsewhere, kept=False),
            id="another branch's stash",
        ),
        pytest.param(RecoveryCase(leave_a_change, kept=True), id="uncommitted change"),
        pytest.param(
            RecoveryCase(leave_a_hidden_untracked_file, kept=True),
            id="hidden untracked file",
        ),
        pytest.param(RecoveryCase(stash_the_work, kept=True), id="stash"),
        pytest.param(
            RecoveryCase(stash_on_a_detached_head, kept=True),
            id="detached stash",
        ),
        pytest.param(
            RecoveryCase(commit_on_an_own_branch, kept=True),
            id="unpushed commit",
        ),
        pytest.param(
            RecoveryCase(commit_on_a_detached_head, kept=True),
            id="detached commit",
        ),
        pytest.param(RecoveryCase(push_the_branch, kept=True), id="pushed branch"),
    ],
)
def test_cleanup_removes_recovery_checkouts_that_hold_no_work(
    clone: Path,
    config: Config,
    make_repo: Callable[..., Repo],
    capsys: pytest.CaptureFixture[str],
    case: RecoveryCase,
) -> None:
    """Failed runs that changed nothing are removed; any work is kept for recovery."""
    state = State()
    checkout = prepare_checkout(
        make_repo(),
        config.prompt("update-deps"),
        config,
        state,
        clone.parent / "l",
    )
    case.act(checkout.worktree, clone)
    checkout.final_branch = (
        git("-C", checkout.worktree, "branch", "--show-current")
        if checkout.worktree.exists()
        else None
    )
    state.recovery = [checkout]
    pushed = case.act is push_the_branch
    work = "pushed" if pushed else "local" if case.kept else None
    assert checkouts.recovery_work(checkout) == work
    capsys.readouterr()

    cleanup_finished(state)

    assert load_state().recovery == ([checkout] if case.kept else [])
    assert checkout.worktree.exists() is case.kept
    assert (checkout.branch in git("-C", clone, "branch", "--list")) is case.kept
    removal = f"{checkout.worktree}: recovery checkout holds no work; removing it"
    assert (removal in capsys.readouterr().out) is not case.kept


def test_a_recovery_checkout_of_a_deleted_clone_is_forgotten(tmp_path: Path) -> None:
    """A recovery entry whose clone and worktree are both gone holds no work."""
    gone = tmp_path / "gone"
    checkout = Checkout(
        repo="octo/project",
        clone=gone,
        worktree=gone / "wt",
        branch="b",
        log=tmp_path / "l",
        started=dt.datetime(2026, 11, 26, tzinfo=dt.UTC),
    )
    cleanup_finished(State(recovery=[checkout]))
    assert load_state().recovery == []


def recovery_pr(state: str) -> PullRequest:
    """Pull request 9 of octo/project, in the given state."""
    return PullRequest.model_validate({
        "number": 9,
        "url": "https://github.com/octo/project/pull/9",
        "state": state,
        "createdAt": dt.datetime(2026, 11, 26, tzinfo=dt.UTC),
    })


@pytest.fixture
def recovery(clone: Path, config: Config, make_repo: Callable[..., Repo]) -> Checkout:
    """A checkout of octo/project, as a run records it before its agent starts."""
    return prepare_checkout(
        make_repo(),
        config.prompt("update-deps"),
        config,
        State(),
        clone.parent / "l",
    )


@pytest.mark.usefixtures("clone")
@pytest.mark.parametrize("pr_state", ["OPEN", "MERGED", "CLOSED"])
def test_a_recovery_checkout_with_a_pull_request_is_tracked_as_pending(
    recovery: Checkout,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    pr_state: str,
) -> None:
    """An interrupted run's pull request is found, then cleaned up once finished."""
    push_the_branch(recovery.worktree, recovery.clone)
    recovery.final_branch = "agent/own-branch"
    asked: list[tuple[str, list[str]]] = []

    def branch_prs(repo: str, branches: list[str]) -> list[PullRequest]:
        """Find pull request 9 for the checkout's branches."""
        asked.append((repo, branches))
        return [recovery_pr(pr_state)]

    monkeypatch.setattr(checkouts, "branch_prs", branch_prs)
    monkeypatch.setattr(checkouts, "pr_state", lambda _repo, _number: pr_state)
    capsys.readouterr()

    cleanup_finished(State(recovery=[recovery]))

    assert asked == [("octo/project", sorted([recovery.branch, "agent/own-branch"]))]
    tracked = pr_state == "OPEN"
    pending = Pending(
        **recovery.model_dump(),
        pr_number=9,
        pr_url=HttpUrl("https://github.com/octo/project/pull/9"),
    )
    assert load_state().recovery == []
    assert load_state().pending == ([pending] if tracked else [])
    assert recovery.worktree.exists() is tracked
    out = [line.partition("] ")[2] for line in capsys.readouterr().out.splitlines()]
    found = (
        f"{recovery.worktree}: found https://github.com/octo/project/pull/9;"
        " tracking it like any other"
    )
    cleaned = [] if tracked else [f"octo/project#9 is {pr_state.lower()}; cleaning up"]
    assert out == [found, *cleaned]


@pytest.mark.usefixtures("clone")
def test_a_recovery_checkout_with_multiple_pull_requests_retains_worktree(
    recovery: Checkout,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every PR from an interrupted run is tracked and keeps the shared worktree."""
    push_the_branch(recovery.worktree, recovery.clone)
    prs = [
        PullRequest.model_validate({
            "number": number,
            "url": f"https://github.com/octo/project/pull/{number}",
            "state": "OPEN",
            "createdAt": recovery.started,
        })
        for number in (9, 10)
    ]
    states = {9: "MERGED", 10: "OPEN"}
    monkeypatch.setattr(checkouts, "branch_prs", lambda *_args: prs)
    monkeypatch.setattr(checkouts, "pr_state", lambda _repo, number: states[number])

    cleanup_finished(State(recovery=[recovery]))

    assert load_state().recovery == []
    assert [entry.pr_number for entry in load_state().pending] == [10]
    assert recovery.worktree.exists()

    states[10] = "MERGED"
    cleanup_finished(load_state())
    assert load_state().pending == []
    assert not recovery.worktree.exists()


def test_a_recovery_checkout_without_a_pull_request_is_kept(
    clone: Path,
    config: Config,
    make_repo: Callable[..., Repo],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A pushed branch with no pull request, or whose lookup fails, stays."""
    with_work = [
        prepare_checkout(make_repo(), prompt, config, State(), clone.parent / "l")
        for prompt in (config.prompt("update-deps"), config.prompt("simplify-codebase"))
    ]
    for checkout in with_work:
        push_the_branch(checkout.worktree, clone)
    offline = with_work[0]

    def branch_prs(_repo: str, branches: list[str]) -> list[PullRequest]:
        """Fail for the first checkout and find nothing for the second."""
        if branches == offline.recorded_branches:
            raise subprocess.CalledProcessError(1, "gh", stderr="offline")
        return []

    monkeypatch.setattr(checkouts, "branch_prs", branch_prs)
    capsys.readouterr()
    cleanup_finished(State(recovery=with_work))
    assert load_state().recovery == with_work
    assert load_state().pending == []
    out = [line.partition("] ")[2] for line in capsys.readouterr().out.splitlines()]
    assert out == [f"{offline.worktree}: cannot look up its pull requests: offline"]


def run_an_agent_inside(worktree: Path, _clone: Path, commands: FakeCommands) -> None:
    """Leave a process running in the worktree, as an agent outliving its run."""
    commands.rules.clear()
    commands.on("lsof", stdout=cwd_listing(worktree.resolve()))


def leave_a_change_too(worktree: Path, _clone: Path, _commands: FakeCommands) -> None:
    """Leave an uncommitted change besides the pushed branch."""
    leave_a_change(worktree, _clone)


def commit_without_pushing(
    worktree: Path,
    _clone: Path,
    _commands: FakeCommands,
) -> None:
    """Commit after the push, leaving a commit only the worktree holds."""
    git("-C", worktree, "commit", "--quiet", "--allow-empty", "-m", "agent work")


@pytest.mark.parametrize(
    "act",
    [
        pytest.param(run_an_agent_inside, id="agent still running"),
        pytest.param(leave_a_change_too, id="uncommitted change"),
        pytest.param(commit_without_pushing, id="unpushed commit"),
    ],
)
def test_local_work_is_kept_whatever_its_pull_request(
    clone: Path,
    recovery: Checkout,
    monkeypatch: pytest.MonkeyPatch,
    no_processes: FakeCommands,
    act: Callable[[Path, Path, FakeCommands], None],
) -> None:
    """A merged pull request never releases work that only the checkout holds."""
    push_the_branch(recovery.worktree, clone)
    act(recovery.worktree, clone, no_processes)

    def branch_prs(*_args: object) -> list[PullRequest]:
        """Fail the test: local work must not be looked up."""
        raise AssertionError

    monkeypatch.setattr(checkouts, "branch_prs", branch_prs)
    cleanup_finished(State(recovery=[recovery]))
    assert load_state().recovery == [recovery]
    assert load_state().pending == []
    assert recovery.worktree.exists()


def test_a_recovery_checkout_of_a_deleted_clone_is_not_looked_up(
    clone: Path,
    recovery: Checkout,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A worktree that outlived its clone stays, since cleanup cannot remove it."""
    shutil.rmtree(clone)

    def branch_prs(*_args: object) -> list[PullRequest]:
        """Fail the test: nothing should be looked up."""
        raise AssertionError

    monkeypatch.setattr(checkouts, "branch_prs", branch_prs)
    cleanup_finished(State(recovery=[recovery]))
    assert load_state().recovery == [recovery]
    assert load_state().pending == []


@pytest.mark.usefixtures("clone")
def test_recovery_work_commands(
    config: Config,
    make_repo: Callable[..., Repo],
    spy: Callable[[Any, str], Spy],
    tmp_path: Path,
) -> None:
    """Each check runs git in the worktree and fails on a git error."""
    checkout = prepare_checkout(
        make_repo(),
        config.prompt("update-deps"),
        config,
        State(),
        tmp_path / "l",
    )
    sh = spy(checkouts, "sh")
    assert checkouts.recovery_work(checkout) is None
    git_in = ("git", "-C", checkout.worktree)
    head = f"refs/heads/{checkout.branch}"
    check: dict[str, bool] = {"check": True}
    assert sh.calls == [
        (("lsof", "-a", "-d", "cwd", "-Fn"), {}),
        (
            (
                "git",
                "-C",
                checkout.clone,
                "for-each-ref",
                "--format=%(refname:short)",
                "refs/heads",
            ),
            check,
        ),
        (
            ("git", "-C", checkout.clone, "worktree", "list", "--porcelain"),
            {"check": False},
        ),
        (
            (*git_in, "branch", "--show-current"),
            {"check": False},
        ),
        (
            (*git_in, "reflog", "--format=%gs"),
            {"check": False},
        ),
        (
            (
                "git",
                "-C",
                checkout.clone,
                "for-each-ref",
                "--format=%(refname:short)",
                "refs/heads",
            ),
            check,
        ),
        (
            ("git", "-C", checkout.clone, "worktree", "list", "--porcelain"),
            {"check": False},
        ),
        ((*git_in, *checkouts.STATUS), check),
        ((*git_in, "branch", "--show-current"), check),
        ((*git_in, "stash", "list", "--format=%gs"), check),
        ((*git_in, "for-each-ref", "--format=%(refname)", head), check),
        ((*git_in, "log", "--oneline", "HEAD", head, "--not", "--remotes"), check),
        ((*git_in, "for-each-ref", f"refs/remotes/origin/{checkout.branch}"), check),
    ]


def test_an_interrupted_agents_unrecorded_branch_is_kept(
    clone: Path,
    config: Config,
    make_repo: Callable[..., Repo],
) -> None:
    """Work on a branch the agent switched to is kept, though none was recorded."""
    checkout = prepare_checkout(
        make_repo(),
        config.prompt("update-deps"),
        config,
        State(),
        clone.parent / "l",
    )
    commit_on_an_own_branch(checkout.worktree, clone)
    assert checkout.final_branch is None
    cleanup_finished(State(recovery=[checkout]))
    assert load_state().recovery == [checkout]


def test_a_worktree_on_a_pushed_unrecorded_branch_is_kept(
    clone: Path,
    config: Config,
    make_repo: Callable[..., Repo],
) -> None:
    """A pushed branch the agent switched to may have a pull request, so it stays."""
    checkout = prepare_checkout(
        make_repo(),
        config.prompt("update-deps"),
        config,
        State(),
        clone.parent / "l",
    )
    git("-C", checkout.worktree, "switch", "--quiet", "-c", "agent/own-branch")
    git("-C", checkout.worktree, "push", "--quiet", "origin", "HEAD")
    git("-C", clone, "fetch", "--quiet", "origin")
    cleanup_finished(State(recovery=[checkout]))
    assert load_state().recovery == [checkout]


def test_a_missing_worktree_checks_only_the_recorded_branches(
    clone: Path,
    tmp_path: Path,
    spy: Callable[[Any, str], Spy],
) -> None:
    """Without a worktree, the clone's own HEAD is never mistaken for the run's."""
    git("-C", clone, "commit", "--quiet", "--allow-empty", "-m", "clone's own work")
    checkout = Checkout(
        repo="octo/project",
        clone=clone,
        worktree=tmp_path / "gone",
        branch="never-created",
        log=tmp_path / "l",
        started=dt.datetime(2026, 11, 26, tzinfo=dt.UTC),
    )
    sh = spy(checkouts, "sh")
    assert checkouts.recovery_work(checkout) is None
    refs = ("git", "-C", clone, "for-each-ref")
    check: dict[str, bool] = {"check": True}
    assert sh.calls == [
        (("git", "-C", clone, "stash", "list", "--format=%gs"), check),
        ((*refs, "--format=%(refname)", "refs/heads/never-created"), check),
        ((*refs, "refs/remotes/origin/never-created"), check),
    ]


def test_a_kept_recovery_checkout_does_not_stop_the_rest_being_removed(
    clone: Path,
    config: Config,
    make_repo: Callable[..., Repo],
) -> None:
    """Checkouts after one holding work are still checked and removed."""
    prompts = [config.prompt("update-deps"), config.prompt("simplify-codebase")]
    with_work, empty = (
        prepare_checkout(make_repo(), prompt, config, State(), clone.parent / "l")
        for prompt in prompts
    )
    leave_a_change(with_work.worktree, clone)
    cleanup_finished(State(recovery=[with_work, empty]))
    assert load_state().recovery == [with_work]
    assert not empty.worktree.exists()


@pytest.mark.parametrize(
    ("subject", "stashed"),
    [
        pytest.param("WIP on run: 1234567 initial", True, id="automatic message"),
        pytest.param("On run: my message", True, id="custom message"),
        pytest.param("WIP on (no branch): 1234567 initial", True, id="detached"),
        pytest.param("WIP on runner: 1234567 initial", False, id="prefix of a name"),
        pytest.param("WIP on main: 1234567 initial", False, id="another branch"),
        pytest.param("", False, id="no stashes"),
    ],
)
def test_stashed_on(subject: str, *, stashed: bool) -> None:
    """Stashes count only when made on one of the given branches."""
    assert checkouts.stashed_on(["run", "(no branch)"], subject) is stashed


def corrupt_the_index(git_dir: Path) -> None:
    """Truncate the index, so git status fails with no output."""
    (git_dir / "index").write_bytes(b"DIRC")


def test_a_recovery_checkout_git_cannot_inspect_is_kept(
    clone: Path,
    config: Config,
    make_repo: Callable[..., Repo],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A corrupt index hides the worktree's edits, so the checkout is kept."""
    state = State(managed_clones=[clone])
    checkout = prepare_checkout(
        make_repo(),
        config.prompt("update-deps"),
        config,
        state,
        clone.parent / "l",
    )
    (checkout.worktree / "README.md").write_text("unfinished\n")
    git_dir = Path(git("-C", checkout.worktree, "rev-parse", "--absolute-git-dir"))
    corrupt_the_index(git_dir)
    state.recovery = [checkout]
    assert checkouts.recovery_work(checkout) == "local"
    capsys.readouterr()

    cleanup_finished(state)

    assert load_state().recovery == [checkout]
    assert (checkout.worktree / "README.md").read_text() == "unfinished\n"
    assert load_state().managed_clones == [clone]
    out = capsys.readouterr().out
    assert f"{checkout.worktree}: cannot inspect it, so keeping it: " in out
    assert "index" in out


def test_a_clone_git_cannot_inspect_is_not_disposable(clone: Path) -> None:
    """A clone whose index is corrupt may hold work, so it is not deleted."""
    corrupt_the_index(clone / ".git")
    disposable, reason = clone_is_disposable(clone)
    assert not disposable
    assert reason.startswith("cannot be inspected: ")
    assert "index" in reason


def test_a_worktree_that_outlives_its_clone_is_kept(
    clone: Path,
    config: Config,
    make_repo: Callable[..., Repo],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A worktree outside a deleted clone may still hold files, so it stays listed."""
    checkout = prepare_checkout(
        make_repo(),
        config.prompt("update-deps"),
        config,
        State(),
        clone.parent / "l",
    )
    (checkout.worktree / "notes.txt").write_text("unfinished\n")
    shutil.rmtree(clone)
    assert checkouts.recovery_work(checkout) == "local"
    capsys.readouterr()
    cleanup_finished(State(recovery=[checkout]))
    assert load_state().recovery == [checkout]
    assert (checkout.worktree / "notes.txt").exists()
    assert f"{checkout.worktree}: its clone is gone, so keeping it" in (
        capsys.readouterr().out
    )


def cwd_listing(*cwds: Path | str) -> str:
    """Lines lsof -Fn prints for processes with these working directories."""
    return "".join(f"p{pid}\nfcwd\nn{cwd}\n" for pid, cwd in enumerate(cwds, 1))


@pytest.mark.parametrize(
    ("where", "used"),
    [
        pytest.param(".", True, id="at the root"),
        pytest.param("src/deep", True, id="below the root"),
        pytest.param("../other", False, id="elsewhere"),
        pytest.param("../wt-sibling", False, id="a sibling sharing its prefix"),
    ],
)
def test_in_use_finds_processes_inside_the_worktree(
    tmp_path: Path,
    no_processes: FakeCommands,
    where: str,
    *,
    used: bool,
) -> None:
    """Only a working directory at or below the worktree counts."""
    worktree = tmp_path / "wt"
    worktree.mkdir()
    no_processes.rules.clear()
    no_processes.on("lsof", stdout=cwd_listing("/", (worktree / where).resolve()))
    assert checkouts.in_use(worktree) is used
    assert no_processes.calls("lsof") == [["-a", "-d", "cwd", "-Fn"]]


@pytest.mark.parametrize(
    ("stdout", "code", "used"),
    [
        pytest.param("", 1, True, id="lsof fails with no output"),
        pytest.param(cwd_listing("/"), 1, False, id="partial output"),
        pytest.param("WORKTREE", 1, True, id="partial output naming it"),
    ],
)
def test_in_use_when_lsof_fails(
    tmp_path: Path,
    no_processes: FakeCommands,
    stdout: str,
    code: int,
    *,
    used: bool,
) -> None:
    """A failing lsof means in use, unless what it printed rules the worktree out.

    lsof exits 1 when it cannot read some processes, such as other users'.
    """
    worktree = tmp_path / "wt"
    worktree.mkdir()
    no_processes.rules.clear()
    no_processes.on(
        "lsof",
        stdout=stdout.replace("WORKTREE", cwd_listing(worktree.resolve())),
        code=code,
    )
    assert checkouts.in_use(worktree) is used


@pytest.mark.parametrize(
    "descriptor",
    [
        pytest.param("fcwd\n", id="descriptor printed"),
        pytest.param("", id="descriptor left out"),
    ],
)
def test_processes_in_pairs_each_process_with_its_directory(
    tmp_path: Path,
    no_processes: FakeCommands,
    descriptor: str,
) -> None:
    """Every process inside the worktree is found, and no other.

    Newer lsof versions print the descriptor only when asked for it.
    """
    inside = tmp_path.resolve()
    no_processes.rules.clear()
    listing = cwd_listing("/", inside, inside / "src", inside.parent, inside)
    no_processes.on("lsof", stdout=listing.replace("fcwd\n", descriptor))
    assert checkouts.processes_in(tmp_path) == [2, 3, 5]


def test_in_use_without_lsof(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without lsof, nothing can be ruled out, so the worktree counts as in use."""
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    assert checkouts.in_use(tmp_path)


def test_a_recovery_checkout_a_process_still_uses_is_kept(
    clone: Path,
    config: Config,
    make_repo: Callable[..., Repo],
    no_processes: FakeCommands,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An agent left running by a killed runner keeps its clean worktree."""
    checkout = prepare_checkout(
        make_repo(),
        config.prompt("update-deps"),
        config,
        State(),
        clone.parent / "l",
    )
    no_processes.rules.clear()
    no_processes.on("lsof", stdout=cwd_listing(checkout.worktree.resolve()))
    assert checkouts.recovery_work(checkout) == "local"
    capsys.readouterr()
    cleanup_finished(State(recovery=[checkout]))
    assert load_state().recovery == [checkout]
    assert checkout.worktree.exists()
    assert f"{checkout.worktree}: a process may still be using it, so keeping it" in (
        capsys.readouterr().out
    )


def test_local_branches_reads_git_branches(
    tmp_path: Path,
    spy: Callable[[Any, str], Spy],
) -> None:
    """local_branches lists only refs/heads in a git repo, or empty if not git."""
    exists = spy(Path, "exists")
    assert checkouts.local_branches(tmp_path) == set()
    assert exists.calls == [((tmp_path / ".git",), {})]

    clone = tmp_path / "clone"
    git("init", "--quiet", "--initial-branch=main", clone)
    git("-C", clone, "commit", "--quiet", "--allow-empty", "-m", "init")
    git("-C", clone, "branch", "feat/a")
    git("-C", clone, "tag", "v1")
    sh = spy(checkouts, "sh")
    assert checkouts.local_branches(clone) == {"feat/a", "main"}
    assert sh.calls == [
        (
            (
                "git",
                "-C",
                clone,
                "for-each-ref",
                "--format=%(refname:short)",
                "refs/heads",
            ),
            {"check": True},
        ),
    ]


def test_worktree_branches_tracks_only_worktree_branches_beyond_baseline(
    clone: Path,
    config: Config,
    make_repo: Callable[..., Repo],
    spy: Callable[[Any, str], Spy],
    tmp_path: Path,
) -> None:
    """Branches checked out or renamed in the worktree count; owner branches do not."""
    assert (
        checkouts.worktree_branches(
            Checkout(
                repo="octo/project",
                clone=clone,
                worktree=tmp_path / "missing",
                branch="b",
                log=tmp_path / "l",
                started=dt.datetime(2026, 11, 26, tzinfo=dt.UTC),
            ),
        )
        == set()
    )
    no_repo = tmp_path / "plain"
    no_repo.mkdir()
    assert (
        checkouts.worktree_branches(
            Checkout(
                repo="octo/project",
                clone=no_repo,
                worktree=no_repo,
                branch="b",
                log=tmp_path / "l",
                started=dt.datetime(2026, 11, 26, tzinfo=dt.UTC),
            ),
        )
        == set()
    )
    non_git_wt = tmp_path / "plain-wt"
    non_git_wt.mkdir()
    assert (
        checkouts.worktree_branches(
            Checkout(
                repo="octo/project",
                clone=clone,
                worktree=non_git_wt,
                branch="b",
                log=tmp_path / "l",
                started=dt.datetime(2026, 11, 26, tzinfo=dt.UTC),
            ),
        )
        == set()
    )

    checkout = prepare_checkout(
        make_repo(),
        config.prompt("update-deps"),
        config,
        State(),
        tmp_path / "l",
    )
    # Owner creates an unrelated branch in the shared clone during the run.
    git("-C", clone, "switch", "--quiet", "-c", "owner/wip")
    git("-C", clone, "commit", "--quiet", "--allow-empty", "-m", "owner wip")

    # Agent creates, switches, renames, visits main, and detaches in its worktree.
    git("-C", checkout.worktree, "switch", "--quiet", "-c", "fix/issue-1")
    git("-C", checkout.worktree, "switch", "--quiet", "main")
    git("-C", checkout.worktree, "checkout", "--quiet", "-b", "fix/issue-2")
    git("-C", checkout.worktree, "branch", "-m", "fix/renamed")
    git("-C", checkout.worktree, "switch", "--quiet", "--detach")

    sh = spy(checkouts, "sh")
    assert checkouts.worktree_branches(checkout) == {
        checkout.branch,
        "fix/issue-1",
        "fix/renamed",
    }
    assert sh.calls == [
        (
            (
                "git",
                "-C",
                clone,
                "for-each-ref",
                "--format=%(refname:short)",
                "refs/heads",
            ),
            {"check": True},
        ),
        (("git", "-C", clone, "worktree", "list", "--porcelain"), {"check": False}),
        (
            ("git", "-C", checkout.worktree, "branch", "--show-current"),
            {"check": False},
        ),
        (("git", "-C", checkout.worktree, "reflog", "--format=%gs"), {"check": False}),
    ]


def test_worktree_branches_reads_current_branch_without_reflog(
    clone: Path,
    config: Config,
    make_repo: Callable[..., Repo],
    tmp_path: Path,
) -> None:
    """Even with reflogs disabled, the worktree's checked-out branch is found."""
    git("-C", clone, "config", "core.logAllRefUpdates", "false")
    checkout = prepare_checkout(
        make_repo(),
        config.prompt("update-deps"),
        config,
        State(),
        tmp_path / "l",
    )
    assert checkouts.worktree_branches(checkout) == {checkout.branch}


def test_interrupted_multi_pr_run_recovers_worktree_branches_not_owner_branches(
    clone: Path,
    config: Config,
    make_repo: Callable[..., Repo],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Interrupted runs recover extra worktree PRs and leave owner branches intact."""
    state = State()
    checkout = prepare_checkout(
        make_repo(),
        config.prompt("update-deps"),
        config,
        state,
        tmp_path / "l",
    )
    save_state(State(recovery=[checkout]))

    # Owner creates an unpushed branch in the clone while the agent works.
    git("-C", clone, "switch", "--quiet", "-c", "owner/wip")
    git("-C", clone, "commit", "--quiet", "--allow-empty", "-m", "owner wip")

    # Agent pushes the initial branch and a second branch before being interrupted.
    push_the_branch(checkout.worktree, clone)
    git("-C", checkout.worktree, "switch", "--quiet", "-c", "fix/issue-2")
    git("-C", checkout.worktree, "commit", "--quiet", "--allow-empty", "-m", "fix 2")
    git("-C", checkout.worktree, "push", "--quiet", "origin", "HEAD")

    asked: list[list[str]] = []
    prs = [
        PullRequest.model_validate({
            "number": number,
            "url": f"https://github.com/octo/project/pull/{number}",
            "state": "OPEN",
            "createdAt": checkout.started,
        })
        for number in (11, 12)
    ]
    states = {11: "MERGED", 12: "OPEN"}

    def fake_branch_prs(_repo: str, branches: list[str]) -> list[PullRequest]:
        """Record queried branches and return both PRs."""
        asked.append(branches)
        return prs

    monkeypatch.setattr(checkouts, "branch_prs", fake_branch_prs)
    monkeypatch.setattr(checkouts, "pr_state", lambda _repo, number: states[number])

    cleanup_finished(load_state())

    assert asked == [sorted([checkout.branch, "fix/issue-2"])]
    saved = load_state()
    assert saved.recovery == []
    assert [entry.pr_number for entry in saved.pending] == [12]
    assert checkout.worktree.exists()

    states[12] = "MERGED"
    cleanup_finished(load_state())

    assert load_state().pending == []
    assert not checkout.worktree.exists()
    assert git("-C", clone, "branch", "--format=%(refname:short)").splitlines() == [
        "main",
        "owner/wip",
    ]


def test_corrupt_clone_config_keeps_recovery_checkout_and_cleans_others(
    clone: Path,
    config: Config,
    make_repo: Callable[..., Repo],
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """A branch-discovery git error keeps that checkout and cleans up the rest."""
    broken = prepare_checkout(
        make_repo(),
        config.prompt("update-deps"),
        config,
        State(),
        clone.parent / "broken.log",
    )
    other = clone.parent / "other"
    other_origin = tmp_path / "other-origin.git"
    other_wt = clone.parent / "other-wt"
    git("init", "--quiet", "--bare", "--initial-branch=main", other_origin)
    git("init", "--quiet", "--initial-branch=main", other)
    git("-C", other, "commit", "--quiet", "--allow-empty", "-m", "init")
    git("-C", other, "remote", "add", "origin", other_origin)
    git("-C", other, "push", "--quiet", "origin", "main")
    clean = Checkout(
        repo="octo/other",
        clone=other,
        worktree=other_wt,
        branch="chore/clean",
        baseline_branches=["main"],
        log=tmp_path / "clean.log",
        started=dt.datetime(2026, 11, 26, tzinfo=dt.UTC),
    )
    git("-C", other, "worktree", "add", "--quiet", "--no-track", "-b", "chore/clean",
        other_wt, "origin/main")  # fmt: skip
    (clone / ".git" / "config").write_text("[invalid\n")
    capsys.readouterr()

    cleanup_finished(State(recovery=[broken, clean]))

    assert load_state().recovery == [broken]
    assert not other_wt.exists()
    out = capsys.readouterr().out
    assert f"{broken.worktree}: cannot inspect it, so keeping it: " in out
    assert f"{clean.worktree}: recovery checkout holds no work; removing it" in out


def test_nested_worktree_branches_and_work_are_tracked_without_owner_worktree(
    clone: Path,
    config: Config,
    make_repo: Callable[..., Repo],
    spy: Callable[[Any, str], Spy],
    tmp_path: Path,
) -> None:
    """Additional worktrees created inside the checkout belong to the run."""
    (clone / ".gitignore").write_text(".worktrees/\n")
    git("-C", clone, "add", ".gitignore")
    git("-C", clone, "commit", "--quiet", "-m", "ignore worktrees")
    git("-C", clone, "push", "--quiet", "origin", "main")
    checkout = prepare_checkout(
        make_repo(),
        config.prompt("update-deps"),
        config,
        State(),
        tmp_path / "l",
    )
    owner_wt = tmp_path / "owner-wt"
    git("-C", clone, "worktree", "add", "--quiet", "-b", "owner/wt", owner_wt, "main")

    nested_wt = checkout.worktree / ".worktrees" / "issue-2"
    git(
        "-C",
        checkout.worktree,
        "worktree",
        "add",
        "--quiet",
        "-b",
        "fix/nested",
        nested_wt,
        "main",
    )
    assert checkouts.worktree_branches(checkout) == {checkout.branch, "fix/nested"}

    # Pushed nested branch counts as pushed (not local), keeping lines covered.
    git("-C", nested_wt, "push", "--quiet", "origin", "HEAD")
    assert checkouts.recovery_work(checkout) == "pushed"

    # Detached commit in primary worktree with clean nested worktree is still local.
    git("-C", checkout.worktree, "switch", "--quiet", "--detach")
    git("-C", checkout.worktree, "commit", "--quiet", "--allow-empty", "-m", "primary")
    assert checkouts.recovery_work(checkout) == "local"
    git("-C", checkout.worktree, "switch", "--quiet", checkout.branch)

    # Detached commit only in the nested worktree still counts as local work.
    git("-C", nested_wt, "switch", "--quiet", "--detach")
    git("-C", nested_wt, "commit", "--quiet", "--allow-empty", "-m", "nested local")
    sh = spy(checkouts, "sh")
    assert checkouts.recovery_work(checkout) == "local"
    assert (
        ("git", "-C", nested_wt, "log", "--oneline", "HEAD", "--not", "--remotes"),
        {"check": True},
    ) in sh.calls

    checkouts.sync_branches(checkout)
    remove_checkout(checkout)
    assert not checkout.worktree.exists()
    assert not nested_wt.exists()
    assert owner_wt.exists()
    assert "owner/wt" in git("-C", clone, "branch", "--list")
    assert "fix/nested" not in git("-C", clone, "branch", "--list")


def test_disabled_reflog_with_unrecorded_branches_keeps_recovery_checkout(
    clone: Path,
    config: Config,
    make_repo: Callable[..., Repo],
    capsys: pytest.CaptureFixture[str],
    spy: Callable[[Any, str], Spy],
) -> None:
    """Keep recovery checkouts when missing reflogs leave new branches unrecorded."""
    assert not checkouts.discovery_incomplete(
        Checkout(
            repo="octo/project",
            clone=clone,
            worktree=clone.parent / "missing",
            branch="b",
            log=clone.parent / "l",
            started=dt.datetime(2026, 11, 26, tzinfo=dt.UTC),
        ),
    )

    git("-C", clone, "config", "core.logAllRefUpdates", "false")
    checkout = prepare_checkout(
        make_repo(),
        config.prompt("update-deps"),
        config,
        State(),
        clone.parent / "l",
    )
    assert not checkouts.discovery_incomplete(checkout)

    git("-C", checkout.worktree, "switch", "--quiet", "-c", "fix/hidden")
    git("-C", checkout.worktree, "switch", "--quiet", "-c", "fix/final")
    sh = spy(checkouts, "sh")
    exists = spy(Path, "exists")
    assert checkouts.discovery_incomplete(checkout)
    assert ((checkout.worktree / ".git",), {}) in exists.calls
    assert sh.calls[-1] == (
        ("git", "-C", checkout.worktree, "reflog", "--format=%gs"),
        {"check": False},
    )

    capsys.readouterr()
    assert checkouts.recovery_work(checkout) == "local"
    cleanup_finished(State(recovery=[checkout]))
    assert load_state().recovery == [checkout]
    assert checkout.worktree.exists()
    assert f"{checkout.worktree}: worktree reflog is empty; keeping it" in (
        capsys.readouterr().out
    )


def test_cleanup_keeps_shared_worktree_while_recovery_checkout_remains(
    clone: Path,
    config: Config,
    make_repo: Callable[..., Repo],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A merged pending PR does not delete a worktree also kept for recovery."""
    git("-C", clone, "config", "core.logAllRefUpdates", "false")
    checkout = prepare_checkout(
        make_repo(),
        config.prompt("update-deps"),
        config,
        State(),
        clone.parent / "l",
    )
    git("-C", checkout.worktree, "switch", "--quiet", "-c", "fix/hidden")
    git("-C", checkout.worktree, "switch", "--quiet", "-c", "fix/final")
    pending = Pending(
        **checkout.model_dump(),
        pr_number=5,
        pr_url=HttpUrl("https://github.com/octo/project/pull/5"),
    )
    monkeypatch.setattr(checkouts, "pr_state", lambda _repo, _num: "MERGED")

    cleanup_finished(State(pending=[pending], recovery=[checkout]))

    saved = load_state()
    assert saved.pending == []
    assert saved.recovery == [checkout]
    assert checkout.worktree.exists()
