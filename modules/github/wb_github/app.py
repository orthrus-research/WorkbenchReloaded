"""A GitHub App's own credentials, standard library only: its private key read from PEM, the RS256 JSON Web Token
GitHub asks an App to sign, and nothing else.

GitHub gives an App's private key as PKCS#1 PEM (``BEGIN RSA PRIVATE KEY``); OpenSSL 3 writes PKCS#8 (``BEGIN
PRIVATE KEY``). Both are read. An encrypted key, or a key that is not RSA, is refused by name: the key is kept in
Workbench's secrets, which are the protection a passphrase would otherwise be.

RS256 is RSASSA-PKCS1-v1_5 with SHA-256 (RFC 8017 8.2 and 9.2), so a signature is the same bytes every time for a
key and a message, and the tests hold it to OpenSSL's. Python's ``pow`` does not take the same time for every
input, so the signing is blinded with a fresh random factor, and each signature is checked with the public exponent
before it is used, so a fault in the arithmetic never sends a signature that would give the key away."""

from __future__ import annotations

import base64
import hashlib
import json
import math
import secrets
import time
from dataclasses import dataclass

# DigestInfo for SHA-256 (RFC 8017 9.2, note 1): what EMSA-PKCS1-v1_5 puts in front of the digest
SHA256_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")
RSA_ENCRYPTION = bytes.fromhex("2a864886f70d010101")  # 1.2.840.113549.1.1.1, the OID of an RSA key in PKCS#8
JWT_SECONDS = 540  # GitHub takes a token for at most ten minutes; nine leave room for a clock that runs fast
CLOCK_SKEW = 60  # iat is set this far back, as GitHub advises, for a clock that runs slow


class KeyProblem(ValueError):
    """The private key cannot be used: not PEM, encrypted, not RSA, or not a well-formed key."""


@dataclass(frozen=True)
class RsaKey:
    n: int
    e: int
    d: int
    p: int
    q: int
    dp: int
    dq: int
    qinv: int

    @property
    def size(self) -> int:
        """The modulus's length in bytes: every signature is this long."""
        return (self.n.bit_length() + 7) // 8


# ---------------------------------------------------------------------------------------------
# reading the key

def _der(data: bytes, at: int = 0) -> tuple[int, bytes, int]:
    """One DER element at ``at``: (tag, contents, the offset after it)."""
    if at + 2 > len(data):
        raise KeyProblem("the key ends inside a DER element")
    tag, length, at = data[at], data[at + 1], at + 2
    if length & 0x80:
        count = length & 0x7F
        if count == 0 or count > 4 or at + count > len(data):
            raise KeyProblem("the key has a DER length that cannot be read")
        length, at = int.from_bytes(data[at:at + count], "big"), at + count
    if at + length > len(data):
        raise KeyProblem("the key ends inside a DER element")
    return tag, data[at:at + length], at + length


def _sequence(data: bytes) -> list[tuple[int, bytes]]:
    """The elements of a DER SEQUENCE's contents."""
    items, at = [], 0
    while at < len(data):
        tag, contents, at = _der(data, at)
        items.append((tag, contents))
    return items


def _integer(item: tuple[int, bytes]) -> int:
    tag, contents = item
    if tag != 0x02 or not contents:
        raise KeyProblem("the key holds something else where an INTEGER belongs")
    return int.from_bytes(contents, "big", signed=True)


def _pkcs1(der: bytes) -> RsaKey:
    tag, body, end = _der(der)
    if tag != 0x30 or end != len(der):
        raise KeyProblem("an RSA private key is one DER SEQUENCE")
    items = _sequence(body)
    if len(items) < 9:
        raise KeyProblem("an RSA private key has nine INTEGERs")
    version, n, e, d, p, q, dp, dq, qinv = (_integer(i) for i in items[:9])
    if version != 0:
        raise KeyProblem("the RSA key is multi-prime (version 1), which is not read")
    key = RsaKey(n, e, d, p, q, dp, dq, qinv)
    if p * q != n or n.bit_length() < 2048 or (qinv * q) % p != 1 or e < 3:
        raise KeyProblem("the RSA key's numbers do not agree, or the key is shorter than 2048 bits")
    return key


def _pkcs8(der: bytes) -> RsaKey:
    tag, body, end = _der(der)
    if tag != 0x30 or end != len(der):
        raise KeyProblem("a PKCS#8 private key is one DER SEQUENCE")
    items = _sequence(body)
    if len(items) < 3 or items[1][0] != 0x30 or items[2][0] != 0x04:
        raise KeyProblem("the PKCS#8 key is not version, algorithm and key")
    algorithm = _sequence(items[1][1])
    if not algorithm or algorithm[0] != (0x06, RSA_ENCRYPTION):
        raise KeyProblem("the key is not an RSA key; a GitHub App's key is RSA")
    return _pkcs1(items[2][1])


def read_key(pem: str) -> RsaKey:
    """The RSA private key in ``pem``: PKCS#1 (``RSA PRIVATE KEY``, as GitHub gives it) or PKCS#8 (``PRIVATE KEY``)."""
    text = pem.replace("\r\n", "\n").strip()
    if "ENCRYPTED" in text.split("\n", 1)[0] or "Proc-Type: 4,ENCRYPTED" in text:
        raise KeyProblem("the key is encrypted; keep the key GitHub gave, unencrypted, in Workbench's secrets")
    for label, reader in (("RSA PRIVATE KEY", _pkcs1), ("PRIVATE KEY", _pkcs8)):
        begin, end = f"-----BEGIN {label}-----", f"-----END {label}-----"
        if text.startswith(begin) and text.endswith(end):
            body = "".join(text[len(begin):-len(end)].split())
            try:
                der = base64.b64decode(body, validate=True)
            except ValueError:
                raise KeyProblem("the key's PEM body is not base64") from None
            return reader(der)
    raise KeyProblem("the key is not a PEM private key (BEGIN RSA PRIVATE KEY or BEGIN PRIVATE KEY)")


