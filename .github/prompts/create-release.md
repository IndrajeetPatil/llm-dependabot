---
name: create-release
description: Create and publish a patch, minor, or major release of llm-dependabot
---

# Create a Release

Ask the user one question before doing anything else:

> Which release type should I create: patch, minor, or major?

Accept only `patch`, `minor`, or `major` (case-insensitive), and ask again
until the answer is one of them; never infer the type from the repository.

A release is a Git tag and a GitHub release. llm-dependabot runs from its
checkout, so never publish to PyPI (`uv publish`) or upload built
distributions.

## Prepare the release pull request

1. Verify `gh` authentication, fetch and prune `origin`, and work in a new
   worktree off `origin/main`.

2. Confirm that the version in `pyproject.toml` matches the latest GitHub
   release (`gh release list`). Versions and tags use the bare `x.y.z` form
   without a `v` prefix.

3. Preview the bump with `uv version --bump <type> --dry-run`, create a
   `release-x.y.z` branch for the computed version, and apply it with
   `uv version --bump <type>` (which also updates `uv.lock`; never edit
   `uv.lock` by hand).

4. Turn the `Unreleased` section of `CHANGELOG.md` into
   `## [x.y.z] - YYYY-MM-DD` with today's date, and add a new empty
   `## Unreleased` section above it. Review pull requests merged since the
   previous release (`gh pr list --state merged`) and record user-facing
   changes relative to that version under Keep a Changelog categories.

5. Check open security alerts with
   `gh api "repos/{owner}/{repo}/<kind>/alerts?state=open"` for
   `code-scanning`, `dependabot`, and `secret-scanning`. Where code scanning
   is not enabled, the first call returns a 404 with "no analysis found"
   (visible with `-i`), which `gh` misreports as a missing `admin:repo_hook`
   scope; do not request more scopes in that case. Fix legitimate findings
   first; dismiss an alert only when the repository proves the dismissal
   reason.

6. Run `make check`, `make hooks`, and `make docs`, and confirm that the built
   files in `dist/` carry the new version.

7. Commit only the version, lockfile, and changelog changes as
   `chore(release): x.y.z`, open the pull request with that title and the new
   changelog section and validation in its body, and squash-merge it once CI
   and review pass.

## Publish

1. Find the squash-merge commit on `main` and confirm its `pyproject.toml`
   holds the new version.

2. Write the new changelog section, without its heading, to a notes file
   outside the repository, and create the release at that commit:

   ```sh
   gh release create x.y.z --target <merge-commit> \
     --title "llm-dependabot x.y.z" --notes-file <notes-file>
   ```

3. Verify with `gh release view x.y.z` that the tag points at the merge
   commit and the notes match `CHANGELOG.md`.

4. Remove the release worktree, run `make self-update` from the live
   checkout, and verify the live checkout and `launchd` jobs.

Report the pull request, merge commit, release URL, validation, and live
installation status. Do not claim the release succeeded until `gh release view`
confirms it.
