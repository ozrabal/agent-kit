# Target architecture

A proposal, not built. Ids such as `D3`, `A7`, `Q5`, `S2`, `R4` point to
[decisions.md](decisions.md), [open-questions.md](open-questions.md) and [risks.md](risks.md).
Terms are defined in [glossary.md](glossary.md).

Two external projects were studied: a **reference flow runner** (flows of steps on one harness) and
a **reference coordinator** (a server controlling many harnesses, with web, desktop and mobile
clients). What was taken from each, and what was not, is listed at the end and in
[research.md](research.md).

## The usage flow (D1)

```
agent-kit ui
  1. intake chat        planner agent + knowledge base  -> draft tasks / epics
  2. review, improve    owner edits; script checks (criteria, size, Check: lines)
  3. create             tickets in the configured tracker
  4. run a flow         per ticket: plan -> implement -> quality -> review -> ship (PR)
  5. step in anywhere   answer questions, approve, chat with a step, take over in the harness
```

## Principles

1. **Scripts own order, checks and safety; models do the judgment.** Unchanged from today.
2. **Execution stays in the environment that owns the workspace.** A client never substitutes its
   own files, credentials or machine. How a client reaches the server (localhost, tunnel, private
   network) changes reachability only, never where work runs.
3. **Capabilities, never harness names.** The engine and the UI read what an adapter declares. An
   adapter declares only what its harness really supports; a capability that fails at run time is a bug.
4. **No permission guarantee the kit cannot enforce.** What the kit promises about safety must match
   what it controls (see "Permissions" below).
5. **Recorded intent before side effects.** A command is acknowledged when its intent is saved.
   Starting a harness, taking a checkpoint or pushing happen afterwards and report separately.
6. **The conversation outlives the session.** The kit keeps what was said and done; a harness
   process is replaceable.

## What exists today and what it becomes

| Today | Becomes |
|---|---|
| `llm.py`: one-shot `claude -p`, prompt on stdin, stdin closed | Harness layer: live sessions on several harness instances |
| `stages.py`: fixed stage list, `loop.stages.add`, checkpoint rows, resume at the same head | Flow engine: declared steps with dependencies, branch, loop, parallel, ask |
| `loop.py` built-in stages (workspace, triage, plan, implement, questions, quality, ship) | Built-in step types that flows compose (A7); the default flow (A8) |
| `models.<role>: "sonnet"` | `agents.<role>: {harness, model, fallback}`; a plain string still works |
| Questions and plan approval as issue comments, read at the next poll | The same pause, answered live in the UI or through the tracker (A12) |
| `state.json` and JSONL logs per run | Stay as exports; live coordination state moves to one SQLite file (A16) |
| `dashboard.py`: static HTML report | Stays; the live UI is a separate command |
| Guard through Claude Code hooks and `--allowedTools` | Stays for Claude; other harnesses get their own native controls, stated honestly (A18) |

## Layers

```
        +---------------------------------------------------+
        |  Clients: web UI, CLI  (events in, commands out)  |
        +--------------------------+------------------------+
                                   | HTTP + event stream, client sessions with scopes
        +--------------------------+------------------------+
        |  Coordinator: commands -> events, state, receipts,|
        |  outbox; inbox; human channel (live | tracker)    |
        +--------------------------+------------------------+
        |  Flow engine: flow.json -> ordered steps,         |
        |  handoffs, checkpoints, built-in safety steps     |
        +--------------------------+------------------------+
        |  Harness layer: Session (events, send, answer,    |
        |  interrupt, park/resume), kit tools over MCP      |
        +------+----------------+----------------+----------+
               |                |                |
          claude CLI        codex CLI       any ACP agent
```

### 1. Harness layer

One interface for every harness. A `Session` serves one step's conversation.

- **Events out** (normalised): `text`, `tool_call`, `tool_result`, `permission_request`, `question`,
  `usage`, `turn_start`, `turn_end`, `result`, `error` (with kind `usage_limit` and a reset time when
  the harness reports a quota or rate limit).
