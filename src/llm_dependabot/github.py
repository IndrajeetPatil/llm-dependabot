"""Repositories and pull requests, read and changed through the gh CLI."""

import datetime as dt
from typing import TYPE_CHECKING, Literal

from pydantic import HttpUrl, PositiveInt, TypeAdapter
from pydantic.alias_generators import to_camel

from llm_dependabot.config import NonEmptyStr, Strict
from llm_dependabot.shell import sh, succeeds

if TYPE_CHECKING:
    from collections.abc import Iterable

    from llm_dependabot.config import Config, PullRequestLabel

type PrState = Literal["OPEN", "CLOSED", "MERGED"]
FINISHED_PR_STATES = frozenset({"MERGED", "CLOSED"})


class Repo(Strict, frozen=True):
    """An owned repository eligible for agent runs."""

    owner: NonEmptyStr
    name: NonEmptyStr
    default_branch: NonEmptyStr
    # Names of the configured prompts the repository carries.
    prompts: tuple[NonEmptyStr, ...] = ()

    @property
    def full_name(self) -> str:
        """The repository as owner/name."""
        return f"{self.owner}/{self.name}"


class GitHubModel(Strict, frozen=True, alias_generator=to_camel):
    """An object in gh's JSON output, with camelCase keys."""


class Named(GitHubModel):
    """An object of which only the name matters: a language or a branch."""

    name: NonEmptyStr


class GitHubRepo(GitHubModel):
    """A repository as gh repo list reports it."""

    name: NonEmptyStr
    visibility: Literal["PUBLIC", "PRIVATE", "INTERNAL"]
    primary_language: Named | None
    # Empty repositories have no default branch.
    default_branch_ref: Named | None

    def repo(self, owner: str) -> Repo:
        """The repository, for one that has a default branch."""
        if self.default_branch_ref is None:
            raise ValueError(f"{self.name} is empty and has no default branch")
        return Repo(
            owner=owner,
            name=self.name,
            default_branch=self.default_branch_ref.name,
        )


class PullRequestState(GitHubModel):
    """The state of a pull request as gh pr view reports it."""

    state: PrState


class PullRequest(PullRequestState):
    """A pull request as gh pr list reports it."""

    number: PositiveInt
    url: HttpUrl
    created_at: dt.datetime


def gh_json[T](kind: type[T], *args: str) -> T:
    """Run gh and validate its JSON output as `kind`."""
    return TypeAdapter(kind).validate_json(sh("gh", *args))


def owned_repos(config: Config, visibility: str | None = None) -> list[GitHubRepo]:
    """The owner's non-empty, non-archived source repositories, by name."""
    args = ["--visibility", visibility] if visibility is not None else []
    listing = gh_json(
        list[GitHubRepo],
        "repo",
        "list",
        config.owner,
        "--source",
        "--no-archived",
        "--limit",
        "1000",
        *args,
        "--json",
        "name,visibility,primaryLanguage,defaultBranchRef",
    )
    return sorted(
        (item for item in listing if item.default_branch_ref),
        key=lambda item: item.name.lower(),
    )


def has_prompt(repo: Repo, prompt_path: str) -> bool:
    """Whether the prompt is committed to the repository's default branch."""
    return succeeds(
        "gh",
        "api",
        f"repos/{repo.full_name}/contents/{prompt_path}?ref={repo.default_branch}",
        "--silent",
    )


def pr_state(repo: str, number: int) -> PrState:
    """The state of a pull request: OPEN, CLOSED, or MERGED."""
    return gh_json(
        PullRequestState,
        "pr",
        "view",
        str(number),
        "-R",
        repo,
        "--json",
        "state",
    ).state


def list_prs(repo: str, *args: str) -> list[PullRequest]:
    """The repository's pull requests in any state, filtered by gh pr list args."""
    fields = "number,url,state,createdAt"
    base = ("pr", "list", "-R", repo, "--state", "all", "--json", fields)
    return gh_json(list[PullRequest], *base, *args)


def branch_prs(repo: str, branches: Iterable[str]) -> list[PullRequest]:
    """Every pull request from any of the branches, sorted by number."""
    by_number = {
        pr.number: pr for branch in branches for pr in list_prs(repo, "--head", branch)
    }
    return [by_number[number] for number in sorted(by_number)]


def add_label(repo: Repo, number: int, label: PullRequestLabel) -> None:
    """Label a pull request, creating or updating the label in the repository."""
    sh(
        "gh",
        "label",
        "create",
        label.name,
        "-R",
        repo.full_name,
        "--force",
        "--color",
        label.color,
        "--description",
        label.description,
    )
    sh(
        "gh",
        "api",
        "-X",
        "POST",
        f"repos/{repo.full_name}/issues/{number}/labels",
        "-f",
        f"labels[]={label.name}",
    )
