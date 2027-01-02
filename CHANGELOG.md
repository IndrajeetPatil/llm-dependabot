# Changelog

All notable changes to llm-dependabot are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## Unreleased

### Changed

- Tighten configuration, state, and `gh` response validation: require
  non-empty `groups`, `languages`, prompt paths, label names, agent names and
  arguments, optional `check` commands, and `private.yaml` entries, validate
  `owner` and `gh api user` logins as GitHub usernames, forbid extra keys on
  `gh` JSON models, freeze configuration and GitHub models, and reject unknown
  `--repo` names in `run` while deduplicating repeated flags.

### Fixed

- Report corrupt `state.json`, YAML syntax or non-JSON type errors, and
  invalid `GIT_CONFIG_COUNT` values cleanly without echoing raw input values
  or Pydantic documentation URLs, and pass `encoding="utf-8"` to text file
  reads and writes.

## [1.1.0] - 2026-12-31

### Added

- Add `address-issues` (`.github/prompts/address-issues.md`) to the default
  monthly prompts in `config.yaml`, and document it alongside `gsc-analysis`
  in the autonomous evolution guide.

- Discover, label, track, recover, and render every pull request opened during
  a single agent run, keeping the shared worktree until all of its pull
  requests finish.

- Show in the dashboard why each job was skipped or failed, and mark
  transcripts that are empty because the agent wrote nothing.

### Changed

- Make `--dry-run` and `--scheduled` plain switches, dropping their unused
  `--no-dry-run` and `--no-scheduled` forms.

### Fixed

- Fast-forward each clone's local default branch once its pull requests are
  merged or closed, and before each agent run, so that it no longer falls
  behind GitHub. Local work is never overwritten.

- Stop processes that an agent leaves running in its worktree, such as preview
  servers, so they no longer use up memory after the run.

- Remove recovery checkouts that hold no work during cleanup, so agents that
  fail before changing anything, such as on an exhausted usage quota, no
  longer leave worktrees and branches behind.

- Track a recovery checkout as pending once its only work is a pushed
  recorded branch with a pull request, so a run interrupted after its agent
  opened one is cleaned up when that pull request is merged or closed, instead
  of being kept indefinitely.

- Label completed jobs that have no logged pull-request result as "outcome not
  recorded" in the dashboard.

## [1.0.0] - 2026-11-26

The first stable release.

### Added

- Run the prompts that repositories commit, such as `update-deps`,
  `simplify-codebase`, and `gsc-analysis`, with a coding agent on a weekly or
  monthly cadence, through `launchd` on macOS.

- Discover every public repository that carries a configured prompt, include
  private ones listed in `private.yaml`, and sort them into groups by primary
  language, each with its own weekday, time, and per-prompt cadence.

- Run any agent that has a non-interactive mode, configured in
  `config.yaml`, with Antigravity CLI as the default.

- Work in a fresh worktree for each run, label the pull requests it opens,
  and clean up worktrees and run-only clones once those pull requests are
  merged or closed.

- Set up interactively with `make setup`: Homebrew packages, sign-ins,
  private repositories, Git hooks, the `launchd` agents, and Full Disk Access
  for the LLM Dependabot app, whose bundle identifier `config.yaml` sets.

- Review past runs, their pull requests, and agent transcripts in an HTML
  dashboard (`make dashboard`), and the schedule in `make status`.

- Support Python 3.14 and later; the checkout runs on the newest stable
  release, named in `.python-version`.

- Pull merged changes into the checkout the scheduled jobs run from with
  `make self-update`; `make status` and every run warn when that checkout is
  behind `origin/main` or has another branch checked out.
