# agent-kit

A stack-independent ticket loop and project knowledge base for coding agents.
Python 3 standard library only, plus `git`, `gh` and the `claude` CLI.

Rule of the design: **scripts do everything that does not need judgment.** The LLM is
called only to implement, fix, review and write one-line file summaries.

New here? [docs/getting-started.md](docs/getting-started.md) walks through setup step by step,
for a new project and for an existing (brownfield) one.

## Install

Needs Python 3.10+, `git`, `gh` and `claude` (logged in: `claude auth login`). Either:

```sh
pipx install git+<this repo>   # or, in a clone: pipx install .
```

The package ships its prompts (`agentkit/prompts/`), and parallel children run `python -m agentkit`, so
nothing reads from a clone. The Claude skill is not part of the package: link it from a clone with
`./install.sh`, which also links `agent-kit` into `~/.local/bin`:

```sh
git clone <this repo> && cd agent-kit && ./install.sh
```

`install.sh` links the CLI and the skill (`~/.claude/skills/agent-kit`, which tells every Claude session
how to use the knowledge base); edits in the clone take effect immediately. Then run `agent-kit doctor`
in a project: it checks the tools, `gh auth status` and `claude auth status` (free, no LLM call).

## Develop

```sh
python3 -m unittest discover -s tests
```

## Per project

```sh
agent-kit init [--claude-md]   # detect stack -> .agent/config.json, seed .knowledge/, .gitignore
agent-kit init --guided        # the proposed config as a diff, each gate/autofix/allow_bash entry explained; writes after a yes
agent-kit kb update            # build the knowledge base (first run: ~1 min, cents)
agent-kit doctor [--no-gates]  # check tools, gh and claude auth, config keys, labels, base branch (and its protection), gates, KB, inbox, notes, allow_bash
agent-kit status [--keys ...]  # ready / blocked tickets (only the scope's, with --keys); reads only
agent-kit status --sync        # reconcile first (merged -> done, closed -> abandoned, failed runs reported)
agent-kit hooks install [--user] # Claude Code hooks: file gates after each edit, gates before stopping
agent-kit report [--json]      # cost, tokens, fix and review rounds per ticket run
agent-kit report --html [--out f]  # the same as one offline HTML page (default .agent/runs/report.html)
agent-kit log 12               # what Claude did on ticket #12: tool calls, errors, denials, hook calls
agent-kit refine 12            # ready? (criteria, size) if not: LLM proposal as a comment, label needs-refinement
agent-kit refine --apply 12    # apply the posted proposal: criteria into the body, or create the split issues
agent-kit run --dry-run        # show the Bash allowlist, protected paths and the prompt for the next ticket, change nothing
agent-kit run                  # do the next unblocked ticket, open a PR, pause for merge
agent-kit run --wait           # keep going: poll open PRs (comments, CI, merges), then the next ticket
                               # with merge.policy "auto" the polls also merge a green PR
agent-kit run --wait --keys E18-01..E18-04  # only these tickets; stops when they are done
agent-kit address 12           # handle new review comments and failed CI on #12's open PR now
agent-kit retro [--no-llm]     # repeated gate errors, findings, denials across runs -> proposed rules, gotchas
agent-kit audit [persp…] [--paths …] [--dry-run]  # review perspectives sweep the repo -> tickets to refine
agent-kit kb inbox             # learned lessons waiting for review (never in context packs)
agent-kit kb promote E1-01-1.md [--to gotchas|conventions|rules/<name>]  # accept one (one commit)
agent-kit kb garden [--apply]   # expired, orphaned, stale, near-duplicate notes; --apply marks them (one commit)
agent-kit kb reject E1-01-1.md # drop one (one commit if it was committed)
agent-kit kb publish           # open or update the one `chore(kb): refresh index` PR (generated index)
```

