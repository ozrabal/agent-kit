# Target architecture

A proposal, not built. Ids such as `D3`, `A7`, `Q5`, `S2`, `R4` point to
[decisions.md](decisions.md), [open-questions.md](open-questions.md) and [risks.md](risks.md).

## The usage flow (D1)

```
agent-kit ui
  1. intake chat        planner agent + knowledge base  -> draft tasks / epics
  2. review, improve    owner edits; script checks (criteria, size, Check: lines)
  3. create             tickets in the configured tracker
  4. run a flow         per ticket: plan -> implement -> quality -> review -> ship (PR)
  5. step in anywhere   answer questions, approve, chat with a step, take over in the harness
```

## What exists today and what it becomes

| Today | Becomes |
|---|---|
| `llm.py`: one-shot `claude -p`, prompt on stdin, stdin closed | Harness layer: live sessions on several harnesses |
| `stages.py`: fixed stage list, `loop.stages.add`, checkpoint rows, resume at the same head | Flow engine: declared steps with dependencies, branch, loop, parallel, ask |
| `loop.py` built-in stages (workspace, triage, plan, implement, questions, quality, ship) | Built-in step types that flows compose (A7); the default flow (A8) |
| `models.<role>: "sonnet"` | `agents.<role>: {harness, model, fallback}`; a plain string still works |
| Questions and plan approval as issue comments, read at the next poll | The same pause, answered live in the UI or through the tracker (A12) |
| `util.log` lines on stderr, `state.json`, stream logs | Plus one event log per run that the UI follows |
| `dashboard.py`: static HTML report | Stays; the live UI is a separate command |
| Guard through Claude Code hooks and `--allowedTools` | Plus the kit answering permission requests itself, for every harness |

## Layers

```
        +---------------------------------------------------+
        |  UI  (agent-kit ui: local web page, event stream) |
        +--------------------------+------------------------+
                                   | events / answers
        +--------------------------+------------------------+
        |  Coordinator: event log, inbox of waiting steps,  |
        |  human channel (live UI | tracker comments)       |
        +--------------------------+------------------------+
        |  Flow engine: flow.json -> ordered steps,         |
        |  checkpoints, handoffs, built-in safety steps     |
        +--------------------------+------------------------+
        |  Harness layer: Session (events, send, answer,    |
        |  interrupt, park/resume) + policy (allowlist)     |
        +------+----------------+----------------+----------+
               |                |                |
          claude CLI        codex CLI       any ACP agent
        (stream-json)    (exec / ACP)     (JSON-RPC on stdio)
```

### 1. Harness layer

One interface for every harness. A `Session` belongs to one step.

- **Events out** (normalised): `text`, `tool_call`, `tool_result`, `permission_request`, `question`,
  `usage`, `turn_end`, `result`, `error`.
- **Calls in**: `send(text)`, `answer(request_id, value)`, `interrupt()`, `park()` (stop the process, keep
  the session id), `resume(session_id)`.
- **States**: `running`, `waiting_answer`, `waiting_permission`, `idle` (turn ended, no handoff yet),
  `parked`, `done`, `failed`.
- **Capabilities**, declared per adapter: `schema` (structured output), `resume`, `questions`,
  `permissions`, `interrupt`, `steer` (input into a running turn), `usage`, `cost`, `lean_prompt`
  (replace the system prompt), `takeover` (open the session in the native TUI). `doctor` refuses a role
  whose harness lacks a capability the role needs.

Adapters:

| Adapter | Transport | Notes |
|---|---|---|
| `claude` | `claude -p` with stream-json output, and stream-json input for multi-turn | Parity with today first. Permissions through a prompt tool served by the kit (S2). |
| `codex` | `codex exec --json`, resume by session id | Non-interactive steps (A5). Reports tokens, not dollars. |
| `acp` | JSON-RPC 2.0, one message per line on stdio | Generic: the config gives the command (D4). Covers OpenCode natively and Codex through its adapter. |

Harness-neutral pieces in this layer:

- **Policy.** A permission request from any harness is first answered by the kit's own rules
  (`allowlist.py`, `guardrules.py`, `protect.py`). Only what the rules do not decide reaches the owner.
- **`ask_user` tool.** The kit runs a small MCP server (stdlib) with one tool that blocks until the owner
  answers. Every harness that supports MCP can use it (S4).
