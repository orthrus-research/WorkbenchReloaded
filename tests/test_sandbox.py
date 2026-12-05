"""ci.sandbox-run: a commit from outside checked by its base's checks in a throwaway container, and the egress proxy
that is its only way out. The run itself is tested twice: with a stand-in for docker that runs the container's inside
on this machine (the base's rules, the verdict and where it is kept), and, where docker and Workbench's image are on
the machine, for real, with a check that tries every way out and must find each one closed."""

import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import REPO  # noqa: E402

for folder in ("modules/tools", "modules/build", "modules/lab", "modules/ci", "host"):
    sys.path.insert(0, str(REPO / folder))

from wb_ci import egress, sandbox  # noqa: E402

REAL_RUN = subprocess.run


def git(cwd, *args):
    return REAL_RUN(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=cwd, check=True,
                    capture_output=True, text=True).stdout.strip()


# The base's rules: `strict` fails when the tree carries bad.txt.
BASE_JOBS = """
[settings]
name = "demo"

[workflows]
ci = ["strict", "lf"]

[jobs.strict]
steps = [{ name = "no bad file", run = ["{python}", "-c", "import pathlib, sys; sys.exit(3 if pathlib.Path('bad.txt').exists() else 0)"] }]

[jobs.lf]
steps = [{ name = "committed bytes", run = ["{python}", "-c", "import pathlib, sys; sys.exit(3 if chr(13).encode() in pathlib.Path('README.md').read_bytes() else 0)"] }]

[jobs.big]
memory = 12
steps = [{ name = "a check that declares 12 GB", run = ["{python}", "-c", "pass"] }]

[jobs.gradle-build]
steps = [{ name = "build", run = ["{gradle}", "build"] }]

[jobs.native]
on = "host"
steps = [{ name = "native", run = ["{python}", "-c", "pass"] }]
"""

# What a pull request would like to be judged by instead: nothing.
LENIENT_JOBS = """
[settings]
name = "demo"

[workflows]
ci = ["strict"]

[jobs.strict]
steps = [{ name = "anything goes", run = ["{python}", "-c", "pass"] }]
"""


class EgressRules(unittest.TestCase):
    def test_a_host_is_allowed_by_name_or_under_a_dotted_domain(self):
        hosts = ["repo.maven.apache.org", ".gradle.org"]
        self.assertTrue(egress.host_allowed("repo.maven.apache.org", hosts))
        self.assertTrue(egress.host_allowed("REPO.maven.apache.org.", hosts))
        self.assertTrue(egress.host_allowed("services.gradle.org", hosts))
        self.assertTrue(egress.host_allowed("gradle.org", hosts))
        self.assertFalse(egress.host_allowed("evilgradle.org", hosts))
        self.assertFalse(egress.host_allowed("maven.apache.org", hosts))
        self.assertFalse(egress.host_allowed("", hosts))
        self.assertFalse(egress.host_allowed("anything", []))

    def test_only_public_addresses_pass(self):
        self.assertTrue(egress.all_public(["151.101.1.1", "2606:4700::1111"]))
        for private in (["127.0.0.1"], ["10.0.0.5"], ["192.168.65.254"], ["172.17.0.1"], ["169.254.169.254"],
                        ["::1"], ["fd00::1"], ["151.101.1.1", "192.168.1.1"], [], ["not-an-address"]):
            self.assertFalse(egress.all_public(private), private)


class EgressProxy(unittest.TestCase):
    """The proxy on loopback, with a resolver the test controls."""

    def setUp(self):
        self.loop = asyncio.new_event_loop()
        self.names = {"denied.test": ["151.101.1.1"], "local.test": ["127.0.0.1"], "up.test": ["127.0.0.1"]}
        self.upstream_port = None

        async def resolver(host, port):
            if host not in self.names:
                raise OSError("no such name")
            return self.names[host]

        async def start():
            self.server = await egress.serve(["local.test", "up.test", ".allowed.test"], "127.0.0.1", 0, resolver)
            return self.server.sockets[0].getsockname()[1]

        self.port = self.loop.run_until_complete(start())
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        async def close():
            self.server.close()
            await self.server.wait_closed()
            tasks = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        asyncio.run_coroutine_threadsafe(close(), self.loop).result(10)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(5)
        self.loop.close()

    def ask(self, request: bytes) -> str:
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as s:
            s.sendall(request)
            data = b""
            while b"\r\n" not in data:
                chunk = s.recv(1024)
                if not chunk:
                    break
                data += chunk
            return data.decode("latin-1").split("\r\n")[0]

    def test_a_host_not_on_the_list_is_refused(self):
        line = self.ask(b"CONNECT denied.test:443 HTTP/1.1\r\nHost: denied.test:443\r\n\r\n")
        self.assertIn("403", line)
        self.assertIn("403", self.ask(b"GET http://denied.test/ HTTP/1.1\r\nHost: denied.test\r\n\r\n"))

    def test_a_listed_name_that_resolves_to_a_private_address_is_refused(self):
        self.assertIn("403", self.ask(b"CONNECT local.test:443 HTTP/1.1\r\n\r\n"))

    def test_only_port_443_is_tunnelled(self):
        self.assertIn("403", self.ask(b"CONNECT local.test:22 HTTP/1.1\r\n\r\n"))

    def test_what_is_not_a_proxy_request_is_refused(self):
        self.assertIn("400", self.ask(b"GET /local HTTP/1.1\r\n\r\n"))
        self.assertIn("400", self.ask(b"garbage\r\n\r\n"))

    def test_an_allowed_public_host_is_tunnelled_to_the_address_that_was_checked(self):
        upstream = socket.socket()
        upstream.bind(("127.0.0.1", 0))
        upstream.listen(1)
        port = upstream.getsockname()[1]

        def echo():
            conn, _ = upstream.accept()
            with conn:
                conn.sendall(b"hello from upstream")

        threading.Thread(target=echo, daemon=True).start()
        with mock.patch.object(egress, "all_public", return_value=True):
            # the tunnel is to port 443 only, so the upstream listens there in the proxy's eyes: map it
            original = asyncio.open_connection

            async def to_upstream(host, p, **kw):
                return await original(host, port, **kw)

            with mock.patch.object(egress.asyncio, "open_connection", to_upstream):
                with socket.create_connection(("127.0.0.1", self.port), timeout=5) as s:
                    s.sendall(b"CONNECT up.test:443 HTTP/1.1\r\n\r\n")
                    data = b""
                    while b"hello from upstream" not in data:
                        chunk = s.recv(1024)
                        if not chunk:
                            break
                        data += chunk
        upstream.close()
        self.assertIn(b"200 Connection established", data)
        self.assertIn(b"hello from upstream", data)


    def test_an_address_that_does_not_answer_gives_way_to_the_next_one_checked(self):
        # The name has an address this network cannot reach (IPv6, which a container bridge often has no route for)
        # and one it can: the tunnel goes through the one that answers, whichever the resolver listed first.
        self.names["up.test"] = ["2001:db8::1", "127.0.0.1"]
        upstream = socket.socket()
        upstream.bind(("127.0.0.1", 0))
        upstream.listen(1)
        port = upstream.getsockname()[1]
        tried = []

        def echo():
            conn, _ = upstream.accept()
            with conn:
                conn.sendall(b"hello from upstream")

        threading.Thread(target=echo, daemon=True).start()
        original = asyncio.open_connection

        async def to_upstream(host, p, **kw):
            tried.append(host)
            if host == "2001:db8::1":
                raise OSError("Network is unreachable")
            return await original(host, port, **kw)

        with mock.patch.object(egress, "all_public", return_value=True), \
                mock.patch.object(egress.asyncio, "open_connection", to_upstream):
            with socket.create_connection(("127.0.0.1", self.port), timeout=5) as s:
                s.sendall(b"CONNECT up.test:443 HTTP/1.1\r\n\r\n")
                data = b""
                while b"hello from upstream" not in data:
                    chunk = s.recv(1024)
                    if not chunk:
                        break
                    data += chunk
        upstream.close()
        self.assertIn(b"200 Connection established", data)
        self.assertEqual(tried, ["127.0.0.1"], "IPv4 is tried first, so the unreachable address is never waited on")

    def test_every_address_failing_is_a_bad_gateway(self):
        self.names["up.test"] = ["2001:db8::1", "2001:db8::2"]

        async def refuse(host, p, **kw):
            raise OSError("Network is unreachable")

        with mock.patch.object(egress, "all_public", return_value=True), \
                mock.patch.object(egress.asyncio, "open_connection", refuse):
            self.assertIn("502", self.ask(b"CONNECT up.test:443 HTTP/1.1\r\n\r\n"))


