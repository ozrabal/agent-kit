"""container: the docker run argv (mounts, forwarded names, network), the image source, the runner and the gate
command wrapper with a fake runtime; doctor's container check. A real-container test runs only with
AGENT_KIT_DOCKER_TESTS=1 (it needs docker and the alpine image)."""
import copy
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentkit import agentenv, checks, config, container, doctor, gates, llm  # noqa: E402
from agentkit.config import DEFAULTS  # noqa: E402
from test_doctor import FakeRun  # noqa: E402


def cfg(root, **container_kw):
    c = copy.deepcopy(DEFAULTS)
    c["_root"] = str(root)
    c["runner"]["type"] = "container"
    c["runner"]["container"].update(container_kw)
    c["workspace"]["dir"] = str(Path(root).parent / "wt")
    return c


def pairs(argv, flag):
    return [argv[i + 1] for i, a in enumerate(argv) if a == flag]


class Recorder:
    """A fake subprocess.run: records argv and kwargs, answers by the runtime's subcommand."""

    def __init__(self, codes=None, timeout_on=None):
        self.calls, self.codes, self.timeout_on = [], codes or {}, timeout_on

    def __call__(self, argv, **kw):
        self.calls.append((list(argv), kw))
        sub = argv[1] if len(argv) > 1 else ""
        if sub == self.timeout_on:
            raise subprocess.TimeoutExpired(argv, 1)
        return subprocess.CompletedProcess(argv, self.codes.get(sub, 0), "out", "err")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve() / "repo"
        self.ws = Path(self.tmp.name).resolve() / "wt" / "1-x"
        self.root.mkdir()
        self.ws.mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()


class Argv(Base):
    def argv(self, env=None, cwd=None, **kw):
        c = cfg(self.root, **kw)
        return container.run_argv(c, "img", cwd or self.ws, env or {}, ["claude", "-p"], name="n",
                                  network=c["runner"]["container"]["network"], interactive=True)

    def test_mounts_only_the_worktree_read_write_besides_runs_and_home(self):
        vols = pairs(self.argv(), "-v")
        rw = [v for v in vols if not v.endswith(":ro")]
        self.assertEqual(sorted(v.split(":")[0] for v in rw),
                         sorted([str(self.ws), str(self.root / ".agent" / "runs"),
                                 str(self.root.parent / "wt" / ".container-home" / "1-x")]))
        self.assertIn(f"{self.root / '.git'}:{self.root / '.git'}:ro", vols)
        self.assertIn(f"{self.root / '.agent'}:{self.root / '.agent'}:ro", vols)
        self.assertIn(f"{container.KIT}:{container.KIT}:ro", vols)

    def test_no_host_home_ssh_or_gh_config_is_mounted(self):
        home = str(Path.home())
        for v in pairs(self.argv(), "-v"):
            src = v.split(":")[0]
            self.assertFalse(src == home or src.startswith(home + "/.") or "/.ssh" in src or "/.config/gh" in src, v)

    def test_the_main_checkout_as_cwd_is_read_only(self):
        vols = pairs(self.argv(cwd=self.root), "-v")
        self.assertIn(f"{self.root}:{self.root}:ro", vols)

    def test_forwards_claude_auth_pass_env_and_workspace_env_names_only(self):
        env = {"GH_TOKEN": "g", "HOME": "/Users/me", "PATH": "/bin", "CLAUDE_CODE_OAUTH_TOKEN": "t",
               "CLAUDE_CONFIG_DIR": "/Users/me/.claude", "NPM_TOKEN": "n", "DB_URL": "x", agentenv.SESSION: "1"}
        c = cfg(self.root)
        c["workspace"]["pass_env"], c["workspace"]["env"] = ["NPM_*"], {"DB_URL": "x"}
        argv = container.run_argv(c, "img", self.ws, env, ["true"], name="n")
        es = pairs(argv, "-e")
        self.assertEqual(sorted(e for e in es if "=" not in e),
                         ["AGENT_KIT_SESSION", "CLAUDE_CODE_OAUTH_TOKEN", "DB_URL", "NPM_TOKEN"])
        self.assertNotIn("t", " ".join(argv).split())  # values never on the command line
        self.assertIn(f"HOME={container.home(c, self.ws)}", es)
        self.assertIn(f"{container.INSIDE}=1", es)

    def test_network_none_and_workdir(self):
        argv = self.argv(network="none")
        self.assertEqual(pairs(argv, "--network"), ["none"])
        self.assertEqual(pairs(argv, "-w"), [str(self.ws)])
        self.assertEqual(argv[-3:], ["img", "claude", "-p"])
        self.assertEqual(pairs(self.argv(), "--network"), [])

    def test_each_ticket_has_its_own_home(self):
        other = self.ws.parent / "2-y"
        a = pairs(self.argv(), "-e")
        b = pairs(self.argv(cwd=other), "-e")
        self.assertNotEqual([e for e in a if e.startswith("HOME=")], [e for e in b if e.startswith("HOME=")])
        self.assertFalse(any("1-x" in v for v in pairs(self.argv(cwd=other), "-v")))

    def test_podman_keeps_the_uid(self):
        self.assertIn("--userns=keep-id", self.argv(runtime="podman"))
        self.assertNotIn("--userns=keep-id", self.argv())

    def test_no_tools(self):
        self.assertTrue(container.no_tools(["claude", "-p", "--tools", ""]))
        self.assertFalse(container.no_tools(["claude", "-p", "--tools", "Read"]))
        self.assertFalse(container.no_tools(["claude", "-p"]))


