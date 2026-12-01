// The gate's cryptography, on the runtime's WebCrypto: the GitHub App's RS256 token, runners' RS256 signatures and
// GitHub's webhook HMAC. Nothing compares a secret with ===: HMAC is checked by crypto.subtle.verify.

const encoder = new TextEncoder();

export function base64url(bytes: ArrayBuffer | Uint8Array): string {
	const view = bytes instanceof Uint8Array ? bytes : new Uint8Array(bytes);
	let text = "";
	for (const byte of view) text += String.fromCharCode(byte);
	return btoa(text).replaceAll("+", "-").replaceAll("/", "_").replace(/=+$/, "");
}

export function fromBase64url(text: string): Uint8Array {
	if (!/^[A-Za-z0-9_-]*$/.test(text)) throw new Error("not base64url");
	const padded = text.replaceAll("-", "+").replaceAll("_", "/") + "=".repeat((4 - (text.length % 4)) % 4);
	return Uint8Array.from(atob(padded), (c) => c.charCodeAt(0));
}

export async function sha256Hex(data: Uint8Array | string): Promise<string> {
	const bytes = typeof data === "string" ? encoder.encode(data) : data;
	const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", bytes));
	return Array.from(digest, (b) => b.toString(16).padStart(2, "0")).join("");
}

/** The DER of a PEM block with ``label`` (``RSA PRIVATE KEY``, ``PRIVATE KEY``, ``PUBLIC KEY``). */
export function pemBody(pem: string, label: string): Uint8Array {
	const text = pem.replace(/\r\n/g, "\n").trim();
	const begin = `-----BEGIN ${label}-----`;
	const end = `-----END ${label}-----`;
	if (!text.startsWith(begin) || !text.endsWith(end)) throw new Error(`not a ${label} PEM`);
	const body = text.slice(begin.length, -end.length).replace(/\s+/g, "");
	return Uint8Array.from(atob(body), (c) => c.charCodeAt(0));
}

function derLength(length: number): Uint8Array {
	if (length < 0x80) return Uint8Array.of(length);
	const bytes: number[] = [];
	for (let n = length; n > 0; n >>= 8) bytes.unshift(n & 0xff);
	return Uint8Array.of(0x80 | bytes.length, ...bytes);
}

function der(tag: number, contents: Uint8Array): Uint8Array {
	const length = derLength(contents.length);
	const out = new Uint8Array(1 + length.length + contents.length);
	out[0] = tag;
	out.set(length, 1);
	out.set(contents, 1 + length.length);
	return out;
}

function concat(...parts: Uint8Array[]): Uint8Array {
	const out = new Uint8Array(parts.reduce((n, p) => n + p.length, 0));
	let at = 0;
	for (const part of parts) {
		out.set(part, at);
		at += part.length;
	}
	return out;
}

// version 0, and the AlgorithmIdentifier of rsaEncryption (1.2.840.113549.1.1.1) with NULL parameters
const PKCS8_RSA_PREFIX = concat(
	der(0x02, Uint8Array.of(0)),
	der(0x30, concat(der(0x06, Uint8Array.from([0x2a, 0x86, 0x48, 0x86, 0xf7, 0x0d, 0x01, 0x01, 0x01])), Uint8Array.of(0x05, 0x00))),
);

/** A PKCS#1 RSA private key (as GitHub gives an App's key) wrapped as PKCS#8, the form WebCrypto imports. */
export function pkcs1ToPkcs8(pkcs1: Uint8Array): Uint8Array {
	return der(0x30, concat(PKCS8_RSA_PREFIX, der(0x04, pkcs1)));
}

const RS256 = { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" } as const;

/** The App's private key from PEM: PKCS#1 (``RSA PRIVATE KEY``) or PKCS#8 (``PRIVATE KEY``). */
export async function importAppKey(pem: string): Promise<CryptoKey> {
	const pkcs8 = pem.includes("BEGIN RSA PRIVATE KEY")
		? pkcs1ToPkcs8(pemBody(pem, "RSA PRIVATE KEY"))
		: pemBody(pem, "PRIVATE KEY");
	return crypto.subtle.importKey("pkcs8", pkcs8, RS256, false, ["sign"]);
}

export async function importRunnerKey(pem: string): Promise<CryptoKey> {
	return crypto.subtle.importKey("spki", pemBody(pem, "PUBLIC KEY"), RS256, false, ["verify"]);
}

/** The JSON Web Token a GitHub App signs: issued a minute ago, for nine minutes. */
export async function appJwt(key: CryptoKey, issuer: string, now: number): Promise<string> {
	const issued = Math.floor(now / 1000) - 60;
	const header = base64url(encoder.encode(JSON.stringify({ alg: "RS256", typ: "JWT" })));
	const claims = base64url(encoder.encode(JSON.stringify({ iat: issued, exp: issued + 600, iss: issuer })));
	const signature = await crypto.subtle.sign(RS256, key, encoder.encode(`${header}.${claims}`));
	return `${header}.${claims}.${base64url(signature)}`;
}

export async function verifyRs256(key: CryptoKey, signature: Uint8Array, message: string): Promise<boolean> {
	return crypto.subtle.verify(RS256, key, signature, encoder.encode(message));
}

/** Whether ``header`` (X-Hub-Signature-256: ``sha256=<hex>``) is the HMAC of ``body`` under ``secret``. */
export async function verifyWebhook(secret: string, body: Uint8Array, header: string | null): Promise<boolean> {
	const found = /^sha256=([0-9a-f]{64})$/.exec(header ?? "");
	if (!found || !secret) return false;
	const key = await crypto.subtle.importKey("raw", encoder.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, [
		"verify",
	]);
	const given = Uint8Array.from(found[1].match(/../g)!.map((h) => parseInt(h, 16)));
	return crypto.subtle.verify("HMAC", key, given, body);
}

export function randomToken(bytes = 24): string {
	return base64url(crypto.getRandomValues(new Uint8Array(bytes)));
}