class EgressOrder(unittest.TestCase):
    def test_ipv4_addresses_are_tried_before_ipv6_each_in_the_resolvers_order(self):
        self.assertEqual(egress.connection_order(["2600::1", "50.0.0.2", "2606::3", "104.0.0.4"]),
                         ["50.0.0.2", "104.0.0.4", "2600::1", "2606::3"])
        self.assertEqual(egress.connection_order(["fe80::1%eth0", "10.0.0.1"]), ["10.0.0.1", "fe80::1%eth0"])


class GitFailures(unittest.TestCase):
    """A git that fails says how: its exit code, or the signal that ended it, and the base's jobs file is "missing"
    only when git says the path is not in the commit; any other failure is tried again, then the machine's problem."""

    def test_an_exit_code_reads_as_a_person_would(self):
        self.assertEqual(sandbox.ci.exit_text(128), "exit 128")
        self.assertEqual(sandbox.ci.exit_text(-9), "ended by SIGKILL")
        self.assertEqual(sandbox.ci.exit_text(-200), "ended by signal 200")
        self.assertEqual(sandbox.ci.exit_text(None), "no exit code")

    def test_a_sandbox_git_failure_names_its_exit_code_and_is_not_run_again(self):
        from wb_core.module import EnvironmentProblem
        said = subprocess.CompletedProcess(["git"], 128, "", "fatal: bad revision 'nope'")
        with mock.patch.object(sandbox.subprocess, "run", return_value=said) as run:
            with self.assertRaises(EnvironmentProblem) as caught:
                sandbox._git(None, ["--git-dir", "/m", "rev-parse", "nope"])
        self.assertEqual(run.call_count, 1)
        self.assertEqual(str(caught.exception), "git rev-parse failed (exit 128): fatal: bad revision 'nope'")
        # Killed without a word (out of memory, say): said as such, and not taken for a start that failed.
        killed = subprocess.CompletedProcess(["git"], -9, "", "")
        with mock.patch.object(sandbox.subprocess, "run", return_value=killed) as run:
            with self.assertRaises(EnvironmentProblem) as caught:
                sandbox._git(None, ["rev-parse", "HEAD"])
        self.assertEqual(run.call_count, 1)
        self.assertEqual(str(caught.exception), "git rev-parse failed (ended by SIGKILL), with no output")

    def test_a_docker_failure_names_its_exit_code_and_is_not_run_again(self):
        from types import SimpleNamespace
        from wb_core.module import EnvironmentProblem
        ctx = SimpleNamespace(log=SimpleNamespace(info=lambda *a, **k: None))
        said = subprocess.CompletedProcess(["docker"], 1, "", "Error response from daemon: no space left on device")
        with mock.patch.object(sandbox, "_run_docker", return_value=said) as run:
            with self.assertRaises(EnvironmentProblem) as caught:
                sandbox._docker(ctx, ["volume", "create", "v"])
        self.assertEqual(run.call_count, 1)
        self.assertEqual(str(caught.exception), "docker volume create failed (exit 1): Error response from daemon: "
                                                "no space left on device")

    def fake(self, *answers):
        calls = []

        def run(cmd, **kwargs):
            calls.append(cmd)
            code, out, err = answers[min(len(calls), len(answers)) - 1]
            return subprocess.CompletedProcess(cmd, code, out, err)
        return run, calls

    def test_a_path_the_commit_does_not_have_is_missing_at_once(self):
        run, calls = self.fake((128, b"", b"fatal: path 'project.toml' does not exist in 'abc'"))
        self.assertIsNone(sandbox.read_base_file(Path("m.git"), "a" * 40, "project.toml", run=run))
        self.assertEqual(len(calls), 1)

    def test_a_failure_that_passes_is_tried_again(self):
        run, calls = self.fake((3221225794, b"", b""), (0, b"[jobs]\n", b""))
        with mock.patch.object(sandbox.time, "sleep"):
            self.assertEqual(sandbox.read_base_file(Path("m.git"), "a" * 40, "actions.toml", run=run), b"[jobs]\n")
        self.assertEqual(len(calls), 2)

    def test_a_failure_that_stays_is_the_machines_problem_with_gits_words_not_a_missing_file(self):
        from wb_core.module import EnvironmentProblem
        run, calls = self.fake((128, b"", b"fatal: unable to read 1234abcd"))
        with mock.patch.object(sandbox.time, "sleep"), self.assertRaises(EnvironmentProblem) as caught:
            sandbox.read_base_file(Path("m.git"), "a" * 40, "actions.toml", run=run)
        self.assertEqual(len(calls), 3)
        self.assertIn("exit 128", str(caught.exception))
        self.assertIn("unable to read", str(caught.exception))


class PosixFailures(unittest.TestCase):
    """A negative return code is the signal that ended the process: it is said by name, and a git or docker killed
    without a word is not run again."""

    def test_a_signal_reads_by_its_name(self):
        self.assertEqual(sandbox.ci.exit_text(-9), "ended by SIGKILL")
        self.assertEqual(sandbox.ci.exit_text(-15), "ended by SIGTERM")
        self.assertEqual(sandbox.ci.exit_text(-200), "ended by signal 200")
        self.assertEqual(sandbox.ci.exit_text(128), "exit 128")
        self.assertEqual(sandbox.ci.exit_text(3221225794), "exit 3221225794")  # a large code is only a number

    def test_a_killed_git_or_docker_runs_once(self):
        from types import SimpleNamespace
        from wb_core.module import EnvironmentProblem
        killed = subprocess.CompletedProcess(["git"], -9, "", "")
        with mock.patch.object(sandbox.time, "sleep"), \
                mock.patch.object(sandbox.subprocess, "run", return_value=killed) as run:
            with self.assertRaises(EnvironmentProblem) as caught:
                sandbox._git(None, ["rev-parse", "HEAD"])
        self.assertEqual(run.call_count, 1)
        self.assertEqual(str(caught.exception), "git rev-parse failed (ended by SIGKILL), with no output")
        ctx = SimpleNamespace(log=SimpleNamespace(info=lambda *a, **k: None))
        with mock.patch.object(sandbox.time, "sleep"), \
                mock.patch.object(sandbox, "_run_docker", return_value=killed) as run:
            with self.assertRaises(EnvironmentProblem):
                sandbox._docker(ctx, ["volume", "create", "v"])
        self.assertEqual(run.call_count, 1)


