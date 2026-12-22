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
| A5 | Codex runs non-interactive steps through `codex exec --json` first. *Changed 2026-12-22:* for interactive steps there are two candidates, `codex app-server` and the ACP adapter, chosen in spike S7. Before, ACP was assumed. | The reference coordinator drives Codex through the app-server in production, which weakens the "experimental" objection; ACP would still mean one protocol less. | Q4, S3, S7 |
| A6 | Flow files are JSON (`flow.json` plus `prompts/*.md` in a folder). | Python 3.10 stdlib has no YAML or TOML parser; a builder writes JSON easily. | Q5 |
| A7 | Safety steps (workspace, gates, protected-files check, trust check, ship) stay built in. A flow composes them and cannot weaken or skip the mandatory ones. | A custom flow must not be able to push unreviewed or guarded changes. | Q6 |
| A8 | Today's ticket loop ships as the default flow with unchanged behaviour. | Existing projects must keep working. | Q2 |
| A9 | Each step has an interaction setting: `live` (wait for the owner), `park` (save the session, resume on answer), `never` (decide alone, record the assumption). | Unattended runs (`run --wait`) must still work. | Q7 |
| A10 | A step is finished when its output is accepted. *Changed 2026-12-22:* the agent submits output by calling the kit's `submit_output` tool, which validates it and returns errors to correct; a turn that ends without accepted output means "waiting for you". Before, the output was to be parsed from the last message. | Handles questions asked as plain text, and gives structured output on harnesses without schema support. | S4, S5 |
| A11 | Parallel steps are read-only at first. | Two editing steps cannot share a worktree. | Q8 |
| A13 | One program serves both cases: a coordinator server (`agent-kit serve`) that runs flows and holds sessions, and clients (web UI, CLI) that talk to it. Local use is the same server on localhost. | One design instead of two; runs survive a closed browser or a dropped connection. | Q18 |
| A14 | The server listens on localhost only, also on a remote machine, and is reached through an SSH tunnel or a private network. *Changed 2026-12-22:* the environment still issues its own client sessions: one-time pairing, scopes (`read`, `operate`, `manage`) that can only be narrowed, a check on every call, revocation. Before, a single random token was assumed. | No public listener keeps the largest danger away (R19); scoped sessions allow a read-only phone and limit what a leaked session can do. | Q18, Q19 |
| A15 | On a server, container mode (`runner.type container`) is the recommended default. | The machine holds subscription and GitHub credentials and runs unattended. | Q21 |
| A12 | The tracker (issue comments) stays as a second, slower channel for questions and approvals. | It works today and suits answers given away from the machine. | Q7 |
| A16 | Coordination state lives in one SQLite file per environment. A command writes its events, the new state, its receipt and the outbox of side effects in one transaction; side effects run after the commit. `state.json` and the JSONL logs stay as exports. | A long-running server with reconnecting clients needs retries that are safe and a crash that loses nothing recorded. `sqlite3` is in the standard library and the knowledge base already uses it. | Q25 |
| A17 | Config names harness instances, not types. An instance has its own account (a separate config directory) and receives only the credentials it configured. | Two subscriptions on one harness, fallback to a second account, and no ambient API key (D3). | Q26, S13 |
| A18 | An adapter declares only what its harness enforces. The kit never presents its own answers to permission requests as a guarantee. The guarantees it states are those it runs itself: container mode, the protected-files check, gates, the ship step. | A safety claim that the protocol cannot enforce is a defect (R1). | - |
| A19 | A step has one of four permission modes (`supervised`, `accept-edits`, `auto`, `full`), mapped to what each harness offers, falling back to `supervised`. A project ceiling can only be narrowed by flows and steps. | One vocabulary across harnesses; replaces per-harness flags in flows. | Q27 |
| A20 | The kit keeps each step's conversation; a session is replaceable. When a session cannot be resumed, a script builds portable context within a token budget. | Park and resume, fallback between instances and harnesses, sessions lost on a restart. | Q12 |
| A21 | After each step that may change files, the worktree is saved as a hidden Git ref, giving a diff per step and undo. | Interactive steps need a way back (R7). The kit already stores claims as hidden refs. | Q28, S14 |
| A22 | The generic ACP adapter follows the specification strictly: no per-agent branches. An agent that lacks part of it degrades through capabilities. Protocol version 1 until version 2 is final. | Per-agent workarounds make "a new agent is a config entry" (D4) untrue. | - |
| A23 | Adapters are tested with recorded output replayed through the real adapter, and all adapters pass one contract suite. | The project's tests may not need a harness or a login; hand-written protocol messages guess. | - |
| A24 | Everything the UI can do is also a CLI command with JSON output. | Scripting, use over SSH, and control from the owner's own agent session without a separate integration. | - |
| A25 | A run keeps a copy of the flow definition it started with. A start may carry a key that makes it happen once. | Editing a flow must not change runs in progress; retries must not start a run twice. | - |
| A26 | Concurrency is limited by a cap per flow and by named pools, typically one per subscription. | Several sessions at once exhaust a subscription window quickly (R12). | Q11 |
| A27 | Usage is recorded as tokens per turn. Dollars are an API-equivalent estimate and labelled so. Limit errors are classified as `usage_limit` with the reset time when known. | Under subscriptions (D3) the dollar figure is not a bill. | Q11, S9 |
| A28 | A secret the agent needs is asked for with a dedicated request; its value never enters the conversation, the event log or the handoffs. | Live answers make pasting a token into a chat likely (R24). | - |
