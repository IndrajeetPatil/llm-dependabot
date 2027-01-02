"""Tests for planning due prompts, running the agent, and labelling its pull request."""

import datetime as dt
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, ClassVar, NamedTuple, override

import pytest
import typer

from llm_dependabot import checkouts, runner
from llm_dependabot.checkouts import SkipRepoError
from llm_dependabot.config import Agent, Prompt, PullRequestLabel
from llm_dependabot.github import PullRequest, Repo
from llm_dependabot.runner import (
    current_branch,
    label_pr,
    labelling_early,
    planned_runs,
    process_repo,
    run_agent,
    run_plan,
)
from llm_dependabot.state import Checkout, State, load_state

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    import filelock

    from llm_dependabot.config import Config
    from tests.conftest import FakeCommands, Spy

pytestmark: pytest.MarkDecorator = pytest.mark.usefixtures(
    "no_processes",
    "no_grace",
)

TODAY: dt.date = dt.datetime.now().astimezone().date()
STARTED: dt.datetime = dt.datetime(2026, 11, 26, 9, tzinfo=dt.UTC)
LABEL: PullRequestLabel = PullRequestLabel(name="bot", color="5fbfae")


def logged(capsys: pytest.CaptureFixture[str]) -> list[str]:
    """The messages logged so far, without their timestamps."""
    return [line.partition("] ")[2] for line in capsys.readouterr().out.splitlines()]


