# Glossary

One vocabulary for all pages. Terms in `code` are the names used in config and state.

## Places and people

| Term | Meaning |
|---|---|
| Owner | The person who runs agent-kit and answers its questions. |
| Environment | One running coordinator server and the machine it owns: the repository clone, worktrees, credentials, harness logins and state. Work never moves between environments silently. |
| Client | A UI or CLI connected to an environment. It reads state and sends commands; it never runs harnesses or touches the workspace itself. |
| Project | A repository set up for agent-kit in an environment (`.agent/config.json`). |
| Worktree | The separate Git checkout a run works in. |

## Agents

| Term | Meaning |
|---|---|
| Harness | A coding-agent program the kit controls, such as Claude Code or Codex. |
| Harness instance | One configured harness: its type, account, settings and environment. Two accounts on the same harness type are two instances. |
| Adapter | The code that translates one harness's native protocol into the kit's session events and calls. |
| Capability | Something an adapter declares its harness can really do (resume, steer, structured output, ...). The engine reads capabilities, never harness names. |
| Role | A named use of an agent (`plan`, `implement`, `review`, ...) mapped to a harness instance and model. |
| Permission mode | How much a step's agent may do without asking: `supervised`, `accept-edits`, `auto`, `full`. |

## Work

| Term | Meaning |
|---|---|
| Flow | A declared set of steps with dependencies (`flow.json` and prompt files). |
| Run | One execution of a flow, usually for one ticket. |
| Step | One unit of a flow: a prompt, script, branch, loop, parallel group, question, built-in or terminal step. |
| Conversation | The durable record of what was said and done in a step, kept by the kit. It survives the harness process. |
| Session | The harness runtime attached to a conversation. It can be parked and resumed, or replaced, without losing the conversation. |
| Turn | One message to the agent and its work until it stops. A step may take several turns. |
| Handoff | The typed JSON output of a step that later steps may read. |
| Portable context | A size-limited selection of a conversation given to a new session when the old one cannot be resumed (another harness, another account, a lost session). |
| Checkpoint | A snapshot of the worktree after a step, stored as a hidden Git ref, used for per-step diffs and undo. Not the same as the step's row in the run state. |

## Coordination

| Term | Meaning |
|---|---|
| Command | A request to change state (start a run, answer a question, stop a step). Accepting it means the intent is recorded, not that the work is done. |
| Event | A recorded fact produced by a command or by a session. |
| Receipt | The stored result of a command, so that sending the same command twice has one effect. |
| Outbox | Side effects recorded together with the events that require them (start a session, take a checkpoint), carried out after the record is saved. |
| Inbox | Everything that currently waits for the owner: questions, approvals, idle steps. |
| Park | Stop a session's process and keep its id, so the step can continue later. |
| Take over | The owner opens the harness's own terminal UI on a parked session. |
| Pairing | Giving a client access to an environment with a one-time link; the result is a client session with scopes. |
