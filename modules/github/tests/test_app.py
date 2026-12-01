"""A GitHub App's credentials: the private key read from PKCS#1 and PKCS#8 PEM, RS256 signatures held to OpenSSL's
byte for byte (they are deterministic), and the App's JSON Web Token.

Keys are made for each run, never kept in the repository: by OpenSSL where it is on PATH, and in any case by a small
generator here, so the signing is checked on a machine without OpenSSL too."""

import base64
import hashlib
import json
import secrets
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
sys.path.insert(0, str(REPO / "modules" / "github"))

from wb_github import app  # noqa: E402

OPENSSL = shutil.which("openssl")


# ---------------------------------------------------------------------------------------------
# a key of our own, for machines without OpenSSL

def _probable_prime(bits: int) -> int:
    small = [p for p in range(3, 2000, 2) if all(p % d for d in range(3, int(p ** 0.5) + 1, 2))]
    while True:
        candidate = secrets.randbits(bits) | (1 << (bits - 1)) | (1 << (bits - 2)) | 1
        if any(candidate % p == 0 for p in small):
            continue
        d, r = candidate - 1, 0
        while d % 2 == 0:
            d, r = d // 2, r + 1
        for _ in range(40):
            x = pow(secrets.randbelow(candidate - 3) + 2, d, candidate)
            if x in (1, candidate - 1):
                continue
            for _ in range(r - 1):
                x = pow(x, 2, candidate)
                if x == candidate - 1:
                    break
            else:
                break
        else:
            return candidate