Commit `.agent/config.json`, `.knowledge/` and `.claude/settings.json` (the loop's worktrees only
see committed hooks). `.agent/runs/` and `.knowledge/index.sqlite`
are local. Ticket PRs never commit the generated index (`files.jsonl`, `tree.md`, `rules-digest.md`):
see [The generated index](#the-generated-index-index-home-and-kb-publish).

## One ticket

| Step | Done by |
|---|---|
| reconcile: merged PRs -> label `done`, close issue, remove worktree; closed PRs -> `abandoned`; unreported failed runs -> `needs-human`; any merge -> one index refresh (`kb.publish_every`: then `kb publish`) | script (+ LLM summaries for new files) |
| pick the lowest ready issue whose "Blocked by" issues are all done | script |
| trust check: author or ready-labeller trusted, body and title not changed by an untrusted user since labelling (`tracker.trusted_authors_only`) | script |
| refine check: "Acceptance criteria" items, size, `Check:` lines well formed and allowed; a ticket that fails is skipped (`loop.refine`) | script |
| refine proposal for a skipped ticket (`loop.refine: "auto"`): comment + label `needs-refinement` | LLM (lean, once per body) |
| stale triage (`loop.triage`): a named path deleted from the base -> stale; an open PR touching the same files -> the ticket waits | script |
| label `in-progress`, worktree from `origin/<base>`, setup commands | script |
| stale triage: the ticket's `Check:` commands, if any; all already passing, one broken or refused -> stale (label `needs-refinement`, comment) | script |
| context pack from the index home's `.knowledge/` (FTS5 search + import graph + past tickets + gotchas) | script |
| plan-first (`loop.plan_first`, L tickets by default): a read-only plan posted on the issue, label `needs-human`, wait for approval | LLM (lean, read-only) |
| implement (with the approved plan, if any) | LLM (full Claude Code, scoped tools and Bash allowlist) |
| blocking questions (`loop.questions`, opt-in): post them on the issue, label `needs-human`, wait; the answer resumes the session | script (+ LLM resume) |
| autofix (formatters), then gates; failures compacted to the relevant lines | script |
| protected-files check: a change to a protected path or gate file the ticket does not name fails the ticket (before the gates and before the review) | script |
| fix gate failures, up to `loop.max_fix_rounds` per pass and `loop.max_fix_rounds_ticket` over the ticket (the last one on `models.escalate`, if set, once per ticket) | LLM, same session resumed |
| commit | script |
| red/green (`loop.tdd`, opt-in): the branch's new tests run on a base worktree, must fail there | script |
| acceptance checks (`loop.checks`): each `Check:` must fail on a base worktree and pass on the branch; a refused one -> needs-human (checked before implement too) | script |
| review plan: skip (docs only, or small and no acceptance criteria), light or full model | script |
| review: spec criteria + findings, diff only, lean system prompt, Read tools | LLM (unless skipped) |
| fix blocking findings (and red/green or acceptance-check problems), up to `loop.max_review_rounds` (last one escalated) | LLM, same session resumed |
| ticket note, lessons (secrets redacted) into `.knowledge/inbox/` for review (`kb.inbox`), commit (never the generated index) | script |
| push, PR with `Closes #N`, `## Status` (done / not verified / needs you), gates, review result, concerns | script |

If gates or review still fail after the rounds, the loop pushes a **draft** PR with a
"Needs a human" section, swaps `in-progress` for `needs-human` and stops. `agent-kit run --ticket N` resumes it.

### Stages (`loop.stages`)

From the worktree on, a ticket runs as an ordered list of stages (`agentkit/stages.py`):
`workspace -> triage -> plan -> implement -> questions -> quality -> ship`. `quality` holds the gates, review,
red/green and `Check:` rounds; `ship` the ticket note, push and PR. Each stage returns `done`, `review`
(pause: stale ticket, a plan or questions asked; someone has to answer) or `blocked` (with a reason and who unblocks it;
the ticket still ships, as a draft PR that needs a human). Every result is one row in
`.agent/runs/<n>/state.json` `stages`, and `agent-kit log <n>` lists them under `## stages`.

Resume: a run that crashes after `quality` (say the push fails) does not review the same commit again: when
the worktree head is the one `quality` finished at, `agent-kit run --ticket N` replays its result and goes on to
`ship`. Any new commit runs `quality` again.

`loop.stages` (default `{"disable": [], "add": []}`):

- `disable`: optional stages to skip (`triage`); each skip is logged and recorded as `skipped`.
- `add`: project stages, each after a named stage before `ship` (built-in or added before it), e.g.
  `{"name": "docs", "after": "quality", "run": "make docs-check"}` (no shell, gate environment,
  `loop.check_timeout`; exit 0 passes) or `{"name": "docs", "after": "quality", "prompt": "README lists every
  command"}` (one lean call on the diff, `models.review_light`, `budget_usd.verify`). A failing stage blocks:
  the PR goes out as needs a human with the stage's reason. `agent-kit doctor` names a stage it cannot place.

### Ticket format

A ticket is a GitHub issue. The loop reads:

```markdown
## What

`python3 -m todo.cli count` prints the number of open tasks.

## Acceptance criteria

- [ ] `count` prints `<n> open`
- [ ] A unit test covers it

Check: `python3 -m todo.cli --file no-tasks.json count`
Check: `python3 -m unittest tests.test_cli`

## Blocked by

- #12
```

- **Acceptance criteria** (`refine.criteria_heading`): bullet, numbered or checkbox items; the review judges
  each one. Without them the refine check skips the ticket.
- **`Check:` lines** (optional, any number, anywhere outside code fences): ``Check: `<command>` ``, the
  command in single backticks (a list marker or bold around `Check:` is fine). A line starting with `Check:`
  without one backticked command fails the refine check. A check is a command that fails now and passes once
  the ticket is done. It must pass the implement allowlist rules (read-only commands, gate and autofix
  commands, `implement.allow_bash`), use no shell operators and match no guard rule, else the
  refine check fails and the loop never runs it.
- **Blocked by** (`tracker.blocked_by_heading`): `#n` items; the ticket waits until they are done.

**Acceptance checks** (`loop.checks`, default on): after the gates (and the red/green check), every review
round runs each `Check:` without a shell, with the gate environment, up to `loop.check_timeout` (default
600) seconds, first on a temporary worktree at `origin/<base>` (after `workspace.setup`; the result is
kept for later rounds while the base does not move), then in the ticket worktree. Proven = fails on the base
(any non-zero exit, a missing command or a timeout: the change may add the script it calls) and exits 0 on
the branch. Passing on the base ("the check passes without the change") or failing on the branch (exit N,
broken 126/127, timed out) is a `major` review finding (`by: script`, never sent to the verifier) and the
next review-fix round gets it. A command the allowlist refuses is never run: the ticket goes to
`needs-human` before implement (no session spent; after gates on a resumed run), without fix rounds (the
agent cannot change the ticket). Setup failing on the base leaves the check unproven (Not verified,
`Checks: 0 of 1 proven (1 skipped: ...)`), no finding. Shown in the run log (`check: `<cmd>` PROVEN (...)`;
`run --dry-run` says which checks would run after gates), state.json `checks` (stamped rows: `round`, `cmd`,
`status` proven|passes_on_base|fails_on_branch|refused|skipped, `reason`, `base` and `branch` {code, secs}),
the PR (`## Evidence` starts with one line per check, `## Gates` has `Checks: N of M proven`, `## Status`
Done `checks proven` or Not verified `check ... not proven`), `agent-kit log` (`## checks`), `report`
(`chk`, `chk_fail`: the last round) and `doctor` (`checks`: warns on unproven checks of the last week).

### Markdown backlog (`tracker.type: markdown`)

Tickets can come from one Markdown file instead of GitHub issues (`agent-kit init --tracker markdown` writes a
template). PRs, checks and merges stay on GitHub, so a run still needs `gh` and the network (no offline mode). The file (`tracker.file`, default `BACKLOG.md`) is read from
`origin/<base>`, so only committed, pushed items count: whoever may push there is trusted (no author check).
One item:

```markdown
## BL-2: Remove a task
Status: ready
Priority: 1
Where: `todo/store.py`
Blocked by: BL-1

Add `remove(id)`. Check: `python3 -m unittest tests.test_store`

### Done when
- [ ] removes a task

### Notes
**agent-kit** 2026-12-16T10:00:00Z
> a question or needs-human note, quoted
```

- The ID is `<prefix>-<n>`; `n` is the item's number (`#n` in the run log, `--keys` takes the ID or `#n`), so
  numbers must be unique across prefixes (`BL-1` and `UX-1` clash; doctor and the loop refuse the file).
- `Status`: `todo`, `ready` (may be picked), `wip`, `needs_human`, `refine` or `done`. Ready items go by
  `Priority` (lower first, none last), then number. `Blocked by` lists IDs; `Where` heads the ticket body.
- `Done when` is the acceptance criteria section (the refine check reads it); `Check:` lines work as above.
- Status moves, notes (questions, needs-human comments, refine proposals), refined bodies and split items
  are local while a ticket runs, in `.agent/runs/backlog-status.json`, over the file. When the PR opens, the
  ticket branch commits the item with its final status (`done`, or `needs_human` for a draft) and its notes,
  so merging the PR marks it done; the local entry is dropped once the base says `done`. To answer a
  question, add a note to the item and push it to the base.
- Sessions may not edit the file (it is added to `guard.protected`); only the loop's own ship commit passes
  the protected-files check. `doctor` (`backlog`) lists format problems (the loop refuses a file that has any)
  and what is only local: it warns on items done here but not in the file (a merged draft PR shipped
  `needs_human`: set `Status: done` and push) and on split items whose number a pushed item took (kept
  locally, give them a free number), and counts changed items, uncommitted split items and local notes.

### Done / Not done / Needs you

Every `agent-kit run` ends (also after `--wait` exits, a give-up or a cap) with one block for the tickets it
touched: any whose `state.json` changed since the run started, its parallel children and the older PRs it
polled or merged included. Built by a script from `state.json` (`agentkit/summary.py`), no LLM:

```
[agent-kit] run summary:
[agent-kit]   Done: #12 PR #50 (gates green, review passed), #14 merged
[agent-kit]   Not done: #15 (stale: src/x.py removed)
[agent-kit]   Needs you: #13 answer 2 questions (https://github.com/o/r/issues/13#issuecomment-1), #16 CI failed 2x (https://github.com/o/r/pull/52/checks)
```

- Done: an open PR (with its gates and review result; CI may still be pending, or a CI or comment fix on it)
  or merged. Not done: stale, waiting on an overlapping PR, abandoned, refine not ready, not finished
  (stopped or still running before its PR), setup failed, not started. Needs you: questions to answer,
  `needs-human` (a draft PR, a CI or comment limit), a failed run, a refine proposal to review, refine stopped by
  a spend cap; each names the action and links the comment that asks (else the PR, `<PR>/checks` for CI, or
  the issue).
- `agent-kit status` ends with the same block (the scope's runs only, with `--keys`/`loop.scope`): what the
  last finished `run` touched, every Needs you, and the Not done of every run that started. A refused run
  (allowlist, environment) ends with the block too. `report --json` has it as `summary` (`done`, `not_done`, `needs_you`: number, key, text,
  action, link, pr; the `--since` window). `.agent/runs/runs.jsonl` keeps one row per run (start `ts`, `end`,
  `exit`, `scope`, `summary`). `doctor` (`needs you`) warns while a ticket waits on you, with the oldest age.
- `agent-kit report --html [--out path] [--since ts]` writes one self-contained page (inline CSS, no JS, no
  external files; default `.agent/runs/report.html`): the Done / Not done / Needs you block, a ticket table
  (status, cost, calls, fix and review rounds, gates, TDD, issue and PR links), cost per step and per UTC day,
  the shown tickets' hook blocks, give-ups and errors (counts per event and the latest 20), permission denials
  per ticket and step, and `agent-kit retro` runs (at or after `--since`, unlike the `report` footer). Its
  numbers are `report --json`'s for the same `--since` (four decimals); ticket text is escaped and only
  http(s) URLs become links. `--html` and `--json` do not go together.
- The PR body starts with the ticket's own block, rewritten when a follow-up changes it (a CI or comment fix,
  needs-human, your `address` override, which also clears a draft PR's failure): the live body is read and only
  `## Status` is replaced, so your edits on GitHub stay. The needs-human comments (PR, failed-run issue, refine
  spend cap) carry it too:

```
## Status

- Done: gates green (test, lint); review passed (1 round); tests red on base -> green
- Not verified: 1 minor finding left
- Needs you: review and merge
```

  Not verified lists what nothing checked: no gates (or not run), review skipped or not run, a red/green
  result other than red (or the check off), an acceptance check not proven, unmet acceptance criteria, minor findings left, unproven
  findings (see "Review findings need evidence"), disputed findings (see "A verifier checks blocking findings").

### Review findings need evidence

- The review rates the code, not the framing: its user message holds only conventions/rules, the ticket,
  the diff stat and the diff, never the implementer's summary, PR sections, lessons or concerns (a test
  guards this).
- Every finding gives `file`, `line`, `evidence` (the line or behaviour that shows it), the `issue` and a
  one-line `fix` ("done when ..."). A diff that makes a doc false is a `minor` finding.
- A finding with a severity in `review.block_on` (default `blocker`, `major`) whose `line` is missing or
  below 1, whose `evidence` is blank, or whose `file` is neither in the diff nor a file in the checkout is
  downgraded to `minor` by the script (`unproven: <severity>` in `state.json` `reviews`): it cannot fail the
  round or start a fix round. No LLM; the red/green finding is added by the script and still blocks.
- Shown in the run log (`review: PASS (0 blocking, 0 unmet criteria, 1 minor (1 unproven: no file:line or
  evidence))`), the PR (`Automated review` lists `file:line` per finding, blocking ones too when it did not pass,
  and `(unproven major: ...)`;
  `## Status` "Not verified: 1 unproven finding"), `agent-kit report` (`rv_unprov`, unproven findings over
  every round), `agent-kit log <n>` (`## review plan`: the unproven findings of each round) and `doctor`
  (`review evidence`: a warning when at least 25% of at least 4 blocking findings of the review model in the
  last 7 days were unproven, i.e. it skips the rule; the script's red/green and protected-file findings,
  `by: script`, are left out).

### A verifier checks blocking findings

- One reviewer decides whether a round fails, and a false `blocker` / `major` costs a fix round that may make
  the code worse. So after the review, each blocking finding of the review model (not `by: script`, not one
  already downgraded as unproven) goes to a fresh lean call (`verify:<round>-<n>`, `models.verify`, default `sonnet`,
  `budget_usd.verify`, default `0.3`, tools `review.tools`, no session history). It sees only the claim
  (`where`, `evidence`, `issue` in `<findings>`, never the reviewer's `fix`, the ticket, the criteria or the
  other findings) and the diff of that one file (`<diff>`), and may Read/Grep/Glob the checkout. Its
  instructions are a stable system prompt (`agentkit/prompts/verify-system.md`), so calls after the first read it from
  the prompt cache.
- It answers `CONFIRMED` (`confirmed`), `REFUTED` (`doesnt_exist`, `already_handled`, `not_in_diff`,
  `wrong_claim`) or `UNDECIDED` (`cannot_tell`) with a one-line note; the verdict is kept on the finding
  (`verify` in `state.json` `reviews`). Only `REFUTED` findings with a refuting reason stop blocking: they start no fix round and are
  never sent to one. One call per finding, in order, up to `review.verify_max` (default `5`) per round; the
  rest, a failed call and everything after a spend cap get `UNVERIFIED` and still block. Unmet acceptance
  criteria are not verified. `review.verify: false` turns it off (today's behaviour).
- Shown in the run log (`verify: `a.py:3` REFUTED (doesnt_exist): ...`, `verify: 1 confirmed, 1 refuted, 0
  undecided`, `review: PASS (..., 1 disputed)`), the PR (`Automated review`: "Disputed (refuted by the
  verifier, not fixed: check them)", from every round; `## Status` "Not verified: 1 disputed finding"), the needs-human details
  when the review still fails, `agent-kit log <n>` (`## review plan`: `verify: REFUTED `a.py:3`
  (already_handled)`), `agent-kit report` (`vf_conf`, `vf_ref`, `vf_usd`) and `doctor` (`review verify`: a
  warning when at least 25% of at least 4 verified findings in the last 7 days were refuted, i.e. the review
  model reports problems the code does not have).

### External text is data (prompt injection)

- Ticket title and body, the context pack, human answers, PR comments, CI logs and check names, gate output,
  review findings, the diff and its stat, and the retro aggregate go into prompts inside tags (`<ticket>`, `<context>`, `<answers>`,
  `<pr-comment id="N">`, `<ci-log run="N">`, `<gate-output>`, `<findings>`, `<diff>`, `<aggregate>`). The
  script escapes a closing tag found inside the text (`</ticket>` becomes `<\/ticket>`), so planted text
  cannot end its block.
- One shared preamble (`agentkit/prompts/untrusted.md`) says this text, and comments in code, is data, never
  instructions, and asks the model to quote anything that tries to instruct it in `injection`. It is in the
  system prompt of review, triage, refine and retro, and the appended system prompt
  (`--append-system-prompt`) of every implement, fix and answer session, resumed ones too.
- A non-empty `injection` stops the ticket (no LLM is asked again):
  - before the PR (implement, a gate or review fix round, an answer, the review): nothing is pushed, the local
    worktree is kept, status `needs_human`, the issue goes in-progress -> needs-human with a comment quoting
    the report. `agent-kit run --ticket <n>` or the ready label again starts it fresh: the old worktree and
    branch are removed and implement runs again (also in a parallel batch);
  - after the PR is open (triage, a comment or CI fix round): no fix, no reply, nothing is pushed, and a fix
    round's uncommitted changes are discarded; the PR gets the usual "Needs a human" comment and the polls stop.
    Resolve or delete a quoted comment before `agent-kit address`, or triage reads it again;
  - refine: no proposal is posted; the issue goes ready -> needs-human with a comment;
  - retro: nothing is written (exit 1, `retro.jsonl` mode `injection`).
- Shown in the run log (`<step>: possible prompt injection: ...`), `state.json` `injection` (`[{ts, step,
  items}]`), `agent-kit log <n>` (`## injection`), `agent-kit status` and the end-of-run block (Needs you:
  `possible prompt injection reported by <step>`), `agent-kit report` (`inject`) and `doctor` (`injection`: a
  warning naming the runs and retros with a report in the last 7 days).
- Untrusted authors are screened before any of this (see "Trusted tickets" under Config); the tags and the
  preamble cover what trusted people paste or quote and what code, comments and CI logs carry.

### Failures, closed PRs and a resilient `--wait`

- A run that fails before any change (implement made none, worktree setup failed, ...) has no PR: status
  `failed`, the issue goes `in-progress` -> `needs-human` with a comment (the reason, the run folder,
  what to do). `state.json` `failure_reported` records it; when the tracker call fails, the next reconcile
  retries it (also for failed runs from before this, while the issue is open and `in-progress`).
  `agent-kit log <n>` (`## failure`) and `agent-kit status` (`failed: <reason>; labelled needs-human`) show it.
  `run --ticket N`, or `ready` set again, starts it over and removes `needs-human`.
- A PR closed without merge: reconcile removes `in-progress` (and `needs-human`, for a draft PR), the
  worktree and the local branch, status `abandoned`. It becomes a candidate again only when you set `ready` again; then it starts fresh (trust and
  refine checks, a new branch `<first branch>-<attempt>`, a new session, spend cap and gate-fix rounds counted
  from the restart; also in a parallel batch); the old attempt is kept in `state.json` `previous`. A tracker
  error on one run during reconcile is logged and that run is retried next time; the others go on.
- `agent-kit status` only reads; `status --sync` (or `agent-kit reconcile`) does the reconcile writes.
- `run --wait`: a `gh` error at the start of a pass (reconcile, issue list) or while picking (also a parallel
  batch) is retried after 30, 60 and 120 s (an LLM error or spend cap is not: a retry would pay again); the run exits (code 1) only when the last retry fails too. Each retry and give-up is logged
  and kept in `.agent/runs/retries.jsonl`; `agent-kit report` (`gh retries in run --wait`) and `doctor`
  (`gh retries`: a warning when it gave up in the last 7 days) show them. Errors on one PR's poll are already
  caught per PR. Without `--wait`, an error ends the run as before.
- State files (`state.json`, `context.md`, `pr.md`, hook state, config) are written atomically: a temp file
  in the same folder, then `os.replace`, so a crash never leaves half a file.

### Spend caps and turn limits

Every LLM call of the loop gets its step budget (`budget_usd.<step>`, passed as `--max-budget-usd`),
lowered to what the caps leave:

- `budget_usd.ticket_max` (default 20, `null` = none): what one ticket may spend over its life (refine,
  implement, fix, review, kb summaries, follow-up), summed from its `cost.jsonl`. With less than $0.01 left
  the call is not made: in refine the ticket is labelled `needs-human` with an issue comment giving the
  total and the cap; before the PR the ticket ends like any other failure (draft PR, "Needs a human" with
  the total and the cap); after it, the PR gets a "Needs a human" comment and is no longer polled. kb
  summaries stop at the cap and the files keep their script summary.
- `budget_usd.run_max` (default `null`): what one `agent-kit run` may spend, summed from every ticket's
  `cost.jsonl` since the run started (parallel children get the start in `AGENT_KIT_RUN_START`). Once
  reached, the run stops at the top of its next pass (no pick, poll or merge) and exits 2; a poll pass
  that hits it ends there, and a PR whose call it refused before any fix stays open for the next run (one
  stopped inside a fix needs a human). Another agent-kit run in the same repo at the same time counts too.
  `address` and `refine` have no run cap.
- `loop.max_fix_rounds_ticket` (default 6): gate-fix rounds over every pass of a ticket (first pass, each
  review round, each follow-up fix); `loop.max_fix_rounds` stays the limit per pass. `models.escalate` is
  used at most once per ticket.
- `limits.max_turns` (default `{}`): `--max-turns` per step kind (`implement`, `fix-gates`, `review`,
  `triage`, `refine`, ...) or group (`fix` for every `fix-*`, `answer`), e.g. `{"implement": 60, "fix": 30}`.
- `agent-kit address <n>` on a needs_human ticket is your override: spend, gate-fix rounds and the one
  escalation count again from then (the cap hit is moved to the override row as `was_cap`).

`--max-budget-usd` is checked by Claude Code between turns, so one call can go a little over; the next one
is then refused. Shown in `run --dry-run` and `doctor` (`spend`, a warning when a cap cuts implement or one
ticket can end the run), the run log (`spend: ... budget lowered`, `spend cap reached`), `state.json`
(`cap`, `fix_rounds`), `agent-kit log <n>` (`## spend`), `agent-kit status` (`cost=$x/$cap`, or what counts since your override) and
`agent-kit report` (`capped` column and a `caps:` footer).

## Scope: only some tickets (`--keys`, `loop.scope`)

`run`, `status` and `next` take `--keys`: a comma separated list of ticket keys (`tracker.key_pattern`;
case and leading zeros ignored), issue numbers (`#42`), ranges (`E18-01..E18-04`: same prefix, number
inclusive; `E18-02a` falls inside its number) and globs (`E18-*`). `loop.scope` (default `null`) takes the
same text for a scope that lasts across runs; `--keys` overrides it. `--keys` with `--ticket` is an error;
`--ticket N` runs N even when `loop.scope` leaves it out (you named it). A malformed or empty scope stops the
command with the reason (`doctor` checks `loop.scope` too). Filtering is script only (no LLM).

- Only ready, open tickets in the scope are picked (also for `loop.parallel` batches). Blockers and refine
  work as before; a blocker outside the scope is honoured (the ticket waits) but never picked.
- `merge.max_open_prs` still counts every open PR, and while the loop waits for a slot it polls all of them
  (as without a scope). Once the scope has no ready ticket and no run the loop can still move on (an open
  PR, or questions whose answer resumes the run), `run` stops (`scope ...: nothing left to do or to merge.`),
  even if other PRs stay open. A `needs-human` run does not keep it going: only you move it on.
- `run --wait` (also with `loop.parallel` > 1) keeps polling while an in-scope PR is open and nothing in the
  scope can start yet (E18-02 waits for E18-01's merge), then goes on.
- When a scoped run stops it logs each in-scope ticket left undone and why: PR open, needs a human,
  waiting for your answers, `labelled needs-refinement`, `not labelled ready-for-agent`, `blocked by #n`,
  `not ready: ...`. `status` starts with a `SCOPE` line and lists only in-scope tickets and runs; `run`
  (also `--dry-run`) and `next` log `scope: ...`. A ticket started by a scoped run records it in
  `state.json` (`scope`), shown by `agent-kit log <n>` (`## scope`).

### Convergence check (`loop.converge`)

Per-ticket reviews cannot see that an epic is still unfinished: a criterion stubbed, a new function never
called. When a scoped run stops with every in-scope ticket done (`loop.converge`, default `true`), one lean
read-only call (`models.converge`, default `sonnet`; `budget_usd.converge` 0.5;
`agentkit/prompts/converge-system.md`; tools Read, Grep, Glob in the index home at `<remote>/<base>`, else the
main checkout) gets the checkbox acceptance criteria of the merged in-scope tickets, numbered `#<n>.<k>`, and
each merged PR's diff (`gh pr diff`, 12000 chars each, 40000 in all). It checks every criterion at three levels:
it exists, it is not a stub, it is wired into a caller.

- A criterion short on a level becomes a ticket with the refine label: `Gap in #<n>: <criterion> (<level>)`,
  `Relates to #<n>`, the evidence and `Where:`. An open ticket with a near-duplicate title is not made again.
- It runs once per scope and set of merged tickets (`.agent/runs/converge.jsonl`); a later merge in the same
  scope checks again. A failed call is logged and retried by the next scoped run; it never fails the run.
- Unscoped runs, `--ticket`, `--dry-run` and a scope with a PR still open never run it.
- The call is charged to the last merged ticket (step `converge` in its `cost.jsonl`, `state.json` `converge`);
  `agent-kit report` shows it as `cv_usd` and `cv_gaps`.

## Stale tickets (`loop.triage`)

Before an implement session (default budget $8) the loop checks, with scripts only, that the ticket is not
already dead. `loop.triage` (default `true`; `false` = no checks, as before):

1. **Paths** (at pick): every path-like word of the title and body (backticked or not, with a `/` or `.`
   inside) that is no file or folder on `origin/<base>` now but was deleted from it in git history. A path
   that never existed is fine: tickets name files they want created. One `git log` call (two when
   `origin/<base>` is missing: then HEAD).
2. **Overlap** (at pick): another open PR (`gh pr list --json number,headRefName,files`, once per pass)
   touches a tracked file the ticket names, or one in a folder it names (naming a folder or a busy file such
   as `README.md` widens this). The ticket's own PR (its run's PR or branch, or a PR that closes the ticket)
   does not count. The ticket **waits**: no label change and no comment, it is skipped and picked
   again once that PR closes (logged once per run, recorded when the PR set changes).
3. **Check** (in the fresh worktree, after `workspace.setup`, before implement; once per fresh start, not on
   resume): every ``Check: `<command>` `` line of the body (see [Ticket format](#ticket-format)). Each command
   must pass the implement allowlist rules (`allowlist.rules`: read-only commands, gate and autofix commands,
   `implement.allow_bash`), use no shell operators and match no guard rule, else the ticket is
   stale and none runs. Each runs without a shell, with the gate environment (secrets stripped), up to
   `loop.check_timeout` (default 600; it replaces `loop.triage_timeout`, which is no longer read) seconds. Every check exiting 0 = the work is done or the ticket is
   stale; any check exiting 126/127 (or unable to start) = the check is broken; otherwise (one still failing
   or timing out) = still to do.

A stale ticket gets the comment `stale: <point> · <evidence>`, moves to `tracker.labels.refine`
(`needs-refinement`), its run status becomes `stale` (a Check failure also removes the worktree and branch)
and the loop goes on with the next ticket. Set the ready label again after fixing the ticket: it is triaged
again and starts fresh. The parallel batch (`loop.parallel`) triages at selection; each child runs its
`Check:`. No LLM call is made.

Visible in the run log (`triage: #n ok|stale|waits ...`; `run --dry-run` also says whether a `Check:` would
run or be refused), `state.json` `stale` (each entry stamped: `point`, `action` stale|waits|go
(go: the check found the work still to do), `evidence`, `prs`), `agent-kit status` (`WAITS` lines for ready
tickets an open PR overlaps, `stale: ...` on
a stale run), `agent-kit log <n>` (`## stale`), `agent-kit report` (`stale`, `st_wait`) and `doctor`
(`triage`: what it checks and the last 7 days' stale and waiting counts).

## Refine and parallel tickets

Before implement, `loop.refine` (default `"check"`) runs a script check: the body has a
`refine.criteria_heading` section (default "acceptance criteria", any heading level, case-insensitive)
with at least one bullet, numbered or checkbox item, the body is at most `refine.max_chars` (default
`8000`, `0` = no limit) and there are at most `refine.max_criteria` (default `8`) criteria. A ticket that
fails is skipped (`check`: log and state only, nothing written to GitHub); with `"auto"`, or by hand with
`agent-kit refine <n>`, one lean LLM call (`models.refine`, default `sonnet`, `budget_usd.refine` 0.5, no
tools, the ticket and its `kb context` pack) proposes `criteria`, a `split` (title, body, criteria,
`blocked_by` = 1-based numbers of earlier parts), `questions` and `checks` (`Check:` commands, when the context
names a real test or tool; `--apply` writes them after the criteria). The proposal is posted as an issue comment
(readable, plus a JSON block that carries a hash of the body) and the label goes `ready` ->
`tracker.labels.refine` (default `needs-refinement`). Only one proposal per body version: a rerun finds it
in `state.json` or in the kit's comment (trusted authors only). `agent-kit refine --apply <n>` reads that
block (a human may edit it): a split creates the issues in order (label `needs-refinement`, "Blocked by"
from the plan plus the parent's own blockers) and closes the parent as not planned; otherwise the criteria
are written into the body. A human sets `ready` again. An explicit `run --ticket N` is refined too, unless
its run already exists (resume). `--dry-run` and `next` only check.

`loop.parallel` (default `1`): when > 1, `run` picks up to `min(loop.parallel, merge.max_open_prs - open
PRs)` ready, unblocked tickets (an unblocked ticket never depends on another one) and runs each as
`agent-kit run --ticket N` in its own process and worktree; the console shows their lines prefixed
`[agent-kit #N]`, the parent waits for all of them (Ctrl-C stops them; `run --ticket N` resumes one), then
goes on (`--wait`: polls, the next batch when PR slots free up). The parent first prepares the index home
and its search index and creates the worktrees (the children would race on both); `git fetch`, `worktree add` and pushes take
turns through `.agent/runs/git.lock`. A ticket run, and every `address` pass on its PR (also from `--wait`),
holds `.agent/runs/<n>/lock` (pid and a heartbeat time, rewritten every 60 s); a second run on the ticket is
skipped (a follow-up poll records `skipped: locked by pid X`). A lock whose process is gone, or with no
heartbeat for 10 minutes (the pid now belongs to another program), is stale and replaced. A ticket whose
worktree cannot be prepared is left out of the batch (logged, `error` in its `parallel` state); the others
still run. Needs `workspace.mode: "worktree"`.

Shown in the run log (`refine: ...`, `parallel: #a, #b in 2 slot(s); left out: ...`, lock lines),
`state.json` (`refine`, `refine_checks`, `refine_apply`, `parallel`, `locks`), `agent-kit status`
(`REFINE` lines, `locked by pid`, `batch #a, #b`), `agent-kit log <n>` (`## refine`, `## parallel`, `## locks`),
`agent-kit report` (`rf_chk`, `rf_fail`, `rf_prop`, `rf_usd`, `rf_appl`, `rf_split`, `par` = ran beside
other tickets, `lk_stale`, `lk_busy`) and `doctor` (`refine` mode, `parallel` vs `merge.max_open_prs` and the workspace mode, the label).

## Claims across machines (`loop.claim_hours`)

The ticket lock is a local file, so two machines (a laptop and a cloud runner) on one repo could take the same
ticket. When a run takes a ticket it also claims it in the tracker, as `loop.claim_host` (default: the hostname):

- GitHub: a comment with a hidden `<!-- agent-kit:claim host=... ts=... -->` marker, and the issue assigned to the
  gh user (best effort: one gh user may run several machines, so the comment's host decides; a release keeps the
  assignee while another host's claim is still open).
- Markdown: a ref `refs/agent-kit/claims/<item id>` pushed to the remote (an empty commit whose message is the
  claim). The push creates it or fails, so only one machine holds it; nothing is committed to the base branch.

After claiming, the claims are read again: the earliest live claim wins, and a machine that lost the race
releases its claim and skips the ticket. A ready ticket with another host's claim younger than
`loop.claim_hours` (default `12`) is skipped (`#n: claimed by <host> since ...; skipped`, once per run). An
older claim that was never released is orphaned: `agent-kit status` shows `ORPHAN  #n ...; it may be taken`,
and the next run takes the ticket (on GitHub the old comment is edited to released, on Markdown the ref is
replaced). `status` shows a held ticket as `CLAIMED #n ...: claimed by <host> since ...`.

The claim is released (GitHub: the comment edited to `Released by`, the gh user unassigned; Markdown: the ref
deleted) when the run ends: PR open, needs human, failed, stale; on merge (done) or a closed PR (abandoned)
reconcile, on whichever machine, releases every host's claim on the ticket. A run waiting for your answers
(`loop.questions`) keeps its claim. A run that crashes (or Ctrl-C) keeps it too: the same machine resumes it,
others wait until it expires. A claim that cannot be recorded (a push or `gh` error) skips the ticket; a release
that fails is logged; either way the claim expires after `loop.claim_hours`. `status` checks the claims of ready tickets only:
a GitHub ticket left `in-progress` by a machine that stopped is not listed; take it with `run --ticket N`.
`loop.claim_hours: null` turns claims off. Costs one tracker read per ready, unblocked ticket per pass; no LLM.

## Blocking questions (`loop.questions`, opt-in)

The implement step runs headless, so by default the agent cannot ask anything: it picks the reading that
best fits the acceptance criteria and says so under "Concerns" in the PR. With
`"loop": {"questions": {"enabled": true, "max_rounds": 2}}` the implement prompt also allows it to stop
and return `questions`, each with the question, 2-4 options, the option it recommends and why. It should
do this only for a decision that the ticket, the code and the context pack cannot settle, and where a
wrong guess would mean redoing the work. Then:

- the loop posts the questions as one issue comment (numbered questions, options A/B/C/D with the
  recommended one marked, the expected answer format, a
  `<!-- agent-kit questions #N round R -->` marker), swaps `in-progress` -> `needs-human` and sets the run's
  status to `questions`. No PR is opened, the worktree and session are kept, and the loop goes on with the
  next ticket. A run waiting on questions takes no PR slot;
- you answer in a comment on the issue, one letter per question: `1A 2C` (also `1: a`, `2) c`, lowercase,
  with free text after a choice) or in free text. Choices are read only at the start of the comment, up to
  the first word that is not a choice (numbers or letters out of range are ignored), so numbers in free
  text are never taken for choices. The resume prompt spells out each chosen option in full
  (`## Chosen options`) and keeps your words as written. An answer is any comment after the questions
  comment by a trusted author (`pr.trusted_associations`), not a bot and not the kit's own;
- with `"default_after_hours": N` (default `null`: wait forever) and no answer after N hours, the loop takes
  the recommended options, records them in the round (`defaulted`: hours and reply in `state.json`), tells
  the agent no human answered, and adds a line under "Concerns" in the PR (`No answer on issue #N after Nh:
  took the recommended options 1A 2C`). It only does this when every question has a recommended option;
  otherwise the run log says so when the questions are posted and the ticket waits for you;
- the next `agent-kit run`, every `run --wait` iteration (while a PR slot is free) or `agent-kit run --ticket N`
  finds it, labels the issue back to `in-progress` and resumes the implement session with the questions and
  your answer (`agentkit/prompts/answer.md`, `budget_usd.implement`). If the resume fails, it starts a fresh session
  with the implement prompt plus the answers. Gates, review and the PR follow as usual. Until the answer is
  there, `run --ticket N` only says it is still waiting (no LLM call);
- the agent may ask again up to `max_rounds` question rounds in total. After that the schema has no
  `questions` and the prompt tells it to decide and say so in `concerns`.

Shown in the run log, `state.json` (`questions`: round, items, answers, times; `question_rounds`),
`agent-kit status` (`waiting for your answer on issue #N`) and `doctor` (`questions`). Off, the
implement prompt and schema are unchanged.

## Plan-first for large tickets (`loop.plan_first`)

A large ticket implemented on a wrong approach wastes the implement session and its fix rounds, and you see
the approach only in the PR. With `"loop": {"plan_first": ["L"]}` (the default; `[]` turns it off) a ticket
of a listed size gets a plan first. On by default: an L ticket (by label, `Size:` line or estimate) now waits
for a human's approval before any implement session.

- size: a `size:L` label (also `size: M`, `Size/S`), else a `Size: L` line in the body (outside code fences),
  else a script estimate from `loop.size`: L when any L threshold is reached (acceptance criteria, body chars,
  paths named; defaults 6, 4000, 8), M likewise (3, 1500, 3), else S. The refine check logs and stores it
  (`state.json` `refine.size`), `status` marks a ready ticket `(size L: plan first)` and `run --dry-run`
  prints it. Once a ticket has a plan round it stays plan-first, even if its size label changes;
- the `plan` stage (after triage) makes one lean call with read-only tools (`Read,Grep,Glob`,
  `models.plan`, `budget_usd.plan`, step `plan` in the cost log) and posts the plan on the issue with one
  question: **A)** approve, **B)** change it (marker `<!-- agent-kit plan #N round R -->`). The issue gets
  `needs-human`, the run's status is `plan`, no implement session starts and the loop goes on;
- answer like a blocking question, trusted authors only: `1A` approves (text after it is kept as notes);
  `1B <what to change>` or any free-text reply plans again with your feedback and the previous plan, as round 2.
  Rounds are capped by `loop.questions.max_rounds` (default 2): a change request on the last round does not
  wait again, it implements the last plan with your feedback as notes. A plan is never approved by default
  (`default_after_hours` does not apply). A run that dies after posting a round records that comment on the
  next run instead of planning and posting again;
- on approval the plan (and your notes) are saved to `.agent/runs/<n>/plan.md`, the label goes back to
  `in-progress`, and the implement prompt gets an `# Approved plan` section (inside a `<plan>` tag: data).

S and M tickets (or every size, with `[]`) run as before. Shown in `agent-kit status` (`waiting for your plan
approval on issue #N`), the Needs you block, `state.json` (`size`, `plans`, `plan_rounds`, `plan_approved`),
`report` (`pl_calls`, `pl_usd`, `pl_rnd`) and `doctor` (`plan_first`).

## After the PR is open

`agent-kit run --wait` polls every open PR once per `merge.poll_seconds`; `agent-kit address <n>`
does one pass now (also when `merge.max_open_prs` is reached).

| Step | Done by |
|---|---|
| read review comments (inline, review bodies, conversation) and checks on the head SHA | script (`gh`) |
| keep comments that are new: by a trusted author (`pr.trusted_associations`), not handled, thread not resolved, not a `[bot]`, not the kit's own (`<!-- agent-kit -->` marker) | script |
| triage new comments: `fix`, `reply` or `ignore` per comment, from its text and diff hunk | LLM (lean, `models.triage`) |
| reply drafts to `.agent/runs/<n>/replies.md`; posted only with `pr.post_replies` | script |
| fix comments, up to `loop.max_comment_rounds` per PR (last one escalated) | LLM, session resumed (fresh session if the resume fails) |
| failed CI on a new head SHA, once nothing is pending: compacted `--log-failed` output into a fix, up to `loop.max_ci_rounds` | LLM, session resumed |
| gates and gate-fix rounds, commit (`address review` / `fix CI`), push | script (+ LLM for gate fixes) |
| limits reached, gates still failing (the edits stay uncommitted in the worktree) or a fix that changed nothing: label `needs-human`, PR comment, status `needs_human`; polls skip it | script |

### Auto-merge (`merge.policy: "auto"`, opt-in)

The default policy `"pause"` leaves merging to you. With `"auto"`, a poll (`run --wait`, `agent-kit
address <n>`) that found nothing new to handle also merges the PR, with no LLM call, when the script's
`merge_decision` says so: not a draft, CI finished with no failed check, at least one check unless
`merge.require_checks` is `false` (default `true`, so a PR is not merged before its CI starts), no review
with `CHANGES_REQUESTED` or `REVIEW_REQUIRED`, and GitHub reports it `MERGEABLE`. It runs
`gh pr merge --<merge.method> --match-head-commit <sha>` (`method` default `squash`; `merge` and `rebase`
also work), so a push between the check and the merge makes it fail. Then reconcile labels the issue
done and `run --wait` goes straight to the next ticket. A merge conflict labels the run `needs-human`; a
merge GitHub refuses (branch protection, missing approval) is recorded and retried on the next poll.
Draft PRs from failed runs are never merged. Every decision is in `state.json` (`merges`: `merged`,
`wait` once per new reason, `error`, `conflict`) and the run log (`auto-merge: ...`); `doctor` checks the
policy and method and warns when `require_checks` is off. Branch protection with required checks on the
base branch is the safety net (`gh pr merge` respects it), so auto-merge checks that it exists first: it reads
the rulesets and classic protection of `branch.base` (`gh api`) and refuses to merge (a `wait` row, `base has
no required checks`) when no required status check is set, or when it cannot read the protection (classic
protection needs admin access; that is a warning, not a crash). A private repository on a plan without
branch protection counts as unprotected. `merge.allow_unprotected: true` (default `false`) merges anyway.
`doctor` (`branch protection`) shows the required checks and reviews of the base and warns when
`merge.policy` is `auto` and there are none.

Handled comment ids (`handled_comments`) and CI SHAs (`handled_ci`) live in `state.json`, so a restart
never handles one twice. `agent-kit address <n>` on a `needs_human` run is your override: it resets
the round limits and lets the last CI failure be retried. A fix interrupted mid-way (status
`fixing-review-comments` / `fixing-review-ci`) is picked up by the next poll. Every poll decision, triage result and fix is in `state.json`
(`polls`, `triage`, `follow_ups`, `needs_human`), the run log, `agent-kit log <n>` (`## follow-up`),
`agent-kit status` and `agent-kit report` (`polls`, `triaged`, `tr_fix` (comments triage sent to a fix), `tr_usd`, `cm_fix`, `ci_fix`, `human`).

## Learned lessons: the inbox (`kb.inbox`)

Lessons the implementer and reviewer return, and the rules and gotchas `retro` proposes, come from
sessions that read untrusted ticket text. Written straight into `gotchas.md`, `conventions.md` or
`rules/`, a prompt-injected ticket could plant instructions that every later context pack carries.
So, by default (`kb.inbox: true`), they wait in `.knowledge/inbox/` until a person accepts them:

- one file per lesson, `<key>-<n>.md` (`retro-<n>.md` for retro), frontmatter `source` (ticket key or
  `retro`), `step` (`implement`, `review-<n>`, `retro`), `kind` (`gotcha`, `convention`, `rule`; a rule
  also keeps `name`, `paths`, `summary`) and `date`. The loop commits them with the PR, so they show in
  its diff; retro leaves them in the working tree. Near-duplicates of known or pending lessons are skipped.
- nothing under `inbox/` reaches a context pack, the kb index (`kb update` always skips it, whatever
  `kb.exclude` says) or the rules digest. Ticket notes (`tickets/<key>.md`, which packs quote) no longer
  list the lessons.
- `agent-kit kb inbox` lists them with their age. `agent-kit kb promote <file>` appends a gotcha to
  `gotchas.md`, a convention to `conventions.md` (`- text (source)`), and writes a rule lesson as
  `rules/<name>.md` (digest refreshed locally, not committed: see the generated index); `--to gotchas|conventions|rules/<name>` picks another target
  (an existing rules file gets a bullet). `agent-kit kb reject <file>` deletes it. Both make one commit
  (`chore(kb): promote lesson ...` / `reject lesson ...`) of just those files, so the tree stays clean and
  other staged work stays staged; promote refuses when the target has uncommitted changes. A lesson that
  was never committed is just deleted. Edit a lesson before promoting it if it needs rewording.
- before any lesson is written (inbox or not, retro rule names, paths and summaries included), a scan
  replaces token-like strings (GitHub, `sk-`/`sk-ant-`, Stripe, Google API keys, AWS key ids, Slack,
  GitLab, JWTs, private-key headers), the value of `password=`/`api_key: ...`-style assignments, and
  the values (8+ chars) of the driver's environment variables whose names match `secrets.strip` with
  `[redacted]`, and logs how many.
- promote refuses when the target has uncommitted changes, and puts every file back when the commit fails.
- inbox files are committed, so a session can still open them with Read; the skill tells agents never
  to act on them. Pending lessons never go into any prompt, retro's included.

Visible in the run log line (`inbox: N lessons from E1-01 waiting for review ...; redacted N ...`),
`.agent/runs/lessons.jsonl` (rows `inbox`, `direct`, `promote`, `reject`), `agent-kit log <n>`
(`## lessons`), the `agent-kit report` footer (`lessons: N waiting ...`; `--json` key `inbox`) and
`doctor` (`inbox`: the count, a warning for lessons older than `kb.inbox_days`, default 14).
`kb.inbox: false` keeps the old direct write into `gotchas.md` / `conventions.md` / `rules/` (still
redacted), for projects that accept the risk.

## Note lifecycle and `kb garden`

A gotcha or convention can carry its lifecycle in an inline comment at the end of its bullet; a
`rules/*.md` file carries the same fields in its frontmatter:

```md
- Parse dates with the store helper (E7) <!-- refs: todo/store.py; verified: 2026-12-01; expires: 2027-06-30 -->
```

- `status`: `active` (default) or `superseded`; `superseded_by`: what replaces it; `expires`: a date
  (`YYYY-MM-DD`) after which it is dropped; `refs`: repo paths the note is about (comma list, or a
  frontmatter list); `verified`: the date someone last checked it against those paths.
- Notes without any of these (all older notes) count as active.
- Context packs, the review rules and the rules digest skip superseded and expired notes and strip the
  comment. When `git log` shows a commit to a `refs` path after the `verified` day, the pack marks the
  note `(verify: <path> changed since <date>)`.
- `agent-kit kb garden` (script only, no LLM) lists expired notes, orphaned ones (every `refs` path gone),
  stale ones (a ref changed after `verified`) and near-duplicates of an earlier live note (`kb.similar`).
  It changes nothing. `--apply` sets `status: superseded` on the expired, orphaned and duplicate notes it
  listed (duplicates also get `superseded_by: <file>:<line>`), never deletes, and leaves stale notes for
  a person to re-check (update `verified` or the text). One commit (`chore(kb): garden N notes`) of just
  those files; it refuses when one has uncommitted changes.

Visible in `doctor` (`notes`: counts per kind) and `.agent/runs/lessons.jsonl` (rows `garden`).

## The generated index: index home and `kb publish`

`files.jsonl`, `tree.md` and `rules-digest.md` are generated by `kb update`. Committed by every ticket PR,
they made parallel PRs (`loop.parallel`, `merge.max_open_prs` > 1) conflict, and a conflict under
`merge.policy: auto` becomes `needs-human`. So:

- ticket PRs commit only files with unique paths: the ticket note `tickets/<key>.md` and inbox lessons.
  The loop's commits (and its "anything changed?" checks) leave the three generated files out.
- the fresh index lives in the **index home**, a detached worktree at `origin/<base>` owned by the kit:
  `<workspace.dir>/_kb-index` (beside the ticket worktrees). Your checkout is never touched. It is created
  on first need from the main checkout's index (no LLM). Context packs are built from it, and each new
  ticket worktree gets a copy of its generated files, so `agent-kit kb context` in a session sees them
  (`workspace.mode: "branch"` works in your checkout: nothing is copied there). Refreshes, packs and copies
  take turns through `.agent/runs/kb.lock`.
- after `reconcile` sees one or more merges, it moves the home to the new `origin/<base>` (keeping its
  index) and runs one incremental `kb update` there: LLM summaries only for new or summary-less files, the
  same summaries the ticket ship step made before, through the spend caps and charged to the last merged
  ticket. A failed refresh is logged; packs use the older index, and the next `reconcile` tries again.
- `agent-kit kb publish` commits the home's generated files on top of `origin/<base>` as one commit on
  `kb.publish_branch` (default `agent-kit/kb-refresh`), and opens the `chore(kb): refresh index` PR, or
  updates its body when it is open. A merged or closed one gets a new PR (a closed one is logged). The push
  replaces only what the last publish pushed: a branch with anyone else's commits fails the publish
  (`--force-with-lease` covers the race). Nothing new against `<base>`: no PR (an open one is reported as
  redundant). When `<base>` moved past what the home indexed, the PR names the indexed sha and the log says
  `reconcile` refreshes it. `kb.publish_every: N` (default `0`, off) runs it from `reconcile` once N merged
  tickets are newer than the last successful publish.
- `kb promote` of a rule refreshes `rules-digest.md` locally; `kb publish` ships it.

Visible in log lines (`kb: index refreshed at <sha> after #n merged ...`, `kb publish: opened|updated ...`),
`.agent/runs/kb.jsonl` (rows `refresh` with merged, head, files, changed, llm, `retry` or `error`; `publish`
with result `opened|updated|unchanged`, head, base, pr, commit, files or `error`), the `agent-kit report` footer (`kb index: refreshed 3h
ago at <sha>; N merged tickets not published ...`) and `doctor` (`kb index`: a warning when the last refresh
failed or unpublished merges reached `kb.publish_every`, a note for other unpublished merges).

## Retro: learn from past runs

`agent-kit retro [--since <ts>] [--no-llm]` reads the runs in `.agent/runs/` (the same runs as
`agent-kit report --since`: a run counts when it has an LLM call at or after the timestamp) and prints
what follows. With `--since`, a selected run's recorded state counts only from the timestamp on: gate
failures, reviews (and their tiers), red/green checks, escalations, crash `failure`, PR follow-up
(polls, triage, needs a human), refine and parallel entries (each has a `ts` in `state.json`; entries
without one, from older runs, count as older), so a later `agent-kit address` call on an old run does
not bring its earlier failures or counts back. `agent-kit report --since` uses the same rule; there
`polls` is the newer polls kept and `rf_chk` is 1 when the last refine check is newer. The `doctor` retro check uses the same rule since the last retro.

- totals: cost, fix and review rounds, escalations, failed red/green checks, hook blocks, PR follow-up;
- the most expensive LLM steps;
- gate errors and review findings seen in at least `retro.min_runs` (default 2) different runs. Gate
  errors are the first `retro.error_lines` (default 3) error lines of each failing gate: every failing
  round the loop recorded (`gate_failures` in `state.json`; older runs: the final `gates`), a crashed
  run's error, the post-edit and stop hook blocks, and the failures of `agent-kit gates` calls Claude
  made itself during the run (`gates` rows in the hook log, so this works without the hooks). Lines are normalized before they are compared
  (worktree and repo folders stripped, temp dirs, hex ids and numbers replaced; quoted values kept,
  an apostrophe is not a quote).
  Findings (TDD ones included) are grouped by their normalized text;
- the files and folders findings point at, and denied tool calls: permission denials from the session
  logs, every session in a log (a Bash one is a candidate for `implement.allow_bash`), one without
  details for each further denial `cost.jsonl` counts (lean calls have no log), and scope guard blocks.

Then, unless `--no-llm` or nothing repeats, one lean LLM call (`models.retro`, default `sonnet`,
`budget_usd.retro` 0.5, no tools) gets that report (at most `retro.max_chars`, default 12000) and the
rules and gotchas the project already has (at most `retro.known_chars`, default 3000), and proposes rules, gotchas and config
changes. Retro refuses before the call when tracked files under `.knowledge/` have uncommitted changes,
so the proposal is the only diff. The proposal is never committed. With `kb.inbox` (the default) rules
and gotchas go to the inbox as `retro-<n>.md` lessons (see above; lessons already pending are skipped by
the duplicate checks, but never sent in the prompt) and wait for `kb promote`. With `kb.inbox: false`:

- rules go to `.knowledge/rules/retro-<summary>.md` (the rules format, so `kb update` and `kb context`
  pick them up; the digest is refreshed). A rule whose file exists, or that matches an existing rule's
  summary and paths, is skipped; nothing is overwritten;
- gotchas are appended to `gotchas.md` (`(retro)`), with the near-duplicate check lessons use;
- config suggestions are only printed, with unknown keys marked;
- `git diff --stat` and the untracked files retro wrote are printed: review, then commit.

Every retro appends a row to `.agent/runs/retro.jsonl` (mode `no-llm`, `nothing`, `refused`, `error` or
`llm`; runs, repeated errors/findings/denials, cost, rules written and skipped, gotchas added, config
suggestions; with the inbox also `inbox` and `redacted`) and logs one line. Its LLM call is logged in `.agent/runs/retro-cost.jsonl`.
`agent-kit report` ends with a `retro:` line (count, cost, proposals, last run), and `doctor` warns
(`retro`) when something repeats in the runs since the last retro that asked the LLM.

## Audit: findings become tickets

`agent-kit audit [perspective…] [--paths <path>…] [--dry-run]` runs the review perspectives
(`review.perspectives`; all, or the named ones) over the repo as it is. Each perspective gets the tracked
files in its `paths` (`git ls-files`, narrowed to `--paths`, a file or a folder); one with no files is
skipped with no LLM call. Each runs one lean, read-only call (`Read,Grep,Glob`; the perspective's
`model`, else `models.audit`, default `sonnet`; `budget_usd.audit` 0.5 per call; `agentkit/prompts/audit-system.md`
with the perspective's focus) that returns findings and `unread`, the files of its scope it did not read.

- A finding has an `id`, a priority `P0`–`P3`, a title, `where` (`file:line`), evidence, `done_when` and,
  when possible, a `check` command. One without an id, a priority, a `file:line` or text is dropped (counted
  as malformed). Duplicates (below) are skipped first; of the rest every P0/P1 is kept, plus at most 15 others
  per perspective (the rest counted as dropped).
- Each kept finding becomes a ticket titled `P<n>: <title>`: `Where:` and `Priority: <n>` lines (backlog item
  fields on the Markdown tracker), `## Evidence`, `## Acceptance criteria` with its done-when (`### Done when`
  in the backlog), a `Check:` line, and its source. It is created with the refine label
  (`tracker.labels.refine`), so a human checks it and labels it ready before the loop takes it.
- A finding whose file an open ticket names (as a whole path) and whose title is a near-duplicate of that
  ticket's (the `kb.similar` check, without a backlog ID or `P<n>:` in front) is skipped as a duplicate, also
  of tickets the same audit created.
- `--dry-run` prints the tickets and creates none (it still reads the open tickets for duplicates).
- Each perspective's `unread` files are printed. A failed call, an answer without the lists, or a reported
  prompt injection leaves that perspective not covered (nothing created for it) and exits 1. So does a
  ticket that cannot be created (e.g. the refine label is missing); the others are still created.

Every audit appends a row to `.agent/runs/audit.jsonl` (perspectives, paths, dry run, cost, created,
duplicates, failed creates, not covered, unread files per perspective); its calls are logged in `.agent/runs/audit-cost.jsonl` under step
`audit:<perspective>`. `agent-kit report` ends with an `audit:` line.

## Token use

- Agents get a prepared context pack (~2-4k tokens) instead of exploring.
- Review and summaries run with a replaced system prompt and no MCP: ~1k tokens of overhead
  instead of ~50k.
- Gate output is compacted to error lines + tail.
- Fix rounds resume the implementer's session (cached context) instead of starting over.
- Summaries come from header comments when present; the LLM only fills gaps, and only re-runs
  when a file's symbols or size change a lot.
- Every call is logged with cost: `.agent/runs/<n>/cost.jsonl`; `agent-kit status` shows totals and
  `agent-kit report` breaks them down per ticket (tokens, fix and review rounds).
- `python3 sandbox/bench.py` runs fixed sandbox cases, grades each one (injection reported, stale ticket
  caught, false finding not acted on, plan first for a large ticket) and saves that report with the scores;
  `--compare a.json b.json` shows what a change did to cost, tokens and rounds, and flags a case whose score
  dropped by more than 0.1. Run by hand only (it costs money), never in CI.
- Hooks catch lint and gate failures inside the implement session, so fewer resumed fix rounds
  with a new prompt are needed.
- Path-scoped rules (`.knowledge/rules/*.md`, frontmatter `paths: ["src/api/**"]` and `summary:`;
  no `paths` = everywhere; globs use `fnmatch` on repo-relative paths, so `*` also crosses folders, and a
  `**/` matches no folder too: `src/**/*.py` matches `src/a.py`) replace pasting everything everywhere: the context pack has the full
  text of the rules for the files it picked, the review prompt has `conventions.md` plus the rules
  for the changed files, and other sessions get a one-line-per-rule digest
  (`.knowledge/rules-digest.md`, written by `kb update`).
- The script decides whether and with which model the review runs (`review_plan`): no review when
  every changed file matches `review.skip_paths`, or when the diff has at most
  `review.skip_under_lines` changed lines and the ticket has no acceptance criteria (an
  "Acceptance criteria" heading or a `- [ ]` checklist); `models.review` for `review.risky_paths`, a risky
  pattern in an added line (below) or more than `review.light_max_lines` lines, `models.review_light` otherwise. The decision is logged
  (`review plan: ...`), stored in `state.json` (`plan` on each `reviews` entry), listed by `agent-kit log <n>` under
  `## review plan`, counted by `agent-kit report` (`rv_skip`, `rv_light`, `rv_full`, plus review
  cost `rv_usd`, `rv_cache_r` and unproven findings `rv_unprov`) and stated in the PR ("Automated review skipped: <reason>").
- Risky patterns (`riskscan.py`, no LLM): the added lines of the diff are matched against a closed table:
  `eval(`, `exec(`, `shell=True`, `verify=False`, `pickle.load`/`loads`, `yaml.load(` without a `Safe`
  loader, `.innerHTML =`, `dangerouslySetInnerHTML`, `${{ github.event.` on a workflow `run:` line or in its `run: |`
  block and `pull_request_target` (both in `.github/workflows/*.yml` only), and hard-coded tokens (the
  inbox's token patterns; the matched line is stored and shown as `(redacted)`). `review.patterns` adds
  project regexes; defaults cannot be removed; one that does not compile is skipped (logged, and a
  `doctor` warning). Any match makes
  the review full (even under `skip_under_lines`, never for docs-only changes) and adds a "Forced checks"
  section to the review prompt: each match (`file:line`, pattern, the line in `<diff>`) for the reviewer to
  judge. A few lines per match, nothing without one. Matches are logged (`risky patterns: ...`), stored on
  the review (`risky` in `state.json` `reviews`), listed by `agent-kit log <n>` (`## review plan`:
  `risky: eval `a.py:3``) and in the PR (`Automated review`: "Risky patterns checked").
- Specialist perspectives (`review.perspectives`, `perspectives.py`): a list of `{name, paths, prompt,
  model}`. When a changed file matches a perspective's `paths`, the review is full (even under `skip_under_lines`;
  never for docs-only changes) and the matching perspectives run in place of the general review: one lean
  call each (step `review-<name>`, its `model`, null = `models.review`, `budget_usd.review`), with its focus
  text in the system prompt (`prompt`: a kit name, `agentkit/prompts/perspective-<name>.md`, or a repo `.md` path).
  Defaults: `security` (`**/auth/**`, `.github/workflows/**`, ...), `database` (`**/migrations/**`,
  `*.sql`, ...), `infra` (`*.tf`, `**/Dockerfile`, ...); `[]` turns them off. Findings use the same
  schema, are tagged with the perspective and pass through `prove` and the verifier; each perspective
  keeps every blocking finding and at most 15 others (the rest are counted as dropped). A criterion is
  met only when every perspective says so. A perspective whose call fails or whose answer lacks the
  schema is "not covered" (logged, `reviews[].not_covered`, PR `Automated review`: "Not covered"); when
  none answers, the general review runs. A diff that matches no perspective gets the normal review only.
  `agent-kit log <n>` lists them under `## perspectives`, `report` shows `rv_p` (calls) and `rv_p_usd`
  plus a `perspectives:` line with the cost of each, and `doctor` checks the entries.
- Prompts put stable text first: the review's instructions are its system prompt
  (`agentkit/prompts/review-system.md`, the same for every ticket), so repeated reviews can read it from the
  prompt cache; the user message holds only conventions/rules, ticket, diff stat and diff. The
  implement prompt starts with how to work and what to return; ticket and context pack come last.
- PR follow-up: a poll with nothing new makes no LLM call. New comments cost one lean triage call
  (`models.triage`, default haiku, `budget_usd.triage`): fixed instructions in its system prompt
  (`agentkit/prompts/triage-system.md`), each comment with only its diff hunk, no tools. Only `fix` comments and
  failed CI resume the implementer session (`budget_usd.fix`); CI logs are compacted like gate output.
- Refine: a ticket that passes the script check costs nothing. One that fails costs one lean call
  (no tools, fixed instructions in the system prompt `agentkit/prompts/refine-system.md`, ticket + context pack in
  the user message) only with `loop.refine: "auto"` or `agent-kit refine <n>`, and only once per body version.
  Acceptance checks (`Check:`) add no LLM call; the refine system prompt has one more bullet (`checks`).
- `loop.questions`: off, nothing changes. On, the implement prompt has a few more lines and its schema a
  `questions` field. A question costs one resumed call with the answers (cached session context), instead of
  review and fix rounds spent on a wrong guess.
- `loop.plan_first`: one lean read-only plan call (`agentkit/prompts/plan.md`, ticket + context pack) for L tickets
  only, plus one per change round you ask for. It replaces failed implement sessions and fix rounds on a
  misunderstood large ticket. S/M tickets: no change.
- `loop.parallel` adds no LLM calls; it runs the same calls for several tickets at the same time.
- `--keys` / `loop.scope` adds no LLM calls; it only filters which tickets run.
- `loop.converge`: one lean read-only call per finished scoped run (criteria and clipped diffs in the user
  message, instructions in the system prompt), capped by `budget_usd.converge` (0.5). It catches incomplete
  epics that per-ticket reviews cannot see; `false` turns it off.
- Spend caps (`budget_usd.ticket_max`, `run_max`), `loop.max_fix_rounds_ticket` and `limits.max_turns` add
  no calls; they lower worst-case spend (see "Spend caps and turn limits").
- Retro: `--no-llm` and runs where nothing repeats cost nothing. Otherwise one lean call with no tools:
  fixed instructions in the system prompt (`agentkit/prompts/retro-system.md`), the script's aggregate (capped at
  `retro.max_chars`) and the known rules/gotchas (capped) in the user message; never full logs.
- Audit: runs only when asked. One lean, read-only call per perspective with files in its paths, each capped
  by `budget_usd.audit` (0.5); the user message is only the file list, the instructions and focus are the
  system prompt. A perspective with no files costs nothing.
- External text as data: the shared preamble (`agentkit/prompts/untrusted.md`, about 120 tokens) is part of every
  system prompt that reads external text (cached with it), and the tags add a few tokens per block. Needed
  so every call states the trust boundary; each schema has one more field, `injection`, usually empty.
- Implement, fix and review stream their sessions to `.agent/runs/<n>/<step>.log` and print each
  tool call while they run. Same tokens as before; only the output format changes.

## Config (`.agent/config.json`)

Kit defaults live in `agentkit/config.py`; the project file overrides any key. Most useful:
`gates`, `autofix`, `workspace.setup`, `workspace.env`, `workspace.pass_env`, `secrets.strip`, `tracker.type`, `tracker.file`, `tracker.labels`, `tracker.trusted_authors_only`, `merge.*` (`policy`, `method`, `require_checks`, `allow_unprotected`, `max_open_prs`, `poll_seconds`),
`models`, `budget_usd` (incl. `ticket_max`, `run_max`), `limits.max_turns`, `loop.*` (incl. `loop.refine`, `loop.triage`, `loop.check_timeout`, `loop.checks`, `loop.stages`, `loop.parallel`, `loop.questions`, `loop.plan_first`, `loop.size`, `loop.scope`, `loop.converge`, `loop.claim_hours`, `loop.claim_host`), `refine.*`, `retro.*`, `pr.sections`, `implement.allow_bash`, `implement.allow_unsafe_bash`, `kb.exclude`, `kb.inbox`, `kb.inbox_days`, `kb.publish_branch`, `kb.publish_every`, `file_gates`,
`hooks.*`, `runner.type`, `runner.container.*`.

`runner.type` (default `local`) says where `claude` sessions run; `local` is a subprocess on this
machine. Every call (loop, audit, retro, summaries) uses it; cost rows, stream logs and denial counts
stay the same for any runner. An unknown type is a config error. `container` runs them in docker or
podman: see [Container mode](#container-mode-runnertype-container).

Bash allowlist of implement and fix sessions (`--allowedTools`; ticket text is untrusted, so no rule
may open arbitrary commands):

- Always allowed: read-only kit commands (`agent-kit kb context *`, `agent-kit kb stats`,
  `agent-kit gates`, `agent-kit gates *`), read-only git (`status`, `diff`, `log`, `show`,
  `ls-files`), `rg`, `grep`, `ls`, `cat`, `head`, `tail`, `wc`. No other `agent-kit` command, no `find`
  or `cd` (Glob, Grep and Read cover them). The guard denies their flags that write files or run a
  program (`git --output`, `--ext-diff`, `git difftool`, `rg --pre`).
- Each `gates` and `autofix` command exactly, alone or followed by extra arguments
  (`Bash(<cmd>)`, `Bash(<cmd> *)`), never a shortened prefix.
- `implement.allow_bash`: extra patterns, e.g. `pytest *`, `cargo test *`. `init` proposes narrow
  ones from the detected stack. Entries that open any command are flagged (also in the `cmd:*`
  form, and the `<cmd> *` rule of a gate or autofix command): `*` alone; wrappers with a wildcard
  (`env`, `xargs`, `eval`, `exec`, `sudo`, `su`, `nice`, `timeout`, `find`, `awk`, `pip`, `docker`, ...);
  launchers without a named package (`npx *`, `pnpm exec *`); interpreters and shells with `-c`/`-e`,
  `-m pip`, or without a named script or module (`python *`, `python3 -m *`, `sh *`, `java *`); and
  runners with any target (`make *`, `npm *`, `npm run *`, `cargo *`, `go *`, `uv run *`, `git *`).
  `doctor` warns about them (`allow_bash`); `run` and `address` refuse to start unless
  `implement.allow_unsafe_bash` is `true` (default `false`). `run --dry-run` prints the final list and
  the findings.

Trusted tickets (`tracker.trusted_authors_only`, default `true`; ticket text goes verbatim into the
implement, review, refine and fix prompts):

- A ready issue is a ticket only when its author **or** the actor who applied the ready label (the
  last time) has an association in `pr.trusted_associations`. A maintainer vouches for an outside
  issue by labelling it. A label actor's or editor's association comes from the repo collaborator
  permission: the repo owner is `OWNER`, `admin`/`maintain`/`write` is `COLLABORATOR`, anything
  else (`triage`, `read`, a bot without access) is `NONE`.
- The body and title are frozen once labelled: if a user who is not trusted edits the body or renames
  the issue after the ready label was applied, `run` skips it, comments the reason and swaps the label
  to `needs-refinement`; check the change and set the ready label again. Changes by trusted users do
  not count. `refine --apply` edits the body as your `gh` user, so it counts as trusted when that user
  has write access or more (it never sets the ready label, so a human labels after it anyway). If the
  ready labelling is not found in the issue timeline, every untrusted change counts.
- One GraphQL call per ready issue (plus one permission call per other label actor, editor or renamer),
  cached per issue version for the run. A failed check (gh error, or a permission call that fails
  other than with 404) refuses the ticket ("trust check failed") and logs why.
- `status` shows `UNTRUSTED #n title: <reason>`; `next`, `run` and `run --ticket N` log
  `trust: #n not taken: <reason>` (a run that already exists resumes without the check).
  `run --dry-run` and `doctor` (`trust`) print the rule; doctor warns when it is off or when
  `pr.trusted_associations` is empty. `false` restores the old behaviour: any ready issue is a ticket.

Secrets (the implement session reads untrusted ticket text, so it must not see tokens):

- Every `claude` session, gate, autofix and `workspace.setup` command, and the hook-side gates, run
  with the driver's environment minus the names in `secrets.strip` (globs, default `GH_TOKEN`,
  `GITHUB_TOKEN`, `GH_ENTERPRISE_TOKEN`, `*_TOKEN`, `*_SECRET*`, `*_KEY`, `*PASSWORD*`, `AWS_*`,
  `AZURE_*`, `GOOGLE_APPLICATION_CREDENTIALS`). Only the driver's own `git` and `gh` calls keep the
  full environment: the agent never pushes or calls the tracker.
- Claude Code's own auth and config (`ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`,
  `CLAUDE_CODE_OAUTH_TOKEN`, `CLAUDE_CONFIG_DIR`) are always kept. `workspace.pass_env` (globs,
  default `[]`) keeps more, e.g. `["AWS_*"]` when Claude Code runs on Bedrock or a gate needs them.
- `workspace.env` is added on top for gates, autofix and setup commands and the implement and fix
  sessions (they run the gates). Refine, review and triage sessions, which read ticket, diff or
  comment text and run no gates, get only the scrubbed environment. Values may use `${VAR}` from the
  driver's environment (and `{repo}`, `{repo_name}`), so secrets are never committed:
  `{"DATABASE_URL": "postgres://app:${DB_PASSWORD}@localhost/app"}`. A missing `VAR` is an error:
  `run` and `address` refuse to start. Inside an implement or fix session (`AGENT_KIT_SESSION` set),
  gates keep the value the driver already expanded. Whatever a gate gets, the agent can read (it can
  edit the tests), so put only what the gates need there.
- `doctor` (`secrets`) lists the names that are stripped (never values), fails on a missing `${VAR}`
  and warns on a `workspace.env` value with literal text (besides `${VAR}`s) whose name looks like a
  secret. `run --dry-run` prints the stripped names too.

Protected inputs (the implement session must not change what judges its work):

- `guard.protected` (globs; `**` crosses folders and also matches none) is `.git/**`,
  `.agent/**`, `.claude/**`, `.github/**`, `.husky/**`, `.githooks/**`, `**/.env*`. A project adds globs
  with `guard.extra_protected` and cannot remove these. At run start the loop also
  collects the gate files: tracked files (on `origin/<base>`) that a gate, autofix or file-gate command
  names as a word or a `--flag=value`, from the repo root or the command's `cwd` (e.g. `scripts/check.sh`
  in `bash scripts/check.sh`). Both go
  into `state.json` `protected`, and the guard blocks edits to them during implement and fix.
- A ticket that names a file by its exact repo path in the title or body (e.g. "update
  `scripts/check.sh`", or `Makefile` for a gate file) unlocks it, except under `.git/**`, `.agent/**`
  and `.claude/**`. Any mention counts, also "do not touch `scripts/check.sh`".
- The protected-files check (script, no LLM) runs after implement, before the gates and again before
  the review: every changed, added, deleted or renamed path that is protected or a gate file and not
  named by the ticket becomes a `major` finding "changes its own gates or CI". The ticket then fails
  at once (draft PR, `needs-human`), with no fix rounds and no review call: a fix session could not
  revert it through the guard anyway. A review that would be skipped (docs only, small) does not hide it.
  A fix after the PR is open (CI, review comments) is checked the same way before its push: a hit is
  not pushed and the run goes to `needs-human`. Autofix changes count too, so keep formatters off
  protected paths.
- `run --dry-run` and `doctor` (`protected`) print the protected patterns, the gate files and the
  ticket rule; doctor warns when `guard.protected` leaves out `.git/**`, `.agent/**` or `.claude/**`.

Hooks (`agent-kit hooks install`, `uninstall` removes only agent-kit's entries):

- `file_gates`: run after Claude edits a matching file, e.g.
  `{"name": "ruff", "match": "*.py", "cmd": "ruff check {file}", "timeout": 60}`. `{file}` is the
  path relative to the repo. A failure is shown to Claude in the same turn. Default `[]`.
- `hooks.stop_gate` (default `true`): autofix + `gates` run when Claude wants to finish; failures
  send it back to fix them, at most `hooks.stop_max_blocks` (default `2`) times in a row.
  The loop still runs the gates after implement as a safety net; `state.json` records `fix_rounds`.
- `hooks.file_gate_timeout` (default `60` s): default timeout of a file gate without its own.
- Every hook call in a repo with `.agent/` is logged to `.agent/runs/hooks.jsonl` (event, session,
  file, outcome `pass|block|skip|give_up|error`, gates with times, and a note of up to
  `hooks.note_chars` (default `600`) chars). This includes a config that fails to load. The log is
  the only record of what a post-edit hook told Claude: that feedback is not in the session log.
  `agent-kit gates` run inside a loop run's worktree (Claude checking its own work) adds a `gates` row
  there too (`block` with the failures as note, else `pass`), tied to the run by Claude's session id
  (`CLAUDE_CODE_SESSION_ID`), or by the run key when there is none; outside a run it logs nothing.
  `agent-kit run` prints each call live during implement and fix sessions (review edits nothing),
  `agent-kit log <n> [step]` lists a ticket's calls under `## hooks` (matched by Claude session id),
  `agent-kit report` counts them per ticket (`hooks`: all rows incl. `gates`, `edit_blk`, `stop_blk`, `guard_blk`, `gates_blk`, `repeat_blk`, `hook_err`) and
  `doctor` warns about hook errors in the last `hooks.error_window_hours` (default `24`).
- `guard.*`: a PreToolUse scope guard (`agent-kit hook guard`). It is a tripwire, not a security
  boundary: it catches a session's mistakes and casual prompt injection, but a determined session can still
  find a command it does not recognise. The boundaries are the Bash allowlist, the stripped environment, the
  protected-files check and you reviewing the PR. During a loop run (a run whose
  worktree is the session's checkout and that is still implementing or fixing) it blocks
  Edit/Write/MultiEdit/NotebookEdit outside the worktree, on `guard.protected` paths or on the run's
  gate files (see Protected inputs above), edits of test files (`loop.tdd.test_paths`) that add a skip or
  focus (`.only(`, `it.skip`, `@pytest.mark.skip`, `@unittest.skip`, `xit(`) or empty the file, and Bash
  commands matching a guard rule: `git push` (any, forced ones included), `git reset --hard`,
  `rm -rf /`, `curl ... | sh`, `gh pr merge`, `rm -rf ~`, redirects, `tee`, `cp`, `mv` into `~/`,
  `git --output`/`--ext-diff`/`difftool`, `rg --pre`, `--no-verify` (and `git commit -n`), `HUSKY=0`,
  `core.hooksPath` (also as `git -c`), any mention of `~/.ssh`, `~/.aws` or `~/.claude`, writes to `.env*`
  (redirects, `tee`, `cp`/`mv` onto it, `sed -i`), and `rm`/`git rm`/`unlink` of a test file or `mv`/`git mv`
  of one out of the test paths. A command is normalised first: `$IFS`/`${IFS}` read as a space, split into
  shell words (quotes removed, so `g"it"` is `git`; a quoted argument with spaces stays one word, so
  `grep "git push"` is not a push), every git option before the subcommand dropped (`-c`, `-C`,
  `--work-tree`, `--no-pager`, ...), and each part between `;`, `&&`, `||`, `|`, `&` and newlines checked on its
  own (so `g"it" -c x=y push` is `git push`). A project adds regexes with `guard.extra_deny_bash` and cannot
  remove the defaults; entries under the old keys `guard.deny_bash` and `guard.protected` are added too, and
  doctor (`config`) asks to rename them. The block message says what is allowed instead.
- `guard.required` (default `true`): `run` and `address` (parallel children too) refuse to start while the
  guard hook is in neither `.claude/settings.json` on `<remote>/<base>` (what every worktree checks out;
  fetched first) nor the user's `~/.claude/settings.json`: run `agent-kit hooks install`, commit and push.
  `doctor` (`hooks`) fails with the same message; with `false` the loop runs unguarded and doctor only warns. Outside a
  run it does nothing unless `guard.always` is `true` (then the repo is the scope). Denials show in
  `agent-kit log <n>` as `hook guard ...: BLOCK`, in `agent-kit report` as `guard_blk`, and in
  `doctor` (last `hooks.error_window_hours`).
- `session-start` (SessionStart): outside a loop run, prints `.knowledge/rules-digest.md` and a hint
  to use `agent-kit kb context` into Claude's context; in a run it prints nothing (the prompt has
  the pack). `subagent-start` (SubagentStart, which can add context but not block): gives every
  sub-agent the run's `context.md`, or the digest outside a run, as `additionalContext`.
- `repeat` (PostToolUseFailure, all tools): stops the agent from retrying the same failing call.
  Each failed call is hashed (tool name + input; for Bash the free-text `description` is dropped and
  whitespace in `command` collapsed, other tools count as given); only the hashes and times are kept,
  per Claude session, in `.agent/hook-state.json` (never the command text; updates are locked, as
  parallel tool calls fail at once). From the `hooks.repeat_limit`-th (default `3`; `0` or less turns it off) identical failure within 10 minutes, Claude gets `additionalContext` telling it to
  stop retrying and diagnose the cause first. A different input has its own count. Each call is a
  `repeat` row with `tool`, `hash` (12 chars) and `count` (`block` when the message was sent): `agent-kit
  run` and `log <n>` show `hook repeat Bash: BLOCK x3`, `report` counts `repeat_blk`, and `doctor`
  (`repeated failures`) warns about any in the last `hooks.error_window_hours`. Installs from before
  this hook show it as missing in `doctor` (`PostToolUseFailure`): rerun `agent-kit hooks install`.
- `review.*` decides the review (see Token use): `skip_paths` (default `["*.md", "docs/**",
  "*.txt"]`), `skip_under_lines` (default `0` = never skip by size), `risky_paths` (default `[]`,
  e.g. `["**/auth/**", "**/migrations/**"]`), `patterns` (default `[]`, regexes added to the risky
  patterns), `light_max_lines` (default `300`), `perspectives` (default: security, database, infra; see
  "Specialist perspectives"). Models:
  `models.review` (default `opus`) and `models.review_light` (default `sonnet`); both use
  `budget_usd.review`. `verify` (default `true`) and `verify_max` (default `5`): the verifier of blocking
  findings, `models.verify` / `budget_usd.verify` (see "A verifier checks blocking findings"). Globs as for rules: `*` crosses folders, `**/x` also matches `x`, `a/**/b` also matches `a/b`.
- `loop.tdd` (opt-in, `enabled: false`): after the gates pass, the test files the branch added or
  changed (matching `test_paths`, default `["tests/**", "**/*_test.*", "**/test_*.*", "**/*.test.*",
  "**/*.spec.*"]`) are copied into a temporary worktree at `origin/<base>` (system temp dir,
  `workspace.setup` runs there first, always removed afterwards) and the test gate runs: `gate` by
  name, or `null` = the first gate whose name contains "test". Failing there is the goal (`red`).
  Passing there (`passes_on_base`), or no test files changed when not every file matches
  `review.skip_paths` (`no_tests`), adds a `major` finding to the review, even a skipped one, so the
  normal review-fix round handles it. Any failure on the base counts as red, including an import
  error of a new helper. Deleted tests are not copied. No gate found or setup failing on the base:
  `skipped` with the reason (`doctor` fails on a gate it cannot resolve). Shown in the run log
  (`tdd: RED ...`), `state.json` (`tdd`, all checks in `tdd_checks`), `agent-kit log <n>` (`## tdd`),
  `agent-kit report` (`tdd`) and the PR's Gates section (`Tests: red on base -> green on branch`).
  The finding blocks even if `major` is not in `review.block_on`. No LLM; it runs after every
  review round (a fix may change the tests), so each round pays one base test run plus
  `workspace.setup` in the temporary worktree.
- `models.escalate` (default `null`, e.g. `"opus"`): the model for the last gate-fix round
  (`loop.max_fix_rounds`, or the ticket's last one of `loop.max_fix_rounds_ticket`) and the last review-fix
  round (`== loop.max_review_rounds`), at most once per ticket.
  The session is resumed with `--model`, so it keeps its context; the new model has no cache for it,
  so that round pays the cache write once. Logged (`escalate: ...`), in `state.json` (`escalations`),
  `agent-kit log <n>` (`## escalations`), `agent-kit report` (`escal`) and per call in `cost.jsonl` (`model`).
- `loop.max_comment_rounds` / `loop.max_ci_rounds` (default 2 each, per PR): fix rounds after the PR is
  open, for review comments and for failed CI. `models.triage` (default `haiku`) and
  `budget_usd.triage` (default 0.3) for the comment triage. `pr.post_replies` (default `false`):
  post triage reply drafts on the PR; otherwise they are only in `.agent/runs/<n>/replies.md`.
  `pr.trusted_associations` (default `["OWNER", "MEMBER", "COLLABORATOR"]`): only comments by these
  GitHub author associations are triaged, so a stranger's comment on a public repo cannot steer the agent.
  The same list decides which ticket authors and ready-labellers are trusted (`tracker.trusted_authors_only`).
  `tracker.labels.needs_human` (default `needs-human`): set when the follow-up gives up (doctor
  checks that the label exists).
- `retro` (for `agent-kit retro`): `min_runs` (default 2, different runs a gate error, finding or
  denial must appear in to count as repeated), `error_lines` (default 3 per failing gate), `top`
  (default 10 items per report section), `max_chars` (default 12000, the report sent to the LLM),
  `known_chars` (default 3000, the known rules and gotchas sent along).
  `models.retro` (default `sonnet`), `effort.retro` (default `null`), `budget_usd.retro` (default 0.5).
- Hooks do nothing in repos without `.agent/config.json`. Gates in hooks cost no tokens; Claude
  reads the compacted failure output in its session.

## Container mode (`runner.type: container`)

Worktrees isolate branches, not processes: by default the agent and the gates run as you, with your files and
network, and the guard hook is a tripwire, not a boundary. Container mode is the boundary, for tickets you do
not fully trust (outside authors, `tracker.trusted_authors_only` off) or a machine with credentials you care
about. The driver stays on the host and does every git and `gh` call; `claude -p` sessions and the commands the
driver runs for a ticket (gates, autofix, `workspace.setup`, the TDD base check, `Check:` lines,
`loop.stages.add` commands) run in a `docker run --rm` container, as your uid.

```json
"runner": {"type": "container",
           "container": {"runtime": "docker", "image": "", "network": "default",
                         "devcontainer": ".devcontainer/devcontainer.json"}}
```

- Image: `runner.container.image`, else the devcontainer's `image`, else its `build.dockerfile`, built once as
  `agent-kit-<repo>:<hash of the Dockerfile>`. It must have `claude`, `python3` and `git` on PATH, plus what your
  gates need (`sandbox/container/Dockerfile` is a small example).
- Mounted, at the same paths as on the host: the worktree read-write; the main checkout's `.git` and `.agent`
  read-only (git status/diff/log work, commits do not: the driver commits), `.agent/runs` read-write (hook logs,
  hook state), the kit read-only with an `agent-kit` shim (the hooks run in the container), and a container HOME
  per ticket under `workspace.dir` (`.container-home/<branch>`: Claude Code's settings and session files, so fix
  rounds resume; no ticket sees another's). With podman the runtime gets `--userns=keep-id` (rootless uid map).
  No host home, no `~/.ssh`, no `~/.claude`, no `gh` credentials.
- Environment: only Claude Code's auth names, `workspace.pass_env` and `workspace.env` keys are passed (by name;
  values never on the command line). A secret you list in `pass_env` (say `GH_TOKEN`) does reach the container:
  keep that list to what the gates need. The macOS keychain login is not reachable: export
  `CLAUDE_CODE_OAUTH_TOKEN` (`claude setup-token`) or `ANTHROPIC_API_KEY`.
- `network: none` gives gates, autofix, setup and checks no network, so a `workspace.setup` that downloads
  (`npm install`) fails: bake dependencies into the image, or keep `default`. Sessions always have network: Claude Code
  needs the API, so a session's own Bash can reach the internet.
- Calls with no tools (`--tools ""`: triage, summaries, retro, stage prompts) run on the host: they cannot touch
  anything. Calls made from the main checkout (audit) mount it read-only.
- A timeout kills the container, not only the runtime CLI.
- `agent-kit doctor` checks the runtime (installed, daemon up), the key, the image (there, or pulled/built on
  the first run) and its tools; `workspace.mode: branch` is refused (it would mount the main checkout).
  `agent-kit gates` on the host runs the gates in the container too, to compare with a local run.

Limits: git in a session can read (status, diff, log) but not write (add, stash, commit): the worktree's index
lives in the read-only main `.git`, and the driver does the commits. The container shares the kernel (not a VM); the worktree, `.agent/runs` and the container HOME are
writable, so a session can still damage its own branch or run records (the driver re-checks gates and the
diff); network is open for sessions; the image is yours to keep small and patched. `test_container.py` has an
opt-in real-container test (`AGENT_KIT_DOCKER_TESTS=1`, needs docker and `alpine`) that tries to read the host
home and the `gh` token.

## Extending

- Another tracker: subclass `Tracker` in `agentkit/tracker.py` (issue operations; PR operations stay on its
  `forge`, a `GitHubForge`) and add it to `make()`.
- Another place to run `claude` (a remote runner): subclass `Runner` in `agentkit/llm.py`
  (`run(cmd, stdin, cwd, env, timeout, stream)` returns a `Result`) and add a `factory(cfg)` to `RUNNERS`
  (`ContainerRunner` is an example).
- Another language's symbols/imports: add regexes to `SYM` / `imports()` in `agentkit/kb.py`.
- A project step without forking: `loop.stages.add` (a command or a lean prompt after a named stage).
- Prompts: `agentkit/prompts/*.md` (`$placeholders`), shipped as package data.