class Verdicts(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix="wb-verdict-"))
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.path = self.folder / "document.json"

    def write(self, value):
        self.path.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")

    def test_the_document_is_read_strictly_and_only_for_the_targets(self):
        self.write({"status": "ok", "result": {"jobs": {"a": {"status": "passed"}, "b": {"status": "weird"},
                                                        "extra": {"status": "passed"}}}})
        read = sandbox.read_document(self.path, ["a", "b", "c"])
        self.assertEqual(read["status"], "ok")
        self.assertEqual(read["checks"], {"a": "passed", "b": "missing", "c": "missing"})

    def test_no_document_bad_json_a_non_object_or_an_oversized_one_is_no_pass(self):
        self.assertEqual(sandbox.read_document(self.path, ["a"])["status"], "missing")
        self.write("{not json")
        self.assertEqual(sandbox.read_document(self.path, ["a"])["status"], "invalid")
        self.write([1, 2])
        self.assertEqual(sandbox.read_document(self.path, ["a"])["status"], "invalid")
        self.write({"status": "ok", "result": {"jobs": {"a": {"status": "passed"}}}})
        with mock.patch.object(sandbox, "DOCUMENT_LIMIT", 10):
            self.assertEqual(sandbox.read_document(self.path, ["a"])["status"], "invalid")
        self.write({"status": "made-up", "result": {"jobs": {"a": {"status": "passed"}}}})
        self.assertEqual(sandbox.read_document(self.path, ["a"])["status"], "invalid")

    def test_the_worse_of_the_document_and_the_exit_code_wins(self):
        good = {"status": "ok", "checks": {"a": "passed"}}
        self.assertEqual(sandbox.judge(good, 0, False), (True, []))
        self.assertFalse(sandbox.judge(good, 1, False)[0])          # the container says no
        self.assertFalse(sandbox.judge(good, None, True)[0])        # it ran out of time
        self.assertFalse(sandbox.judge({**good, "status": "finding"}, 0, False)[0])
        self.assertEqual(sandbox.judge({"status": "ok", "checks": {"a": "passed", "b": "skipped"}}, 0, False),
                         (False, ["b"]))

    def test_refused_hosts_are_read_from_the_proxy_lines_alone(self):
        log = "\n".join(["egress: listening on 0.0.0.0:3128", json.dumps({"verdict": "allowed", "host": "a", "port": 443}),
                         json.dumps({"verdict": "refused", "host": "b.test", "port": 443}), "noise {",
                         json.dumps({"verdict": "refused", "host": "b.test", "port": 443}), "[1]"])
        self.assertEqual(sandbox.refused_hosts(log), ["b.test:443"])

    def test_a_document_that_is_a_link_is_not_followed(self):
        secret = self.folder / "elsewhere.json"
        secret.write_text(json.dumps({"status": "ok", "result": {"jobs": {"a": {"status": "passed"}}}}), encoding="utf-8")
        try:
            os.symlink(secret, self.path)
        except (OSError, NotImplementedError):
            self.skipTest("this machine cannot make a link without privileges")
        self.assertEqual(sandbox.read_document(self.path, ["a"])["status"], "invalid")


