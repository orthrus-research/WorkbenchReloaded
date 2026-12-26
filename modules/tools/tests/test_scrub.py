"""The commit scrub. Sensitive fixtures are assembled at runtime so this file passes its own scrub.

Every test runs against an empty rules file, so the machine's own rules never change a result."""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orthrus_tools import scrub

CO = "Co-" + "Authored-By"
TRAILER = "Assisted-" + "by: a tool"
CREDIT = f"{CO}: Examplebot <bot@example.com>"
DRIVE = "E" + ":" + "\\Projects\\thing"
HOME = "/" + "home" + "/alice/work"
MAIL = "alice" + "@" + "corp.net"

_saved_rules = None
_empty_rules = None


def setUpModule():
    global _saved_rules, _empty_rules
    _empty_rules = tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False)
    _empty_rules.close()
    _saved_rules = os.environ.get("ORTHRUS_SCRUB_RULES_FILE")
    os.environ["ORTHRUS_SCRUB_RULES_FILE"] = _empty_rules.name


def tearDownModule():
    if _saved_rules is None:
        os.environ.pop("ORTHRUS_SCRUB_RULES_FILE", None)
    else:
        os.environ["ORTHRUS_SCRUB_RULES_FILE"] = _saved_rules
    os.unlink(_empty_rules.name)


def rules(**overrides):
    base = scrub.Rules(
        allow_paths=[],
        deny_paths=list(scrub.DEFAULT_DENY_PATHS),
        allow_emails=[re.compile(p, re.I) for p in scrub.DEFAULT_ALLOW_EMAILS],
        terms=[],
    )
    for key, value in overrides.items():
        setattr(base, key, value)
    return base


def categories(findings):
    return sorted({finding.category for finding in findings})


