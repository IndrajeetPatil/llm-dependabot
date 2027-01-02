"""Tests for config.yaml validation and loading."""

import datetime as dt
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pytest
import typer
import yaml
from pydantic import ValidationError

from llm_dependabot import config as config_module
from llm_dependabot.config import Agent, Config, PrivateRepos, is_weekend, load_config
from llm_dependabot.paths import ROOT

if TYPE_CHECKING:
    from collections.abc import Callable

    from tests.conftest import Spy

# YAML reads an unquoted 9:00 as the sexagesimal integer 540.
UNQUOTED_TIME: int = cast("int", yaml.safe_load("time: 9:00")["time"])


def validate(raw: dict[str, Any]) -> Config:
    """Validate a raw config as load_config does."""
    return Config.model_validate_json(json.dumps(raw))


def set_at(raw: dict[str, Any], path: tuple[str | int, ...], value: object) -> None:
    """Set the value at a path of keys and list indices in the raw config."""
    *parents, last = path
    node: Any = raw
    for key in parents:
        node = node[key]
    node[last] = value


def test_the_committed_config_is_valid() -> None:
    """The repository's own config.yaml validates."""
    config = Config.model_validate_json(
        config_module.yaml_to_json(ROOT / "config.yaml"),
    )
    assert config.groups
    assert config.bundle_id.endswith(".llm-dependabot")


def test_the_bundle_id_names_the_app_and_its_agents(config: Config) -> None:
    """The prefix plus the tool's name identifies the app and prefixes labels."""
    assert config.bundle_id == "com.example.llm-dependabot"
    assert config.launchd_label("python") == "com.example.llm-dependabot.python"


def test_values_are_parsed(config: Config) -> None:
    """Times, defaults, and cadences are parsed."""
    assert config.groups[1].time == dt.time(9, 30)
    assert config.prompts[0].cadence == "weekly"
    assert config.skip_weekends


@pytest.mark.parametrize(
    ("path", "value", "match"),
    [
        pytest.param(("ownr",), "typo", "ownr", id="unknown key"),
        pytest.param(("groups", 0, "time"), UNQUOTED_TIME, "time", id="unquoted time"),
        pytest.param(("groups", 1, "name"), "python", "unique", id="duplicate group"),
        pytest.param(
            ("prompts", 1, "name"),
            "update-deps",
            "unique",
            id="duplicate prompt",
        ),
        pytest.param(("prompts", 0, "name"), "-x", "pattern", id="bad prompt name"),
        pytest.param(("label", "color"), "red", "pattern", id="bad label colour"),
        pytest.param(
            ("bundle_id_prefix",),
            "com example",
            "pattern",
            id="bad bundle prefix",
        ),
        pytest.param(("agent", "command"), [], "at least 1", id="empty command"),
        pytest.param(("agent_timeout_hours",), 0, "greater than 0", id="zero timeout"),
        pytest.param(
            ("groups", 0, "cadence"),
            {"no-such-prompt": "monthly"},
            "unknown prompts",
            id="override for an unknown prompt",
        ),
        pytest.param(
            ("groups", 0, "weekday"),
            "Saturday",
            "skip_weekends",
            id="weekend group",
        ),
        pytest.param(("owner",), "", "pattern", id="empty owner"),
        pytest.param(("owner",), "-octo", "pattern", id="leading-hyphen owner"),
        pytest.param(("owner",), "octo-", "pattern", id="trailing-hyphen owner"),
        pytest.param(("owner",), "bad owner", "pattern", id="space in owner"),
        pytest.param(("prompts", 0, "path"), "", "at least 1", id="empty prompt path"),
        pytest.param(
            ("prompts", 0, "path"),
            "   ",
            "at least 1",
            id="whitespace prompt path",
        ),
        pytest.param(("groups",), [], "at least 1", id="no groups"),
        pytest.param(("groups", 0, "name"), "", "at least 1", id="empty group name"),
        pytest.param(
            ("groups", 0, "name"),
            "   ",
            "at least 1",
            id="whitespace group name",
        ),
        pytest.param(
            ("groups", 0, "languages"),
            [],
            "at least 1",
            id="empty group languages",
        ),
        pytest.param(
            ("groups", 0, "languages"),
            [""],
            "at least 1",
            id="empty language item",
        ),
        pytest.param(
            ("groups", 0, "languages"),
            ["   "],
            "at least 1",
            id="whitespace language item",
        ),
        pytest.param(("agent", "name"), "", "at least 1", id="empty agent name"),
        pytest.param(
            ("agent", "name"),
            "   ",
            "at least 1",
            id="whitespace agent name",
        ),
        pytest.param(
            ("agent", "command"),
            [""],
            "at least 1",
            id="empty command item",
        ),
        pytest.param(
            ("agent", "command"),
            ["   "],
            "at least 1",
            id="whitespace command item",
        ),
        pytest.param(("agent", "check"), [], "at least 1", id="empty check"),
        pytest.param(("agent", "check"), [""], "at least 1", id="empty check item"),
        pytest.param(
            ("agent", "check"),
            ["   "],
            "at least 1",
            id="whitespace check item",
        ),
        pytest.param(("label", "name"), "", "at least 1", id="empty label name"),
        pytest.param(
            ("label", "name"),
            "   ",
            "at least 1",
            id="whitespace label name",
        ),
    ],
)
def test_invalid_configuration_is_rejected(
    raw_config: dict[str, Any],
    path: tuple[str | int, ...],
    value: object,
    match: str,
) -> None:
    """Each kind of mistake fails validation with a message naming it."""
    set_at(raw_config, path, value)
    with pytest.raises(ValidationError, match=match):
        validate(raw_config)