class Image(Base):
    def dev(self, text):
        d = self.root / ".devcontainer"
        d.mkdir()
        (d / "devcontainer.json").write_text(text)
        return d

    def test_config_image_wins(self):
        self.dev('{"image": "dev"}')
        self.assertEqual(container.image_source(cfg(self.root, image="cfg"), self.root), {"image": "cfg"})

    def test_devcontainer_image_with_comments(self):
        self.dev('{\n // pick one\n "image": "mcr.io/x:1", /* "image": "no" */\n "name": "a//b",\n}')
        self.assertEqual(container.image_source(cfg(self.root), self.root), {"image": "mcr.io/x:1"})

    def test_dockerfile_gets_a_content_tag_and_is_built_once(self):
        d = self.dev('{"build": {"dockerfile": "Dockerfile", "context": ".."}}')
        (d / "Dockerfile").write_text("FROM alpine\n")
        src = container.image_source(cfg(self.root), self.root)
        self.assertRegex(src["image"], r"^agent-kit-repo:[0-9a-f]{12}$")
        self.assertEqual(src["context"], str(self.root))
        rec = Recorder(codes={"image": 1})
        self.assertEqual(container.ensure_image(cfg(self.root), self.root, run=rec), src["image"])
        self.assertEqual([a[1] for a, _ in rec.calls], ["image", "build"])
        rec = Recorder()
        container.ensure_image(cfg(self.root), self.root, run=rec)
        self.assertEqual([a[1] for a, _ in rec.calls], ["image"])

    def test_failed_build_raises(self):
        d = self.dev('{"build": {"dockerfile": "Dockerfile"}}')
        (d / "Dockerfile").write_text("FROM nope\n")
        with self.assertRaisesRegex(RuntimeError, "build of"):
            container.ensure_image(cfg(self.root), self.root, run=Recorder(codes={"image": 1, "build": 1}))

    def test_unreadable_dockerfile_is_a_value_error(self):
        self.dev('{"build": {"dockerfile": "Missing"}}')
        with self.assertRaisesRegex(ValueError, "cannot read build.dockerfile"):
            container.image_source(cfg(self.root), self.root)

    def test_ready_checks_the_image_once(self):
        d = self.dev('{"build": {"dockerfile": "Dockerfile"}}')
        (d / "Dockerfile").write_text("FROM alpine\n")
        rec = Recorder()
        c = cfg(self.root)
        container.ready(c, run=rec)
        container.ready(c, run=rec)
        self.assertEqual(len(rec.calls), 1)

    def test_nothing_names_an_image(self):
        with self.assertRaisesRegex(ValueError, "no image"):
            container.image_source(cfg(self.root), self.root)
        self.dev('{"name": "x"}')
        with self.assertRaisesRegex(ValueError, "names no image"):
            container.image_source(cfg(self.root), self.root)