- **Calls in**: `send(text)`, `answer(request_id, value)`, `interrupt()`, `park()`, `resume(session_id)`.
- **States**: `starting`, `running`, `waiting_answer`, `waiting_permission`, `idle` (turn ended, no
  output submitted), `parked`, `done`, `failed`.
- **Capabilities**, declared per adapter: `resume`, `interrupt`, `steer` (input into a running turn),
  `questions`, `permissions`, `permission_modes` (which of the four it enforces), `schema`
  (structured output natively), `mcp` (can use the kit's tools), `usage`, `limits` (reports the
  subscription window), `cost`, `lean_prompt`, `takeover`, `rollback` (can rewind its conversation).
  `doctor` refuses a role whose harness lacks a capability the role needs.

**Harness instances (A17).** Config names instances, not types. An instance has a type, optional
launch settings, and its own account: a separate config directory per instance keeps two
subscriptions on the same harness apart. Each session gets only the credentials its instance
configured; ambient ones are stripped (this extends `agentenv.py`, and covers D3: no API key leaks
into a subscription instance).

Adapters:

| Adapter | Transport | Notes |
|---|---|---|
| `claude` | `claude -p`, stream-json output and input | Parity with today first. Questions and approvals need the control messages the vendor's SDK uses; the stdlib route is a spike (S1, S2). |
| `codex` | `codex exec --json` for non-interactive steps; for interactive ones either `codex app-server` or the ACP adapter | The reference coordinator drives Codex through the app-server, one process for many conversations. Chosen in spike S7 (A5). |
| `acp` | JSON-RPC 2.0, one message per line on stdio | Generic: the config gives the command (D4). Strict to the specification (A22). |

**Rules every adapter follows** (taken from problems the reference coordinator documents as having
broken several adapters):

- Native ids are references, not keys: never match a harness id without its instance and session.
  A sub-agent's turn ending must not close its parent's turn.
- Cancel only after the harness has confirmed the turn started; an earlier cancel can be ignored or
  leave the session stuck.
- Every way a turn can end (completion, stop, error, process exit) closes all open tool calls,
  sub-agents and pending requests.
- Work can outlive a turn: background commands and sub-agents may report later, and a server the
  agent started (a dev server, a database) dies with the harness process. Report pending background
  work, and check for it before replacing a process.
- Settings a harness advertises only after a session opens are applied after they are advertised;
  a stored setting the harness does not offer is skipped, not an error.
- Every permission request can be declined; native option ids are passed through unchanged.
- Status checks are passive: a probe never opens a session that starts MCP servers, runs hooks or
  begins a login.
- Paths are compared in canonical form (symlinked worktrees, `/tmp` on macOS).

**Permissions (A18, A19).** A step has one of four modes:

| Mode | Meaning |
|---|---|
| `supervised` | Commands and edits ask first |
| `accept-edits` | Edits are approved; commands and other actions may ask |
| `auto` | The harness's own automatic review approves routine actions |
| `full` | No approval prompts |

- An adapter offers only the modes its harness enforces natively; a mode it lacks falls back to
  `supervised`. The kit does not present its own answers to permission requests as a sandbox.
- For a harness whose protocol leaves approval to the client (ACP agents), the kit answers requests
  according to the step's mode and the kit's rules (`allowlist.py`, `guardrules.py`). This is
  convenience, not a guarantee: the harness decides what it asks about, and reads usually never ask.
- A project sets a ceiling (`permissions.max`); a flow or a child step may only narrow it.
- Permission modes never stop an agent from asking questions.
- The guarantees that hold for every harness are the ones the kit runs itself: container mode, the
  protected-files check, gates, and the built-in ship step.

**Kit tools over MCP.** The kit runs a small MCP server (stdlib) per session with:

- `ask_user`: a question with options; blocks for a short time, then the step parks (S4);
- `submit_output`: the step's handoff as JSON. The kit validates it against the step's schema and
  returns the errors to the agent to correct. An accepted call is the step's "done" signal (A10).
  This gives structured output on harnesses without native schema support;
