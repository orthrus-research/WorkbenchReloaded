// What the Workers runtime itself accepts, where it differs from Node's fetch, and the GitHub client held to it: the
// client is driven through a stand-in for fetch that builds each Request as the runtime would, so an option the
// runtime refuses fails here and not on the first real delivery.

import { afterEach, describe, expect, it, vi } from "vite-plus/test";
import { AppGitHub, GitHubError } from "../src/github.ts";

const RS256 = { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" } as const;

async function appKeyPem(): Promise<string> {
	const pair = (await crypto.subtle.generateKey({ ...RS256, modulusLength: 2048, publicExponent: Uint8Array.of(1, 0, 1) }, true, [
		"sign",
		"verify",
	])) as CryptoKeyPair;
	const der = new Uint8Array((await crypto.subtle.exportKey("pkcs8", pair.privateKey)) as ArrayBuffer);
	const body = btoa(String.fromCharCode(...der));
	return `-----BEGIN PRIVATE KEY-----\n${body.match(/.{1,64}/g)!.join("\n")}\n-----END PRIVATE KEY-----\n`;
}

afterEach(() => vi.restoreAllMocks());

describe("the runtime's fetch", () => {
	it("refuses redirect: error, which Node accepts, and takes redirect: manual", async () => {
		await expect(fetch("https://example.invalid/", { redirect: "error" } as RequestInit)).rejects.toThrow(/redirect/i);
		expect(() => new Request("https://example.invalid/", { redirect: "manual" })).not.toThrow();
	});
});

describe("the GitHub client", () => {
	it("makes only requests the runtime takes, and refuses to follow a redirect", async () => {
		const seen: { url: string; redirect: string }[] = [];
		vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
			const request = new Request(input as string, init); // throws where the runtime would
			seen.push({ url: request.url, redirect: request.redirect });
			if (request.url.endsWith("/installation")) return Response.json({ id: 55 });
			if (request.url.includes("/access_tokens")) return Response.json({ token: "t", expires_at: "2099-01-01T00:00:00Z" });
			if (request.url.endsWith("/pulls/4")) return Response.json({ number: 4, state: "open", head: { sha: "a".repeat(40) }, base: { ref: "main" }, user: { login: "x" } });
			return new Response(null, { status: 302, headers: { Location: "https://elsewhere.invalid/" } });
		});
		const github = new AppGitHub(await appKeyPem(), "Iv23test", "wb/gate");
		expect(await github.pull("org/demo", 4)).toMatchObject({ number: 4, base_ref: "main" });
		expect(seen.every((s) => s.redirect === "manual")).toBe(true);
		await expect(github.branchTip("org/demo", "main")).rejects.toBeInstanceOf(GitHubError);
	});
});