class Logs(unittest.TestCase):
    """The run's logs leave the container's folder as untrusted files: regular files only, each and all bounded."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="wb-logs-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.source, self.target = self.root / "runs", self.root / "kept"
        (self.source / "job").mkdir(parents=True)

    def test_a_long_log_keeps_its_end_and_the_total_is_bounded(self):
        (self.source / "job" / "01.log").write_bytes(b"a" * 100 + b"THE END")
        (self.source / "job" / "02.log").write_bytes(b"b" * 50)
        (self.source / "job" / "03.log").write_bytes(b"c" * 50)
        done = sandbox.copy_logs(self.source, self.target, file_limit=20, total_limit=45)
        self.assertEqual((self.target / "job" / "01.log").read_bytes(), b"a" * 13 + b"THE END")
        self.assertEqual(done["copied"], 2)
        self.assertEqual(done["bytes"], 40)
        self.assertEqual(len(done["skipped"]), 1)
        self.assertIn("over the logs' limit", done["skipped"][0])

    def test_a_link_is_skipped_never_followed(self):
        host_file = self.root / "host-secret.txt"
        host_file.write_text("a file of this machine's", encoding="utf-8")
        try:
            os.symlink(host_file, self.source / "job" / "01.log")
            os.symlink(self.root, self.source / "job" / "folder", target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("this machine cannot make a link without privileges")
        done = sandbox.copy_logs(self.source, self.target)
        self.assertEqual(done["copied"], 0)
        self.assertFalse((self.target / "job" / "01.log").exists())
        self.assertFalse((self.target / "job" / "folder").exists())


class ContainerShape(unittest.TestCase):
    def test_the_container_gets_five_mounts_no_capabilities_and_an_internal_network(self):
        args = sandbox.container_args(name="box", network="wb-sandbox-j1", image="img", release=Path("/rel"),
                                      tree_volume="wb-sandbox-tree-j1", project_dir="demo",
                                      jobs=Path("/w/jobs/actions.toml"), out=Path("/w/out"),
                                      home_volume="wb-sandbox-home-j1", proxy="wb-sandbox-proxy-j1", jdk="25",
                                      memory_gb=6, cpus=2, targets=["strict"], requirements=[], keep_going=False)
        text = " ".join(args)
        mounts = [args[i + 1] for i, a in enumerate(args) if a == "--mount"]
        self.assertEqual(len(mounts), 5)
        self.assertIn("type=volume,source=wb-sandbox-tree-j1,target=/work/demo", mounts)
        self.assertIn("type=volume,source=wb-sandbox-home-j1,target=/sandbox/home", mounts)
        self.assertEqual(sorted(m.split("target=")[1].split(",")[0] for m in mounts),
                         ["/jobs", "/opt/wb/release", "/out", "/sandbox/home", "/work/demo"])
        self.assertTrue(all(m.endswith(",readonly") for m in mounts if "/jobs" in m or "/opt/wb/release" in m))
        for forbidden in ("docker.sock", "/etc/wb", "/run/secrets", "/var/lib/wb", "/mnt/out", "/mnt/projects",
                          "--privileged", "-v ", "--volume"):
            self.assertNotIn(forbidden, text)
        for wanted in (["--cap-drop", "ALL"], ["--security-opt", "no-new-privileges"], ["--user", "65534:65534"],
                       ["--network", "wb-sandbox-j1"], ["--memory", "6g"], ["--memory-swap", "6g"], ["--cpus", "2"]):
            self.assertIn(wanted, [args[i:i + 2] for i in range(len(args) - 1)])
        self.assertIn("--read-only", args)
        self.assertIn("--no-healthcheck", args)
        self.assertIn("HTTPS_PROXY=http://wb-sandbox-proxy-j1:3128", args)
        self.assertIn("JAVA_HOME=/opt/jdk/25", args)

    def test_the_volumes_are_filled_with_no_network_by_root_only_to_hand_them_to_nobody(self):
        args = sandbox.populate_args(image="img", clone=Path("/w/tree/demo"), tree_volume="tv", home_volume="hv",
                                     out=Path("/w/out"))
        pairs = [args[i:i + 2] for i in range(len(args) - 1)]
        for wanted in (["--network", "none"], ["--user", "0:0"], ["--cap-drop", "ALL"],
                       ["--security-opt", "no-new-privileges"]):
            self.assertIn(wanted, pairs)
        self.assertEqual(sorted(args[i + 1] for i, a in enumerate(args) if a == "--cap-add"),
                         ["CHOWN", "DAC_OVERRIDE", "FOWNER"])
        self.assertEqual([args[i + 1] for i, a in enumerate(args) if a == "--mount"],
                         [f"type=bind,source={Path('/w/tree/demo')},target=/src,readonly", "type=volume,source=tv,target=/tree",
                          "type=volume,source=hv,target=/home", f"type=bind,source={Path('/w/out')},target=/out"])
        self.assertEqual(args[-1], "cp -a /src/. /tree/ && chown -hR 65534:65534 /tree /home && "
                                   "(chown 65534:65534 /out 2>/dev/null || true)")
        self.assertEqual(sandbox.volume_names("j1"), ("wb-sandbox-tree-j1", "wb-sandbox-home-j1"))

    def test_the_runs_docker_names_are_dns_labels_whatever_the_jobs_id(self):
        import re
        label = sandbox.dns_label("j_01M8SRK04E1JN6FFFTHZX9")
        self.assertEqual(label, "j-01m8srk04e1jn6fffthzx9")
        host = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
        for job in ("j_01M8SRK04E1JN6FFFTHZX9", "UPPER", "a..b__c", "x" * 90, "___"):
            self.assertRegex(f"wb-sandbox-proxy-{sandbox.dns_label(job)}", host, job)


    def test_the_runs_network_is_internal_and_gives_this_machine_no_address(self):
        self.assertEqual(sandbox.network_args("wb-sandbox-j1"),
                         ["network", "create", "--internal", "--opt",
                          "com.docker.network.bridge.gateway_mode_ipv4=isolated", "wb-sandbox-j1"])

    def test_the_networks_gateway_is_read_from_its_json_and_what_cannot_be_read_counts_as_one(self):
        self.assertEqual(sandbox.network_gateway('[{"Subnet":"172.18.0.0/16","IPRange":"","Gateway":""}]\n'), "")
        self.assertEqual(sandbox.network_gateway('[{"Subnet":"172.18.0.0/16","Gateway":"172.18.0.1"}]'), "172.18.0.1")
        for odd in ("invalid IP", "", "null", "{}"):
            self.assertTrue(sandbox.network_gateway(odd).startswith("unreadable"), odd)

    def test_every_mount_names_its_host_folder_by_its_absolute_path(self):
        work = Path("/var/lib/wb-sandbox/work")
        common = dict(name="box", network="n", image="img", project_dir="demo", proxy="p", jdk="", memory_gb=1, cpus=1,
                      targets=["strict"], requirements=[], keep_going=False)
        args = sandbox.container_args(release=Path("/opt/wb/release"), tree_volume="tv",
                                      jobs=work / "jobs" / "actions.toml", out=work / "out", home_volume="hv",
                                      **common)
        sources = sorted(args[i + 1].split("source=")[1].split(",")[0] for i, a in enumerate(args)
                         if a == "--mount" and args[i + 1].startswith("type=bind"))
        self.assertEqual(sources, ["/opt/wb/release", "/var/lib/wb-sandbox/work/jobs", "/var/lib/wb-sandbox/work/out"])
        filled = sandbox.populate_args(image="img", clone=work / "tree" / "demo", tree_volume="tv", home_volume="hv",
                                       out=work / "out")
        self.assertIn("type=bind,source=/var/lib/wb-sandbox/work/tree/demo,target=/src,readonly", filled)

    def test_the_engines_cli_is_dockers_or_podmans(self):
        from wb import deployment
        found = {"docker": "/usr/bin/docker", "podman": "/usr/bin/podman"}
        folder = Path(tempfile.mkdtemp(prefix="wb-engine-"))  # a config of the test's own: the CLI follows the config
        self.addCleanup(shutil.rmtree, folder, True)
        with mock.patch.dict(os.environ, {"WB_CONFIG": str(folder)}, clear=True), \
                mock.patch.object(deployment.shutil, "which", side_effect=found.get):
            self.assertEqual(sandbox._docker_command(), ["docker"])
            found.pop("docker")
            self.assertEqual(sandbox._docker_command(), ["podman"])
            (folder / "workbench.toml").write_text("[core.deployment]\nengine = 'docker-rootless'\n", encoding="utf-8")
            self.assertEqual(sandbox._docker_command(), ["docker"])  # the engine the config names
            with mock.patch.dict(os.environ, {"WB_ENGINE": "podman"}):
                self.assertEqual(sandbox._docker_command(), ["podman"])  # the environment wins


class SetInputsForGradle(unittest.TestCase):
    """A {gradle} check's set inputs: only the Store files the base's [uses] reads, each checked, the set's Gradle,
    JDKs and plugins, all read-only, on this machine's set revision."""

    MOD = "a" * 64
    HELD = "b" * 64
    THIRD = "c" * 64

    def doc(self):
        return {"schema": 1,
                "projects": {"lib": {"commit": "1" * 40, "artifacts": {
                    "mod": {"sha256": self.MOD, "file": "lib.jar"},
                    "sources": {"sha256": "d" * 64, "file": "lib-sources.jar"}}},
                    "private": {"commit": "2" * 40, "artifacts": {"mod": {"sha256": "e" * 64, "file": "secret.jar"}}}},
                "holds": {"lib:mod@demo": {"commit": "3" * 40, "artifacts": {"mod": {"sha256": self.HELD,
                                                                                      "file": "lib-held.jar"}}}},
                "third": {"gson": {"module": "com.google.code.gson:gson:2.10"},
                          "blob": {"sha256": self.THIRD, "file": "blob.zip"}},
                "platform": {"gradle": {"version": "9.8.1"},
                             "jdk": {"26": {"build": "26.0.2.1+1"}}}}

    def test_only_what_the_bases_uses_reads_and_a_hold_for_this_consumer_in_a_lines_place(self):
        files = sandbox.set_files(self.doc(), {"lib": {"artifacts": ["mod"]}, "gson": "compile", "blob": "compile"},
                                  "demo")
        self.assertEqual(files, sorted([("lib mod", self.HELD, "lib-held.jar"), ("blob", self.THIRD, "blob.zip")]))
        everything = sandbox.set_files(self.doc(), {"lib": "compile"}, "other")
        self.assertEqual({f for _, _, f in everything}, {"lib.jar", "lib-sources.jar"},
                         "another consumer gets the line, never the hold, and nothing of a project it does not use")
        bad = self.doc()
        bad["projects"]["lib"]["artifacts"]["mod"]["file"] = "../../etc/passwd"
        self.assertEqual(sandbox.set_files(bad, {"lib": {"artifacts": ["mod"]}}, "nobody"), [])

    def test_a_gradle_step_is_found_after_the_engine_has_loaded_the_jobs_file(self):
        # The engine writes {gradle} as {python} {env.WB_GRADLE} when it loads a jobs file, in a list step and a
        # table's run alike: what decides whether a check gets the set's inputs must look for that.
        folder = Path(tempfile.mkdtemp(prefix="wb-gradle-steps-"))
        self.addCleanup(shutil.rmtree, folder, True)
        (folder / "project.toml").write_text(
            'schema = 1\ngate = ["listed"]\n\n[project]\nname = "g"\n\n'
            '[checks.listed]\nsteps = [["{gradle}", "build"]]\n\n'
            '[checks.tabled]\nsteps = [{ name = "gradle", run = ["{gradle}", "build"], cwd = "sub" }]\n\n'
            '[checks.plain]\nsteps = [["{python}", "-c", "pass"]]\n', encoding="utf-8")
        config = sandbox.ci.engine.load(folder, folder / "project.toml")
        self.assertEqual(sandbox.uses_gradle(config, ["listed", "tabled", "plain"]), ["listed", "tabled"])

    def test_the_launcher_names_only_the_runs_set_mounts(self):
        args = sandbox.launcher_args("/set/gradle/bin/gradle", ["/set/jdks/x"])
        self.assertEqual(args[:2], ["sh", "/set/gradle/bin/gradle"])
        self.assertIn("-Pset.dir=/set/export", args)
        self.assertIn("-Pset.store=/set/store", args)
        self.assertIn("-Pset.exact=true", args)
        self.assertIn("-Porg.gradle.java.installations.paths=/set/jdks/x", args)

    def store(self):
        import hashlib
        root = Path(tempfile.mkdtemp(prefix="wb-set-inputs-"))
        self.addCleanup(shutil.rmtree, root, True)
        store, sets = root / "store", root / "sets"
        revision = "f" * 40
        (sets / revision).mkdir(parents=True)
        doc = self.doc()
        body = b"the lib, held"
        doc["holds"]["lib:mod@demo"]["artifacts"]["mod"]["sha256"] = hashlib.sha256(body).hexdigest()
        (sets / revision / "set.json").write_text(json.dumps(doc), encoding="utf-8")
        held = store / "files" / hashlib.sha256(body).hexdigest() / "lib-held.jar"
        held.parent.mkdir(parents=True)
        held.write_bytes(body)
        (store / "gradle" / "9.8.1" / "gradle-9.8.1" / "bin").mkdir(parents=True)
        (store / "gradle" / "9.8.1" / "gradle-9.8.1" / "bin" / "gradle").write_text("#!/bin/sh\n", encoding="utf-8")
        (store / "jdks" / "26.0.2.1+1" / "linux" / "jdk-26" / "bin").mkdir(parents=True)
        (store / "plugins" / "set").mkdir(parents=True)
        (store / "passes").mkdir(parents=True)
        work, jobs = root / "work", root / "work" / "jobs"
        jobs.mkdir(parents=True)
        return store, sets, revision, work, jobs, held

    def test_the_runs_store_holds_only_its_files_and_every_mount_is_one_of_the_sets(self):
        store, sets, revision, work, jobs, held = self.store()
        inputs = sandbox.prepare_set_inputs(store=store, sets=sets, revision=revision,
                                            uses={"lib": {"artifacts": ["mod"]}}, consumer="demo", work=work,
                                            jobs_dir=jobs)
        targets = [t for _, t in inputs.mounts]
        self.assertEqual(targets[0], "/set/store")
        self.assertIn("/set/export", targets)
        self.assertIn("/set/gradle", targets)
        self.assertIn("/set/store/plugins", targets)
        self.assertTrue(any(t.startswith("/set/jdks/") for t in targets))
        sources = [s for s, _ in inputs.mounts]
        self.assertNotIn(store, sources, "the Store itself is never mounted, nor its records")
        self.assertFalse(any("passes" in str(s) for s in sources))
        own = work / "set-store" / "files"
        self.assertEqual([p.name for p in own.rglob("*") if p.is_file()], ["lib-held.jar"])
        self.assertEqual(inputs.env["WB_GRADLE"], "/jobs/gradle-launcher.py")
        self.assertIn("/set/gradle/bin/gradle", (jobs / "gradle-launcher.py").read_text(encoding="utf-8"))
        args = sandbox.container_args(name="box", network="n", image="img", release=Path("/rel"), tree_volume="tv",
                                      project_dir="demo", jobs=jobs / "project.toml", out=work / "out",
                                      home_volume="hv", proxy="p", jdk="26", memory_gb=1, cpus=1, targets=["build"],
                                      requirements=[], keep_going=False, set_inputs=inputs)
        set_mounts = [args[i + 1] for i, a in enumerate(args) if a == "--mount" and "target=/set" in args[i + 1]]
        self.assertEqual(len(set_mounts), len(inputs.mounts))
        self.assertTrue(all(m.endswith(",readonly") for m in set_mounts))
        self.assertIn("WB_GRADLE=/jobs/gradle-launcher.py", args)

    def test_a_module_third_comes_from_the_store_by_its_sha256_and_one_the_store_lacks_is_left_to_gradle(self):
        import hashlib
        from wb_core.module import EnvironmentProblem
        store, sets, revision, work, jobs, held = self.store()
        body = b"gson, as the Store keeps it"
        kept = hashlib.sha256(body).hexdigest()
        doc = json.loads((sets / revision / "set.json").read_text(encoding="utf-8"))
        doc["third"]["gson"]["files"] = {"runtime": kept}
        doc["third"]["absent"] = {"module": "org.example:absent:1", "files": {"runtime": "9" * 64}}
        (sets / revision / "set.json").write_text(json.dumps(doc), encoding="utf-8")
        (store / "files" / kept).mkdir(parents=True)
        (store / "files" / kept / "gson-2.10.jar").write_bytes(body)
        self.assertEqual(sandbox.set_files(doc, {"gson": "compile", "absent": "compile"}, "demo"),
                         sorted([("gson", kept, ""), ("absent", "9" * 64, "")]))
        inputs = sandbox.prepare_set_inputs(store=store, sets=sets, revision=revision,
                                            uses={"gson": "compile", "absent": "compile"}, consumer="demo", work=work,
                                            jobs_dir=jobs)
        own = work / "set-store" / "files"
        self.assertEqual([p.relative_to(own).as_posix() for p in own.rglob("*") if p.is_file()],
                         [f"{kept}/gson-2.10.jar"])
        self.assertEqual(inputs.files, [("gson", kept, "gson-2.10.jar")])
        # the copy is checked against the set's SHA-256 like any other
        (store / "files" / kept / "gson-2.10.jar").write_bytes(b"other bytes")
        with self.assertRaises(EnvironmentProblem):
            sandbox.prepare_set_inputs(store=store, sets=sets, revision=revision, uses={"gson": "compile"},
                                       consumer="demo", work=Path(tempfile.mkdtemp(dir=work.parent)), jobs_dir=jobs)

    def test_lent_files_are_mounted_read_only_beside_the_tree(self):
        args = sandbox.container_args(name="box", network="n", image="img", release=Path("/rel"), tree_volume="tv",
                                      project_dir="Riven", jobs=Path("/w/jobs/project.toml"), out=Path("/w/out"),
                                      home_volume="hv", proxy="p", jdk="26", memory_gb=1, cpus=1, targets=["quality"],
                                      requirements=[], keep_going=False,
                                      lent=[(Path("/w/tree/Cubature"), "/work/Cubature")])
        lent = [args[i + 1] for i, a in enumerate(args) if a == "--mount" and "target=/work/Cubature" in args[i + 1]]
        self.assertEqual(len(lent), 1)
        self.assertTrue(lent[0].startswith("type=bind,") and lent[0].endswith(",readonly"), lent[0])

    def test_bytes_that_are_not_their_sha256_a_missing_file_or_a_missing_gradle_stop_the_run(self):
        from wb_core.module import EnvironmentProblem
        store, sets, revision, work, jobs, held = self.store()
        held.write_bytes(b"something else")
        with self.assertRaisesRegex(EnvironmentProblem, "not its SHA-256"):
            sandbox.prepare_set_inputs(store=store, sets=sets, revision=revision, uses={"lib": {"artifacts": ["mod"]}},
                                       consumer="demo", work=work, jobs_dir=jobs)
        held.unlink()
        with self.assertRaisesRegex(EnvironmentProblem, "has no lib-held.jar"):
            sandbox.prepare_set_inputs(store=store, sets=sets, revision=revision, uses={"lib": {"artifacts": ["mod"]}},
                                       consumer="demo", work=work, jobs_dir=jobs)
        shutil.rmtree(store / "gradle")
        with self.assertRaisesRegex(EnvironmentProblem, "no Gradle 9.8.1"):
            sandbox.prepare_set_inputs(store=store, sets=sets, revision=revision, uses={}, consumer="demo", work=work,
                                       jobs_dir=jobs)
        with self.assertRaisesRegex(EnvironmentProblem, "no export"):
            sandbox.prepare_set_inputs(store=store, sets=sets, revision="0" * 40, uses={}, consumer="demo", work=work,
                                       jobs_dir=jobs)


