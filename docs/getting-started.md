# Getting started

Step by step: install agent-kit, set it up in a project, run the first ticket. Part A is for a
new project. Part B is for an existing (brownfield) codebase. Both use the same commands. Part B
adds the steps that keep the loop safe and cheap on a large codebase that already has history.

Every command is described in full in the [README](../README.md). This page gives the order to
run them in.

## 0. Once per machine

1. Install the tools: Python 3.10+, `git`, `gh`, and the `claude` CLI.
2. Log in to both services:
   ```sh
   gh auth login
   claude auth login
   ```
3. Install agent-kit, either as a package or from a clone (a clone also links the Claude skill):
   ```sh
   pipx install git+<agent-kit repo>
   # or
   git clone <agent-kit repo> && cd agent-kit && ./install.sh
   ```
4. Optional: try the kit first in the sandbox (`sandbox/README.md`): `python3 sandbox/reset.py`, then
   `agent-kit run --dry-run` in the sandbox clone.

---

## Part A: a new project

### A1. Create the repo with a working check

The loop only trusts what the gates check, so set up the gates before the first ticket.

1. Create the repo on GitHub and push a `main` branch.
2. Add at least a test command and a lint or format command (for example `npm test`,
   `pytest`, `cargo test`), and make them pass on `main`, even with a single test.
3. Optional but recommended: add a CI workflow that runs the same commands on pull requests.

### A2. Initialise agent-kit

```sh
cd my-project
agent-kit init --guided --claude-md      # or: --tracker markdown for a BACKLOG.md instead of issues
```

- `--guided` shows the proposed `.agent/config.json` as a diff and explains each gate, autofix
  and `allow_bash` entry. Nothing is written until you answer yes.
- `--claude-md` adds a short knowledge-base section to `CLAUDE.md`.

Open `.agent/config.json` and check these keys:

| Key | Set it to |
|---|---|
| `gates` | the commands that must pass (test, lint, typecheck) |
| `autofix` | formatters that run before the gates |
| `workspace.setup` | the install command for a fresh worktree (`npm ci`, `uv sync`, ...) |
| `implement.allow_bash` | the narrow extra commands the agent may run (`pytest *`), never `*` or `npm *` |
| `branch.base` | your default branch |
| `budget_usd.ticket_max` / `run_max` | spend caps |

### A3. Labels, hooks and the knowledge base

1. Create the tracker labels (GitHub tracker only; `doctor` checks that they exist):
   ```sh
   for l in ready-for-agent in-progress done needs-human needs-refinement; do gh label create "$l"; done
   ```
2. Install the Claude Code hooks (guard, file gates, stop gate):
   ```sh
   agent-kit hooks install
   ```
3. Build the knowledge base (a minute and a few cents on a small repo):
   ```sh
   agent-kit kb update
   ```
4. Commit and push `.agent/config.json`, `.knowledge/` and `.claude/settings.json`. The loop's
   worktrees check out `origin/main`, so `run` refuses to start until the guard hook is pushed.
   ```sh
   git add .agent/config.json .knowledge .claude/settings.json .gitignore CLAUDE.md
   git commit -m "chore: set up agent-kit" && git push
   ```

### A4. Check the setup

```sh
agent-kit doctor
```

Fix everything it reports as failing before you go on. Warnings are worth reading too.

### A5. Write the first ticket

Write a GitHub issue (or a `BACKLOG.md` item) in this format:

```markdown
## What
`todo count` prints the number of open tasks.

## Acceptance criteria
- [ ] `count` prints `<n> open`
- [ ] A unit test covers it

Check: `python3 -m unittest tests.test_cli`
```

Tips:
- Keep tickets small: no more than 8 criteria and one reviewable change. Run `agent-kit refine <n>`
  if you are not sure the ticket is ready.
- A `Check:` line is a command that fails now and passes once the ticket is done.
- Use `## Blocked by` with `- #12` to order tickets.

Add the `ready-for-agent` label. For a Markdown backlog, set `Status: ready` and push.

### A6. Run it

```sh
agent-kit run --dry-run    # prints the prompt, allowlist and protected paths; changes nothing
agent-kit run              # one ticket -> PR, then stops
```

Review the PR. Its `## Status` section lists what is done, what is not verified, and what needs
you. Merge it yourself, then:

```sh
agent-kit status --sync    # merged -> done, worktree removed
```

Once you trust the loop, let it keep going:

```sh
agent-kit run --wait       # polls PRs (comments, CI, merges) and starts the next ticket
```

---

## Part B: a brownfield project

The steps are the same as Part A. These extra steps matter on an existing codebase.