class Runner(Base):
    def runner(self, result=llm.Result(0, "{}", "")):
        local = mock.Mock(spec=llm.LocalRunner)
        local.run.return_value = result
        r = llm.runner_for(cfg(self.root, image="img"))
        r.local, r._run = local, Recorder()
        return r, local

    def test_session_runs_in_the_container(self):
        r, local = self.runner()
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(container.INSIDE, None)
            r.run(["claude", "-p", "--tools", "Read"], "hi", str(self.ws), {"PATH": "/bin"}, 30)
        argv = local.run.call_args[0][0]
        self.assertEqual(argv[:2], ["docker", "run"])
        self.assertEqual(argv[-4:], ["claude", "-p", "--tools", "Read"])
        self.assertIn("-i", argv)
        self.assertTrue((container.shim_path(r.cfg)).exists())

    def test_no_tools_call_and_calls_inside_a_container_stay_local(self):
        r, local = self.runner()
        r.run(["claude", "-p", "--tools", ""], "hi", str(self.ws), {}, 30)
        self.assertEqual(local.run.call_args[0][0][0], "claude")
        with mock.patch.dict(os.environ, {container.INSIDE: "1"}):
            r.run(["claude", "-p"], "hi", str(self.ws), {}, 30)
        self.assertEqual(local.run.call_args[0][0][0], "claude")

    def test_timeout_kills_the_container(self):
        r, _ = self.runner(llm.Result(-1, "", "", True))
        with mock.patch.dict(os.environ):
            os.environ.pop(container.INSIDE, None)
            r.run(["claude", "-p"], "hi", str(self.ws), {}, 30)
        self.assertEqual(r._run.calls[-1][0][:2], ["docker", "kill"])


class Commands(Base):
    def setUp(self):
        super().setUp()
        self.env = mock.patch.dict(os.environ)
        self.env.start()
        os.environ.pop(container.INSIDE, None)

    def tearDown(self):
        self.env.stop()
        super().tearDown()

    def test_gate_runs_in_the_container_with_network_none(self):
        rec = Recorder()
        c = cfg(self.root, image="img", network="none")
        r = gates.run_one({"name": "t", "cmd": "make test"}, self.ws, {}, run=container.Command(c, run=rec))
        self.assertTrue(r["ok"])
        argv = rec.calls[0][0]
        self.assertEqual(argv[-4:], ["img", "sh", "-c", "make test"])
        self.assertEqual(pairs(argv, "--network"), ["none"])

    def test_timeout_kills_and_reraises(self):
        rec = Recorder(timeout_on="run")
        with self.assertRaises(subprocess.TimeoutExpired):
            container.Command(cfg(self.root, image="img"), run=rec)("sleep 9", cwd=self.ws, timeout=1)
        self.assertEqual(rec.calls[-1][0][:2], ["docker", "kill"])

    def test_check_command_goes_through_the_container(self):
        c = cfg(self.root, image="img")
        rec = Recorder()
        with mock.patch("subprocess.run", rec):
            self.assertEqual(checks.run("python3 -m unittest", self.ws, {}, 10, cfg=c)["code"], 0)
        self.assertEqual(rec.calls[-1][0][-4:], ["img", "python3", "-m", "unittest"])

    def test_local_mode_and_inside_are_plain_sh(self):
        local = copy.deepcopy(DEFAULTS)
        self.assertIs(container.sh_for(local).__name__, "sh")
        with mock.patch.dict(os.environ, {container.INSIDE: "1"}):
            self.assertEqual(container.sh_for(cfg(self.root)).__name__, "sh")
        self.assertIsInstance(container.sh_for(cfg(self.root)), container.Command)

    def test_hook_state_is_under_runs_inside_a_container(self):
        c = cfg(self.root)
        self.assertEqual(config.hook_state_path(c), self.root / ".agent" / "hook-state.json")
        with mock.patch.dict(os.environ, {container.INSIDE: "1"}):
            self.assertEqual(config.hook_state_path(c), self.root / ".agent" / "runs" / "hook-state.json")