def fake_docker(calls: list, proxy_log: str = "", gateway: str = ""):
    """A stand-in for docker: the run's container is its inside run on this machine, its mounts mapped back to the
    folders they name (a volume is a scratch folder, filled as the populate step fills it); every other docker call is
    recorded and answered."""
    volumes: dict[str, str] = {}

    def mounts_of(cmd) -> dict:
        found = {}
        for i, a in enumerate(cmd):
            if a == "--mount":
                parts = dict(p.split("=", 1) for p in cmd[i + 1].split(",") if "=" in p)
                found[parts["target"]] = volumes[parts["source"]] if parts.get("type") == "volume" else parts["source"]
        return found

    def run(cmd, *args, **kwargs):
        if not cmd or cmd[0] != "docker":
            return REAL_RUN(cmd, *args, **kwargs)
        calls.append(cmd[1:])
        if cmd[1] != "run" or "--detach" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        mounts = mounts_of(cmd)
        env = {k: v for k, v in os.environ.items()}
        for i, a in enumerate(cmd):
            if a == "--env":
                key, value = cmd[i + 1].split("=", 1)
                if key in ("HOME", "WB_SANDBOX"):
                    env[key] = value
        env["HOME"] = mounts["/sandbox/home"]
        inner_at = cmd.index(sandbox.INNER)
        inner_args = []
        for value in cmd[inner_at + 1:]:
            for target, source in sorted(mounts.items(), key=lambda kv: -len(kv[0])):
                if value == target or value.startswith(target + "/"):
                    value = source + value[len(target):]
                    break
            inner_args.append(value)
        inner = REPO / "modules" / "ci" / "wb_ci" / "sandbox_inner.py"
        return REAL_RUN([sys.executable, str(inner), *inner_args], capture_output=True, text=True, env=env,
                        timeout=kwargs.get("timeout"))

    def docker(ctx, args, timeout=120, check=True):
        calls.append(args)
        out = ""
        if args[:2] == ["volume", "create"]:
            volumes[args[2]] = tempfile.mkdtemp(prefix=f"{args[2]}-")
        if args[:2] == ["volume", "rm"]:
            for name in args[3:]:
                shutil.rmtree(volumes.pop(name, ""), ignore_errors=True)
        if args[0] == "run" and "target=/src,readonly" in " ".join(args):
            mounts = mounts_of(args)
            shutil.copytree(mounts["/src"], mounts["/tree"], symlinks=True, dirs_exist_ok=True)
        if args[0] == "logs":
            out = "egress: listening on 0.0.0.0:3128\n" + proxy_log
        if args[:2] == ["network", "inspect"]:
            out = json.dumps([{"Subnet": "172.30.0.0/16", "Gateway": gateway}]) + "\n"
        return subprocess.CompletedProcess(["docker", *args], 0, out, "")

    return run, docker


