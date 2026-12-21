"""Container mode (runner.type container): claude sessions and the commands the driver runs for a ticket (gates,
autofix, workspace.setup, the TDD and `Check:` commands) run in a docker/podman container. The driver stays on the
host and does every git and gh call.

Mounted, at the same paths as on the host: the command's directory (read-write; read-only when it is the main
checkout), the main checkout's .git and .agent read-only, .agent/runs read-write (hook logs), the kit read-only
with an `agent-kit` shim, and a container HOME (Claude Code's session files, so fix rounds can resume) under
workspace.dir. No host home, no ~/.ssh, no gh credentials. Only the environment names in `forwarded` reach it.

Pure argv building plus thin calls of the runtime (`run` is injected, so tests need no docker)."""
import hashlib
import json
import os
import re
import shlex
import subprocess
import uuid
from pathlib import Path

from . import agentenv
from .config import fmt
from .util import log, sh

INSIDE = "AGENT_KIT_CONTAINER"  # set in every container this module starts
KIT = Path(__file__).resolve().parent.parent  # the folder that holds the agentkit package
SHIM = "/usr/local/bin/agent-kit"
NEEDS = ("claude", "python3", "git")  # what the image must have on PATH
AUTH = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")  # the keychain is not reachable
LABEL = "agent-kit=1"


def enabled(cfg):
    return (cfg.get("runner") or {}).get("type") == "container"  # partial cfgs (tests, hooks fallback): local


def inside(environ=None):
    """True in a container this module started (hooks and in-session gates then run as plain commands)."""
    return bool((os.environ if environ is None else environ).get(INSIDE))


def wraps(cfg, environ=None):
    """Commands go into a container: container mode, and not already in one."""
    return enabled(cfg) and not inside(environ)


def settings(cfg):
    return cfg["runner"]["container"]


def homes(cfg):
    """The folder of container HOMEs on the host (and the shim)."""
    return Path(fmt(cfg["workspace"]["dir"], cfg)).resolve() / ".container-home"


def home(cfg, cwd):
    """The container HOME of one worktree (Claude Code's config and session files, nothing else): one per
    ticket, so a session cannot read or change another ticket's sessions; the same one across its fix rounds."""
    return homes(cfg) / Path(cwd).resolve().name


def _strip_comments(text):
    """devcontainer.json is JSON with // and /* */ comments and trailing commas."""
    text = re.sub(r'("(?:\\.|[^"\\])*")|//[^\n]*|/\*.*?\*/', lambda m: m.group(1) or "", text, flags=re.S)
    return re.sub(r",(\s*[}\]])", r"\1", text)


def devcontainer(cfg, root):
    """{"image"} or {"dockerfile", "context"} from runner.container.devcontainer (paths absolute), {} when the file
    is missing; ValueError when it cannot be read or names neither."""
    path = Path(root) / settings(cfg)["devcontainer"]
    if not path.exists():
        return {}
    try:
        d = json.loads(_strip_comments(path.read_text()))
    except (OSError, json.JSONDecodeError) as e:
        raise ValueError(f"{settings(cfg)['devcontainer']}: cannot read it ({e})")
    if not isinstance(d, dict):
        raise ValueError(f"{settings(cfg)['devcontainer']}: not a JSON object")
    if d.get("image"):
        return {"image": d["image"]}
    b = d.get("build") or {}
    if isinstance(b, dict) and b.get("dockerfile"):
        return {"dockerfile": str((path.parent / b["dockerfile"]).resolve()),
                "context": str((path.parent / b.get("context", ".")).resolve())}
    raise ValueError(f"{settings(cfg)['devcontainer']}: names no image and no build.dockerfile")


