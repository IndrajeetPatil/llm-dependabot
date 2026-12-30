# Usage

Once set up, nothing needs doing: each group runs on its weekday, running the
prompts that are due, and pull requests appear in the repositories. Review and
merge them as usual; clones made for a run are deleted once their pull request
is merged or closed, and the local default branch of your own clones is
[fast-forwarded](architecture.md#local-default-branches).

![Using llm-dependabot: check the schedule and dashboard for run history and transcripts; preview or run a Python group or choose one project or prompt; then review pull requests before cleanup removes the worktree and run-only clone.](images/usage-overview.webp)

## Commands

`make help` lists every target. The everyday ones:

| Command | Does |
| --- | --- |
| `make status` | Show the schedule, each group's prompt cadences, pending pull requests, recovery checkouts, and clones awaiting deletion |
| `make dashboard` | Build `dashboard.html` (git-ignored) from the logs and open it: past runs, each job's duration, exit code, pull request and its latest known state (or why it was skipped or failed), and transcript (marked empty when the agent wrote nothing), plus the upcoming schedule; it follows the system's light or dark mode, with a button to switch |
| `make list` | Show which repositories fall into which group, and which prompts each has |
| `make dry-run GROUP=python` | List the repositories and prompts a group would run, without running anything; add `PROMPT=<name>` to preview one prompt |
| `make run GROUP=python` | Run a group's due prompts now |
| `make run GROUP=python REPO=my-project` | Run one repository's due prompts now |
| `make run GROUP=python PROMPT=simplify-codebase` | Run one prompt now, whatever its cadence |
| `make cleanup` | Clean up after merged or closed pull requests now |
| `make clean-logs` | Delete logs older than 30 days; set `DAYS=<n>` to change the cut-off |
| `make install` | Reload the agents after editing the configuration |
| `make self-update` | Pull merged changes into this checkout and reinstall (see [Setup](setup.md#update-llm-dependabot)) |

The dashboard is a snapshot built from the logs when `make dashboard` runs;
run it again to include later runs. A completed job marked **outcome not
recorded** has no logged pull-request or no-pull-request result. Runs started
by hand show their transcript files, but do not have the same outcome details
as scheduled group runs.

Except for `make clean-logs` and `make self-update`, each everyday target wraps
the `llm-dependabot` CLI, which also works directly
(`uv run llm-dependabot --help`).

`make run` without `PROMPT` runs what a scheduled run would: every weekly
prompt, and each monthly prompt that has not yet run in that repository this
calendar month. Every successful agent run counts towards the cadence,
including one that opens no pull request, so a successful monthly prompt run
by hand does not run again that month. Failed and timed-out agents remain due,
even if they opened a pull request.

## When jobs run

- A job missed while the Mac was asleep runs as soon as it wakes, unless that
  is a Saturday or Sunday (see `skip_weekends` in
  [Configuration](configuration.md#groups-and-the-schedule)).

- A job missed while the Mac was shut down is skipped until the following
  week, when monthly prompts that did not run catch up; use `make run` to
  catch up sooner.

- `caffeinate` keeps the Mac from idle-sleeping during a run.

- Only one agent runs at a time. Groups due together, such as after the Mac
  wakes, queue behind a lock and run one after another.

- A cleanup job runs at login and every `cleanup_interval_hours`, except at
  weekends.

- A notification summarises each run when it finishes.

## Watching a run

In Activity Monitor, choose **View › All Processes, Hierarchically** and search
for the agent's process (for example, `antigravity` for Antigravity CLI). A
run looks
like this:

```text
LLM Dependabot
└─ zsh
   └─ uv
      └─ python        llm-dependabot run GROUP
         ├─ caffeinate keeps the Mac awake during the run
         └─ the agent  whichever config.yaml names
            └─ git, gh, uv, pnpm, Rscript, …  tools the agent runs
```

The agent's CPU and memory use rise and fall as it edits files and runs each
repository's checks. Quitting LLM Dependabot, the top process, stops the
whole run. Each agent's own output goes to its transcript,
`~/Library/Logs/llm-dependabot/<date>-<time>-<group>/<repository>-<prompt>.log`.

## Files on disk

| Path | Contents |
| --- | --- |
| `~/Library/LaunchAgents/<bundle_id_prefix>.llm-dependabot.*.plist` | Generated launchd agents |
| `~/Library/Logs/llm-dependabot/` | One log per group and one for cleanup, plus a folder per run with one agent transcript per repository and prompt; kept until `make clean-logs` deletes them |
| `~/Library/Application Support/llm-dependabot/` | State (`state.json`), concurrency lock, and the LLM Dependabot app (`LLM Dependabot.app`) |
| `~/Library/Caches/llm-dependabot/worktrees/` | Worktrees for active runs, in-flight pull requests, and manual recovery |

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| A job's log shows `Operation not permitted` | Grant LLM Dependabot Full Disk Access again; `make install` checks it |
| A repository is missing from `make list` | Check a configured prompt is on its default branch and, if private, that `private.yaml` lists it |
| A monthly prompt did not run | `make dry-run GROUP=<group>` shows whether it already ran this month; `make run GROUP=<group> PROMPT=<name>` runs it anyway |
| A run opened no pull request | Read the agent transcript in the run's folder under `~/Library/Logs/llm-dependabot/` |
| `make install` says a job is running | Wait until it finishes; `make status` shows the schedule |
| A log says `cannot fast-forward` | Commit, stash, or push the local work Git names in that clone, then run `git pull` |
| A log or `make status` warns about the checkout | Switch it back to `main`, then run `make self-update` |

## Recovering a failed run

If the agent fails without a known pull request, or its final pull request
lookup fails, the worktree and its branches are kept. Interrupted runs are
also recorded before the agent starts. `make status` lists these recovery
checkouts and their transcript paths. Cleanup removes a recovery checkout
that holds no work, such as one from an agent refused by a usage quota before
it changed anything. A checkout whose only work is a pushed recorded branch
with a pull request on GitHub is tracked as pending instead, and removed once
that pull request is merged or closed. Otherwise, cleanup keeps any checkout
with uncommitted or untracked changes, stashes made on its branches, unpushed
commits (including on a detached HEAD or a branch the agent switched to), or a
branch pushed to `origin`, and retains its managed clone, even if you remove
the worktree. A checkout that a process still runs in, such as an agent that
outlived a killed run, or whose worktree outlived its clone, is kept too, as is
a checkout or clone that Git cannot inspect, such as one with a corrupt index.

1. Inspect the transcript and worktree, and check GitHub for a pull request.
   Push or copy any useful work before removing anything.

2. Once no run or cleanup is active, remove a worktree you no longer need
   with `git -C <clone> worktree remove <worktree>`. Git refuses if it still
   contains uncommitted changes. Delete its local branches only after their
   work is safely preserved.

3. With runs and cleanup still stopped, remove only that checkout's entry
   from the `recovery` array in
   `~/Library/Application Support/llm-dependabot/state.json`. Leave the other
   entries and fields intact. This releases its managed clone for normal
   cleanup.

Failed agents do not advance the monthly cadence. Check for an existing pull
request before retrying with `make run GROUP=<group> PROMPT=<name>`; otherwise
the next scheduled run retries it automatically.