- `request_secret`: asks the owner for a secret; the value goes to the agent's environment, never
  into the conversation or the logs (A28).

A session keeps working if the kit's MCP server is unreachable; the step then ends as `idle`.

**Usage (A27).** Per turn: tokens as reported. Dollar figures are labelled "API-equivalent estimate",
from a price table in config when the harness reports none. Where a harness reports its
subscription window (limit and reset time), the kit shows it and uses it for the caps and for
fallback (Q11, Q12).

**Portable context (A20).** When a session cannot be resumed (the role falls back to another
instance, a parked session is gone, the harness cannot resume), a script builds the new session's
context from the conversation: the original prompt, the latest turns, key outcomes such as command
results, within a token budget. The new message is never shortened; tool state and reasoning are not
copied. No model call is used for this.

### 2. Flow engine

A flow is a folder: `flow.json` and `prompts/*.md` (A6).

```json
{"name": "ticket", "version": 1,
 "input": {"ticket": "string"},
 "steps": {
   "plan":      {"type": "prompt", "agent": "plan", "prompt": "prompts/plan.md",
                 "permissions": "supervised", "output": "plan", "interaction": "live"},
   "approve":   {"type": "ask", "after": ["plan"], "show": ["plan"],
                 "choices": ["Approve", "Change"]},
   "implement": {"type": "prompt", "agent": "implement", "after": ["approve"],
                 "uses": ["plan"], "prompt": "prompts/implement.md",
                 "permissions": "accept-edits"},
   "quality":   {"type": "builtin", "after": ["implement"]},
   "review":    {"type": "prompt", "agent": "review", "after": ["quality"],
                 "permissions": "supervised", "output": "findings"},
   "fix":       {"type": "loop", "after": ["review"], "until": "findings.blocking == 0",
                 "max": 3, "steps": ["implement.continue", "quality", "review"]},
   "ship":      {"type": "builtin", "after": ["fix"]}}}
```

The example shows the intended shape only; the exact keys are settled when the engine is built.

| Step type | Does | Maps to today |
|---|---|---|
| `prompt` | One agent conversation with a prompt file, settings and an optional typed output | implement, plan, review, added `prompt` stages |
| `script` | A command; exit 0 passes | gates, autofix, added `run` stages |
| `branch` | Picks the next step from an exit code or a handoff field | review skip / light / full in `loop.py` |
| `loop` | Repeats steps until a condition, with a cap | fix rounds |
| `parallel` | Runs steps at once (read-only at first, A11) | review perspectives |
| `ask` | Pauses for the owner: approval, choice or free text | plan approval, questions |
| `builtin` | A kit step with its safety rules: `workspace`, `triage`, `quality`, `ship` | `loop.py` stages |
| `terminal` | Ends the flow with a status | done / blocked / needs a human |

Rules of the engine:

- **Validation before any token is spent**: cycles, unknown steps, missing prompt files, a role its
  harness cannot serve, a permission mode above the ceiling, a code-changing flow without the
  mandatory steps (A7). Reported by `doctor` and by `flow check`.