- **Environment.** `agentenv.py` strips model API keys in subscription mode, so no CLI silently bills an
  API account (D3). `doctor` warns when one is set.
- **Usage accounting.** Tokens and turns per step are the caps; dollars are an estimate from a price
  table in config where the harness reports none (Q11).

### 2. Flow engine

A flow is a folder: `flow.json` and `prompts/*.md` (A6).

```json
{"name": "ticket", "version": 1,
 "input": {"ticket": "string"},
 "steps": {
   "plan":      {"type": "prompt", "agent": {"harness": "claude", "model": "opus"},
                 "prompt": "prompts/plan.md", "tools": "read", "output": "plan",
                 "interaction": "live"},
   "approve":   {"type": "ask", "after": ["plan"], "show": ["plan"]},
   "implement": {"type": "prompt", "agent": {"harness": "codex"}, "after": ["approve"],
                 "uses": ["plan"], "prompt": "prompts/implement.md"},
   "quality":   {"type": "builtin", "after": ["implement"]},
   "review":    {"type": "prompt", "agent": {"harness": "claude", "model": "sonnet"},
                 "after": ["quality"], "tools": "read", "output": "findings"},
   "fix":       {"type": "loop", "after": ["review"], "until": "findings.blocking == 0",
                 "max": 3, "steps": ["implement.continue", "quality", "review"]},
   "ship":      {"type": "builtin", "after": ["fix"]}}}
```

The example shows the intended shape only; the exact keys are settled when the engine is built.

| Step type | Does | Maps to today |
|---|---|---|
| `prompt` | One agent session with a prompt file, settings and an optional typed output | implement, plan, review, added `prompt` stages |
| `script` | A command; exit 0 passes | gates, autofix, added `run` stages |
| `branch` | Picks the next step from an exit code or a handoff field | review skip / light / full in `loop.py` |
| `loop` | Repeats steps until a condition, with a cap | fix rounds |
| `parallel` | Runs steps at once (read-only at first, A11) | review perspectives |
| `ask` | Pauses for the owner: approval, choice or free text | plan approval, questions |
| `builtin` | A kit step with its safety rules: `workspace`, `triage`, `quality`, `ship` | `loop.py` stages |
| `terminal` | Ends the flow with a status | done / blocked / needs a human |

Rules of the engine:

- **Validation before any token is spent**: cycles, unknown steps, missing prompt files, a role its
  harness cannot serve, a code-changing flow without the mandatory steps (A7). Reported by `doctor` and
  by `flow check`.
- **Handoffs**: a step's output is JSON checked against its schema (a small stdlib validator) and saved
  per step. Later steps receive only what they name in `uses`. Text that came from outside (issue
  bodies, PR comments, model output about them) stays wrapped as untrusted data (`untrusted.py`).
- **Checkpoints**: one row per step in `state.json` as today, plus the handoff file. A crashed run
  resumes after the last finished step; a `builtin` step keeps its "same head" replay rule.
- **Sessions**: fresh per step by default; `continue: <step>` resumes that step's session (Q14).
- **Templating**: `{{name}}` substitution of inputs and handoffs into prompt files; no logic in templates.
- **Dry run**: prints the step order, settings and rendered prompts; no model call.
- **Prompt size stays visible**: a flow's prompts are measured and reported, like the kit's own
  prompts under `tests/test_prompt_sizes.py`.

Flows that are not bound to a ticket are possible: the intake chat, `audit` and `retro` are candidates.

### 3. Interaction (D7)

How a question reaches the owner:

1. the kit's `ask_user` tool (any harness with MCP);
2. the harness's own mechanism (Claude `AskUserQuestion`, ACP permission requests and forms, Codex
   approvals), translated by the adapter into a `question` or `permission_request` event;
3. a plain-text question: the turn ends without a valid handoff, so the step is `idle` and waits (A10).

How the owner talks to a step:

- **In the UI**: a chat box per step. A message during a running turn is queued until the turn ends, or
  sent now by interrupting (or by steering, where the harness supports it).
- **In the harness** ("take over"): the kit parks the session, holds a lock, and opens the native TUI on
  the same session in the worktree. When the owner exits, the flow continues from that session (S6).
  Two processes never write one session at the same time.

