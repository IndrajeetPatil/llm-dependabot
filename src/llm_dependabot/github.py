"""Repositories and pull requests, read and changed through the gh CLI."""

import datetime as dt
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, TypeAdapter
from pydantic.alias_generators import to_camel

from llm_dependabot.config import Strict
from llm_dependabot.shell import sh, succeeds

if TYPE_CHECKING:
    from collections.abc import Iterable

    from llm_dependabot.config import Config, PullRequestLabel

FINISHED_PR_STATES = frozenset({"MERGED", "CLOSED"})


class Repo(Strict):
    """An owned repository eligible for agent runs."""

    model_config = ConfigDict(frozen=True)

    owner: str
    name: str
    default_branch: str
    # Names of the configured prompts the repository carries.
    prompts: tuple[str, ...] = ()

    @property
    def full_name(self) -> str:
        """The repository as owner/name."""
        return f"{self.owner}/{self.name}"


class GitHubModel(BaseModel):
    """An object in gh's JSON output, with camelCase keys."""

    model_config = ConfigDict(strict=True, alias_generator=to_camel)


class Language(GitHubModel):
    """A repository's primary language."""

    name: str


class BranchRef(GitHubModel):
    """A reference to a branch, such as the default one."""

    name: str


class GitHubRepo(GitHubModel):
    """A repository as gh repo list reports it."""

    name: str
    visibility: Literal["PUBLIC", "PRIVATE", "INTERNAL"]
    primary_language: Language | None
    # Empty repositories have no default branch.
    default_branch_ref: BranchRef | None

    def repo(self, owner: str) -> Repo:
        """The repository, for one that has a default branch."""
        if self.default_branch_ref is None:
            raise ValueError(f"{self.name} is empty and has no default branch")
        return Repo(
            owner=owner,
            name=self.name,
            default_branch=self.default_branch_ref.name,
        )


class PullRequest(GitHubModel):
    """A pull request as gh pr list reports it."""

    number: int
    url: str
    state: Literal["OPEN", "CLOSED", "MERGED"]
    created_at: dt.datetime


class PullRequestState(GitHubModel):
    """The state of a pull request as gh pr view reports it."""

    state: Literal["OPEN", "CLOSED", "MERGED"]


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


def pr_state(repo: str, number: int) -> str:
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


def find_prs(
    repo: str,
    branches: Iterable[str],
    started: dt.datetime,
) -> list[PullRequest]:
    """Every pull request a run opened, on `branches` or since `started`."""
    on_branches = branch_prs(repo, branches)
    # The agent may have pushed to branches of its own choosing, or opened
    # more than one pull request from separate branches.
    recent = list_prs(repo, "--author", "@me", "--limit", "20")
    by_number = {
        pr.number: pr
        for pr in [*on_branches, *(p for p in recent if p.created_at >= started)]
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
