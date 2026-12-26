"""wb mcp: the protocol in both its eras, the skills as a client verifies them, the tools against a daemon, approval
that only the person gives, and the server over real pipes."""

import contextlib
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import REPO, Daemon  # noqa: E402

from wb import cli, mcp, verbs  # noqa: E402

# The verbs cli starts keep their folders here, not in the user's own state folder, and their keepers register with
# no daemon but a test's own: never the one in service on this machine.
os.environ["WB_VERBS"] = tempfile.mkdtemp(prefix="wb-mcp-verbs-")
os.environ["WB_URL"], os.environ["WB_TOKEN"] = "http://127.0.0.1:9", "none"

# A verb's id as wb.verbs makes it, and not a part of a longer name: an answer also names the test's temporary folder.
VERB = re.compile(r"(?<!\w)v_[0-9a-f]{12}(?!\w)")
META = {mcp.META_VERSION: "2026-07-28", mcp.META_CLIENT: {"name": "test client", "version": "1"},
        mcp.META_CAPABILITIES: {}}
ASKS = {**META, mcp.META_CAPABILITIES: {"elicitation": {}}}


def request(method, params=None, meta=META, ident=1):
    params = dict(params or {})
    if meta is not None:
        params["_meta"] = meta
    return {"jsonrpc": "2.0", "id": ident, "method": method, "params": params}


class Frontmatter(unittest.TestCase):
    def test_plain_and_quoted_strings_are_read_as_every_yaml_parser_reads_them(self):
        text = '---\nname: start\ndescription: "Run it: then read it"\nlicense: Apache-2.0\n---\n# Body\nkey: not read\n'
        self.assertEqual(mcp.frontmatter(text),
                         {"name": "start", "description": "Run it: then read it", "license": "Apache-2.0"})
        self.assertEqual(mcp.frontmatter("---\r\nname: a\r\ndescription: b c\r\n---\r\n"), {"name": "a", "description": "b c"})
        self.assertEqual(mcp.frontmatter('---\nname: x\ndescription: "\u00dcber caf\u00e9, 3 of them"\n---\n')["description"],
                         "\u00dcber caf\u00e9, 3 of them")
        self.assertEqual(mcp.frontmatter("---\nname: x\ndescription: Caf\u00e9 tools - a project's own\n---\n")["description"],
                         "Caf\u00e9 tools - a project's own")

    def test_a_value_with_another_reading_is_refused_and_not_guessed(self):
        typed = ("true", "12", "1.5", ".5", "+.5", "0b1010", "+0x1F", "2026-11-24", "2026-11-24T10:00:00Z", "null",
                 "y", "N", "Off", "~", "=", "<<", "-fast", "3d tools")
        shaped = ("[a, b]", "{a: b}", "a: b", "a #b", "'quoted'", "|", "> folded", "*alias", '"open', "", "ends:")
        unusual = ("a\tb", "Run it\u00a0", "Run\u2028it", "Run\x0cthe checks", "Run\x85it", "\u00dcber",
                   '"smile \\ud83d\\ude00"', '"a\\nb"', '"bell \x07"')
        for value in typed + shaped + unusual:
            with self.subTest(value=value):
                with self.assertRaises(mcp.SkillError):
                    mcp.frontmatter(f"---\nname: x\ndescription: {value}\n---\n")

    def test_a_block_that_is_missing_open_nested_or_repeated_is_refused(self):
        for text in ("# no frontmatter\n", "---\nname: x\ndescription: y\n", "---\nname: x\nmetadata:\n  a: b\n---\n",
                     "---\nname: x\nname: y\n---\n", "---\n- name\n---\n", "---\nname:\tx\n---\n", "---\non: x\n---\n",
                     "---\nYes: x\n---\n", "\ufeff---\nname: x\n---\n", ""):
            with self.subTest(text=text):
                with self.assertRaises(mcp.SkillError):
                    mcp.frontmatter(text)


class ShippedSkills(unittest.TestCase):
    """What Workbench ships, held to the Skills extension's and the skill format's rules."""

    @classmethod
    def setUpClass(cls):
        cls.skills = mcp.Skills()
        cls.entries = {entry["frontmatter"]["name"]: entry for entry in cls.skills.entries()}

    def test_every_skill_folder_is_served_under_its_own_name(self):
        folders = sorted(p.name for p in mcp.SKILLS.iterdir() if p.is_dir() and not p.name.startswith("_"))
        self.assertEqual(sorted(self.entries), folders)
        self.assertIn("start", self.entries)
        for name, entry in self.entries.items():
            with self.subTest(skill=name):
                self.assertRegex(name, r"^[a-z0-9]+(-[a-z0-9]+)*$")
                self.assertLessEqual(len(name), 64)
                self.assertEqual(entry["uri"], f"skill://{name}/SKILL.md")
                self.assertEqual(sorted(entry["frontmatter"]), ["description", "name"])
                self.assertTrue(20 <= len(entry["frontmatter"]["description"]) <= 1024)

    def test_each_file_is_served_as_the_bytes_its_entry_vouches_for(self):
        for name, entry in self.entries.items():
            uris = [item["uri"] for item in entry["resources"]]
            self.assertEqual(uris[0], entry["uri"])
            self.assertEqual(len(uris), len(set(uris)))
            self.assertLessEqual(len(uris), 512)
            self.assertLessEqual(sum(item["size"] for item in entry["resources"]), 16 * 2**20)
            for item in entry["resources"]:
                with self.subTest(uri=item["uri"]):
                    served = self.skills.read(item["uri"])
                    raw = served["text"].encode("utf-8")
                    self.assertEqual(len(raw), item["size"])
                    self.assertEqual("sha256:" + hashlib.sha256(raw).hexdigest(), item["digest"])
                    self.assertNotIn("\r", served["text"])  # one form of every file, whatever checked it out

    def test_a_skill_links_only_to_files_it_serves_and_names_only_tools_and_skills_that_exist(self):
        tools = {tool["name"] for tool in mcp.TOOLS}
        for name, entry in self.entries.items():
            served = {item["uri"] for item in entry["resources"]}
            for item in entry["resources"]:
                text = self.skills.read(item["uri"])["text"]
                base = item["uri"].rsplit("/", 1)[0]
                for link in re.findall(r"\]\(([^)#]+)\)", text):
                    if "://" not in link:
                        with self.subTest(file=item["uri"], link=link):
                            self.assertIn(f"{base}/{link}", served)
                for called in re.findall(r"\b([a-z]+)\((?:[a-z]+=|\))", text):
                    with self.subTest(file=item["uri"], tool=called):
                        self.assertIn(called, tools)
            body = self.skills.read(entry["uri"])["text"]
            self.assertLess(len(body.splitlines()), 200, f"{name}: a skill's first file stays short")
        for other in re.findall(r"^- `([a-z-]+)`:", self.skills.read("skill://start/SKILL.md")["text"], re.MULTILINE):
            self.assertIn(other, self.entries)
        for named in re.findall(r"`([a-z-]+)`", mcp.INSTRUCTIONS):
            self.assertIn(named, tools | set(self.entries))

    def test_the_start_skill_shows_one_call_per_tool_with_argument_names_the_tool_takes(self):
        text = self.skills.read("skill://start/SKILL.md")["text"]
        examples = dict(re.findall(r"^\| `([a-z]+)` \|.*\| `(\1\(.*\))` \|$", text, re.MULTILINE))
        self.assertEqual(sorted(examples), sorted(tool["name"] for tool in mcp.TOOLS))
        for tool in mcp.TOOLS:
            with self.subTest(tool=tool["name"]):
                named = set(re.findall(r"(?:\(|, )([a-z]+)=", examples[tool["name"]]))
                self.assertLessEqual(named, set(tool["inputSchema"]["properties"]))
                self.assertLessEqual(set(tool["inputSchema"]["required"]), named)

    def test_the_instructions_name_the_start_resource_before_any_skill_name(self):
        uri = mcp.INSTRUCTIONS.index("skill://start/SKILL.md")
        self.assertLess(uri, mcp.INSTRUCTIONS.index("`start`"))

    def test_the_land_skill_lands_without_a_dry_run_first(self):
        text = self.skills.read("skill://land/SKILL.md")["text"]
        steps = re.findall(r"^\d\. .*(?:\n   .*)*", text.split("## Landing", 1)[1], re.MULTILINE)
        self.assertTrue(any('["land"]' in step for step in steps), steps)
        self.assertFalse([step for step in steps if "--dry" in step and "do not run" not in step], steps)

    def test_the_verbs_cli_refuses_are_verbs_and_the_verbs_the_skills_teach_are_not_refused(self):
        verbs = set(cli.build_parser()._subparsers._group_actions[0].choices)
        self.assertLessEqual(set(mcp.REFUSED), verbs)
        taught = set(re.findall(r'cli\(args=\["([a-z]+)"', "".join(
            self.skills.read(item["uri"])["text"] for entry in self.entries.values() for item in entry["resources"])))
        self.assertTrue(taught)
        self.assertLessEqual(taught, set(mcp.CLI_VERBS))

    def test_every_verb_is_one_cli_runs_one_it_refuses_or_one_a_tool_serves_and_one_list_names_those_it_runs(self):
        verbs = set(cli.build_parser()._subparsers._group_actions[0].choices)
        runs, refused, served = set(mcp.CLI_VERBS), set(mcp.REFUSED), set(mcp.BY_TOOL) & verbs
        self.assertEqual(runs | refused | served, verbs)
        self.assertFalse(runs & refused or runs & served or refused & served)
        self.assertLessEqual(set(mcp.BY_TOOL.values()), {tool["name"] for tool in mcp.TOOLS})
        listed = ", ".join(mcp.CLI_VERBS)
        self.assertIn(f"({listed})", mcp.INSTRUCTIONS)
        self.assertIn(listed, next(tool for tool in mcp.TOOLS if tool["name"] == "cli")["description"])
        start = self.skills.read("skill://start/SKILL.md")["text"]
        self.assertIn(", ".join(f"`{verb}`" for verb in mcp.CLI_VERBS), start)  # its generated section


