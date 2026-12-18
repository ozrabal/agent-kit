"""`agent-kit init`: detect the stack with scripts and write a draft .agent/config.json."""
import difflib
import json
from pathlib import Path

from . import backlog, kb
from .config import DEFAULTS, config_path, load
from .tracker import default_branch
from .util import log, main_root, read_json, write_json

CONFIG_REL = ".agent/config.json"
CLAUDE_MD = """
## Knowledge base and ticket loop (agent-kit)

- Before exploring the code for a task, run `agent-kit kb context "<task words>"`. It prints the
  relevant files, past tickets and gotchas from `.knowledge/` in a few thousand tokens.
- `.knowledge/tree.md` is the code map; `.knowledge/conventions.md` and `gotchas.md` hold rules
  learned in reviews. Add to them when you learn something reusable.
- Check work with `agent-kit gates` (prints only failures). The ticket loop is `agent-kit run`.
"""


def _pm(root):
    for lock, pm, ci in (("pnpm-lock.yaml", "pnpm", "pnpm install --frozen-lockfile"),
                         ("yarn.lock", "yarn", "yarn install --frozen-lockfile"),
                         ("bun.lockb", "bun", "bun install"), ("bun.lock", "bun", "bun install"),
                         ("package-lock.json", "npm", "npm ci")):
        if (root / lock).exists():
            return pm, ci
    return "npm", "npm install"


def detect(root):
    gates, fix, setup, env, allow = [], [], [], {}, []
    pkg = read_json(root / "package.json")
    if pkg:
        pm, ci = _pm(root)
        scripts = pkg.get("scripts", {})
        run = lambda s: f"{pm} run {s}"
        setup.append(ci)  # gate and autofix scripts are allowed exactly; nothing else is needed
        for name in ("format", "format:write", "prettier:write"):
            if name in scripts:
                fix.append({"name": name, "cmd": run(name)})
                break
        for gate, names in (("lint", ["lint"]), ("format", ["format:check", "prettier:check"]),
                            ("typecheck", ["typecheck", "type-check", "tsc", "check-types"]),
                            ("test", ["test:run", "test"])):
            hit = next((s for s in names if s in scripts), None)
            if hit:
                gates.append({"name": gate, "cmd": run(hit)})
    cargo_dirs = [p.parent for p in [root / "Cargo.toml", *root.glob("*/Cargo.toml")] if p.exists()]
    for d in cargo_dirs[:1]:
        rel = str(d.relative_to(root)) or "."
        env["CARGO_TARGET_DIR"] = "{repo}/" + (f"{rel}/" if rel != "." else "") + "target"
        fix.append({"name": "cargo-fmt", "cmd": "cargo fmt", "cwd": rel})
        gates += [{"name": "clippy", "cmd": "cargo clippy --all-targets -- -D warnings", "cwd": rel},
                  {"name": "cargo-test", "cmd": "cargo test", "cwd": rel}]
        allow += ["cargo fmt *", "cargo clippy *", "cargo test *"]
    py = root / "pyproject.toml"
    if py.exists():
        t = py.read_text()
        allow.append("pytest *")
        if "ruff" in t:
            fix.append({"name": "ruff-format", "cmd": "ruff format ."})
            gates.append({"name": "ruff", "cmd": "ruff check ."})
            allow.append("ruff *")
        if "mypy" in t:
            gates.append({"name": "mypy", "cmd": "mypy ."})
            allow.append("mypy *")
        gates.append({"name": "pytest", "cmd": "pytest -q"})
    if (root / "go.mod").exists():
        fix.append({"name": "gofmt", "cmd": "gofmt -w ."})
        gates += [{"name": "vet", "cmd": "go vet ./..."}, {"name": "go-test", "cmd": "go test ./..."}]
        allow += ["gofmt *", "go vet *", "go test *"]
    if not gates and (root / "Makefile").exists():
        mk = (root / "Makefile").read_text()
        for t in ("lint", "test"):
            if f"\n{t}:" in "\n" + mk:
                gates.append({"name": t, "cmd": f"make {t}"})
    return {"gates": gates, "autofix": fix, "setup": setup, "env": env, "allow": allow}