def _der(tag: int, contents: bytes) -> bytes:
    n = len(contents)
    length = bytes([n]) if n < 0x80 else bytes([0x80 | ((n.bit_length() + 7) // 8)]) + n.to_bytes(
        (n.bit_length() + 7) // 8, "big")
    return bytes([tag]) + length + contents


def _int(value: int) -> bytes:
    return _der(0x02, value.to_bytes(value.bit_length() // 8 + 1, "big", signed=True))


def generated_pem(bits: int = 2048) -> str:
    e = 65537
    while True:
        p, q = _probable_prime(bits // 2), _probable_prime(bits // 2)
        phi = (p - 1) * (q - 1)
        if p != q and phi % e and (p * q).bit_length() == bits:
            break
    if p < q:
        p, q = q, p
    n, d = p * q, pow(e, -1, (p - 1) * (q - 1))
    der = _der(0x30, b"".join(_int(v) for v in (0, n, e, d, p, q, d % (p - 1), d % (q - 1), pow(q, -1, p))))
    body = base64.b64encode(der).decode()
    lines = "\n".join(body[i:i + 64] for i in range(0, len(body), 64))
    return f"-----BEGIN RSA PRIVATE KEY-----\n{lines}\n-----END RSA PRIVATE KEY-----\n"


def verifies(key: app.RsaKey, message: bytes, signature: bytes) -> bool:
    """RSASSA-PKCS1-v1_5 verification with SHA-256, written out independently of the signer."""
    if len(signature) != key.size:
        return False
    em = pow(int.from_bytes(signature, "big"), key.e, key.n).to_bytes(key.size, "big")
    t = bytes.fromhex("3031300d060960864801650304020105000420") + hashlib.sha256(message).digest()
    return em == b"\x00\x01" + b"\xff" * (key.size - len(t) - 3) + b"\x00" + t


class Signing(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pem = generated_pem()
        cls.key = app.read_key(cls.pem)

    def test_a_signature_verifies_and_is_the_same_bytes_every_time(self):
        first = app.sign(self.key, b"wb/gate")
        self.assertEqual(len(first), 256)
        self.assertTrue(verifies(self.key, b"wb/gate", first))
        self.assertEqual(app.sign(self.key, b"wb/gate"), first, "blinding must not change the signature")
        self.assertFalse(verifies(self.key, b"wb/gatE", first))

    def test_the_apps_token_is_rs256_signed_issued_by_the_app_and_short_lived(self):
        token = app.app_jwt(self.key, "Iv23liExample", now=1_800_000_000)
        header, claims, signature = token.split(".")
        pad = lambda s: base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))  # noqa: E731
        self.assertEqual(json.loads(pad(header)), {"alg": "RS256", "typ": "JWT"})
        self.assertEqual(json.loads(pad(claims)), {"iat": 1_800_000_000 - 60, "exp": 1_800_000_000 + 540,
                                                   "iss": "Iv23liExample"})
        self.assertTrue(verifies(self.key, f"{header}.{claims}".encode(), pad(signature)))
        self.assertNotIn("=", token)

    def test_crlf_and_extra_whitespace_in_the_pem_are_read(self):
        self.assertEqual(app.read_key(self.pem.replace("\n", "\r\n") + "\r\n\r\n"), self.key)

    def test_an_encrypted_a_foreign_a_short_or_a_damaged_key_is_refused_by_name(self):
        cases = {
            "encrypted": "-----BEGIN ENCRYPTED PRIVATE KEY-----\nAAAA\n-----END ENCRYPTED PRIVATE KEY-----",
            "not PEM": "ssh-rsa AAAAB3NzaC1yc2E",
            "base64": "-----BEGIN RSA PRIVATE KEY-----\n!!!!\n-----END RSA PRIVATE KEY-----",
            "DER": "-----BEGIN RSA PRIVATE KEY-----\nMIIB\n-----END RSA PRIVATE KEY-----",
            "short": generated_pem(1024),
        }
        for name, pem in cases.items():
            with self.assertRaises(app.KeyProblem, msg=name):
                app.read_key(pem)
        # a PKCS#8 key whose algorithm is not RSA (an EC key's OID)
        ec = _der(0x30, _int(0) + _der(0x30, _der(0x06, bytes.fromhex("2a8648ce3d0201"))) + _der(0x04, b"\x30\x00"))
        pem = "-----BEGIN PRIVATE KEY-----\n" + base64.b64encode(ec).decode() + "\n-----END PRIVATE KEY-----"
        with self.assertRaises(app.KeyProblem) as caught:
            app.read_key(pem)
        self.assertIn("not an RSA key", str(caught.exception))


@unittest.skipIf(OPENSSL is None, "OpenSSL is not on PATH")
class AgainstOpenSSL(unittest.TestCase):
    """Keys OpenSSL makes, in both forms, and OpenSSL's own signatures: ours must be the same bytes."""

    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix="wb-github-app-"))
        self.addCleanup(shutil.rmtree, self.folder, True)

    def openssl(self, *args, data: bytes | None = None) -> bytes:
        return subprocess.run([OPENSSL, *args], input=data, capture_output=True, check=True).stdout

    def test_pkcs1_and_pkcs8_keys_sign_exactly_as_openssl_does(self):
        pkcs8 = self.folder / "pkcs8.pem"
        self.openssl("genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048", "-out", str(pkcs8))
        pkcs1 = self.folder / "pkcs1.pem"
        self.openssl("rsa", "-in", str(pkcs8), "-traditional", "-out", str(pkcs1))
        self.assertIn("BEGIN PRIVATE KEY", pkcs8.read_text())
        self.assertIn("BEGIN RSA PRIVATE KEY", pkcs1.read_text())
        key = app.read_key(pkcs8.read_text())
        self.assertEqual(app.read_key(pkcs1.read_text()), key)
        for message in (b"", b"wb/gate", secrets.token_bytes(5000)):
            expected = self.openssl("dgst", "-sha256", "-sign", str(pkcs1), data=message)
            self.assertEqual(app.sign(key, message), expected)

    def test_openssl_verifies_the_apps_token(self):
        pem = self.folder / "key.pem"
        self.openssl("genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048", "-out", str(pem))
        public = self.folder / "public.pem"
        self.openssl("pkey", "-in", str(pem), "-pubout", "-out", str(public))
        header, claims, signature = app.app_jwt(app.read_key(pem.read_text()), "123456").split(".")
        signature_file = self.folder / "token.sig"
        signature_file.write_bytes(base64.urlsafe_b64decode(signature + "=" * (-len(signature) % 4)))
        said = self.openssl("dgst", "-sha256", "-verify", str(public), "-signature", str(signature_file),
                            data=f"{header}.{claims}".encode())
        self.assertIn(b"Verified OK", said)


if __name__ == "__main__":
    unittest.main()