class LineTest(unittest.TestCase):
    def check(self, line, message=True, **overrides):
        return categories(scrub.check_line(line, "x", rules(**overrides), message=message))

    def test_built_in_trailers(self):
        for line in (TRAILER, "Example-" + "Session: https://example.com/s/1", "Generated-" + "by: x"):
            self.assertIn("attribution", self.check(line), line)

    def test_names_come_from_the_rules(self):
        named = scrub.attribution_patterns(["examplebot", r"tool-?\d"])
        self.assertEqual(self.check(CREDIT), [])
        self.assertEqual(self.check(CREDIT, attribution=named), ["attribution"])
        self.assertEqual(self.check("Made " + "with [Examplebot](https://example.com)", attribution=named), ["attribution"])
        self.assertEqual(self.check("Written " + "using tool-2", attribution=named), ["attribution"])
        self.assertEqual(self.check("Made " + "with care", attribution=named), [])

    def test_denied_patterns(self):
        denied = [re.compile(r"example\.chat/share")]
        self.assertEqual(self.check("see https://example.chat/share/1", deny_patterns=denied), ["denied-text"])
        self.assertEqual(self.check("see https://example.chat/about", deny_patterns=denied), [])

    def test_human_co_authors_are_personal_data_not_attribution(self):
        line = f"{CO}: Alice <{MAIL}>"
        self.assertEqual(self.check(line, attribution=scrub.attribution_patterns(["examplebot"])), ["personal-data"])

    def test_local_paths(self):
        self.assertEqual(self.check(f"see {DRIVE}"), ["local-path"])
        self.assertEqual(self.check(f"cd {HOME}"), ["local-path"])
        extended = "\\\\?\\" + DRIVE
        self.assertEqual(self.check(f"open {extended}"), ["local-path"])
        self.assertEqual(self.check("open " + extended.replace("\\", "\\\\")), ["local-path"])
        self.assertEqual(self.check("cd /home/$USER/x and /Users/<name>/y"), [])
        self.assertEqual(self.check("a ratio 3:4 and http://x.org/a"), [])

    def test_allowed_and_placeholder_emails(self):
        self.assertEqual(self.check("mail 12345+bot@users.noreply.github.com"), [])
        self.assertEqual(self.check("mail someone@example.com"), [])
        self.assertEqual(self.check(f"mail {MAIL}"), ["personal-data"])
        self.assertEqual(self.check("pip install 'pkg @ git+https://x.org/r@v0.2.0'"), [])
        self.assertEqual(self.check("uses: org/repo/.github/workflows/ci.yml@vX.Y.Z"), [])
        self.assertEqual(self.check("mail someone" + "@mail.io"), ["personal-data"])

    def test_terms_are_whole_words_and_never_printed(self):
        terms = [re.compile(r"(?i)(?<!\w)Zed(?!\w)")]
        findings = list(scrub.check_line("ask zed about it", "x", rules(terms=terms)))
        self.assertEqual(len(findings), 1)
        self.assertNotIn("zed", findings[0].detail.lower())
        self.assertEqual(list(scrub.check_line("zedonk", "x", rules(terms=terms))), [])

    def test_the_allow_marker_skips_a_line(self):
        text = f"path = r'{DRIVE}'  # {scrub.ALLOW_MARKER}\nother {DRIVE}\n"
        found = list(scrub.check_text(text, "f.py", rules()))
        self.assertEqual([f.where for f in found], ["f.py:2"])


    def test_the_allow_marker_waives_paths_and_addresses_only(self):
        mark = f"  # {scrub.ALLOW_MARKER}"
        named = scrub.attribution_patterns(["examplebot"])
        self.assertEqual(self.check(f"see {DRIVE} or {MAIL}{mark}"), [])
        self.assertEqual(self.check(CREDIT + mark, attribution=named), ["attribution"])
        denied = [re.compile(r"example\.chat/share")]
        self.assertEqual(self.check("example.chat/share/1" + mark, deny_patterns=denied), ["denied-text"])
        terms = [re.compile(r"(?i)(?<!\w)Zed(?!\w)")]
        self.assertEqual(self.check("ask zed" + mark, terms=terms), ["personal-data"])

    def test_trailers_count_in_messages_not_in_files(self):
        manifest = "Created-" + "By: 26 (Example Vendor)"
        self.assertEqual(categories(scrub.check_line(manifest, "MANIFEST.MF:3", rules(), message=False)), [])
        self.assertEqual(categories(scrub.check_line(manifest, "message:3", rules())), ["attribution"])
        named = scrub.attribution_patterns(["examplebot"])
        self.assertEqual(categories(scrub.check_line(CREDIT, "f:1", rules(attribution=named), message=False)),
                         ["attribution"])

    def test_regular_expressions_and_escapes_are_not_drive_letters(self):
        digits = "\\" + "d"
        self.assertEqual(self.check(f'TIME = re.compile(r"^\\[(?P<t>{digits}{digits}:{digits}{digits})\\]")'), [])
        self.assertEqual(self.check("did not settle within 5 s" + ":" + "\\" + "n {detail}"), [])
        self.assertEqual(self.check("if p.startswith('" + "e" + ":" + "/menu/mods/')"), ["local-path"])
        self.assertEqual(self.check("see " + "D" + ":" + "/art"), ["local-path"])

    def test_what_is_not_an_address(self):
        at = "@"
        for line in (
            f"<img src='icon{at}2x.png'>",
            f'@At("TAIL") target = "never{at}pkg.fixture.LenientThing"',
            f"bytes qViWd{at}iSX.hOq",
        ):
            with self.subTest(line=line):
                self.assertEqual(self.check(line, message=False), [])
        self.assertEqual(self.check(f"git clone git{at}github.com:org/repo.git"), [])
        self.assertEqual(self.check("mail " + "x@noreplyfan" + ".net"), ["personal-data"])
        for address in ("SOMEONE@CORP" + ".NET", "Jane" + "@" + "Company.com"):
            with self.subTest(address=address):
                self.assertEqual(self.check(f"mail {address}", message=False), ["personal-data"])

    def test_tool_names_credit_anywhere_and_given_names_only_whole(self):
        credited = scrub.credited_pattern(["examplebot"], ["jo"])
        for tool in ("Examplebot <bot@example.com>", "examplebot[bot] <1+examplebot[bot]@users.noreply.github.com>",
                     "examplebot-swe-agent[bot] <1+Examplebot@users.noreply.github.com>",
                     "Examplebot Opus <x@example.com>", "Jane (examplebot) <jane@example.com>",
                     "Jo <jo@example.com>", "jo-bot <x@example.com>", "Robo <robo@jo.example>"):
            self.assertIsNotNone(credited.search(tool), tool)
        for person in ("Jo March <jo.march@example.com>", "Ann Jo <ann@example.com>"):
            self.assertIsNone(credited.search(person), person)

    def test_a_message_holds_an_address_whatever_its_domain_looks_like(self):
        for domain in ("Company.Com", "company.zip"):
            address = "Jane" + "@" + domain
            for line in (f"{CO}: Jane <{address}>", f"ask {address} about it"):
                with self.subTest(line=line):
                    self.assertEqual(self.check(line), ["personal-data"])

    def test_a_file_holds_an_address_in_angle_brackets_whatever_its_domain(self):
        for domain in ("Company.Com", "company.zip"):
            address = "Jane" + "@" + domain
            with self.subTest(domain=domain):
                self.assertEqual(
                    self.check(f"Jane <{address}>, author", message=False), ["personal-data"]
                )
                self.assertEqual(self.check(f"map<{address}, x>", message=False), [])

    def test_an_identity_holds_an_address_whatever_its_domain_looks_like(self):
        for domain in ("Company.Com", "company.zip"):
            identity = "Jane <" + "jane" + "@" + domain + ">"
            with self.subTest(domain=domain):
                self.assertEqual(
                    categories(scrub.check_identity(identity, "x", rules())), ["personal-data"]
                )
        self.assertEqual(list(scrub.check_identity("Jo <jo@Example.Com>", "x", rules())), [])

    def test_binary_files_are_skipped(self):
        self.assertTrue(scrub.is_binary(b"\x01\x02\x8fy\x1aF7z" * 400))
        self.assertTrue(scrub.is_binary(b"text\0more"))
        self.assertFalse(scrub.is_binary("plain text, ünïcode and\ttabs\n".encode() * 100))

    def test_logs_and_texts_in_other_encodings_are_not_binary(self):
        coloured = b"\x1b[32mok\x1b[0m\x0f 50%\b\b\b100%\a\r\n"
        for name, data in (
            ("a coloured log", coloured * 100),
            ("a coloured log cut inside a character", coloured * 100 + b"\xc3"),
            ("Latin-1", "Müller, Übergröße\n".encode("latin-1") * 100),
            ("a DOS text with its end mark", "Müller\r\n\x1a".encode("cp437")),
            ("UTF-8 with separators", "ü\x1fb\x1e".encode() * 100),
            ("an empty file", b""),
        ):
            with self.subTest(name):
                self.assertFalse(scrub.is_binary(data))