### B1. Make the gates green on `main` first

The loop judges a ticket by the gates. If they fail on `main`, every ticket fails.

1. Run the test, lint and typecheck commands on a clean `main`.
2. If the full suite is slow or flaky, use a fast, reliable subset as the gate, and leave the full
   suite to CI. A flaky gate makes the agent spend fix rounds on failures it did not cause.
3. If lint has legacy errors, use a gate that checks only what you can keep green (a baseline,
   or the touched paths), not the full report.

### B2. Initialise with `--guided`

```sh
agent-kit init --guided --claude-md
```

If `.agent/config.json` already exists, `--guided` merges the detected draft into it and shows a
diff. In an existing repo, check these keys as well:

| Key | Why |
|---|---|
| `kb.exclude` | leave out vendored, generated and large data folders: cheaper index, better context |
| `workspace.setup` | a fresh worktree has no `node_modules` or venv; setup must build them |
| `workspace.env` | what the gates need (for example `DATABASE_URL`). Use `${VAR}` and never commit a secret |
| `guard.extra_protected` | migrations, deploy configs and other paths the agent must not change |
| `review.risky_paths` | for example `**/auth/**` and `**/migrations/**`: these always get a full review |
| `loop.tdd.test_paths` | where your tests live, if not under the defaults |
| `merge.max_open_prs` | keep it at 1 until the loop has a record in this repo |

If `CLAUDE.md` exists, `--claude-md` adds a section to it and keeps your text.

### B3. Build the knowledge base, then seed it

```sh
agent-kit kb update        # the first run on a large repo takes longer and costs more; later runs are incremental
agent-kit kb stats
agent-kit kb context "a task you know well"   # is the pack useful?
```

Then write down what a new team member would need to know. The loop reads these files and the
review keeps them up to date:

- `.knowledge/conventions.md`: naming, layering, error handling, "use X, not Y".
- `.knowledge/gotchas.md`: traps (slow tests, generated files, hidden coupling).

Ten good lines here are worth more than a long document.

### B4. Labels, hooks, commit, doctor

Same as A3 and A4: create the labels, run `agent-kit hooks install` and `agent-kit kb update`,
commit and push the config, `.knowledge/` and `.claude/settings.json`, then run `agent-kit doctor`.
Pay attention to the doctor lines `allow_bash`, `secrets`, `protected` and `branch protection`.

### B5. Start small and supervised

1. Pick 2 or 3 small, well-understood tickets: a bug with a reproducing test, or a small addition
   beside existing code. Avoid cross-cutting refactors at first.
2. Write criteria and a `Check:` line that names a real test (`Check: \`pytest tests/test_x.py\``).
3. Run them one at a time with the default `merge.policy: "pause"`:
   ```sh
   agent-kit run --dry-run
   agent-kit run --ticket 42
   agent-kit log 42           # what the agent did: tool calls, denials, gate failures
   agent-kit report           # cost and fix/review rounds
   ```
4. After a few merged tickets, learn from them:
   ```sh
   agent-kit retro            # repeated gate errors and findings -> proposed rules and gotchas
   agent-kit kb inbox         # lessons waiting for review
   agent-kit kb promote <file>   # or: agent-kit kb reject <file>
   ```

### B6. Optional: find work in the existing code

```sh
agent-kit audit --dry-run              # what the security, database and infra perspectives would file
agent-kit audit security --paths src/  # create tickets labelled needs-refinement
```

Refine the tickets (`agent-kit refine <n>`, then `--apply`), check them, and label them ready.

### B7. Scale up when the record is good

Turn these on one at a time:

- `run --wait` for continuous work.
- Large tickets: `loop.plan_first` (the default for size L) posts a plan for your approval.
- `loop.parallel` > 1 and `merge.max_open_prs` > 1. Then also set `kb.publish_every`, or run
  `agent-kit kb publish`, to refresh the index.
- `merge.policy: "auto"`, only with branch protection and required checks on `main`.
- `runner.type: "container"` to run sessions and gates in docker or podman.

---

## Daily commands

```sh
agent-kit status             # ready, blocked and running tickets
agent-kit run --wait         # work through the queue
agent-kit address 42         # handle new review comments or failed CI on #42's PR now
agent-kit run --ticket 42    # resume a needs-human ticket after you fix the cause
agent-kit report --html      # dashboard: .agent/runs/report.html
agent-kit kb garden          # stale or duplicate notes in the knowledge base
```

If something is stuck, the ticket has the `needs-human` label. Read its PR's "Needs a human"
section and `agent-kit log <n>`, fix the cause (ticket text, gate, config), then run
`agent-kit run --ticket <n>`.