- **Handoffs**: submitted with `submit_output` (or the harness's native schema output), checked
  against the step's schema, saved per step. Later steps receive only what they name in `uses`.
  Text that came from outside stays wrapped as untrusted data (`untrusted.py`).
- **Run state**: one row per step, as `state.json` has today. A crashed run resumes after the last
  finished step. A step whose harness process was lost is not replayed blindly: it is marked
  interrupted and continues from its session id or, failing that, from portable context.
- **Workspace checkpoints (A21)**: after each step that may change files, the worktree state is saved
  as a hidden ref (`refs/agent-kit/checkpoints/<run>/<step>`), so nothing is added to the branch.
  This gives a diff per step and "undo this step". Undo also has to rewind the conversation: if the
  harness cannot (`rollback` capability), the next turn starts a fresh session with portable context.
- **Turn end and settlement are separate**: a step's agent time ends when its turn ends; the
  checkpoint, gates and PR sync that follow are recorded as their own events and durations.
- **Pinned definition (A25)**: a run keeps a copy of the flow it started with, so editing a flow does
  not change runs in progress. A start may carry a key; the same key starts one run only.
- **Concurrency pools (A26)**: a cap per flow and named pools (`"pool": "claude", "limit": 2`), so a
  subscription is not hit by many sessions at once. A limit of 1 is a lock. Waiting steps queue in order.
- **Sessions**: fresh per step by default; `continue: <step>` resumes that step's session (Q14).
- **Templating**: `{{name}}` substitution of inputs and handoffs into prompt files; no logic.
- **Dry run**: prints the step order, settings and rendered prompts; no model call.
- **Prompt size stays visible**: a flow's prompts are measured and reported, like the kit's own
  prompts under `tests/test_prompt_sizes.py`.

Flows that are not bound to a ticket are possible: the intake chat, `audit` and `retro` are candidates.

### 3. Interaction (D7)

How a question reaches the owner:

1. the kit's `ask_user` tool (any harness with MCP);
2. the harness's own mechanism (Claude's question tool, ACP permission requests and forms, Codex
   approvals and questions), translated by the adapter into a `question` or `permission_request`;
3. a plain-text question: the turn ends without submitted output, so the step is `idle` and waits.

A request from a harness-native sub-agent appears in the parent step's conversation with the
sub-agent's name.

How the owner talks to a step:

- **In the UI**: a chat box per step. During a running turn a message is steered into the turn where
  the harness supports it; otherwise it is queued for the next turn, or sent now by interrupting. A
  steered message the harness drops is queued. Typing a reply while an approval waits declines the
  approval with that text as feedback.
- **In the harness** ("take over"): the kit parks the session, holds a lock, and the owner opens the
  native terminal UI on the same session in the worktree. On exit, the flow continues from that
  session (S6). Two processes never write one session at the same time.
- **From any agent session**: everything the UI does is also a CLI command (A24), so the owner's own
  harness session can list the inbox, answer, start or stop runs through the shell.

Waiting (A9): `live` waits a short time, then parks; `park` stops the process at once and resumes when
answered; `never` tells the agent to decide and record its assumption. A parked session may be
expensive to resume once the provider's prompt cache has expired; the kit then offers a fresh
session with portable context (S15).

Questions carry a kind and optional links; a choice may require a reason. An answer records who
answered and when. A question can be withdrawn.

### 4. Coordinator

**State (A16).** One SQLite file per environment (the standard library has `sqlite3`; the knowledge
base already uses it). Handling a command writes, in one transaction: the events it produces, the
changed current state, the command's receipt, and outbox rows for the side effects it requires.

- The decision part does no I/O. A worker carries out outbox rows after the transaction commits
  (start or resume a session, take a checkpoint, push, post a comment) and reports results back as
  new commands.
- Acknowledging a command means its intent is saved. Clients show start, progress and result from
  later events.
- A command sent twice (a retry after a lost connection) has one effect, by its receipt.
- Side effects are grouped in lanes by kind, so a harness call that hangs cannot delay a stop or a
  cleanup; within one run they stay in order.
- After a restart, effects tied to a harness process that no longer exists are retired, not replayed.
- Stored events must stay readable across kit upgrades.
- `state.json`, `cost.jsonl` and the stream logs remain as per-run exports for `report`, `log` and
  `retro`.

**Event stream.** Clients follow state over a server-sent event stream. Each event has a sequence
number; a reconnecting client sends the last one it applied and receives what it missed (the
standard `Last-Event-ID` mechanism). Rules for clients:

- one owner of reconnect attempts, with capped, jittered backoff;
- a healthy connection and fresh data are shown separately; cached state is readable offline but
  never shown as live;
- reconnecting never re-sends commands by itself; a retry is explicit and safe through receipts;
- listing runs does not keep their sessions loaded; only an open conversation subscribes to it.

**Human channel.** Two implementations: live (clients) and tracker (issue comments, as today). A
pause is answered by whichever responds first.

**Clients.**