@pytest.fixture
def no_grace(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give leftover processes no real time to act on each signal.

    Otherwise a mutant that signals when nothing is left over sleeps through
    the grace period in several tests, and mutmut reports a timeout.
    """
    monkeypatch.setattr(runner, "LEFTOVER_GRACE_SECONDS", 0)


@pytest.fixture
def repos(make_repo: Callable[..., Repo]) -> list[Repo]:
    """Two repositories: one with both prompts, one with update-deps."""
    return [
        make_repo("both", "update-deps", "simplify-codebase"),
        make_repo("deps", "update-deps"),
    ]


class PlanCase(NamedTuple):
    """A planning scenario: what already ran today, what is forced, what runs."""

    group: str
    ran_today: list[str]
    forced: list[str]
    expected: list[str]


EVERYTHING: list[str] = [
    "both update-deps",
    "both simplify-codebase",
    "deps update-deps",
]


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(PlanCase("python", [], [], EVERYTHING), id="first run"),
        pytest.param(
            PlanCase(
                "python",
                ["simplify-codebase octo/both"],
                [],
                ["both update-deps", "deps update-deps"],
            ),
            id="monthly prompt ran this month",
        ),
        pytest.param(
            PlanCase("python", ["update-deps octo/deps"], [], EVERYTHING),
            id="weekly prompt ran today",
        ),
        pytest.param(
            PlanCase(
                "rest",
                ["update-deps octo/deps"],
                [],
                ["both update-deps", "both simplify-codebase"],
            ),
            id="group override makes a weekly prompt monthly",
        ),
        pytest.param(
            PlanCase(
                "python",
                ["simplify-codebase octo/both"],
                ["simplify-codebase"],
                ["both simplify-codebase"],
            ),
            id="forced prompt runs whatever its cadence",
        ),
    ],
)
def test_planned_runs(config: Config, repos: list[Repo], case: PlanCase) -> None:
    """Each repository runs the prompts it carries that are due, or forced."""
    state = State(last_runs=dict.fromkeys(case.ran_today, TODAY))
    plan = planned_runs(config, config.group(case.group), repos, state, case.forced)
    assert [f"{repo.name} {prompt.name}" for repo, prompt in plan] == case.expected


def test_an_unknown_forced_prompt_fails(config: Config, repos: list[Repo]) -> None:
    """Forcing an unknown prompt fails."""
    with pytest.raises(typer.Exit):
        planned_runs(config, config.group("python"), repos, State(), ["missing"])


@pytest.mark.parametrize(
    ("code", "via_argument", "exit_code"),
    [
        pytest.param("import sys; print(sys.argv[1])", True, 0, id="argument"),
        pytest.param(
            "import sys; print(sys.stdin.read()); sys.exit(3)",
            False,
            3,
            id="stdin",
        ),
    ],
)
def test_run_agent(
    tmp_path: Path,
    code: str,
    exit_code: int,
    *,
    via_argument: bool,
) -> None:
    """The prompt reaches the agent, its output is logged, and its exit code returns."""
    command = [sys.executable, "-c", code, *(["{prompt}"] if via_argument else [])]
    log = tmp_path / "run.log"
    agent = Agent(name="python", command=command)
    assert run_agent(agent, tmp_path, "the prompt", log, 1) == exit_code
    assert log.read_text() == "the prompt\n"


class RecordingPopen(subprocess.Popen[str]):
    """A real process that records what it was sent, and how long it had."""

    sent: ClassVar[list[tuple[str | None, float | None]]] = []

    @override
    def communicate(
        self,
        input: str | None = None,
        timeout: float | None = None,
    ) -> tuple[str, str]:
        """Record the input and timeout, then talk to the process."""
        self.sent.append((input, timeout))
        return super().communicate(input, timeout=timeout)


@pytest.mark.parametrize(
    ("argument", "stdin"),
    [
        pytest.param("{prompt}", subprocess.DEVNULL, id="argument"),
        pytest.param("-", subprocess.PIPE, id="stdin"),
    ],
)
def test_run_agent_options(
    monkeypatch: pytest.MonkeyPatch,
    spy: Callable[[Any, str], Spy],
    tmp_path: Path,
    argument: str,
    stdin: int,
) -> None:
    """The agent runs in its own session, logging both streams as UTF-8.

    Its deadline leaves ten minutes beyond the agent's own timeout.
    """
    monkeypatch.setattr(RecordingPopen, "sent", [])
    monkeypatch.setattr(runner.subprocess, "Popen", RecordingPopen)
    popen = spy(runner.subprocess, "Popen")
    opened = spy(Path, "open")
    log = tmp_path / "run.log"
    script = "import sys; print('out', flush=True); print('err', file=sys.stderr)"
    agent = Agent(name="python", command=[sys.executable, "-c", script, argument])
    assert run_agent(agent, tmp_path, "the prompt", log, 1.5) == 0
    assert opened.calls == [((log, "w"), {"encoding": "utf-8"})]
    [(_, options)] = popen.calls
    assert options.pop("stdout").name == str(log)
    assert options.pop("env") == runner.agent_env()
    assert options == {
        "cwd": tmp_path,
        "stdin": stdin,
        "stderr": subprocess.STDOUT,
        "start_new_session": True,
        "encoding": "utf-8",
    }
    sent = "the prompt" if stdin == subprocess.PIPE else None
    assert RecordingPopen.sent == [(sent, 1.5 * 3600 + 600)]
    assert log.read_text(encoding="utf-8") == "out\nerr\n"


def pull_request(number: int) -> PullRequest:
    """An open pull request of octo/project, as gh reports it."""
    return PullRequest.model_validate({
        "number": number,
        "url": f"https://github.com/octo/project/pull/{number}",
        "state": "OPEN",
        "createdAt": STARTED,
    })


def checkout_in(worktree: Path) -> Checkout:
    """A checkout of octo/project whose worktree is the given directory."""
    return Checkout(
        repo="octo/project",
        clone=worktree,
        worktree=worktree,
        branch="chore/update-deps-1",
        log=worktree / "run.log",
        started=STARTED,
    )


@pytest.mark.parametrize(
    ("switch_to", "expected"),
    [
        pytest.param("agent/own-branch", "agent/own-branch", id="agent's branch"),
        pytest.param(None, "chore/update-deps-1", id="detached head"),
    ],
)
def test_current_branch(tmp_path: Path, switch_to: str | None, expected: str) -> None:
    """The worktree's branch, or the run's own one when no branch is checked out."""
    git = ["git", "-C", str(tmp_path), "-c", "user.name=T", "-c", "user.email=t@t"]
    subprocess.run([*git, "init", "--quiet"], check=True)
    subprocess.run([*git, "commit", "--quiet", "--allow-empty", "-m", "c"], check=True)
    target = ["--detach"] if switch_to is None else ["-b", switch_to]
    subprocess.run([*git, "checkout", "--quiet", *target], check=True)
    assert current_branch(checkout_in(tmp_path)) == expected


def test_current_branch_tolerates_git_failing(
    spy: Callable[[Any, str], Spy],
    tmp_path: Path,
) -> None:
    """Outside a Git worktree, the run's own branch is assumed."""
    git = spy(runner, "git")
    assert current_branch(checkout_in(tmp_path)) == "chore/update-deps-1"
    assert git.calls == [((tmp_path, "branch", "--show-current"), {"check": False})]


@pytest.mark.parametrize("works", [True, False])
def test_label_pr(
    monkeypatch: pytest.MonkeyPatch,
    make_repo: Callable[..., Repo],
    capsys: pytest.CaptureFixture[str],
    *,
    works: bool,
) -> None:
    """Labelling reports success, and logs a gh failure instead of raising it."""
    repo = make_repo()
    added: list[tuple[Repo, int, PullRequestLabel]] = []

    def add_label(to: Repo, number: int, label: PullRequestLabel) -> None:
        """Fail like gh does, unless labelling works."""
        added.append((to, number, label))
        if not works:
            raise subprocess.CalledProcessError(1, "gh", stderr="no permission")

    monkeypatch.setattr(runner, "add_label", add_label)
    assert label_pr(repo, pull_request(7), LABEL, "project p") is works
    assert added == [(repo, 7, LABEL)]
    assert ("no permission" in capsys.readouterr().out) is not works


class FakeGitHub:
    """Pull request lookups and labels, answered from a script of results."""

    def __init__(
        self,
        lookups: list[list[PullRequest] | Exception],
        target: int = 1,
    ) -> None:
        """Answer each lookup with the next result, then the last one forever."""
        self.lookups: list[list[PullRequest] | Exception] = lookups
        self.target: int = target
        self.calls: int = 0
        self.labelled: list[int] = []
        self.done: threading.Event = threading.Event()

    def branch_prs(
        self,
        _repo: str,
        _branches: list[str],
    ) -> list[PullRequest]:
        """Return or raise the next scripted result."""
        result = self.lookups[min(self.calls, len(self.lookups) - 1)]
        self.calls += 1
        if isinstance(result, Exception):
            raise result
        return result

    def label_pr(
        self,
        _repo: Repo,
        pr: PullRequest,
        _label: PullRequestLabel,
        _name: str,
    ) -> bool:
        """Record the label and signal once the expected pull requests are labelled."""
        self.labelled.append(pr.number)
        if len(self.labelled) >= self.target:
            self.done.set()
        return True


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> Callable[..., FakeGitHub]:
    """Install a fake GitHub for the watcher, polling every few milliseconds."""

    def install(
        *lookups: list[PullRequest] | Exception,
        target: int = 1,
    ) -> FakeGitHub:
        """Fake the lookups in order."""
        fake = FakeGitHub(list(lookups), target=target)
        monkeypatch.setattr(runner, "LABEL_POLL_SECONDS", 0.005)
        monkeypatch.setattr(runner, "branch_prs", fake.branch_prs)
        monkeypatch.setattr(runner, "label_pr", fake.label_pr)
        monkeypatch.setattr(runner, "current_branch", lambda checkout: checkout.branch)
        return fake

    return install


def test_the_watcher_labels_pull_requests_as_they_appear(
    github: Callable[..., FakeGitHub],
    make_repo: Callable[..., Repo],
    tmp_path: Path,
) -> None:
    """The watcher retries through misses and errors, and labels every new PR once."""
    fake = github(
        [],
        RuntimeError("gh is down"),
        [pull_request(9)],
        [pull_request(9), pull_request(10)],
        target=2,
    )
    with labelling_early(checkout_in(tmp_path), make_repo(), LABEL, "p") as (labelled):
        assert fake.done.wait(5)
    assert labelled == {9, 10}
    assert fake.labelled == [9, 10]
    assert fake.calls >= 4


def test_the_watcher_stops_when_the_agent_exits(
    github: Callable[..., FakeGitHub],
    make_repo: Callable[..., Repo],
    tmp_path: Path,
) -> None:
    """Leaving the block stops and joins the watcher, which labelled nothing."""
    fake = github([])
    with labelling_early(checkout_in(tmp_path), make_repo(), LABEL, "p") as (labelled):
        assert fake.done.wait(0.05) is False
    assert labelled == set()
    assert fake.labelled == []
    assert fake.calls > 0


def test_no_watcher_starts_when_label_is_none(
    github: Callable[..., FakeGitHub],
    make_repo: Callable[..., Repo],
    tmp_path: Path,
) -> None:
    """Without a configured label, the watcher never polls."""
    fake = github([])
    with labelling_early(checkout_in(tmp_path), make_repo(), None, "p") as (labelled):
        assert fake.done.wait(0.02) is False
    assert labelled == set()
    assert fake.calls == 0


class RunCase(NamedTuple):
    """An agent run's outcome, and what process_repo should do about it."""

    prs: list[PullRequest]
    labelled_early: set[int]
    pr_label: PullRequestLabel | None
    labelled_after: list[int]
    summary: str


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(
            RunCase([pull_request(4)], set(), LABEL, [4], "project p: PR #4"),
            id="labelled after the run",
        ),
        pytest.param(
            RunCase([pull_request(4)], {4}, LABEL, [], "project p: PR #4"),
            id="already labelled while the agent ran",
        ),
        pytest.param(
            RunCase(
                [pull_request(4), pull_request(5)],
                {4},
                LABEL,
                [5],
                "project p: PRs #4, #5",
            ),
            id="multiple pull requests, partially labelled early",
        ),
        pytest.param(
            RunCase([pull_request(4)], set(), None, [], "project p: PR #4"),
            id="no label configured",
        ),
        pytest.param(
            RunCase([], set(), LABEL, [], "project p: no PR (exit 0)"),
            id="no pull request",
        ),
    ],
)
def test_process_repo(
    config: Config,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    case: RunCase,
) -> None:
    """A run records its pull requests and labels any the watcher missed."""
    checkout = checkout_in(tmp_path)
    removed: list[Checkout] = []
    labels: list[int] = []
    repo = Repo(owner="octo", name="project", default_branch="main", prompts=("p",))
    prompt = Prompt(name="p", path="prompt.md")
    state = State()
    updated = config.model_copy(update={"label": case.pr_label})

    def record_label(
        to: Repo,
        pr: PullRequest,
        label: PullRequestLabel,
        name: str,
    ) -> bool:
        """Record which pull request was labelled after the run."""
        assert (to, label, name) == (repo, LABEL, "project p")
        labels.append(pr.number)
        return True

    def prepare_checkout(*args: object) -> Checkout:
        """The checkout, prepared for this run."""
        assert args == (repo, prompt, updated, state, tmp_path / "project-p.log")
        return checkout

    def agent_pass(*args: object) -> tuple[int, list[PullRequest], set[int]]:
        """The scripted outcome of the agent's run."""
        assert args == (checkout, repo, prompt, updated, "project p")
        return 0, case.prs, case.labelled_early

    monkeypatch.setattr(runner, "prepare_checkout", prepare_checkout)
    monkeypatch.setattr(runner, "agent_pass", agent_pass)
    monkeypatch.setattr(runner, "remove_checkout", removed.append)
    monkeypatch.setattr(runner, "label_pr", record_label)

    assert process_repo(repo, prompt, updated, state, tmp_path) == case.summary
    assert labels == case.labelled_after
    assert logged(capsys) == (
        [f"project p: open pull request {pr.url}" for pr in case.prs]
        if case.prs
        else ["project p: no pull request was opened; removing the worktree"]
    )
    pending = [entry.pr_number for entry in load_state().pending]
    assert pending == [pr.number for pr in case.prs]
    assert removed == ([] if case.prs else [checkout])