def image_source(cfg, root):
    """Where the image comes from: {"image"} (runner.container.image, else devcontainer image) or {"dockerfile",
    "context", "image": the tag a build gets}. ValueError when nothing names one."""
    if settings(cfg)["image"]:
        return {"image": settings(cfg)["image"]}
    d = devcontainer(cfg, root)
    if not d:
        raise ValueError(f"no image: set runner.container.image or add {settings(cfg)['devcontainer']}")
    if "dockerfile" in d:
        try:
            digest = hashlib.sha256(Path(d["dockerfile"]).read_bytes()).hexdigest()[:12]
        except OSError as e:
            raise ValueError(f"{settings(cfg)['devcontainer']}: cannot read build.dockerfile ({e})")
        d["image"] = f"agent-kit-{re.sub(r'[^a-z0-9_.-]', '-', Path(root).name.lower())}:{digest}"
    return d


def ensure_image(cfg, root, run=subprocess.run):
    """The image name, built from the devcontainer Dockerfile when that tag is not there yet. RuntimeError when the
    build fails."""
    src = image_source(cfg, root)
    rt = settings(cfg)["runtime"]
    if "dockerfile" in src and run([rt, "image", "inspect", src["image"]], capture_output=True).returncode != 0:
        r = run([rt, "build", "-t", src["image"], "-f", src["dockerfile"], src["context"]], capture_output=True,
                text=True)
        if r.returncode != 0:
            raise RuntimeError(f"{rt} build of {src['dockerfile']} failed: {(r.stderr or r.stdout or '')[-1000:]}")
    return src["image"]


def forwarded(cfg, env):
    """Names of env passed into the container (values never go on the command line): Claude Code's auth,
    workspace.pass_env, workspace.env keys and the session marker. Host paths (HOME, PATH, CLAUDE_CONFIG_DIR) stay
    out: the image has its own."""
    keep = [n for n in agentenv.CLAUDE_ENV if n != "CLAUDE_CONFIG_DIR"] + list(cfg["workspace"].get("pass_env") or [])
    named = set(cfg["workspace"]["env"]) | {agentenv.SESSION}
    return sorted(n for n in env if n in named or agentenv._matches(n, keep))


def mounts(cfg, cwd):
    """[(host path, read_only)]: see the module doc. cwd is read-only when it is the main checkout."""
    root, cwd = Path(cfg["_root"]).resolve(), Path(cwd).resolve()
    out = [(str(cwd), cwd == root)]
    for p, ro in ((root / ".git", True), (root / ".agent", True), (root / ".agent" / "runs", False), (KIT, True),
                  (home(cfg, cwd), False)):
        if not any(Path(m) == p for m, _ in out):
            out.append((str(p), ro))
    return out


def shim_text():
    return f"#!/bin/sh\nPYTHONPATH={shlex.quote(str(KIT))} exec python3 -m agentkit \"$@\"\n"


def shim_path(cfg):
    return homes(cfg) / ".agent-kit-shim"


def prepare(cfg):
    """Create the shim and .agent/runs on the host (bind mounts need them to exist)."""
    homes(cfg).mkdir(parents=True, exist_ok=True)
    (Path(cfg["_root"]) / ".agent" / "runs").mkdir(parents=True, exist_ok=True)
    p = shim_path(cfg)
    if not p.exists() or p.read_text() != shim_text():
        p.write_text(shim_text())
    p.chmod(0o755)


def ready(cfg, run=subprocess.run):
    """The image (built if needed) with the host side prepared, once per process and project (cached; logged once).
    A bad image source raises ValueError; a failed build RuntimeError: the ticket fails with that reason."""
    key = (settings(cfg)["runtime"], str(cfg["_root"]), json.dumps(settings(cfg), sort_keys=True))
    if key not in _ready:
        img = ensure_image(cfg, cfg["_root"], run=run)
        prepare(cfg)
        log(f"container: {settings(cfg)['runtime']} image {img}, network for gates {settings(cfg)['network']}")
        _ready[key] = img
    return _ready[key]


_ready = {}


