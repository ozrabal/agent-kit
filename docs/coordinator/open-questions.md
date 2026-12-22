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
| Q25 | Is a SQLite state file per environment acceptable (A16), or must all state stay in plain JSON files? | SQLite for live coordination; the JSON files stay as exports, so `report`, `log` and `retro` keep working. | Coordinator |
| Q26 | Do you want several accounts on one harness (for example two Claude subscriptions) from the start? | Design for it (A17); configure one account each at first. | Harness layer |
| Q27 | What is the default permission ceiling for a project, and for a server? | `accept-edits` (today's implement setting); `full` only inside container mode. | Flow engine |
| Q28 | Is undo of a step wanted in the first interactive version, or only the per-step diff? | Diff first; undo once the rollback behaviour of each harness is known. | Interaction |
| Q29 | Besides `run --wait` polling, should flows start on a schedule, a webhook or a tracker event? | Not at first; a schedule later. A webhook listener conflicts with "no public listener" (A14). | Later |
| Q30 | Is reaching the server without a tunnel or VPN (through a hosted connection service) or push notification to a phone ever needed? Both need a hosted service. | No. Tracker notifications and one outgoing webhook cover being told (Q20). | Remote |

## Spikes (technical unknowns)

| Id | Unknown | How to settle | If it fails |
|---|---|---|---|
| S1 | Claude: can one `claude -p --input-format stream-json` process take several user turns written by a stdlib client, and how is a running turn interrupted? The raw interrupt message is undocumented. | Small script against the sandbox. | One process per turn with `--resume` (works today). |
| S2 | Claude: does `--permission-prompt-tool` (an MCP tool served by the kit) receive every permission request, and what is its input schema? Can it carry `AskUserQuestion` answers? | Stdlib MCP server with one tool; log what arrives. | Use the kit's own `ask_user` tool for questions; keep `--allowedTools` for permissions. |
| S3 | Codex: do `codex exec` and the ACP adapter use the ChatGPT subscription login without an API key? What does `exec` do when an action needs approval? | Run both logged in with the subscription, with no key in the environment. | Codex stays on the sandbox policy with no approvals. |
| S4 | The kit's MCP tools in each harness: is `submit_output` called reliably when the prompt asks for it, and does the agent correct itself from a validation error? How long may `ask_user` block before the harness times it out? What do the tools add in tokens per session? | A stdlib MCP server with both tools, run with the existing prompts in the sandbox. | Native schema output where it exists; parse the last message elsewhere; short live wait, then park (A9). |
| S5 | Does "no valid handoff means waiting" (A10) hold in practice, or do models end turns without a handoff for other reasons (turn limits, refusals)? | Run the existing prompts through the rule in the sandbox. | A separate explicit `done` signal per step. |
| S6 | Take-over: after the kit's process stops, does `claude --resume <id>` / `codex resume <id>` open the same session in the terminal, and can the kit continue it afterwards with the settings passed again? | Manual test in the sandbox clone. | Take-over only between steps, not inside one. |
| S7 | Interactive Codex: `codex app-server` or the ACP adapter (A5)? For each: is a stdlib client of about 300 lines enough for prompts, updates, approvals, questions, cancel and resume, and does one process serve several conversations? | Write both small clients against the real CLI; compare what each cannot do. | Codex stays non-interactive. |
| S8 | Structured output without schema support: how often does a model on an ACP agent return invalid JSON for the review schema, and does one retry fix it? | Bench run with the sandbox evals. | Restrict schema-bearing roles to harnesses that support schemas. |
| S10 | Headless login. Second-hand (2026-12-22): both harnesses can finish a subscription sign-in from another device (Claude shows a code to paste back; Codex has a device-code sign-in that must be enabled in the account's security settings). To confirm, and: does `claude setup-token` work for `claude -p`, and how long do the logins last? | Try both on a server or in a clean container. | That harness runs only on machines with an interactive login. |
| S11 | Do the subscription terms allow unattended use from a server? | Read the current terms of each provider (R6). | Keep that provider's roles on the local machine. |
| S12 | Do `git commit` and `git push` in the ship step run repository hooks that the agent could have changed (hook managers keep hook scripts in the tree)? What does the protected-files check cover today? | Read `loop.py` and `protect.py`; try in the sandbox with a hook-manager setup. | Push with hooks off unless the owner approved their content (R23). |
| S13 | Do `CLAUDE_CONFIG_DIR` and `CODEX_HOME` fully separate two accounts (logins, sessions, settings), also in container mode? | Two logins on one machine. | One account per harness per OS user. |
| S14 | Workspace checkpoints: cost of a hidden ref per step on a large repository (untracked and ignored files), and what each harness does to its conversation on undo. | Sandbox measurement; one undo per harness. | Per-step diff only (Q28). |
| S15 | What does resuming a parked session cost after the provider's prompt cache has expired, compared with a fresh session with portable context? | Park for increasing times; compare reported tokens. | Always start fresh after a set idle time. |
| S9 | Usage reporting: which harnesses report tokens per turn, and is anything reported about the subscription's remaining window? | Read the result events during S1, S3, S7. | Count turns only. |
