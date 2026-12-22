# Open questions and needed clarifications

`Q<n>`: for the owner to decide. `S<n>`: technical unknowns that a spike (a small throwaway test)
must settle before the design is fixed. Answered items move to [decisions.md](decisions.md) or
[research.md](research.md).

## For the owner

| Id | Question | Recommendation | Blocks |
|---|---|---|---|
| Q1 | Web UI, terminal UI, or both? Asked twice, not answered yet. | Local web page (A2). A terminal view could come later as a second client of the same event stream. | UI phase |
| Q2 | Refactor in place with today's loop kept as the default flow, or a new major version that may break config? | Refactor, config backwards compatible (plain strings in `models.*` still accepted). | Flow engine |
| Q3 | Does "standard library only" stay? May the UI ship plain JavaScript and CSS files as package data? | Keep the rule for Python; allow JS/CSS without a build step. | UI phase |
| Q4 | Is an optional Node (or downloaded binary) adapter acceptable for Codex over ACP? | Yes, optional: without it Codex is limited to non-interactive steps, or to the experimental app-server. | Codex interactivity |
| Q5 | Flow format: JSON (A6), or Python files for more power? | JSON. A Python flow file is code that runs with the kit's rights and is hard for a builder to edit. | Flow engine |
| Q6 | Which steps are mandatory in every flow that changes code? | Protected-files check, gates and the built-in ship step always; review may be configurable but its absence is shown on the PR. | Flow engine |
| Q7 | When a question is not answered, how long does a step wait live before it parks? Should parked questions also be posted to the issue? | A few minutes live, then park; post to the tracker when the flow is ticket-bound. | Interaction |
| Q8 | Is parallel editing needed (several implementers at once on one task)? | Not at first: it needs a worktree per step and a merge step. | Flow engine |
| Q9 | Where do flows live: per project (`.agent/flows/`), per user (`~/.agent-kit/flows/`), shipped with the kit, or all three? | All three, project wins; shipped flows are read-only defaults. | Flow engine |
| Q10 | Where are tasks and epics created by the intake chat stored: GitHub issues, the Markdown backlog, or the configured tracker? Do epics need a new concept, or are they a parent issue with "Blocked by" children? | The configured tracker; an epic is a parent issue whose children carry the existing key scheme (`E18-01`). | Intake chat |
| Q11 | With subscriptions, what should budgets limit: estimated dollars, tokens, turns, or the plan's usage window? | Tokens and turns as the hard caps; dollars shown as an estimate only. | Harness layer |
| Q12 | When a subscription limit is reached mid-flow: stop and wait, or fall back to another harness for that role? | Configurable `fallback` per role; default is stop and report. | Harness layer |
| Q13 | ~~Is the UI localhost only, or reachable from another device?~~ Answered 2026-12-22 by D9: remote control is required. How it is reached: Q18. | | |
| Q14 | May a step keep its session across steps (e.g. fix rounds continuing the implement session), or is every step a fresh session as in the reference flow runner? | Both: fresh by default, `continue: <step>` where declared. The kit's fix rounds rely on a continued session. | Flow engine |
| Q15 | In "take over in the harness", may the owner's manual edits and commands bypass the kit's Bash allowlist? | Yes, the owner is trusted; the protected-files check and gates still run afterwards. | Interaction |
| Q16 | Should this work be planned as a third issue roadmap in this repository? | Yes, after Q1 to Q5 are answered and the spikes are done. | Planning |
| Q17 | Is OpenCode wanted soon, and with which subscription-backed provider? A Grok CLI: which one? | Decide when the ACP client exists; neither is needed for the first phases. | Later harnesses |
| Q18 | How is the remote server reached: SSH tunnel, a private network (VPN), or a public URL behind a reverse proxy with its own login? | SSH tunnel or VPN (A14). A public URL only behind an existing access proxy, never the kit's own login. | Remote |
| Q19 | One owner, or several people controlling the same server (roles, who may approve)? | One owner. Several users is a separate design. | Remote |
| Q20 | How should the server tell the owner that something waits: tracker comments (work today), a webhook, e-mail, a push service? | Tracker comments first; one generic webhook later. | Remote, interaction |
| Q21 | What is the server: the owner's own VPS, a home machine, a cloud VM started per run? May it use container mode by default? | A long-lived machine the owner controls, container mode on. | Remote |
| Q22 | Must control work from a phone? | If yes, this settles Q1 for the web UI (a terminal UI over SSH works from a laptop only in practice). | UI phase |
| Q23 | Should a local agent-kit be able to send work to the remote one (start a flow there, follow it here), or are they two independent installs that share the repository and tracker? | Independent installs first; the existing claims (`claims.py`) already stop two machines taking one ticket. | Remote |
| Q24 | Remote "take over in the harness": is SSH into the server (with `tmux`) enough, or is a terminal inside the web UI needed? | SSH; the UI shows the command to run. A web terminal is a large addition (no WebSocket support in the stdlib). | Remote, interaction |

## Spikes (technical unknowns)

| Id | Unknown | How to settle | If it fails |
|---|---|---|---|
| S1 | Claude: can one `claude -p --input-format stream-json` process take several user turns written by a stdlib client, and how is a running turn interrupted? The raw interrupt message is undocumented. | Small script against the sandbox. | One process per turn with `--resume` (works today). |
| S2 | Claude: does `--permission-prompt-tool` (an MCP tool served by the kit) receive every permission request, and what is its input schema? Can it carry `AskUserQuestion` answers? | Stdlib MCP server with one tool; log what arrives. | Use the kit's own `ask_user` tool for questions; keep `--allowedTools` for permissions. |
| S3 | Codex: do `codex exec` and the ACP adapter use the ChatGPT subscription login without an API key? What does `exec` do when an action needs approval? | Run both logged in with the subscription, with no key in the environment. | Codex stays on the sandbox policy with no approvals. |
| S4 | A blocking MCP tool call (`ask_user`): how long may it block in Claude Code and in Codex before the harness times it out, and can the limit be raised? | Tool that sleeps for increasing times. | Short live wait, then end the turn and park (A9). |
| S5 | Does "no valid handoff means waiting" (A10) hold in practice, or do models end turns without a handoff for other reasons (turn limits, refusals)? | Run the existing prompts through the rule in the sandbox. | A separate explicit `done` signal per step. |
| S6 | Take-over: after the kit's process stops, does `claude --resume <id>` / `codex resume <id>` open the same session in the terminal, and can the kit continue it afterwards with the settings passed again? | Manual test in the sandbox clone. | Take-over only between steps, not inside one. |
| S7 | ACP: is a stdlib client of about 300 lines enough for prompts, updates, permission requests, cancel and session load against one real agent? | Write it against the Codex adapter. | Use `codex app-server` natively and defer generic ACP. |
| S8 | Structured output without schema support: how often does a model on an ACP agent return invalid JSON for the review schema, and does one retry fix it? | Bench run with the sandbox evals. | Restrict schema-bearing roles to harnesses that support schemas. |
| S10 | Headless login: does `claude setup-token` give a server a working subscription session for `claude -p`, and how does Codex log in with a ChatGPT subscription on a machine without a browser? How long do the tokens last? | Try both on a server or in a clean container. | That harness runs only on machines with an interactive login. |
| S11 | Do the subscription terms allow unattended use from a server? | Read the current terms of each provider (R6). | Keep that provider's roles on the local machine. |
| S9 | Usage reporting: which harnesses report tokens per turn, and is anything reported about the subscription's remaining window? | Read the result events during S1, S3, S7. | Count turns only. |
