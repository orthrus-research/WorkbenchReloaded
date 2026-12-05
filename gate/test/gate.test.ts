// The gate's rounds against a real D1 database, with GitHub stood in for.

import { applyD1Migrations, env } from "cloudflare:test";
import { beforeAll, beforeEach, describe, expect, it } from "vite-plus/test";
import * as gate from "../src/gate.ts";
import type { CheckOutput, GitHub, Pull } from "../src/github.ts";
import { namedCommit } from "../src/rules.ts";

const REPO = "org/demo";
const HEAD = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678";
const NEXT = "ffeeddccbbaa99887766554433221100ffeeddcc";
const TREE = "1111111111111111111111111111111111111111";
const TIP = "b".repeat(40);

class FakeGitHub implements GitHub {
	pulls = new Map<number, Pull>([[7, { number: 7, state: "open", head: HEAD, base_ref: "main", author: "someone" }]]);
	authorities: Record<string, string> = { boss: "owner", res: "team research" };
	checks: { id: number; head: string; output: CheckOutput }[] = [];
	private next = 100;
	async pull(_repo: string, number: number) {
		const found = this.pulls.get(number);
		return found ? { ...found } : null;
	}
	async openPulls() {
		return [...this.pulls.values()].filter((p) => p.state === "open").map((p) => ({ ...p }));
	}
	async branchTip() {
		return TIP;
	}
	async mayAuthorise(_repo: string, login: string) {
		return this.authorities[login] ?? null;
	}
	async checkRun(_repo: string, head: string, output: CheckOutput, id?: number | null) {
		const runId = id ?? ++this.next;
		this.checks.push({ id: runId, head, output });
		return runId;
	}
	last() {
		return this.checks[this.checks.length - 1];
	}
}

let github: FakeGitHub;
let now: number;
const deps = (): gate.Deps => ({ db: env.DB, github, now: () => now });
const RUNNER: gate.Runner = { id: "r1", projects: ["demo"], operator: "boss" };
let repo: gate.Repo;

function verdictFor(lease: any, change: Record<string, unknown> = {}) {
	return JSON.stringify({
		run: lease.run, nonce: lease.nonce, repo: REPO, pull: 7, head: lease.head, tree: TREE, base: lease.base, base_ref: "main",
		outcome: "ok", checks: { build: "passed", format: "passed" }, required: ["build", "format"], covers_gate: true, summary: "ok",
		...change,
	});
}

async function authorised(by = "res", id = 21) {
	await gate.onPullRequest(deps(), repo, 7);
	return gate.onComment(deps(), repo, 7, { id, user: by, userType: "User", body: `/wb check ${HEAD}` });
}

beforeAll(async () => {
	await applyD1Migrations(env.DB, env.TEST_MIGRATIONS);
});

beforeEach(async () => {
	for (const table of ["repos", "runners", "heads", "runs", "verdicts", "deliveries"]) await env.DB.prepare(`DELETE FROM ${table}`).run();
	await env.DB.prepare("INSERT INTO repos (name, base, project, teams, independent) VALUES (?, 'main', 'demo', '[\"research\"]', 0)").bind(REPO).run();
	repo = (await gate.watched(env.DB, REPO))!;
	github = new FakeGitHub();
	now = 1_000_000;
});

