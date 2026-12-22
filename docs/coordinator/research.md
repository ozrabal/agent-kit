# Research findings

Facts about the harnesses and protocols, gathered from their official documentation on 2026-12-21.
**Verified** means read in a primary source on that date; nothing here was tested by running it yet.
**Unverified** means not found in a primary source, or only inferred. New findings are added with
their date; a corrected fact keeps a note of what it replaced.

## Claude Code (`claude` CLI)

Sources: code.claude.com/docs/en/ `headless`, `cli-reference`, `sessions`, `permission-modes`, `hooks`,
`mcp`, `errors`, and `agent-sdk/` `streaming-output`, `streaming-vs-single-mode`, `user-input`, `typescript`.

| Fact | Status |
|---|---|
| `claude -p --output-format stream-json --verbose` emits `system` (first: `init`), `assistant`, `user`, `result` events; `--include-partial-messages` adds `stream_event` text deltas. | Verified |
| `--input-format stream-json` accepts user messages as lines: `{"type":"user","message":{"role":"user","content":"..."},"parent_tool_use_id":null}`; several turns in one process; wait for `result` before the next message. | Verified in the SDK docs; that the bare CLI accepts the line as written is unverified (S1) |
| The raw stdin message that interrupts a running turn. | Unverified (S1) |
| `--permission-prompt-tool mcp__<server>__<tool>`: the tool returns one text block, `{"behavior":"allow"}` (optionally with `updatedInput`) or `{"behavior":"deny","message":"..."}`. | Verified; the input the tool receives is unverified (S2) |
| The SDK's `canUseTool` callback receives permission requests, including `AskUserQuestion`; answers go back as `updatedInput` with `questions` and `answers`. | Verified for the SDK; the raw `control_request` / `control_response` messages are unverified |
| `AskUserQuestion`: 1 to 4 questions, 2 to 4 options each; not available in subagents; removed or denied when nothing can answer. | Verified |
| Permission modes: `default`, `acceptEdits`, `plan`, `auto`, `dontAsk`, `bypassPermissions`. In `-p`, a call that is not allowed is denied unless a rule, hook or prompt tool allows it. | Verified |
| Sessions: `--session-id <uuid>`, `--resume <id>`, `--continue`, `--fork-session`. A `-p` session can be opened in the terminal with `claude --resume <id>` and the reverse. `-p` sessions are hidden from the picker, so the ids must be stored. | Verified |
| Resume does not restore `--mcp-config`, `--allowedTools`, `--tools`, `--add-dir`, `--settings`; pass them again. | Verified |
| Two processes writing one session can lose messages. The transcript file format is internal. | Verified |
| `result` reports `session_id`, `num_turns`, `total_cost_usd` (an estimate), `usage`, `permission_denials`, `is_error`, `subtype`. | Verified |
| Hooks: `PreToolUse` can allow, deny, ask or defer; `Notification` signals a waiting permission prompt or an idle session; `Stop` can continue the turn. | Verified; some output schemas unverified |
| The CLI uses the subscription login from `claude auth login`; `claude setup-token` creates a long-lived token for non-interactive use. | In use by the kit today |

## Codex CLI

Sources: learn.chatgpt.com/docs/ `non-interactive-mode`, `cli/reference`, `app-server`.

| Fact | Status |
|---|---|
| `codex exec` flags: `-m`, `--json`, `-s read-only\|workspace-write\|danger-full-access` (default read-only), `-C`, `--output-schema <file>`, `-o <path>`, `--ephemeral`; the prompt as an argument or on stdin with `-`. | Verified |
| `--json` events: `thread.started` (with the thread id), `turn.started`, `turn.completed`, `turn.failed`, `item.*`, `error`. | Verified |
| Resume: `codex exec resume <SESSION_ID> "<prompt>"` or `--last`. | Verified |
| Usage: tokens only (`input_tokens`, `cached_input_tokens`, `output_tokens`, `reasoning_output_tokens`) on `turn.completed`; no dollar cost. | Verified |
| `exec` has no documented way to take input or answer approvals during a run. What it does when an action needs approval. | First part verified; second unverified (S3) |
| `codex app-server`: JSON-RPC on stdio, labelled experimental. Methods `thread/start`, `thread/resume`, `turn/start`, `turn/steer` (input into a running turn), `turn/interrupt`; the server asks for command, file-change and permission approvals and for user input. | Verified; the exact approval response shape is unverified |
| `codex mcp-server` has been removed in favour of the app-server. | Verified |
| `exec` and the app-server use the ChatGPT subscription login. | Unverified (S3) |
| An official SDK for Python. | Not found |

## OpenCode

Sources: opencode.ai/docs/ `cli/commands`, `server`, `acp`.

