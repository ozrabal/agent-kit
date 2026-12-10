"""The Bash allowlist of implement and fix sessions. Ticket text is untrusted, so no entry may open
arbitrary commands: kit commands are read-only, gate and autofix commands are allowed exactly."""
import re
import shlex

# a space before `*`: `git diff*` would also match `git difftool -x <cmd>`; the guard denies the
# file-writing and command-running flags of these (git --output/--ext-diff, rg --pre)
READ_ONLY = [
    "agent-kit kb context *", "agent-kit kb stats", "agent-kit gates", "agent-kit gates *",
    *(p for c in ("git status", "git diff", "git log", "git show", "git ls-files") for p in (c, c + " *")),
    "rg *", "grep *", "ls *", "cat *", "head *", "tail *", "wc *",
]

# with a wildcard, whatever their arguments: they run another command, install or start code
WRAPPERS = {"env", "xargs", "eval", "exec", "sudo", "su", "doas", "find", "awk", "nohup", "timeout", "nice",
            "command", "stdbuf", "pip", "pip3", "docker"}
# run code without a named package
LAUNCHERS = {"npx", "bunx", "uvx", "pnpm exec", "npm exec", "yarn exec", "yarn dlx", "pnpm dlx"}
# run code without a named script or module, or with -c / -e
INTERPRETERS = re.compile(r"^(python[\d.]*|node|ruby|perl|php|deno|bun|sh|bash|zsh|dash|java|lua|osascript|Rscript)$")
INLINE = {"-c", "-e", "--eval"}
# run any target, subcommand or alias when nothing names one
RUNNERS = {"make", "npm", "npm run", "pnpm", "pnpm run", "yarn", "yarn run", "bun run", "cargo", "cargo run",
           "go", "go run", "uv", "uv run", "poetry run", "pipenv run", "git"}


def _pattern(entry):
    """The bare pattern: no Bash(...) around it, the `cmd:*` prefix form as `cmd *`."""
    pat = entry.strip()
    if pat.startswith("Bash(") and pat.endswith(")"):
        pat = pat[5:-1].strip()
    return pat[:-2] + " *" if pat.endswith(":*") else pat


def _flags_only(words):
    return all(w.startswith("-") for w in words)


def _why(pat):
    """Why a pattern lets a session run any command, or ""."""
    wild = "*" in pat
    head = pat.split("*")[0].split()
    if not head:
        return "`*` alone allows any command"
    first_two = " ".join(head[:2])
    if wild and head[0] in WRAPPERS:
        return f"`{head[0]}` runs or installs whatever follows it"
    launcher = first_two if first_two in LAUNCHERS else head[0] if head[0] in LAUNCHERS else None
    if launcher and wild and _flags_only(head[len(launcher.split()):]):
        return f"`{launcher}` without a named package runs any code"
    if INTERPRETERS.match(head[0]):
        if INLINE & set(head[1:]):
            return f"`{head[0]}` with -c/-e runs inline code"
        if wild and head[1:3] == ["-m", "pip"]:
            return f"`{head[0]} -m pip` installs and runs any package"
        if wild and _flags_only(head[1:]):
            return f"`{head[0]}` without a named script or module runs any code"
    if wild and " ".join(head) in RUNNERS:
        return f"`{' '.join(head)}` with any target runs any task; name the target (e.g. the gate command)"
    return ""


def lint(entries):
    """Patterns that let a session run any command: [{entry, why}]."""
    return [{"entry": e, "why": why} for e in entries if (why := _why(_pattern(e)))]


def _commands(cfg):
    """(label, command) of each gate and autofix command."""
    for kind, items in (("gate", cfg["gates"]), ("autofix", cfg["autofix"])):
        for g in items:
            yield (f"{kind} {g['name']}", g["cmd"]) if isinstance(g, dict) else (f"{kind} {g}", g)


def _exact(cmd):
    """A gate command as itself and with extra arguments, never a shortened prefix."""
    cmd = " ".join(cmd.split())
    return [cmd, cmd + " *"]


def rules(cfg):
    """Claude Code `--allowedTools` entries: Bash(<pattern>) for each allowed command, once."""
    pats = list(READ_ONLY) + list(cfg["implement"]["allow_bash"])
    for _, cmd in _commands(cfg):
        pats += _exact(cmd)
    return [f"Bash({p})" for p in dict.fromkeys(pats)]


def findings(cfg):
    """lint() of implement.allow_bash, and of the `<cmd> *` rule of each gate and autofix command."""
    found = lint(cfg["implement"]["allow_bash"])
    for label, cmd in _commands(cfg):
        found += [{**f, "why": f"{label}: {f['why']}"} for f in lint([_exact(cmd)[1]])]
    return found


def check(cfg):
    """(findings, refused): run and address refuse unless implement.allow_unsafe_bash is true."""
    found = findings(cfg)
    return found, bool(found) and not cfg["implement"]["allow_unsafe_bash"]


def describe(finding):
    """One finding as text."""
    return f"`{finding['entry']}` ({finding['why']})"


def refusal(cfg):
    """Why `run`/`address` must not start, or ""."""
    found, refused = check(cfg)
    if not refused:
        return ""
    return ("the Bash allowlist lets a session run any command: " + "; ".join(map(describe, found))
            + ". Ticket text is untrusted; narrow these entries, or set implement.allow_unsafe_bash: true")


# a ticket's command runs without a shell: chaining, pipes, redirects and substitution are refused outright
SHELL_CHARS = re.compile(r"[;&|<>$`\n]")


def _pattern_matches(cmd, pattern):
    """True when the command matches an allowlist pattern (`*` = anything, the rest literal)."""
    return re.fullmatch(".*".join(map(re.escape, pattern.split("*"))), cmd) is not None


def refuses(cfg, cmd):
    """Why a ticket's command (stale.py `Check:`) must not run, or "": it must match a rule an implement session
    gets (rules()), use no shell operators and match no guard.deny_bash pattern."""
    if not cmd.strip():
        return "the command is empty"
    if SHELL_CHARS.search(cmd):
        return "it uses shell operators (; & | < > $ `), and the command runs without a shell"
    try:
        words = shlex.split(cmd)
    except ValueError as e:
        return f"it cannot be split into words ({e})"
    hit = next((p for p in cfg["guard"]["deny_bash"] if re.search(p, cmd)), None)
    if hit:
        return f"it matches guard.deny_bash ({hit})"
    flat = " ".join(words)
    if not any(_pattern_matches(flat, _pattern(r)) for r in rules(cfg)):
        return "no rule of the implement allowlist allows it (gate and autofix commands, implement.allow_bash, read-only commands)"
    return ""


def render(cfg):
    """`run --dry-run`: the Bash allowlist the sessions get, one rule per line, then any finding."""
    allowed = rules(cfg)
    lines = [f"Bash allowlist of implement and fix sessions ({len(allowed)} rules):", *(f"  {r}" for r in allowed)]
    return "\n".join(lines + [f"  unsafe: {describe(f)}" for f in findings(cfg)])