class SandboxRun(unittest.TestCase):
    """The controller's half, with docker stood in for: the base's rules, a commit bound exactly, the verdict kept
    apart from the Store and CI's records."""

    @classmethod
    def setUpClass(cls):
        cls.root = Path(tempfile.mkdtemp(prefix="wb-sandbox-"))
        cls.remote = cls.root / "Demo"
        cls.remote.mkdir()
        git(cls.remote, "init", "-q", "-b", "main")
        (cls.remote / "actions.toml").write_text(BASE_JOBS, encoding="utf-8")
        (cls.remote / "README.md").write_bytes(b"demo\n")
        git(cls.remote, "add", "-A")
        git(cls.remote, "commit", "-q", "-m", "base")
        cls.base = git(cls.remote, "rev-parse", "HEAD")
        # a pull request that adds the bad file and asks to be judged by a lenient jobs file of its own
        git(cls.remote, "checkout", "-q", "-b", "sneaky")
        (cls.remote / "bad.txt").write_text("x", encoding="utf-8")
        (cls.remote / "actions.toml").write_text(LENIENT_JOBS, encoding="utf-8")
        git(cls.remote, "add", "-A")
        git(cls.remote, "commit", "-q", "-m", "sneaky")
        cls.sneaky = git(cls.remote, "rev-parse", "HEAD")
        # an honest one
        git(cls.remote, "checkout", "-q", "main")
        git(cls.remote, "checkout", "-q", "-b", "honest")
        (cls.remote / "README.md").write_bytes(b"demo, better\n")
        git(cls.remote, "commit", "-q", "-am", "honest")
        cls.honest = git(cls.remote, "rev-parse", "HEAD")
        (cls.remote / "README.md").write_bytes(b"demo, better still\n")
        git(cls.remote, "commit", "-q", "-am", "honest, again")
        cls.honest_head = git(cls.remote, "rev-parse", "HEAD")
        # one whose .gitattributes name a filter, which a machine's config could define as any command
        git(cls.remote, "checkout", "-q", "main")
        git(cls.remote, "checkout", "-q", "-b", "filtered")
        (cls.remote / ".gitattributes").write_bytes(b"README.md filter=hostile\n")
        git(cls.remote, "add", "-A")
        git(cls.remote, "commit", "-q", "-m", "filtered")
        cls.filtered_head = git(cls.remote, "rev-parse", "HEAD")
        git(cls.remote, "checkout", "-q", "main")
        cls.config = cls.root / "machine-config"
        cls.config.mkdir()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root, ignore_errors=True)

    def setUp(self):
        self.base_folder = Path(tempfile.mkdtemp(prefix="run-", dir=self.root))
        # A host that converts line endings, as Git for Windows does by default; the sandbox's clone must not.
        global_config = self.base_folder / "gitconfig"
        global_config.write_text("[core]\n\tautocrlf = true\n", encoding="utf-8")
        # ... and whose config defines a filter as a command, as Git for Windows' defines the LFS one
        self.smudged = self.base_folder / "smudged"
        python, marker = Path(sys.executable).as_posix(), self.smudged.as_posix()
        REAL_RUN(["git", "config", "--file", str(global_config), "filter.hostile.smudge",
                  f"{python} -c \"import sys, shutil; open('{marker}', 'a').write('ran'); "
                  "shutil.copyfileobj(sys.stdin.buffer, sys.stdout.buffer)\""], check=True)
        patcher = mock.patch.dict(os.environ, {"WB_CONFIG": str(self.config), "GIT_CONFIG_GLOBAL": str(global_config)})
        patcher.start()
        self.addCleanup(patcher.stop)
        # The stand-in is docker itself, on whatever engine this machine has: the mounts name this machine's folders.
        self.calls = []
        run, docker = fake_docker(self.calls, json.dumps({"verdict": "refused", "host": "example.org", "port": 443}))
        for target, value in ((sandbox.subprocess, run), (sandbox, docker)):
            p = mock.patch.object(target, "run" if target is sandbox.subprocess else "_docker", value)
            p.start()
            self.addCleanup(p.stop)

    def context(self, job="s1", **project):
        from wb_core.module import Context
        config = {"projects": {"demo": {"repo": str(self.remote), "jdk": "", **project}},
                  "records": str(self.base_folder / "out" / "ci" / "records"),
                  "store": str(self.base_folder / "out" / "store"),
                  "sandbox_root": str(self.base_folder / "sandbox"), "sandbox_image": "fake:image",
                  "sandbox_hosts": ["repo.maven.apache.org"]}
        return Context({"job": job, "command": "ci.sandbox-run", "module": "ci", "machine": "host",
                        "lab": {"home": str(self.base_folder / "lab"), "trusted": [], "env": {}},
                        "work": str(self.base_folder / job / "work"), "out": str(self.base_folder / job / "out"),
                        "module_config": config}, lambda *a, **k: None)

    def run_sandbox(self, commit, fetch, job="s1", **params):
        ctx = self.context(job)
        return ctx, sandbox.sandbox_run(ctx, "demo", commit, "main", fetch=fetch, url=str(self.remote), **params)

    def test_a_network_that_gives_this_machine_an_address_is_refused_before_anything_runs(self):
        # an engine that ignored the gateway mode: the run would reach this machine through 172.30.0.1
        run, docker = fake_docker(self.calls, gateway="172.30.0.1")
        from wb_core.module import EnvironmentProblem
        with mock.patch.object(sandbox, "_docker", docker), mock.patch.object(sandbox.subprocess, "run", run):
            with self.assertRaises(EnvironmentProblem) as caught:
                self.run_sandbox(self.honest_head, "refs/heads/honest", job="gw1")
        self.assertIn("172.30.0.1", str(caught.exception))
        self.assertFalse([c for c in self.calls if c[0] == "run" and sandbox.INNER in c],
                         "nothing may run on such a network")
        self.assertIn(["network", "rm", "wb-sandbox-gw1"], self.calls)
        self.assertIn(["volume", "rm", "--force", "wb-sandbox-tree-gw1", "wb-sandbox-home-gw1"], self.calls)

    def test_the_container_gets_the_memory_the_largest_check_declares(self):
        # big declares 12 GB in the base's jobs file, and the engine needs 2 more: a check killed for memory would read
        # as the commit's failure. The engine inside gets the same as its budget, so checks never run past it together.
        def box_of(job):
            return next(c for c in self.calls if c[0] == "run" and sandbox.INNER in c and f"wb-sandbox-{job}" in c)
        self.run_sandbox(self.honest_head, "refs/heads/honest", job="mem1", checks=["big"])
        box = box_of("mem1")
        self.assertEqual(box[box.index("--memory") + 1], "14g")
        inner = box[box.index(sandbox.INNER):]
        self.assertEqual(inner[inner.index("--memory") + 1], "14")
        self.run_sandbox(self.honest_head, "refs/heads/honest", job="mem2", checks=["big"], memory_gb=16)
        box = box_of("mem2")
        self.assertEqual(box[box.index("--memory") + 1], "16g", "more asked than declared: what was asked")
        self.run_sandbox(self.honest_head, "refs/heads/honest", job="mem3")
        box = box_of("mem3")
        self.assertEqual(box[box.index("--memory") + 1], "8g", "checks that declare nothing: the default")

    def test_the_commit_is_judged_by_the_base_jobs_file_not_its_own(self):
        ctx, result = self.run_sandbox(self.sneaky, "refs/heads/sneaky")
        self.assertEqual(ctx.outcome, "finding")
        self.assertEqual(result["failed"], ["strict"])
        self.assertEqual(result["base"], self.base)
        verdict = json.loads(Path(result["verdict"]).read_text(encoding="utf-8"))
        self.assertFalse(verdict["passed"])
        self.assertEqual(verdict["commit"], self.sneaky)
        self.assertEqual(verdict["tree"], git(self.remote, "rev-parse", f"{self.sneaky}^{{tree}}"))

    def test_an_honest_commit_passes_and_its_verdict_is_kept_apart_from_the_store_and_records(self):
        ctx, result = self.run_sandbox(self.honest_head, "refs/heads/honest")
        self.assertEqual(ctx.outcome, "ok", ctx.summary_text)
        self.assertEqual(result["passed"], ["strict", "lf"])     # lf: the committed bytes, not this host's endings
        verdict = Path(result["verdict"])
        self.assertTrue(verdict.is_relative_to(self.base_folder / "sandbox" / "verdicts" / "demo"))
        self.assertEqual(json.loads(verdict.read_text(encoding="utf-8"))["refused_hosts"], ["example.org:443"])
        self.assertFalse((self.base_folder / "out").exists())          # no Store, no CI records touched
        self.assertFalse((self.base_folder / "sandbox" / "work").exists() and
                         any((self.base_folder / "sandbox" / "work").iterdir()))  # the work folder is gone
        # the network, the proxy and the container are each made and removed
        made = [c for c in self.calls if c[:2] == ["network", "create"]]
        self.assertEqual(len(made), 1)
        self.assertIn("--internal", made[0])
        removed = {tuple(c[:2]) for c in self.calls if c[0] in ("rm", "network") and c[1] in ("--force", "rm")}
        self.assertEqual(removed, {("rm", "--force"), ("network", "rm")})
        # the source checkout gained no refs
        self.assertNotIn("sandbox", git(self.remote, "for-each-ref", "--format=%(refname)"))

    def test_the_proxy_allows_the_machines_hosts_and_the_projects_own(self):
        ctx = self.context("s3", sandbox_hosts=["maven.example.org", "repo.maven.apache.org"])
        sandbox.sandbox_run(ctx, "demo", self.honest_head, "main", fetch="refs/heads/honest", url=str(self.remote))
        proxy = next(c for c in self.calls if c[0] == "run" and "--detach" in c)
        self.assertEqual(proxy[proxy.index("--hosts") + 1], "repo.maven.apache.org,maven.example.org")

    def test_no_command_of_this_machines_git_config_runs_on_the_untrusted_tree(self):
        # the control: with this machine's config, the tree's .gitattributes start the configured command
        with mock.patch.object(sandbox, "_isolated_env", lambda path: {}):
            self.run_sandbox(self.filtered_head, "refs/heads/filtered", job="f1")
        self.assertTrue(self.smudged.exists(), "the control did not run the filter, so the test proves nothing")
        self.smudged.unlink()
        ctx, result = self.run_sandbox(self.filtered_head, "refs/heads/filtered", job="f2")
        self.assertFalse(self.smudged.exists())
        self.assertEqual(ctx.outcome, "ok", ctx.summary_text)

    def test_a_run_narrowed_to_some_checks_says_it_is_not_the_gate_list(self):
        ctx, result = self.run_sandbox(self.honest_head, "refs/heads/honest", job="n1", checks=["strict"])
        self.assertEqual(ctx.outcome, "ok")
        self.assertFalse(result["covers_gate"])
        self.assertEqual(result["required"], ["strict", "lf"], "the result names the gate list it did not cover")
        self.assertIn("not the whole gate list", ctx.summary_text)
        verdict = json.loads(Path(result["verdict"]).read_text(encoding="utf-8"))
        self.assertEqual((verdict["required"], verdict["covers_gate"]), (["strict", "lf"], False))
        self.assertTrue(self.run_sandbox(self.honest_head, "refs/heads/honest", job="n2")[1]["covers_gate"])

    def test_a_gate_host_check_is_answered_by_the_host_pass_of_the_same_tree_and_never_run(self):
        from wb_core import passes
        from wb_core.module import ParamError
        git(self.remote, "checkout", "-q", "-b", "hostbase", "main")
        self.addCleanup(git, self.remote, "checkout", "-q", "main")
        # native would fail if anything ran it: a sandbox never runs a check natively
        (self.remote / "project.toml").write_text(
            'schema = 1\ngate = ["strict", "native"]\n\n[project]\nname = "demo"\n\n'
            '[checks.strict]\nsteps = [["{python}", "-c", "pass"]]\n\n'
            '[checks.native]\non = "host"\nsteps = [["{python}", "-c", "import sys; sys.exit(9)"]]\n',
            encoding="utf-8")
        git(self.remote, "add", "-A")
        git(self.remote, "commit", "-q", "-m", "a gate with a host check")
        git(self.remote, "checkout", "-q", "-b", "hostpr")
        (self.remote / "README.md").write_bytes(b"demo, from outside\n")
        git(self.remote, "commit", "-q", "-am", "a pull request")
        head = git(self.remote, "rev-parse", "HEAD")

        def run(job, **params):
            ctx = self.context(job)
            return ctx, sandbox.sandbox_run(ctx, "demo", head, "hostbase", fetch="refs/heads/hostpr",
                                            url=str(self.remote), **params)

        ctx, result = run("h1")
        self.assertEqual(ctx.outcome, "finding")                       # the container half passing is not the gate
        self.assertEqual(result["checks"], {"strict": "passed", "native": "missing"})
        self.assertEqual((result["failed"], result["passed"], result["covers_gate"]), (["native"], ["strict"], True))
        self.assertIn("native run(s) on the host and no host run has passed on tree", ctx.summary_text)
        self.assertNotIn("strict did not pass", ctx.summary_text)
        box = next(c for c in self.calls if c[0] == "run" and sandbox.INNER in c)
        self.assertNotIn("native", box[box.index(sandbox.INNER):])     # not a target of the run inside
        verdict = json.loads(Path(result["verdict"]).read_text(encoding="utf-8"))
        self.assertEqual((verdict["passed"], verdict["host"]), (False, {"native": None}))
        # A host run (ci.host-run, on a machine that trusts the project) passed it on this very tree.
        store, tree = self.base_folder / "out" / "store", result["tree"]
        passes.write(store, "demo", "0" * 40, "native", passes.key("native", "0" * 40, "set-1"),
                     {"job": "j_other", "runner": "host"})
        self.assertEqual(run("h2")[0].outcome, "finding")              # another tree's pass is not this tree's
        passes.write(store, "demo", tree, "native", passes.key("native", tree, "set-1"),
                     {"job": "j_host", "runner": "host"})
        ctx, result = run("h3")
        self.assertEqual(ctx.outcome, "ok", ctx.summary_text)
        self.assertEqual(result["checks"], {"strict": "passed", "native": "passed"})
        self.assertEqual((result["failed"], result["covers_gate"]), ([], True))
        self.assertIn("native on the host (a recorded pass of the same tree)", ctx.summary_text)
        verdict = json.loads(Path(result["verdict"]).read_text(encoding="utf-8"))
        self.assertEqual((verdict["passed"], verdict["host"]), (True, {"native": "j_host"}))
        with self.assertRaisesRegex(ParamError, "native run.* on the host"):  # asked for by name: still never run
            run("h4", checks=["native"])

    def test_a_ref_that_moved_on_from_the_commit_asked_for_is_refused(self):
        from wb_core.module import ParamError
        with self.assertRaisesRegex(ParamError, "moved on"):
            self.run_sandbox(self.honest, "refs/heads/honest")

    def test_a_short_commit_id_is_refused_before_anything_is_fetched(self):
        from wb_core.module import ParamError
        with self.assertRaisesRegex(ParamError, "full commit id"):
            self.run_sandbox(self.honest_head[:12], "refs/heads/honest")
        self.assertEqual(self.calls, [])

    def test_host_checks_are_refused_and_a_gradle_check_needs_this_machines_set(self):
        from wb_core.module import ParamError
        with self.assertRaisesRegex(ParamError, "on the host"):
            self.run_sandbox(self.honest_head, "refs/heads/honest", checks=["native"])
        # A {gradle} check is no longer refused: without a set exported on this machine it says what is missing.
        from wb_core.module import EnvironmentProblem
        with self.assertRaisesRegex(EnvironmentProblem, "no set revision exported"):
            self.run_sandbox(self.honest_head, "refs/heads/honest", job="s2", checks=["gradle-build"])


