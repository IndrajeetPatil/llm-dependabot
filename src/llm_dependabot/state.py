"""What runs left behind: pull requests, recovery checkouts, clones, and dates."""

import datetime as dt
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import Field, HttpUrl, PositiveInt, ValidationError

from llm_dependabot.config import WEEKLY, NonEmptyStr, Strict, format_validation_error
from llm_dependabot.paths import STATE_DIR, STATE_FILE
from llm_dependabot.shell import fail, local_today

if TYPE_CHECKING:
    from llm_dependabot.config import Cadence, Prompt
    from llm_dependabot.github import PullRequest, Repo


class Checkout(Strict):
    """A worktree on a fresh branch, created for one agent run."""

    repo: NonEmptyStr
    clone: Path
    worktree: Path
    branch: NonEmptyStr
    final_branch: str | None = None
    extra_branches: list[str] = Field(default_factory=list)
    baseline_branches: list[str] = Field(default_factory=list)
    log: Path
    started: dt.datetime

    @property
    def recorded_branches(self) -> list[str]:
        """Every branch created for or during this run."""
        branches = {self.branch, *self.extra_branches}
        if self.final_branch is not None:
            branches.add(self.final_branch)
        return sorted(branches)

    def pending(self, prs: list[PullRequest]) -> list[Pending]:
        """An entry tracking this checkout for each of its pull requests."""
        return [
            Pending(**self.model_dump(), pr_number=pr.number, pr_url=pr.url)
            for pr in prs
        ]


class Pending(Checkout):
    """A checkout whose pull request is still open."""

    pr_number: PositiveInt
    pr_url: HttpUrl


class State(Strict):
    """Everything runs leave behind, kept in state.json."""

    pending: list[Pending] = Field(default_factory=list)
    # Interrupted or failed runs whose work needs manual recovery.
    recovery: list[Checkout] = Field(default_factory=list)
    managed_clones: list[Path] = Field(default_factory=list)
    # When each prompt last ran in each repository, keyed "prompt owner/repo".
    last_runs: dict[NonEmptyStr, dt.date] = Field(default_factory=dict)

    def is_due(self, prompt: Prompt, repo: Repo, cadence: Cadence) -> bool:
        """Whether a scheduled run should run the prompt in the repository.

        Weekly prompts run at every scheduled run. Monthly ones run at the
        first scheduled run of each calendar month, or the next one if that
        was missed or failed.
        """
        if cadence == WEEKLY:
            return True
        last = self.last_runs.get(f"{prompt.name} {repo.full_name}")
        today = local_today()
        return last is None or (last.year, last.month) != (today.year, today.month)

    def record_run(self, prompt: Prompt, repo: Repo) -> None:
        """Record that the prompt ran in the repository today."""
        self.last_runs[f"{prompt.name} {repo.full_name}"] = local_today()
        save_state(self)


def load_state() -> State:
    """The saved state, or an empty one before the first run."""
    if not STATE_FILE.exists():
        return State()
    try:
        return State.model_validate_json(STATE_FILE.read_text(encoding="utf-8"))
    except ValidationError as exc:
        fail(f"invalid state in {STATE_FILE}: {format_validation_error(exc)}")
    except (OSError, UnicodeDecodeError) as exc:
        fail(f"cannot read {STATE_FILE}: {exc}")


def save_state(state: State) -> None:
    """Write the state atomically."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(state.model_dump_json(indent=2) + "\n", encoding="utf-8")
    tmp.replace(STATE_FILE)