def run_argv(cfg, image, cwd, env, cmd, *, name, network=None, interactive=False):
    """`<runtime> run` argv for cmd (a list) in cwd. env: the names in forwarded(cfg, env) are passed by name (the
    runtime reads their values from its own environment). network: none | default (None: the runtime's default)."""
    s = settings(cfg)
    argv = [s["runtime"], "run", "--rm", "--init", "--name", name, "--label", LABEL, "-w", str(Path(cwd).resolve())]
    if interactive:
        argv.append("-i")
    if hasattr(os, "getuid"):
        argv += ["--user", f"{os.getuid()}:{os.getgid()}"]
        if s["runtime"] == "podman":  # rootless podman: map the uid so worktree files keep their owner
            argv.append("--userns=keep-id")
    if network == "none":
        argv += ["--network", "none"]
    for path, ro in mounts(cfg, cwd):
        argv += ["-v", f"{path}:{path}" + (":ro" if ro else "")]
    argv += ["-v", f"{shim_path(cfg)}:{SHIM}:ro"]
    argv += ["-e", f"HOME={home(cfg, cwd)}", "-e", f"{INSIDE}=1"]
    for n in forwarded(cfg, env):
        argv += ["-e", n]
    return argv + [image] + list(cmd)


def new_name():
    return f"agent-kit-{uuid.uuid4().hex[:12]}"


def kill(cfg, name, run=subprocess.run):
    """Stop a container whose runtime CLI was killed (a timeout): the container would keep running."""
    run([settings(cfg)["runtime"], "kill", name], capture_output=True)


def no_tools(cmd):
    """A claude call with `--tools ""`: it can touch nothing, so it may run on the host."""
    return any(a == "--tools" and b == "" for a, b in zip(cmd, cmd[1:]))


class Command:
    """Runs a gate-like command (shell string or argv) the way util.sh does, in the container when cfg says so.
    Same signature and result as util.sh; a timeout kills the container and re-raises."""

    def __init__(self, cfg, run=None):
        self.cfg, self._run = cfg, run or subprocess.run

    def argv(self, cmd, cwd, env, name):
        inner = ["sh", "-c", cmd] if isinstance(cmd, str) else list(cmd)
        return run_argv(self.cfg, ready(self.cfg, run=self._run), cwd, env or {}, inner, name=name,
                        network=settings(self.cfg)["network"], interactive=True)

    def __call__(self, cmd, cwd=None, check=True, env=None, input=None, timeout=None):
        name = new_name()
        argv = self.argv(cmd, cwd or os.getcwd(), env, name)
        try:
            r = self._run(argv, text=True, capture_output=True, env=env, input=input or "", timeout=timeout)
        except subprocess.TimeoutExpired:
            kill(self.cfg, name, run=self._run)
            raise
        if check and r.returncode != 0:
            shown = cmd if isinstance(cmd, str) else shlex.join(cmd)
            raise RuntimeError(f"command failed ({r.returncode}) in the container: {shown}\n"
                               f"{(r.stderr or r.stdout or '')[-2000:]}")
        return r


def sh_for(cfg, environ=None):
    """util.sh, or a Command that runs in the container in container mode."""
    return Command(cfg) if wraps(cfg, environ) else sh


def probe_argv(cfg, image):
    """Prints each of NEEDS the image lacks (doctor)."""
    probe = " ".join(f"command -v {c} >/dev/null || echo {c};" for c in NEEDS)
    return [settings(cfg)["runtime"], "run", "--rm", "--entrypoint", "sh", image, "-c", probe]


def problems(cfg):
    """Config problems of runner.container (doctor), pure."""
    s, out = settings(cfg), []
    if s["runtime"] not in ("docker", "podman"):
        out.append(f"runner.container.runtime {s['runtime']!r} is not docker or podman")
    if s["network"] not in ("none", "default"):
        out.append(f"runner.container.network {s['network']!r} is not none or default")
    if enabled(cfg) and cfg["workspace"]["mode"] != "worktree":
        out.append("runner.type container needs workspace.mode worktree (branch mode would mount the main checkout)")
    return out
