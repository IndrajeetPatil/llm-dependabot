"""Fixtures shared by every test: an isolated home, a valid config, fake commands."""

import functools
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

import llm_dependabot.cli  # ruff: ignore[unused-import] (imports every module, so home can patch them)
from llm_dependabot import checkouts
from llm_dependabot.config import Config
from llm_dependabot.github import Repo

if TYPE_CHECKING:
    from collections.abc import Callable


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    """Give each parallel mutmut worker its own basetemp to avoid cleanup races."""
    if os.environ.get("MUTANT_UNDER_TEST", "") and config.option.basetemp is None:
        basetemp = Path(tempfile.gettempdir()) / f"pytest-mutmut-{os.getpid()}"
        config.option.basetemp = basetemp
        config.add_cleanup(
            functools.partial(shutil.rmtree, basetemp, ignore_errors=True),
        )


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point every per-user location at a temporary directory.

    pyproject.toml lists this fixture in usefixtures, so every test uses it and
    none can touch the real home directory.

    The checkout (ROOT) moves too, so nothing inspects the real repository.

    Modules import the constants from llm_dependabot.paths by name, so each
    module's own copy is patched.
    """
    home = tmp_path / "home"
    state_dir = home / "Library/Application Support/llm-dependabot"
    app_bundle = state_dir / "LLM Dependabot.app"
    locations = {
        "LAUNCH_AGENTS": home / "Library/LaunchAgents",
        "LOG_DIR": home / "Library/Logs/llm-dependabot",
        "STATE_DIR": state_dir,
        "STATE_FILE": state_dir / "state.json",
        "LOCK_FILE": state_dir / "lock",
        "WORKTREE_ROOT": home / "Library/Caches/llm-dependabot/worktrees",
        "APP_BUNDLE": app_bundle,
        "LAUNCHER": app_bundle / "Contents/MacOS/llm-dependabot",
        "DASHBOARD_FILE": tmp_path / "dashboard.html",
        "ROOT": tmp_path / "checkout",
        "CONFIG_FILE": tmp_path / "config.yaml",
        "PRIVATE_FILE": tmp_path / "private.yaml",
    }
    for name, module in list(sys.modules.items()):
        if name == "llm_dependabot" or name.startswith("llm_dependabot."):
            for attribute, value in locations.items():
                if hasattr(module, attribute):
                    monkeypatch.setattr(module, attribute, value)
    # Scheduled agent runs inject GIT_CONFIG_* to force reflogs on; strip them
    # so tests that disable reflogs are not overridden by the outer run.
    for key in list(os.environ):
        if key.startswith("GIT_CONFIG_"):
            monkeypatch.delenv(key, raising=False)
    return home


@pytest.fixture
def no_recovered_prs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Find no pull requests for any recovery checkout, without calling GitHub.

    pyproject.toml lists this fixture in usefixtures; tests of the lookup
    patch checkouts.branch_prs themselves.
    """
    monkeypatch.setattr(
        checkouts,
        "branch_prs",
        lambda _repo, _branches: [],
    )


@pytest.fixture
def raw_config(tmp_path: Path) -> dict[str, Any]:
    """A valid config.yaml, as the dictionary YAML would load it."""
    return {
        "owner": "octo",
        "bundle_id_prefix": "com.example",
        "prompts": [
            {"name": "update-deps", "path": ".github/prompts/update-deps.md"},
            {
                "name": "simplify-codebase",
                "path": ".github/prompts/simplify-codebase.md",
                "cadence": "monthly",
            },
        ],
        "clone_root": str(tmp_path / "clones"),
        "agent": {
            "name": "Test agent",
            "command": ["agent", "--hours", "{timeout_hours}h", "-p", "{prompt}"],
        },
        "agent_timeout_hours": 4,
        "cleanup_interval_hours": 3,
        "label": {"name": "llm-dependabot", "color": "5fbfae"},
        "groups": [
            {
                "name": "python",
                "languages": ["Python"],
                "weekday": "Tuesday",
                "time": "11:00",
            },
            {
                "name": "rest",
                "languages": ["*"],
                "weekday": "Wednesday",
                "time": "09:30",
                "cadence": {"update-deps": "monthly"},
            },
        ],
    }


@pytest.fixture
def config(raw_config: dict[str, Any]) -> Config:
    """The raw config, validated as load_config validates it."""
    return Config.model_validate_json(json.dumps(raw_config))


