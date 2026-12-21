# agent-kit — agent notes

A stack-independent CLI that runs a ticket loop and keeps a project knowledge base. Design rule:
scripts do everything that needs no judgment; the LLM is called only to implement, fix, review
and summarize. Read `README.md` for the flow.

## Constraints

- Python 3.10+ standard library only. No third-party packages. External tools: `git`, `gh`, `claude`.
- Every LLM call goes through `agentkit/llm.py` (`claude -p`) so it is logged with cost. Use
  `lean=True` (replaced system prompt, no MCP) unless the call must edit code.
- Nothing project-specific in the kit. Project differences go in `.agent/config.json`, with
  defaults in `agentkit/config.py`.
- Keep token use visible: a change that adds an LLM call or grows a prompt must say why in the PR.
  `tests/test_prompt_sizes.py` caps the bytes of every `agentkit/prompts/*.md` and `skills/agent-kit/SKILL.md`
  in one `CAPS` table: a new prompt needs a cap, and raising one is a one-line diff to justify in the PR.

## Layout

- `agentkit/cli.py`: commands. `llm.py`: the only LLM caller (`claude -p` command, cost rows, stream logs; `Runner`/`LocalRunner`/`ContainerRunner` by `runner.type`, `RUNNERS` factories take cfg, `bound(cfg)`). `container.py`: container mode (`runner.type container`): pure `docker run` argv (`mounts`, `forwarded` env names, per-ticket `home`, network), image from config/devcontainer/Dockerfile build (`ready`, cached), `Command`/`sh_for` (gates, autofix, setup, TDD and `Check:` commands in the container), `problems`/`probe_argv` for doctor. `loop.py`: ticket loop (its built-in stages call Loop methods). `stages.py`: the ticket's stage list, no git or tracker calls (Stage/Result, `loop.stages` disable/add, the runner with resume at the same head, `log` lines). `kb.py`: knowledge base. `kbhome.py`: index home (kit worktree at origin/<base> with the fresh generated index; refresh after merges, `kb publish`).
  `tracker.py`: issue trackers (`Tracker` ABC, `GitHub`, `Markdown`) and the PR host (`GitHubForge`, `Loop.forge`). `backlog.py`: the Markdown backlog format, pure (parse, problems, status/body/note writes). `gates.py`: gates and autofix. `allowlist.py`: Bash allowlist
  of implement and fix sessions and its lint. `agentenv.py`: environment of sessions and gates (secrets stripped). `trust.py`: which ready issues may become tickets (trusted author or labeller, frozen body and title). `guardrules.py`: the guard's rules, pure (Bash command normalised before the deny rules match, test skips and deleted tests). `protect.py`: what sessions must not change (guard.protected, gate files) and the protected-files check. `stale.py`: stale-ticket triage before implement (named paths deleted, overlapping open PRs, `Check:` lines). `summary.py`: the Done / Not done / Needs you block (end of `run`, `status`, PR `## Status`, needs-human comments, `report --json` `summary`), pure, from state.json. `untrusted.py`: external text as data in prompts (`wrap` in tags with closing tags escaped, the shared `agentkit/prompts/untrusted.md` preamble, `reported` reads a model's `injection`; `loop.Injected` stops the ticket). `inbox.py`: learned lessons in `.knowledge/inbox/` (secret redaction, `kb inbox/promote/reject`), never in context packs. `perspectives.py`: specialist review perspectives, pure (`review.perspectives` defaults, `select` by changed paths, `focus` prompt text, per-perspective `cap`, `merge`, PR/log lines, doctor `problems`). `claims.py`: claims across machines, pure (the claim comment marker, live or orphaned by `loop.claim_hours`, the earliest live claim holds the ticket); trackers store them (`claims/claim/release`: GitHub comment + assignee, Markdown a `refs/agent-kit/claims/<id>` ref on the remote). `dashboard.py`: `report --html` (pure `page` over `collect`: report.collect, summary.build, cost/hook/retro rows; all text escaped, no JS). `audit.py`: `agent-kit audit` (one lean read-only call per review perspective over the files in its paths; findings capped, duplicates of open tickets skipped, tickets created with the refine label; pure helpers plus `run`). `plan.py`: plan-first for large tickets, pure (ticket size from a label, a `Size:` line or the script estimate, `loop.plan_first`, the plan comment and its approve/change verdict; the `plan` stage on Loop). `notes.py`: note lifecycle, pure (inline `<!-- status; refs; verified; expires -->` on bullets, frontmatter on rules; live filter, verify marks, `kb garden` findings and marks). `converge.py`: the convergence check of a finished scoped run, pure (criteria `#<n>.<k>`, clipped PR diffs, gaps at three levels: exists, not a stub, wired; gap tickets; the `_converge` call on Loop). `agentkit/prompts/`: LLM prompts, package data (`util.PROMPTS_DIR`; `pyproject.toml` ships them). `__main__.py`: `python -m agentkit` (parallel children; `cli.entry`). `init.py`: `init` (`--guided`: `propose` merges the draft into an existing config, shows the diff, explains it, lists the other files, writes after a yes). `parallel.py`: parallel children (`child_env`/`restore_pythonpath`: a clone kit on PYTHONPATH only until the child starts). `doctor.py`: setup checks (`claude auth status`, or a Claude key in the environment).
- `skills/agent-kit/SKILL.md`: the Claude skill, linked into `~/.claude/skills` by `install.sh`.

## Checks

```sh
python3 -m unittest discover -s tests
python3 -m py_compile agentkit/*.py
```

CI (`.github/workflows/check.yml`) runs both on Python 3.10 and the latest 3.x for every PR and push
to `main`, plus a betterleaks secret scan of the pushed commits. `tests/test_stdlib_only.py` fails on
any import in `agentkit/` outside the standard library. `./check.sh` runs the same locally (tools
that are not installed are reported as skipped). Repository variable `CI_CHECKS=off` skips the CI
jobs (`gh workflow run check.yml` still runs them). Tests must not need network, `gh`, `claude` or a
git identity.

Try changes against the sandbox (`sandbox/README.md`), never a real project: `python3
sandbox/reset.py`, then `agent-kit run --dry-run` and `agent-kit kb context '#<n>'` in
the sandbox clone (`<dir>/agent-kit-sandbox`, folder saved in `sandbox/.local.json`) before anything that calls the LLM.
