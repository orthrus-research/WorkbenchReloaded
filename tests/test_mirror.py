"""wb mirror against bare repositories on disk: it carries nothing unless machine config lists the mirror; listed,
it fast-forwards each project's set-named branch on the mirror to exactly the commit the Set records, then the Set,
with no tag unless asked; a mirror ahead of the line or diverged from it is refused and left as it is, and the Set is
held back; the commits it would carry are scrubbed first; a dry run sends nothing; and the pre-push hook takes the
Set-recorded commit on a listed mirror, with no --no-verify, and refuses any other commit there and that commit on a
remote no list names. A mirror with history = false gets snapshots instead: a chain of commits that hold a line's files
and name its commit, and nothing the landing remote has."""

import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness  # noqa: E402

from wb import cli, hooks  # noqa: E402
from wb import workspace as workspace_module  # noqa: E402
from wb import mirror as mirror_cli  # noqa: E402
from wb.config import Config  # noqa: E402
from wb.mirror import Mirror  # noqa: E402
from wb.workspace import Workspace, WorkspaceError  # noqa: E402

PROJECT = 'schema = 1\ngate = ["check"]\n\n[project]\nname = "{name}"\n\n[checks.check]\nsteps = [["{{python}}", "-c", "pass"]]\n'


def git(cwd, *args, env=None):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=cwd,
                          check=True, capture_output=True, text=True,
                          env={**os.environ, **(env or {})}).stdout.strip()