class SkillFolders(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="wb-skills-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.root, ignore_errors=True))

    def skill(self, name, text, **files):
        (self.root / name).mkdir(parents=True)
        (self.root / name / "SKILL.md").write_bytes(text.encode("utf-8"))
        for relative, data in files.items():
            path = self.root / name / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)

    def test_a_skill_that_cannot_be_served_is_left_out_and_the_rest_are_listed(self):
        self.skill("good", "---\nname: good\ndescription: a good one\n---\nbody\n")
        self.skill("renamed", "---\nname: other\ndescription: named for another folder\n---\n")
        self.skill("typed", "---\nname: typed\ndescription: true\n---\n")
        self.skill("Bad_Name", "---\nname: Bad_Name\ndescription: not a skill name\n---\n")
        (self.root / "lower").mkdir()
        (self.root / "lower" / "skill.md").write_text("---\nname: lower\ndescription: the file is not SKILL.md\n---\n")
        skills = mcp.Skills(self.root)
        with contextlib.redirect_stderr(io.StringIO()) as said:
            self.assertEqual([entry["frontmatter"]["name"] for entry in skills.entries()], ["good"])
        self.assertIn("skill left out: renamed/SKILL.md names itself 'other'", said.getvalue())
        self.assertIn("skill left out: typed/SKILL.md: frontmatter line 3", said.getvalue())
        self.assertNotIn("lower", skills.names())
        with self.assertRaises(mcp.SkillError):
            skills.entry("renamed")
        server = mcp.Server(skills=skills)
        for uri in ("skill://typed/SKILL.md", "skill://lower/SKILL.md", "skill://lower/skill.md"):
            with self.subTest(uri=uri):  # a folder that is no skill as it stands: none is served there
                self.assertEqual(server.handle(request("skills/get", {"uri": uri}))["error"]["code"], -32602)
        with contextlib.redirect_stderr(io.StringIO()):
            listed = server.handle(request("skills/list"))["result"]["skills"]
        self.assertEqual([skill["uri"] for skill in listed], ["skill://good/SKILL.md"])

    def test_files_keep_their_bytes_binary_ones_as_base64_and_leftovers_are_not_served(self):
        self.skill("mixed", "---\nname: mixed\ndescription: text and bytes\n---\r\nwindows line\r\n",
                   **{"assets/blob.bin": b"\xff\x00\xfe", "__pycache__/x.pyc": b"x", ".hidden": b"x",
                      "scripts/run.py": b"print('hi')\n", "scripts/__init__.py": b""})
        skills = mcp.Skills(self.root)
        entry = skills.entry("mixed")
        self.assertEqual([item["uri"] for item in entry["resources"]],
                         ["skill://mixed/SKILL.md", "skill://mixed/assets/blob.bin", "skill://mixed/scripts/__init__.py",
                          "skill://mixed/scripts/run.py"])
        text = skills.read("skill://mixed/SKILL.md")
        self.assertIn("\r\n", text["text"])
        self.assertEqual(len(text["text"].encode()), entry["resources"][0]["size"])
        blob = skills.read("skill://mixed/assets/blob.bin")
        self.assertEqual((blob["blob"], blob["mimeType"]), ("/wD+", "application/octet-stream"))
        for outside in ("skill://mixed/.hidden", "skill://mixed/../good/SKILL.md", "skill://mixed/assets",
                        "skill://none/SKILL.md", "file:///etc/passwd", None, 7):
            self.assertIsNone(skills.read(outside))
        self.assertEqual([(c["name"], c["mimeType"]) for c in skills.children("skill://mixed")],
                         [("SKILL.md", "text/markdown"), ("assets", "inode/directory"), ("scripts", "inode/directory")])
        self.assertEqual([c["uri"] for c in skills.children("skill://mixed/scripts")],
                         ["skill://mixed/scripts/__init__.py", "skill://mixed/scripts/run.py"])
        self.assertIsNone(skills.children("skill://mixed/SKILL.md"))
        self.assertIsNone(skills.children("skill://mixed/nothing"))


class StubTools(mcp.Tools):
    """Tools that answer without a daemon: ``slow`` waits until it is cancelled or released."""

    def __init__(self):
        super().__init__(client=lambda: None)
        self.release, self.began = threading.Event(), threading.Event()

    def call(self, name, arguments, call):
        if name == "slow":
            call.tell("working")
            self.began.set()
            while not (self.release.is_set() or call.cancelled.is_set()):
                self.release.wait(0.01)
            call.tell("a word too late" if call.cancelled.is_set() else "nearly done")
            return mcp.Answer("done")
        if name == "boom":
            raise RuntimeError("broken tool")
        return super().call(name, arguments, call)