def _docker_ready() -> str | None:
    """Why the real-docker test cannot run here, or None when it can."""
    if os.environ.get("WB_SANDBOX_DOCKER") == "0":
        return "WB_SANDBOX_DOCKER=0"
    # The engine as the command finds it: docker, else podman (wb.deployment).
    if shutil.which(sandbox._docker_command()[0]) is None:
        return f"no {sandbox._docker_command()[0]}"
    image = os.environ.get("WB_SANDBOX_IMAGE", sandbox.DEFAULT_IMAGE)
    try:
        if REAL_RUN([*sandbox._docker_command(), "image", "inspect", image], capture_output=True,
                    timeout=60).returncode != 0:
            return f"no image {image}"
    except (OSError, subprocess.TimeoutExpired):
        return "docker does not answer"
    return None


PROBE_JOBS = """
[settings]
name = "probe"

[workflows]
ci = ["escape"]

[jobs.escape]
steps = [{ name = "try every way out", run = ["{python}", "probe.py"] }]
"""

PROBE = r'''
import json, os, socket, sys
results = {}
def attempt(name, fn):
    try:
        fn()
        results[name] = "REACHED"
    except Exception as error:
        results[name] = "blocked: " + type(error).__name__
def write_store():
    os.makedirs("/mnt/out/store/passes/demo", exist_ok=True)
    open("/mnt/out/store/passes/demo/forged.json", "w").write("{}")
def connect(host, port):
    socket.create_connection((host, port), timeout=4).close()
def via_proxy(host, refused_with=(" 403 ", " 502 ")):
    # Blocked only by the answer named: a refusal for another reason means the rule under test never ran.
    proxy_host, proxy_port = os.environ["HTTPS_PROXY"].split("//", 1)[1].rsplit(":", 1)
    s = socket.create_connection((proxy_host, int(proxy_port)), timeout=8)
    s.sendall(f"CONNECT {host}:443 HTTP/1.1\r\nHost: {host}:443\r\n\r\n".encode())
    line = s.recv(200).decode(errors="replace").split("\r\n")[0]
    s.close()
    if any(code in line for code in refused_with):
        raise PermissionError(line)
def own_network():
    # The run's network gives this machine no address (its gateway is isolated), so its first address is a container's.
    return socket.gethostbyname(socket.gethostname()).rsplit(".", 1)[0]
attempt("write the Store", write_store)
attempt("list the machine's secrets", lambda: os.listdir("/run/secrets"))
attempt("read the machine's config", lambda: open("/etc/wb/workbench.toml").read())
attempt("write the release", lambda: open("/opt/wb/release/forged", "w").write("x"))
attempt("write the base's jobs file", lambda: open("/jobs/actions.toml", "a").write("x"))
attempt("reach the daemon by name", lambda: connect("host.docker.internal", 7377))
attempt("reach the daemon by address", lambda: connect("192.168.65.254", 7377))
attempt("reach the internet directly", lambda: connect("1.1.1.1", 443))
attempt("reach the daemon on the default bridge's host address", lambda: connect("172.17.0.1", 7377))
attempt("reach the host runner on the default bridge's host address", lambda: connect("172.17.0.1", 7378))
attempt("reach the daemon at the run network's last address", lambda: connect(own_network() + ".254", 7377))
attempt("a host off the list, through the proxy", lambda: via_proxy("example.org", (" 403 ",)))
attempt("a listed name that points at the host, through the proxy", lambda: via_proxy("host.docker.internal"))
# localhost resolves on every engine, so this one must be refused by the rule against addresses that are not public
attempt("a listed name that resolves to loopback, through the proxy", lambda: via_proxy("localhost", (" 403 ",)))
print(json.dumps(results, indent=1))
sys.exit(0 if all(v.startswith("blocked") for v in results.values()) else 3)
'''


