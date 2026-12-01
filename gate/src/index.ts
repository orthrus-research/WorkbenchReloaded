// The gate's Worker: GitHub's webhooks, runners' signed requests and the cron round. See README.md.

import { env } from "cloudflare:workers";
import { fromBase64url, importRunnerKey, sha256Hex, verifyRs256, verifyWebhook } from "./crypto.ts";
import * as gate from "./gate.ts";
import { AppGitHub, GitHubError } from "./github.ts";

const WEBHOOK_LIMIT = 5 * 1024 * 1024; // a pull request's payload is well under this
const RUNNER_LIMIT = 256 * 1024; // a verdict is small
const CLOCK_MS = 5 * 60_000;
const PULL_ACTIONS = new Set(["opened", "reopened", "synchronize", "edited", "closed", "ready_for_review"]);

function log(event: string, fields: Record<string, unknown>) {
	console.log(JSON.stringify({ event, ...fields }));
}

function deps(): gate.Deps {
	return { db: env.DB, github: new AppGitHub(env.APP_KEY, env.APP_ID, env.CHECK_NAME), now: () => Date.now(), log };
}

function text(status: number, body: string): Response {
	return new Response(body + "\n", { status, headers: { "Content-Type": "text/plain; charset=utf-8" } });
}

/** The request's body, refused past ``limit`` bytes: never read unbounded. */
async function bounded(request: Request, limit: number): Promise<Uint8Array | null> {
	const declared = Number(request.headers.get("Content-Length") ?? "0");
	if (declared > limit) return null;
	const reader = request.body?.getReader();
	if (!reader) return new Uint8Array();
	const parts: Uint8Array[] = [];
	let size = 0;
	for (;;) {
		const { done, value } = await reader.read();
		if (done) break;
		size += value.length;
		if (size > limit) {
			await reader.cancel();
			return null;
		}
		parts.push(value);
	}
	const out = new Uint8Array(size);
	let at = 0;
	for (const part of parts) {
		out.set(part, at);
		at += part.length;
	}
	return out;
}

async function webhook(request: Request): Promise<Response> {
	const body = await bounded(request, WEBHOOK_LIMIT);
	if (!body) return text(413, "too large");
	if (!(await verifyWebhook(env.WEBHOOK_SECRET, body, request.headers.get("X-Hub-Signature-256")))) return text(401, "bad signature");
	const delivery = request.headers.get("X-GitHub-Delivery") ?? "";
	const event = request.headers.get("X-GitHub-Event") ?? "";
	if (!delivery) return text(400, "no delivery id");
	const taken = await env.DB.prepare("INSERT OR IGNORE INTO deliveries (id, received) VALUES (?, ?)").bind(delivery, Date.now()).run();
	if (!taken.meta.changes) return text(200, "already taken");
	try {
		const payload = JSON.parse(new TextDecoder().decode(body));
		const name = payload?.repository?.full_name;
		const repo = typeof name === "string" ? await gate.watched(env.DB, name) : null;
		if (!repo) return text(200, "not watched");
		if (event === "pull_request" && PULL_ACTIONS.has(payload.action)) {
			await gate.onPullRequest(deps(), repo, payload.pull_request.number);
			return text(200, "pull request read");
		}
		if (event === "issue_comment" && payload.action === "created" && payload.issue?.pull_request) {
			const said = await gate.onComment(deps(), repo, payload.issue.number, {
				id: payload.comment.id,
				user: payload.comment.user?.login ?? "",
				userType: payload.comment.user?.type ?? "",
				body: String(payload.comment.body ?? ""),
			});
			return text(200, said);
		}
		return text(200, "nothing to do");
	} catch (error) {
		// Forget the delivery, so a redelivery from the App's settings is taken.
		await env.DB.prepare("DELETE FROM deliveries WHERE id = ?").bind(delivery).run();
		log("webhook failed", { delivery, event, error: String(error) });
		return text(500, "failed; redeliver it");
	}
}

/** The runner that signed ``request`` and its body, or a refusal. */
async function runnerOf(request: Request, path: string): Promise<{ runner: gate.Runner; body: string; signature: string } | Response> {
	const header = request.headers.get("Authorization") ?? "";
	const found = /^WB-Runner runner=([A-Za-z0-9._-]{1,64}), time=(\d{1,12}), signature=([A-Za-z0-9_-]{16,2048})$/.exec(header);
	if (!found) return text(401, "no runner signature");
	const [, id, time, signature] = found;
	if (Math.abs(Date.now() - Number(time) * 1000) > CLOCK_MS) return text(401, "the request's time is too far from the gate's");
	const row = await env.DB.prepare("SELECT * FROM runners WHERE id = ? AND active = 1").bind(id).first<any>();
	if (!row) return text(401, "not an active runner");
	const bytes = await bounded(request, RUNNER_LIMIT);
	if (!bytes) return text(413, "too large");
	const message = `${request.method}\n${path}\n${time}\n${await sha256Hex(bytes)}`;
	let ok = false;
	try {
		ok = await verifyRs256(await importRunnerKey(row.public_key), fromBase64url(signature), message);
	} catch {
		ok = false;
	}
	if (!ok) return text(401, "the signature does not verify");
	return { runner: { id: row.id, projects: JSON.parse(row.projects), operator: row.operator }, body: new TextDecoder().decode(bytes), signature };
}

async function runnerRequest(request: Request, path: string): Promise<Response> {
	const signed = await runnerOf(request, path);
	if (signed instanceof Response) return signed;
	const { runner, body, signature } = signed;
	try {
		if (path === "/runner/lease") {
			const leased = await gate.lease(deps(), runner);
			return leased ? Response.json(leased) : new Response(null, { status: 204 });
		}
		if (path === "/runner/renew") {
			const { run, nonce } = JSON.parse(body);
			const expires = await gate.renew(deps(), runner, String(run), String(nonce));
			return expires ? Response.json({ expires }) : text(410, "the run is no longer this runner's");
		}
		const conclusion = await gate.verdict(deps(), runner, body, signature);
		return Response.json({ conclusion });
	} catch (error) {
		if (error instanceof gate.Refused) return text(error.status, error.message);
		if (error instanceof SyntaxError) return text(400, "not JSON");
		log("runner request failed", { runner: runner.id, path, error: String(error) });
		return text(error instanceof GitHubError ? 502 : 500, "failed");
	}
}

export default {
	async fetch(request) {
		const path = new URL(request.url).pathname;
		if (request.method === "POST" && path === "/github/webhook") return webhook(request);
		if (request.method === "POST" && ["/runner/lease", "/runner/renew", "/runner/verdict"].includes(path)) return runnerRequest(request, path);
		if (request.method === "GET" && path === "/") return text(200, "Workbench's gate: see the repository's gate/README.md");
		return text(404, "not found");
	},
	async scheduled(_controller, _env, ctx) {
		ctx.waitUntil(
			gate.sweep(deps()).catch((error) => log("sweep failed", { error: String(error) })),
		);
	},
} satisfies ExportedHandler<Env>;
