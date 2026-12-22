# Decisions and assumptions

`D<n>`: stated by the owner or agreed in discussion. `A<n>`: assumed by the analysis, not yet confirmed
(each has a matching question in [open-questions.md](open-questions.md)).

## Agreed

| Id | Date | Decision |
|---|---|---|
| D1 | 2026-12-21 | **Goal.** agent-kit becomes an interactive coordinator: open it, create tasks or epics in a chat with an agent, review and improve them, run them, open a PR, test and review, with the option to step in at every step. |
| D2 | 2026-12-21 | **Roles on different agents.** Each role (planning, implementation, review, ...) can use a different harness and model, e.g. a stronger model to plan, a lighter one to implement, another to review. |
| D3 | 2026-12-21 | **Subscriptions only.** No model API is called. The kit starts the harness CLIs as subprocesses and each uses its own login. API keys must not silently take over billing. |
| D4 | 2026-12-21 | **Harnesses.** Claude Code (Claude subscription) and Codex (ChatGPT subscription) first. More later: OpenCode, a Grok CLI, and any agent that speaks the Agent Client Protocol (ACP). A new ACP agent should be a config entry, not new code. |
| D5 | 2026-12-21 | **Flows.** Work is described as configurable flows of steps (prompt, script, branch, parallel, loop, ask, terminal), modelled on a reference flow runner, but with a harness and model per step. Each step has its own settings and prompt. |
| D6 | 2026-12-21 | **Flows are created interactively** (a chat or form that produces the flow and its prompts), not only by hand-editing files. |
| D7 | 2026-12-21 | **Running flows are interactive.** Any agent may ask a question at any time. The owner can answer, or hold a conversation with the running step, either in the kit's UI or inside the harness currently in use. |
| D8 | 2026-12-21 | **These documents** are the living record of the design and are updated with each finding. |
| D9 | 2026-12-22 | **Local and remote.** Besides running on the owner's machine, agent-kit must run on a remote server and be controlled from elsewhere. |

## Assumed (to confirm)

| Id | Assumption | Why | Question |
|---|---|---|---|
| A1 | Refactor, not rewrite: the current modules stay; `llm.py` and `stages.py` are generalised. | The seams exist already (one LLM caller, a stage list with checkpoints). | Q2 |
| A2 | The UI is a web page (2026-12-22: also the remote client, see D9, A13) served by `agent-kit ui` (stdlib `http.server`, server-sent events, plain JavaScript without a build step). | stdlib `curses` handles text input, scrolling and diffs poorly; a TUI library breaks the stdlib-only rule. | Q1 |
| A3 | Python standard library only stays the rule for the kit itself. | Current project constraint (`CLAUDE.md`, `tests/test_stdlib_only.py`). | Q3 |
| A4 | Claude is driven through the native `claude` CLI, never through an ACP adapter or another harness. | Keeps the Claude subscription inside Claude Code; no Node dependency. | Q4 |
| A5 | Codex runs non-interactive stages through `codex exec --json` first; interactivity comes later through ACP. | One interactive protocol to maintain besides Claude's. | Q4, S3 |
| A6 | Flow files are JSON (`flow.json` plus `prompts/*.md` in a folder). | Python 3.10 stdlib has no YAML or TOML parser; a builder writes JSON easily. | Q5 |
| A7 | Safety steps (workspace, gates, protected-files check, trust check, ship) stay built in. A flow composes them and cannot weaken or skip the mandatory ones. | A custom flow must not be able to push unreviewed or guarded changes. | Q6 |
| A8 | Today's ticket loop ships as the default flow with unchanged behaviour. | Existing projects must keep working. | Q2 |
| A9 | Each step has an interaction setting: `live` (wait for the owner), `park` (save the session, resume on answer), `never` (decide alone, record the assumption). | Unattended runs (`run --wait`) must still work. | Q7 |
| A10 | A step is finished only when its handoff is valid; a turn that ends without one means "waiting for you". | Handles questions asked as plain text. | S5 |
| A11 | Parallel steps are read-only at first. | Two editing steps cannot share a worktree. | Q8 |
| A13 | One program serves both cases: a coordinator server (`agent-kit serve`) that runs flows and holds sessions, and clients (web UI, CLI) that talk to it. Local use is the same server on localhost. | One design instead of two; runs survive a closed browser or a dropped connection. | Q18 |
| A14 | The server listens on localhost only, also on a remote machine. It is reached through an SSH tunnel or a private network (VPN); the kit does not implement public-internet login itself. | Hand-written authentication on a service that can run commands is the largest single danger (R19). | Q18 |
| A15 | On a server, container mode (`runner.type container`) is the recommended default. | The machine holds subscription and GitHub credentials and runs unattended. | Q21 |
| A12 | The tracker (issue comments) stays as a second, slower channel for questions and approvals. | It works today and suits answers given away from the machine. | Q7 |
