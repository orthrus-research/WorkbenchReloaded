"""share: paths, both signatures against vectors computed by botocore, and every command run as a job against a fake
S3 bucket on 127.0.0.1 that checks each request's signature (headers or a presigned query), honours conditional
writes, lists like ListObjectsV2 and deletes. Every key here is made up: nothing reaches a real service."""

import calendar
import hashlib
import hmac
import re
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from xml.sax.saxutils import escape

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
sys.path.insert(0, str(REPO / "tests"))
sys.path.insert(0, str(REPO / "modules" / "release" / "tests"))
sys.path.insert(0, str(REPO / "modules" / "release"))
sys.path.insert(0, str(HERE.parent))

import fake_channels as fakes  # noqa: E402
from harness import Daemon  # noqa: E402

from wb_core.module import ParamError  # noqa: E402
from wb_release.mirror import sign  # noqa: E402
from wb_share import space  # noqa: E402

KEY_ID, SECRET = "fakesharekeyid0000", "fake-share-secret-access-key"
OTHER_KEY_ID, OTHER_SECRET = "fakeotherkeyid0000", "fake-other-secret-access-key"


def _quote(text: str) -> str:
    return urllib.parse.quote(text, safe="-_.~")


class ShareBucket(fakes.Bucket):
    """The release tests' S3 bucket, with ListObjectsV2, DELETE, presigned GETs (checked, expiry included), a second
    member's key, and ``race``: bytes another writer puts at a key just before the next PUT there arrives."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.keys = {self.key_id: self.secret, OTHER_KEY_ID: OTHER_SECRET}
        self.race: dict[str, bytes] = {}

    def _denied(self, r):
        found = re.search(r"Credential=([^/]+)/", r.headers.get("authorization", ""))
        if not found or found.group(1) not in self.keys:
            return "unknown key"
        self.key_id, self.secret = found.group(1), self.keys[found.group(1)]
        return super()._denied(r)

    def _presign_denied(self, r) -> str | None:
        q = dict(r.query)
        given = q.pop("X-Amz-Signature")
        key_id, day, region, service, _ = q.get("X-Amz-Credential", "").split("/")
        if key_id not in self.keys or region != self.region or q.get("X-Amz-SignedHeaders") != "host":
            return "unknown key, region or signed headers"
        stamp = q["X-Amz-Date"]
        start = calendar.timegm(time.strptime(stamp, "%Y%m%dT%H%M%SZ"))
        if time.time() > start + int(q["X-Amz-Expires"]):
            return "Request has expired"
        query = "&".join(f"{_quote(k)}={_quote(v)}" for k, v in sorted(q.items()))
        canonical = "\n".join([r.method, r.path, query, f"host:{r.headers['host']}\n", "host", "UNSIGNED-PAYLOAD"])
        scope = f"{day}/{region}/{service}/aws4_request"
        text = "\n".join(["AWS4-HMAC-SHA256", stamp, scope, hashlib.sha256(canonical.encode()).hexdigest()])
        return None if hmac.compare_digest(fakes._signature(self.keys[key_id], day, region, text), given) \
            else "bad signature"

    def handle(self, r):
        if "X-Amz-Signature" in r.query:
            denied = self._presign_denied(r) if r.method == "GET" else "presigned GET only"
            if denied:
                return 403, {"Content-Type": "application/xml"}, (
                    f"<Error><Code>AccessDenied</Code><Message>{denied}</Message></Error>").encode()
            key = urllib.parse.unquote(r.path[len(f"/{self.bucket}/"):])
            held = self.objects.get(key)
            if held is None:
                return 404, {"Content-Type": "application/xml"}, b"<Error><Code>NoSuchKey</Code></Error>"
            return 200, {"Content-Type": held["content_type"]}, held["body"]
        denied = self._denied(r)
        if denied:
            return 403, {"Content-Type": "application/xml"}, (
                f"<Error><Code>SignatureDoesNotMatch</Code><Message>{denied}</Message></Error>").encode()
        if r.path == f"/{self.bucket}" and r.method == "GET":
            return self._list(r.query)
        key = urllib.parse.unquote(r.path[len(f"/{self.bucket}/"):])
        if r.method == "DELETE":
            self.objects.pop(key, None)
            return 204, {}, b""
        if r.method == "PUT" and key in self.race:
            self.put(key, self.race.pop(key))
        return super().handle(r)

    def _list(self, q: dict):
        prefix, delimiter = q.get("prefix", ""), q.get("delimiter")
        size = int(q.get("max-keys", 1000))
        keys = sorted(k for k in self.objects if k.startswith(prefix))
        files, folders = [], []
        for key in keys:
            rest = key[len(prefix):]
            if delimiter and delimiter in rest:
                folder = prefix + rest.split(delimiter, 1)[0] + delimiter
                if folder not in folders:
                    folders.append(folder)
            else:
                files.append(key)
        start = int(q.get("continuation-token", "0").split("+")[0]) if "continuation-token" in q else 0
        page = files[start:start + size]
        more = start + size < len(files)
        body = ['<?xml version="1.0" encoding="UTF-8"?>',
                '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">',
                f"<IsTruncated>{'true' if more else 'false'}</IsTruncated>"]
        if more:  # a token with + and = in it, as real ones have, to prove it is sent back exactly
            body.append(f"<NextContinuationToken>{start + size}+pg==</NextContinuationToken>")
        for key in page:
            held = self.objects[key]
            body.append(f"<Contents><Key>{escape(key)}</Key><Size>{len(held['body'])}</Size>"
                        f"<LastModified>2026-12-01T00:00:00.000Z</LastModified><ETag>\"{held['etag']}\"</ETag>"
                        "</Contents>")
        if start == 0:
            body += [f"<CommonPrefixes><Prefix>{escape(f)}</Prefix></CommonPrefixes>" for f in folders]
        body.append("</ListBucketResult>")
        return 200, {"Content-Type": "application/xml"}, "".join(body).encode()


BK = ShareBucket(KEY_ID, SECRET, "team-share")
SERVER = None
D = C = None


def config(secrets: Path, member: str = "alice") -> str:
    return f"""
        [secrets.share_key_id]
        host = '{secrets / "key_id"}'
        [secrets.share_secret]
        host = '{secrets / "secret"}'

        [modules.share]
        member = "{member}"
        timeout = "30s"

        [modules.share.spaces.team]
        base_url = "{BK.url}"
        bucket = "team-share"
        key_id_secret = "share_key_id"
        secret = "share_secret"

        [modules.share.spaces.nokey]
        base_url = "{BK.url}"
        bucket = "team-share"
        key_id_secret = "share_absent_id"
        secret = "share_absent"
    """


def setUpModule():
    global SERVER, D, C
    SERVER = fakes.serve(BK)
    root = Path(tempfile.mkdtemp(prefix="wb-share-"))
    (root / "secrets").mkdir()
    (root / "secrets" / "key_id").write_text(KEY_ID, encoding="ascii")
    (root / "secrets" / "secret").write_text(SECRET, encoding="ascii")
    D = Daemon(config(root / "secrets"), root=root).start()
    C = D.client


def tearDownModule():
    D.stop()
    SERVER.shutdown()
    SERVER.server_close()


def run(command: str, **params):
    return C.submit(f"share.{command}", {"space": "team", **params}).result(timeout=60)


def data_file(name: str, data: bytes) -> Path:
    path = D.data / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


class Paths(unittest.TestCase):
    def test_a_path_names_one_file_inside_the_area(self):
        self.assertEqual(space.clean("a/b c/d+1.zip"), "a/b c/d+1.zip")
        self.assertEqual(space.clean("/a/b/", folder=True), "a/b/")
        self.assertEqual(space.clean("", folder=True), "")
        for bad in ["", "../x", "a/../b", "a//b", "a\\b", "a/", "/a", "a/./b", "CON", "a/nul.txt", "a/b.",
                    " a", "a/<b>", "a/b:c", "a/\x00"]:
            with self.subTest(bad=bad), self.assertRaises(ParamError):
                space.clean(bad)

    def test_a_space_is_checked_when_loaded(self):
        good = {"base_url": "https://acct.r2.cloudflarestorage.com", "bucket": "team-share",
                "key_id_secret": "a", "secret": "b"}
        self.assertEqual(space.load({"spaces": {"t": good}}, None).region, "auto")
        with self.assertRaises(Exception):
            space.load({"spaces": {"t": {**good, "base_url": "http://example.com"}}}, None)
        with self.assertRaises(Exception):
            space.load({"spaces": {"t": {**good, "bucket": "Not_A_Bucket"}}}, None)
        with self.assertRaises(ParamError):
            space.load({"spaces": {"t": good, "u": good}}, None)


class Signatures(unittest.TestCase):
    """Vectors computed by botocore (S3SigV4QueryAuth and S3SigV4Auth) at 2026-12-01T12:34:56Z with these made-up
    keys: an independent implementation of the same signature, so a match means the service will accept ours."""

    NOW = calendar.timegm((2026, 12, 1, 12, 34, 56))
    BUCKET = space.Bucket(space.Space("t", "https://acct0000.r2.cloudflarestorage.com", "my-bucket", "auto", "k", "s"),
                          "AKIDEXAMPLE0000000", "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY", user_agent="t", timeout=5)

    def test_a_link_signs_as_botocore_does(self):
        url = self.BUCKET.link("share/a folder/build+1 é.zip", 3600, now=self.NOW)
        self.assertTrue(url.startswith("https://acct0000.r2.cloudflarestorage.com/my-bucket/share/a%20folder/"
                                       "build%2B1%20%C3%A9.zip?X-Amz-Algorithm=AWS4-HMAC-SHA256&"))
        self.assertTrue(url.endswith("&X-Amz-Signature="
                                     "2e151b5676d9d77ea739a38e1a7232c04356beea4155db0ebd288c2ed0e48045"))

    def test_a_listing_query_signs_as_botocore_does(self):
        query = [("list-type", "2"), ("prefix", "share/a b+c/"), ("delimiter", "/"), ("max-keys", "1000"),
                 ("continuation-token", "1Abc+def/ghi==")]
        url = self.BUCKET.url("", query)
        self.assertIn("continuation-token=1Abc%2Bdef%2Fghi%3D%3D", url)
        headers = sign("GET", url, key_id="AKIDEXAMPLE0000000", secret="wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY",
                       region="auto", payload_sha256=space.EMPTY, now=self.NOW)
        self.assertTrue(headers["Authorization"].endswith(
            "Signature=ced44f67adb1461fad67b6ad6d3b74f6b3db5d81c9bc1daa105ae51903e8353d"))

    def test_a_link_lives_at_most_seven_days(self):
        with self.assertRaises(ValueError):
            self.BUCKET.link("share/x", 7 * 86400 + 1)


class Commands(unittest.TestCase):
    def setUp(self):
        BK.objects.clear()
        BK.race.clear()

    def test_put_then_list_get_and_read_it_back(self):
        notes = data_file("put1/notes.md", "# Plan\n\nSee the build — ünïcode.\n".encode())
        folder = D.data / "put1" / "build"
        (folder / "libs").mkdir(parents=True)
        (folder / "libs" / "mod-1.0.jar").write_bytes(b"PK\x03\x04jar")
        (folder / "report.txt").write_bytes(b"ok\n")
        result = run("put", files=[str(notes), str(folder)], to="handoff/day 1")
        self.assertEqual(result.outcome, "ok", result.summary)
        self.assertEqual(sorted(e["path"] for e in result.data.written),
                         ["handoff/day 1/build/libs/mod-1.0.jar", "handoff/day 1/build/report.txt",
                          "handoff/day 1/notes.md"])
        held = BK.objects["share/handoff/day 1/notes.md"]
        self.assertEqual(held["meta"], {"sha256": hashlib.sha256(notes.read_bytes()).hexdigest(), "member": "alice"})

        listed = run("list", path="handoff/day 1")
        self.assertEqual([f["path"] for f in listed.data.files], ["handoff/day 1/notes.md"])
        self.assertEqual(listed.data.folders, ["handoff/day 1/build/"])
        self.assertEqual(len(run("list", path="handoff", recursive=True).data.files), 3)

        got = run("get", path="handoff/day 1/", to=str(D.out / "got1"))
        self.assertEqual(got.outcome, "ok", got.summary)
        self.assertEqual((D.out / "got1" / "build" / "libs" / "mod-1.0.jar").read_bytes(), b"PK\x03\x04jar")
        self.assertEqual((D.out / "got1" / "notes.md").read_bytes(), notes.read_bytes())
        self.assertTrue(all(f["verified"] for f in got.data.files))
        self.assertEqual(list((D.out / "got1").rglob("*.wb-partial")), [])

        read = run("read", path="handoff/day 1/notes.md")
        self.assertEqual(read.data.content, notes.read_text(encoding="utf-8"))
        self.assertEqual((read.data.member, read.data.truncated), ("alice", False))

    def test_a_put_never_replaces_other_bytes_unasked(self):
        first = data_file("put2/a.txt", b"first")
        self.assertEqual(run("put", files=[str(first)]).outcome, "ok")
        again = run("put", files=[str(first)])
        self.assertEqual([e["path"] for e in again.data.kept], ["a.txt"])

        other = data_file("put2b/a.txt", b"second")
        fresh = data_file("put2b/b.txt", b"new")
        refused = run("put", files=[str(other), str(fresh)])
        self.assertEqual(refused.outcome, "finding")
        self.assertIn("put by alice", refused["findings"][0])
        self.assertEqual(BK.objects["share/a.txt"]["body"], b"first")
        self.assertNotIn("share/b.txt", BK.objects, "a refused put writes nothing at all")

        replaced = run("put", files=[str(other)], replace=True)
        self.assertEqual([e["path"] for e in replaced.data.replaced], ["a.txt"])
        self.assertEqual(BK.objects["share/a.txt"]["body"], b"second")

    def test_a_put_racing_another_writer_is_refused_not_lost(self):
        mine = data_file("put3/race.txt", b"mine")
        BK.race["share/race.txt"] = b"theirs"
        result = run("put", files=[str(mine)])
        self.assertEqual(result.outcome, "finding")
        self.assertIn("written by someone else during this put", result["findings"][0])
        self.assertEqual(BK.objects["share/race.txt"]["body"], b"theirs")

    def test_a_put_cannot_reach_the_secrets_folder(self):
        secret = D.root / "secrets" / "secret"  # outside every root the daemon mounts
        result = run("put", files=[str(secret)])
        self.assertEqual(result.outcome, "usage", result.summary)
        self.assertEqual(BK.objects, {})

    def test_a_folder_get_passes_over_folder_markers(self):
        BK.put("share/marked/", b"")
        BK.put("share/marked/a.txt", b"a", {"sha256": hashlib.sha256(b"a").hexdigest()})
        result = run("get", path="marked/", to=str(D.out / "got4"))
        self.assertEqual(result.outcome, "ok", result.summary)
        self.assertEqual([f["path"] for f in result.data.files], ["marked/a.txt"])

    def test_tmp_is_its_own_area(self):
        scratch = data_file("put4/scratch.log", b"log")
        self.assertEqual(run("put", files=[str(scratch)], area="tmp").outcome, "ok")
        self.assertIn("tmp/scratch.log", BK.objects)
        self.assertEqual(run("list").data.files, [])
        self.assertEqual([f["path"] for f in run("list", area="tmp").data.files], ["scratch.log"])

    def test_a_get_never_writes_outside_its_folder_or_keeps_altered_bytes(self):
        BK.put("share/drop/../escape.txt", b"x")
        BK.put("share/drop/CON.txt", b"x")
        BK.put("share/drop/ok.txt", b"fine", {"sha256": hashlib.sha256(b"fine").hexdigest()})
        BK.put("share/drop/altered.bin", b"changed", {"sha256": hashlib.sha256(b"original").hexdigest()})
        result = run("get", path="drop/", to=str(D.out / "got2"))
        self.assertEqual(result.outcome, "finding")
        self.assertEqual([f["path"] for f in result.data.files], ["drop/ok.txt"])
        self.assertEqual(sorted(result.data.skipped), ["drop/../escape.txt", "drop/CON.txt", "drop/altered.bin"])
        self.assertFalse((D.out / "escape.txt").exists())
        self.assertEqual(sorted(p.name for p in (D.out / "got2").iterdir()), ["ok.txt"])

    def test_a_get_replaces_a_local_file_only_when_asked(self):
        BK.put("share/f.txt", b"remote", {"sha256": hashlib.sha256(b"remote").hexdigest()})
        target = D.out / "got3"
        target.mkdir()
        (target / "f.txt").write_bytes(b"local")
        self.assertEqual(run("get", path="f.txt", to=str(target)).outcome, "finding")
        self.assertEqual((target / "f.txt").read_bytes(), b"local")
        self.assertEqual(run("get", path="f.txt", to=str(target), replace=True).outcome, "ok")
        self.assertEqual((target / "f.txt").read_bytes(), b"remote")
        kept = run("get", path="f.txt", to=str(target))
        self.assertTrue(kept.data.files[0]["kept"])

    def test_a_listing_follows_every_page_and_sees_each_change(self):
        for n in range(5):
            BK.put(f"share/many/{n}.txt", b"x")
        self.assertEqual(len(run("list", path="many", limit=1000).data.files), 5)
        BK.put("share/many/5.txt", b"x")
        self.assertEqual(len(run("list", path="many").data.files), 6, "a listing is never answered from a cache")
        limited = run("list", path="many", limit=2)
        self.assertEqual((len(limited.data.files), limited.data.more), (2, True))

    def test_a_listing_follows_continuation_tokens(self):
        bucket = space.Bucket(space.load({"spaces": {"t": {"base_url": BK.url, "bucket": "team-share",
                                                            "key_id_secret": "a", "secret": "b"}}}, None),
                              KEY_ID, SECRET, user_agent="t", timeout=10)
        for n in range(2500):
            BK.objects[f"share/pages/{n:04}"] = {"body": b"", "meta": {}, "etag": "e", "content_type": "x"}
        files, _, more = bucket.list("share/pages/", delimiter=False, limit=10000)
        self.assertEqual((len(files), more), (2500, False))

    def test_read_refuses_binary_and_says_when_it_truncated(self):
        BK.put("share/blob.bin", b"\xff\xfe\x00binary")
        self.assertEqual(run("read", path="blob.bin").outcome, "finding")
        BK.put("share/long.txt", "é".encode() * 10)
        cut = run("read", path="long.txt", max_bytes=5)
        self.assertEqual((cut.data.content, cut.data.truncated), ("éé", True))
        self.assertEqual(run("read", path="absent.txt").outcome, "finding")

    def test_remove_names_what_it_removed_and_what_was_not_there(self):
        BK.put("share/r/one.txt", b"1")
        result = run("remove", paths=["r/one.txt", "r/two.txt"])
        self.assertEqual(result.outcome, "finding")
        self.assertEqual((result.data.removed, result.data.missing), (["r/one.txt"], ["r/two.txt"]))
        self.assertNotIn("share/r/one.txt", BK.objects)
        self.assertEqual(run("remove", paths=["r/"]).outcome, "usage", "a folder is never removed at once")

    def test_a_link_downloads_with_no_key_until_it_expires(self):
        BK.put("share/links/build.zip", b"zip bytes")
        result = run("link", path="links/build.zip", expires="10m")
        self.assertEqual(result.outcome, "ok", result.summary)
        with urllib.request.urlopen(result.data.url, timeout=10) as answer:
            self.assertEqual(answer.read(), b"zip bytes")
        tampered = result.data.url.replace("build.zip", "other.zip")
        with self.assertRaises(urllib.error.HTTPError) as refused:
            urllib.request.urlopen(tampered, timeout=10)
        self.assertEqual(refused.exception.code, 403)
        refused.exception.close()
        old = space.presign("GET", f"{BK.url}/team-share/share/links/build.zip", key_id=KEY_ID, secret=SECRET,
                            region="auto", expires=60, now=time.time() - 120)
        with self.assertRaises(urllib.error.HTTPError) as expired:
            urllib.request.urlopen(old, timeout=10)
        self.assertEqual(expired.exception.code, 403)
        expired.exception.close()
        self.assertEqual(run("link", path="links/absent.zip").outcome, "finding")
        self.assertEqual(run("link", path="links/build.zip", expires="8d").outcome, "usage")

    def test_a_machine_without_its_key_is_told_what_to_add(self):
        result = C.submit("share.list", {"space": "nokey"}).result(timeout=60)
        self.assertEqual(result.outcome, "environment")
        self.assertIn("[secrets.share_absent_id]", result.summary)

    def test_a_refused_key_says_so(self):
        good = BK.keys.pop(KEY_ID)
        try:
            result = run("list")
        finally:
            BK.keys[KEY_ID] = good
        self.assertEqual(result.outcome, "environment")
        self.assertIn("refused this machine's key", result.summary)


if __name__ == "__main__":
    unittest.main()