| Fact | Status |
|---|---|
| `opencode run "<prompt>"` with `--model provider/model`, `--continue`, `--session`, `--format json`, `--agent`; no input during a run. | Verified; the JSON event schema is unverified |
| `opencode serve`: HTTP API with sessions, prompts, an event stream, permission replies and question "forms". Two API generations are documented, with different paths and auth variables. | Verified; details depend on the version |
| `opencode acp`: ACP version 1 on stdio; sessions, permission requests, questions as forms, cancel; one prompt at a time per session. | Verified |
| Which subscription-backed providers it can use, and under what terms. | Unverified (Q17, R6) |

## Agent Client Protocol (ACP)

Source: agentclientprotocol.com.

| Fact | Status |
|---|---|
| JSON-RPC 2.0 over stdio, one message per line; the client starts the agent as a subprocess. | Verified |
| Client calls: `initialize`, `session/new`, `session/prompt`, optional `session/load`, `session/resume`, `session/set_mode`; notification `session/cancel`. | Verified |
| Agent calls: `session/request_permission` (options of kind `allow_once`, `allow_always`, `reject_once`, `reject_always`), optional file and terminal methods, `elicitation/create`; notification `session/update` (message chunks, tool calls). | Verified; field nesting to be checked against the schema |
| A client that advertises no file or terminal capabilities need implement only the permission request. | Verified |
| Native agents include OpenCode, Gemini CLI and Copilot CLI; Claude and Codex have adapters (the Claude adapter wraps the Agent SDK; a Codex adapter exists). | Verified |
| Usage reporting is a draft and differs between agents; a v2 preview exists. | Verified |
| A stdlib client of about 300 lines is enough. | Estimate, untested (S7) |
| A Grok CLI with ACP support or a subscription login. | Not researched (Q17) |

## The reference flow runner

Read on 2026-12-21: its README, one example flow and its resume document.

| Fact | Status |
|---|---|
| A flow is a graph of steps (`prompt`, `script`, `branch`, `parallel`, `loop`, `ask`, `terminal`) passing typed JSON handoffs; each prompt step has a fresh session; prompts are template files. | Verified |
| Every step is checkpointed with an atomic write; finished steps are never run again on resume; a step that was running when the process died is run again. | Verified |
| It drives one harness on the subscription and refuses to route to a paid API account silently. | Verified |
| It has no start-of-step callback and no flow composition. | Verified |
| The detailed reference of its step types. | Not read (the section could not be retrieved) |

## Other coordinators (prior art)

| Finding | Status |
|---|---|
| An editor's agent panel hosts external agents as subprocesses over ACP (structured protocol). | Verified |
| A terminal manager runs each agent in its own tmux session and git worktree (terminal screens, no structured events). | Verified |
| A kanban-style coordinator with per-task workspaces, diff review and PRs across about ten agents; its README says it is being retired. | Verified; how it drives agents is unverified |

Two approaches exist: wrapping the terminal of each harness (simple, everything the harness can do, but
no structured events to build a UI or a policy on), and structured protocols (what this design uses).
"Take over in the harness" gives the first approach where it is wanted.

## Remote operation (2026-12-22)

Not researched in primary sources yet; these are the starting points.

| Fact | Status |
|---|---|
| `claude setup-token` creates a long-lived subscription token for machines without an interactive login. | Known from use; lifetime and limits unverified (S10) |
| How Codex logs in with a ChatGPT subscription on a machine without a browser. | Unverified (S10) |
| Whether each provider's subscription terms allow unattended use from a server. | Unverified (S11) |
| The Python standard library has HTTP serving, server-sent events (plain HTTP) and TLS (`ssl`), but no WebSocket implementation. | Verified (stdlib) |
| The kit already supports part of remote control: questions and plan approvals are answered as issue comments from any device, `run --wait` polls for them, and `claims.py` keeps one ticket on one machine. | Verified in the codebase |

## Findings from the codebase (2026-12-21)

- `llm.claude()` is the only LLM caller; `LocalRunner` writes the prompt and closes stdin, so a running
  session cannot receive input. The `Runner` abstraction (local, container) can stay under the adapters.
- The loop passes Claude-specific options: `schema` (8 call sites), `tools` (8), `lean`/`system` (7),
  `stream_log` (3), `budget`, `effort`, `max_turns`, `allow`, `permission_mode`, `resume`, `persist`.
  Each becomes either a common session setting or a capability.
- `stages.py` already has ordered stages, results `done` / `review` / `blocked`, a checkpoint row per
  stage and replay at the same worktree head; `loop.stages.add` already takes a command or a prompt.
- `questions.py` and `plan.py` already model structured questions with options and a recommended
  answer; only the channel (issue comments) is asynchronous.
- `doctor` accepts a Claude key in the environment as valid auth today; under D3 that becomes a warning.
