"""Tests for due-state tracking and the state file."""

import datetime as dt
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import typer
from pydantic import HttpUrl, ValidationError

from llm_dependabot import state as state_module
from llm_dependabot.state import Checkout, Pending, State, load_state, save_state

if TYPE_CHECKING:
    from collections.abc import Callable

    from llm_dependabot.config import Cadence, Config
    from llm_dependabot.github import Repo
    from tests.conftest import Spy

TODAY = dt.date(2026, 11, 26)

pytestmark: pytest.MarkDecorator = pytest.mark.usefixtures("today")


@pytest.fixture
def today(monkeypatch: pytest.MonkeyPatch) -> dt.date:
    """Fix today's date."""
    monkeypatch.setattr(state_module, "local_today", lambda: TODAY)
    return TODAY


@pytest.mark.parametrize(
    ("cadence", "last", "due"),
    [
        pytest.param("weekly", TODAY, True, id="weekly, ran today"),
        pytest.param("monthly", None, True, id="monthly, never ran"),
        pytest.param(
            "monthly",
            dt.date(2026, 11, 2),
            False,
            id="monthly, ran this month",
        ),
        pytest.param(
            "monthly",
            dt.date(2026, 10, 30),
            True,
            id="monthly, ran last month",
        ),
        pytest.param(
            "monthly",
            dt.date(2025, 11, 26),
            True,
            id="monthly, same month last year",
        ),
    ],
)
def test_is_due(
    config: Config,
    make_repo: Callable[..., Repo],
    cadence: Cadence,
    last: dt.date | None,
    *,
    due: bool,
) -> None:
    """Weekly prompts are always due; monthly ones once per calendar month."""
    repo = make_repo()
    runs = {} if last is None else {f"simplify-codebase {repo.full_name}": last}
    state = State(last_runs=runs)
    assert state.is_due(config.prompt("simplify-codebase"), repo, cadence) is due


def test_record_run_saves_the_date(
    config: Config,
    make_repo: Callable[..., Repo],
) -> None:
    """Recording a run saves today's date to the state file."""
    state = State()
    state.record_run(config.prompt("simplify-codebase"), make_repo())
    assert load_state().last_runs == {"simplify-codebase octo/project": TODAY}


def test_a_missing_state_file_is_an_empty_state() -> None:
    """Without a state file, the state is empty."""
    assert load_state() == State()


def test_state_survives_a_round_trip(spy: Callable[[Any, str], Spy]) -> None:
    """Saving and loading returns the same state, atomically."""
    write_text = spy(Path, "write_text")
    read_text = spy(Path, "read_text")
    state = State(managed_clones=[], last_runs={"update-deps octo/a": TODAY})
    save_state(state)
    assert load_state() == state
    [((written, _), write_kwargs)] = write_text.calls
    assert written == state_module.STATE_FILE.with_suffix(".tmp")
    assert write_kwargs == {"encoding": "utf-8"}
    assert read_text.calls == [((state_module.STATE_FILE,), {"encoding": "utf-8"})]
    assert not written.exists()


def test_the_state_file_is_indented() -> None:
    """The state file is indented, so people can read it."""
    save_state(State())
    assert state_module.STATE_FILE.read_text().startswith('{\n  "pending": [],\n')