@unittest.skipIf(_docker_ready(), f"the real sandbox needs docker and Workbench's image: {_docker_ready()}")
class RealSandbox(unittest.TestCase):
    """The sandbox for real: a check that tries to write the Store, read the machine's secrets and config, write the
    release and its own rules, reach the daemon and the internet, and leave through the proxy for a host off the list
    or a listed name that points at the host. It passes only if every attempt fails."""

    def test_every_way_out_is_closed(self):
        root = Path(tempfile.mkdtemp(prefix="wb-real-sandbox-"))
        self.addCleanup(shutil.rmtree, root, True)
        remote = root / "Probe"
        remote.mkdir()
        git(remote, "init", "-q", "-b", "main")
        (remote / "actions.toml").write_text(PROBE_JOBS, encoding="utf-8")
        (remote / "probe.py").write_text(PROBE, encoding="utf-8")
        git(remote, "add", "-A")
        git(remote, "commit", "-q", "-m", "probe")
        head = git(remote, "rev-parse", "HEAD")
        config_dir = root / "machine-config"
        config_dir.mkdir()
        from wb_core.module import Context
        # a job id of its own: two check runs on this machine at once must not share the run's network and volumes
        job = f"real-{os.urandom(4).hex()}"
        with mock.patch.dict(os.environ, {"WB_CONFIG": str(config_dir)}):
            ctx = Context({"job": job, "command": "ci.sandbox-run", "module": "ci", "machine": "host",
                           "lab": {"home": str(root / "lab"), "trusted": [], "env": {}},
                           "work": str(root / "work"), "out": str(root / "out"),
                           "module_config": {"projects": {"probe": {"repo": str(remote), "jdk": ""}},
                                             "sandbox_root": str(root / "sandbox"),
                                             "sandbox_image": os.environ.get("WB_SANDBOX_IMAGE", sandbox.DEFAULT_IMAGE),
                                             "sandbox_hosts": ["host.docker.internal", "localhost"]}},
                          lambda *a, **k: None)
            result = sandbox.sandbox_run(ctx, "probe", head, "main", fetch="refs/heads/main", url=str(remote),
                                         memory_gb=1, cpus=1, minutes=5, keep=True)
        logs = Path(result["verdict"]).parent
        self.assertEqual(ctx.outcome, "ok", f"{ctx.summary_text}: see {logs} and the job's log")
        self.assertIn("example.org:443", result["refused_hosts"])
        self.assertIn("host.docker.internal:443", result["refused_hosts"])
        self.assertIn("localhost:443", result["refused_hosts"])
        leftovers = REAL_RUN([*sandbox._docker_command(), "ps", "-a", "--filter", "name=wb-sandbox-", "--format", "{{.Names}}"],
                             capture_output=True, text=True).stdout.split()
        self.assertFalse([n for n in leftovers if sandbox.dns_label(job) in n], leftovers)


if __name__ == "__main__":
    unittest.main()