@pytest.mark.parametrize(
    ("changes", "attribute", "expected"),
    [
        pytest.param(
            {("clone_root",): "~/clones"},
            "clone_root",
            Path.home() / "clones",
            id="clone root under home",
        ),
        pytest.param(
            {("groups", 0, "weekday"): "Saturday", ("skip_weekends",): False},
            "skip_weekends",
            False,
            id="weekend group without skip_weekends",
        ),
        pytest.param({("owner",): "a"}, "owner", "a", id="single-character owner"),
        pytest.param(
            {("agent", "check"): ["a"]},
            "agent",
            Agent(
                name="Test agent",
                command=["agent", "--hours", "{timeout_hours}h", "-p", "{prompt}"],
                check=["a"],
            ),
            id="single-item single-character check",
        ),
    ],
)
def test_valid_variations_are_accepted(
    raw_config: dict[str, Any],
    changes: dict[tuple[str | int, ...], object],
    attribute: str,
    expected: object,
) -> None:
    """Variations on the valid config load, with values normalised."""
    for path, value in changes.items():
        set_at(raw_config, path, value)
    assert getattr(validate(raw_config), attribute) == expected


@pytest.mark.parametrize(
    ("group", "cadence"),
    [("python", "weekly"), ("rest", "monthly")],
)
def test_a_group_overrides_a_prompt_cadence(
    config: Config,
    group: str,
    cadence: str,
) -> None:
    """A group's cadence override replaces the prompt's own."""
    assert config.group(group).cadence_for(config.prompt("update-deps")) == cadence


