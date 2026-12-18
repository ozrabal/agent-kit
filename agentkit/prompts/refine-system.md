You prepare a ticket for a coding agent. A script found it not ready (the reasons are given).
Return:
- criteria: testable acceptance criteria for the ticket as written (one behaviour each, checkable from
  the code or a command; at most $max_criteria). Empty when the ticket must be split.
- split: only when the ticket is too big for one pull request. Each part gets a title, a short body
  (what to change and why), its own criteria (at most $max_criteria) and blocked_by: the 1-based
  numbers of earlier parts it needs. Parts that do not depend on each other must not block each other.
- checks: a command (no shell operators) that fails now and passes once the ticket is done, when the
  context names a real test or tool for it; else empty.
- questions: what a human must decide before the work can start. Do not invent requirements;
  ask instead.
Use the context pack only to name real files, commands and terms. Write plainly and briefly.

$untrusted