class PathTest(unittest.TestCase):
    def test_globs(self):
        self.assertTrue(scrub.glob_match("NOTES.md", "**/NOTES.md"))
        self.assertTrue(scrub.glob_match("a/b/NOTES.md", "**/NOTES.md"))
        self.assertTrue(scrub.glob_match(".tooling/settings.json", ".tooling/**"))
        self.assertFalse(scrub.glob_match("docs/tooling.md", ".tooling/**"))
        self.assertTrue(scrub.glob_match(".editor.conf.yml", ".editor*"))

    def test_deny_and_allow(self):
        self.assertEqual(categories(scrub.check_path(".local/run.log", rules())), ["private-file"])
        self.assertEqual(list(scrub.check_path(".tooling/x.json", rules())), [])
        denied = rules(deny_paths=scrub.DEFAULT_DENY_PATHS + [".tooling/**", "**/NOTES.md"])
        self.assertEqual(categories(scrub.check_path(".tooling/x.json", denied)), ["private-file"])
        denied.allow_paths = ["shared/**"]
        self.assertEqual(list(scrub.check_path("shared/templates/NOTES.md", denied)), [])
        self.assertEqual(list(scrub.check_path("src/app.py", rules())), [])

    def test_added_lines_of_a_unified_diff(self):
        diff = (
            "diff --git a/f.txt b/f.txt\n--- a/f.txt\n+++ b/f.txt\n@@ -1,0 +3,2 @@\n+one\n+two\n"
            "diff --git a/g b/g\n--- a/g\n+++ /dev/null\n@@ -1 +0,0 @@\n-gone\n"
        )
        self.assertEqual(list(scrub.added_lines(diff)), [("f.txt", 3, "one"), ("f.txt", 4, "two")])


class RulesFileTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.saved = os.environ.get("ORTHRUS_SCRUB_RULES_FILE")

    def tearDown(self):
        os.environ["ORTHRUS_SCRUB_RULES_FILE"] = self.saved
        self.temporary.cleanup()

    def test_the_machine_rules_add_to_the_repository_settings(self):
        (self.root / "orthrus.toml").write_text('[scrub]\ndeny-paths = ["**/NOTES.md"]\n', encoding="utf-8")
        machine = self.root.parent / f"{self.root.name}-rules.toml"
        machine.write_text(
            'attribution-names = ["examplebot"]\ndeny-patterns = [\'example\\.chat/share\']\n'
            'deny-paths = [".tooling/**"]\n',
            encoding="utf-8",
        )
        self.addCleanup(machine.unlink)
        os.environ["ORTHRUS_SCRUB_RULES_FILE"] = str(machine)
        loaded = scrub.Rules.load(self.root)
        self.assertEqual(categories(scrub.check_path("a/NOTES.md", loaded)), ["private-file"])
        self.assertEqual(categories(scrub.check_path(".tooling/x", loaded)), ["private-file"])
        self.assertEqual(categories(scrub.check_line(CREDIT, "x", loaded)), ["attribution"])
        self.assertEqual(categories(scrub.check_line("example.chat/share/9", "x", loaded)), ["denied-text"])
        self.assertEqual(categories(scrub.check_identity("Examplebot <bot@example.com>", "x", loaded)), ["attribution"])

    def test_a_rule_that_is_not_a_regular_expression_is_named(self):
        bad = self.root / "bad.toml"
        bad.write_text("deny-patterns = ['(unclosed']\n", encoding="utf-8")
        os.environ["ORTHRUS_SCRUB_RULES_FILE"] = str(bad)
        with self.assertRaises(scrub.ToolError) as raised:
            scrub.Rules.load(self.root)
        self.assertIn("(unclosed", str(raised.exception))

    def test_a_named_rules_file_must_exist(self):
        os.environ["ORTHRUS_SCRUB_RULES_FILE"] = str(self.root / "missing.toml")
        with self.assertRaises(scrub.ToolError):
            scrub.Rules.load(self.root)

    def refused(self):
        with self.assertRaises(scrub.ToolError) as raised:
            scrub.Rules.load(self.root)
        self.assertEqual(raised.exception.code, scrub.ENVIRONMENT)
        return str(raised.exception)

    def test_a_rules_file_that_cannot_be_read_is_named(self):
        bad = self.root / "bad.toml"
        os.environ["ORTHRUS_SCRUB_RULES_FILE"] = str(bad)
        for content in (b"deny-patterns = [\n", b'deny-patterns = ["caf\xe9"]\n'):
            with self.subTest(content=content):
                bad.write_bytes(content)
                self.assertIn(str(bad), self.refused())

    def test_a_setting_that_is_not_a_list_of_strings_is_refused(self):
        machine = self.root / "rules.toml"
        project = self.root / "orthrus.toml"
        os.environ["ORTHRUS_SCRUB_RULES_FILE"] = str(machine)
        for value in ('"secrets/**"', "5", "[5]"):
            with self.subTest(value=value):
                project.write_text("", encoding="utf-8")
                machine.write_text(f"deny-paths = {value}\n", encoding="utf-8")
                self.assertIn("deny-paths in the scrub rules file", self.refused())
                machine.write_text("", encoding="utf-8")
                project.write_text(f"[scrub]\ndeny-paths = {value}\n", encoding="utf-8")
                self.assertIn("deny-paths in the project's scrub settings", self.refused())

    def test_only_an_absent_default_rules_file_is_no_rules(self):
        del os.environ["ORTHRUS_SCRUB_RULES_FILE"]
        with mock.patch.object(scrub, "RULES_FILE", self.root / "absent" / "rules.toml"):
            self.assertEqual(scrub.private_rules(), {})
        with mock.patch.object(scrub, "RULES_FILE", self.root):  # there, and not a file
            self.assertIn(str(self.root), self.refused())