describe("authorising", () => {
	it("takes only a whole comment naming a commit by its full id", () => {
		expect(namedCommit(`/wb check ${HEAD}`)).toBe(HEAD);
		expect(namedCommit(`  /wb  check ${HEAD.toUpperCase()} `)).toBe(HEAD);
		for (const body of ["/wb check", `/wb check ${HEAD.slice(0, 12)}`, `please /wb check ${HEAD}`, `/wb check ${HEAD}\nand merge`])
			expect(namedCommit(body), body).toBeNull();
	});

	it("posts wb/gate as waiting on a new head, saying the exact line that authorises it", async () => {
		await gate.onPullRequest(deps(), repo, 7);
		expect(github.checks).toHaveLength(1);
		expect(github.last().output.status).toBe("queued");
		expect(github.last().output.summary).toContain(`/wb check ${HEAD}`);
		await gate.onPullRequest(deps(), repo, 7);
		expect(github.checks).toHaveLength(1);
	});

	it("queues a run by the judged branch's tip for an owner or team member, and for nobody else", async () => {
		await gate.onPullRequest(deps(), repo, 7);
		const said = (user: string, body: string, id: number, userType = "User") => gate.onComment(deps(), repo, 7, { id, user, userType, body });
		expect(await said("someone", `/wb check ${HEAD}`, 10)).toMatch(/may not authorise/);
		expect(await said("boss", `/wb check ${HEAD}`, 11, "Bot")).toMatch(/bot/);
		expect(await said("boss", `/wb check ${NEXT}`, 12)).toMatch(/does not name/);
		expect(await said("boss", `/wb check ${HEAD.slice(0, 12)}`, 13)).toMatch(/not a \/wb check/);
		expect(await said("res", `/wb check ${HEAD}`, 14)).toMatch(/^queued run /);
		const run = await env.DB.prepare("SELECT * FROM runs").first<any>();
		expect([run.state, run.base, run.head, run.authorised_by]).toEqual(["queued", TIP, HEAD, "res"]);
		expect(github.last().id).toBe(github.checks[0].id);
		expect(await said("boss", `/wb check ${HEAD}`, 15)).toMatch(/already running/);
	});

	it("queues one run when two authorising comments arrive at once", async () => {
		await gate.onPullRequest(deps(), repo, 7);
		const said = await Promise.all([
			gate.onComment(deps(), repo, 7, { id: 30, user: "res", userType: "User", body: `/wb check ${HEAD}` }),
			gate.onComment(deps(), repo, 7, { id: 31, user: "boss", userType: "User", body: `/wb check ${HEAD}` }),
		]);
		expect(said.filter((s) => s.startsWith("queued"))).toHaveLength(1);
		expect((await env.DB.prepare("SELECT COUNT(*) AS n FROM runs").first<any>()).n).toBe(1);
	});

	it("posts one check run when a push and its authorising comment arrive at once", async () => {
		// Both deliveries see no head. Before the row was claimed first, each posted a check run and the second stayed queued.
		const said = await Promise.all([
			gate.onPullRequest(deps(), repo, 7),
			gate.onComment(deps(), repo, 7, { id: 40, user: "res", userType: "User", body: `/wb check ${HEAD}` }),
		]);
		expect(said[1]).toMatch(/^queued run /);
		expect(new Set(github.checks.map((c) => c.id)).size).toBe(1);
		const head = await env.DB.prepare("SELECT check_run, phase FROM heads").first<any>();
		expect([head.check_run, head.phase]).toEqual([github.checks[0].id, "queued"]);
		expect(github.last().output.title).toBe("Waiting for a runner");
	});

	it("posts the waiting check itself when the delivery that claimed the head never did", async () => {
		await env.DB.prepare(
			"INSERT INTO heads (repo, pull, base_ref, head, author, check_run, phase, after_comment, seen) VALUES (?, 7, 'main', ?, 'someone', NULL, 'waiting', 0, 0)",
		).bind(REPO, HEAD).run();
		await gate.onPullRequest({ ...deps(), pause: async () => {} }, repo, 7);
		expect(github.checks).toHaveLength(1);
		const head = await env.DB.prepare("SELECT check_run FROM heads").first<any>();
		expect(head.check_run).toBe(github.checks[0].id);
	});

	it("never queues for a pull request into another branch", async () => {
		github.pulls.get(7)!.base_ref = "feature";
		expect(await authorised()).toMatch(/not open into the judged branch/);
		expect(github.checks).toHaveLength(0);
	});
});

describe("leases", () => {
	it("go to one runner that serves the project, once", async () => {
		await authorised();
		expect(await gate.lease(deps(), { ...RUNNER, projects: ["other"] })).toBeNull();
		const lease = await gate.lease(deps(), RUNNER);
		expect(lease).toMatchObject({ repo: REPO, pull: 7, head: HEAD, base: TIP, fetch: "refs/pull/7/head", project: "demo" });
		expect(github.last().output.status).toBe("in_progress");
		expect(await gate.lease(deps(), { ...RUNNER, id: "r2" })).toBeNull();
	});

	it("of an independent repository never go to the runner of whoever wrote or authorised the pull request", async () => {
		await env.DB.prepare("UPDATE repos SET independent = 1").run();
		repo = (await gate.watched(env.DB, REPO))!;
		await authorised("boss");
		expect(await gate.lease(deps(), RUNNER)).toBeNull();
		expect(await gate.lease(deps(), { ...RUNNER, id: "r2", operator: "someone" })).toBeNull();
		expect(await gate.lease(deps(), { ...RUNNER, id: "r3", operator: "third" })).not.toBeNull();
	});

	it("are renewed while the run is current and refused once it is superseded", async () => {
		await authorised();
		const lease = (await gate.lease(deps(), RUNNER))!;
		now += 60_000;
		expect(await gate.renew(deps(), RUNNER, lease.run, lease.nonce)).toBe(now + gate.LEASE_MS);
		expect(await gate.renew(deps(), RUNNER, lease.run, "wrong")).toBeNull();
		github.pulls.get(7)!.head = NEXT;
		await gate.onPullRequest(deps(), repo, 7);
		expect(await gate.renew(deps(), RUNNER, lease.run, lease.nonce)).toBeNull();
	});

	it("that run out give the run back as cancelled", async () => {
		await authorised();
		await gate.lease(deps(), RUNNER);
		now += gate.LEASE_MS + 1;
		await gate.sweep(deps());
		expect(github.last().output.conclusion).toBe("cancelled");
		expect((await env.DB.prepare("SELECT state FROM runs").first<any>()).state).toBe("cancelled");
	});
});

