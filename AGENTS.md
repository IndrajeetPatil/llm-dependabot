# AGENTS.md

llm-dependabot runs repositories' committed prompts with a configurable coding
agent on a macOS `launchd` schedule. See the [architecture](docs/architecture.md)
for the runtime design.

## The live checkout

The owner's checkout runs the scheduled jobs. Keep it on `main` and clean.
Create a separate worktree from `origin/main` for changes and remove it after
the PR merges.

- Update the live macOS checkout after verifying a merge, or after verifying
  publication for a release. If the scheduler launched this session, report
  that the update is blocked until the parent job exits. Otherwise, run
  `make self-update` yourself. Wait for independent jobs to finish if the
  command reports one is active, then retry.

- Verify the live checkout is current and use `launchctl print` to confirm
  the jobs are loaded. Flag owner-only steps in the PR, such as a fresh
  Full Disk Access grant after an app rebuild. See the
  [update steps](docs/setup.md#update-llm-dependabot).

- Run `make setup`, `make install`, `make uninstall`, `make run`, or
  `make cleanup` directly only when explicitly asked. Use
  `make dry-run GROUP=python` to inspect the run plan.

- Keep private repository names in the ignored `private.yaml`. Exclude
  them from commits, files staged for commit, and PR text.

## Working on the code

- Keep `cli.py` to argument parsing and respect the dependency order in the
  [module map](docs/development.md#package-layout). Keep owner, bundle ID,
  clone root, schedule, and agent settings in `config.yaml`. Keep the code
  and docs agent-neutral, identifying Antigravity CLI as the default when
  relevant. Load dashboard assets from separate files with
  `importlib.resources`.

- Preserve and track agent work when its outcome is uncertain. Count only
  successful exits towards cadence. Exercise processes that ignore graceful
  termination in timeout tests and preserve recovery work in cleanup tests.

- Prefer the Makefile targets. Run `make check` and `make hooks` before
  committing, and `make docs` for documentation changes. Use `make help` to
  discover targets and `uv run pytest -k NAME` for focused test runs.

- Test every behaviour change and maintain 100% line and branch coverage.
  Kill every mutant (`make mutation-test`) without excluding code from
  mutation. Isolate tests from the real home directory and `config.yaml`.
  Use the `commands` fixture for external commands, the `spy` fixture for
  arguments with no observable effect, and real Git on local bare
  repositories. Keep tests portable across Linux and macOS. Parametrise cases
  of a single behaviour with explicit IDs and fix warning or order-dependent
  failures at their source.

- Use uv-managed Python and locked dependencies. Put development tools in
  the `dev` group and lock standalone scripts with inline dependencies.
  Target the `requires-python` floor and pass `encoding="utf-8"` to text-mode
  file and subprocess calls.

- Annotate code throughout and defer to ty if it disagrees with pyrefly.
  Write Google-style docstrings with a summary and any rationale the
  signature cannot convey. Omit `Args:`, `Returns:`, `Yields:`, and
  `Raises:` sections. Fix Ruff findings at their source and justify any
  necessary ignore using the rule name. Document new configuration ignores
  in `pyproject.toml`.

## Task-specific guidance

| When | Read |
| --- | --- |
| Changing workflows | [Workflow security and maintenance](docs/development.md#workflow-security) |
| Acting on surviving mutants | [Mutation testing](docs/development.md#mutation-testing) |
| Changing documentation | [Documentation site conventions](docs/development.md#documentation-site) |
| Changing visuals | [Design guidelines](DESIGN.md) |
| Generating documentation figures | [Documentation illustrations skill](.agents/skills/documentation-illustrations/SKILL.md) |
| Preparing a release | [Create-release prompt](.github/prompts/create-release.md) |

Use British English. Keep the README to an overview, quick start, and links.
Update the relevant guide when behaviour, commands, configuration, or
external files change. Keep release notes in `CHANGELOG.md`. The site
includes that file through `docs/changelog.md`.

When incorrect guidance contributes to a mistake, fix it alongside the code
and keep the quality gates intact.

## Pull requests

- Use Conventional Commits (`type(scope): description`) for commits and PR
  titles. Use lowercase imperative descriptions and the types in
  `conventional-commits.yml`. Open ready PRs with `gh pr create`, keep their
  metadata current, and omit agent attribution.

- Require every hosted check to pass, required or not, and, where automatic
  Codex review is enabled, approval of the current head with no unresolved
  findings (an earlier Codex thumbs-up with no findings still counts after a
  small follow-up push it does not re-review). A rerun that fails again is not
  an explanation. Fix failures, reply to addressed findings, and resolve their
  threads. Mention the review bot only with the trigger `@codex review`, once
  after explicitly exhausted review usage refreshes. Leave the PR open if
  usage is exhausted.

- Recheck the head, checks, and review threads before squash-merging, then
  verify the merge. Respect branch protections. Update from `main` only for
  conflicts or dependencies.
  Report local validation, hosted CI, review, and merge state separately,
  naming every failing check.