- **`agent-kit ui`** (A2): board of tickets and runs, the conversation of a step, the inbox, answer
  forms, the diff per step, usage and limits, flow list and editor. All text escaped, as in
  `dashboard.py`. A starting step shows its real phase (launching, resuming, waiting for the model)
  only from signals the harness gives, never from a timer.
- **CLI** (A24): `agent-kit inbox`, `answer`, `runs`, `show`, `stop`, `resume`, `flow start|check`,
  `usage`. Each can print JSON.
- **Intake chat**: a planner session with a context pack from the knowledge base. Its output is draft
  tickets checked by `refine.check`; the owner edits and approves before anything is created.
- **Flow builder** (D6): a planner session drafts `flow.json` and prompt files; the script validates;
  the owner sees the diff and it is written after a yes (the `init --guided` pattern). A skill
  shipped with the kit teaches the owner's own agent the flow format, so a flow can also be written
  from any harness session. The UI adds a form per step.

### 5. Local and remote (D9)

One program, two placements (A13):

```
 laptop / phone                          environment (server, or the same laptop)
 +-----------+    SSH tunnel or VPN     +--------------------------------+
 |  browser  | <----------------------> | agent-kit serve  (localhost)   |
 |  or CLI   |  events out, commands in |  coordinator, flows, sessions  |
 +-----------+                          |  harness CLIs, worktrees, gh   |
                                        +--------------------------------+
```

- **`agent-kit serve`** is the coordinator as a long-running service. It keeps working when no client
  is connected; a client that returns catches up from the event stream. `agent-kit ui` on a laptop
  starts the same server and opens the page.
- **Service commands**: `agent-kit service install | status | restart | uninstall` set it up as a
  user service (systemd, launchd), so it survives logout and reboot.
- **Reaching it** (A14): the server listens on localhost. From outside, the owner forwards the port
  over SSH or joins the machine to a private network. `agent-kit ui --ssh <host>` can start or reuse
  the remote server and forward the port; it stops the remote server on exit only if it started it.
- **Client sessions** (A14): the environment issues its own sessions, also behind a tunnel.
  - A client is paired with a one-time link; the secret is exchanged once for a session and never
    stays in a URL or a log.
  - A session has scopes: `read` (follow runs), `operate` (answer, send, start, stop), `manage`
    (settings, harness logins, pairing). A pairing can only hand out scopes its creator holds, and
    exchange can narrow them, never widen.
  - Every call checks its scope; an open event stream grants nothing by itself.
  - Sessions are listed and revocable. Listings never return a usable secret.
  - `operate` is equal to running commands as the service's OS user; the UI says so when pairing.
- **Identity**: an environment has a stable id that does not depend on its address. A client checks
  the id before sending credentials to an address it remembered, and never downgrades from HTTPS to
  HTTP.
- **Versions**: a server can be older or newer than a CLI client; the server advertises its API
  version and features, and the client adapts or refuses with a clear message.
- **Everything a harness needs lives in the environment**: the clone and worktrees, `git` and `gh`
  credentials, the harness CLIs and their logins. A login can be completed from another device: the
  harness shows a link or a code, the owner approves it in a browser elsewhere (S10). Container mode
  is the recommended default on a server (A15).
- **Waiting when the owner is away**: interaction defaults to `park` on a server; a parked question is
  also posted through the tracker and, later, a notification hook (Q20).
- **Take over remotely**: SSH into the server and open the harness on the parked session; the UI shows
  the exact command (Q24).
- **Local and remote together**: two independent environments that share the repository and the
  tracker; claims keep a ticket in one of them (Q23).

### 6. Testing

- **Replay fixtures**: adapters are tested by replaying output recorded from the real harness through
  the real adapter and engine. The kit already stores stream logs per call, which are such recordings.
  Hand-written protocol messages are kept for failure paths a real harness cannot produce on demand.
- **One contract suite for all adapters**: lifecycle (start, turn, park, resume, stop), the adapter
  rules above, and fault cases. A new adapter passes the suite before it is offered.