describe("verdicts", () => {
	async function leased() {
		await authorised();
		return (await gate.lease(deps(), RUNNER))!;
	}

	it("complete the check as a success only for a whole, passing run of the leased head and base", async () => {
		const lease = await leased();
		expect(await gate.verdict(deps(), RUNNER, verdictFor(lease), "sig")).toBe("success");
		expect(github.last().output).toMatchObject({ status: "completed", conclusion: "success" });
		const kept = await env.DB.prepare("SELECT * FROM verdicts").first<any>();
		expect([kept.body, kept.signature, kept.conclusion]).toEqual([verdictFor(lease), "sig", "success"]);
	});

	for (const [why, change] of [
		["a failed check", { outcome: "finding", checks: { build: "failed", format: "passed" } }],
		["part of the gate list", { covers_gate: false }],
		["a required check missing", { checks: { build: "passed" } }],
		["another base", { base: "c".repeat(40) }],
		["another head", { head: NEXT }],
	] as const)
		it(`fail for ${why}`, async () => {
			const lease = await leased();
			expect(await gate.verdict(deps(), RUNNER, verdictFor(lease, change), "sig")).toBe("failure");
		});

	it("answer only the lease they were for: its runner and nonce", async () => {
		const lease = await leased();
		await expect(gate.verdict(deps(), { ...RUNNER, id: "r2" }, verdictFor(lease), "sig")).rejects.toMatchObject({ status: 409 });
		await expect(gate.verdict(deps(), RUNNER, verdictFor(lease, { nonce: "replayed" }), "sig")).rejects.toMatchObject({ status: 409 });
		await expect(gate.verdict(deps(), RUNNER, "{}", "sig")).rejects.toMatchObject({ status: 400 });
		expect(await gate.verdict(deps(), RUNNER, verdictFor(lease), "sig")).toBe("success");
		await expect(gate.verdict(deps(), RUNNER, verdictFor(lease), "sig")).rejects.toMatchObject({ status: 409 });
	});

	it("of a head that moved while the run was out complete it as cancelled", async () => {
		const lease = await leased();
		github.pulls.get(7)!.head = NEXT;
		expect(await gate.verdict(deps(), RUNNER, verdictFor(lease), "sig")).toBe("cancelled");
	});
});

describe("superseding", () => {
	it("a retargeted pull request cancels its run, and coming back needs a new run", async () => {
		await authorised();
		const lease = (await gate.lease(deps(), RUNNER))!;
		github.pulls.get(7)!.base_ref = "feature";
		await gate.onPullRequest(deps(), repo, 7);
		expect(github.last().output).toMatchObject({ conclusion: "cancelled", title: "Superseded" });
		expect(await gate.renew(deps(), RUNNER, lease.run, lease.nonce)).toBeNull();
		github.pulls.get(7)!.base_ref = "main";
		const checks = github.checks.length;
		await gate.onPullRequest(deps(), repo, 7);
		expect((await env.DB.prepare("SELECT phase FROM heads").first<any>()).phase).toBe("waiting");
		expect(github.checks.length).toBe(checks + 1);
		expect(github.last().output.status).toBe("queued");
		// the comment that ran it before is spent; only a newer one runs it again
		expect(await gate.onComment(deps(), repo, 7, { id: 21, user: "res", userType: "User", body: `/wb check ${HEAD}` })).toMatch(/no newer/);
		expect(await gate.onComment(deps(), repo, 7, { id: 22, user: "res", userType: "User", body: `/wb check ${HEAD}` })).toMatch(/^queued/);
	});

	it("the sweep forgets delivery ids older than GitHub redelivers", async () => {
		await env.DB.prepare("INSERT INTO deliveries (id, received) VALUES ('old', ?), ('new', ?)").bind(now - 8 * 86_400_000, now - 1000).run();
		await gate.sweep(deps());
		const { results } = await env.DB.prepare("SELECT id FROM deliveries").all<any>();
		expect(results.map((r) => r.id)).toEqual(["new"]);
	});

	it("the sweep catches a closing or a push whose delivery was missed", async () => {
		await authorised();
		github.pulls.get(7)!.head = NEXT; // pushed, delivery missed
		await gate.sweep(deps());
		const phases = await env.DB.prepare("SELECT head, phase FROM heads ORDER BY head").all<any>();
		expect(phases.results).toEqual([
			{ head: HEAD, phase: "superseded" },
			{ head: NEXT, phase: "waiting" },
		]);
		github.pulls.get(7)!.state = "closed"; // closed, delivery missed
		await gate.sweep(deps());
		expect((await env.DB.prepare("SELECT COUNT(*) AS n FROM heads WHERE phase = 'waiting'").first<any>()).n).toBe(0);
	});
});
