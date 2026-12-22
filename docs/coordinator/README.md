# Coordinator design (living documents)

Design notes for turning agent-kit from a scripted ticket loop into an interactive coordinator of
several coding-agent harnesses, with configurable flows. **Nothing here is implemented yet.** These
pages record what was analysed and agreed, and they are updated as new findings arrive.

Status: analysis. Started 2026-12-21. Last updated 2026-12-22.

| Page | Holds |
|---|---|
| [glossary.md](glossary.md) | The vocabulary used on every page |
| [architecture.md](architecture.md) | The target design: principles, layers, interfaces, config and flow format, phases, what was taken from the references |
| [decisions.md](decisions.md) | What is agreed (`D<n>`), and what is only assumed so far (`A<n>`) |
| [open-questions.md](open-questions.md) | Questions for the owner (`Q<n>`) and technical unknowns for spikes (`S<n>`) |
| [risks.md](risks.md) | Differences from agent-kit today, and dangers (`R<n>`) with their mitigations |
| [research.md](research.md) | Facts about the harnesses and protocols, each marked verified or unverified, with sources |

## How to update these pages

- Add, do not rewrite history: a changed decision keeps its id and gets a dated note saying what changed and why.
- An answered question moves from `open-questions.md` to `decisions.md` (the question keeps a one-line pointer to the decision).
- A spike result goes into `research.md` with its date; if it changes the design, update `architecture.md` in the same change.
- Every fact about an external tool says **verified** (read in a primary source or tested, with the date) or **unverified**.
- Change the "Last updated" date above.
- External projects used as references are not named, and neither are their products, commands or file names. Write "the reference flow runner" and "the reference coordinator".
- A fact about a harness that was only read in a reference project's documentation is marked **second-hand** until checked in the harness's own documentation or by a spike.
