"""The environment of everything the agent drives: claude sessions, gates, autofix and setup commands.

Secrets stay with the driver: names matching secrets.strip are removed, unless workspace.pass_env (or
Claude Code's own auth, CLAUDE_ENV) keeps them. workspace.env is added on top for gates and the
implement/fix sessions that run them; its values may use ${VAR} from the driver's environment.
The driver's own git and gh calls keep the full environment."""
import fnmatch
import os
import re

from .config import DEFAULTS, fmt

# Claude Code's own auth and config: always kept, so a session can log in.
CLAUDE_ENV = ["ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CONFIG_DIR"]
# Set in the environment of implement/fix sessions: gates run inside one may keep a workspace.env value
# the driver already expanded, although its ${VAR} was stripped.
SESSION = "AGENT_KIT_SESSION"
_VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _environ(environ):
    return os.environ if environ is None else environ


def _cfg(cfg):
    return cfg or DEFAULTS


def _matches(name, patterns):
    return any(fnmatch.fnmatchcase(name, p) for p in patterns)


def secret_like(name, cfg):
    """The name matches secrets.strip (cfg None: the kit defaults)."""
    return _matches(name, _cfg(cfg)["secrets"]["strip"])


def is_stripped(name, cfg):
    return secret_like(name, cfg) and not _matches(name, CLAUDE_ENV + (_cfg(cfg)["workspace"].get("pass_env") or []))


def stripped_names(cfg, environ=None):
    """Names (never values) agent_env removes from environ (default os.environ)."""
    return sorted(k for k in _environ(environ) if is_stripped(k, cfg))


def agent_env(cfg, environ=None):
    """environ (default os.environ) without secrets: for sessions that run no gates (refine, review,
    triage, kb summaries, retro). cfg None uses the kit defaults."""
    return {k: v for k, v in _environ(environ).items() if not is_stripped(k, cfg)}


def expand(key, value, cfg, environ):
    """A workspace.env value: ${VAR} from environ, {repo}-style placeholders from cfg. A missing VAR
    raises ValueError."""
    parts = _VAR.split(str(value))  # literal, name, literal, name, ...
    for name in parts[1::2]:
        if name not in environ:
            raise ValueError(f"workspace.env.{key} uses ${{{name}}}, which is not set in the environment")
    return "".join(environ[p] if i % 2 else fmt(p, cfg) for i, p in enumerate(parts))


def gate_env(cfg, environ=None):
    """agent_env plus workspace.env: gates, autofix, setup and tdd commands, hook-side gates. Inside an
    implement/fix session (SESSION set) a missing ${VAR} keeps the value already set under its key."""
    environ = _environ(environ)
    out = agent_env(cfg, environ)
    for k, v in cfg["workspace"]["env"].items():
        try:
            out[k] = expand(k, v, cfg, environ)
        except ValueError:
            if not (environ.get(SESSION) and k in environ):
                raise
            out[k] = environ[k]
    return out


def session_env(cfg, environ=None):
    """The implement/fix session: the gate environment (it runs the gates) plus the SESSION marker."""
    return {**gate_env(cfg, environ), SESSION: "1"}


def env_error(cfg, environ=None):
    """Why gate_env cannot be built (a missing ${VAR}), else None."""
    try:
        gate_env(cfg, environ)
    except ValueError as e:
        return str(e)
    return None


def literal_secrets(cfg):
    """workspace.env names that look like secrets but hold literal text (besides ${VAR}s): it sits in
    the committed config."""
    return [k for k, v in cfg["workspace"]["env"].items()
            if secret_like(k, cfg) and "".join(_VAR.split(str(v))[0::2])]


def stripped_line(cfg, environ=None):
    names = stripped_names(cfg, environ)
    return f"env: {len(names)} secret names kept out of sessions and gates" + (f": {', '.join(names)}" if names else "")