@pytest.mark.parametrize(
    "ignore_term",
    [
        pytest.param(False, id="cooperative"),
        pytest.param(True, id="ignores sigterm"),
    ],
)
def test_run_agent_stops_an_agent_that_outlasts_its_timeout(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    ignore_term: bool,
) -> None:
    """A timed-out agent is stopped even when it ignores graceful termination."""

    class QuickTimeout(subprocess.Popen[str]):
        """Time out after a fraction of a second instead of hours.

        Records the waits after the timeout, bounding the final one so a
        process left running fails the test instead of hanging it.
        """

        waits: ClassVar[list[float | None]] = []

        def __init__(self, args: list[str], **options: Any) -> None:
            """Start the process, which must lead its own process group."""
            assert options["start_new_session"] is True
            super().__init__(args, **options)

        @override
        def wait(self, timeout: float | None = None) -> int:
            """Record the timeout, then wait at most a few seconds."""
            if self.timed_out:
                self.waits.append(timeout)
            return super().wait(5 if timeout is None else timeout)

        timed_out = False

        @override
        def communicate(
            self,
            input: str | None = None,
            timeout: float | None = None,
        ) -> tuple[str, str]:
            """Wait briefly, whatever timeout the caller asked for."""
            del timeout
            deadline = time.monotonic() + 5
            while not (tmp_path / "ready").exists():
                if time.monotonic() > deadline:
                    self.kill()
                    self.__exit__(None, None, None)
                    pytest.fail("agent did not initialise")
                time.sleep(0.01)
            try:
                return super().communicate(input, timeout=0.1)
            finally:
                self.timed_out = True

    monkeypatch.setattr(runner.subprocess, "Popen", QuickTimeout)
    monkeypatch.setattr(QuickTimeout, "waits", [])
    monkeypatch.setattr(runner, "TERMINATE_GRACE_SECONDS", 0.1)
    handler = "signal.SIG_IGN" if ignore_term else "signal.SIG_DFL"
    agent = Agent(
        name="sleepy",
        command=[
            sys.executable,
            "-c",
            (
                "import signal,time; from pathlib import Path; "
                f"signal.signal(signal.SIGTERM, {handler}); "
                "Path('ready').touch(); time.sleep(30)"
            ),
        ],
    )
    started = time.monotonic()
    assert run_agent(agent, tmp_path, "prompt", tmp_path / "run.log", 1) == -1
    assert time.monotonic() - started < 10
    # A grace period for the leader, then a wait for the killed group.
    assert QuickTimeout.waits == [0.1, None]