- Tests still need no network, no harness CLI and no login (the project's rule).

## Config sketch

```json
"harnesses": {
  "claude":      {"type": "claude"},
  "claude-work": {"type": "claude", "config_dir": "~/.claude_work"},
  "codex":       {"type": "codex"},
  "opencode":    {"type": "acp", "command": ["opencode", "acp"]}
},
"agents": {
  "plan":      {"harness": "claude", "model": "opus"},
  "implement": {"harness": "codex",  "model": "<model>"},
  "review":    {"harness": "claude", "model": "sonnet", "fallback": "claude-work"}
},
"permissions": {"max": "accept-edits"},
"pools": {"claude": 2, "codex": 2}
```

## Phases

| # | Phase | Result |
|---|---|---|
| 0 | Spikes | The unknowns in `open-questions.md` settled; this page corrected |
| 1 | Harness layer, Claude adapter at parity | No behaviour change; sessions with events; the adapter contract suite and replay fixtures |
| 2 | Second harness, non-interactive | Review (read-only) on Codex; harness instances; usage accounting; credential stripping |
| 3 | Flow engine | Flow files, validation, handoffs through `submit_output`, pinned definitions; the default flow equals today's loop |
| 4 | Coordinator state and read-only UI | SQLite state with commands, receipts and outbox; event stream; board, conversations, usage |
| 5 | Interaction | Inbox, answers, approvals, chat with a step, steer, interrupt, park, take over; CLI parity; workspace checkpoints and undo |
| 5b | Remote placement | The server as a service on a remote machine: pairing and scopes, headless logins, tunnel helper, parked questions with notifications |
| 6 | Generic ACP adapter, interactive Codex | Any ACP agent by config; portable context for fallback between instances |
| 7 | Intake chat and flow builder | Tasks, epics and flows created in conversation; the flow-authoring skill |

Phase 3 carries the most risk (R4): `loop.py` moves under the engine one stage at a time, with its
tests unchanged.

## Taken from the references, and not taken

| Idea | Source | Status here |
|---|---|---|
| Steps with fresh sessions, typed handoffs, template prompts, checkpoint and resume | Flow runner | Taken (flow engine) |
| Execution stays in the environment; clients only control it | Coordinator | Taken (principle 2) |
| Commands, events, receipts and an outbox in one transaction | Coordinator | Taken in a small form (A16) |
| Capabilities instead of harness names; declare only what works | Coordinator | Taken (principle 3) |
| No emulated permission modes; honest guarantees | Coordinator | Taken (A18), with the ACP exception stated |
| Harness instances with separate accounts | Coordinator | Taken (A17) |
| Durable conversation, replaceable session, portable context | Coordinator | Taken (A20) |
| Workspace checkpoints as hidden refs | Coordinator | Taken (A21) |
| Output submitted through a tool call, with correction | Coordinator (its workflows) | Taken (A10) |
| Pools, start keys, pinned versions, question kinds | Coordinator (its workflows) | Taken (A25, A26) |
| Strict ACP in the generic adapter | Coordinator | Taken (A22) |
| Replay fixtures and an adapter contract suite | Coordinator | Taken (A23) |
| Own client sessions with scopes and one-time pairing | Coordinator | Taken in a small form (A14) |
| Background service commands; SSH helper that starts or reuses the server | Coordinator | Taken |
| Flows written as code in a general language | Both | Not taken: JSON files (A6, Q5) |
| A hosted connection service and cloud account for reaching machines without a tunnel; push notifications through it | Coordinator | Not taken: needs a hosted service (Q30) |
| Native desktop and mobile apps | Coordinator | Not taken: one web page |
| A token-bound proof key per client | Coordinator | Not taken while the server is localhost-only |
| An MCP endpoint for outside agents to control the server | Coordinator | Not taken: the CLI covers it (A24) |
| Agents delegating tasks to other agents at run time | Coordinator | Not taken: flows declare the agents (revisit later) |
| Linking environments so agents in one work in another | Coordinator | Not taken (Q23) |
| Triggers by schedule or webhook | Coordinator | Open (Q29) |
| Reading each harness's local history files to compute usage | Coordinator | Not taken: the kit counts what its own sessions report |