def draft(root, tracker=None):
    """The proposed .agent/config.json for this repo, from the detected stack."""
    d = detect(root)
    return {
        "tracker": {**DEFAULTS["tracker"], "type": tracker or DEFAULTS["tracker"]["type"]},
        "branch": {**DEFAULTS["branch"], "base": default_branch(root)},
        "workspace": {"mode": "worktree", "dir": DEFAULTS["workspace"]["dir"], "setup": d["setup"], "env": d["env"]},
        "autofix": d["autofix"],
        "gates": d["gates"],
        "merge": DEFAULTS["merge"],
        "models": DEFAULTS["models"],
        "implement": {"allow_bash": d["allow"]},
        "pr": DEFAULTS["pr"],
    }


def _key(entry):
    """What makes two list entries the same in merge: a name, else the whole value."""
    return entry.get("name") if isinstance(entry, dict) and entry.get("name") else json.dumps(entry, sort_keys=True)


def merge(user, detected):
    """The user's config (in its own key order) with what detection adds: the user's values win; named lists
    (gates, autofix) gain the detected entries with a new name, string lists (allow_bash, setup) the missing items."""
    if isinstance(user, dict) and isinstance(detected, dict):
        return {**{k: merge(v, detected[k]) if k in detected else v for k, v in user.items()},
                **{k: v for k, v in detected.items() if k not in user}}  # the user's keys first, in their order
    if isinstance(user, list) and isinstance(detected, list):
        have = {_key(e) for e in user}
        return user + [e for e in detected if _key(e) not in have]
    return user


def dumps(cfg):
    return json.dumps(cfg, indent=2, ensure_ascii=False) + "\n"


def _list(cfg, *path):
    """cfg[path...] when it is a list, else []: a hand-written config may have any shape."""
    for k in path:
        cfg = cfg.get(k) if isinstance(cfg, dict) else None
    return cfg if isinstance(cfg, list) else []


def _named(e):
    return (e.get("name") or "?", e.get("cmd") or "?") if isinstance(e, dict) else (str(e), "?")


def explain(cfg):
    """One line per gate, autofix and allowlist entry: what it does in the loop."""
    lines = [f"gate {n}: `{c}` must pass before a PR opens" for n, c in map(_named, _list(cfg, "gates"))]
    lines += [f"autofix {n}: `{c}` runs before the gates and its changes are committed"
              for n, c in map(_named, _list(cfg, "autofix"))]
    lines += [f"allow `{a}`: implement and fix sessions may run Bash commands matching it"
              for a in _list(cfg, "implement", "allow_bash")]
    lines += [f"setup `{c}`: runs once in each new worktree" for c in _list(cfg, "workspace", "setup")]
    if not _list(cfg, "gates"):
        lines.append("no gates: add them under \"gates\" before the first run")
    return lines


GITIGNORE = [".agent/runs/", ".agent/hook-state.json", ".knowledge/index.sqlite"]


def _backlog(root, cfg, tracker):
    """The Markdown backlog file to create (tracker markdown and no file yet), else None."""
    tr = cfg.get("tracker") if isinstance(cfg, dict) and isinstance(cfg.get("tracker"), dict) else {}
    bl = root / (tr.get("file") or DEFAULTS["tracker"]["file"])
    return bl if tracker == "markdown" and not bl.exists() else None


def _gitignore_missing(root):
    gi = root / ".gitignore"
    lines = gi.read_text().splitlines() if gi.exists() else []
    return [w for w in GITIGNORE if w not in lines]


def _claude_md_missing(root):
    cm = root / "CLAUDE.md"
    return not cm.exists() or "agent-kit kb context" not in cm.read_text()


def others(root, cfg, tracker, claude_md):
    """The files besides the config that init would write now, one line each."""
    lines = []
    if bl := _backlog(root, cfg, tracker):
        lines.append(f"{bl.relative_to(root)}: the Markdown backlog template")
    if miss := _gitignore_missing(root):
        lines.append(f".gitignore: add {', '.join(miss)}")
    d = kb.kdir(load(root), root)
    if not all((d / n).exists() for n in kb.SEEDS):
        lines.append(f"{d.relative_to(root)}/: seed notes (conventions, gotchas, ...)")
    if claude_md and _claude_md_missing(root):
        lines.append("CLAUDE.md: a short knowledge base section")
    return lines