@unittest.skipUnless(shutil.which("git"), "git is not installed")
class RepositoryTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name).resolve()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.com")
        self.git("config", "commit.gpgsign", "false")
        self.git("config", "core.hooksPath", ".git/hooks")

    def tearDown(self):
        self.temporary.cleanup()

    def git(self, *args, stdin=None):
        return subprocess.run(
            ["git", "-C", str(self.root), *args],
            check=True,
            capture_output=True,
            text=True,
            input=stdin,
        ).stdout

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def run_tool(self, *args):
        return scrub.main(["--root", str(self.root), *args])

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-q", "--no-verify", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD").strip()

    def test_staged_changes(self):
        self.write("ok.txt", "fine\n")
        self.git("add", "-A")
        self.assertEqual(self.run_tool("staged"), 0)
        self.write("notes.txt", f"build in {DRIVE}\n")
        self.write(".local/run.log", "output\n")
        self.git("add", "-A", "--force")
        self.assertEqual(self.run_tool("staged"), 1)

    def test_range_checks_messages_and_diffs(self):
        base = self.commit("Start")
        self.write("a.txt", "clean\n")
        self.commit("Add a clean file")
        self.assertEqual(self.run_tool("range", f"{base}..HEAD"), 0)
        self.write("b.txt", "clean too\n")
        self.commit(f"Add b\n\n{TRAILER}\n")
        self.assertEqual(self.run_tool("range", f"{base}..HEAD"), 1)

    def test_range_checks_who_made_each_commit_merges_included(self):
        base = self.commit("Start")
        self.git("checkout", "-q", "-b", "topic")
        self.write("notes.txt", f"build in {DRIVE}\n")
        topic = self.commit("Add notes")
        self.git("checkout", "-q", "main")
        self.git("-c", f"user.email={MAIL}", "merge", "-q", "--no-ff", "-m", "Merge topic", "topic")
        merge = self.git("rev-parse", "HEAD").strip()
        found = [(f.where, f.category) for f in scrub.check_range(self.root, [f"{base}..HEAD"], rules())]
        self.assertEqual(
            found,
            [
                (f"{topic[:10]} notes.txt:1", "local-path"),  # once: a merge's diff is not checked again
                (f"{merge[:10]} author", "personal-data"),
                (f"{merge[:10]} committer", "personal-data"),
            ],
        )
        self.assertEqual(self.run_tool("range", f"{topic}..HEAD"), 1)

    def test_an_author_the_rules_do_not_credit(self):
        base = self.commit("Start")
        self.write("a.txt", "clean\n")
        self.git("add", "-A")
        self.git("commit", "-q", "--no-verify", "--author", "Examplebot <bot@example.com>", "-m", "Add a")
        named = rules(credited=scrub.credited_pattern(["examplebot"]))
        found = scrub.check_range(self.root, [f"{base}..HEAD"], named)
        self.assertEqual([(f.where.split()[1], f.category) for f in found], [("author", "attribution")])
        self.assertEqual(scrub.check_range(self.root, [f"{base}..HEAD"], rules()), [])

    def test_the_identity_is_checked_at_the_commit(self):
        self.assertEqual(scrub.check_identities(self.root, rules()), [])
        self.git("config", "user.email", MAIL)
        found = scrub.check_identities(self.root, rules())
        self.assertEqual([(f.where, f.category) for f in found],
                         [("the commit's author", "personal-data"), ("the commit's committer", "personal-data")])

    def test_message_file_ignores_git_comments(self):
        message = self.root / "MSG"
        message.write_text(f"Fix it\n# {TRAILER}\n", encoding="utf-8")
        self.assertEqual(self.run_tool("message", str(message)), 0)
        message.write_text(f"Fix it\n\n{TRAILER}\n", encoding="utf-8")
        self.assertEqual(self.run_tool("message", str(message)), 1)

    def test_tree_and_settings(self):
        self.write("shared/NOTES.md", "shared rules\n")
        self.write("orthrus.toml", '[scrub]\ndeny-paths = ["**/NOTES.md"]\nallow-paths = ["shared/**"]\n')
        self.commit("Add shared rules")
        self.assertEqual(self.run_tool("tree"), 0)
        self.write(".local/scrub-terms.txt", "Zed\n")
        self.write("doc.md", "Ask Zed.\n")
        self.commit("Add doc")
        self.assertEqual(self.run_tool("tree"), 1)

    def test_tree_reads_coloured_logs_and_latin_1_but_not_noise(self):
        (self.root / "build.txt").write_bytes(f"\x1b[32mok\x1b[0m built in {HOME}\n".encode())
        (self.root / "latin1.txt").write_bytes(f"# Müller\nmail {MAIL}\n".encode("latin-1"))
        noise = b"\x01\x02\x8fy\x1aF7z" * 100 + f" {MAIL} ".encode()
        (self.root / "noise.dat").write_bytes(noise)
        self.commit("Add a log, a text and noise")
        found = scrub.check_tree(self.root, rules())
        self.assertEqual(
            [(f.where, f.category) for f in found],
            [("build.txt:1", "local-path"), ("latin1.txt:2", "personal-data")],
        )

    def test_pre_push_checks_only_unpushed_commits(self):
        base = self.commit("Start")
        self.write("b.txt", "x\n")
        bad = self.commit(f"Add b\n\n{TRAILER}\n")
        zero = "0" * 40
        findings = scrub.pre_push(
            self.root, f"refs/heads/main {bad} refs/heads/main {base}\n", rules()
        )
        self.assertEqual(categories(findings), ["attribution"])
        self.assertEqual(
            scrub.pre_push(self.root, f"refs/heads/main {base} refs/heads/main {base}\n", rules()),
            [],
        )
        self.assertEqual(
            scrub.pre_push(self.root, f"(delete) {zero} refs/heads/old {base}\n", rules()), []
        )
        findings = scrub.pre_push(
            self.root, f"refs/heads/main {bad} refs/heads/main {zero}\n", rules()
        )
        self.assertEqual(categories(findings), ["attribution"])
        for source in ("HEAD@{0 seconds ago}", ":/Add b"):  # what the person typed, spaces and all
            findings = scrub.pre_push(self.root, f"{source} {bad} refs/heads/x {base}\n", rules())
            self.assertEqual(categories(findings), ["attribution"])
        for line in ("words", f"x {bad} refs/heads/x", f"x {bad} refs/heads/x HEAD"):
            self.assertEqual(categories(scrub.pre_push(self.root, line + "\n", rules())), ["unread-push"])
        self.assertEqual(scrub.pre_push(self.root, "\n", rules()), [])

    @unittest.skipIf(sys.platform == "win32", "the hook test runs the shell script directly")
    def test_installed_hooks_block_a_bad_commit(self):
        self.assertEqual(self.run_tool("install"), 0)
        self.assertEqual(self.run_tool("install"), 0)  # reinstalling over its own hooks is fine
        environment = dict(os.environ)
        source = str(Path(scrub.__file__).resolve().parents[1])
        environment["PYTHONPATH"] = source + os.pathsep + environment.get("PYTHONPATH", "")
        self.write("a.txt", "clean\n")
        self.git("add", "-A")
        result = subprocess.run(
            ["git", "-C", str(self.root), "commit", "-q", "-m", f"Add a\n\n{TRAILER}\n"],
            capture_output=True,
            text=True,
            env=environment,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("attribution", result.stderr)
        result = subprocess.run(
            ["git", "-C", str(self.root), "commit", "-q", "-m", "Add a"],
            capture_output=True,
            text=True,
            env=environment,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_install_refuses_to_replace_a_foreign_hook(self):
        hooks = self.root / ".git" / "hooks"
        hooks.mkdir(parents=True, exist_ok=True)
        (hooks / "pre-commit").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.assertEqual(self.run_tool("install"), 2)
        self.assertEqual(self.run_tool("install", "--force"), 0)


if __name__ == "__main__":
    unittest.main()