def test_existing_state_without_recovery_still_loads() -> None:
    """State files from earlier versions gain an empty recovery list."""
    state_module.STATE_FILE.parent.mkdir(parents=True)
    state_module.STATE_FILE.write_text(
        '{"pending": [], "managed_clones": [], "last_runs": {}}',
    )
    assert load_state() == State()


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        pytest.param({"repo": ""}, "at least 1", id="empty repo"),
        pytest.param({"repo": "   "}, "at least 1", id="whitespace repo"),
        pytest.param({"branch": ""}, "at least 1", id="empty branch"),
        pytest.param({"branch": "   "}, "at least 1", id="whitespace branch"),
        pytest.param({"pr_number": 0}, "greater than 0", id="zero pr_number"),
        pytest.param({"pr_number": -1}, "greater than 0", id="negative pr_number"),
    ],
)
def test_pending_rejects_invalid_fields(
    tmp_path: Path,
    overrides: dict[str, Any],
    match: str,
) -> None:
    """Checkout and Pending enforce non-empty strings and positive PR numbers."""
    base: dict[str, Any] = {
        "repo": "octo/project",
        "clone": tmp_path / "clone",
        "worktree": tmp_path / "wt",
        "branch": "chore/update-deps",
        "log": tmp_path / "run.log",
        "started": dt.datetime(2026, 11, 26, tzinfo=dt.UTC),
        "pr_number": 1,
        "pr_url": HttpUrl("https://github.com/octo/project/pull/1"),
    }
    with pytest.raises(ValidationError, match=match):
        Pending(**{**base, **overrides})


def test_pending_rejects_invalid_pr_url(tmp_path: Path) -> None:
    """Pending rejects invalid PR URLs when validating JSON."""
    payload = {
        "repo": "a",
        "clone": str(tmp_path / "clone"),
        "worktree": str(tmp_path / "wt"),
        "branch": "b",
        "log": str(tmp_path / "run.log"),
        "started": dt.datetime(2026, 11, 26, tzinfo=dt.UTC).isoformat(),
        "pr_number": 1,
        "pr_url": "not-a-url",
    }
    with pytest.raises(ValidationError, match="valid URL"):
        State.model_validate({"pending": [payload]})


@pytest.mark.parametrize("bad_key", ["", "   "])
def test_state_rejects_blank_last_runs_keys(bad_key: str) -> None:
    """State.last_runs rejects empty or whitespace-only keys."""
    with pytest.raises(ValidationError, match="at least 1"):
        State(last_runs={bad_key: TODAY})


def test_checkout_accepts_single_character_identifiers(tmp_path: Path) -> None:
    """Single-character repo and branch names satisfy min_length=1."""
    checkout = Checkout(
        repo="a",
        clone=tmp_path / "clone",
        worktree=tmp_path / "wt",
        branch="b",
        log=tmp_path / "run.log",
        started=dt.datetime(2026, 11, 26, tzinfo=dt.UTC),
    )
    assert checkout.repo == "a"
    assert checkout.branch == "b"


@pytest.mark.parametrize(
    "content",
    [
        pytest.param("{not json", id="invalid json"),
        pytest.param('{"pending": "secret-bad-input"}', id="wrong type"),
    ],
)
def test_load_state_reports_corrupt_json(
    content: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Corrupt state.json fails cleanly without leaking raw input."""
    state_module.STATE_FILE.parent.mkdir(parents=True)
    state_module.STATE_FILE.write_text(content, encoding="utf-8")
    with pytest.raises(typer.Exit):
        load_state()
    err = capsys.readouterr().err
    prefix = f"invalid state in {state_module.STATE_FILE}: validation error: "
    assert err.startswith(prefix)
    details = json.loads(err.removeprefix(prefix))
    assert isinstance(details, list)
    assert details
    assert all("type" in item and "loc" in item and "msg" in item for item in details)
    assert "secret-bad-input" not in err
    assert '"input"' not in err
    assert '"url"' not in err
    assert '"ctx"' not in err


def test_load_state_reports_unreadable_file(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Unreadable state.json fails with a clear error."""
    state_module.STATE_FILE.mkdir(parents=True)
    with pytest.raises(typer.Exit):
        load_state()
    assert f"cannot read {state_module.STATE_FILE}: " in capsys.readouterr().err


def test_load_state_reports_invalid_utf8(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Non-UTF-8 bytes in state.json fail with a clear error."""
    state_module.STATE_FILE.parent.mkdir(parents=True)
    state_module.STATE_FILE.write_bytes(b"\xff")
    with pytest.raises(typer.Exit):
        load_state()
    assert f"cannot read {state_module.STATE_FILE}: " in capsys.readouterr().err