class Doctor(Base):
    def check(self, c, answers=None, missing=(), environ=None):
        ctx = doctor.Ctx(c, FakeRun(answers, missing), None, None,
                         environ={"CLAUDE_CODE_OAUTH_TOKEN": "t"} if environ is None else environ)
        return doctor.check_container(ctx)

    def test_local_mode_says_nothing(self):
        c = copy.deepcopy(DEFAULTS)
        c["_root"] = str(self.root)
        self.assertEqual(self.check(c), [])

    def test_bad_values_fail_also_in_local_mode(self):
        c = copy.deepcopy(DEFAULTS)
        c["runner"]["container"]["network"] = "host"
        self.assertIn("network 'host'", self.check(c)[0]["hint"])

    def test_branch_mode_fails(self):
        c = cfg(self.root, image="img")
        c["workspace"]["mode"] = "branch"
        self.assertIn("worktree", self.check(c)[0]["hint"])

    def test_runtime_missing_or_down(self):
        self.assertIn("not installed", self.check(cfg(self.root, image="img"), missing=["docker"])[0]["hint"])
        self.assertIn("daemon", self.check(cfg(self.root, image="img"), {"docker info": (1, "")})[0]["hint"])

    def test_no_key(self):
        r = self.check(cfg(self.root, image="img"), environ={})[0]
        self.assertFalse(r["ok"])
        self.assertIn("CLAUDE_CODE_OAUTH_TOKEN", r["hint"])

    def test_image_missing_is_a_warning(self):
        r = self.check(cfg(self.root, image="img"), {"docker image inspect": (1, "")})[0]
        self.assertTrue(r["ok"] and r["warn"])
        self.assertIn("pulled on the first run", r["hint"])

    def test_image_without_claude_fails(self):
        r = self.check(cfg(self.root, image="img"), {"docker run": (0, "claude\n")})[0]
        self.assertFalse(r["ok"])
        self.assertIn("lacks claude", r["hint"])

    def test_healthy(self):
        r = self.check(cfg(self.root, image="img"))[0]
        self.assertTrue(r["ok"] and not r["warn"])
        self.assertIn("image img", r["hint"])


@unittest.skipUnless(os.environ.get("AGENT_KIT_DOCKER_TESTS"), "set AGENT_KIT_DOCKER_TESTS=1 (needs docker, alpine)")
class RealContainer(Base):
    """In a real container: the host home and the gh token are not reachable, the worktree is writable, .git is
    not."""

    def setUp(self):
        super().setUp()
        (self.root / ".git").mkdir()
        self.env = mock.patch.dict(os.environ, {"GH_TOKEN": "host-gh-token"})
        self.env.start()
        os.environ.pop(container.INSIDE, None)
        self.c = cfg(self.root, image="alpine")
        self.sh = container.Command(self.c)

    def tearDown(self):
        self.env.stop()
        for _ in range(10):  # Docker Desktop may hold a bind mount for a moment after the container exits
            try:
                super().tearDown()
                return
            except PermissionError:
                time.sleep(0.5)
        super().tearDown()

    def run_in(self, script):
        return self.sh(script, cwd=self.ws, check=False, env=agentenv.gate_env(self.c), timeout=120)

    def test_host_home_and_gh_token_are_not_reachable(self):
        home = Path.home()
        r = self.run_in(f"ls {home}/.ssh {home}/.config/gh; echo gh=${{GH_TOKEN:-none}}")
        self.assertIn("gh=none", r.stdout)
        self.assertNotIn("host-gh-token", r.stdout + r.stderr)
        self.assertIn("No such file", r.stderr)

    def test_worktree_writable_git_read_only(self):
        r = self.run_in(f"touch ok && touch {self.root}/.git/bad; echo $?")
        self.assertTrue((self.ws / "ok").exists())
        self.assertFalse((self.root / ".git" / "bad").exists())
        self.assertEqual(r.stdout.strip(), "1")


if __name__ == "__main__":
    unittest.main()