@pytest.mark.parametrize(
    ("method", "choices"),
    [
        pytest.param("group", "['python', 'rest']", id="group"),
        pytest.param("prompt", "['update-deps', 'simplify-codebase']", id="prompt"),
    ],
)
def test_an_unknown_name_fails(
    config: Config,
    method: str,
    choices: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Looking up an unknown group or prompt fails, listing the known ones."""
    with pytest.raises(typer.Exit):
        getattr(config, method)("missing")
    assert capsys.readouterr().err == (
        f"unknown {method} 'missing'; choose from {choices}\n"
    )


@pytest.mark.parametrize(
    ("command", "hours", "argv", "via_stdin"),
    [
        pytest.param(
            ["agent", "--hours", "{timeout_hours}h", "{prompt}"],
            1.5,
            ["agent", "--hours", "1.5h", "Do it {timeout_hours}"],
            False,
            id="placeholders filled",
        ),
        pytest.param(["agent", "-"], 4, ["agent", "-"], True, id="prompt on stdin"),
    ],
)
def test_agent_argv(
    command: list[str],
    hours: float,
    argv: list[str],
    *,
    via_stdin: bool,
) -> None:
    """The prompt fills its placeholder argument, or goes to stdin without one."""
    agent = Agent(name="a", command=command)
    assert agent.argv("Do it {timeout_hours}", hours) == (argv, via_stdin)


@pytest.mark.parametrize(
    ("today", "skip", "expected"),
    [
        pytest.param(dt.date(2026, 11, 28), True, True, id="Saturday"),
        pytest.param(dt.date(2026, 11, 28), False, False, id="Saturday, not skipped"),
        pytest.param(dt.date(2026, 11, 26), True, False, id="Thursday"),
    ],
)
def test_is_weekend(
    config: Config,
    monkeypatch: pytest.MonkeyPatch,
    today: dt.date,
    *,
    skip: bool,
    expected: bool,
) -> None:
    """Weekends count only when skip_weekends is on."""
    monkeypatch.setattr(config_module, "local_today", lambda: today)
    assert is_weekend(config.model_copy(update={"skip_weekends": skip})) is expected


@pytest.fixture
def config_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """Point load_config at a config.yaml and private.yaml in a temporary directory."""
    config_file = tmp_path / "config.yaml"
    private_file = tmp_path / "private.yaml"
    monkeypatch.setattr(config_module, "CONFIG_FILE", config_file)
    monkeypatch.setattr(config_module, "PRIVATE_FILE", private_file)
    return config_file, private_file


@pytest.mark.parametrize(
    ("private", "expected"),
    [
        pytest.param(None, frozenset(), id="no private.yaml"),
        pytest.param("repos: [secret]\n", frozenset({"secret"}), id="one repository"),
        pytest.param("{}\n", frozenset(), id="empty private.yaml"),
    ],
)
def test_load_config_adds_the_private_repositories(
    config_files: tuple[Path, Path],
    raw_config: dict[str, Any],
    private: str | None,
    expected: frozenset[str],
) -> None:
    """load_config reads the private repositories from private.yaml."""
    config_file, private_file = config_files
    config_file.write_text(yaml.safe_dump(raw_config))
    if private is not None:
        private_file.write_text(private)
    assert load_config().private_repos == expected


@pytest.mark.parametrize(
    ("config_text", "private"),
    [
        pytest.param("owner: octo\n", None, id="incomplete config.yaml"),
        pytest.param(None, "repos: secret\n", id="private repos not a list"),
    ],
)
def test_load_config_reports_invalid_configuration(
    config_files: tuple[Path, Path],
    raw_config: dict[str, Any],
    config_text: str | None,
    private: str | None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """load_config fails on an invalid config.yaml or private.yaml."""
    config_file, private_file = config_files
    config_file.write_text(config_text or yaml.safe_dump(raw_config))
    if private is not None:
        private_file.write_text(private)
    with pytest.raises(typer.Exit):
        load_config()
    err = capsys.readouterr().err
    assert err.startswith("invalid configuration: ")
    assert "validation error" in err


def test_yaml_is_read_as_utf8(
    config_files: tuple[Path, Path],
    raw_config: dict[str, Any],
    spy: Callable[[Any, str], Spy],
) -> None:
    """config.yaml is read as UTF-8 whatever the locale."""
    config_file, _ = config_files
    config_file.write_text(yaml.safe_dump(raw_config), encoding="utf-8")
    read_text = spy(Path, "read_text")
    load_config()
    assert read_text.calls == [((config_file,), {"encoding": "utf-8"})]


def test_config_and_private_repos_are_frozen(config: Config) -> None:
    """Config and PrivateRepos reject attribute reassignment."""
    with pytest.raises(ValidationError, match="frozen"):
        config.owner = "other"  # ty: ignore[invalid-assignment] (testing runtime immutability)
    private = PrivateRepos(repos=["a"])
    with pytest.raises(ValidationError, match="frozen"):
        private.repos = []  # ty: ignore[invalid-assignment] (testing runtime immutability)


@pytest.mark.parametrize(
    "bad_repos",
    [
        pytest.param([""], id="empty repo"),
        pytest.param(["   "], id="whitespace repo"),
    ],
)
def test_private_repos_rejects_blank_names(bad_repos: list[str]) -> None:
    """private.yaml rejects empty or whitespace-only repository names."""
    with pytest.raises(ValidationError, match="at least 1"):
        PrivateRepos.model_validate_json(json.dumps({"repos": bad_repos}))


def test_validation_error_formatting_omits_input_context_and_url(
    config_files: tuple[Path, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Validation error output hides raw input values, context, and doc URLs."""
    config_file, _ = config_files
    config_file.write_text("owner: secret-bad owner\n", encoding="utf-8")
    with pytest.raises(typer.Exit):
        load_config()
    err = capsys.readouterr().err
    prefix = "invalid configuration: validation error: "
    assert err.startswith(prefix)
    details = json.loads(err.removeprefix(prefix))
    assert isinstance(details, list)
    assert details
    assert all("type" in item and "loc" in item and "msg" in item for item in details)
    assert "secret-bad owner" not in err
    assert "errors.pydantic.dev" not in err
    assert '"input"' not in err
    assert '"url"' not in err
    assert '"ctx"' not in err


@pytest.mark.parametrize(
    "yaml_text",
    [
        pytest.param("owner: [unclosed\n", id="syntax error"),
        pytest.param("owner: 2026-01-01\n", id="non-json-serialisable date"),
    ],
)
def test_load_config_reports_yaml_and_type_errors(
    config_files: tuple[Path, Path],
    yaml_text: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Malformed or non-JSON-serialisable YAML fails with a configuration error."""
    config_file, _ = config_files
    config_file.write_text(yaml_text, encoding="utf-8")
    with pytest.raises(typer.Exit):
        load_config()
    assert capsys.readouterr().err.startswith("invalid configuration: ")
