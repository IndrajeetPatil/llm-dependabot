"""Tests for parsing gh output and finding a run's pull request."""

import datetime as dt
import json
from typing import TYPE_CHECKING, Any

import pytest
from pydantic import ValidationError

from llm_dependabot import github
from llm_dependabot.config import PullRequestLabel
from llm_dependabot.github import (
    GitHubRepo,
    Named,
    PullRequest,
    Repo,
    add_label,
    branch_prs,
    gh_json,
    has_prompt,
    owned_repos,
    pr_state,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from llm_dependabot.config import Config
    from tests.conftest import FakeCommands

STARTED: dt.datetime = dt.datetime(2026, 11, 26, 9, tzinfo=dt.UTC)


def test_gh_json_validates_camel_case_output(monkeypatch: pytest.MonkeyPatch) -> None:
    """The camelCase JSON of gh validates into the snake_case models."""
    output = [
        {
            "name": "app",
            "visibility": "PUBLIC",
            "primaryLanguage": {"name": "Python"},
            "defaultBranchRef": {"name": "trunk"},
        },
    ]
    calls: list[tuple[str, ...]] = []

    def sh(*args: str) -> str:
        """Record the command and return the canned output."""
        calls.append(args)
        return json.dumps(output)

    monkeypatch.setattr(github, "sh", sh)
    [item] = gh_json(list[GitHubRepo], "repo", "list")
    assert calls == [("gh", "repo", "list")]
    assert item.primary_language is not None
    assert item.primary_language.name == "Python"
    assert item.repo("octo").default_branch == "trunk"


def test_an_empty_repository_has_no_repo() -> None:
    """An empty repository has no default branch to run prompts on."""
    item = GitHubRepo.model_validate(listing_entry("empty", default_branch=None))
    with pytest.raises(ValueError, match=r"^empty is empty and has no default branch$"):
        item.repo("octo")


def pull_request(number: int, created: dt.datetime) -> dict[str, Any]:
    """A pull request of octo/project, as gh pr list --json reports it."""
    return {
        "number": number,
        "url": f"https://github.com/octo/project/pull/{number}",
        "state": "OPEN",
        "createdAt": created.isoformat(),
    }


@pytest.mark.parametrize(
    ("by_branch", "expected"),
    [
        pytest.param(
            {"a": [3], "b": [5, 4, 3]},
            [3, 4, 5],
            id="sorted across branches",
        ),
        pytest.param({"a": [], "b": []}, [], id="none"),
    ],
)
def test_branch_prs(
    commands: FakeCommands,
    by_branch: dict[str, list[int]],
    expected: list[int],
) -> None:
    """Each branch is listed in turn, deduplicating and sorting pull requests."""
    for branch, numbers in by_branch.items():
        prs = [pull_request(number, STARTED) for number in numbers]
        commands.on("gh", f"--head {branch}", stdout=json.dumps(prs))
    found = branch_prs("octo/project", ["a", "b"])
    assert [pr.number for pr in found] == expected
    base = [
        "pr",
        "list",
        "-R",
        "octo/project",
        "--state",
        "all",
        "--json",
        "number,url,state,createdAt",
    ]
    assert commands.calls("gh") == [[*base, "--head", "a"], [*base, "--head", "b"]]


def listing_entry(name: str, *, default_branch: str | None = "main") -> dict[str, Any]:
    """One repository as gh repo list --json reports it."""
    branch = None if default_branch is None else {"name": default_branch}
    return {
        "name": name,
        "visibility": "PUBLIC",
        "primaryLanguage": None,
        "defaultBranchRef": branch,
    }


@pytest.mark.parametrize(
    ("visibility", "flags"),
    [
        pytest.param(None, [], id="every visibility"),
        pytest.param("private", ["--visibility", "private"], id="private only"),
    ],
)
def test_owned_repos(
    commands: FakeCommands,
    config: Config,
    visibility: str | None,
    flags: list[str],
) -> None:
    """Owned repositories come back sorted by name, leaving out empty ones."""
    listing = [
        listing_entry("beta"),
        listing_entry("Alpha"),
        listing_entry("_tools"),
        listing_entry("empty", default_branch=None),
    ]
    commands.on("gh", "repo list", stdout=json.dumps(listing))
    names = [repo.name for repo in owned_repos(config, visibility)]
    assert names == ["_tools", "Alpha", "beta"]
    assert commands.calls("gh") == [
        [
            "repo",
            "list",
            "octo",
            "--source",
            "--no-archived",
            "--limit",
            "1000",
            *flags,
            "--json",
            "name,visibility,primaryLanguage,defaultBranchRef",
        ],
    ]


@pytest.mark.parametrize(("code", "expected"), [(0, True), (1, False)])
def test_has_prompt(
    commands: FakeCommands,
    make_repo: Callable[..., Repo],
    code: int,
    *,
    expected: bool,
) -> None:
    """A prompt counts only if gh finds it on the default branch."""
    commands.on("gh", code=code)
    assert has_prompt(make_repo(), ".github/prompts/update-deps.md") is expected
    assert commands.calls("gh") == [
        [
            "api",
            "repos/octo/project/contents/.github/prompts/update-deps.md?ref=main",
            "--silent",
        ],
    ]


def test_pr_state(commands: FakeCommands) -> None:
    """A pull request's state comes from gh pr view."""
    commands.on("gh", stdout='{"state": "MERGED"}')
    assert pr_state("octo/project", 12) == "MERGED"
    assert commands.calls("gh") == [
        ["pr", "view", "12", "-R", "octo/project", "--json", "state"],
    ]


def test_add_label_creates_the_label_then_applies_it(
    commands: FakeCommands,
    make_repo: Callable[..., Repo],
) -> None:
    """The label is created or updated in the repository, then added to the PR."""
    commands.install("gh")
    label = PullRequestLabel(name="bot", color="5fbfae", description="Opened by bot")
    add_label(make_repo(), 12, label)
    assert commands.calls("gh") == [
        [
            "label",
            "create",
            "bot",
            "-R",
            "octo/project",
            "--force",
            "--color",
            "5fbfae",
            "--description",
            "Opened by bot",
        ],
        [
            "api",
            "-X",
            "POST",
            "repos/octo/project/issues/12/labels",
            "-f",
            "labels[]=bot",
        ],
    ]


def test_github_models_forbid_extra_keys_and_are_frozen() -> None:
    """GitHub models reject unknown fields and cannot be mutated."""
    raw = listing_entry("app")
    with pytest.raises(ValidationError, match="extra_forbidden"):
        GitHubRepo.model_validate({**raw, "unknownField": True})
    repo = GitHubRepo.model_validate(raw)
    with pytest.raises(ValidationError, match="frozen"):
        repo.name = "other"  # ty: ignore[invalid-assignment] (testing runtime immutability)


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        pytest.param({"number": 0}, "greater than 0", id="zero pr number"),
        pytest.param({"number": -1}, "greater than 0", id="negative pr number"),
        pytest.param({"url": "not-a-url"}, "valid URL", id="invalid pr url"),
        pytest.param(
            {"url": "ftp://example.com/1"},
            "URL scheme",
            id="non-http pr url",
        ),
        pytest.param({"state": "DRAFT"}, "OPEN", id="invalid pr state"),
    ],
)
def test_pull_request_rejects_invalid_fields(
    overrides: dict[str, Any],
    match: str,
) -> None:
    """PullRequest validates number, URL, and state."""
    payload = {**pull_request(1, STARTED), **overrides}
    with pytest.raises(ValidationError, match=match):
        PullRequest.model_validate_json(json.dumps(payload))


def test_pull_request_accepts_number_one() -> None:
    """Pull request number 1 is the smallest valid positive integer."""
    pr = PullRequest.model_validate_json(json.dumps(pull_request(1, STARTED)))
    assert pr.number == 1


@pytest.mark.parametrize(
    ("owner", "name", "default_branch"),
    [
        pytest.param("", "app", "main", id="empty repo owner"),
        pytest.param("   ", "app", "main", id="whitespace repo owner"),
        pytest.param("octo", "", "main", id="empty repo name"),
        pytest.param("octo", "app", "", id="empty default branch"),
    ],
)
def test_repo_rejects_blank_fields(
    owner: str,
    name: str,
    default_branch: str,
) -> None:
    """Repo rejects empty or whitespace-only identifiers."""
    with pytest.raises(ValidationError, match="at least 1"):
        Repo(owner=owner, name=name, default_branch=default_branch)


def test_named_and_github_repo_reject_blank_names() -> None:
    """Named and GitHubRepo reject empty or whitespace-only names."""
    for bad in ("", "   "):
        with pytest.raises(ValidationError, match="at least 1"):
            Named(name=bad)
        with pytest.raises(ValidationError, match="at least 1"):
            GitHubRepo.model_validate(listing_entry(bad))
