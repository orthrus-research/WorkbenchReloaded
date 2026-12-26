"""A deterministic command's cache key covers the toolchain it ran with, not only the image: the Python packages of
the worker's interpreter, the build of each JDK it requires and the bytes of each binary it requires. A change to
any of them is a miss; nothing else moves the key."""

import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import Daemon  # noqa: E402

from wb_core import fingerprint  # noqa: E402
from wb_core.manifest import Command  # noqa: E402


class CacheIdentity(unittest.TestCase):
    def setUp(self):
        self.d = Daemon()
        self.addCleanup(self.d.stop)
        self.wb = self.d.workbench
        self.tmp = Path(tempfile.mkdtemp(prefix="wb-fp-"))
        self.jdk = self.tmp / "jdk-26"
        (self.jdk / "bin").mkdir(parents=True)
        (self.jdk / "release").write_text('JAVA_VERSION="26"\nIMPLEMENTOR="A"\nJAVA_RUNTIME_VERSION="26+35"\n')
        self.tool = self.tmp / "bin" / "fake-tool"
        self.tool.parent.mkdir()
        self.tool.write_text("#!/bin/sh\necho 1\n")
        self.tool.chmod(self.tool.stat().st_mode | stat.S_IEXEC)
        self.wb.checker.jdks = {"26": str(self.jdk)}
        path = mock.patch.dict(os.environ, {"PATH": f"{self.tool.parent}{os.pathsep}{os.environ.get('PATH', '')}"})
        path.start()
        self.addCleanup(path.stop)
        fingerprint._packages.clear()
        self.command = Command(module="selftest", name="echo", summary="", handler="x:y", version="1",
                               deterministic=True, requires={"jdk": ["26"], "binary": ["fake-tool"]})

    def key(self):
        return self.wb._cache_key(self.command, {"text": "a"}, [])

    def test_the_same_toolchain_gives_the_same_key(self):
        self.assertEqual(self.key(), self.key())

    def test_another_jdk_build_is_a_miss(self):
        before = self.key()
        (self.jdk / "release").write_text('JAVA_VERSION="26"\nIMPLEMENTOR="A"\nJAVA_RUNTIME_VERSION="26+36"\n')
        self.assertNotEqual(self.key(), before)

    def test_another_binary_is_a_miss(self):
        before = self.key()
        self.tool.write_text("#!/bin/sh\necho 2\n")
        os.utime(self.tool, (1, 1))  # a new size or time is read again
        self.assertNotEqual(self.key(), before)

    def test_other_python_packages_are_a_miss(self):
        before = self.key()
        with mock.patch.object(fingerprint, "packages", return_value="another-numpy"):
            self.assertNotEqual(self.key(), before)

    def test_the_packages_are_those_of_the_worker_interpreter(self):
        fingerprint._packages.clear()
        here = fingerprint.packages(sys.executable)
        fingerprint._packages.clear()
        self.assertEqual(fingerprint.packages(os.path.realpath(sys.executable)), here)

    def test_a_command_that_requires_nothing_still_names_its_packages(self):
        plain = Command(module="selftest", name="echo", summary="", handler="x:y", version="1", deterministic=True)
        identity = fingerprint.toolchain({}, {}, sys.executable)
        self.assertEqual(identity["jdks"], {})
        self.assertEqual(identity["binaries"], {})
        self.assertTrue(identity["packages"])
        before = self.wb._cache_key(plain, {}, [])
        with mock.patch.object(fingerprint, "packages", return_value="other"):
            self.assertNotEqual(self.wb._cache_key(plain, {}, []), before)


if __name__ == "__main__":
    unittest.main()