# ---------------------------------------------------------------------------------------------
# signing

def _emsa(message: bytes, size: int) -> int:
    """EMSA-PKCS1-v1_5 of ``message`` for a ``size``-byte modulus, as an integer."""
    t = SHA256_PREFIX + hashlib.sha256(message).digest()
    if size < len(t) + 11:
        raise KeyProblem("the key is too short for a SHA-256 signature")
    return int.from_bytes(b"\x00\x01" + b"\xff" * (size - len(t) - 3) + b"\x00" + t, "big")


def sign(key: RsaKey, message: bytes) -> bytes:
    """The RS256 signature of ``message``: blinded, computed by the Chinese remainder theorem, and checked with the
    public exponent before it is returned."""
    m = _emsa(message, key.size)
    while True:
        r = secrets.randbelow(key.n - 2) + 2
        if math.gcd(r, key.n) == 1:
            break
    blinded = (m * pow(r, key.e, key.n)) % key.n
    s1, s2 = pow(blinded, key.dp, key.p), pow(blinded, key.dq, key.q)
    s = (s2 + ((key.qinv * (s1 - s2)) % key.p) * key.q) % key.n
    s = (s * pow(r, -1, key.n)) % key.n
    if pow(s, key.e, key.n) != m:
        raise ArithmeticError("the signature did not verify with the key's public exponent; it was not used")
    return s.to_bytes(key.size, "big")


# ---------------------------------------------------------------------------------------------
# a runner's own key pair

def _probable_prime(bits: int) -> int:
    """A random prime of ``bits`` bits (Miller-Rabin, 64 rounds: an error chance below 2^-128)."""
    small = [p for p in range(3, 2000, 2) if all(p % d for d in range(3, int(p ** 0.5) + 1, 2))]
    while True:
        candidate = secrets.randbits(bits) | (1 << (bits - 1)) | (1 << (bits - 2)) | 1
        if any(candidate % p == 0 for p in small):
            continue
        d, r = candidate - 1, 0
        while d % 2 == 0:
            d, r = d // 2, r + 1
        for _ in range(64):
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


def generate_key(bits: int = 3072) -> RsaKey:
    """A new RSA key pair (e = 65537), for a runner to sign its verdicts with."""
    e = 65537
    while True:
        p, q = _probable_prime(bits // 2), _probable_prime(bits // 2)
        if p == q or math.gcd(e, (p - 1) * (q - 1)) != 1 or (p * q).bit_length() != bits:
            continue
        if p < q:
            p, q = q, p
        d = pow(e, -1, (p - 1) * (q - 1))
        return RsaKey(p * q, e, d, p, q, d % (p - 1), d % (q - 1), pow(q, -1, p))


def _der_out(tag: int, contents: bytes) -> bytes:
    n = len(contents)
    if n < 0x80:
        return bytes([tag, n]) + contents
    size = (n.bit_length() + 7) // 8
    return bytes([tag, 0x80 | size]) + n.to_bytes(size, "big") + contents


def _der_int(value: int) -> bytes:
    return _der_out(0x02, value.to_bytes(value.bit_length() // 8 + 1, "big", signed=True))


def _pem(label: str, der: bytes) -> str:
    body = base64.b64encode(der).decode("ascii")
    lines = "\n".join(body[i:i + 64] for i in range(0, len(body), 64))
    return f"-----BEGIN {label}-----\n{lines}\n-----END {label}-----\n"


def private_pem(key: RsaKey) -> str:
    """The key as PKCS#1 PEM (``RSA PRIVATE KEY``), which read_key reads back."""
    fields = (0, key.n, key.e, key.d, key.p, key.q, key.dp, key.dq, key.qinv)
    return _pem("RSA PRIVATE KEY", _der_out(0x30, b"".join(_der_int(v) for v in fields)))


def public_pem(key: RsaKey) -> str:
    """The public half as SPKI PEM (``PUBLIC KEY``), the form the gate imports."""
    algorithm = _der_out(0x30, _der_out(0x06, RSA_ENCRYPTION) + b"\x05\x00")
    rsa_public = _der_out(0x30, _der_int(key.n) + _der_int(key.e))
    return _pem("PUBLIC KEY", _der_out(0x30, algorithm + _der_out(0x03, b"\x00" + rsa_public)))


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def app_jwt(key: RsaKey, issuer: str, now: float | None = None) -> str:
    """The JSON Web Token a GitHub App signs to ask for an installation token: RS256, issued by the App (its
    client ID, or its numeric app ID), valid from a minute ago for nine minutes."""
    issued = int(now if now is not None else time.time()) - CLOCK_SKEW
    header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode())
    claims = _b64url(json.dumps({"iat": issued, "exp": issued + CLOCK_SKEW + JWT_SECONDS, "iss": str(issuer)},
                                separators=(",", ":")).encode())
    signing_input = f"{header}.{claims}".encode("ascii")
    return f"{header}.{claims}.{_b64url(sign(key, signing_input))}"