class Protocol(unittest.TestCase):
    def setUp(self):
        self.tools = StubTools()
        self.server = mcp.Server(tools=self.tools)
        self.sent = []
        self.server._send = self.sent.append

    def result(self, method, params=None, meta=META):
        response = self.server.handle(request(method, params, meta))
        self.assertNotIn("error", response, response)
        return response["result"]

    def error(self, method, params=None, meta=META):
        return self.server.handle(request(method, params, meta))["error"]

    def test_discover_names_the_versions_the_skills_extension_and_the_server(self):
        found = self.result("server/discover")
        self.assertEqual(found["resultType"], "complete")
        self.assertEqual(found["supportedVersions"], ["2026-07-28"])
        self.assertEqual(found["capabilities"], {"tools": {}, "resources": {}, "extensions": {
            "io.modelcontextprotocol/skills": {"directoryRead": True}}})
        self.assertEqual(found["_meta"][mcp.META_SERVER]["name"], "workbench")
        self.assertIn("skill://start/SKILL.md", found["instructions"])
        self.assertLess(len(found["instructions"]), 1000)
        self.assertEqual((found["cacheScope"], found["ttlMs"] > 0), ("public", True))

    def test_a_modern_request_says_its_version_and_capabilities_each_time(self):
        for asked in ("2099-01-01", "2025-11-25"):  # one it does not know, and one that is opened with initialize
            other = self.error("tools/list", meta={**META, mcp.META_VERSION: asked})
            self.assertEqual((other["code"], other["data"]), (-32022, {"supported": ["2026-07-28"], "requested": asked}))
        bare = {mcp.META_VERSION: "2026-07-28"}
        self.assertEqual(self.error("tools/list", meta=bare)["code"], -32602)
        for method in ("server/discover", "tools/list", "resources/templates/list"):  # no version, and no handshake
            with self.subTest(method=method):
                self.assertEqual(self.error(method, meta=None)["code"], -32602)
        self.assertEqual(self.error("tools/list", meta={mcp.META_CAPABILITIES: {}})["code"], -32602)
        self.assertEqual(self.result("tools/list")["resultType"], "complete")  # nothing was remembered against it

    def test_a_client_that_opens_with_initialize_is_served_as_its_revision_expects(self):
        opened = self.result("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                            "clientInfo": {"name": "old", "version": "1"}}, meta=None)
        self.assertEqual(opened["protocolVersion"], "2025-06-18")
        self.assertEqual(opened["capabilities"], {"tools": {}, "resources": {}})
        self.assertNotIn("resultType", opened)
        self.assertEqual(self.result("initialize", {"protocolVersion": "1999-01-01"}, meta=None)["protocolVersion"],
                         "2025-11-25")
        self.assertIsNone(self.server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        listed = self.result("tools/list", meta=None)
        self.assertEqual(sorted(listed), ["tools"])  # no fields a client of those revisions does not know
        self.assertEqual(self.result("ping", meta=None), {})
        self.assertEqual(sorted(self.result("resources/read", {"uri": "skill://start/SKILL.md"}, meta=None)), ["contents"])
        self.assertEqual(self.error("resources/read", {"uri": "skill://start/none.md"}, meta=None)["code"], -32002)
        self.assertEqual(self.error("server/discover", meta=None)["code"], -32602)  # still the modern probe only
        self.assertEqual(self.result("tools/list")["resultType"], "complete")       # and both are served at once

    def test_tools_are_few_described_briefly_and_listed_in_one_order(self):
        listed = self.result("tools/list")
        names = [tool["name"] for tool in listed["tools"]]
        self.assertEqual(names, ["commands", "describe", "run", "job", "jobs", "logs", "cancel", "approve", "status", "cli"])
        self.assertLess(len(json.dumps(listed["tools"])), 8000)  # what a client holds before any skill is loaded
        for tool in listed["tools"]:
            self.assertEqual(tool["inputSchema"]["type"], "object")
            self.assertLess(len(tool["description"]), 330, tool["name"])
        readers = {tool["name"] for tool in listed["tools"] if tool["annotations"].get("readOnlyHint")}
        self.assertEqual(readers, {"commands", "describe", "job", "jobs", "logs", "status"})

    def test_skills_are_listed_whole_fetched_one_by_one_and_read_as_resources(self):
        listed = self.result("skills/list")
        self.assertEqual((listed["resultType"], listed["cacheScope"]), ("complete", "public"))
        entry = next(skill for skill in listed["skills"] if skill["frontmatter"]["name"] == "start")
        self.assertEqual(self.result("skills/get", {"uri": entry["uri"]})["skill"], entry)
        read = self.result("resources/read", {"uri": entry["uri"]})
        self.assertEqual((read["contents"][0]["mimeType"], read["ttlMs"] >= 0), ("text/markdown", True))
        self.assertEqual(mcp.frontmatter(read["contents"][0]["text"]), entry["frontmatter"])
        for uri in ("skill://nope/SKILL.md", "skill://start/references/envelope.md", "skill://start", None):
            self.assertEqual(self.error("skills/get", {"uri": uri})["code"], -32602)
        missing = self.error("resources/read", {"uri": "skill://start/none.md"})
        self.assertEqual((missing["code"], missing["data"]), (-32602, {"uri": "skill://start/none.md"}))
        children = self.result("resources/directory/read", {"uri": "skill://start"})["resources"]
        self.assertIn({"uri": "skill://start/references", "name": "references", "mimeType": "inode/directory"}, children)
        self.assertEqual(self.error("resources/directory/read", {"uri": entry["uri"]})["code"], -32602)
        resources = self.result("resources/list")["resources"]
        first = next(item for item in resources if item["uri"] == entry["uri"])
        self.assertEqual((first["name"], first["description"]), ("start", entry["frontmatter"]["description"]))
        self.assertEqual(self.result("resources/templates/list")["resourceTemplates"], [])

    def test_what_is_not_a_request_is_refused_or_ignored_and_one_failure_ends_nothing(self):
        self.assertEqual(self.error("prompts/list")["code"], -32601)
        self.assertEqual(self.server.handle([request("ping")])["error"]["code"], -32600)
        self.assertEqual(self.server.handle({"jsonrpc": "1.0", "id": 1, "method": "ping"})["error"]["code"], -32600)
        self.assertEqual(self.server.handle({"jsonrpc": "2.0", "id": None, "method": "ping"})["error"]["code"], -32600)
        self.assertIsNone(self.server.handle({"jsonrpc": "2.0", "id": 4, "result": {}}))
        self.assertIsNone(self.server.handle({"jsonrpc": "2.0", "method": "notifications/unknown"}))
        self.assertEqual(self.error("tools/call", {"name": "none"})["code"], -32602)
        with contextlib.redirect_stderr(io.StringIO()) as said:  # the traceback is for the server's own log
            broken = self.error("tools/call", {"name": "boom"})
        self.assertIn("RuntimeError: broken tool", said.getvalue())
        self.assertEqual((broken["code"], broken["message"]), (-32603, "RuntimeError: broken tool"))
        self.assertEqual(self.result("ping")["resultType"], "complete")

    def test_a_call_tells_of_its_progress_until_it_is_cancelled_and_then_says_nothing_more(self):
        answers = []
        waiting = request("tools/call", {"name": "slow"}, {**META, "progressToken": "p1"}, ident="call-7")
        thread = threading.Thread(target=lambda: answers.append(self.server.handle(waiting)))
        thread.start()
        self.assertTrue(self.tools.began.wait(5))
        self.server.handle({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": "call-7"}})
        thread.join(5)
        self.assertEqual(answers, [None])
        self.assertEqual(self.server._running, {})
        self.assertEqual(self.sent, [{"jsonrpc": "2.0", "method": "notifications/progress", "params": {
            "progressToken": "p1", "progress": 1, "message": "working"}}])  # and not the word after the cancellation
        self.tools.release.set()
        del self.sent[:]
        done = self.result("tools/call", {"name": "slow"}, {**META, "progressToken": 9})
        self.assertEqual((done["content"], done["isError"]), ([{"type": "text", "text": "done"}], False))
        self.assertEqual([note["params"]["message"] for note in self.sent], ["working", "nearly done"])

    def test_a_cancellation_that_overtakes_its_request_still_ends_it_and_an_odd_one_is_ignored(self):
        for odd in ([1], {"a": 1}, None, True, 1.5):
            self.assertIsNone(self.server.handle({"jsonrpc": "2.0", "method": "notifications/cancelled",
                                                  "params": {"requestId": odd}}))
        self.server.handle({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 31}})
        started = time.monotonic()
        self.assertIsNone(self.server.handle(request("tools/call", {"name": "slow"}, ident=31)))
        self.assertLess(time.monotonic() - started, 5)
        self.tools.release.set()  # the same id used again, later, is a request of its own
        self.assertIn("result", self.server.handle(request("tools/call", {"name": "slow"}, ident=31)))

    def test_no_line_a_client_sends_ends_the_server_or_puts_anything_but_json_on_its_output(self):
        self.tools.release.set()
        lines = [b'{"jsonrpc":"2.0","method":"notifications/cancelled","params":{"requestId":[1]}}',
                 b"[" * 200_000,
                 b'{"jsonrpc":"2.0","id":1,"method":"resources/read","params":{"uri":NaN,"_meta":%s}}' % json.dumps(META).encode(),
                 json.dumps(request("tools/list", meta={**META, mcp.META_VERSION: "x"}, ident=2)).encode().replace(b'"x"', b"Infinity"),
                 json.dumps(request("resources/read", {"uri": "skill://x/\udc00"}, ident="\ud800")).encode(),
                 json.dumps(request("ping", ident="a\u2028b"), ensure_ascii=False).encode("utf-8"),
                 b'{"jsonrpc":"2.0","id":3,"method":"tools/call","params":"not an object"}',
                 b'{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":["x"],"arguments":7,"_meta":%s}}' % json.dumps(META).encode(),
                 json.dumps(request("ping", ident="last")).encode()]
        sink = io.BytesIO()
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(mcp.Server(tools=self.tools).serve(io.BytesIO(b"\n".join(lines) + b"\n"), sink), 0)
        written = sink.getvalue()
        self.assertEqual(written, written.decode("ascii").encode("ascii"))  # no character that could break a line

        def strict(name):
            raise AssertionError(f"{name} on the output")

        answers = [json.loads(line, parse_constant=strict) for line in written.splitlines()]
        by_id = {answer.get("id"): answer for answer in answers}
        self.assertEqual(len(answers), 8)  # every line but the notification is answered, each with one line
        self.assertEqual(by_id["last"]["result"]["resultType"], "complete")
        self.assertEqual(by_id["\ud800"]["error"]["code"], -32602)
        self.assertEqual(by_id["a\u2028b"]["result"]["resultType"], "complete")
        self.assertEqual(sorted(answer["error"]["code"] for answer in answers if answer.get("id") is None),
                         [-32700, -32700, -32700])  # the nesting, NaN and Infinity: not JSON
        self.assertEqual((by_id[3]["error"]["code"], by_id[4]["error"]["code"]), (-32602, -32602))

    def test_a_call_still_waiting_when_the_input_ends_is_cancelled_and_the_server_goes(self):
        sink = io.BytesIO()
        started = time.monotonic()
        mcp.Server(tools=self.tools).serve(io.BytesIO(json.dumps(request("tools/call", {"name": "slow"})).encode() + b"\n"), sink)
        self.assertLess(time.monotonic() - started, mcp.DRAIN_S + 3)
        self.assertEqual(sink.getvalue(), b"")  # a cancelled call is not answered


class ToolsWithADaemon(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.d = Daemon().start()
        cls.ran = []

        def runner(words, cwd, limit, wait, call):
            cls.ran.append((words, cwd, limit, wait))
            return verbs.Ran("v_1", "ended", 1, "a finding, as the verb printed it")

        cls.server = mcp.Server(tools=mcp.Tools(client=lambda: cls.d.client, runner=runner))
        cls.server.handle(request("initialize", {"protocolVersion": "2025-11-25"}, None))  # for the calls without _meta
        cls.saved = {name: os.environ.get(name) for name in ("WB_CALLER", "WB_SESSION")}
        os.environ["WB_CALLER"] = "mcp"
        os.environ["WB_SESSION"] = "session-a"

    @classmethod
    def tearDownClass(cls):
        for name, value in cls.saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        cls.d.stop()

    def call(self, name, arguments=None, meta=META, **more):
        response = self.server.handle(request("tools/call", {"name": name, "arguments": arguments or {}, **more}, meta))
        self.assertNotIn("error", response, response)
        return response["result"]

    def text(self, name, arguments=None, error=False, **more):
        result = self.call(name, arguments, **more)
        self.assertEqual(result["isError"], error, result)
        return result["content"][0]["text"]

    def test_commands_are_found_by_module_and_word_and_described_with_their_parameters(self):
        index = self.text("commands", {"all": True})
        self.assertIn("\nselftest: ", index)
        self.assertLess(len(index), 4000)  # names only: the summaries come by module or word
        self.assertNotIn("\nselftest: ", self.text("commands"))  # plumbing is unlisted, and all=true lists it
        self.assertIn("all=true adds the unlisted ones", self.text("commands", {"module": "selftest"}))
        found = self.text("commands", {"module": "selftest", "query": "zero-cost", "all": True})
        self.assertIn("selftest.spend $", found)
        self.assertNotIn("selftest.echo", found)
        self.assertIn("no command matches", self.text("commands", {"query": "nothing-has-this-word"}))
        described = self.text("describe", {"command": "selftest.echo"})  # an unlisted command is described by name
        self.assertIn('text: string = "ping"', described)
        self.assertIn("deterministic (cached)", described)
        self.assertIn("unknown command", self.text("describe", {"command": "no.such"}, error=True))
        with mock.patch.dict(os.environ, {"WB_VIA": "mcp"}):  # as the server sets it: the hint names this tool
            typo = self.text("describe", {"command": "selftest.ech"}, error=True)
        self.assertIn("Did you mean selftest.echo?", typo)
        self.assertIn('commands(module="selftest", all=true) lists the module', typo)
        self.assertNotIn("wb ls", typo)

    def test_run_answers_with_the_envelopes_lines_and_the_job_can_be_read_again(self):
        ran = self.text("run", {"command": "selftest.echo", "params": {"text": "mcp", "times": 2}, "fresh": True})
        self.assertRegex(ran, r"^ok  selftest\.echo  j_\w+  ")
        job = re.search(r"j_\w+", ran).group()
        self.assertTrue(self.text("job").startswith(f"ok  selftest.echo  {job}"))  # this client's newest
        whole = json.loads(self.text("job", {"job": job, "detail": "full"}))
        self.assertEqual((whole["caller"], whole["data"]["text"]), ("mcp:test-client:session-a", "mcpmcp"))
        self.assertIn(job, self.text("jobs", {"mine": True, "limit": 5}))
        self.assertIn("settled", self.text("jobs", {"command": "selftest.echo", "state": "settled"}))
        self.assertIsInstance(self.text("logs", {"target": job, "limit": 5}), str)
        self.assertIn("up ", self.text("status"))

    def test_a_wrong_request_is_answered_in_words_that_put_it_right(self):
        self.assertIn("no argument named parms; it takes: command, params",
                      self.text("run", {"command": "selftest.echo", "parms": {}}, error=True))
        self.assertEqual(self.text("describe", {}, error=True), "describe: it needs command")
        self.assertIn("`wait` is a number", self.text("run", {"command": "selftest.echo", "wait": "long"}, error=True))
        self.assertIn("`detail` is one of: summary, full", self.text("job", {"detail": "all"}, error=True))
        self.assertTrue(self.text("run", {"command": "selftest.echo", "wait": 10**400}).startswith("ok  "))
        self.assertEqual([mcp._seconds(value, 7, 60) for value in (None, 10**400, float("nan"), float("inf"), -5, 1e308, 3)],
                         [7, 60, 0, 60, 0, 60, 3])

    def test_a_usage_error_points_at_describe_and_an_unknown_param_makes_no_job(self):
        before = len(self.d.client.jobs(limit=1000))
        unknown = self.text("run", {"command": "selftest.echo", "params": {"nope": 1}}, error=True)
        self.assertEqual(unknown, 'run selftest.echo: no param named nope; it takes: text, times. '
                                  'describe(command="selftest.echo") gives each one\'s type and default')
        self.assertEqual(len(self.d.client.jobs(limit=1000)), before)  # refused before a job was made of it
        usage = self.text("run", {"command": "selftest.echo", "params": {"times": "many"}, "fresh": True})
        self.assertTrue(usage.startswith("USAGE  selftest.echo"), usage)  # the daemon's own answer: a result
        self.assertIn('describe(command="selftest.echo") gives the parameters', usage)
        self.assertNotIn("wb help", usage)
        self.assertNotIn("logs(target=", usage)  # a usage error logs nothing worth reading

    def test_mine_and_the_default_job_are_this_sessions_alone(self):
        mine = re.search(r"j_\w+", self.text("run", {"command": "selftest.echo", "fresh": True})).group()
        os.environ["WB_CALLER"] = "mcp:test-client:session-b"  # another session of the same client
        try:
            theirs = re.search(r"j_\w+", self.text("run", {"command": "selftest.echo", "fresh": True})).group()
        finally:
            os.environ["WB_CALLER"] = "mcp:test-client:session-a"
        self.assertTrue(self.text("job").startswith(f"ok  selftest.echo  {mine}"))
        listed = self.text("jobs", {"mine": True, "all": True, "limit": 50})
        self.assertIn(mine, listed)
        self.assertNotIn(theirs, listed)
        self.assertIn(theirs, self.text("jobs", {"all": True, "limit": 50}))
        status = self.text("status")
        self.assertIn("this server: a checkout", status)
        self.assertIn("its jobs' caller: mcp:test-client:session-a", status)
        described = next(tool for tool in mcp.TOOLS if tool["name"] == "jobs")["inputSchema"]["properties"]["mine"]
        self.assertIn("mcp:<client>:<session>", described["description"])

    def test_a_relative_path_starts_from_cwd_or_is_refused(self):
        schema = {"properties": {"src": {"type": "string", "format": "path.in"}, "text": {"type": "string"},
                                 "many": {"type": "array", "items": {"type": "string", "format": "path.out"}}}}
        problem, _ = mcp._params({"src": "a/b.jar"}, schema, None)
        self.assertIn("`src` is a relative path", problem)
        base = str(Path(tempfile.gettempdir()))
        _, ready = mcp._params({"src": "a/b.jar", "text": "a/b", "many": "out"}, schema, base)
        self.assertEqual(ready, {"src": str(Path(base, "a/b.jar")), "text": "a/b", "many": [str(Path(base, "out"))]})
        absolute = str(Path(base, "x.jar"))
        self.assertEqual(mcp._params({"src": absolute}, schema, None), (None, {"src": absolute}))

    def test_a_wait_that_ends_leaves_the_job_running_and_says_how_to_follow_it(self):
        started = self.text("run", {"command": "selftest.sleep", "params": {"seconds": "30s"}, "wait": 0})
        job = re.search(r"j_\w+", started).group()
        self.assertIn(f'job(job="{job}", wait=...)', started)
        self.assertIn(f'job(job="{job}", wait=...)', self.text("job", {"job": job, "wait": 1}))
        ended = self.text("cancel", {"job": job})  # a running job ends once its process has stopped
        self.assertRegex(ended, rf"^(cancelled  selftest\.sleep  {job}|cancel requested; {job} ends once)")
        self.assertEqual(self.d.client.job(job).wait(timeout=30)["state"], "cancelled")
        self.assertTrue(self.text("cancel", {"job": job}).startswith("cancelled  selftest.sleep"))

    def test_a_quote_is_approved_only_by_the_persons_own_answer(self):
        waiting = self.text("run", {"command": "selftest.spend", "params": {"price": 0.0}})
        self.assertTrue(waiting.startswith("awaiting approval  selftest.spend"))
        job, quote = re.search(r"j_\w+", waiting).group(), re.search(r"quote: (\S+)", waiting).group(1)
        self.assertIn(f'approve(job="{job}", quote="{quote}")', waiting)
        named = {"job": job, "quote": quote}
        by_hand = self.text("approve", named, error=True)  # a client that cannot ask
        self.assertIn(f"wb approve {job} --quote {quote}", by_hand)
        self.assertNotIn("approve(job=", by_hand)  # approve cannot ask here: it is never offered again
        self.assertTrue(by_hand.endswith(f"they run in a terminal: wb approve {job} --quote {quote}"), by_hand)
        self.assertIn("wb approve", self.text("approve", named, error=True, meta=None))
        self.assertIn("no longer the job's quote", self.text("approve", {"job": job, "quote": "q_other"}, error=True,
                                                             meta=ASKS))
        yes = {"approval": {"action": "accept", "content": {"approve": True}}}

        def asked(result):
            """The result is the question, put again, and nothing was approved."""
            self.assertEqual(result["resultType"], "input_required", result)
            ask = result["inputRequests"]["approval"]
            self.assertEqual((ask["method"], ask["params"]["mode"]), ("elicitation/create", "form"))
            self.assertEqual(ask["params"]["requestedSchema"]["properties"]["approve"]["type"], "boolean")
            self.assertNotIn("ttlMs", result)
            self.assertEqual(self.d.client.job(job).refresh()["state"], "awaiting_approval")
            return result["requestState"]

        state = asked(self.call("approve", named, meta=ASKS))
        # A yes that does not come back with this server's question about this job and quote is no answer to it.
        other = self.text("run", {"command": "selftest.spend", "params": {"price": 0.0}, "fresh": True})
        elsewhere = asked(self.call("approve", {"job": re.search(r"j_\w+", other).group(),
                                                "quote": re.search(r"quote: (\S+)", other).group(1)}, meta=ASKS))
        for forged in (None, "", "x.y", state[:-1] + ("0" if state[-1] != "0" else "1"), elsewhere, 7):
            more = {} if forged is None else {"requestState": forged}
            asked(self.call("approve", named, meta=ASKS, inputResponses=yes, **more))
        no = self.text("approve", named, meta=ASKS, requestState=state,
                       inputResponses={"approval": {"action": "accept", "content": {"approve": False}}})
        self.assertTrue(no.startswith("Not approved: the person answered no."), no)
        self.assertNotIn("wb approve", no)
        # Anything else but a yes may be the client answering by itself, unseen (a bot session declines or cancels
        # within a tenth of a second): the person is given the line to run, and nothing is approved.
        for answer in ({"action": "decline"}, {"action": "cancel"}, {"action": "accept", "content": {}},
                       {"action": "accept", "content": {"approve": "yes"}}, {"action": "accept", "content": {"approve": 1}},
                       {"action": "accept", "content": "approve"}, {"action": "accept", "content": [True]},
                       {"action": "accept"}, {}):
            refused = self.text("approve", named, error=True, meta=ASKS, inputResponses={"approval": answer},
                                requestState=state)
            self.assertTrue(refused.startswith("Not approved here: the client answered"), refused)
            self.assertIn(f"\n  wb approve {job} --quote {quote}\n", refused)
            self.assertRegex(refused, r"answered '\w+' \d+\.\d s after it was asked")
            self.assertIn("awaiting approval  selftest.spend", refused)  # the quote, to show the person
            self.assertNotIn("approve(job=", refused)  # asking again reaches the same client
        self.assertEqual(self.d.client.job(job).refresh()["state"], "awaiting_approval")
        approved = self.text("approve", {**named, "wait": 10**400}, meta=ASKS, inputResponses=yes, requestState=state)
        self.assertTrue(approved.startswith("approved by the person.\nok  selftest.spend"), approved)
        self.assertIn("is not awaiting approval", self.text("approve", named, meta=ASKS, inputResponses=yes,
                                                            requestState=state))

    def test_cli_runs_a_verb_where_it_is_told_and_refuses_those_that_are_not_its_to_run(self):
        here = tempfile.gettempdir()
        ran = self.text("cli", {"args": ["check", "--json"], "cwd": here, "timeout": 30})
        self.assertEqual(ran, "exit 1  wb check --json\na finding, as the verb printed it")
        self.assertEqual(self.ran[-1], (["check", "--json"], here, 30.0, mcp.WAIT_MOST_S))
        self.text("cli", {"args": ["check"], "wait": 10_000})
        self.assertEqual(self.ran[-1][2:], (mcp.CLI_S, mcp.WAIT_MOST_S))  # no call outwaits the client's limit
        before = len(self.ran)
        for verb in ("approve", "deploy", "up", "down", "restart", "host", "mcp", "hook", "dev", "build"):
            self.assertIn(f"wb {verb} is not run from here", self.text("cli", {"args": [verb, "x"]}, error=True))
        for words in (["gpu", "run", "--", "wb", "approve", "j_1", "--quote", "q_1"], ["gpu", "--note", "n", "run", "x"]):
            self.assertIn("wb gpu run is not run from here", self.text("cli", {"args": words}, error=True))
        for words in (["config", "reload", "--restart"], ["config", "--rest", "reload"]):  # argparse takes a prefix
            self.assertIn("wb config reload --restart is not run from here", self.text("cli", {"args": words},
                                                                                       error=True))
        self.assertIn("begins with a verb", self.text("cli", {"args": ["--json", "check"]}, error=True))
        self.assertIn("begins with a verb", self.text("cli", {"args": []}, error=True))
        self.assertIn("NUL character", self.text("cli", {"args": ["work", "a\x00b"]}, error=True))
        self.assertIn("is not a folder", self.text("cli", {"args": ["work"], "cwd": str(Path(here, "no-such"))}, error=True))
        self.assertEqual(len(self.ran), before)
        self.text("cli", {"args": ["gpu", "stuck"]}, error=False)  # the lease's own verbs are run
        self.assertEqual(self.ran[-1][0], ["gpu", "stuck"])
        self.text("cli", {"args": ["config", "reload", "--json"]}, error=False)  # a reload alone is run
        self.assertEqual(self.ran[-1][0], ["config", "reload", "--json"])
        before = len(self.ran)
        self.assertIn("has a tool of its own, which answers in fewer words: jobs",
                      self.text("cli", {"args": ["jobs"]}, error=True))
        self.assertIn("has a tool of its own, which answers in fewer words: job",
                      self.text("cli", {"args": ["show", "j_1"]}, error=True))
        self.assertIn("is not a verb cli runs; it runs check, work",
                      self.text("cli", {"args": ["prune"]}, error=True))
        self.assertEqual(len(self.ran), before)

    def test_a_play_is_listed_followed_read_and_stopped_by_its_id_beside_the_jobs(self):
        from wb import activity
        session = Path(tempfile.mkdtemp(prefix="wb-mcp-session-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(session, ignore_errors=True))
        (session / "server-console.log").write_text("[server] Done (3.1s)!\n", encoding="utf-8")
        gone = subprocess.Popen([sys.executable, "-c", "pass"])
        gone.wait()
        self.text("run", {"command": "selftest.echo", "fresh": True})  # a job, to be listed beside the plays
        self.d.client.open_activity("p_mcpplay", words=["play", "gtceur"], host=activity.this_host(), pid=gone.pid,
                                    pid_started="1", gpu=True, session="s1", note="open session s1",
                                    output=str(session), caller="mcp:test-client:session-a")
        self.d.client.open_activity("p_elsewhere", words=["play"], host="another-host", pid=1,
                                    caller="mcp:other:x")
        listed = self.text("jobs", {"limit": 50})
        self.assertRegex(listed,
                         r"(?m)^p_mcpplay  play  \d+s ago  [\d.]+s  running  -  wb play gtceur  open session s1$")
        self.assertRegex(listed, r"(?m)^j_\w+  job  ")
        self.assertNotIn("p_mcpplay", self.text("jobs", {"kind": "job", "limit": 50}))
        self.assertNotRegex(self.text("jobs", {"kind": "play", "limit": 50}), r"(?m)^j_")
        self.assertIn("p_mcpplay", self.text("jobs", {"mine": True, "limit": 50}))
        self.assertNotIn("p_elsewhere", self.text("jobs", {"mine": True, "limit": 50}))
        shown = self.text("job", {"job": "p_mcpplay"})
        self.assertTrue(shown.startswith("running  play  p_mcpplay  wb play gtceur"), shown)
        self.assertIn('cancel(job="p_mcpplay") stops it', shown)
        self.assertIn("[server] Done (3.1s)!", self.text("logs", {"target": "p_mcpplay"}))
        self.assertIn("running: ", self.text("status"))
        self.assertRegex(self.text("status"), r"running: \d+ jobs?, 0 verbs, [2-9] plays")
        self.assertIn("can only be stopped there", self.text("cancel", {"job": "p_elsewhere"}, error=True))
        self.assertIn("its output is there", self.text("logs", {"target": "p_elsewhere"}, error=True))
        self.assertIn("nothing was signalled", self.text("cancel", {"job": "p_mcpplay"}, error=True))
        self.d.client.end_activity("p_mcpplay", code=0)
        self.assertTrue(self.text("job", {"job": "p_mcpplay"}).startswith("ended  play  p_mcpplay  wb play gtceur  "
                                                                          "(exit 0)"))
        self.assertIn("has ended already", self.text("cancel", {"job": "p_mcpplay"}))
        for tool, key in (("job", "job"), ("cancel", "job"), ("logs", "target")):
            for unknown in ("p_nothere", "v_nothere", "j_nothere"):
                if tool == "cancel" and unknown.startswith("j_"):
                    continue
                with self.subTest(tool=tool, id=unknown):
                    self.assertIn(f"no job, verb or play has the id {unknown}",
                                  self.text(tool, {key: unknown}, error=True))

    def test_a_daemon_that_does_not_answer_is_said_with_what_starts_it(self):
        from wb.client import Client
        lost = mcp.Server(tools=mcp.Tools(client=lambda: Client("http://127.0.0.1:9", "none", timeout=2)))
        result = lost.handle(request("tools/call", {"name": "status", "arguments": {}}))["result"]
        self.assertTrue(result["isError"])
        self.assertIn("not reachable", result["content"][0]["text"])
        self.assertIn("wb up", result["content"][0]["text"])


class ReplacedByADeploy(unittest.TestCase):
    """A server whose release a deploy replaced, and that cannot swap itself (it is not reading a pipe, or the call
    was already made again), says to reconnect it where the daemon's refusal said to deploy."""

    NOTE = "the release changed; reconnect the wb MCP server. This server runs release aaa and bbb is in service"

    def test_a_refused_request_and_a_verb_both_say_to_reconnect(self):
        from wb.client import WbError

        class Refused:
            def __getattr__(self, name):
                def refuse(*args, **kwargs):
                    raise WbError("this CLI runs Workbench aaa and the daemon bbb: run wb deploy", 409,
                                  {"reasons": [{"kind": "version", "name": "workbench"}]})
                return refuse

        stale = mcp.Server(tools=mcp.Tools(client=Refused, runner=lambda *a, **k: verbs.Ran("v_1", "ended", 0, "done"), replaced=lambda: self.NOTE))
        result = stale.handle(request("tools/call", {"name": "status", "arguments": {}}))["result"]
        self.assertTrue(result["isError"])
        self.assertIn(self.NOTE, result["content"][0]["text"])
        self.assertNotIn("run wb deploy", result["content"][0]["text"])
        result = stale.handle(request("tools/call", {"name": "cli", "arguments": {"args": ["work"]}}))["result"]
        self.assertIn("done", result["content"][0]["text"])
        self.assertIn(self.NOTE, result["content"][0]["text"])

    def test_another_conflict_is_not_taken_for_a_new_release(self):
        from wb.client import WbError

        class Busy:
            def health(self):
                raise WbError("the lock is held", 409, {"reasons": [{"kind": "lock"}]})

        stale = mcp.Server(tools=mcp.Tools(client=Busy, replaced=lambda: self.NOTE))
        text = stale.handle(request("tools/call", {"name": "status", "arguments": {}}))["result"]["content"][0]["text"]
        self.assertEqual(text, "wb: the lock is held")

    def test_a_server_in_service_adds_nothing(self):
        fresh = mcp.Server(tools=mcp.Tools(client=lambda: None, runner=lambda *a, **k: verbs.Ran("v_1", "ended", 0, "done"), replaced=lambda: None))
        result = fresh.handle(request("tools/call", {"name": "cli", "arguments": {"args": ["work"]}}))["result"]
        self.assertEqual(result["content"][0]["text"], "exit 0  wb work\ndone")
        self.assertIsNone(mcp.replaced_by_a_deploy())  # a checkout is no release
        self.assertIsNone(mcp.in_service())            # and never swaps


def keep_environment(test, *names):
    """Puts the named variables back as they were once the test ends; until then the test sets them."""
    saved = {name: os.environ.get(name) for name in names}

    def restore():
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
    test.addCleanup(restore)


class CallerPerSession(unittest.TestCase):
    """Each connection's jobs carry a caller of its own: the client's name and its session."""

    def setUp(self):
        keep_environment(self, "WB_CALLER", "WB_SESSION", "WB_CONFIG", "SOME_CLIENT_SESSION")
        for name in ("WB_SESSION", "SOME_CLIENT_SESSION"):
            os.environ.pop(name, None)
        self.config = Path(tempfile.mkdtemp(prefix="wb-mcp-config-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.config, ignore_errors=True))
        os.environ["WB_CONFIG"] = str(self.config)

        self.process = f"{os.getpid()}-{mcp.STARTED:x}"

    def test_the_session_is_wb_session_when_set_else_the_process(self):
        os.environ["WB_CALLER"] = "mcp"
        mcp._name_caller({"name": "some client"})
        self.assertEqual(os.environ["WB_CALLER"], f"mcp:some-client:{self.process}")
        os.environ.update({"WB_CALLER": "mcp", "WB_SESSION": "0f2c/../x y"})
        mcp._name_caller({"name": "some client"})
        self.assertEqual(os.environ["WB_CALLER"], "mcp:some-client:0f2c-..-x-y")
        mcp._name_caller({"name": "another"})  # named once, for the connection's life
        self.assertEqual(os.environ["WB_CALLER"], "mcp:some-client:0f2c-..-x-y")

    def test_machine_config_can_name_the_session_variable(self):
        os.environ["SOME_CLIENT_SESSION"] = "from-the-client"
        self.assertEqual(mcp.session_id(), self.process)  # no [mcp] session_env: the variable is not read
        (self.config / "workbench.toml").write_text('[mcp]\nsession_env = "SOME_CLIENT_SESSION"\n')
        self.assertEqual(mcp.session_id(), "from-the-client")
        os.environ["WB_SESSION"] = "own"  # WB_SESSION comes first
        self.assertEqual(mcp.session_id(), "own")
        del os.environ["WB_SESSION"], os.environ["SOME_CLIENT_SESSION"]
        self.assertEqual(mcp.session_id(), self.process)  # named but unset: the process
        (self.config / "workbench.toml").write_text('[mcp]\nsession_env = "not a name"\n')
        os.environ["SOME_CLIENT_SESSION"] = "from-the-client"
        self.assertEqual(mcp.session_id(), self.process)

    def test_a_later_server_with_the_same_process_id_is_another_session(self):
        first = mcp.session_id()
        with mock.patch.object(mcp, "STARTED", mcp.STARTED + 1):
            self.assertNotEqual(mcp.session_id(), first)

    def test_long_sessions_that_begin_alike_stay_apart(self):
        sessions = []
        for value in ("s" * 40, "s" * 40 + "1", "s" * 40 + "2"):
            os.environ["WB_SESSION"] = value
            sessions.append(mcp.session_id())
            self.assertEqual(mcp.session_id(), sessions[-1])  # the same through a reconnect
        self.assertEqual(sessions[0], "s" * 40)  # it fits: as it is
        self.assertEqual(len(set(sessions)), 3)
        self.assertEqual({len(session) for session in sessions}, {40})

    def test_a_client_without_a_usable_name_still_has_its_session(self):
        for client in (None, {}, {"name": None}, {"name": "\u5de5\u4f5c"}):
            os.environ.update({"WB_CALLER": "mcp", "WB_SESSION": "s1"})
            mcp._name_caller(client)
            self.assertEqual(os.environ["WB_CALLER"], "mcp:client:s1", client)
        mcp._name_caller({"name": "some client"})  # a later request names it
        self.assertEqual(os.environ["WB_CALLER"], "mcp:some-client:s1")
        mcp._name_caller(None)
        self.assertEqual(os.environ["WB_CALLER"], "mcp:some-client:s1")

    def test_a_caller_fits_what_the_daemon_keeps(self):
        os.environ.update({"WB_CALLER": "mcp", "WB_SESSION": "s" * 200})
        mcp._name_caller({"name": "c" * 200})
        self.assertLessEqual(len(os.environ["WB_CALLER"]), 80)  # the daemon keeps 80 characters and filters on all

    def test_a_caller_set_outside_is_kept(self):
        os.environ["WB_CALLER"] = "my-own"
        mcp._name_caller({"name": "some client"})
        mcp._session_caller({"from": "x"})
        self.assertEqual(os.environ["WB_CALLER"], "my-own")

    def test_a_shared_caller_handed_over_by_an_older_release_is_given_this_session(self):
        os.environ.update({"WB_CALLER": "mcp:some-client", "WB_SESSION": "s1"})
        mcp._session_caller(None)  # no handover: a caller set outside, kept
        self.assertEqual(os.environ["WB_CALLER"], "mcp:some-client")
        mcp._session_caller({"opened": False})
        self.assertEqual(os.environ["WB_CALLER"], "mcp:some-client:s1")
        mcp._session_caller({"opened": False})  # once
        self.assertEqual(os.environ["WB_CALLER"], "mcp:some-client:s1")
        os.environ["WB_CALLER"] = "mcp"  # a client without a usable name
        mcp._session_caller({"opened": True})
        self.assertEqual(os.environ["WB_CALLER"], "mcp:client:s1")


class OwnRelease(unittest.TestCase):
    def test_status_names_the_release_this_server_runs_and_one_in_service_since(self):
        root = Path(tempfile.mkdtemp(prefix="wb-mcp-own-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(root, ignore_errors=True))
        for name in ("aaaa", "bbbb"):
            (root / name).mkdir()
        (root / "current").symlink_to("aaaa")
        keep_environment(self, "WB_RELEASES", "WB_CONFIG")
        os.environ.update({"WB_RELEASES": str(root), "WB_CONFIG": str(root / "no-config")})
        own = mcp.OWN
        self.addCleanup(setattr, mcp, "OWN", own)
        mcp.OWN = root.resolve() / "aaaa"
        self.assertEqual(mcp.own_release(), "release aaaa, in service")
        (root / "current").unlink()
        (root / "current").symlink_to("bbbb")
        self.assertEqual(mcp.own_release(), "release aaaa (bbbb is in service since a deploy)")
        mcp.OWN = own
        self.assertTrue(mcp.own_release().startswith("a checkout ("))


class SwapsOntoTheReleaseInService(unittest.TestCase):
    """A server started from <releases>/current that a deploy left behind puts the release in service in its place,
    on the same pipes, and the calls the daemon refused are made again and answered under their own ids."""

    OLD, NEW = "a" * 40, "b" * 40

    @classmethod
    def setUpClass(cls):
        import shutil
        cls.root = Path(tempfile.mkdtemp(prefix="wb-mcp-swap-"))
        cls.releases = cls.root / "releases"
        skip = shutil.ignore_patterns("__pycache__", "*.pyc")
        for commit in (cls.OLD, cls.NEW):
            release = cls.releases / commit[:12]
            for part in ("bin", "sdk", "core", "host"):
                shutil.copytree(REPO / part, release / part, ignore=skip)
            (release / "RELEASE.json").write_text(json.dumps({"commit": commit}), encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        __import__("shutil").rmtree(cls.root, ignore_errors=True)

    def setUp(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        self.point(self.OLD)
        self.submits: list[tuple] = []
        self.accepts = {self.NEW}
        self.health: list[float] = []
        self.slow = 0.0
        test = self

        class Daemon(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, status, body):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.path.startswith("/v1/health"):
                    test.health.append(time.monotonic())
                    time.sleep(test.slow)  # a verb that takes a while: the swap happens while it runs
                    self.reply(200, {"uptime_s": 1, "version": "0", "commit": test.NEW, "jobs": {}, "modules": {}})
                elif self.path.startswith("/v1/commands/"):
                    self.reply(200, {"name": self.path.rsplit("/", 1)[1], "version": "1", "summary": "x", "params": {}})
                else:
                    self.reply(404, {"error": "not here"})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                if self.path.startswith("/v1/activities"):  # a keeper's heartbeat: an older daemon, without them
                    self.reply(404, {"error": "not here"})
                    return
                commit = self.headers.get("X-Wb-Commit")
                test.submits.append((commit, self.headers.get("X-Wb-Via"), self.headers.get("X-Wb-Caller")))
                if commit in test.accepts:
                    self.reply(202, {"job": f"j_{len(test.submits)}", "command": body["command"], "state": "settled",
                                     "outcome": "ok", "summary": "done"})
                    return
                detail = f"this CLI runs Workbench {str(commit)[:12]} and the daemon {test.NEW[:12]}"
                self.reply(409, {"error": f"{detail}: the release changed; reconnect the wb MCP server",
                                 "reasons": [{"kind": "version", "name": "workbench", "detail": detail}]})

        self.daemon = ThreadingHTTPServer(("127.0.0.1", 0), Daemon)
        threading.Thread(target=self.daemon.serve_forever, daemon=True).start()
        self.addCleanup(self.daemon.server_close)
        self.addCleanup(self.daemon.shutdown)

    def point(self, commit):
        """What a deploy does last: the link names another release, swapped in one step."""
        link, fresh = self.releases / "current", self.releases / "current.next"
        fresh.unlink(missing_ok=True)
        fresh.symlink_to(commit[:12])
        os.replace(fresh, link)

    def start(self):
        env = {key: value for key, value in os.environ.items()
               if key not in ("PYTHONPATH", "WB_DEV", "WB_JOB", "WB_CALLER", "WB_VIA", "WB_SESSION",
                              mcp.HANDOVER)}
        self.verbs = Path(tempfile.mkdtemp(prefix="wb-mcp-verbs-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.verbs, ignore_errors=True))
        env.update({"WB_RELEASES": str(self.releases), "WB_CONFIG": str(self.root / "no-config"),
                    "WB_VERBS": str(self.verbs),
                    "WB_URL": f"http://127.0.0.1:{self.daemon.server_address[1]}", "WB_TOKEN": "t"})
        process = subprocess.Popen([str(self.releases / "current" / "bin" / "wb"), "mcp"], cwd=self.root, env=env,
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(lambda: (process.kill(), process.communicate()))
        self.send(process, request("ping", ident="up"))  # it has loaded its code before any deploy below
        self.answers(process, 1)
        return process

    @staticmethod
    def send(process, *messages):
        process.stdin.write(b"".join(json.dumps(message).encode() + b"\n" for message in messages))
        process.stdin.flush()

    def answers(self, process, count):
        got = {}
        while len(got) < count:
            line = process.stdout.readline()
            self.assertTrue(line, "the server ended before it answered")
            message = json.loads(line)
            self.assertNotIn(message.get("id"), got)  # each request is answered once
            got[message.get("id")] = message
        return got

    def run_call(self, ident, meta=META):
        return request("tools/call", {"name": "run", "arguments": {"command": "selftest.echo"}}, meta=meta, ident=ident)

    def test_a_refused_call_is_made_again_by_the_new_release_and_answered_on_the_same_pipe(self):
        process = self.start()
        self.point(self.NEW)
        self.send(process, self.run_call("r1"))
        result = self.answers(process, 1)["r1"]["result"]
        self.assertFalse(result["isError"], result)
        self.assertIn("j_2", result["content"][0]["text"])
        caller = self.submits[0][2]  # this connection's: the same before and after the swap
        self.assertRegex(caller, rf"^mcp:test-client:{process.pid}-[0-9a-f]+$")
        self.assertEqual(self.submits, [(self.OLD, "mcp", caller), (self.NEW, "mcp", caller)])
        self.assertEqual(result["content"][1]["text"], f"wb: this server moved from release {self.OLD[:12]} to "
                                                       f"{self.NEW[:12]} after a deploy")  # the first answer says so
        self.send(process, request("ping", ident="after"), self.run_call("r2"))
        got = self.answers(process, 2)
        self.assertEqual(got["after"]["result"]["resultType"], "complete")
        self.assertEqual(len(got["r2"]["result"]["content"]), 1)  # and only the first
        self.assertIsNone(process.poll())  # the same process, on the new release
        process.stdin.close()
        self.assertEqual(process.wait(timeout=30), 0)
        self.assertIn(b"gives way to bbbbbbbbbbbb", process.stderr.read())
        self.assertEqual(list(Path(tempfile.gettempdir()).glob("wb-mcp-handover-*")), [])

    def test_a_client_that_opened_with_initialize_stays_open_across_the_swap(self):
        process = self.start()
        self.send(process, {"jsonrpc": "2.0", "id": 0, "method": "initialize",
                            "params": {"protocolVersion": mcp.LEGACY[0], "capabilities": {},
                                       "clientInfo": {"name": "old client", "version": "1"}}},
                  {"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.answers(process, 1)
        self.point(self.NEW)
        self.send(process, self.run_call(1, meta=None))
        result = self.answers(process, 1)[1]["result"]
        self.assertFalse(result["isError"], result)
        self.send(process, request("tools/list", meta=None, ident=2))  # no handshake again
        self.assertIn("tools", self.answers(process, 1)[2]["result"])
        self.assertEqual([commit for commit, _, _ in self.submits], [self.OLD, self.NEW])

    def test_a_burst_of_refused_calls_and_what_follows_are_each_answered_once(self):
        process = self.start()
        self.point(self.NEW)
        self.send(process, *[self.run_call(f"r{n}") for n in range(5)], request("ping", ident="p"))
        got = self.answers(process, 6)
        for n in range(5):
            self.assertFalse(got[f"r{n}"]["result"]["isError"], got[f"r{n}"])
        self.assertEqual(sorted(commit for commit, _, _ in self.submits).count(self.NEW), 5)
        self.assertLessEqual(len(self.submits), 10)

    def test_a_call_refused_again_says_to_reconnect_and_is_not_made_a_third_time(self):
        self.accepts = set()
        process = self.start()
        self.point(self.NEW)
        self.send(process, self.run_call("r"))
        result = self.answers(process, 1)["r"]["result"]
        self.assertTrue(result["isError"])
        self.assertIn("the release changed; reconnect the wb MCP server", result["content"][0]["text"])
        self.assertNotIn("run wb deploy", result["content"][0]["text"])
        self.assertEqual([commit for commit, _, _ in self.submits], [self.OLD, self.NEW])
        self.send(process, request("ping", ident="still"))
        self.assertIn("still", self.answers(process, 1))

    def test_a_verb_running_across_the_swap_goes_on_and_its_call_is_answered_by_the_new_release(self):
        self.slow = 4.0
        process = self.start()
        self.send(process, request("tools/call", {"name": "cli", "arguments": {"args": ["status"], "wait": 60}},
                                   ident="v"))
        deadline = time.monotonic() + 30
        while not self.health and time.monotonic() < deadline:  # the verb runs, and waits on the daemon
            time.sleep(0.05)
        self.assertTrue(self.health)
        self.point(self.NEW)
        self.send(process, self.run_call("r"))  # refused: the server swaps while the verb still runs
        got = self.answers(process, 2)
        self.assertFalse(got["r"]["result"]["isError"], got["r"])
        text = got["v"]["result"]["content"][0]["text"]
        self.assertTrue(text.startswith("exit "), text)  # the verb's own end, not a stop or a loss
        self.assertIn("wb status", text)
        verbs = [folder.name for folder in self.verbs.glob("v_*")]
        self.assertEqual(len(verbs), 1)    # it ran once
        self.assertEqual(len(self.health), 1)
        self.send(process, request("tools/call", {"name": "job", "arguments": {"job": verbs[0]}}, ident="j"))
        self.assertTrue(self.answers(process, 1)["j"]["result"]["content"][0]["text"].startswith("exit "))
        process.stdin.close()
        process.wait(timeout=30)
        self.assertIn(b"follows 1 job(s) or verb(s)", process.stderr.read())

    def test_a_verb_is_not_run_twice_the_server_swaps_before_it(self):
        process = self.start()
        self.point(self.NEW)
        self.send(process, request("tools/call", {"name": "cli", "arguments": {"args": ["mcp", "--list"]}}, ident="v"))
        text = self.answers(process, 1)["v"]["result"]["content"][0]["text"]
        self.assertIn("wb mcp is not run from here", text)
        self.assertNotIn("release changed", text)  # the new release answered: nothing is stale
        process.stdin.close()
        process.wait(timeout=30)
        self.assertIn(b"gives way to bbbbbbbbbbbb", process.stderr.read())


HOLDER = """
import sys, threading, time
from pathlib import Path
from wb_host import lease
lock, coordination = Path(sys.argv[2]), Path(sys.argv[3])
held = lease.acquire(lock, coordination, note="test", job="p_test", cancelled=threading.Event(), lane_name="play-test",
                     poll=0.1)
print("holding", flush=True)
try:
    while True:
        time.sleep(0.1)
except KeyboardInterrupt:
    print("interrupted", flush=True)
finally:
    lease.release(held[0], held[1], coordination)
"""


class VerbsOutliveTheCall(unittest.TestCase):
    """A cli verb is not the call's: the call answers within the client's limit with the verb's id, the verb goes on
    past the call and past the server, job follows it, and cancel or its timeout stops it as Ctrl+C would, so the GPU
    lane it holds is closed and never left running with nobody beating it."""

    @classmethod
    def setUpClass(cls):
        cls.d = Daemon().start()  # the keepers register their verbs with it, and jobs() lists them from it

    @classmethod
    def tearDownClass(cls):
        cls.d.stop()

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="wb-verbs-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.root, ignore_errors=True))
        patcher = mock.patch.dict(os.environ, {"WB_URL": self.d.client.url, "WB_TOKEN": self.d.token})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.lock, self.lanes = self.root / "gpu.lock", self.root / "lanes"
        paths = os.pathsep.join(str(REPO / part) for part in ("sdk/python", "core", "host"))
        self.program = [sys.executable, "-c", HOLDER]
        self.saved = os.environ.get("PYTHONPATH")
        os.environ["PYTHONPATH"] = paths
        self.addCleanup(lambda: os.environ.__setitem__("PYTHONPATH", self.saved) if self.saved is not None
                        else os.environ.pop("PYTHONPATH", None))
        self.server = mcp.Server(tools=mcp.Tools(
            client=lambda: self.d.client, replaced=lambda: None, verbs=self.root,
            runner=lambda words, cwd, limit, wait, call: mcp.run_cli(words, cwd, limit, wait, call,
                                                                     program=self.program, root=self.root)))

    def text(self, name, arguments, error=False):
        result = self.server.handle(request("tools/call", {"name": name, "arguments": arguments}))["result"]
        self.assertEqual(result["isError"], error, result)
        return result["content"][0]["text"]

    def lane(self):
        return json.loads((self.lanes / "play-test.json").read_text(encoding="utf-8"))

    def until(self, test, seconds=20):
        deadline = time.monotonic() + seconds
        while not test():
            self.assertLess(time.monotonic(), deadline, "it never came about")
            time.sleep(0.1)

    def holding(self, **more) -> str:
        answer = self.text("cli", {"args": ["play", str(self.lock), str(self.lanes)], "wait": 0, **more})
        verb = VERB.search(answer).group()
        self.until(lambda: "holding" in verbs.Verb.find(verb, self.root).output())
        return verb

    def test_a_verb_past_the_wait_is_named_and_followed_and_cancel_closes_its_lane(self):
        answer = self.text("cli", {"args": ["play", str(self.lock), str(self.lanes)], "wait": 0.5})
        verb = VERB.search(answer).group()
        self.assertTrue(answer.startswith(f"running  wb play {self.lock} {self.lanes}  {verb}"), answer)
        self.assertIn(f'job(job="{verb}", wait={mcp.WAIT_MOST_S:.0f}) follows it', answer)
        self.until(lambda: "holding" in verbs.Verb.find(verb, self.root).output())
        self.assertEqual(self.lane()["state"], "running")
        # A call that never answered still leaves it to be found: its keeper registered it with the daemon.
        self.until(lambda: verb in self.text("jobs", {"kind": "verb"}))
        self.assertRegex(self.text("jobs", {"kind": "verb"}), rf"(?m)^{verb}  verb  \d+s ago  [\d.]+s  running  -  "
                                                               rf"wb play ")
        self.assertIn(str(verbs.Verb.find(verb, self.root).folder / verbs.OUTPUT),
                      self.d.client.activity(verb)["output"])
        self.assertIn("holding", self.text("logs", {"target": verb}))
        followed = self.text("job", {"job": verb, "wait": 0.5})  # a wait that ends leaves it running
        self.assertTrue(followed.startswith(f"running  wb play"), followed)
        self.assertIn("holding", followed)
        stopped = self.text("cancel", {"job": verb}, error=True)
        self.assertTrue(stopped.startswith(f"stopped  wb play {self.lock} {self.lanes}  {verb}: it was cancelled"),
                        stopped)
        self.assertIn("interrupted", stopped)  # its own clean-up ran
        self.assertEqual(self.lane()["state"], "idle")
        from wb_host import lease
        self.assertFalse(lease.occupied(self.lock))
        self.assertTrue(self.text("job", {"job": verb}, error=True).startswith("stopped"))  # and it stays told
        self.until(lambda: self.d.client.activity(verb)["state"] == "stopped")  # and the daemon is told
        self.assertEqual(self.d.client.activity(verb)["why"], "cancelled")

    def test_a_call_the_client_abandons_leaves_the_verb_and_its_lane_alive(self):
        verb = self.holding()
        call = mcp.Call()
        call.cancelled.set()  # the client gave up on a call that waits on it
        self.assertEqual(verbs.Verb.find(verb, self.root).wait(60, call.cancelled).state, "running")
        from wb_host import lease
        self.assertEqual(self.lane()["state"], "running")
        self.assertTrue(lease.live(self.lane(), time.time()))  # its holder lives: no stale lane
        self.text("cancel", {"job": verb}, error=True)
        self.assertEqual(self.lane()["state"], "idle")

    def test_a_verb_past_its_timeout_is_stopped_as_ctrl_c_would_and_closes_its_lane(self):
        verb = self.holding(timeout=1)
        ended = self.text("job", {"job": verb, "wait": 30}, error=True)
        self.assertIn(f"{verb}: it ran past its timeout", ended)
        self.assertIn("interrupted", ended)
        self.assertEqual(self.lane()["state"], "idle")

    def test_a_verb_goes_on_when_the_server_that_started_it_is_gone(self):
        script = ("import sys; from pathlib import Path; from wb import mcp; "
                  "ran = mcp.run_cli(['work'], None, 60, 0, mcp.Call(), root=Path(sys.argv[1]), program=[sys.executable,"
                  " '-c', 'import time; time.sleep(1.5); print(\"done\")']); print(ran.verb)")
        started = subprocess.run([sys.executable, "-c", script, str(self.root)], capture_output=True, text=True,
                                 timeout=60, env={**os.environ})
        self.assertEqual(started.returncode, 0, started.stderr)
        verb = verbs.Verb.find(started.stdout.strip(), self.root)
        self.assertEqual(verb.look().state, "running")
        ended = verb.wait(30)
        self.assertEqual((ended.state, ended.code, ended.output), ("ended", 0, "done"))
        self.assertTrue(self.text("job", {"job": verb.id}).startswith(f"exit 0  wb work\ndone"))
        self.until(lambda: self.d.client.activity(verb.id)["state"] == "ended")
        self.assertEqual(self.d.client.activity(verb.id)["code"], 0)

    def test_an_unknown_or_lost_verb_is_said_so(self):
        self.assertIn("no job, verb or play has the id v_nothere", self.text("job", {"job": "v_nothere"}, error=True))
        self.assertIn("no job, verb or play has the id v_nothere", self.text("cancel", {"job": "v_nothere"},
                                                                               error=True))
        self.assertIsNone(verbs.Verb.find("v_../x", self.root))
        folder = self.root / "v_lost"
        folder.mkdir()
        (folder / verbs.RECORD).write_text(json.dumps({"words": ["play"], "limit": 60}), encoding="utf-8")
        gone = subprocess.Popen([sys.executable, "-c", "pass"])
        gone.wait()
        (folder / verbs.KEEPER).write_text(str(gone.pid), encoding="ascii")
        self.assertTrue(self.text("job", {"job": "v_lost"}, error=True).startswith("lost  wb play  v_lost"))

    def test_ended_and_lost_verbs_are_forgotten_after_a_week(self):
        week = time.time() - verbs.KEEP_FOR - 60
        for name, ended in (("v_old", week), ("v_new", time.time())):
            (self.root / name).mkdir()
            (self.root / name / verbs.RECORD).write_text(json.dumps({"started": week}), encoding="utf-8")
            (self.root / name / verbs.ENDED).write_text(json.dumps({"code": 0, "ended": ended}), encoding="utf-8")
        (self.root / "v_lost").mkdir()
        (self.root / "v_lost" / verbs.RECORD).write_text(json.dumps({"started": week}), encoding="utf-8")
        self.assertEqual(sorted(verbs.forget(self.root)), ["v_lost", "v_old"])
        self.assertTrue((self.root / "v_new").is_dir())

    def test_a_pid_given_to_another_process_is_not_the_verbs(self):
        verb = self.holding()
        found = verbs.Verb.find(verb, self.root)
        pid, started = found.keeper()
        self.assertTrue(started)  # this system says when a process started
        (found.folder / verbs.KEEPER).write_text(f"{pid} 1", encoding="ascii")  # as if the pid were given out again
        record = found.record()
        verbs._write(found.folder / verbs.RECORD, {**record, "child_started": "1"})
        self.assertEqual(found.state(), "lost")
        self.assertFalse(found.stop())  # nothing is signalled
        (found.folder / verbs.KEEPER).write_text(f"{pid} {started}", encoding="ascii")
        verbs._write(found.folder / verbs.RECORD, record)
        self.text("cancel", {"job": verb}, error=True)
        self.assertEqual(self.lane()["state"], "idle")

    def test_output_is_read_from_its_end(self):
        folder = self.root / "v_long"
        folder.mkdir()
        (folder / verbs.OUTPUT).write_bytes(b"x" * 50 + b"\nlast line")
        self.assertEqual(verbs.Verb(folder).output(limit=12), "... (48 earlier bytes not shown)\nxx\nlast line")

    def test_a_long_output_keeps_its_first_lines_and_its_end(self):
        folder = self.root / "v_head"
        folder.mkdir()
        header = (b"job       p_1\nlaunch    /lab/launch/game.json\ninstance  /lab/instances/game\n"
                  b"session   20261219-101500-a1b2c3  (open, hidden desktop; wb session show 20261219-101500-a1b2c3)\n"
                  b"folder    /lab/sessions/20261219-101500-a1b2c3\n")
        (folder / verbs.OUTPUT).write_bytes(header + b"[server] chatter\n" * 5000 + b"wb: lease: our turn")
        out = verbs.Verb(folder).output(limit=200, head=len(header) + 10)
        self.assertTrue(out.startswith(header.decode().strip() + "\n... ("), out[:400])
        self.assertTrue(out.endswith("wb: lease: our turn"))
        self.assertLess(len(out), 200 + len(header) + 60)
        self.assertEqual(verbs.Verb(folder).output(2000, head=0).rsplit("\n", 1)[-1], "wb: lease: our turn")
        answer = mcp._verb_answer(["play", "game"], verbs.Ran("v_head", "running", None,
                                                               verbs.Verb(folder).output(limit=200)))
        self.assertIn("job       p_1", answer.text)  # the header survives the console's flood
        self.assertIn('cli(args=["session", "close", "20261219-101500-a1b2c3"]) ends it', answer.text)
        self.assertIn('cli(args=["session", "show", "20261219-101500-a1b2c3"])', answer.text)
        plain = mcp._verb_answer(["check"], verbs.Ran("v_x", "running", None, "wb: checking"))
        self.assertNotIn("session", plain.text)  # only a play that printed its session says so
        tour = mcp._verb_answer(["play", "game", "--tour", "t.json"], verbs.Ran(
            "v_t", "running", None, "session   20261219-101500-a1b2c3  (tour; wb session show 20261219-101500-a1b2c3)"))
        self.assertIn('cli(args=["session", "show", "20261219-101500-a1b2c3"]) says how it stands.', tour.text)
        self.assertNotIn('"close"', tour.text)  # a tour ends by itself: no close to offer

    def test_no_call_waits_past_the_clients_limit(self):
        self.assertEqual(mcp.call_budget({}), 540)
        self.assertEqual(mcp.call_budget({"MCP_TOOL_TIMEOUT": "1800000"}), 1740)
        self.assertEqual(mcp.call_budget({"MCP_TOOL_TIMEOUT": "30000"}), 60)
        self.assertEqual(mcp.call_budget({"MCP_TOOL_TIMEOUT": "soon"}), 540)
        self.assertEqual(mcp._seconds(3600, mcp.WAIT_S, mcp.WAIT_MOST_S), mcp.WAIT_MOST_S)


class OverPipes(unittest.TestCase):
    """The verb as a client starts it: one message per line each way, nothing else on stdout, gone when stdin closes."""

    def start(self, *argv, cwd=None, extra=None):
        paths = os.pathsep.join(str(REPO / part) for part in ("sdk/python", "core", "host"))
        env = {**os.environ, "PYTHONPATH": paths, "WB_URL": "http://127.0.0.1:9", "WB_TOKEN": "none", "WB_DEV": "1",
               **(extra or {})}
        env.pop("WB_CALLER", None)
        process = subprocess.Popen([sys.executable, "-m", "wb", *argv], cwd=cwd, env=env, stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(lambda: (process.kill(), process.communicate()))
        return process

    def test_messages_go_one_per_line_and_the_server_ends_with_its_input(self):
        process = self.start("mcp")
        lines = [request("server/discover", ident="a"), {"jsonrpc": "2.0", "method": "notifications/initialized"},
                 request("skills/list", ident="b"), request("tools/call", {"name": "status", "arguments": {}}, ident="c")]
        process.stdin.write(b"".join(json.dumps(line).encode() + b"\n" for line in lines) + b"\nnot json\n")
        process.stdin.flush()
        answers = {}
        while len(answers) < 4:  # each answer is one line, in whatever order the requests were done
            line = process.stdout.readline()
            self.assertTrue(line.endswith(b"\n") and b"\r" not in line, line)
            message = json.loads(line)
            answers[message.get("id")] = message
        started = time.monotonic()
        process.stdin.close()
        self.assertEqual(process.wait(timeout=30), 0)
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(process.stdout.read(), b"")
        self.assertEqual(sorted(answers, key=str), [None, "a", "b", "c"])
        self.assertEqual(answers[None]["error"]["code"], -32700)
        self.assertEqual(answers["a"]["result"]["supportedVersions"], ["2026-07-28"])
        self.assertTrue(answers["b"]["result"]["skills"])
        self.assertIn("not reachable", answers["c"]["result"]["content"][0]["text"])

    def test_cli_runs_the_same_code_in_the_folder_it_is_given_without_a_terminal(self):
        folder = tempfile.mkdtemp(prefix="wb-mcp-cwd-")
        self.addCleanup(lambda: __import__("shutil").rmtree(folder, ignore_errors=True))
        process = self.start("mcp")
        ask = request("tools/call", {"name": "cli", "arguments": {"args": ["mcp", "--list"], "cwd": folder}})
        out, _ = process.communicate(json.dumps(ask).encode() + b"\n", timeout=60)
        refused = json.loads(out)["result"]
        self.assertIn("wb mcp is not run from here", refused["content"][0]["text"])
        from unittest import mock

        def ran(words, limit=60, call=None, program=None):
            done = mcp.run_cli(words, folder, limit, 60, call or mcp.Call(), program=program)
            return done.code if done.state == "ended" else done.state, done.output

        with mock.patch.dict(os.environ, {"WB_URL": "http://127.0.0.1:9", "WB_TOKEN": "none"}):
            code, printed = ran(["status"])  # no daemon there: exit 3, in words
            self.assertEqual(code, 3)
            self.assertIn("not reachable", printed)
            code, printed = ran(["mcp", "--list", "--json"])
            self.assertEqual((code, [tool["name"] for tool in json.loads(printed)["tools"]][:2]),
                             (0, ["commands", "describe"]))
        # A wb module in the folder the verb stands in is not the one that runs.
        Path(folder, "wb.py").write_text("print('the folder ran')\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"WB_URL": "http://127.0.0.1:9", "WB_TOKEN": "none"}):
            code, printed = ran(["mcp", "--list"])
        self.assertEqual((code, printed.splitlines()[0]), (0, "tools:"))
        # A process the verb leaves behind, holding its output open, does not hold the answer up.
        leaves = [sys.executable, "-c", "import subprocess, sys; print('left one', flush=True); "
                  "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)'])"]
        started = time.monotonic()
        self.assertEqual(ran([], program=leaves), (0, "left one"))
        self.assertLess(time.monotonic() - started, 15)
        sleeper = [sys.executable, "-c", "import time; print('began', flush=True); time.sleep(120)"]
        state, printed = ran([], limit=0.5, program=sleeper)  # a verb past its time is stopped, as Ctrl+C would
        self.assertEqual((state, printed.splitlines()[0]), ("stopped", "began"))
        self.assertIn("KeyboardInterrupt", printed)


    def test_the_list_and_the_config_entry_are_printed_for_a_person(self):
        listed, _ = self.start("mcp", "--list").communicate(timeout=60)
        self.assertIn(b"tools:", listed)
        self.assertIn(b"\n  start ", listed)
        entry, _ = self.start("mcp", "--config", extra={"WB_RELEASES": str(Path(tempfile.gettempdir()) / "rel")}).communicate(timeout=60)
        config = json.loads(entry)["mcpServers"]["wb"]
        joined = " ".join([config["command"], *config["args"]])
        self.assertIn(str(Path(tempfile.gettempdir()) / "rel" / "current" / "bin"), joined)
        self.assertTrue(joined.endswith(" mcp"))


if __name__ == "__main__":
    unittest.main()
