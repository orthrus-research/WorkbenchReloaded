import io
import json
import os
import shutil
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from orthrus_tools import jdk, jdk_vendors


def fake_jdk(root: Path, name: str, version: str, vendor: str) -> Path:
    home = root / name
    (home / "bin").mkdir(parents=True)
    (home / "bin" / jdk.EXECUTABLE).write_text("")
    (home / "release").write_text(f'JAVA_VERSION="{version}"\nIMPLEMENTOR="{vendor}"\n')
    return home


class JdkTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.homes = [
            fake_jdk(self.root, "temurin-25", "25.0.5", "Eclipse Adoptium"),
            fake_jdk(self.root, "temurin-26", "26.0.2.1", "Eclipse Adoptium"),
            fake_jdk(self.root, "zulu-26", "26.0.1", "Azul Systems, Inc."),
        ]
        patcher = mock.patch.object(
            jdk,
            "candidate_homes",
            side_effect=lambda major, given=None: iter(
                ([jdk._home_of(given)] if given else []) + self.homes
            ),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.temporary.cleanup()

    def test_major_exact_and_vendor_selection(self):
        self.assertEqual(jdk.find(25).version, "25.0.5")
        self.assertEqual(jdk.find(26).home, self.homes[1].resolve())
        self.assertEqual(jdk.find(26, vendor="azul").version, "26.0.1")
        self.assertEqual(jdk.find(26, exact="26.0.1").vendor, "Azul Systems, Inc.")
        self.assertIsNone(jdk.find(26, exact="26.0.9"))
        self.assertIsNone(jdk.find(21))

    def test_an_explicit_java_wins(self):
        explicit = fake_jdk(self.root, "custom", "26.0.3", "Custom")
        found = jdk.find(26, given=explicit / "bin" / jdk.EXECUTABLE)
        self.assertEqual(found.version, "26.0.3")

    def test_legacy_and_build_suffix_versions(self):
        self.assertEqual(jdk.Jdk(Path("x"), "1.8.0_402", "").major, 8)
        self.assertEqual(jdk.Jdk(Path("x"), "26+35", "").major, 26)
        found = jdk.inspect(fake_jdk(self.root, "build", "26.0.2.1+1", "Eclipse Adoptium"))
        self.assertEqual(found.major, 26)

    def test_cli_exit_codes(self):
        self.assertEqual(jdk.main(["find", "26", "--home"]), 0)
        self.assertEqual(jdk.main(["find", "17"]), 3)
        self.assertEqual(jdk.main(["list"]), 0)


SHA_A = "a" * 64
SHA_B = "b" * 64


def adoptium_latest(name="jdk-26.0.2.1+1", version="26.0.2.1+1", checksum=SHA_A, arch="aarch64"):
    return json.dumps([{"release_name": name, "version": {"openjdk_version": version}, "binary": {
        "os": "linux", "architecture": arch, "image_type": "jdk",
        "package": {"link": f"https://example.org/{name}-{arch}.tar.gz", "checksum": checksum}}}]).encode()


class VendorsTest(unittest.TestCase):
    """Resolving a vendor's build from its own answers, never the network here."""

    def get(self, answers):
        def fake(url):
            for prefix, body in answers.items():
                if url.startswith(prefix):
                    self.asked.append(url)
                    return body
            raise AssertionError(f"unexpected request {url}")
        self.asked = []
        return mock.patch.object(jdk_vendors, "_get", side_effect=fake)

    def test_temurin_latest_release_and_early_access(self):
        a = jdk_vendors.ADOPTIUM
        with self.get({f"{a}/assets/latest/26/hotspot": adoptium_latest()}):
            build = jdk_vendors.resolve("26", "temurin", "linux-aarch64")
        self.assertEqual((build.version, build.sha256, build.release), ("26.0.2.1+1", SHA_A, "jdk-26.0.2.1+1"))
        self.assertIn("architecture=aarch64", self.asked[0])
        release = json.dumps({"release_name": "jdk8u514-b01", "version_data": {"openjdk_version": "1.8.0_514-b01"},
                              "binaries": [{"os": "linux", "architecture": "x64", "image_type": "jdk",
                                            "package": {"link": "https://example.org/8.tar.gz", "checksum": SHA_B}}]})
        with self.get({f"{a}/assets/release_name/eclipse/jdk8u514-b01": release.encode()}):
            build = jdk_vendors.resolve("8", "temurin", "linux-x64", "jdk8u514-b01")
        self.assertEqual((build.version, build.url), ("1.8.0_514-b01", "https://example.org/8.tar.gz"))
        early = json.dumps([{"release_name": "jdk-28+26-ea-beta", "version_data": {"openjdk_version": "28-beta+26-ea"},
                             "binaries": [{"os": "linux", "architecture": "x64", "image_type": "jdk",
                                           "package": {"link": "https://example.org/28.tar.gz", "checksum": SHA_A}}]}])
        with self.get({f"{a}/assets/feature_releases/28/ea": early.encode()}):
            self.assertEqual(jdk_vendors.resolve("28-ea", "temurin", "linux-x64").version, "28-beta+26-ea")

    def test_a_build_without_a_checksum_or_a_link_is_refused(self):
        a = jdk_vendors.ADOPTIUM
        with self.get({f"{a}/assets/latest/26": adoptium_latest(checksum="")}):
            with self.assertRaises(jdk_vendors.ResolveError):
                jdk_vendors.resolve("26", "temurin", "linux-x64")
        with self.get({f"{a}/assets/latest/26": b"[]"}):
            with self.assertRaises(jdk_vendors.ResolveError):
                jdk_vendors.resolve("26", "temurin", "linux-x64")
        for bad in (("26", "zulu", "linux-x64"), ("26", "temurin", "linux-riscv64"), ("latest", "temurin", "linux-x64")):
            with self.assertRaises(jdk_vendors.ResolveError, msg=bad):
                jdk_vendors.resolve(*bad)

    def test_corretto_follows_latest_to_the_versioned_file(self):
        versioned = ("https://corretto.aws/downloads/resources/26.0.2.11.1/"
                     "amazon-corretto-26.0.2.11.1-linux-aarch64.tar.gz")
        with mock.patch.object(jdk_vendors, "_redirect", return_value=versioned) as redirect, \
                self.get({f"{jdk_vendors.CORRETTO}/latest_sha256/": (SHA_B + "\n").encode()}):
            build = jdk_vendors.resolve("26", "corretto", "linux-aarch64")
        self.assertEqual(redirect.call_args[0][0],
                         f"{jdk_vendors.CORRETTO}/latest/amazon-corretto-26-aarch64-linux-jdk.tar.gz")
        self.assertEqual((build.vendor, build.version, build.url, build.sha256),
                         ("corretto", "26.0.2.11.1", versioned, SHA_B))
        with mock.patch.object(jdk_vendors, "_redirect", return_value=versioned.replace("linux-aarch64.tar.gz",
                                                                                        "windows-x64-jdk.zip")) as r, \
                self.get({f"{jdk_vendors.CORRETTO}/latest_sha256/": SHA_B.encode()}):
            jdk_vendors.resolve("26", "corretto", "windows-x64")
        self.assertTrue(r.call_args[0][0].endswith("amazon-corretto-26-x64-windows-jdk.zip"))
        with self.assertRaises(jdk_vendors.ResolveError):
            jdk_vendors.resolve("28-ea", "corretto", "linux-x64")  # Corretto publishes no early access
        with self.assertRaises(jdk_vendors.ResolveError):
            jdk_vendors.resolve("26", "corretto", "linux-x64", "jdk-26.0.2.1+1")  # no named releases either

    def test_the_release_of_a_temurin_url(self):
        self.assertEqual(jdk_vendors.release_of("https://github.com/adoptium/temurin26-binaries/releases/download/"
                                                "jdk-26.0.2.1%2B1/OpenJDK26U.tar.gz"), "jdk-26.0.2.1+1")
        self.assertEqual(jdk_vendors.release_of("https://corretto.aws/downloads/resources/26/x.tar.gz"), "")

    def test_a_lock_reads_back_what_it_wrote(self):
        builds = [jdk_vendors.Build("26", "temurin", "linux-aarch64", "26.0.2.1+1", "https://e/26a", SHA_A,
                                    "jdk-26.0.2.1+1"),
                  jdk_vendors.Build("8", "corretto", "linux-x64", "8.472.08.1", "https://e/8", SHA_B),
                  jdk_vendors.Build("26", "temurin", "linux-x64", "26.0.2.1+1", "https://e/26x", SHA_A,
                                    "jdk-26.0.2.1+1")]
        text = jdk_vendors.write_lock(builds, "made here")
        self.assertEqual(text.splitlines()[1].split()[:2], ["8", "linux-x64"])  # by major, then platform
        self.assertEqual(sorted(jdk_vendors.read_lock(text), key=str), sorted(builds, key=str))
        for bad in ("26 linux-x64 temurin 26 https://e " + SHA_A, "26 linux-x64 zulu 26 " + SHA_A + " https://e -",
                    "26 linux-x64 temurin 26 notasha https://e -"):
            with self.assertRaises(jdk_vendors.ResolveError, msg=bad):
                jdk_vendors.read_lock(bad)

    def test_this_platform(self):
        for system, machine, expected in (("Linux", "aarch64", "linux-aarch64"), ("Linux", "x86_64", "linux-x64"),
                                          ("Windows", "AMD64", "windows-x64"), ("Darwin", "arm64", "mac-aarch64")):
            with mock.patch("platform.system", return_value=system), mock.patch("platform.machine",
                                                                              return_value=machine):
                self.assertEqual(jdk_vendors.this_platform(), expected)


class InstallTest(unittest.TestCase):
    """Installing a build: checked by the pins downloader, unpacked inside its own folder only."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.addCleanup(self.temporary.cleanup)

    def archive(self, name: str, members: dict[str, bytes]) -> Path:
        path = self.root / name
        if name.endswith(".zip"):
            with zipfile.ZipFile(path, "w") as packed:
                for member, data in members.items():
                    packed.writestr(member, data)
        else:
            with tarfile.open(path, "w:gz") as packed:
                for member, data in members.items():
                    info = tarfile.TarInfo(member)
                    info.size = len(data)
                    info.mode = 0o755
                    packed.addfile(info, io.BytesIO(data))
        return path

    def test_unpack_drops_the_top_folder_and_finds_a_mac_bundle(self):
        tar = self.archive("a.tar.gz", {"jdk-26/bin/java": b"x", "jdk-26/release": b"JAVA_VERSION=26"})
        home = jdk_vendors.unpack(tar, self.root / "jdks" / "temurin-26")
        self.assertTrue((home / "bin" / "java").is_file())
        mac = self.archive("m.tar.gz", {"jdk-26.jdk/Contents/Home/bin/java": b"x"})
        self.assertEqual(jdk_vendors.unpack(mac, self.root / "jdks" / "mac"), self.root / "jdks" / "mac" / "Contents" / "Home")
        zipped = self.archive("w.zip", {"jdk-26/bin/java.exe": b"x"})
        self.assertTrue((jdk_vendors.unpack(zipped, self.root / "jdks" / "win") / "bin" / "java.exe").is_file())

    def test_an_archive_writing_outside_its_folder_is_refused(self):
        (self.root / "jdks").mkdir()
        for name, members in (("e.tar.gz", {"../escape": b"x"}), ("e.zip", {"../../escape": b"x"}),
                              ("a.zip", {"/abs/escape": b"x"})):
            with self.assertRaises(jdk_vendors.ResolveError, msg=name):
                jdk_vendors.unpack(self.archive(name, members), self.root / "jdks" / name)
        self.assertFalse((self.root / "escape").exists())

    def test_install_downloads_through_the_checked_downloader_and_keeps_an_install(self):
        source = self.archive("src.tar.gz", {"jdk-26/bin/java": b"x"})
        build = jdk_vendors.Build("26", "temurin", "linux-x64", "26.0.2.1+1", "https://e/26.tar.gz", SHA_A)
        fetched = []

        def download(url, target, expected, attempts=3):
            fetched.append((url, expected))
            shutil.copyfile(source, target)
            return expected
        with mock.patch("orthrus_tools.pins.download", side_effect=download), \
                mock.patch("orthrus_tools.pins.from_cache", return_value=False), \
                mock.patch("orthrus_tools.pins.to_cache"):
            home = jdk_vendors.install(build, self.root / "jdks")
            again = jdk_vendors.install(build, self.root / "jdks")  # there already: nothing fetched
        self.assertEqual(home, self.root / "jdks" / "temurin-26.0.2.1+1")
        self.assertEqual(again, home)
        self.assertEqual(fetched, [("https://e/26.tar.gz", SHA_A)])
        self.assertEqual(sorted(p.name for p in (self.root / "jdks").iterdir()), ["temurin-26.0.2.1+1"])

    def test_cli_installs_the_locked_build_for_the_platform_asked(self):
        lock = self.root / "jdks.lock"
        lock.write_text(jdk_vendors.write_lock(
            [jdk_vendors.Build("26", "temurin", "linux-aarch64", "26.0.2.1+1", "https://e/a", SHA_A, "r")], "t"),
            encoding="utf-8")
        with mock.patch.object(jdk_vendors, "install", return_value=self.root / "home") as install:
            self.assertEqual(jdk.main(["install", "26", "--lock", str(lock), "--platform", "linux-aarch64",
                                       "--into", str(self.root)]), 0)
            self.assertEqual(install.call_args[0][0].url, "https://e/a")
            self.assertEqual(jdk.main(["install", "26", "--lock", str(lock), "--platform", "linux-x64",
                                       "--into", str(self.root)]), 3)  # the lock has no x64 build of 26


class CandidateTest(unittest.TestCase):
    def test_github_setup_java_variables_come_first(self):
        with (
            tempfile.TemporaryDirectory() as temporary,
            mock.patch.dict(os.environ, {"JAVA_HOME_26_X64": temporary}),
        ):
            first = next(jdk.candidate_homes(26))
            self.assertEqual(first, Path(temporary))


if __name__ == "__main__":
    unittest.main()
