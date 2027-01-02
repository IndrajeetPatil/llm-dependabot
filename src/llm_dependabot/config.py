"""The settings in config.yaml and the private repository list in private.yaml."""

import datetime as dt
import json
from pathlib import Path
from typing import Annotated, Final, Literal, Protocol, cast, get_args

import yaml
from pydantic import (
    AfterValidator,
    BaseModel,
    Field,
    PositiveFloat,
    StringConstraints,
    ValidationError,
    model_validator,
)

from llm_dependabot.paths import CONFIG_FILE, NAME, PRIVATE_FILE
from llm_dependabot.shell import fail, local_today

type Weekday = Literal[
    "Sunday",
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
]
WEEKDAYS: tuple[str, ...] = cast(
    "tuple[str, ...]",
    get_args(Weekday.__value__),
)  # launchd: Sunday is 0
WEEKEND = frozenset({"Saturday", "Sunday"})

type Cadence = Literal["weekly", "monthly"]
WEEKLY: Final = "weekly"

PROMPT = "{prompt}"
TIMEOUT_HOURS = "{timeout_hours}"


type NonEmptyStr = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1),
]
type GitHubLogin = Annotated[
    str,
    Field(pattern=r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$"),
]


class Strict(BaseModel, strict=True, extra="forbid"):
    """A model that rejects unknown keys and never coerces between types."""


class Prompt(Strict, frozen=True):
    """A prompt that repositories opt into by committing it at `path`."""

    name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    path: NonEmptyStr
    cadence: Cadence = WEEKLY


class Group(Strict, frozen=True):
    """Repositories of some primary languages, run weekly at one time."""

    name: NonEmptyStr
    languages: list[NonEmptyStr] = Field(min_length=1)
    weekday: Weekday
    time: dt.time
    # Per-prompt cadence overrides for this group, by prompt name.
    cadence: dict[str, Cadence] = {}

    def cadence_for(self, prompt: Prompt) -> Cadence:
        """How often the prompt runs in this group, after any override."""
        return self.cadence.get(prompt.name, prompt.cadence)


class Agent(Strict, frozen=True):
    """The coding agent that runs each prompt, and how to call it."""

    name: NonEmptyStr
    command: list[NonEmptyStr] = Field(min_length=1)
    check: list[NonEmptyStr] | None = Field(default=None, min_length=1)

    def argv(self, prompt: str, timeout_hours: float) -> tuple[list[str], bool]:
        """Return the command line, and whether the prompt goes to stdin.

        An argument that is exactly {prompt} becomes the prompt's text; without
        one, the prompt is written to the agent's standard input instead.
        """
        argv = [
            prompt
            if arg == PROMPT
            else arg.replace(TIMEOUT_HOURS, f"{timeout_hours:g}")
            for arg in self.command
        ]
        return argv, PROMPT not in self.command


class PullRequestLabel(Strict, frozen=True):
    """The label added to every pull request a run opens."""

    name: NonEmptyStr
    color: str = Field(pattern=r"^[0-9a-fA-F]{6}$")
    description: str = ""


class NamedItem(Protocol):
    """An item identified by a name."""

    @property
    def name(self) -> str:
        """The item's name."""


def find_named[T: NamedItem](kind: str, items: list[T], name: str) -> T:
    """The item with this name, or fail listing the configured ones."""
    by_name = {item.name: item for item in items}
    if name not in by_name:
        fail(f"unknown {kind} {name!r}; choose from {list(by_name)}")
    return by_name[name]


class Config(Strict, frozen=True):
    """The validated contents of config.yaml, plus the private repositories."""

    owner: GitHubLogin
    # A reverse-DNS prefix you own, such as com.example; see bundle_id.
    bundle_id_prefix: str = Field(pattern=r"^[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*$")
    prompts: list[Prompt] = Field(min_length=1)
    clone_root: Annotated[Path, AfterValidator(Path.expanduser)]
    agent: Agent
    agent_timeout_hours: PositiveFloat
    cleanup_interval_hours: PositiveFloat
    skip_weekends: bool = True
    label: PullRequestLabel | None = None
    groups: list[Group] = Field(min_length=1)
    # Filled in from private.yaml, never from config.yaml.
    private_repos: frozenset[str] = frozenset()

    @property
    def bundle_id(self) -> str:
        """The app's bundle identifier, which also prefixes the launchd labels."""
        return f"{self.bundle_id_prefix}.{NAME}"

    def launchd_label(self, job: str) -> str:
        """The launchd label of a job, such as a group's run or the cleanup."""
        return f"{self.bundle_id}.{job}"

    @model_validator(mode="after")
    def _consistent(self) -> Config:
        for kind, names in (
            ("group", [g.name for g in self.groups]),
            ("prompt", [p.name for p in self.prompts]),
        ):
            if len(names) != len(set(names)):
                msg = f"{kind} names must be unique"
                raise ValueError(msg)
        known = {p.name for p in self.prompts}
        for group in self.groups:
            if unknown := set(group.cadence) - known:
                msg = (
                    f"group {group.name!r} sets a cadence for unknown prompts"
                    f" {sorted(unknown)}"
                )
                raise ValueError(msg)
            if self.skip_weekends and group.weekday in WEEKEND:
                msg = (
                    f"group {group.name!r} is scheduled on a {group.weekday},"
                    " but skip_weekends is on"
                )
                raise ValueError(msg)
        return self

    def prompt(self, name: str) -> Prompt:
        """The prompt with this name, or fail listing the configured ones."""
        return find_named("prompt", self.prompts, name)

    def group(self, name: str) -> Group:
        """The group with this name, or fail listing the configured ones."""
        return find_named("group", self.groups, name)


class PrivateRepos(Strict, frozen=True):
    """The contents of private.yaml: names of private repositories to include."""

    repos: list[NonEmptyStr] = []


def format_validation_error(exc: ValidationError) -> str:
    """Format validation errors without raw input values, context, or doc URLs."""
    errors = exc.errors(
        include_url=False,
        include_input=False,
        include_context=False,
    )
    return f"validation error: {json.dumps(errors)}"


def yaml_to_json(path: Path) -> str:
    """Re-encode a YAML file as JSON, for strict validation in JSON mode.

    JSON mode accepts the strings YAML holds for times and paths, while still
    rejecting values YAML parsed as another type, such as an unquoted 9:00
    (the integer 540).
    """
    return json.dumps(yaml.safe_load(path.read_text(encoding="utf-8")) or {})


def load_config() -> Config:
    """Read config.yaml plus the private repository list from private.yaml."""
    try:
        config = Config.model_validate_json(yaml_to_json(CONFIG_FILE))
        repos: list[NonEmptyStr] = []
        if PRIVATE_FILE.exists():
            repos = PrivateRepos.model_validate_json(
                yaml_to_json(PRIVATE_FILE),
            ).repos
    except ValidationError as exc:
        fail(f"invalid configuration: {format_validation_error(exc)}")
    except (yaml.YAMLError, TypeError) as exc:
        fail(f"invalid configuration: {exc}")
    return config.model_copy(update={"private_repos": frozenset(repos)})


def is_weekend(config: Config) -> bool:
    """Whether scheduled jobs should do nothing today."""
    return config.skip_weekends and f"{local_today():%A}" in WEEKEND