@pytest.fixture
def make_repo() -> Callable[..., Repo]:
    """A factory for repositories owned by octo."""

    def make(name: str = "project", *prompts: str) -> Repo:
        """A repository carrying the named prompts."""
        return Repo(owner="octo", name=name, default_branch="main", prompts=prompts)

    return make


# Stands in for an external command: logs its arguments, then answers with the
# first matching rule in rules.json, using up rules that have a limited count.
FAKE_COMMAND = """\
import json, os, sys, time
state = os.environ["FAKE_COMMANDS"]
name, args = os.path.basename(sys.argv[0]), sys.argv[1:]
with open(os.path.join(state, "calls.jsonl"), "a") as calls:
    calls.write(json.dumps([name, *args]) + "\\n")
rules_path = os.path.join(state, "rules.json")
with open(rules_path) as file:
    rules = json.load(file)
line = " ".join(args)
for rule in rules:
    if rule["name"] == name and rule["match"] in line and rule["times"] != 0:
        rule["times"] -= 1
        with open(rules_path, "w") as file:
            json.dump(rules, file)
        sys.stdout.write(rule["stdout"])
        time.sleep(rule["sleep"])
        sys.exit(rule["code"])
"""


class FakeCommands:
    """Fake executables first on PATH, scripted per test and recording each call.

    The code under test runs them through its real subprocess calls, so the
    shell helpers are exercised too. Commands not installed stay missing.
    """

    def __init__(self, root: Path) -> None:
        """Keep the scripts in root/bin and their state in root."""
        self.root: Path = root
        self.bin: Path = root / "bin"
        self.bin.mkdir(parents=True)
        self.rules: list[dict[str, Any]] = []
        self.save()

    def save(self) -> None:
        """Write the rules where the fake commands read them."""
        (self.root / "rules.json").write_text(json.dumps(self.rules))

    def install(self, *names: str) -> None:
        """Put fake commands with these names on PATH; they succeed silently."""
        for name in names:
            script = self.bin / name
            script.write_text(f"#!{sys.executable} -I\n{FAKE_COMMAND}")
            script.chmod(0o755)

    def on(  # ruff: ignore[too-many-parameters] (each is an independent knob)
        self,
        name: str,
        match: str = "",
        *,
        stdout: str = "",
        code: int = 0,
        times: int = -1,
        sleep: float = 0,
    ) -> None:
        """Answer calls of name whose arguments contain match.

        Rules apply in the order added, each at most times times (or always).
        """
        self.install(name)
        self.rules.append({
            "name": name,
            "match": match,
            "stdout": stdout,
            "code": code,
            "times": times,
            "sleep": sleep,
        })
        self.save()

    def calls(self, name: str) -> list[list[str]]:
        """The arguments of each call of name, in order."""
        log = self.root / "calls.jsonl"
        if not log.exists():
            return []
        lines = log.read_text().splitlines()
        return [call[1:] for call in map(json.loads, lines) if call[0] == name]


@pytest.fixture
def commands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeCommands:
    """Fake external commands; git and Python stay real."""
    fake = FakeCommands(tmp_path / "commands")
    monkeypatch.setenv("FAKE_COMMANDS", str(fake.root))
    monkeypatch.setenv("PATH", f"{fake.bin}{os.pathsep}{os.environ['PATH']}")
    return fake


@pytest.fixture
def no_processes(commands: FakeCommands) -> FakeCommands:
    """Fake lsof, reporting no process inside any worktree, unless a test says.

    Modules whose tests may look for processes use it through pytestmark, so
    none depends on the processes of the machine running the tests.
    """
    commands.on("lsof", stdout="p1\nfcwd\nn/\n")
    return commands


class Spy:
    """The arguments of each call to a spied-on function, which still runs.

    Some mutants change only arguments with the same runtime effect, such as
    check=None for check=False, so tests pin them through a spy.
    """

    def __init__(self) -> None:
        """Start with no calls."""
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []


@pytest.fixture
def spy(monkeypatch: pytest.MonkeyPatch) -> Callable[[Any, str], Spy]:
    """Replace an attribute with a function that records each call to it.

    A plain function, unlike a callable object, also binds as a method, so
    methods record self as their first argument.
    """

    def install(target: Any, name: str) -> Spy:
        """Spy on target.name."""
        record = Spy()
        function = getattr(target, name)

        def wrapper(*args: Any, **kwargs: Any) -> Any:
            """Record the call, then make it."""
            record.calls.append((args, kwargs))
            return function(*args, **kwargs)

        monkeypatch.setattr(target, name, wrapper)
        return record

    return install
