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

## Differences from the reference coordinator

| Reference coordinator | Planned here |
|---|---|
| A general agent workspace: threads the user chats in, on any project | A ticket pipeline: flows with gates, review and a PR; chat is a way into a step |
| Workflows are an optional feature, written as code | Flows are the core, written as JSON and checked before a run |
| TypeScript server with a typed RPC layer, web, desktop and mobile apps | Python standard library; one web page and a CLI |
| Claude through the vendor's agent SDK; Codex through its app-server | Claude through the CLI's stream-json (stdlib only, S1, S2); Codex decided in S7 |
| Permission modes only as the harness enforces them; no emulation | The same rule (A18), plus the kit's own checks after each step, which the reference does not have |
| Reachable through a hosted connection service, private networks, SSH; client sessions with scopes and bound keys | SSH or a private network only; scoped sessions without bound keys (A14) |
| Usage from each harness's local history, pooled across machines | Usage from what the kit's own sessions report |
| Agents can delegate to other agents and other machines at run time | Agents and their order are declared in the flow |
| Any project folder; projects are not sandboxes | Git repositories with worktrees; optional container mode |

## Dangers

| Id | Danger | Severity | Mitigation |
|---|---|---|---|
| R1 | **Uneven guard, and a false sense of it.** The scope guard, Bash allowlist and test-skip rules rely on Claude Code hooks. Another harness may edit or run things the guard would have stopped. Answering a harness's permission requests from the kit's rules looks like a guard but is not one: the harness decides what it asks about. | High | State only guarantees the kit enforces itself (A18): container mode, the protected-files check, gates, ship. Offer only permission modes a harness enforces natively (A19). `doctor` and the PR show the guard level of each step's harness. |
| R2 | **Wrong billing.** An API key in the environment makes a CLI bill an API account instead of the subscription (against D3). | High | Strip model API keys from session environments; `doctor` fails in subscription mode when one is present. |
| R3 | **Unstable interfaces.** Codex app-server is labelled experimental; OpenCode's HTTP API has two generations; Claude's raw control messages are undocumented; ACP has a v2 preview. | High | Prefer documented, stable paths (stream-json, `exec --json`, ACP v1); record the tested and the minimum CLI versions per adapter and check them in `doctor`; replay fixtures per version (A23); adapters fail with a clear message on an unknown event. |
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
| R23 | **Repository hooks run agent-written code as the kit.** `git commit` and `git push` in the ship step run the repository's hooks; hook managers keep those scripts in the tree, where an agent can edit them. On a server this runs with the service's credentials. Found by comparison with the reference coordinator, which pushes with hooks off below full access unless a person approved a digest of their content. | High | To confirm in the codebase first (S12). Then: run the kit's own Git commands with hooks off, or only hooks whose content the owner approved; treat hook-manager directories as protected paths. |
| R24 | **Secrets in conversations.** With live answers the owner will paste tokens into a chat; they would land in the event store, the logs, handoffs and possibly the tracker. | Medium | A dedicated secret request (A28); the existing redaction (`inbox.py`) applied to stored events and to anything posted to the tracker. |
| R25 | **Parked sessions are expensive or gone.** After the provider's prompt cache expires, resuming re-reads the whole conversation at full price; a session may also be lost or cleaned up by the harness. | Medium | Measure (S15); after a set idle time continue in a fresh session with portable context (A20); the kit, not the harness, keeps the conversation. |
| R26 | **Work that outlives a turn.** Background commands and sub-agents report after the turn ended; a dev server the agent started dies when its harness process is parked or replaced, or stays running with no owner. | Medium | The adapter rules in `architecture.md` (settle every end path, route by sub-agent, report pending background work); check for listening processes before parking; the process registry (R10). |
| R27 | **The state store becomes a liability.** A SQLite file with events that must stay readable across upgrades, plus an outbox worker, is more machinery than JSON files; a bug there stops every run. | Medium | Keep it small: few tables, explicit schema version, migrations tested with stored fixtures; JSON exports remain the source for reports; a `doctor` check of the store. |
| R28 | **Portable context drops a constraint.** A new session built from a budgeted selection can miss an instruction given early in a long conversation. | Medium | Always include the original prompt and the step's inputs in full; mark the step as "continued with reduced context" in the UI and on the PR; never shorten the new message. |
| R18 | **The stdlib-only rule strains.** A web UI, an MCP server, a JSON-RPC client and a schema validator, all hand-written. | Medium | Keep each small and tested; revisit the rule only for the UI's client side (Q3). |
