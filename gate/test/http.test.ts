// The Worker's front door: GitHub's webhook HMAC and deliveries taken once, runners' signed requests, and the App
// key's PKCS#1 form.

import { applyD1Migrations, env, SELF } from "cloudflare:test";
import { beforeAll, beforeEach, describe, expect, it } from "vite-plus/test";
import { appJwt, base64url, fromBase64url, importAppKey, pemBody, sha256Hex } from "../src/crypto.ts";

const encoder = new TextEncoder();
const RS256 = { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" } as const;

function pem(label: string, der: ArrayBuffer | Uint8Array): string {
	const body = btoa(String.fromCharCode(...new Uint8Array(der)));
	return `-----BEGIN ${label}-----\n${body.match(/.{1,64}/g)!.join("\n")}\n-----END ${label}-----\n`;
}

async function keyPair(): Promise<CryptoKeyPair> {
	return (await crypto.subtle.generateKey({ ...RS256, modulusLength: 2048, publicExponent: Uint8Array.of(1, 0, 1) }, true, [
		"sign",
		"verify",
	])) as CryptoKeyPair;
}

async function hmac(body: string, secret = "test-webhook-secret"): Promise<string> {
	const key = await crypto.subtle.importKey("raw", encoder.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
	const mac = new Uint8Array(await crypto.subtle.sign("HMAC", key, encoder.encode(body)));
	return "sha256=" + Array.from(mac, (b) => b.toString(16).padStart(2, "0")).join("");
}

function hook(body: string, signature: string, delivery = "d1", event = "ping") {
	return SELF.fetch("https://gate.test/github/webhook", {
		method: "POST",
		body,
		headers: { "X-Hub-Signature-256": signature, "X-GitHub-Delivery": delivery, "X-GitHub-Event": event },
	});
}

let runnerKey: CryptoKeyPair;

async function signed(path: string, body: string, opts: { runner?: string; time?: number; key?: CryptoKey; signBody?: string } = {}) {
	const time = opts.time ?? Math.floor(Date.now() / 1000);
	const message = `POST\n${path}\n${time}\n${await sha256Hex(opts.signBody ?? body)}`;
	const signature = base64url(await crypto.subtle.sign(RS256, opts.key ?? runnerKey.privateKey, encoder.encode(message)));
	return SELF.fetch(`https://gate.test${path}`, {
		method: "POST",
		body,
		headers: { Authorization: `WB-Runner runner=${opts.runner ?? "r1"}, time=${time}, signature=${signature}` },
	});
}

beforeAll(async () => {
	await applyD1Migrations(env.DB, env.TEST_MIGRATIONS);
	runnerKey = await keyPair();
});

beforeEach(async () => {
	for (const table of ["repos", "runners", "heads", "runs", "verdicts", "deliveries"]) await env.DB.prepare(`DELETE FROM ${table}`).run();
	const spki = (await crypto.subtle.exportKey("spki", runnerKey.publicKey)) as ArrayBuffer;
	await env.DB.prepare("INSERT INTO runners (id, public_key, projects, operator, active, added) VALUES ('r1', ?, '[\"demo\"]', 'boss', 1, 0)")
		.bind(pem("PUBLIC KEY", spki))
		.run();
	await env.DB.prepare("INSERT INTO runners (id, public_key, projects, operator, active, added) VALUES ('gone', ?, '[\"demo\"]', 'x', 0, 0)")
		.bind(pem("PUBLIC KEY", spki))
		.run();
});

describe("webhooks", () => {
	it("are refused without GitHub's signature under the webhook secret", async () => {
		const body = JSON.stringify({ zen: "hi" });
		expect((await hook(body, "")).status).toBe(401);
		expect((await hook(body, await hmac(body, "another secret"))).status).toBe(401);
		expect((await hook(body + " ", await hmac(body))).status).toBe(401);
		expect((await hook(body, await hmac(body))).status).toBe(200);
	});

	it("are taken once per delivery", async () => {
		const body = JSON.stringify({ repository: { full_name: "org/unwatched" } });
		expect(await (await hook(body, await hmac(body), "same")).text()).toContain("not watched");
		expect(await (await hook(body, await hmac(body), "same")).text()).toContain("already taken");
	});
});

describe("runner requests", () => {
	it("are taken from an active runner whose signature of the method, path, time and body verifies", async () => {
		expect((await signed("/runner/lease", "{}")).status).toBe(204);
	});

	it("are refused unsigned, from an unknown or revoked runner, out of time, or for another body", async () => {
		const unsigned = await SELF.fetch("https://gate.test/runner/lease", { method: "POST", body: "{}" });
		expect(unsigned.status).toBe(401);
		expect((await signed("/runner/lease", "{}", { runner: "nobody" })).status).toBe(401);
		expect((await signed("/runner/lease", "{}", { runner: "gone" })).status).toBe(401);
		expect((await signed("/runner/lease", "{}", { time: Math.floor(Date.now() / 1000) - 600 })).status).toBe(401);
		expect((await signed("/runner/lease", "{}", { signBody: '{"other":1}' })).status).toBe(401);
		const stranger = await keyPair();
		expect((await signed("/runner/lease", "{}", { key: stranger.privateKey })).status).toBe(401);
	});

	it("a verdict changed after it was signed is refused before it is read", async () => {
		const response = await signed("/runner/verdict", '{"outcome":"ok","run":"x"}', { signBody: '{"outcome":"finding","run":"x"}' });
		expect(response.status).toBe(401);
	});
});

describe("the App's key", () => {
	it("is read in GitHub's PKCS#1 form, and signs a token that verifies", async () => {
		const pair = await keyPair();
		// PKCS#8 holds PKCS#1 as its last element, an OCTET STRING: take it out, as GitHub would give the key
		const pkcs8 = new Uint8Array((await crypto.subtle.exportKey("pkcs8", pair.privateKey)) as ArrayBuffer);
		const at = pkcs8.length - 1;
		let start = -1;
		for (let i = 0; i < at; i++) {
			if (pkcs8[i] !== 0x04) continue;
			const lengthByte = pkcs8[i + 1];
			const count = lengthByte & 0x80 ? lengthByte & 0x7f : 0;
			const length = count ? Number(pkcs8.slice(i + 2, i + 2 + count).reduce((n, b) => n * 256 + b, 0)) : lengthByte;
			const begins = i + 2 + count;
			if (begins + length === pkcs8.length) {
				start = begins;
				break;
			}
		}
		expect(start).toBeGreaterThan(0);
		const pkcs1 = pem("RSA PRIVATE KEY", pkcs8.slice(start));
		expect(pemBody(pkcs1, "RSA PRIVATE KEY")[0]).toBe(0x30);
		const token = await appJwt(await importAppKey(pkcs1), "Iv23test", 1_800_000_000_000);
		const [header, claims, signature] = token.split(".");
		expect(JSON.parse(new TextDecoder().decode(fromBase64url(claims)))).toEqual({ iat: 1_799_999_940, exp: 1_800_000_540, iss: "Iv23test" });
		expect(await crypto.subtle.verify(RS256, pair.publicKey, fromBase64url(signature), encoder.encode(`${header}.${claims}`))).toBe(true);
	});
});
