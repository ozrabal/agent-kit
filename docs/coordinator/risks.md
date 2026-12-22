# Differences and dangers

## Differences from agent-kit today

| Area | Today | With the coordinator | Consequence |
|---|---|---|---|
| Design rule | Scripts do everything without judgment; the LLM only implements, fixes, reviews, summarises | Chats (intake, flow builder, conversations with steps) add LLM use | The rule needs rewording: scripts still own order, checks and safety; chat is opt-in and its token use is shown |
| Session model | One-shot process per call | Long-lived sessions with states | More code paths: timeouts, parked sessions, orphaned processes |
| Human in the loop | Asynchronous, through issue comments | Live, plus the tracker | Two channels to keep consistent |
| Harness | Claude Code only | Several, with different abilities | Features become capabilities; some roles cannot run everywhere |
| Guard | Claude Code hooks and `--allowedTools` | Kit policy on permission requests, per harness | Coverage differs per harness (R1) |
| Cost | Dollar budget per call, ticket and run | Tokens and turns; dollars estimated | Budget config and reports change (Q11) |
| Structure of a ticket run | Fixed stages in code | A flow file | Behaviour can differ per project; harder to support (R5) |
| Process shape | A CLI that runs and exits | Also a long-running server with a UI, on the owner's machine or a remote one | New attack surface (R9, R19), lifecycle to manage |
| Repeatability | The same ticket runs the same steps | A conversation can change what a step does | Runs are less reproducible (R7) |
| Dependencies | `git`, `gh`, `claude` | Plus `codex`, optional adapters and other CLIs | More to check in `doctor`; versions drift (R3) |

## Differences from the reference flow runner

| Reference flow runner | Planned here |
|---|---|
| One harness | A harness and model per step |
| Flow defined in code with a schema library | JSON flow file, stdlib validator |
| Every step is a fresh session | Fresh by default; a step may continue another's session |
| `ask` is the only human step | Any step can ask or be talked to |
| No sub-flows | Built-in steps act as fixed sub-flows; general composition not planned yet |
| Generic prompts-to-artifacts | Bound to tickets, worktrees, gates and PRs, with safety steps that cannot be removed |

## Dangers

| Id | Danger | Severity | Mitigation |
|---|---|---|---|
| R1 | **Uneven guard.** The scope guard, Bash allowlist and test-skip rules rely on Claude Code hooks. Another harness may edit or run things the guard would have stopped. | High | Kit policy answers permission requests for every harness; container mode for harnesses with weak permission control; the protected-files check and gates run after every editing step regardless; `doctor` shows the guard level per harness. |
| R2 | **Wrong billing.** An API key in the environment makes a CLI bill an API account instead of the subscription (against D3). | High | Strip model API keys from session environments; `doctor` fails in subscription mode when one is present. |
| R3 | **Unstable interfaces.** Codex app-server is labelled experimental; OpenCode's HTTP API has two generations; Claude's raw control messages are undocumented; ACP has a v2 preview. | High | Prefer documented, stable paths (stream-json, `exec --json`, ACP v1); record the tested CLI versions; adapters fail with a clear message on an unknown event. |
| R4 | **The loop refactor breaks safety.** `loop.py` (2,600 lines) holds many invariants: trust check, protected files before review, injection stops, spend caps, claims. | High | Move one stage at a time; keep the existing tests unchanged as the parity check; no behaviour change in the same PR as a move. |
| R5 | **A flow weakens the process.** A custom flow drops review or gates, or passes untrusted text into a prompt unwrapped. | High | Mandatory built-in steps for code-changing flows (A7); the engine wraps external text, not the flow author; the PR states which checks the flow ran. |
| R6 | **Subscription terms.** A provider may not allow its subscription login in third-party harnesses or in heavy automated use, and may change this. | Medium | Each model family only through its own vendor's CLI (A4); re-check the terms before adding a harness; keep unattended volume modest. Unattended use from a server makes this more likely to matter (S11). *The current terms were not re-verified during this analysis.* |
| R7 | **Less repeatable runs.** Interactive conversation changes a step's result; a take-over session leaves fewer traces. | Medium | Log every message and answer in the event log; validate the handoff after any conversation; mark steps that were taken over on the PR. |
| R8 | **Prompt injection through new paths.** Handoffs carry model output between harnesses; a chat may quote issue or PR text. | High | Treat handoffs derived from external text as untrusted; keep the `injection` report in schemas; the intake and builder chats create nothing without the owner's yes. |
| R9 | **The control server.** A UI that can answer permission requests and send prompts is a way to run commands on the machine. | High | Bind to localhost, also on a remote server (A14); random token; check the `Origin` header. |
| R10 | **Waiting sessions.** Tool-call timeouts, a closed laptop or a crashed UI leave a step hanging, or a process running with no owner. | Medium | Short live wait, then park; a process registry cleaned at start; parked steps resume by session id. |
| R11 | **Session conflicts.** The kit and a native TUI write the same session, or two machines run the same ticket. | Medium | A lock around take-over; one writer per session; the existing claims for machines. |
| R12 | **No hard cost stop.** Without `--max-budget-usd` equivalents, a harness can use a large share of the subscription window in one step. | Medium | Turn and token caps enforced by the kit between turns; a time limit per step; stop on a limit-reached error and report or fall back (Q12). |
| R13 | **Structured output varies.** Roles that need a schema (review, plan verdicts) get invalid JSON from harnesses without schema support. | Medium | Capability check in `doctor`; validate and retry once; otherwise the step fails visibly. |
| R14 | **Lowest common denominator.** One interface hides useful features of each harness, or grows until it is three adapters with nothing shared. | Medium | A small core interface plus optional capabilities; take-over gives access to everything a harness can do. |
| R15 | **Scope.** This is several projects at once: harness layer, flow engine, UI, interaction, builder. | High | The phases in `architecture.md`; each phase is useful alone; spikes before commitments. |
| R16 | **Token use grows unseen.** The `ask_user` tool, extra context for chats and per-step fresh sessions (no shared cache) add tokens. | Medium | Keep the rule that a change adding a call or growing a prompt says why; show usage per step in the UI and report. |
| R17 | **Context loss between steps.** Fresh sessions on different harnesses do not share what the previous step learned. | Medium | Typed handoffs and the knowledge-base context pack per step; `continue` where a shared session matters. |
| R19 | **Remote control exposed.** (D9) A coordinator reachable from the network lets whoever gets in run commands, push code and spend the subscriptions. | High | No public listener and no home-made login: SSH tunnel or VPN only (A14); every answer and command in the event log; a kill switch that parks all sessions. |
| R20 | **Credentials on a server.** The server holds long-lived subscription tokens and a GitHub token; a prompt-injected agent or a break-in can read or misuse them. | High | Container mode by default (A15); `agentenv.py` keeps secrets out of sessions; a GitHub token limited to the needed repositories; tokens in a file only the service user reads. |
| R21 | **Nobody is watching.** Remote runs are unattended more often: questions wait for hours, a looping step burns the subscription window, a stuck process stays up. | Medium | `park` as the default interaction on a server; notifications (Q20); turn, token and time caps (R12); the process registry (R10) cleaned by the service at start. |
| R22 | **Two installs disagree.** The local and the remote agent-kit work on the same repository with different flow or config versions. | Medium | Flows and config are committed and read from the base branch; claims keep one ticket on one machine; the run records the kit and flow versions. |
| R18 | **The stdlib-only rule strains.** A web UI, an MCP server, a JSON-RPC client and a schema validator, all hand-written. | Medium | Keep each small and tested; revisit the rule only for the UI's client side (Q3). |