Waiting (A9): `live` waits a short time, then parks; `park` stops the process at once and resumes when
answered; `never` tells the agent to decide and record its assumption. Several steps may wait at once,
so the coordinator keeps one inbox of everything that needs the owner.

### 4. Coordinator and UI

- **Event log**: every session event, step result and question is appended to
  `.agent/runs/<n>/events.jsonl`. The UI is one reader; a later terminal view could be another.
- **Human channel**: an interface with two implementations, live (UI) and tracker (issue comments, as
  today). A pause is answered by whichever responds first.
- **`agent-kit ui`** (A2): board of tickets and runs, the live stream of a step, the inbox, answer
  forms, the diff, usage, flow list and editor. Bound to localhost, random token; remote use in section 5. All text escaped,
  as in `dashboard.py`.
- **Intake chat**: a planner session with a context pack from the knowledge base. Its output is draft
  tickets checked by `refine.check`; the owner edits and approves before anything is created.
- **Flow builder** (D6): a planner session drafts `flow.json` and prompt files; the script validates;
  the owner sees the diff and it is written after a yes (the `init --guided` pattern). The UI adds a
  form per step for harness, model, tools, interaction and prompt.

### 5. Local and remote (D9)

One program, two placements (A13):

```
 laptop / phone                          server (or the same laptop)
 +-----------+    SSH tunnel or VPN     +--------------------------------+
 |  browser  | <----------------------> | agent-kit serve  (localhost)   |
 |  or CLI   |   events out, answers in |  coordinator, flows, sessions  |
 +-----------+                          |  harness CLIs, worktrees, gh   |
                                        +--------------------------------+
```

- **`agent-kit serve`** is the coordinator as a long-running service: it runs flows, owns the harness
  processes and keeps the event logs. It keeps working when no client is connected. `agent-kit ui`
  on a laptop starts the same server and opens the page.
- **Clients** only read events and send answers, messages and commands (start, park, stop). The API
  is plain HTTP with a server-sent event stream, so the web page and a CLI client
  (`agent-kit --server <url> status`) use the same calls.
- **Reaching it** (A14): the server listens on localhost. From outside, the owner forwards the port
  over SSH or joins the machine to a private network. The kit ships no public login (R19).
- **Everything a harness needs lives on the server**: the repository clone and worktrees, `git` and
  `gh` credentials, the harness CLIs and their subscription logins (S10). Container mode is the
  recommended default there (A15).
- **Waiting when the owner is away**: interaction defaults to `park` on a server; a parked question is
  also posted through the tracker and, later, a notification hook (Q20). The answer can come from the
  UI or from an issue comment.
- **Take over remotely**: SSH into the server and open the harness on the parked session; the UI shows
  the exact command (Q24).
- **Local and remote together**: two independent installs that share the repository and the tracker;
  claims keep a ticket on one machine (Q23).

This adds one phase: after the read-only UI works locally, run the same server as a service on a
remote machine (login of each harness, tunnel, notifications), before any work on remote-only features.

## Config sketch

```json
"harnesses": {
  "claude":   {"type": "claude"},
  "codex":    {"type": "codex"},
  "opencode": {"type": "acp", "command": ["opencode", "acp"]}
},
"agents": {
  "plan":      {"harness": "claude", "model": "opus"},
  "implement": {"harness": "codex",  "model": "<model>"},
  "review":    {"harness": "claude", "model": "sonnet", "fallback": "codex"}
}
```

## Phases

| # | Phase | Result |
|---|---|---|
| 0 | Spikes S1 to S9 | The unknowns settled; this page corrected |
| 1 | Harness layer, Claude adapter at parity | No behaviour change; sessions are live objects with events |
| 2 | Second harness, non-interactive | Review (read-only) on Codex; usage accounting; API-key guard |
| 3 | Flow engine | Flow files, validation, handoffs; the default flow equals today's loop |
| 4 | Event log and read-only UI | Board, live stream, usage |
| 5 | Interaction | Inbox, answers, approvals, chat with a step, interrupt, park, take over |
| 5b | Remote placement | The same server as a service on a remote machine: headless logins, tunnel, parked questions with notifications |
| 6 | Generic ACP adapter | Interactive Codex; any ACP agent by config |
| 7 | Intake chat and flow builder | Tasks, epics and flows created in conversation |

Phase 3 carries the most risk (R4): `loop.py` moves under the engine one stage at a time, with its
tests unchanged.