def commit(repo: Path, name: str, text: str) -> str:
    (repo / name).write_text(text, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", f"change {name}")
    return git(repo, "rev-parse", "HEAD")


class Fixture(unittest.TestCase):
    """Two landed projects and the Set, each with a bare landing remote and a bare mirror one commit behind."""

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(prefix="wb-mirror-")
        root = self.root = Path(self.folder.name)
        self.repos, self.forges, self.mirrors, self.lines = {}, {}, {}, {}
        for name in ("lib", "app"):
            forge, mirror, repo = root / "forge" / f"{name}.git", root / "github" / f"{name}.git", root / name
            for bare in (forge, mirror):
                bare.parent.mkdir(parents=True, exist_ok=True)
                git(root, "init", "-q", "--bare", "-b", "main", str(bare))
            repo.mkdir()
            git(repo, "init", "-q", "-b", "main")
            (repo / "project.toml").write_text(PROJECT.format(name=name), encoding="utf-8")
            first = commit(repo, "src.txt", "v1")
            git(repo, "remote", "add", "origin", str(forge))
            git(repo, "remote", "add", "github", str(mirror))
            git(repo, "push", "-q", "origin", "main")
            git(repo, "push", "-q", "--no-verify", "github", "main")  # the mirror starts where the forge started
            landed = commit(repo, "src.txt", "v2")  # the landed commit: the forge has it, the mirror does not
            git(repo, "push", "-q", "origin", "main")
            self.repos[name], self.forges[name], self.mirrors[name] = repo, forge, mirror
            self.lines[name] = {"commit": landed, "branch": "main", "first": first}
        self.home = root / "set.git"
        self.set_mirror = root / "github" / "set.git"
        for bare in (self.home, self.set_mirror):
            git(root, "init", "-q", "--bare", "-b", "main", str(bare))
        self.seed = root / "seed"
        self.seed.mkdir()
        git(self.seed, "init", "-q", "-b", "main")
        self.write_set()
        git(self.home, "remote", "add", "github", str(self.set_mirror))
        self.values = {"workspace": {"set": str(self.home), "mirrors": ["github"]},
                       "paths": {"out": str(root / "out")}, "modules": {"ci": {"projects_root": str(root),
                                          "projects": {name: {"repo": name} for name in self.repos}}}}
        self.rules = root / "rules.toml"  # the machine's scrub rules: none beyond the built-in ones
        self.rules.write_text("", encoding="utf-8")
        self.said = []

    def tearDown(self):
        self.folder.cleanup()

    def write_set(self, **moved):
        projects = {name: {"commit": line["commit"], "branch": line["branch"]} for name, line in self.lines.items()}
        projects.update(moved)
        (self.seed / "set.json").write_text(json.dumps({"schema": 1, "projects": projects}, indent=1) + "\n",
                                            encoding="utf-8")
        git(self.seed, "add", "-A")
        git(self.seed, "commit", "-q", "--allow-empty", "-m", "set")
        git(self.seed, "push", "-q", str(self.home), "main")
        return git(self.seed, "rev-parse", "HEAD")

    def workspace(self, **workspace_values) -> Workspace:
        values = {**self.values, "workspace": {**self.values["workspace"], **workspace_values}}
        return Workspace(Config(self.root / "config", values))

    def mirror(self, **workspace_values) -> Mirror:
        return Mirror(self.workspace(**workspace_values), "github", say=self.said.append)

    def tip(self, bare: Path, ref="refs/heads/main"):
        done = subprocess.run(["git", "rev-parse", "-q", "--verify", ref], cwd=bare, capture_output=True, text=True)
        return done.stdout.strip() or None

    def tags(self, bare: Path):
        return git(bare, "tag", "--list").split()

    def store(self) -> Path:
        return self.root / "out" / "store"

    def record(self, landing: str, state="landed", tag=None, **projects) -> dict:
        """A landing record as wb land leaves it once its Set moved, owing its step on github."""
        from wb_core import landing as landings
        record = {"id": landing, "state": state, "job": "j_x", "deadline": 0, "base": "0" * 40,
                  "projects": {name: {"commit": commit, "branch": "main"} for name, commit in projects.items()},
                  "mirror:github": {"state": "pending"}, **({"tag": tag} if tag else {})}
        return landings.write(self.store(), record)

    def step(self, landing: str) -> dict:
        from wb_core import landing as landings
        return landings.read(self.store(), landing)["mirror:github"]

    def install_hooks(self):
        """Workbench's pre-push stub in every checkout, calling this checkout's CLI with this test's config."""
        def toml(table: dict, name="") -> str:
            plain = "".join(f"{key} = {json.dumps(value)}\n" for key, value in table.items()
                            if not isinstance(value, dict))
            return (f"[{name}]\n{plain}\n" if name else plain) + "".join(
                toml(value, f"{name}.{key}".lstrip(".")) for key, value in table.items() if isinstance(value, dict))
        config = self.root / "config"
        config.mkdir(exist_ok=True)
        (config / "workbench.toml").write_text(toml(self.values), encoding="utf-8")
        for repo in self.repos.values():
            hook = repo / ".git" / "hooks" / "pre-push"
            hook.write_text(hooks.stub("pre-push"), encoding="utf-8")
            hook.chmod(0o755)
            git(repo, "config", "wb.cli", str(harness.REPO / "bin" / "wb"))
        return {"WB_CONFIG": str(config), "ORTHRUS_SCRUB_RULES_FILE": str(self.rules)}


class MirrorTest(Fixture):
    # -- switched off ---------------------------------------------------------------------------------------------
    def test_a_remote_no_list_names_carries_nothing(self):
        before = {name: self.tip(bare) for name, bare in self.mirrors.items()}
        for listed in ([], ["elsewhere"]):
            with self.assertRaises(WorkspaceError) as raised:
                self.mirror(mirrors=listed)
            self.assertIn("is not a mirror on this machine", str(raised.exception))
            self.assertIn("nothing was carried", str(raised.exception))
        with self.assertRaises(WorkspaceError) as raised:
            Mirror(Workspace(Config(self.root / "config", {**self.values, "workspace": {"set": str(self.home)}})),
                   "github")
        self.assertIn("lists none", str(raised.exception))  # the default: no mirror at all
        self.assertEqual({name: self.tip(bare) for name, bare in self.mirrors.items()}, before)
        self.assertIsNone(self.tip(self.set_mirror))

    def test_the_landing_remote_and_a_name_git_would_misread_are_not_mirrors(self):
        with self.assertRaises(WorkspaceError) as raised:
            self.workspace(mirrors=["origin"]).mirrors()
        self.assertIn("the remote wb land publishes to", str(raised.exception))
        for bad in ("--force", "../x", "https://github.com/o/r"):
            with self.assertRaises(WorkspaceError):
                self.workspace(mirrors=[bad]).mirrors()
        self.assertEqual(self.workspace(mirrors="github").mirrors(), ["github"])

    # -- carrying -------------------------------------------------------------------------------------------------
    def test_each_line_then_the_set_is_carried_fast_forward_and_exactly(self):
        beyond = commit(self.repos["lib"], "src.txt", "v3, not landed")  # the checkout is ahead of the line
        result = self.mirror().carry()
        self.assertEqual(result["state"], "mirrored", self.said)
        for name, bare in self.mirrors.items():
            self.assertEqual(self.tip(bare), self.lines[name]["commit"], name)  # the line, never the checkout's HEAD
        self.assertNotEqual(self.tip(self.mirrors["lib"]), beyond)
        self.assertEqual(self.tip(self.set_mirror), self.tip(self.home))
        self.assertEqual(list(result["projects"]), ["app", "lib", "set"])  # the Set last
        self.assertEqual([self.tags(bare) for bare in self.mirrors.values()], [[], []])  # no tag unless asked
        again = self.mirror().carry()
        self.assertEqual({r["state"] for r in again["projects"].values()}, {"current"})

    def test_named_projects_alone_are_carried(self):
        result = self.mirror().carry(["lib"])
        self.assertEqual(list(result["projects"]), ["lib"])
        self.assertEqual(self.tip(self.mirrors["lib"]), self.lines["lib"]["commit"])
        self.assertEqual(self.tip(self.mirrors["app"]), self.lines["app"]["first"])
        self.assertIsNone(self.tip(self.set_mirror))
        with self.assertRaises(WorkspaceError) as raised:
            self.mirror().carry(["nothing"])
        self.assertIn("no line in the Set", str(raised.exception))

    def test_a_mirror_ahead_of_the_line_or_diverged_is_refused_and_the_set_held(self):
        ahead = commit(self.repos["lib"], "src.txt", "v3 elsewhere")
        git(self.repos["lib"], "push", "-q", "--no-verify", "github", "main")
        result = self.mirror().carry()
        self.assertEqual(result["state"], "refused")
        self.assertEqual(result["projects"]["lib"]["state"], "refused")
        self.assertIn("ahead of the line", result["projects"]["lib"]["why"])
        self.assertEqual(self.tip(self.mirrors["lib"]), ahead)  # left as it was
        self.assertEqual(result["projects"]["app"]["state"], "pushed")
        self.assertEqual(result["projects"]["set"]["state"], "held")
        self.assertIsNone(self.tip(self.set_mirror))
        git(self.repos["lib"], "reset", "-q", "--hard", self.lines["lib"]["first"])
        other = commit(self.repos["lib"], "other.txt", "diverged")
        git(self.repos["lib"], "push", "-q", "--no-verify", "--force", "github", "main")
        result = self.mirror().carry(["lib"])
        self.assertIn("has diverged", result["projects"]["lib"]["why"])
        self.assertEqual(self.tip(self.mirrors["lib"]), other)

    def test_the_commits_it_carries_are_scrubbed_first(self):
        terms = self.root / "terms.txt"
        terms.write_text("forbiddenword\n", encoding="utf-8")
        repo = self.repos["lib"]
        for text in ("a forbiddenword here\n", "nothing here\n"):  # the second commit takes the word out again
            commit(repo, "notes.txt", text)
        git(repo, "push", "-q", "origin", "main")
        self.write_set(lib={"commit": git(repo, "rev-parse", "HEAD"), "branch": "main"})
        with mock.patch.dict(os.environ, {"ORTHRUS_SCRUB_TERMS_FILE": str(terms),
                                          "ORTHRUS_SCRUB_RULES_FILE": str(self.rules)}):
            result = self.mirror().carry()
        self.assertEqual(result["projects"]["lib"]["state"], "refused")
        self.assertIn("the scrub would refuse", result["projects"]["lib"]["why"])
        self.assertNotIn("could not run", result["projects"]["lib"]["why"])  # it ran, and found the term
        self.assertNotIn("forbiddenword", json.dumps(result) + " ".join(self.said))  # a personal term is never shown
        self.assertEqual(self.tip(self.mirrors["lib"]), self.lines["lib"]["first"])
        self.assertEqual(result["projects"]["set"]["state"], "held")

    def test_a_dry_run_sends_nothing(self):
        result = self.mirror().carry(dry=True)
        self.assertEqual(result["state"], "dry", self.said)
        self.assertEqual({r["state"] for r in result["projects"].values()}, {"dry"})
        for name, bare in self.mirrors.items():
            self.assertEqual(self.tip(bare), self.lines[name]["first"])
        self.assertIsNone(self.tip(self.set_mirror))

    def test_a_tag_goes_only_when_asked_and_only_on_the_line(self):
        lib = self.repos["lib"]
        result = self.mirror().carry(["lib"], tag="v1.0")  # the landing remote has no such tag
        self.assertIn("is not on the line", result["projects"]["lib"]["why"])
        self.assertEqual((self.tip(self.mirrors["lib"]), self.tags(self.mirrors["lib"])),
                         (self.lines["lib"]["first"], []))
        git(lib, "push", "-q", "origin", f"{self.lines['lib']['first']}:refs/tags/v0.9")
        result = self.mirror().carry(["lib"], tag="v0.9")  # on another commit at the landing remote
        self.assertIn("it names", result["projects"]["lib"]["why"])
        git(lib, "push", "-q", "origin", f"{self.lines['lib']['commit']}:refs/tags/v1.0")
        result = self.mirror().carry(["lib"], tag="v1.0")
        self.assertEqual(result["projects"]["lib"]["state"], "pushed", self.said)
        self.assertEqual(self.tip(self.mirrors["lib"], "refs/tags/v1.0^{commit}"), self.lines["lib"]["commit"])
        self.assertEqual(self.mirror().carry(["lib"], tag="v1.0")["projects"]["lib"]["state"], "current")

    def test_a_checkout_without_the_remote_is_not_on_the_mirror_and_holds_nothing_back(self):
        git(self.repos["app"], "remote", "remove", "github")
        result = self.mirror().carry()
        self.assertEqual(result["state"], "mirrored", self.said)
        self.assertEqual(result["projects"]["app"]["state"], "skipped")
        self.assertEqual(result["projects"]["lib"]["state"], "pushed")
        self.assertEqual(result["projects"]["set"]["state"], "pushed")

    def test_the_set_alone_waits_for_every_line_the_mirror_carries(self):
        result = self.mirror().carry(["set"])  # neither line is on the mirror yet
        self.assertEqual(result["projects"]["set"]["state"], "held")
        self.assertIn("app, lib", result["projects"]["set"]["why"])
        self.assertIsNone(self.tip(self.set_mirror))
        self.mirror().carry(["app", "lib"])
        self.assertEqual(self.mirror().carry(["set"])["projects"]["set"]["state"], "pushed", self.said)
        self.assertEqual(self.tip(self.set_mirror), self.tip(self.home))

    def test_the_command_line(self):
        args = cli.build_parser().parse_args(["mirror", "github", "lib", "--dry", "--tag", "v1"])
        self.assertEqual((args.remote, args.projects, args.dry, args.tag), ("github", ["lib"], True, "v1"))
        said = []
        for listed, code in (([], 2), (["github"], 0)):
            workspace = self.workspace(mirrors=listed)
            with mock.patch.object(mirror_cli, "Workspace", lambda: workspace), \
                    mock.patch.object(mirror_cli, "_say", said.append):
                self.assertEqual(args.function(cli.build_parser().parse_args(["mirror", "github"])), code, said)
        self.assertIn("is not a mirror on this machine", said[0])
        ahead = commit(self.repos["lib"], "src.txt", "v3 elsewhere")
        git(self.repos["lib"], "push", "-q", "--no-verify", "github", f"{ahead}:main")
        workspace = self.workspace()
        with mock.patch.object(mirror_cli, "Workspace", lambda: workspace), \
                mock.patch.object(mirror_cli, "_say", said.append):
            self.assertEqual(args.function(cli.build_parser().parse_args(["mirror", "github"])), 1)

    # -- following landings ---------------------------------------------------------------------------------------
    FOLLOW = {"github": {"follow": True}}

    def test_a_mirror_table_lists_its_mirror_and_none_follows_by_default(self):
        from wb_core import settings
        self.assertEqual(self.workspace(mirrors=[]).following(), [])
        self.assertEqual(self.workspace(mirrors=[], mirror={"github": {}}).mirrors(), ["github"])
        self.assertEqual(self.workspace(mirrors=[], mirror={"github": {}}).following(), [])
        self.assertEqual(self.workspace(mirror={"github": {"follow": False}}).following(), [])
        followed = self.workspace(mirrors=["github"], mirror=self.FOLLOW)
        self.assertEqual((followed.mirrors(), followed.following()), (["github"], ["github"]))  # named once
        self.assertEqual(self.workspace(mirrors=[], mirror=self.FOLLOW).mirrors(), ["github"])  # the table lists it
        for bad, said in (({"origin": {"follow": True}}, "the remote wb land publishes to"),
                          ({"--force": {"follow": True}}, "give the name of a git remote"),
                          ({"github": {"follow": "maybe"}}, "follow: expected true or false"),
                          ({"github": {"push": True}}, "push: unknown key (known: follow, history, url)"),
                          ({"github": True}, "must be a table"),
                          ("github", "must be a table")):
            with self.subTest(bad=bad), self.assertRaises(WorkspaceError) as raised:
                self.workspace(mirrors=[], mirror=bad).following()
            self.assertIn(said, str(raised.exception))
        self.assertEqual(self.workspace(mirror={"github": {}}).snapshot_mirrors(), [])  # it keeps its history
        self.assertEqual(self.workspace(mirror={"github": {"history": True}}).snapshot_mirrors(), [])
        self.assertEqual(self.workspace(mirror={"github": {"history": False}}).snapshot_mirrors(), ["github"])
        with self.assertRaises(WorkspaceError) as raised:
            self.workspace(mirror={"github": {"history": "maybe"}}).snapshot_mirrors()
        self.assertIn("history: expected true or false", str(raised.exception))
        config = Config(self.root / "config", {})
        self.assertEqual(settings._check(config, "workspace", settings.WORKSPACE,
                                         {"mirror": self.FOLLOW})["mirror"],
                         {"github": {"follow": True, "history": True, "url": ""}})
        with self.assertRaises(settings.SettingsError) as raised:
            settings._check(config, "workspace", settings.WORKSPACE, {"mirror": {"github": {"follow": "maybe"}}})
        self.assertIn("workspace.mirror.github.follow", str(raised.exception))

    def test_a_landing_step_carries_its_lines_its_tag_and_the_set(self):
        lib = self.repos["lib"]
        git(lib, "push", "-q", "origin", f"{self.lines['lib']['commit']}:refs/tags/v2")
        self.mirror().carry(["app"])  # app was mirrored before; this landing moved lib alone
        self.record("l1", tag="v2", lib=self.lines["lib"]["commit"])
        workspace = self.workspace(mirror=self.FOLLOW)
        self.assertEqual(mirror_cli.behind(workspace), {"github": 1})
        paid = mirror_cli.pay(workspace, self.store(), "github", say=self.said.append)
        self.assertEqual([(p["landing"], p["state"]) for p in paid], [("l1", "done")], self.said)
        self.assertEqual(self.tip(self.mirrors["lib"]), self.lines["lib"]["commit"])
        self.assertEqual(self.tip(self.mirrors["lib"], "refs/tags/v2^{commit}"), self.lines["lib"]["commit"])
        self.assertEqual(self.tip(self.set_mirror), self.tip(self.home))
        self.assertEqual(self.tags(self.mirrors["app"]), [])  # the tag is the landing's, on what it landed
        self.assertEqual((self.step("l1")["state"], self.step("l1")["tries"]), ("done", 1))
        self.assertEqual(mirror_cli.behind(workspace), {"github": 0})
        self.assertEqual(mirror_cli.pay(workspace, self.store(), "github"), [])  # nothing owed: nothing run

    def test_an_older_landing_is_paid_with_the_line_the_set_records_now(self):
        lib = self.repos["lib"]
        git(lib, "push", "-q", "origin", f"{self.lines['lib']['commit']}:refs/tags/v2")
        self.mirror().carry(["app"])
        self.record("l1", tag="v2", lib=self.lines["lib"]["commit"])
        later = commit(lib, "src.txt", "v3")
        git(lib, "push", "-q", "origin", "main")
        self.write_set(lib={"commit": later, "branch": "main"})
        self.record("l2", lib=later)
        workspace = self.workspace(mirror=self.FOLLOW)
        self.assertEqual(mirror_cli.behind(workspace), {"github": 2})
        paid = mirror_cli.pay(workspace, self.store(), "github", say=self.said.append)
        self.assertEqual([(p["landing"], p["state"]) for p in paid], [("l1", "done"), ("l2", "done")], self.said)
        self.assertEqual(self.tip(self.mirrors["lib"]), later)  # the line now, which descends from l1's commit
        self.assertEqual(self.tip(self.mirrors["lib"], "refs/tags/v2^{commit}"), self.lines["lib"]["commit"])
        self.assertEqual(self.tip(self.set_mirror), self.tip(self.home))

    def test_a_failed_step_stays_owed_the_landing_stands_and_the_next_run_pays_it(self):
        self.record("l1", lib=self.lines["lib"]["commit"])  # app's line is not on the mirror: the Set is held
        workspace = self.workspace(mirror=self.FOLLOW)
        paid = mirror_cli.pay(workspace, self.store(), "github", say=self.said.append)
        self.assertEqual(paid[0]["state"], "failed")
        self.assertIn("set: the mirror lacks the line of app", paid[0]["summary"])
        self.assertTrue(any("did not succeed" in line and "wb mirror github" in line for line in self.said),
                        self.said)
        from wb_core import landing as landings
        self.assertEqual(landings.read(self.store(), "l1")["state"], "landed")  # the landing stands
        self.assertEqual((self.step("l1")["state"], self.step("l1")["tries"]), ("failed", 1))
        self.assertEqual(mirror_cli.behind(workspace), {"github": 1})
        ahead = commit(self.repos["app"], "src.txt", "v3 elsewhere")  # and now a mirror ahead of a line
        git(self.repos["app"], "push", "-q", "--no-verify", "github", f"{ahead}:main")
        paid = mirror_cli.pay(workspace, self.store(), "github", say=self.said.append)
        self.assertEqual((paid[0]["state"], self.step("l1")["tries"]), ("failed", 2))
        git(self.mirrors["app"], "update-ref", "refs/heads/main", self.lines["app"]["first"])  # the owner fixes it
        self.mirror().carry(["app"])
        paid = mirror_cli.pay(workspace, self.store(), "github", say=self.said.append)
        self.assertEqual((paid[0]["state"], self.step("l1")["tries"]), ("done", 3), self.said)
        self.assertEqual(mirror_cli.behind(workspace), {"github": 0})

    def test_a_step_waits_for_the_landing_remote_and_is_dropped_once_the_mirror_no_longer_follows(self):
        self.mirror().carry(["app"])
        self.record("l1", state="set-pushed", lib=self.lines["lib"]["commit"])  # branch behind on the landing remote
        workspace = self.workspace(mirror=self.FOLLOW)
        self.assertEqual(mirror_cli.pay(workspace, self.store(), "github"), [])  # never ahead of the landing remote
        self.assertEqual(self.tip(self.mirrors["lib"]), self.lines["lib"]["first"])
        self.assertEqual(mirror_cli.behind(workspace), {"github": 1})  # still owed, and said so
        for off in ({"github": {"follow": False}}, {}):
            with self.subTest(off=off):
                self.record("l1", lib=self.lines["lib"]["commit"])
                paid = mirror_cli.pay(self.workspace(mirror=off), self.store(), "github", say=self.said.append)
                self.assertEqual(paid[0]["state"], "dropped")
                self.assertEqual(self.step("l1")["state"], "dropped")
                self.assertEqual(self.tip(self.mirrors["lib"]), self.lines["lib"]["first"])  # nothing was carried
                self.assertEqual(mirror_cli.pay(self.workspace(mirror=off), self.store(), "github"), [])
        self.assertEqual(mirror_cli.behind(self.workspace(mirror={})), {})

    def test_wb_mirror_pays_the_steps_owed_after_a_full_carry_alone(self):
        self.record("l1", lib=self.lines["lib"]["commit"])
        workspace = self.workspace(mirror=self.FOLLOW)
        said = []
        with mock.patch.object(mirror_cli, "Workspace", lambda: workspace), \
                mock.patch.object(mirror_cli, "_say", said.append):
            for words in (["mirror", "github", "lib"], ["mirror", "github", "--dry"]):
                args = cli.build_parser().parse_args(words)
                self.assertEqual(args.function(args), 0, said)
                self.assertEqual(self.step("l1")["state"], "pending", words)  # named projects or dry: no step paid
            args = cli.build_parser().parse_args(["mirror", "github"])
            self.assertEqual(args.function(args), 0, said)
        self.assertEqual(self.step("l1")["state"], "done", said)
        self.assertEqual(self.tip(self.set_mirror), self.tip(self.home))

    def test_wb_status_says_how_many_landings_a_following_mirror_is_behind(self):
        import io
        from contextlib import redirect_stdout
        self.record("l1", lib=self.lines["lib"]["commit"])
        self.record("l2", lib=self.lines["lib"]["commit"])
        health = {"uptime_s": 1, "version": "x", "commands": {"active": 1, "total": 1}, "commit": "a" * 40}
        client = mock.Mock()
        client.health.return_value = health
        for values, expected in ((self.FOLLOW, "  mirror github: 2 landings behind"), ({}, None)):
            workspace = self.workspace(mirror=values)
            out = io.StringIO()
            with mock.patch.object(cli, "_client", lambda: client), \
                    mock.patch("wb.activity.running", lambda c, h: {"job": 0}), \
                    mock.patch("wb.workspace.Workspace", lambda: workspace), redirect_stdout(out):
                self.assertEqual(cli.build_parser().parse_args(["status"]).function(
                    cli.build_parser().parse_args(["status"])), 0)
            lines = out.getvalue().splitlines()
            if expected:
                self.assertIn(expected, lines)
            else:
                self.assertFalse([line for line in lines if "mirror" in line], lines)

    # -- the pre-push hook ----------------------------------------------------------------------------------------
    def test_the_hook_takes_the_set_recorded_commit_on_a_listed_mirror_alone(self):
        env = self.install_hooks()
        with mock.patch.dict(os.environ, env):
            result = self.mirror().carry(["lib"])
        self.assertEqual(result["projects"]["lib"]["state"], "pushed", self.said)
        self.assertEqual(self.tip(self.mirrors["lib"]), self.lines["lib"]["commit"])
        log = (self.root / "config" / "run" / "hooks.log").read_text(encoding="utf-8").splitlines()
        self.assertIn("pre-push ok", log[-1])  # the hook ran and took it
        app = self.repos["app"]
        beyond = commit(app, "src.txt", "v3, not landed")
        pushed = subprocess.run(["git", "push", "github", f"{beyond}:refs/heads/main"], cwd=app, capture_output=True,
                                text=True, env={**os.environ, **env})
        self.assertNotEqual(pushed.returncode, 0)  # another commit to the mirror: refused
        self.assertIn("moves only by landing", pushed.stderr)
        git(app, "remote", "add", "unlisted", str(self.mirrors["app"]))
        pushed = subprocess.run(["git", "push", "unlisted", f"{self.lines['app']['commit']}:refs/heads/main"],
                                cwd=app, capture_output=True, text=True, env={**os.environ, **env})
        self.assertNotEqual(pushed.returncode, 0)  # the line's commit to a remote no list names: refused
        self.assertIn("moves only by landing", pushed.stderr)
        self.assertEqual(self.tip(self.mirrors["app"]), self.lines["app"]["first"])

    def test_a_forced_push_of_the_line_that_would_rewind_the_mirror_is_refused(self):
        env = self.install_hooks()
        lib = self.repos["lib"]
        ahead = commit(lib, "src.txt", "v3 elsewhere")
        git(lib, "push", "-q", "--no-verify", "github", "main")
        pushed = subprocess.run(["git", "push", "--force", "github", f"{self.lines['lib']['commit']}:refs/heads/main"],
                                cwd=lib, capture_output=True, text=True, env={**os.environ, **env})
        self.assertNotEqual(pushed.returncode, 0, pushed.stderr)
        self.assertIn("never by a forced push", pushed.stderr)
        self.assertNotIn("wb check", pushed.stderr)  # a landing refusal names its own fix
        self.assertEqual(self.tip(self.mirrors["lib"]), ahead)

    def test_the_set_goes_through_its_registered_checkout_with_the_hook(self):
        git(self.home, "remote", "remove", "github")  # the home has no such remote: the Set's checkout carries it
        checkout = self.root / "Set"
        git(self.root, "clone", "-q", "-o", "origin", str(self.home), str(checkout))
        git(checkout, "remote", "add", "github", str(self.set_mirror))
        self.values["modules"]["ci"]["projects"]["set"] = {"repo": "Set"}
        self.repos["set"] = checkout  # install_hooks registers it and puts the stub in it
        head = self.write_set()  # the head moves after the clone: the checkout must fetch it from origin
        env = self.install_hooks()
        with mock.patch.dict(os.environ, env):
            result = self.mirror().carry()
        self.assertEqual(result["projects"]["set"]["state"], "pushed", self.said)
        self.assertEqual(self.tip(self.set_mirror), head)
        log = (self.root / "config" / "run" / "hooks.log").read_text(encoding="utf-8").splitlines()
        self.assertTrue([line for line in log if str(checkout) in line and "pre-push ok" in line], log)
        older = git(self.home, "rev-parse", "main~1")  # no longer the head: the hook knows the Set and refuses it
        git(checkout, "fetch", "-q", "origin")
        pushed = subprocess.run(["git", "push", "--force", "github", f"{older}:refs/heads/main"], cwd=checkout,
                                capture_output=True, text=True, env={**os.environ, **env})
        self.assertNotEqual(pushed.returncode, 0)
        self.assertIn("the Set's own branch", pushed.stderr)
        self.assertEqual(self.tip(self.set_mirror), head)

    def test_the_sets_main_takes_its_head_on_a_listed_mirror_alone(self):
        workspace = self.workspace()
        set_project = type("P", (), {"name": "set"})()
        head = self.write_set()  # a second Set commit: the first is no longer the head
        self.assertEqual(workspace.landing_rule(set_project, head, "refs/heads/main", "github"), "")
        self.assertIn("moves only by landing", workspace.landing_rule(set_project, head, "refs/heads/main", "origin"))
        older = git(self.home, "rev-parse", "main~1")
        self.assertIn("moves only by landing", workspace.landing_rule(set_project, older, "refs/heads/main",
                                                                      "github"))
        lib = workspace.projects()["lib"]
        self.assertEqual(workspace.landing_rule(lib, self.lines["lib"]["commit"], "refs/heads/main", "github"), "")
        self.assertIn("moves only by landing",
                      workspace.landing_rule(lib, self.lines["lib"]["commit"], "refs/heads/main", None))


class SnapshotMirrorTest(Fixture):
    """A mirror whose table says history = false: it gets one snapshot of each line it is carried at and no commit of
    the landing remote, by the command and past the hook alike; the history it held before is replaced once, by the
    flag alone; the public Set goes first."""

    def setUp(self):
        super().setUp()
        for repo in self.repos.values():
            git(repo, "config", "user.name", "Org")
            git(repo, "config", "user.email", "org@example.org")
        self.values["workspace"]["mirror"] = {"github": {"history": False}}
        patched = mock.patch.dict(os.environ, {"ORTHRUS_SCRUB_RULES_FILE": str(self.rules)})
        patched.start()
        self.addCleanup(patched.stop)

    def empty(self, *names):
        for name in names or self.mirrors:
            git(self.mirrors[name], "update-ref", "-d", "refs/heads/main")

    def land(self, name: str, text: str, record: str | None = None) -> str:
        """A new line for the project, as a landing leaves it."""
        landed = commit(self.repos[name], "src.txt", text)
        return self.move(name, landed, record)

    def move(self, name: str, landed: str, record: str | None = None) -> str:
        git(self.repos[name], "push", "-q", "--no-verify", "--force", "origin", f"{landed}:refs/heads/main")
        self.lines[name]["commit"] = landed
        self.write_set()
        if record:
            self.record(record, **{name: landed})
        return landed

    def carried(self, name="lib", **options) -> str:
        """Carries the project and gives the mirror's tip."""
        result = self.mirror().carry([name], **options)
        self.assertIn(result["projects"][name]["state"], ("pushed", "current"), self.said)
        return self.tip(self.mirrors[name])

    def refused(self, name="lib", **options) -> str:
        """Why the project was refused or held back; the mirror's branch stays where it was."""
        before = self.tip(self.mirrors[name])
        result = self.mirror().carry([name], **options)["projects"][name]
        self.assertIn(result["state"], ("refused", "held"))
        self.assertEqual(self.tip(self.mirrors[name]), before)
        return result["why"]

    def field(self, bare: Path, form: str, commit: str) -> str:
        return git(bare, "show", "-s", f"--format={form}", commit)

    def by_hand(self, name: str, *words: str, to="github") -> subprocess.CompletedProcess:
        """A push from the checkout past the hook, as a person makes it."""
        return subprocess.run(["git", "push", *words[:-1], to, words[-1]], cwd=self.repos[name], capture_output=True,
                              text=True, env={**os.environ, **self.env})

    def assert_hook_refuses(self, said: str, name: str, *words: str, to="github"):
        refs = git(self.mirrors[name], "for-each-ref")
        pushed = self.by_hand(name, *words, to=to)
        self.assertNotEqual(pushed.returncode, 0, pushed.stderr)
        self.assertIn(said, " ".join(pushed.stderr.split()))
        self.assertEqual(git(self.mirrors[name], "for-each-ref"), refs)

    def made(self, name: str, commit: str, parent: str | None = None) -> str:
        """The snapshot of ``commit`` on ``parent`` in the checkout, sent nowhere."""
        space = self.workspace()
        return Mirror(space, "github")._make(space.projects()[name], commit, parent)

    def holds(self, bare: Path, commit: str) -> bool:
        return subprocess.run(["git", "cat-file", "-e", commit], cwd=bare, capture_output=True).returncode == 0

    # -- the snapshots --------------------------------------------------------------------------------------------
    def test_a_history_free_mirror_gets_one_parentless_snapshot_with_the_lines_tree(self):
        lib, mirror, line = self.repos["lib"], self.root / "github" / "fresh.git", self.lines["lib"]["commit"]
        git(self.root, "init", "-q", "--bare", "-b", "main", str(mirror))  # a mirror that never held the history
        git(lib, "remote", "set-url", "github", str(mirror))
        self.mirrors["lib"] = mirror
        made = self.carried()
        self.assertEqual(git(mirror, "rev-list", "--all", "--count"), "1")
        self.assertEqual(self.field(mirror, "%P", made), "")
        self.assertEqual(git(mirror, "rev-parse", f"{made}^{{tree}}"), git(lib, "rev-parse", f"{line}^{{tree}}"))
        raw = git(mirror, "cat-file", "commit", made)
        self.assertEqual(raw.partition("\n\n")[2], f"lib at {line[:12]}\n\nSource-Commit: {line}")
        when = self.field(lib, "%ct", line)
        self.assertIn(f"\nauthor Org <org@example.org> {when} +0000\ncommitter Org <org@example.org> {when} +0000\n",
                      raw)
        self.assertNotIn("gpgsig", raw)
        for landed in (line, self.lines["lib"]["first"]):
            self.assertFalse(self.holds(mirror, landed), "no commit of the landing remote is there")

    def test_each_later_carry_adds_one_child_and_a_second_run_sends_nothing(self):
        self.empty()
        first = self.carried()
        self.assertEqual(self.mirror().carry(["lib"])["projects"]["lib"]["state"], "current")
        self.land("lib", "v3")
        line = self.land("lib", "v4")  # two landings since: one snapshot, of the line now
        second = self.carried()
        self.assertEqual(self.field(self.mirrors["lib"], "%P", second), first)
        self.assertIn(line, self.field(self.mirrors["lib"], "%B", second))
        self.assertEqual(self.mirror().carry(["lib"])["projects"]["lib"]["state"], "current")
        self.assertEqual(self.tip(self.mirrors["lib"]), second)

    def test_a_line_that_moves_with_the_same_tree_still_gets_a_snapshot(self):
        self.empty()
        first = self.carried()
        git(self.repos["lib"], "commit", "-q", "--allow-empty", "-m", "the same files")
        line = self.move("lib", git(self.repos["lib"], "rev-parse", "HEAD"))
        second = self.carried()
        self.assertEqual(self.field(self.mirrors["lib"], "%P", second), first)
        self.assertEqual(self.workspace().snapshot_source(self.repos["lib"], second), line)

    def test_a_snapshot_is_the_same_commit_when_made_twice(self):
        self.empty()
        made = self.carried()
        self.empty()
        with mock.patch.dict(os.environ, {"GIT_AUTHOR_DATE": "@1 +0100", "GIT_COMMITTER_NAME": "Other"}):
            self.assertEqual(self.carried(), made)
        git(self.repos["lib"], "config", "--unset", "user.email")
        self.empty()
        with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}):
            self.assertIn("no user.name and user.email", self.refused())

    # -- credits ----------------------------------------------------------------------------------------------------
    def credit(self, text: str, message: str, name="lib") -> str:
        """A new line whose commit has ``message`` after its subject."""
        repo = self.repos[name]
        (repo / "src.txt").write_text(text, encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "change src.txt", "-m", message)
        return self.move(name, git(repo, "rev-parse", "HEAD"))

    def said_by(self, made: str, name="lib") -> str:
        """The whole message of a commit of the checkout, as its bytes are."""
        raw = subprocess.run(["git", "cat-file", "commit", made], cwd=self.repos[name], check=True,
                             capture_output=True).stdout
        return raw.partition(b"\n\n")[2].decode("utf-8")

    TRAILERS = ("Co-authored-by: Ada Lovelace <ada@example.org>\n"
                "co-AUTHORED-by:   Zoë Ångström   <zoe@example.org>   \n"
                "Co-authored-by: Ada Again <ADA@Example.org>\n"
                "Co-authored-by: no address\n"
                "Co-authored-by: <nameless@example.org>\n"
                "Co-authored-by: Spaced <spa ced@example.org>\n"
                "Co-authored-by: Two <one@example.org> <two@example.org>\n"
                "Co-authored-by: Angle > Name <angle@example.org>\n"
                "Co-authored-by: Bell\x07 <bell@example.org>\n"
                "Co-authored-by: Break\u2028Name <break@example.org>\n"
                "Co-authored-by: Folded\n  Name <folded@example.org>\n"
                "Reviewed-by: Rex <rex@example.org>")
    CREDITS = ("Co-authored-by: Ada Lovelace <ada@example.org>\n"
               "Co-authored-by: Zoë Ångström   <zoe@example.org>\n"
               "Co-authored-by: Folded Name <folded@example.org>\n")

    def test_a_snapshot_credits_whom_the_landed_commit_itself_credits(self):
        self.empty("lib")
        self.credit("v3", "Co-authored-by: Earlier <earlier@example.org>")  # an ancestor's credit is not read
        line = self.credit("v4", self.TRAILERS)
        made = self.carried()
        self.assertEqual(self.said_by(made), f"lib at {line[:12]}\n\nSource-Commit: {line}\n{self.CREDITS}")
        self.assertEqual(self.workspace().snapshot_source(self.repos["lib"], made), line)

    def test_a_line_in_the_body_that_is_no_trailer_credits_nobody(self):
        self.empty("lib")
        line = self.credit("v3", "Co-authored-by: Mid Body <mid@example.org>\n\nAnd this ends the message.")
        self.assertEqual(self.said_by(self.carried()), f"lib at {line[:12]}\n\nSource-Commit: {line}\n")

    def test_a_partial_clone_without_the_blobs_reads_the_same_credits(self):
        repo, clone = self.repos["lib"], self.root / "partial"
        (repo / "src.txt").unlink()
        (repo / "moved.txt").write_text("v1\nv2\nv3\n", encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "add")
        git(repo, "mv", "moved.txt", "renamed.txt")
        (repo / "renamed.txt").write_text("v1\nv2\nv4\n", encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "rename", "-m", "Co-authored-by: Ada <ada@example.org>")
        line = git(repo, "rev-parse", "HEAD")
        git(repo, "config", "uploadpack.allowFilter", "true")
        git(self.root, "clone", "-q", "--filter=blob:none", "--no-checkout", f"file://{repo}", str(clone))
        self.assertIn("?", git(clone, "rev-list", "--objects", "--missing=print", "HEAD"))  # the blobs stayed behind
        self.assertEqual(workspace_module.credited(clone, line), ["Ada <ada@example.org>"])
        self.assertEqual(workspace_module.snapshot_message(clone, "lib", line),
                         workspace_module.snapshot_message(repo, "lib", line))

    def test_a_work_tree_in_the_environment_changes_no_credit(self):
        line = self.credit("v3", "Co-authored-by: Ada <ada@example.org>")
        with mock.patch.dict(os.environ, {"GIT_WORK_TREE": str(self.repos["lib"])}):
            self.assertEqual(workspace_module.credited(self.repos["lib"], line), ["Ada <ada@example.org>"])

    def test_a_snapshot_with_credits_is_the_same_commit_whatever_git_is_told(self):
        self.empty("lib")
        # The last paragraph mixes prose with trailers git does not know: none of it is a trailer block to git.
        mixed = self.credit("v3", "Some words here\nFoo: bar\nCo-authored-by: Mix <mix@example.org>")
        line = self.credit("v4", "Co-authored-by: Zoë <zoe@example.org>\nReviewed-by: Rex <rex@example.org>")
        made = {one: self.made("lib", one) for one in (mixed, line)}
        self.assertEqual(self.said_by(made[mixed]), f"lib at {mixed[:12]}\n\nSource-Commit: {mixed}\n")
        self.assertEqual(self.said_by(made[line]), f"lib at {line[:12]}\n\nSource-Commit: {line}\n"
                                                   "Co-authored-by: Zoë <zoe@example.org>\n")

        def same():
            for one, snapshot in made.items():
                self.assertEqual(self.made("lib", one), snapshot)
                self.assertEqual(self.workspace().snapshot_source(self.repos["lib"], snapshot), one)
        given = self.root / "gitconfig"
        given.write_text('[trailer "foo"]\n\tkey = Foo\n', encoding="utf-8")
        with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(given), "GIT_CONFIG_COUNT": "1",
                                          "GIT_CONFIG_KEY_0": "trailer.foo.key", "GIT_CONFIG_VALUE_0": "Foo",
                                          "GIT_CONFIG_PARAMETERS": "'trailer.foo.key'='Foo'"}):
            same()
        for key, value in (("trailer.separators", "="), ("i18n.logOutputEncoding", "ISO-8859-1"),
                           ("core.commentChar", "C"), ("trailer.foo.key", "Foo"), ("trailer.fixes.key", "Fixes"),
                           ("trailer.co-authored-by.key", "Foo"), ("trailer.reviewed-by.key", "Co-authored-by")):
            with self.subTest(key):
                git(self.repos["lib"], "config", key, value)
                same()
                git(self.repos["lib"], "config", "--unset", key)

    def written(self, message: bytes, name="lib") -> str:
        """A new line whose commit has exactly these bytes after its subject, which git commit would rewrite."""
        repo = self.repos[name]
        tree, parent = self.field(repo, "%T %H", "HEAD").split()
        who = b"Org <org@example.org> 1700000000 +0000"
        raw = (f"tree {tree}\nparent {parent}\n".encode() + b"author " + who + b"\ncommitter " + who +
               b"\n\nwritten by hand\n\n" + message + b"\n")
        made = subprocess.run(["git", "hash-object", "-w", "-t", "commit", "--stdin"], cwd=repo, check=True,
                              capture_output=True, input=raw).stdout.decode().strip()
        return self.move(name, made)

    def test_a_credit_with_a_noncharacter_is_left_out(self):
        self.empty("lib")
        left = "".join(f"Co-authored-by: N{n}{c} <n{n}@example.org>\n"
                       for n, c in enumerate("\ufffe\uffff\ufdd0\ufdef\U0010ffff"))
        line = self.written(f"{left}Co-authored-by: One <one@example.org>".encode())
        made = self.carried()
        self.assertEqual(self.said_by(made), f"lib at {line[:12]}\n\nSource-Commit: {line}\n"
                                             "Co-authored-by: One <one@example.org>\n")
        self.assertEqual(self.workspace().snapshot_source(self.repos["lib"], made), line)

    def test_a_byte_that_is_no_utf8_is_replaced_and_the_hooks_check_is_of_bytes(self):
        self.empty("lib")
        line = self.written(b"Co-authored-by: Bad\xff Byte <bad@example.org>")
        made = self.carried()
        self.assertEqual(self.said_by(made), f"lib at {line[:12]}\n\nSource-Commit: {line}\n"
                                             "Co-authored-by: Bad\ufffd Byte <bad@example.org>\n")
        raw = subprocess.run(["git", "cat-file", "commit", made], cwd=self.repos["lib"], check=True,
                             capture_output=True).stdout.replace("\ufffd".encode(), b"\xff")
        forged = subprocess.run(["git", "hash-object", "-w", "-t", "commit", "--stdin"], cwd=self.repos["lib"],
                                check=True, capture_output=True, input=raw).stdout.decode().strip()
        self.assertIsNone(self.workspace().snapshot_source(self.repos["lib"], forged))

    def test_the_hook_takes_the_credits_of_the_source_and_no_others(self):
        self.env, lib = self.install_hooks(), self.repos["lib"]
        self.empty("lib")
        one, two = "Co-authored-by: One <one@example.org>\n", "Co-authored-by: Two <two@example.org>\n"
        line = self.credit("v3", one + two)
        tree, when = self.field(lib, "%T %ct", line).split()
        who, plain = f"Org <org@example.org> {when} +0000", f"lib at {line[:12]}\n\nSource-Commit: {line}\n"

        def forged(credits: str) -> str:
            raw = f"tree {tree}\nauthor {who}\ncommitter {who}\n\n{plain}{credits}"
            return subprocess.run(["git", "hash-object", "-w", "-t", "commit", "--stdin"], cwd=lib, check=True,
                                  capture_output=True, input=raw.encode()).stdout.decode().strip()
        three = "Co-authored-by: Three <three@example.org>\n"
        for what, credits in {"none": "", "missing": one, "added": one + two + three,
                              "altered": one + two.replace("Two", "Too"), "reordered": two + one,
                              "apart": "\n" + one + two}.items():
            with self.subTest(what):
                self.assert_hook_refuses("it is not a snapshot", "lib", f"{forged(credits)}:refs/heads/main")
        exact = forged(one + two)
        self.assertEqual(exact, self.made("lib", line))
        pushed = self.by_hand("lib", f"{exact}:refs/heads/main")
        self.assertEqual(pushed.returncode, 0, pushed.stderr)

    def test_the_next_snapshot_sits_on_one_with_credits(self):
        self.empty("lib")
        line = self.credit("v3", "Co-authored-by: One <one@example.org>")
        first = self.carried()
        space = self.workspace()
        self.assertEqual(space.mirror_holds(space.projects()["lib"], line, first), ("snapshot", line))
        self.assertEqual(self.mirror().carry(["lib"])["projects"]["lib"]["state"], "current")
        self.land("lib", "v4")
        self.assertEqual(self.field(self.mirrors["lib"], "%P", self.carried()), first)

    def test_a_credit_the_scrub_refuses_reaches_no_mirror(self):
        self.env, lib = self.install_hooks(), self.repos["lib"]
        self.empty("lib")
        self.rules.write_text("attribution-names = ['examplebot']\n", encoding="utf-8")
        line = self.credit("v3", "Co-authored-by: examplebot <bot@example.org>")
        for dry in (True, False):
            self.assertIn("the scrub would refuse the snapshot", self.refused(dry=dry))
        self.assert_hook_refuses("attribution", "lib", f"{self.made('lib', line)}:refs/heads/main")
        self.assertIsNone(self.tip(self.mirrors["lib"]))

    def test_a_dry_run_sends_no_snapshot_and_writes_no_permit(self):
        self.assertEqual(self.mirror().carry(["lib"], dry=True, replace=True)["projects"]["lib"]["state"], "dry")
        self.assertEqual(self.tip(self.mirrors["lib"]), self.lines["lib"]["first"])
        self.assertIsNone(self.tip(self.repos["lib"], "refs/wb/replaced/github/main"))
        self.empty("lib")
        self.assertEqual(self.mirror().carry(["lib"], dry=True)["projects"]["lib"]["state"], "dry")
        self.assertIsNone(self.tip(self.mirrors["lib"]))

    def test_the_first_snapshot_has_its_whole_tree_scrubbed(self):
        terms = self.root / "terms.txt"
        terms.write_text("forbiddenword\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"ORTHRUS_SCRUB_TERMS_FILE": str(terms)}):
            self.land("lib", "a forbiddenword here\n")
            self.assertIn("the scrub would refuse the snapshot", self.refused(replace=True))
            self.assertIn("the scrub would refuse the snapshot", self.refused(replace=True, dry=True))

    # -- the history it held --------------------------------------------------------------------------------------
    def test_old_history_is_refused_without_the_flag_and_replaced_once_with_it(self):
        lib, mirror, old = self.repos["lib"], self.mirrors["lib"], self.lines["lib"]["first"]
        git(mirror, "update-ref", "refs/heads/old-work", old)
        why = self.refused()
        self.assertIn(f"at {old[:12]} holds origin's history, and github takes snapshots only: wb mirror github lib "
                      "--replace-history replaces it once", why)
        from wb import hooks as real  # the mirror moves after it was read: the lease leaves it
        moved = commit(lib, "other.txt", "elsewhere")
        git(lib, "push", "-q", "--no-verify", "github", f"{moved}:refs/heads/aside")

        def race(*_):
            git(mirror, "update-ref", "refs/heads/main", moved)
            return []
        with mock.patch.object(real, "carry_findings", race):
            result = self.mirror().carry(["lib"], replace=True)["projects"]["lib"]
        self.assertIn("the push was refused", result["why"])
        self.assertEqual(self.tip(mirror), moved)
        git(mirror, "update-ref", "refs/heads/main", old)
        git(mirror, "update-ref", "-d", "refs/heads/aside")

        self.env = self.install_hooks()
        with mock.patch.dict(os.environ, self.env):
            result = self.mirror().carry(["lib"], replace=True)["projects"]["lib"]
        self.assertEqual(result["state"], "pushed", self.said)
        made = self.tip(mirror)
        self.assertEqual((result["snapshot"], result["from"], result["left"]), (made, old, ["refs/heads/old-work"]))
        self.assertEqual(self.field(mirror, "%P", made), "")
        self.assertIsNone(self.tip(lib, "refs/wb/replaced/github/main"))  # the permit ends with its push
        self.assertEqual(self.tip(lib, "refs/wb/kept/github/main"), old)  # the old tip is kept
        self.assertEqual(self.mirror().carry(["lib"], replace=True)["projects"]["lib"]["state"], "current")
        self.land("lib", "v3")
        space, project = self.workspace(), self.workspace().projects()["lib"]
        rootless = Mirror(space, "github", say=self.said.append)._make(project, self.lines["lib"]["commit"], None)
        self.assert_hook_refuses(f"its parent is not {made[:12]}", "lib", "--force", f"{rootless}:refs/heads/main")
        with mock.patch.dict(os.environ, self.env):  # with the flag again: a child, and nothing forced
            self.assertEqual(self.field(mirror, "%P", self.carried(replace=True)), made)

    def test_the_hook_refuses_the_replacement_without_the_permit_ref(self):
        self.env, lib, old = self.install_hooks(), self.repos["lib"], self.lines["lib"]["first"]
        space = self.workspace()
        made = Mirror(space, "github")._make(space.projects()["lib"], self.lines["lib"]["commit"], None)
        said = (f"github's main at {old[:12]} still holds origin's history; only wb mirror github lib "
                "--replace-history replaces it, once")
        self.assert_hook_refuses(said, "lib", "--force", f"{made}:refs/heads/main")
        git(lib, "update-ref", "refs/wb/replaced/github/main", self.lines["lib"]["commit"])  # it names another tip
        self.assert_hook_refuses(said, "lib", "--force", f"{made}:refs/heads/main")

    def test_an_interrupted_replacement_finishes_on_the_next_run(self):
        mirror, lib = self.mirrors["lib"], self.repos["lib"]
        stop = mirror / "hooks" / "pre-receive"
        stop.parent.mkdir(exist_ok=True)
        stop.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        stop.chmod(0o755)
        self.assertIn("the push was refused", self.refused(replace=True))
        for ref in ("refs/wb/replaced/github/main", "refs/wb/kept/github/main"):
            self.assertIsNone(self.tip(lib, ref))  # the permit ends with its push, and nothing was replaced
        self.assertIn("--replace-history", self.refused())
        stop.unlink()
        made = self.carried(replace=True)
        git(lib, "update-ref", "-d", "refs/remotes/github/main")  # replaced, then stopped before it was noted
        self.assertEqual(self.mirror().carry(["lib"], replace=True)["projects"]["lib"]["state"], "current")
        self.assertEqual(self.carried(), made)

    def test_a_history_is_replaced_once_even_when_the_mirror_is_put_back(self):
        self.env, mirror, lib = self.install_hooks(), self.mirrors["lib"], self.repos["lib"]
        old, line = self.lines["lib"]["first"], self.lines["lib"]["commit"]
        made = self.carried(replace=True)
        for back in (old, line):
            git(lib, "push", "-q", "--no-verify", "--force", "github", f"{back}:refs/heads/main")
            self.assertIn(f"was replaced once already (refs/wb/kept/github/main keeps {old[:12]})",
                          self.refused(replace=True))
            git(lib, "update-ref", "refs/wb/replaced/github/main", back)
            self.assert_hook_refuses("was replaced once already", "lib", "--force", f"{made}:refs/heads/main")

    def test_a_tip_that_holds_a_snapshot_is_never_replaced_as_history(self):
        lib, mirror = self.repos["lib"], self.mirrors["lib"]
        self.empty("lib")
        first = self.carried()
        git(lib, "checkout", "-q", "-b", "offered", first)  # a branch cut from the mirror, as a contributor cuts it
        offered = commit(lib, "offered.txt", "from outside")
        git(lib, "checkout", "-q", "main")
        git(lib, "merge", "-q", "--allow-unrelated-histories", "-m", "merge the offer", "offered")
        self.move("lib", git(lib, "rev-parse", "HEAD"))  # landed: both commits are part of the line now
        git(lib, "push", "-q", "--no-verify", "github", f"{offered}:refs/heads/main")
        for replace in (False, True):
            self.assertIn("someone moved it there", self.refused(replace=replace))
        git(mirror, "update-ref", "refs/heads/main", first)
        second = self.carried(replace=True)
        self.assertEqual(self.field(mirror, "%P", second), first)
        self.assertIsNone(self.tip(lib, "refs/wb/kept/github/main"))

    def test_a_snapshot_below_the_tip_is_told_by_its_message_and_an_unread_history_is_foreign(self):
        lib, line = self.repos["lib"], self.lines["lib"]["commit"]
        source = "ab" * 20  # a commit this checkout never had, so its snapshot cannot be verified
        said = f"lib at {source[:12]}\n\nSource-Commit: {source}\n"
        for credits in ("", "Co-authored-by: One <one@example.org>\nCo-authored-by: Two <two@example.org>\n"):
            with self.subTest(credits=bool(credits)):
                lost = git(lib, "commit-tree", f"{line}^{{tree}}", "-m", (said + credits).strip())
                offered = git(lib, "commit-tree", f"{line}^{{tree}}", "-p", lost, "-m", "from outside")
                git(lib, "merge", "-q", "--allow-unrelated-histories", "-m", "merge the offer", offered)
                self.move("lib", git(lib, "rev-parse", "HEAD"))
                git(lib, "push", "-q", "--no-verify", "github", f"+{offered}:refs/heads/main")
                self.assertIn("someone moved it there", self.refused(replace=True))

    def test_a_shallow_checkout_replaces_nothing(self):
        line = self.lines["lib"]["commit"]
        shallow = self.root / "shallow"
        git(self.root, "clone", "-q", "--depth", "1", f"file://{self.forges['lib']}", str(shallow))
        git(shallow, "remote", "add", "github", str(self.mirrors["lib"]))
        git(self.repos["lib"], "push", "-q", "--no-verify", "github", f"{line}:refs/heads/main")
        self.values["modules"]["ci"]["projects"]["lib"]["repo"] = "shallow"
        for replace in (False, True):
            self.assertIn("git fetch --unshallow", self.refused(replace=replace))
        git(shallow, "config", "user.name", "Org")
        git(shallow, "config", "user.email", "org@example.org")
        git(shallow, "fetch", "-q", "--unshallow")
        git(self.mirrors["lib"], "update-ref", "refs/heads/aside", line)  # so it is not taken for origin
        self.carried(replace=True)

    def test_a_history_that_cannot_be_listed_is_foreign(self):
        from wb import workspace as workspaces
        space, line, real = self.workspace(), self.lines["lib"]["commit"], subprocess.run
        project = space.projects()["lib"]
        self.assertEqual(space.mirror_holds(project, line, line), ("history", None))

        def broken(words, *args, **options):
            done = real(words, *args, **options)
            return subprocess.CompletedProcess(words, 128, "", "") if words[1:2] == ["rev-list"] else done
        with mock.patch.object(workspaces.subprocess, "run", broken):
            self.assertEqual(space.mirror_holds(project, line, line), ("foreign", None))

    def test_a_remote_that_pushes_elsewhere_than_it_reads_is_never_forced(self):
        lib, mirror, old = self.repos["lib"], self.mirrors["lib"], self.lines["lib"]["first"]
        other = self.root / "github" / "other.git"
        git(self.root, "clone", "-q", "--mirror", str(mirror), str(other))
        public = self.keep_public()
        git(self.home, "push", "-q", "github", "main")
        for repo, bare in ((lib, mirror), (public, self.set_mirror)):
            for urls in ((other,), (bare, other)):
                for url in urls:
                    git(repo, "remote", "set-url", "--add", "--push", "github", str(url))
                name = "lib" if repo == lib else "set"
                why = self.mirror().carry([name], replace=True)["projects"][name]["why"]
                self.assertIn("does not push to exactly the one URL it is read from", why)
                git(repo, "config", "--unset-all", "remote.github.pushurl")
        self.assertEqual((self.tip(mirror), self.tip(other)), (old, old))
        self.assertEqual(self.tip(self.set_mirror), self.tip(self.home))

    def test_a_replacement_that_arrived_though_its_push_failed_counts_as_the_one(self):
        """The connection ends after the mirror took the push, or the command does, so no answer says that it did."""
        public, private = self.keep_public(), self.tip(self.home)
        git(self.home, "push", "-q", "github", "main")
        real = mirror_cli._run

        def cut(repo, *args):
            done = real(repo, *args)
            if args[0] == "push" and "github" in args:
                if how is KeyboardInterrupt:
                    raise KeyboardInterrupt
                return subprocess.CompletedProcess(args, 1, "", "the remote end hung up")
            return done
        for name, bare, holder, old in (("lib", self.mirrors["lib"], self.repos["lib"], self.lines["lib"]["first"]),
                                        ("set", self.set_mirror, self.home, private)):
            for how in ("failed", KeyboardInterrupt):
                with self.subTest(name=name, how=how), mock.patch.object(mirror_cli, "_run", cut):
                    if how is KeyboardInterrupt:
                        with self.assertRaises(KeyboardInterrupt):
                            self.mirror().carry([name], replace=True)
                    else:
                        why = self.mirror().carry([name], replace=True)["projects"][name]["why"]
                        self.assertIn(f"so refs/wb/kept/github/main keeps {old[:12]}: run this again", why)
                self.assertNotEqual(self.tip(bare), old)
                self.assertEqual(self.mirror().carry([name], replace=True)["projects"][name]["state"], "current")
                self.assertEqual(self.tip(holder, "refs/wb/kept/github/main"), old)
                self.assertIsNone(self.tip(holder, "refs/wb/replaced/github/main"))
                git(bare, "update-ref", "refs/heads/main", old)
                why = self.mirror().carry([name], replace=True)["projects"][name]["why"]
                self.assertIn("was replaced once already", why)
                git(holder, "update-ref", "-d", "refs/wb/kept/github/main")
        self.assertFalse(self.holds(public, private))

    def test_a_replacement_whose_command_was_killed_counts_as_the_one(self):
        lib, old = self.repos["lib"], self.lines["lib"]["first"]
        git(lib, "update-ref", "refs/wb/replaced/github/main", old)  # the permit it left: the push may have arrived
        self.assertIn(f"was replaced once already (refs/wb/kept/github/main keeps {old[:12]})",
                      self.refused(replace=True))
        self.assertIsNone(self.tip(lib, "refs/wb/replaced/github/main"))

    def test_a_dry_run_leaves_the_permit_a_killed_run_left(self):
        lib, old = self.repos["lib"], self.lines["lib"]["first"]
        git(lib, "update-ref", "refs/wb/replaced/github/main", old)
        for replace in (False, True):
            self.assertIn("was cut short (refs/wb/replaced/github/main is still there)",
                          self.refused(replace=replace, dry=True))
        self.assertEqual(self.tip(lib, "refs/wb/replaced/github/main"), old)
        self.assertIsNone(self.tip(lib, "refs/wb/kept/github/main"))

    def test_a_run_during_a_replacement_leaves_it_alone(self):
        """A dry run, a plain one, a second replacement and a landing's step, each made just before the forced push
        goes out: they are refused, and the first replacement goes through past the hook."""
        self.values["workspace"]["mirror"] = {"github": {"history": False, "follow": True}}
        self.keep_public()
        self.env = self.install_hooks()
        private = self.tip(self.home)
        git(self.home, "push", "-q", "github", "main")
        self.record("l1", lib=self.lines["lib"]["commit"])
        real, said = mirror_cli._run, "another run is replacing what github's main holds now"
        during = []

        def meanwhile(repo, *args, **options):
            if args[0] == "push" and not during:
                during.append(None)  # the runs below push nothing, and start no others
                permit = self.tip(holder, "refs/wb/replaced/github/main")
                during[:] = [self.mirror().carry([name], **flags)["projects"][name]["why"]
                             for flags in ({"dry": True}, {"dry": True, "replace": True}, {}, {"replace": True})]
                if name == "lib":
                    during.append(mirror_cli.pay(self.workspace(), self.store(), "github",
                                                 say=self.said.append)[0]["summary"])
                self.assertEqual((permit, self.tip(holder, "refs/wb/replaced/github/main")), (old, old))
                self.assertIsNone(self.tip(holder, "refs/wb/kept/github/main"))
            return real(repo, *args, **options)
        for name, bare, holder, old in (("set", self.set_mirror, self.home, private),
                                        ("lib", self.mirrors["lib"], self.repos["lib"], self.lines["lib"]["first"])):
            with self.subTest(name=name), mock.patch.dict(os.environ, self.env):
                during.clear()
                with mock.patch.object(mirror_cli, "_run", meanwhile):
                    result = self.mirror().carry([name], replace=True)["projects"][name]
                self.assertEqual(result["state"], "pushed", self.said)
                self.assertEqual(len(during), 5 if name == "lib" else 4)
                for why in during:
                    self.assertIn(said, why)
                self.assertNotEqual(self.tip(bare), old)
                self.assertEqual(self.tip(holder, "refs/wb/kept/github/main"), old)
                self.assertIsNone(self.tip(holder, "refs/wb/replaced/github/main"))
        self.assertEqual([step["state"] for step in mirror_cli.pay(self.workspace(), self.store(), "github",
                                                                   say=self.said.append)], ["done"], self.said)

    def test_a_replacement_made_since_the_mirror_was_read_is_not_made_again(self):
        from wb import hooks as real
        lib, mirror, old = self.repos["lib"], self.mirrors["lib"], self.lines["lib"]["first"]
        first = []

        def race(*_):
            if not first:
                first.append(None)
                first[:] = [self.carried(replace=True)]
                git(mirror, "update-ref", "refs/heads/main", old)  # the old tip again, so the lease would hold
            return []
        with mock.patch.object(real, "carry_findings", race):
            self.assertIn("another run replaced what github's main held meanwhile", self.refused(replace=True))
        self.assertEqual((self.tip(mirror), self.tip(lib, "refs/wb/kept/github/main")), (old, old))

    def test_a_mirror_moved_to_an_unknown_commit_during_the_push_keeps_the_one_replacement(self):
        """Someone pushes from another clone after the mirror was read: the lease refuses, nothing was replaced, and
        their commit never enters the repository the push came from."""
        from wb import hooks as real
        public, private = self.keep_public(), self.tip(self.home)
        git(self.home, "push", "-q", "github", "main")
        for name, bare, repo, holder, old in (
                ("lib", self.mirrors["lib"], self.repos["lib"], self.repos["lib"], self.lines["lib"]["first"]),
                ("set", self.set_mirror, public, self.home, private)):
            with self.subTest(name=name):
                other = self.root / f"elsewhere-{name}"
                git(self.root, "clone", "-q", str(bare), str(other))
                moved = commit(other, "other.txt", "pushed meanwhile")

                def race(*_):
                    git(other, "push", "-q", "origin", "main")
                    return []
                refs = git(repo, "for-each-ref")
                with mock.patch.object(real, "carry_findings", race):
                    why = self.mirror().carry([name], replace=True)["projects"][name]["why"]
                self.assertIn("the push was refused", why)
                self.assertNotIn("may have arrived", why)
                self.assertEqual(self.tip(bare), moved)
                for ref in ("refs/wb/replaced/github/main", "refs/wb/kept/github/main"):
                    self.assertIsNone(self.tip(holder, ref))
                self.assertFalse(self.holds(repo, moved))
                if name == "set":
                    self.assertEqual(git(repo, "for-each-ref"), refs)
                    self.assertFalse(self.holds(repo, private))
                git(bare, "update-ref", "refs/heads/main", old)  # put back: the one replacement is still to be made
                self.assertEqual(self.mirror().carry([name], replace=True)["projects"][name]["state"], "pushed",
                                 self.said)

    def test_an_unknown_tip_counts_as_the_replacement_when_it_holds_it_or_cannot_be_fetched(self):
        lib, mirror, old = self.repos["lib"], self.mirrors["lib"], self.lines["lib"]["first"]
        real, other = mirror_cli._run, self.root / "elsewhere"

        def cut(repo, *args, **options):
            if args[0] == "fetch" and options.get("env") and not fetches:
                return subprocess.CompletedProcess(args, 128, "", "the remote end hung up")
            done = real(repo, *args, **options)
            if args[0] == "push" and "github" in args:
                git(self.root, "clone", "-q", str(mirror), str(other / str(fetches)))
                if not fetches:  # what is there does not hold it, and nobody can tell
                    git(other / str(fetches), "reset", "-q", "--hard", git(mirror, "rev-parse", "aside"))
                commit(other / str(fetches), "other.txt", "pushed on what is there")
                git(other / str(fetches), "push", "-q", "--force", "origin", "main")
                return subprocess.CompletedProcess(args, 1, "", "the remote end hung up")
            return done
        git(mirror, "update-ref", "refs/heads/aside", old)
        for fetches in (True, False):
            with self.subTest(fetches=fetches), mock.patch.object(mirror_cli, "_run", cut):
                why = self.mirror().carry(["lib"], replace=True)["projects"]["lib"]["why"]
                self.assertIn(f"so refs/wb/kept/github/main keeps {old[:12]}: run this again", why)
            self.assertEqual(self.tip(lib, "refs/wb/kept/github/main"), old)
            git(mirror, "update-ref", "refs/heads/main", old)
            git(lib, "update-ref", "-d", "refs/wb/kept/github/main")

    def test_a_foreign_ahead_or_unknown_tip_is_refused_and_left(self):
        self.env, lib, mirror = self.install_hooks(), self.repos["lib"], self.mirrors["lib"]
        said = "neither a snapshot Workbench made nor only origin's own history"
        ahead = commit(lib, "src.txt", "v3, not landed")
        git(lib, "push", "-q", "--no-verify", "github", f"{ahead}:refs/heads/main")
        for replace in (False, True):
            self.assertIn(said, self.refused(replace=replace))
        self.empty("lib")
        made = self.carried()
        other = self.root / "elsewhere"  # a commit put on the snapshot at the forge, as a merge button does
        git(self.root, "clone", "-q", str(mirror), str(other))
        merged = commit(other, "src.txt", "merged there")
        git(other, "push", "-q", "origin", "main")
        self.land("lib", "v4")
        space = self.workspace()
        child = Mirror(space, "github")._make(space.projects()["lib"], self.lines["lib"]["commit"], made)
        unknown = space.gate(space.projects()["lib"], [f"x {child} refs/heads/main {merged}"],
                             remote_url=str(mirror), remote="github")
        self.assertIn(f"is at {merged[:12]}, which this repository does not have: wb mirror github fetches it first",
                      unknown["refused"][0]["reason"])
        self.assertNotEqual(self.by_hand("lib", "--force", f"{child}:refs/heads/main").returncode, 0)
        for replace in (False, True):
            self.assertIn(said, self.refused(replace=replace))
        self.assert_hook_refuses(said, "lib", "--force", f"{child}:refs/heads/main")
        self.assertEqual(self.tip(mirror), merged)

    def test_a_stale_set_cannot_move_the_mirror_backward(self):
        self.env = self.install_hooks()
        self.empty("lib")
        old, first = self.lines["lib"]["commit"], self.carried()
        newer = self.land("lib", "v3")
        self.carried()
        self.move("lib", old)  # this machine's Set is behind the one the mirror was carried from
        for replace in (False, True):
            self.assertIn(f"already holds a snapshot of {newer[:12]}, at or past the line {old[:12]} this machine's "
                          "Set records: sync the Set", self.refused(replace=replace))
        self.assert_hook_refuses("at or past the line", "lib", "--force", f"{first}:refs/heads/main")
        clone = self.root / "second"  # another checkout, which has yet to fetch the commit the mirror was carried at
        git(self.root, "clone", "-q", "--no-local", str(self.forges["lib"]), str(clone))
        git(clone, "remote", "add", "github", str(self.mirrors["lib"]))
        self.assertFalse(self.holds(clone, newer))
        git(self.repos["lib"], "push", "-q", "--no-verify", "origin", f"{newer}:refs/heads/landed-since")
        self.values["modules"]["ci"]["projects"]["lib"]["repo"] = "second"
        self.assertIn("sync the Set", self.refused())

    def test_a_tag_never_arrives_without_its_branch(self):
        mirror, line = self.mirrors["lib"], self.lines["lib"]["commit"]
        self.empty("lib")
        git(self.repos["lib"], "push", "-q", "origin", f"{line}:refs/tags/v2")
        stop = mirror / "hooks" / "update"  # the mirror protects the branch and takes the tag
        stop.parent.mkdir(exist_ok=True)
        stop.write_text('#!/bin/sh\ntest "$1" != refs/heads/main\n', encoding="utf-8")
        stop.chmod(0o755)
        self.assertIn("the push was refused", self.refused(tag="v2"))
        self.assertEqual(git(mirror, "for-each-ref"), "")

    # -- the hook -------------------------------------------------------------------------------------------------
    def test_a_source_with_spaces_is_judged_like_any_other(self):
        self.values["modules"]["ci"]["projects"]["app"]["gate"] = False
        self.env = self.install_hooks()
        for name in ("lib", "app"):  # gated or not
            work, landed = commit(self.repos[name], "src.txt", "v3, not landed"), self.lines[name]["commit"]
            for source in ("HEAD@{0 seconds ago}", ":/change src.txt"):
                for ref, said in (("refs/heads/x", "github takes snapshots only"),
                                  ("refs/tags/v9", "names only a snapshot on main"),
                                  ("refs/heads/main", "still holds origin's history")):
                    self.assert_hook_refuses(said, name, "--force", f"{source}:{ref}")
            self.assertFalse(self.holds(self.mirrors[name], work))
        landed = self.lines["lib"]["commit"]
        for ref, said in (("refs/heads/main", "moves only by landing"), ("refs/heads/x", "has not passed")):
            pushed = self.by_hand("lib", "--force", f":/change src.txt:{ref}", to="origin")
            self.assertIn(said, " ".join(pushed.stderr.split()))
        self.assertEqual(git(self.forges["lib"], "for-each-ref", "--format=%(objectname) %(refname)"),
                         f"{landed} refs/heads/main")

    def test_a_line_git_never_writes_refuses_the_push(self):
        zero = "0" * 40
        for name, gate in (("lib", True), ("app", False)):
            self.values["modules"]["ci"]["projects"][name]["gate"] = gate
            space = self.workspace()
            project = space.projects()[name]
            for remote in ("origin", "github"):
                for line in ("words", f"x {zero} refs/heads/x", f"x HEAD refs/heads/x {zero}"):
                    refused = space.gate(project, [line], remote=remote)["refused"]
                    self.assertIn("cannot be read", refused[0]["reason"])

    def test_replace_refs_and_grafts_change_no_verdict(self):
        self.env, lib, line = self.install_hooks(), self.repos["lib"], self.lines["lib"]["commit"]
        self.empty("lib")
        work = commit(lib, "src.txt", "v3, not landed")
        git(lib, "replace", work, self.made("lib", line))  # git shows the snapshot where the work commit is asked for
        self.assert_hook_refuses("it is not a snapshot", "lib", f"{work}:refs/heads/main")
        space, grafts = self.workspace(), lib / ".git" / "info" / "grafts"
        grafts.parent.mkdir(exist_ok=True)
        grafts.write_text(f"{line} {work}\n", encoding="utf-8")  # git shows the line as a child of the work commit
        self.assertEqual(space.mirror_holds(space.projects()["lib"], line, work), ("foreign", None))

    def test_a_commit_that_differs_from_the_snapshot_in_one_field_is_refused(self):
        self.env, lib, line = self.install_hooks(), self.repos["lib"], self.lines["lib"]["commit"]
        self.empty("lib")
        tree, when = self.field(lib, "%T %ct", line).split()
        other = self.field(lib, "%T", self.lines["lib"]["first"])
        who, message = "Org <org@example.org>", f"lib at {line[:12]}\n\nSource-Commit: {line}\n"

        def forged(tree=tree, author=f"{who} {when} +0000", committer=f"{who} {when} +0000", more="",
                   early="", message=message):
            raw = f"tree {tree}\n{early}author {author}\ncommitter {committer}\n{more}\n{message}"
            return subprocess.run(["git", "hash-object", "-w", "-t", "commit", "--literally", "--stdin"], cwd=lib,
                                  check=True, capture_output=True, input=raw.encode()).stdout.decode().strip()
        later, zone, someone = f"{who} {int(when) + 1} +0000", f"{who} {when} +0100", f"A <a@example.org> {when} +0000"
        for what, fields in {"tree": {"tree": other}, "time": {"author": later, "committer": later},
                             "zone": {"author": zone, "committer": zone}, "author": {"author": someone},
                             "committer": {"committer": someone}, "author time": {"author": later},
                             "header": {"more": "encoding UTF-8\n"}, "signature": {"more": "gpgsig x\n"},
                             "early header": {"early": "note x\n"},
                             "short id": {"message": message.replace(line[:12], line[1:13], 1)},
                             "words": {"message": message + "and more\n"}}.items():
            with self.subTest(what):
                self.assert_hook_refuses("it is not a snapshot", "lib", f"{forged(**fields)}:refs/heads/main")
        exact = forged()
        self.assertEqual(exact, self.made("lib", line))
        pushed = self.by_hand("lib", f"{exact}:refs/heads/main")
        self.assertEqual(pushed.returncode, 0, pushed.stderr)

    def test_the_branch_and_the_tags_are_never_deleted_past_the_hook(self):
        self.env, lib, mirror = self.install_hooks(), self.repos["lib"], self.mirrors["lib"]
        git(mirror, "config", "receive.denyDeleteCurrent", "ignore")
        for ref in ("refs/heads/old-work", "refs/tags/v2"):
            git(mirror, "update-ref", ref, self.lines["lib"]["first"])
        for ref in ("refs/heads/main", "refs/tags/v2"):
            self.assert_hook_refuses("nothing deletes it from here", "lib", f":{ref}")
        pushed = self.by_hand("lib", ":refs/heads/old-work")
        self.assertEqual(pushed.returncode, 0, pushed.stderr)
        self.assertIsNone(self.tip(mirror, "refs/heads/old-work"))

    def test_the_hook_refuses_the_lines_commit_work_branches_and_landing_refs(self):
        self.env, line = self.install_hooks(), self.lines["lib"]["commit"]
        self.empty("lib")
        self.assert_hook_refuses(f"takes only the snapshot wb mirror github makes of the line {line[:12]}; "
                                 f"{line[:12]} is not it", "lib", f"{line}:refs/heads/main")
        for ref in ("refs/heads/feat/x", "refs/landed/l1/lib"):
            self.assert_hook_refuses(f"github takes snapshots only ([workspace.mirror.github] history = false): {ref} "
                                     "would carry origin's commits there. Push it to origin", "lib", f"{line}:{ref}")
        with mock.patch.dict(os.environ, self.env):
            made = self.carried()  # and it takes the snapshot
        self.assert_hook_refuses("takes snapshots only", "lib", f"{made}:refs/heads/feat/x")

    def test_the_hook_refuses_a_branch_cut_from_an_old_root(self):
        lib, old = self.repos["lib"], self.lines["lib"]["commit"]
        git(lib, "checkout", "-q", "--orphan", "again")
        root = commit(lib, "src.txt", "started again")
        self.move("lib", root)
        self.values["modules"]["ci"]["projects"]["lib"]["root"] = root
        self.env = self.install_hooks()
        self.empty("lib")
        for commit_, ref in ((old, "refs/heads/feat/x"), (root, "refs/heads/feat/y")):
            self.assert_hook_refuses("takes snapshots only", "lib", f"{commit_}:{ref}")
        self.assert_hook_refuses("takes only the snapshot", "lib", f"{old}:refs/heads/main")
        with mock.patch.dict(os.environ, self.env):
            made = self.carried()  # a snapshot has its own root, which the root rule leaves to this one
        pushed = self.by_hand("lib", f"{made}:refs/heads/feat/x", to="origin")
        self.assertNotEqual(pushed.returncode, 0, "the landing remote still asks the root rule")

    def test_an_ungated_project_is_still_judged(self):
        self.values["modules"]["ci"]["projects"]["lib"]["gate"] = False
        self.env, line = self.install_hooks(), self.lines["lib"]["commit"]
        self.assert_hook_refuses("takes snapshots only", "lib", f"{line}:refs/heads/feat/x")
        self.assert_hook_refuses("still holds origin's history", "lib", f"{line}:refs/heads/main")

    def test_a_push_to_the_mirrors_url_is_judged_as_the_mirror(self):
        self.env, line = self.install_hooks(), self.lines["lib"]["commit"]
        self.assert_hook_refuses("github takes snapshots only", "lib", f"{line}:refs/heads/feat/x",
                                 to=str(self.mirrors["lib"]))
        git(self.repos["lib"], "remote", "add", "other", str(self.mirrors["lib"]))
        self.assert_hook_refuses("github takes snapshots only", "lib", f"{line}:refs/heads/feat/x", to="other")
        space, lib = self.workspace(), self.repos["lib"]
        git(lib, "remote", "set-url", "github", "git@forge.example:Org/lib.git")
        for url, mirror in (("https://forge.example/org/lib", "github"), ("ssh://git@forge.example:22/org/lib.git",
                            "github"), ("https://forge.example/org/app.git", None)):
            self.assertEqual(space.history_free(lib, url, url), mirror, url)

    def test_the_mirrors_url_prefix_tells_it_in_a_checkout_without_its_remote(self):
        lib, line = self.repos["lib"], self.lines["lib"]["commit"]
        git(lib, "remote", "remove", "github")

        def refused(url, remote, **values):
            space = self.workspace(**values)
            done = space.gate(space.projects()["lib"], [f"x {line} refs/heads/feat/x {'0' * 40}"], remote_url=url,
                              remote=remote)
            return " ".join(one["reason"] for one in done["refused"])
        org = {"github": {"history": False, "url": "github.com/My-Org"}}
        rule = "github takes snapshots only"
        for url in ("https://github.com/my-org/lib.git", "git@github.com:My-Org/lib",
                    "https://www.github.com/my-org/x"):
            for remote in (url, "gh"):
                self.assertNotIn(rule, refused(url, remote))
                self.assertIn(rule, refused(url, remote, mirror=org))
        for url in ("https://github.com/my-org-2/lib.git", "https://github.com/other/lib", str(self.forges["lib"])):
            self.assertNotIn(rule, refused(url, url, mirror=org), url)
        for prefix in ("github.com", "https://GitHub.com/"):
            self.assertIn(rule, refused("https://github.com/other/lib", "gh",
                                        mirror={"github": {"history": False, "url": prefix}}))
        self.assertNotIn(rule, refused("https://github.com/my-org/lib", "gh", mirror=org,
                                       private_forges=["github.com"]))
        git(lib, "remote", "set-url", "origin", "https://github.com/my-org/lib.git")  # a prefix that takes in origin
        self.assertIn("origin and github share a URL", refused("https://github.com/my-org/lib.git", "origin",
                                                               mirror=org))

    def test_a_mirror_url_that_names_no_host_is_refused(self):
        for bad in ("github", "-x", "github.com/*", "me@github/org", "github.com:443/org", "git@github.com:org",
                    "../github", "/srv/mirrors", "github.com/../org", "two words", " "):
            with self.subTest(bad), self.assertRaises(WorkspaceError) as raised:
                self.workspace(mirror={"github": {"history": False, "url": bad}}).snapshot_mirrors()
            self.assertIn(f"[workspace.mirror.github] url is {bad!r}: give the mirror's host", str(raised.exception))

    def test_a_snapshot_never_goes_to_the_landing_remotes_url_or_a_private_forge(self):
        lib, forge, line = self.repos["lib"], self.forges["lib"], self.lines["lib"]["commit"]
        space = self.workspace()
        made = Mirror(space, "github")._make(space.projects()["lib"], line, None)
        self.env = self.install_hooks()
        for to in ("origin", str(forge)):
            pushed = self.by_hand("lib", "--force", f"{made}:refs/heads/main", to=to)
            self.assertNotEqual(pushed.returncode, 0)
            self.assertIn("moves only by landing", pushed.stderr)
        git(lib, "remote", "set-url", "github", str(forge))  # a checkout that calls the landing remote github
        self.assertIsNone(space.history_free(lib, "github", str(forge)))
        for replace in (False, True):
            self.assertIn("keeps the history", self.refused(replace=replace))
        git(lib, "remote", "set-url", "github", "https://forge.example/org/lib.git")
        self.values["workspace"]["private_forges"] = ["forge.example"]
        for replace in (False, True):
            self.assertIn("keeps the history", self.refused(replace=replace))
        self.assertEqual(self.tip(forge), line)

    def test_every_spelling_of_one_repository_is_that_repository(self):
        lib, space = self.repos["lib"], self.workspace()
        link = self.root / "linked"
        link.symlink_to(self.root / "github")
        for url in (f"{link}/lib.git", f"file://{link}/lib", f"file://localhost{link}/lib.git",
                    f"{self.root}/github/./lib.git", "../github/lib.git"):
            self.assertEqual(space.history_free(lib, url, url), "github", url)
        git(lib, "remote", "set-url", "github", "git@github.com:Org/lib.git")
        ssh = self.root / "ssh_config"
        ssh.write_text("Host public\n  HostName github.com\n  User git\n", encoding="utf-8")
        git(lib, "config", "core.sshCommand", f"ssh -F {ssh}")
        for url in ("ssh://git@ssh.github.com:443/org/lib.git", "https://www.github.com/org/lib", "public:org/lib.git"):
            self.assertEqual(space.history_free(lib, url, url), "github", url)
        self.assertIsNone(space.history_free(lib, "x", "public:org/app.git"))
        here = socket.gethostname()
        git(lib, "remote", "set-url", "origin", "http://127.0.0.1:3000/org/lib.git")
        for host in ("localhost", "[::1]", here):  # this machine's forge, however it is named
            git(lib, "remote", "set-url", "github", f"http://{host}:3000/org/lib.git")
            self.assertIn("keeps the history", self.refused(replace=True), host)
            self.assertEqual(self.workspace(private_forges=["127.0.0.1:3000"]).private_forge(
                f"http://{host}:3000/org/x.git"), "127.0.0.1:3000", host)
        self.assertIsNone(self.workspace(private_forges=["127.0.0.1:3000"]).private_forge(f"http://{here}:3001/o/x"))

    def test_the_landing_remote_is_never_replaced_under_another_name(self):
        lib, forge, line = self.repos["lib"], self.forges["lib"], self.lines["lib"]["commit"]
        link, copy = self.root / "linked", self.root / "copy.git"
        link.symlink_to(self.root / "forge")
        for url in (f"{link}/lib.git", f"{self.root}/forge/./lib.git", "../forge/lib.git"):
            git(lib, "remote", "set-url", "github", url)
            self.mirrors["lib"] = forge
            self.assertIn("keeps the history", self.refused(replace=True), url)
        git(self.root, "clone", "-q", "--mirror", str(forge), str(copy))  # nothing but its content can tell
        git(lib, "remote", "set-url", "github", str(copy))
        self.mirrors["lib"] = copy
        self.assertIn("holds exactly the refs origin holds", self.refused(replace=True))
        git(copy, "update-ref", "refs/landed/l1/lib", line)
        self.assertIn("holds refs/landed/l1/lib", self.refused(replace=True))
        git(copy, "update-ref", "-d", "refs/landed/l1/lib")
        git(copy, "update-ref", "refs/heads/aside", line)  # it is another repository
        self.assertEqual(self.field(copy, "%P", self.carried(replace=True)), "")
        self.assertEqual(self.tip(forge), line)

    def test_a_url_the_landing_remote_and_the_mirror_share_is_refused(self):
        self.values["modules"]["ci"]["projects"]["lib"]["gate"] = False
        self.env, lib, line = self.install_hooks(), self.repos["lib"], self.lines["lib"]["commit"]
        git(lib, "remote", "set-url", "--add", "--push", "origin", str(self.mirrors["lib"]))
        for to in ("origin", "github", str(self.mirrors["lib"])):
            self.assert_hook_refuses("origin and github share a URL", "lib", f"{line}:refs/heads/x", to=to)
        git(lib, "config", "--unset-all", "remote.origin.pushurl")
        self.env |= {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "remote.origin.pushurl",
                     "GIT_CONFIG_VALUE_0": str(self.mirrors["lib"])}
        self.assert_hook_refuses("origin and github share a URL", "lib", f"{line}:refs/heads/x", to="origin")

    # -- tags -----------------------------------------------------------------------------------------------------
    def test_a_tag_is_judged_by_what_the_mirrors_branch_holds(self):
        self.env, lib, line = self.install_hooks(), self.repos["lib"], self.lines["lib"]["commit"]
        self.empty("lib")
        first = self.carried()
        rule = "names only a snapshot on main of a commit that is or was the line"
        for aside in (self.made("lib", line, line), self.made("lib", line, self.lines["lib"]["first"])):
            git(lib, "update-ref", "refs/remotes/github/main", aside)  # what this checkout last saw is no proof
            self.assert_hook_refuses(rule, "lib", f"{aside}:refs/tags/v3")
        git(lib, "update-ref", "-d", "refs/remotes/github/main")
        pushed = self.by_hand("lib", f"{first}:refs/tags/v3")
        self.assertEqual(pushed.returncode, 0, pushed.stderr)

    def test_a_tag_names_the_snapshot_of_a_landed_commit_and_never_moves(self):
        lib, mirror, line = self.repos["lib"], self.mirrors["lib"], self.lines["lib"]["commit"]
        self.empty("lib")
        self.env = self.install_hooks()
        git(lib, "push", "-q", "--no-verify", "origin", f"{line}:refs/tags/v2")
        with mock.patch.dict(os.environ, self.env):
            first = self.carried(tag="v2")  # with the branch, in one push
            self.assertEqual(self.tip(mirror, "refs/tags/v2"), first)
            self.assertEqual(self.mirror().carry(["lib"], tag="v2")["projects"]["lib"]["state"], "current")
            self.land("lib", "v3")
            second = self.carried()
        rule = "names only a snapshot on main of a commit that is or was the line"
        self.assert_hook_refuses(rule, "lib", f"{line}:refs/tags/v2.1")  # the line's own commit
        self.assert_hook_refuses(rule, "lib", f"{first}:refs/tags/v2.1")  # no landing on record names its source
        self.record("l1", lib=line)
        git(lib, "tag", "-a", "-m", "words", "said", first)
        self.assert_hook_refuses(rule, "lib", "refs/tags/said:refs/tags/v2.1")  # an annotated tag
        self.assert_hook_refuses(f"github has tag v2 on {first[:12]}, and nothing is forced", "lib", "--force",
                                 f"{second}:refs/tags/v2")
        space = self.workspace()
        aside = Mirror(space, "github")._make(space.projects()["lib"], self.lines["lib"]["commit"], None)
        self.assert_hook_refuses(rule, "lib", f"{aside}:refs/tags/v3")  # a snapshot the branch never took
        pushed = self.by_hand("lib", f"{first}:refs/tags/v2.1")
        self.assertEqual(pushed.returncode, 0, pushed.stderr)

    # -- following landings ---------------------------------------------------------------------------------------
    def test_a_landing_step_follows_with_snapshots_and_never_replaces(self):
        lib, mirror, line = self.repos["lib"], self.mirrors["lib"], self.lines["lib"]["commit"]
        self.values["workspace"]["mirror"] = {"github": {"history": False, "follow": True}}
        git(lib, "push", "-q", "origin", f"{line}:refs/tags/v2")
        self.record("l1", tag="v2", lib=line)

        def pay():
            return mirror_cli.pay(self.workspace(), self.store(), "github", say=self.said.append)
        paid = pay()
        self.assertEqual(paid[0]["state"], "failed")
        self.assertIn("--replace-history", paid[0]["summary"])
        self.assertEqual(self.tip(mirror), self.lines["lib"]["first"])  # a step replaces nothing
        first = self.carried(replace=True)
        self.assertEqual([step["state"] for step in pay()], ["done"], self.said)
        self.assertEqual(self.tip(mirror, "refs/tags/v2"), first)
        skipped = self.land("lib", "v3")
        git(lib, "push", "-q", "origin", f"{skipped}:refs/tags/v3")
        self.record("l2", tag="v3", lib=skipped)
        last = self.land("lib", "v4", record="l3")
        self.assertEqual([step["state"] for step in pay()], ["done", "done"], self.said)
        self.assertEqual(self.workspace().snapshot_source(lib, self.tip(mirror)), last)
        self.assertEqual(self.field(mirror, "%P", self.tip(mirror)), first)
        self.assertEqual(self.tags(mirror), ["v2"])  # l2's commit was never carried: its tag has no snapshot
        self.assertTrue(any("tag v3 skipped" in line for line in self.said), self.said)

    # -- the public Set -------------------------------------------------------------------------------------------
    def keep_public(self) -> Path:
        """A public Set of two commits, whose repository has the mirror as a remote."""
        public, seed = self.root / "public.git", self.root / "public-seed"
        git(self.root, "init", "-q", "--bare", "-b", "main", str(public))
        seed.mkdir()
        git(seed, "init", "-q", "-b", "main")
        self.pins = [commit(seed, "set.json", '{"schema": 1, "projects": {}}\n'), commit(seed, "README.md", "lines\n")]
        git(seed, "push", "-q", str(public), "main")
        git(public, "remote", "add", "github", str(self.set_mirror))
        self.values["workspace"]["public"] = {"repo": str(public), "lines": ["lib"]}
        return public

    def test_the_public_set_goes_first_and_replaces_the_sets_history_once(self):
        public = self.keep_public()
        private = git(self.home, "rev-parse", "main")
        git(self.home, "push", "-q", "github", "main")  # what a mirror of the Set itself left there
        self.write_set()
        self.empty()
        result = self.mirror().carry()
        self.assertEqual(result["projects"]["set"]["state"], "refused")
        self.assertIn("holds the Set's own history", result["projects"]["set"]["why"])
        self.assertEqual(self.tip(self.set_mirror), private)
        result = self.mirror().carry(["lib", "set"], dry=True, replace=True)
        self.assertEqual((result["state"], self.tip(self.set_mirror)), ("dry", private), self.said)
        from wb import hooks as real

        def race(*_):
            git(self.set_mirror, "update-ref", "refs/heads/main", moved)
            return []
        git(self.home, "push", "-q", "github", "main:refs/heads/aside")
        moved = git(self.home, "rev-parse", "main")
        with mock.patch.object(real, "carry_findings", race):  # it moved after it was read: the lease leaves it
            raced = self.mirror().carry(["set"], replace=True)["projects"]["set"]
        self.assertIn("the push was refused", raced["why"])
        self.assertEqual(self.tip(self.set_mirror), moved)

        result = self.mirror().carry(replace=True)
        self.assertEqual(result["state"], "mirrored", self.said)
        self.assertEqual(list(result["projects"]), ["set", "app", "lib"])  # the public Set first
        self.assertEqual(self.tip(self.set_mirror), self.pins[1])
        self.assertEqual(result["projects"]["set"]["left"], ["refs/heads/aside"])
        for commit_ in (private, moved):
            self.assertFalse(self.holds(public, commit_), "the Set's own commits never reach the public repository")
        self.assertEqual(self.mirror().carry(["set"])["projects"]["set"]["state"], "current")

    def test_the_public_set_moves_forward_plainly_and_never_over_another_history(self):
        public = self.keep_public()
        git(public, "push", "-q", "github", f"{self.pins[0]}:refs/heads/main")
        self.assertEqual(self.mirror().carry(["set"])["projects"]["set"]["state"], "pushed", self.said)
        self.assertEqual(self.tip(self.set_mirror), self.pins[1])
        other = self.root / "elsewhere"
        git(self.root, "clone", "-q", str(self.set_mirror), str(other))
        moved = commit(other, "README.md", "changed there")
        git(other, "push", "-q", "origin", "main")
        for replace in (False, True):
            result = self.mirror().carry(["set"], replace=replace)["projects"]["set"]
            self.assertIn("has diverged from the public Set", result["why"])
        self.assertEqual(self.tip(self.set_mirror), moved)
        git(public, "remote", "set-url", "github", str(self.home))  # the Set's home is never the mirror
        head = self.tip(self.home)
        result = self.mirror().carry(["set"], replace=True)["projects"]["set"]
        self.assertIn("keeps the history", result["why"])
        self.assertEqual(self.tip(self.home), head)

    def test_the_sets_home_is_never_replaced_under_another_name(self):
        public = self.keep_public()
        link, copy, head = self.root / "linked.git", self.root / "copy.git", self.tip(self.home)
        link.symlink_to(self.home)
        git(self.root, "clone", "-q", "--mirror", str(self.home), str(copy))
        for url, said in ((link, "keeps the history"), (copy, "holds exactly the refs")):
            git(public, "remote", "set-url", "github", str(url))
            self.assertIn(said, self.mirror().carry(["set"], replace=True)["projects"]["set"]["why"])
            self.assertEqual((self.tip(self.home), self.tip(copy)), (head, head))

    def test_a_public_set_that_was_rerooted_replaces_what_it_was(self):
        from wb import public as public_set
        public = self.keep_public()
        git(public, "config", "user.name", "Org")
        git(public, "config", "user.email", "org@example.org")
        self.assertEqual(self.mirror().carry(["set"])["projects"]["set"]["state"], "pushed", self.said)
        rooted = public_set.Public(self.workspace(), say=self.said.append).reroot()["commit"]
        for before in self.pins:  # carried at the old tip, or at a commit before it
            git(self.set_mirror, "update-ref", "refs/heads/main", before)
            why = self.mirror().carry(["set"])["projects"]["set"]["why"]
            self.assertIn("holds the public Set from before its reroot", why)
            self.assertIn("--replace-history", why)
            result = self.mirror().carry(["set"], replace=True)["projects"]["set"]
            self.assertEqual((result["state"], self.tip(self.set_mirror)), ("pushed", rooted), self.said)
            self.assertEqual(self.tip(public, "refs/wb/kept/github/main"), before)
            git(public, "update-ref", "-d", "refs/wb/kept/github/main")  # the owner allows one more
        self.assertEqual(self.mirror().carry(["set"], replace=True)["projects"]["set"]["state"], "current")

    def test_a_commit_made_on_the_public_set_is_never_the_sets_own_history(self):
        from wb import public as public_set
        public = self.keep_public()
        git(public, "config", "user.name", "Org")
        git(public, "config", "user.email", "org@example.org")

        def offered(onto):
            """A contributor's commit on ``onto`` at the mirror, merged into the Set."""
            seat = self.root / f"seat-{onto[:12]}"
            git(self.root, "clone", "-q", str(self.home), str(seat))
            git(seat, "fetch", "-q", str(public), onto)
            git(seat, "checkout", "-q", "--detach", onto)
            made = commit(seat, "offered.txt", "from outside")
            git(seat, "push", "-q", str(self.set_mirror), f"+{made}:refs/heads/main")
            git(seat, "checkout", "-q", "main")
            git(seat, "merge", "-q", "--allow-unrelated-histories", "-X", "ours", "-m", "merge the offer", made)
            git(seat, "push", "-q", "origin", "main")
            return made
        moved = [offered(self.pins[1])]
        rooted = public_set.Public(self.workspace(), say=self.said.append).reroot()["commit"]
        moved.append(offered(rooted))
        for tip in moved:  # on the public Set from before its reroot, and on the one after it
            git(self.set_mirror, "update-ref", "refs/heads/main", tip)
            for replace in (False, True):
                result = self.mirror().carry(["set"], replace=replace)["projects"]["set"]
                self.assertIn("has diverged from the public Set", result["why"])
            self.assertEqual(self.tip(self.set_mirror), tip)

    def test_the_sets_history_is_replaced_once_even_when_it_is_put_back(self):
        self.keep_public()
        private = self.tip(self.home)
        git(self.home, "push", "-q", "github", "main")
        self.assertEqual(self.mirror().carry(["set"], replace=True)["projects"]["set"]["state"], "pushed", self.said)
        self.assertEqual(self.tip(self.home, "refs/wb/kept/github/main"), private)
        self.assertIsNone(self.tip(self.home, "refs/wb/replaced/github/main"))
        git(self.home, "push", "-q", "--force", "github", "main")
        for replace in (False, True):
            result = self.mirror().carry(["set"], replace=replace)["projects"]["set"]
            self.assertIn(f"was replaced once already (refs/wb/kept/github/main keeps {private[:12]})", result["why"])
        self.assertEqual(self.tip(self.set_mirror), private)

    def test_the_sets_landing_urls_are_read_where_they_were_written(self):
        public, private = self.keep_public(), self.tip(self.home)
        forge, seat = self.root / "forge" / "set.git", self.root / "seats" / "Set"
        git(self.root, "init", "-q", "--bare", "-b", "main", str(forge))
        git(self.home, "push", "-q", str(forge), "main")
        git(self.root, "clone", "-q", str(self.home), str(seat))
        self.values["modules"]["ci"]["projects"]["set"] = {"repo": "seats/Set"}
        for where, url in ((self.home, os.path.relpath(forge, self.home)), (seat, "../../forge/set.git")):
            with self.subTest(url):  # a relative URL leads elsewhere from the public Set's repository
                others = git(where, "remote").split()
                git(where, "remote", "set-url" if "origin" in others else "add", "origin", url)
                git(public, "remote", "set-url", "github", str(forge))
                why = self.mirror().carry(["set"], replace=True)["projects"]["set"]["why"]
                self.assertIn("keeps the history", why)
                self.assertEqual(self.tip(forge), private)
                git(where, "remote", "remove", "origin")
        git(seat, "remote", "add", "origin", str(forge))
        copy = self.root / "copy.git"  # only what it holds tells that it is what the checkout lands to
        git(self.root, "clone", "-q", "--mirror", str(forge), str(copy))
        git(self.home, "update-ref", "refs/heads/aside", private)
        git(public, "remote", "set-url", "github", str(copy))
        why = self.mirror().carry(["set"], replace=True)["projects"]["set"]["why"]
        self.assertIn("holds exactly the refs the Set checkout's origin holds", why)
        self.assertEqual(self.tip(copy), private)

    def test_the_sets_own_history_never_goes_there(self):
        self.empty()
        result = self.mirror().carry()  # no public Set is kept
        self.assertEqual(result["projects"]["set"]["state"], "skipped")
        result = self.mirror().carry(["set"])["projects"]["set"]
        self.assertIn("the Set's own history never goes to github", result["why"])
        self.assertIsNone(self.tip(self.set_mirror))
        checkout = self.root / "Set"
        git(self.root, "clone", "-q", "-o", "origin", str(self.home), str(checkout))
        git(checkout, "remote", "add", "github", str(self.set_mirror))
        self.values["modules"]["ci"]["projects"]["set"] = {"repo": "Set"}
        self.repos["set"], self.mirrors["set"] = checkout, self.set_mirror
        self.env = self.install_hooks()
        for ref in ("refs/heads/main", "refs/heads/feat/x", "refs/tags/v1"):
            self.assert_hook_refuses("the Set's own history never goes to github", "set", f"HEAD:{ref}")

    def test_a_project_whose_set_pin_the_mirror_lacks_is_held(self):
        self.keep_public()
        self.empty()
        public = self.root / "public.git"
        git(public, "push", "-q", "github", f"{self.pins[0]}:refs/heads/main")

        def pin(set_commit):
            (self.repos["lib"] / "set.pin").write_text(json.dumps({"set": set_commit, "url": "https://x.example/s"}),
                                                       encoding="utf-8")
            return self.land("lib", f"pinned to {set_commit}")
        pin(self.pins[1])
        self.assertIn(f"its set.pin names {self.pins[1][:12]}, which the public Set on github does not hold",
                      self.refused())
        result = self.mirror().carry(["lib", "set"])  # the public Set goes first, so the pin is there
        self.assertEqual([r["state"] for r in result["projects"].values()], ["pushed", "pushed"], self.said)
        pin(git(self.home, "rev-parse", "main"))  # a commit of the Set itself
        self.assertIn("land a new set.pin", self.refused())
        pin("not a commit")
        self.refused()
        git(public, "remote", "remove", "github")
        self.assertIn("the public Set's repository has no remote github: add it there", self.refused())
        del self.values["workspace"]["public"]
        self.assertIn("no public Set is kept here: set [workspace.public]", self.refused())

    # -- the flag -------------------------------------------------------------------------------------------------
    def test_replace_history_is_refused_on_a_mirror_that_keeps_history_and_for_a_non_lander(self):
        args = cli.build_parser().parse_args(["mirror", "github", "lib", "--replace-history"])
        before = self.tip(self.mirrors["lib"])
        for mirror, ci, words in (({"github": {}}, {}, "github keeps its history"),
                                  ({"github": {"history": False}}, {"landers": ["somebody-else"]},
                                   "only somebody-else may land")):
            self.values["workspace"]["mirror"] = mirror
            self.values["modules"]["ci"].update(ci)
            workspace, said = self.workspace(), []
            with mock.patch.object(mirror_cli, "Workspace", lambda: workspace), \
                    mock.patch.object(mirror_cli, "_say", said.append):
                self.assertEqual(args.function(args), 2, said)
            self.assertIn(words, " ".join(said))
        self.assertEqual(self.tip(self.mirrors["lib"]), before)
        self.empty("lib")
        self.carried()  # an ordinary carry asks for no lander


if __name__ == "__main__":
    unittest.main()
