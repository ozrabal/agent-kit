## Focus: security
This change touches security-sensitive paths. Review it as a security specialist; leave general style aside.
Check: authentication and authorization (who can reach each path, missing or bypassable checks), input
validation and injection (SQL, shell, path traversal, template, deserialization), secrets in code or logs,
session and token handling (expiry, comparison in constant time, storage), crypto misuse, and CI workflows
(untrusted input in `run:`, `pull_request_target`, token permissions, unpinned actions).