def test_without_terminal_leaves_out_the_users_shells(commands: FakeCommands) -> None:
    """Only processes without a terminal are kept, as macOS and Linux show them."""
    commands.on("ps", stdout="   11 ??\n  222 ttys003\n 3333 ?\n   44 pts/0\n")
    assert runner.without_terminal([11, 222, 3333, 44]) == [11, 3333]
    assert commands.calls("ps") == [["-o", "pid=,tty=", "-p", "11,222,3333,44"]]


def test_without_terminal_tolerates_ps_failing(
    commands: FakeCommands,
    spy: Callable[[Any, str], Spy],
) -> None:
    """Once every process has gone, ps fails, and there is nothing to stop."""
    commands.on("ps", code=1)
    sh = spy(runner, "sh")
    assert runner.without_terminal([11]) == []
    assert sh.calls == [(("ps", "-o", "pid=,tty=", "-p", "11"), {"check": False})]


@pytest.mark.parametrize(
    ("ignore_term", "sent"),
    [
        pytest.param(False, ["SIGTERM"], id="cooperative"),
        pytest.param(True, ["SIGTERM", "SIGKILL"], id="ignores sigterm"),
    ],
)
def test_stop_leftovers_stops_a_process_in_its_own_session(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    *,
    ignore_term: bool,
    sent: list[str],
) -> None:
    """A server that detached from the agent is stopped, by force if need be."""
    handler = "signal.SIG_IGN" if ignore_term else "signal.SIG_DFL"
    code = (
        f"import signal, time; signal.signal(signal.SIGTERM, {handler});"
        " print('ready', flush=True); time.sleep(30)"
    )
    with subprocess.Popen(
        [sys.executable, "-c", code],
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    ) as server:
        assert server.stdout is not None
        assert server.stdout.readline() == "ready\n"
        waits: list[float] = []

        def sleep(seconds: float) -> None:
            """Wait for the signal that should stop the server to do so."""
            waits.append(seconds)
            if len(waits) == len(sent):
                server.wait(5)

        def processes_in(worktree: Path) -> list[int]:
            """The server, for as long as it runs."""
            assert worktree == tmp_path
            return [server.pid] if server.poll() is None else []

        monkeypatch.setattr(runner, "time", SimpleNamespace(sleep=sleep))
        monkeypatch.setattr(runner, "processes_in", processes_in)
        try:
            runner.stop_leftovers(tmp_path, "project p")
            assert server.poll() == -getattr(signal, sent[-1])
        finally:
            server.kill()
    assert waits == [runner.LEFTOVER_GRACE_SECONDS] * len(sent)
    assert logged(capsys) == [
        f"project p: sending {name} to 1 leftover process(es)" for name in sent
    ]