def _ask(ask, question):
    try:
        return ask(question).strip().lower() in ("y", "yes")
    except EOFError:  # no terminal: a no
        return False


def propose(root, tracker, claude_md, ask, out):
    """Show the proposed config as a diff, explain it and list the other files; after a yes write the config and
    return True (the caller writes the rest). An existing config keeps its values and gains what detection finds."""
    cfgp = config_path(root)
    old = cfgp.read_text() if cfgp.exists() else ""
    user = read_json(cfgp) if old else None
    cfg = draft(root, tracker)
    if isinstance(user, dict):
        cfg, old = merge(user, cfg), dumps(user)  # same layout on both sides: the diff shows only real changes
        if tracker and isinstance(cfg.get("tracker"), dict):
            cfg["tracker"] = {**cfg["tracker"], "type": tracker}
    elif old:
        out(f"{CONFIG_REL} is not a JSON object: a yes replaces it with the detected config")
    changed = old != dumps(cfg)
    files = others(root, cfg, tracker, claude_md)
    if changed:
        out("".join(difflib.unified_diff(old.splitlines(True), dumps(cfg).splitlines(True),
                                         fromfile=CONFIG_REL if old else "/dev/null", tofile=CONFIG_REL)).rstrip("\n"))
        out("")
        for line in explain(cfg):
            out(f"  * {line}")
    else:
        out(f"{CONFIG_REL}: no change")
    if files:
        out("also writes:")
        for line in files:
            out(f"  * {line}")
    if not changed and not files:
        return False
    if not _ask(ask, "Write these? [y/N] " if files else f"Write {CONFIG_REL}? [y/N] "):
        log("nothing written")
        return False
    if changed:
        write_json(cfgp, cfg)
        log(f"wrote {cfgp}; run `agent-kit doctor`, then `agent-kit kb update`")
    return True


def init(force=False, claude_md=False, tracker=None, guided=False, ask=input, out=print):
    """guided: show the proposed config as a diff, explain it, and write anything only after a yes (--force is
    implied: the yes is the confirmation)."""
    root = main_root()
    cfgp = config_path(root)
    if guided:
        if not propose(root, tracker, claude_md, ask, out):
            return
    elif cfgp.exists() and not force:
        log(f"{cfgp} exists (use --force to regenerate)")
        user = read_json(cfgp, {})
        if tracker and isinstance(user, dict) and (user.get("tracker") or {}).get("type", "github") != tracker:
            user["tracker"] = {**(user.get("tracker") or {}), "type": tracker}
            write_json(cfgp, user)
            log(f"{cfgp}: tracker.type set to {tracker}")
    else:
        cfg = draft(root, tracker)
        write_json(cfgp, cfg)
        log(f"wrote {cfgp}; review gates and labels, then run `agent-kit kb update`")
        print(json.dumps({k: cfg[k] for k in ("gates", "autofix", "workspace")}, indent=2))
    if bl := _backlog(root, read_json(cfgp, {}), tracker):
        bl.parent.mkdir(parents=True, exist_ok=True)
        bl.write_text(backlog.TEMPLATE)
        log(f"wrote {bl.name}: describe tickets there, then commit and push it")
    if missing := _gitignore_missing(root):
        gi = root / ".gitignore"
        lines = gi.read_text().splitlines() if gi.exists() else []
        gi.write_text("\n".join(lines + ["", "# agent-kit", *missing]).lstrip("\n") + "\n")
        log(f".gitignore: added {', '.join(missing)}")
    kb.ensure_seeds(load(root), root)
    cm = root / "CLAUDE.md"
    if claude_md and _claude_md_missing(root):
        cm.write_text((cm.read_text() if cm.exists() else "# Agent notes\n").rstrip("\n") + "\n" + CLAUDE_MD)
        log("CLAUDE.md: added the knowledge base section")
    elif not claude_md:
        log("tip: `agent-kit init --claude-md` adds a short CLAUDE.md section so every session uses the KB")