@pytest.mark.parametrize(
    ("found", "listing", "asked"),
    [
        pytest.param(None, "", [], id="unknown"),
        pytest.param([], "", [], id="none"),
        pytest.param([11], "11 ttys003\n", ["11"], id="the user's shell"),
    ],
)
def test_stop_leftovers_with_nothing_to_stop(
    commands: FakeCommands,
    monkeypatch: pytest.MonkeyPatch,
    *,
    found: list[int] | None,
    listing: str,
    asked: list[str],
) -> None:
    """Nothing is signalled unless a leftover process is sure to be one."""
    commands.on("ps", stdout=listing)
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(runner, "processes_in", lambda _worktree: found)
    monkeypatch.setattr(runner.os, "kill", lambda *args: killed.append(args))
    runner.stop_leftovers(Path("wt"), "project p")
    assert killed == []
    assert [call[-1] for call in commands.calls("ps")] == asked


def test_stop_leftovers_tolerates_a_process_exiting_before_the_signal(
    commands: FakeCommands,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A process that has just gone does not stop the others being signalled."""
    commands.on("ps", stdout="11 ??\n22 ??\n", times=1)
    signalled: list[tuple[int, int]] = []

    def gone(pid: int, stop: int) -> None:
        """Fail as signalling an exited process does."""
        signalled.append((pid, stop))
        raise ProcessLookupError

    monkeypatch.setattr(runner, "processes_in", lambda _worktree: [11, 22])
    monkeypatch.setattr(runner.os, "kill", gone)
    runner.stop_leftovers(tmp_path, "project p")
    assert signalled == [(11, signal.SIGTERM), (22, signal.SIGTERM)]


def test_agent_pass_runs_the_committed_prompt(
    config: Config,
    monkeypatch: pytest.MonkeyPatch,
    spy: Callable[[Any, str], Spy],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The agent gets the prompt file's text, then the run's pull request is found."""
    (tmp_path / "prompt.md").write_text("Update everything.")
    checkout = checkout_in(tmp_path)
    found: list[tuple[str, list[str]]] = []

    def branch_prs(repo: str, branches: list[str]) -> list[PullRequest]:
        """Record the lookup, and find pull request 5."""
        found.append((repo, branches))
        return [pull_request(5)]

    monkeypatch.setattr(runner, "branch_prs", branch_prs)
    monkeypatch.setattr(runner, "current_branch", lambda _checkout: "agent/branch")
    monkeypatch.setattr(
        runner,
        "worktree_branches",
        lambda _checkout: {"agent/branch", "agent/extra"},
    )
    monkeypatch.setattr(
        checkouts,
        "worktree_branches",
        lambda _checkout: {"agent/branch", "agent/extra"},
    )
    watched = spy(runner, "labelling_early")
    stopped = spy(runner, "stop_leftovers")
    read_text = spy(Path, "read_text")
    updated = config.model_copy(
        update={
            "label": LABEL,
            "agent": Agent(
                name="echo",
                command=[
                    sys.executable,
                    "-c",
                    "import sys; print(sys.argv[1])",
                    "{prompt}",
                ],
            ),
        },
    )
    repo = Repo(owner="octo", name="project", default_branch="main")
    prompt = Prompt(name="p", path="prompt.md")
    code, prs, labelled = runner.agent_pass(
        checkout,
        repo,
        prompt,
        updated,
        "project p",
    )
    assert (code, prs, labelled) == (0, [pull_request(5)], set())
    assert read_text.calls == [
        ((tmp_path / "prompt.md",), {"encoding": "utf-8"}),
    ]
    assert checkout.log.read_text() == "Update everything.\n"
    assert checkout.final_branch == "agent/branch"
    assert checkout.extra_branches == ["agent/extra"]
    assert found == [
        ("octo/project", ["agent/branch", "agent/extra", "chore/update-deps-1"]),
    ]
    assert watched.calls == [
        ((checkout, repo, LABEL, "project p"), {}),
    ]
    assert stopped.calls == [((tmp_path, "project p"), {})]
    assert logged(capsys) == [
        f"project p: running agent in {tmp_path} (log: {tmp_path / 'run.log'})",
        "project p: agent exited with code 0",
    ]


def test_run_branches_includes_current_and_worktree_branches(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """run_branches unions recorded, current, and worktree-created branches."""
    checkout = checkout_in(tmp_path)
    monkeypatch.setattr(runner, "current_branch", lambda _c: "agent/current")
    monkeypatch.setattr(runner, "worktree_branches", lambda _c: {"agent/extra"})
    assert runner.run_branches(checkout) == [
        "agent/current",
        "agent/extra",
        "chore/update-deps-1",
    ]


def test_process_repo_retains_the_checkout_when_the_agent_cannot_run(
    config: Config,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An error retains a tracked checkout for recovery, then propagates."""
    checkout = checkout_in(tmp_path)
    removed: list[Checkout] = []

    def agent_pass(*_args: object) -> tuple[int, PullRequest | None, set[int]]:
        """Fail as a missing prompt file would."""
        raise FileNotFoundError("prompt.md")

    monkeypatch.setattr(runner, "prepare_checkout", lambda *_args: checkout)
    monkeypatch.setattr(runner, "agent_pass", agent_pass)
    monkeypatch.setattr(runner, "remove_checkout", removed.append)
    repo = Repo(owner="octo", name="project", default_branch="main", prompts=("p",))
    with pytest.raises(FileNotFoundError):
        process_repo(repo, Prompt(name="p", path="p.md"), config, State(), tmp_path)
    assert removed == []
    assert load_state().recovery == [checkout]
    assert logged(capsys) == [
        f"project p: retaining {tmp_path} for recovery (see `status`)",
    ]


@pytest.mark.parametrize(
    ("prs", "message"),
    [
        pytest.param(
            [],
            "agent exited with code 3; retained {worktree} for recovery",
            id="no pull request",
        ),
        pytest.param(
            [pull_request(4)],
            "agent exited with code 3; tracking"
            " https://github.com/octo/project/pull/4 for cleanup",
            id="pull request",
        ),
        pytest.param(
            [pull_request(4), pull_request(5)],
            "agent exited with code 3; tracking"
            " https://github.com/octo/project/pull/4,"
            " https://github.com/octo/project/pull/5 for cleanup",
            id="multiple pull requests",
        ),
    ],
)
def test_process_repo_reports_a_failed_agent(
    config: Config,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    prs: list[PullRequest],
    message: str,
) -> None:
    """A failed agent's run fails, saying what happened to its work."""
    monkeypatch.setattr(runner, "prepare_checkout", lambda *_: checkout_in(tmp_path))
    monkeypatch.setattr(runner, "agent_pass", lambda *_: (3, prs, set()))
    monkeypatch.setattr(runner, "label_pr", lambda *_: True)
    repo = Repo(owner="octo", name="project", default_branch="main", prompts=("p",))
    with pytest.raises(RuntimeError) as error:
        process_repo(repo, Prompt(name="p", path="p.md"), config, State(), tmp_path)
    assert str(error.value) == message.format(worktree=tmp_path)


def test_run_plan_keeps_going_after_a_repository_fails(
    commands: FakeCommands,
    config: Config,
    monkeypatch: pytest.MonkeyPatch,
    spy: Callable[[Any, str], Spy],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Every planned run is attempted, only successes count as run, then cleanup.

    The run's log folder may exist already, from an earlier run that minute.
    """
    commands.install("caffeinate")
    outcomes: dict[str, Exception | str] = {
        "ok": "ok update-deps: PR #1",
        "skip": SkipRepoError("not a git clone"),
        "boom": subprocess.CalledProcessError(1, "git", stderr="fetch failed"),
        "quiet": subprocess.CalledProcessError(1, "git", stderr=""),
        "bug": KeyError("x"),
    }
    monkeypatch.setattr(
        runner,
        "dt",
        SimpleNamespace(datetime=SimpleNamespace(now=lambda: STARTED)),
    )
    run_dir = runner.LOG_DIR / "2026-11-26-0900-python"
    run_dir.mkdir(parents=True)
    popen = spy(runner.subprocess, "Popen")

    def process_repo(repo: Repo, *_args: object) -> str:
        """Succeed, skip, or fail, by repository name."""
        outcome = outcomes[repo.name]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    cleaned: list[State] = []
    monkeypatch.setattr(runner, "process_repo", process_repo)
    monkeypatch.setattr(runner, "cleanup_finished", cleaned.append)
    prompt = config.prompt("update-deps")
    plan = [
        (Repo(owner="octo", name=name, default_branch="main"), prompt)
        for name in outcomes
    ]

    assert run_plan(config, "python", plan) == [
        "ok update-deps: PR #1",
        "skip update-deps: skipped",
        "boom update-deps: failed",
        "quiet update-deps: failed",
        "bug update-deps: failed",
    ]
    assert list(load_state().last_runs) == ["update-deps octo/ok"]
    assert len(cleaned) == 1
    assert popen.calls == [((["caffeinate", "-i", "-w", str(os.getpid())],), {})]
    assert list(runner.LOG_DIR.iterdir()) == [run_dir]
    assert logged(capsys) == [
        "skip update-deps: skipped: not a git clone",
        "boom update-deps: failed: fetch failed",
        "quiet update-deps: failed: Command 'git' returned non-zero exit status 1.",
        "bug update-deps: failed: 'x'",
    ]


@pytest.fixture
def lock_held() -> Iterator[None]:
    """Hold the run lock from another process, as a running group would."""
    runner.LOCK_FILE.parent.mkdir(parents=True)
    code = (
        "import fcntl, sys, time; f = open(sys.argv[1], 'w');"
        " fcntl.flock(f, fcntl.LOCK_EX); print('held', flush=True); time.sleep(30)"
    )
    with subprocess.Popen(
        [sys.executable, "-c", code, str(runner.LOCK_FILE)],
        stdout=subprocess.PIPE,
        text=True,
    ) as holder:
        assert holder.stdout is not None
        assert holder.stdout.readline() == "held\n"
        yield
        holder.kill()


def test_a_run_holds_the_lock_that_others_wait_for(
    commands: FakeCommands,
    config: Config,
    make_repo: Callable[..., Repo],
    monkeypatch: pytest.MonkeyPatch,
    spy: Callable[[Any, str], Spy],
) -> None:
    """Groups due at the same time run one after another, never together."""
    commands.install("caffeinate")
    locks = spy(runner.filelock, "FileLock")
    code = (
        "import fcntl, sys; f = open(sys.argv[1], 'w');"
        " fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)"
    )
    attempts: list[str] = []

    def process_repo(*_args: object) -> str:
        """Try to take the lock from another process while the agent would run."""
        attempt = subprocess.run(
            [sys.executable, "-c", code, str(runner.LOCK_FILE)],
            capture_output=True,
            text=True,
            check=False,
        )
        attempts.append(attempt.stderr)
        return "done"

    monkeypatch.setattr(runner, "process_repo", process_repo)
    plan = [(make_repo(), config.prompt("update-deps"))]
    assert run_plan(config, "python", plan) == ["done"]
    assert len(attempts) == 1
    assert "BlockingIOError" in attempts[0]
    # Without a timeout, a second run waits for the lock instead of giving up.
    assert locks.calls == [((runner.LOCK_FILE,), {})]


@pytest.mark.parametrize(
    ("fixtures", "cleans"),
    [
        pytest.param([], True, id="no run"),
        pytest.param(["lock_held"], False, id="a run holds the lock"),
    ],
)
def test_cleanup_waits_for_no_run(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    request: pytest.FixtureRequest,
    fixtures: list[str],
    *,
    cleans: bool,
) -> None:
    """Cleanup runs unless a run holds the lock, in which case it skips."""
    for fixture in fixtures:
        request.getfixturevalue(fixture)
    cleaned: list[State] = []
    monkeypatch.setattr(runner, "cleanup_finished", cleaned.append)
    lock = runner.filelock.FileLock

    def file_lock(path: Path, **options: Any) -> filelock.FileLock:
        """The run lock, which cleanup must not wait for."""
        assert options == {"timeout": 0}
        return lock(path, **options)

    monkeypatch.setattr(runner.filelock, "FileLock", file_lock)
    runner.cleanup()
    assert cleaned == ([State()] if cleans else [])
    assert logged(capsys) == (
        [] if cleans else ["a run is in progress; skipping cleanup"]
    )


@pytest.mark.parametrize(
    "exit_code",
    [
        pytest.param(0, id="success"),
        pytest.param(3, id="failure"),
        pytest.param(-1, id="timeout"),
    ],
)
@pytest.mark.parametrize(
    "has_pr",
    [
        pytest.param(False, id="no pr"),
        pytest.param(True, id="pr opened"),
    ],
)
def test_only_successful_agents_complete_the_monthly_cadence(
    config: Config,
    commands: FakeCommands,
    monkeypatch: pytest.MonkeyPatch,
    exit_code: int,
    *,
    has_pr: bool,
) -> None:
    """Failures stay due; PRs remain tracked, and failures without PRs are retained."""
    commands.install("caffeinate")
    updated = config.model_copy(update={"label": None})
    checkout = checkout_in(updated.clone_root)
    prs = [pull_request(4)] if has_pr else []
    removed: list[Checkout] = []
    monkeypatch.setattr(runner, "prepare_checkout", lambda *_args: checkout)

    def agent_pass(*_args: object) -> tuple[int, list[PullRequest], set[int]]:
        """Model the agent switching to a branch of its own."""
        checkout.final_branch = "agent/own-branch"
        return exit_code, prs, set()

    monkeypatch.setattr(runner, "agent_pass", agent_pass)
    monkeypatch.setattr(runner, "remove_checkout", removed.append)
    monkeypatch.setattr(runner, "cleanup_finished", lambda _state: None)
    repo = Repo(owner="octo", name="project", default_branch="main")
    prompt = config.prompt("simplify-codebase")

    [summary] = run_plan(updated, "python", [(repo, prompt)])

    saved = load_state()
    assert saved.is_due(prompt, repo, "monthly") is (exit_code != 0)
    assert ("failed" in summary) is (exit_code != 0)
    assert [entry.pr_number for entry in saved.pending] == ([4] if has_pr else [])
    retained = exit_code != 0 and not has_pr
    assert saved.recovery == ([checkout] if retained else [])
    assert removed == ([checkout] if exit_code == 0 and not has_pr else [])


def test_timeout_tolerates_an_agent_exiting_before_the_signal(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A process that exits at the deadline does not turn a timeout into an error."""

    def gone(_pid: int, _signal: int) -> None:
        """Simulate the process group disappearing before each signal."""
        raise ProcessLookupError

    class Expired(subprocess.Popen[str]):
        """Report a deadline after reaping a short-lived real process."""

        @override
        def communicate(
            self,
            input: str | None = None,
            timeout: float | None = None,
        ) -> tuple[str, str]:
            """Let the process exit, then simulate the timeout race."""
            super().communicate(input, timeout=timeout)
            raise subprocess.TimeoutExpired(self.args, 0)

    monkeypatch.setattr(runner.subprocess, "Popen", Expired)
    monkeypatch.setattr(runner.os, "killpg", gone)
    agent = Agent(name="quick", command=[sys.executable, "-c", "pass"])
    assert run_agent(agent, tmp_path, "prompt", tmp_path / "run.log", 1) == -1


def test_agent_env_preserves_existing_git_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """agent_env appends core.logAllRefUpdates=always after existing entries."""
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "user.name")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "Existing")
    env = runner.agent_env()
    assert env["GIT_CONFIG_COUNT"] == "2"
    assert env["GIT_CONFIG_KEY_0"] == "user.name"
    assert env["GIT_CONFIG_VALUE_0"] == "Existing"
    assert env["GIT_CONFIG_KEY_1"] == "core.logAllRefUpdates"
    assert env["GIT_CONFIG_VALUE_1"] == "always"


def test_run_agent_records_reflog_when_clone_disables_reflogs(
    config: Config,
    make_repo: Callable[..., Repo],
    tmp_path: Path,
) -> None:
    """Agent branch switches are still recorded even when the clone disables reflogs."""
    origin = tmp_path / "remote/octo/project.git"
    clone = config.clone_root / "project"
    git = ["git", "-c", "user.name=T", "-c", "user.email=t@t"]
    subprocess.run(
        [*git, "init", "--quiet", "--bare", "--initial-branch=main", origin],
        check=True,
    )
    subprocess.run([*git, "clone", "--quiet", origin, clone], check=True)
    (clone / "prompt.md").write_text("hi\n")
    subprocess.run([*git, "-C", clone, "add", "prompt.md"], check=True)
    subprocess.run([*git, "-C", clone, "commit", "--quiet", "-m", "init"], check=True)
    subprocess.run([*git, "-C", clone, "push", "--quiet", "origin", "main"], check=True)
    subprocess.run(
        [*git, "-C", clone, "config", "core.logAllRefUpdates", "false"],
        check=True,
    )

    checkout = checkouts.prepare_checkout(
        make_repo(),
        Prompt(name="p", path="prompt.md"),
        config,
        State(),
        tmp_path / "run.log",
    )
    agent = Agent(
        name="git-switcher",
        command=[
            sys.executable,
            "-c",
            (
                "import subprocess; "
                "subprocess.run(['git', 'switch', '-q', '-c', 'fix/one'], check=True); "
                "subprocess.run(['git', 'switch', '-q', '-c', 'fix/two'], check=True)"
            ),
        ],
    )
    assert run_agent(agent, checkout.worktree, "p", checkout.log, 1) == 0
    assert checkouts.worktree_branches(checkout) == {
        checkout.branch,
        "fix/one",
        "fix/two",
    }


@pytest.mark.parametrize(
    ("prs", "summary"),
    [
        pytest.param([], "project p: retained (exit 0)", id="no pr"),
        pytest.param([pull_request(4)], "project p: PR #4", id="with pr"),
    ],
)
def test_process_repo_retains_checkout_when_discovery_is_incomplete(
    config: Config,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    prs: list[PullRequest],
    summary: str,
) -> None:
    """Keep recovery checkouts when missing reflogs leave unrecorded branches."""
    root = config.clone_root
    checkout = checkout_in(root)
    removed: list[Checkout] = []
    updated = config.model_copy(update={"label": None})
    monkeypatch.setattr(runner, "prepare_checkout", lambda *_args: checkout)
    monkeypatch.setattr(runner, "agent_pass", lambda *_args: (0, prs, set()))
    monkeypatch.setattr(runner, "discovery_incomplete", lambda _c: True)
    monkeypatch.setattr(runner, "remove_checkout", removed.append)
    repo = Repo(owner="octo", name="project", default_branch="main", prompts=("p",))
    assert (
        process_repo(repo, Prompt(name="p", path="p.md"), updated, State(), root)
        == summary
    )
    assert removed == []
    saved = load_state()
    assert saved.recovery == [checkout]
    assert [entry.pr_number for entry in saved.pending] == [pr.number for pr in prs]
    assert (
        f"project p: worktree reflog is empty; retaining {root}"
        in capsys.readouterr().out
    )


@pytest.mark.parametrize(
    "bad_count",
    [
        pytest.param("", id="empty"),
        pytest.param("abc", id="non-numeric"),
        pytest.param("-1", id="negative"),
        pytest.param("1.5", id="float"),
        pytest.param("true", id="boolean"),
    ],
)
def test_agent_env_rejects_invalid_git_config_count(
    monkeypatch: pytest.MonkeyPatch,
    bad_count: str,
) -> None:
    """Invalid GIT_CONFIG_COUNT values fail clearly instead of corrupting env."""
    monkeypatch.setenv("GIT_CONFIG_COUNT", bad_count)
    with pytest.raises(
        ValueError,
        match=rf"^invalid GIT_CONFIG_COUNT: {bad_count!r}$",
    ):
        runner.agent_env()
