// What the gate does: on a pull request or a comment (webhooks), for a runner (lease, renew, verdict) and each cron
// round. Every handler reads the pull request again from GitHub rather than trusting what a delivery said.

import { randomToken } from "./crypto.ts";
import type { GitHub, Pull } from "./github.ts";
import { conclude, namedCommit, readVerdict, waitingText, type RunRecord } from "./rules.ts";

export const LEASE_MS = 15 * 60_000;

export interface Deps {
	db: D1Database;
	github: GitHub;
	now: () => number;
	log?: (event: string, fields: Record<string, unknown>) => void;
	/** Waits between looks at a head another delivery is still posting the check of (tests make it instant). */
	pause?: (ms: number) => Promise<void>;
}

export interface Repo {
	name: string;
	base: string;
	project: string;
	teams: string[];
	independent: boolean;
}

interface Head {
	repo: string;
	pull: number;
	base_ref: string;
	head: string;
	author: string;
	check_run: number | null;
	phase: string;
	after_comment: number;
}

export async function watched(db: D1Database, name: string): Promise<Repo | null> {
	const row = await db.prepare("SELECT * FROM repos WHERE name = ?").bind(name).first<any>();
	if (!row) return null;
	return { name: row.name, base: row.base, project: row.project, teams: JSON.parse(row.teams), independent: !!row.independent };
}

async function allWatched(db: D1Database): Promise<Repo[]> {
	const { results } = await db.prepare("SELECT name FROM repos ORDER BY name").all<{ name: string }>();
	return (await Promise.all(results.map((r) => watched(db, r.name)))).filter((r): r is Repo => r !== null);
}

async function headOf(db: D1Database, repo: string, pull: number, base: string, head: string): Promise<Head | null> {
	return db
		.prepare("SELECT * FROM heads WHERE repo = ? AND pull = ? AND base_ref = ? AND head = ?")
		.bind(repo, pull, base, head)
		.first<Head>();
}

/** The head of an open pull request into the judged branch, with wb/gate waiting on it when it is new. */
async function ensureHead(deps: Deps, repo: Repo, pull: Pull): Promise<Head> {
	const found = await headOf(deps.db, repo.name, pull.number, repo.base, pull.head);
	const text = waitingText(pull.head, repo.base, repo.teams);
	if (found && found.phase !== "superseded") return posted(deps, repo, pull, found);
	if (found) {
		const check = await deps.github.checkRun(repo.name, pull.head, { status: "queued", ...text });
		// A head that comes back (retargeted away and back) waits again, with a check of its own. The comment that
		// authorised it before stays spent: only a newer one runs it.
		await deps.db
			.prepare("UPDATE heads SET phase = 'waiting', check_run = ? WHERE repo = ? AND pull = ? AND base_ref = ? AND head = ?")
			.bind(check, repo.name, pull.number, repo.base, pull.head)
			.run();
		return (await headOf(deps.db, repo.name, pull.number, repo.base, pull.head))!;
	}
	// The row is claimed before the check run is posted. A push and the comment that authorises it arrive as two
	// deliveries at once: each saw no head and posted a check run of its own, the row kept the first, and GitHub
	// showed the second, which nothing ever completed. Now only the delivery whose insert took posts one.
	const claimed = await deps.db
		.prepare(
			"INSERT OR IGNORE INTO heads (repo, pull, base_ref, head, author, check_run, phase, after_comment, seen) " +
				"VALUES (?, ?, ?, ?, ?, NULL, 'waiting', 0, ?)",
		)
		.bind(repo.name, pull.number, repo.base, pull.head, pull.author, deps.now())
		.run();
	if (!claimed.meta.changes) return posted(deps, repo, pull, (await headOf(deps.db, repo.name, pull.number, repo.base, pull.head))!);
	await postWaiting(deps, repo, pull);
	deps.log?.("waiting", { repo: repo.name, pull: pull.number, head: pull.head });
	return (await headOf(deps.db, repo.name, pull.number, repo.base, pull.head))!;
}

/** Posts the waiting check of a head that has none, and records it unless another delivery's is there by then. */
async function postWaiting(deps: Deps, repo: Repo, pull: Pull) {
	const check = await deps.github.checkRun(repo.name, pull.head, { status: "queued", ...waitingText(pull.head, repo.base, repo.teams) });
	await deps.db
		.prepare("UPDATE heads SET check_run = ? WHERE repo = ? AND pull = ? AND base_ref = ? AND head = ? AND check_run IS NULL")
		.bind(check, repo.name, pull.number, repo.base, pull.head)
		.run();
}

/** A head another delivery claimed, once its check run is recorded: waited for briefly, and posted here if the
 * delivery that claimed it never did (it failed between the claim and the post). */
async function posted(deps: Deps, repo: Repo, pull: Pull, head: Head): Promise<Head> {
	const pause = deps.pause ?? ((ms: number) => new Promise<void>((done) => setTimeout(done, ms)));
	for (let tries = 0; head.check_run == null && head.phase === "waiting" && tries < 20; tries++) {
		await pause(150);
		head = (await headOf(deps.db, repo.name, pull.number, repo.base, pull.head))!;
	}
	if (head.check_run == null && head.phase === "waiting") {
		await postWaiting(deps, repo, pull);
		head = (await headOf(deps.db, repo.name, pull.number, repo.base, pull.head))!;
	}
	return head;
}

/** Every head of ``pull`` but ``keep`` (all of them when null) stops: its run is cancelled and its check completed. */
async function supersede(deps: Deps, repo: string, pull: number, keep: { base: string; head: string } | null) {
	const { results } = await deps.db
		.prepare("SELECT * FROM heads WHERE repo = ? AND pull = ? AND phase IN ('waiting', 'queued', 'leased')")
		.bind(repo, pull)
		.all<Head>();
	for (const head of results) {
		if (keep && head.base_ref === keep.base && head.head === keep.head) continue;
		await deps.db
			.prepare("UPDATE runs SET state = 'cancelled', conclusion = 'cancelled' WHERE repo = ? AND pull = ? AND base_ref = ? AND head = ? AND state IN ('queued', 'leased')")
			.bind(repo, pull, head.base_ref, head.head)
			.run();
		await deps.db
			.prepare("UPDATE heads SET phase = 'superseded' WHERE repo = ? AND pull = ? AND base_ref = ? AND head = ?")
			.bind(repo, pull, head.base_ref, head.head)
			.run();
		if (head.check_run != null)
			await deps.github.checkRun(
				repo,
				head.head,
				{ status: "completed", conclusion: "cancelled", title: "Superseded", summary: "The pull request's head or base moved, or it closed." },
				head.check_run,
			);
		deps.log?.("superseded", { repo, pull, head: head.head });
	}
}

/** A pull request was opened, pushed to, retargeted, reopened or closed. */
export async function onPullRequest(deps: Deps, repo: Repo, number: number) {
	const pull = await deps.github.pull(repo.name, number);
	if (!pull || pull.state !== "open" || pull.base_ref !== repo.base) {
		await supersede(deps, repo.name, number, null);
		return;
	}
	await supersede(deps, repo.name, number, { base: repo.base, head: pull.head });
	await ensureHead(deps, repo, pull);
}

export interface Comment {
	id: number;
	user: string;
	userType: string;
	body: string;
}

/** A comment was made on a pull request: a run is queued when it authorises the head. Returns why or why not. */
export async function onComment(deps: Deps, repo: Repo, number: number, comment: Comment): Promise<string> {
	const named = namedCommit(comment.body);
	if (!named) return "not a /wb check comment";
	if (comment.userType === "Bot") return "a bot's comment";
	const pull = await deps.github.pull(repo.name, number);
	if (!pull || pull.state !== "open" || pull.base_ref !== repo.base) return "the pull request is not open into the judged branch";
	if (pull.head !== named) return "the comment does not name the pull request's head";
	const head = await ensureHead(deps, repo, pull);
	if (head.phase === "queued" || head.phase === "leased") return "the head is already running";
	if (comment.id <= head.after_comment) return "the comment is no newer than the one that last authorised the head";
	const why = await deps.github.mayAuthorise(repo.name, comment.user, repo.teams);
	if (!why) return `${comment.user} may not authorise runs`;
	const base = await deps.github.branchTip(repo.name, repo.base);
	// Claimed by one conditional update, so two comments at once never queue two runs.
	const claimed = await deps.db
		.prepare(
			"UPDATE heads SET phase = 'queued', after_comment = ? WHERE repo = ? AND pull = ? AND base_ref = ? AND head = ? " +
				"AND phase NOT IN ('queued', 'leased') AND after_comment < ? RETURNING phase",
		)
		.bind(comment.id, repo.name, number, repo.base, pull.head, comment.id)
		.first();
	if (!claimed) return "the head is already running, or a newer comment authorised it";
	const run = { id: crypto.randomUUID(), nonce: randomToken() };
	await deps.db
		.prepare(
			"INSERT INTO runs (id, nonce, repo, pull, base_ref, head, base, project, authorised_by, comment, state, created) " +
				"VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?)",
		)
		.bind(run.id, run.nonce, repo.name, number, repo.base, pull.head, base, repo.project, comment.user, comment.id, deps.now())
		.run();
	// The waiting check becomes the run's; a run again (the head done) gets a check run of its own.
	const check = await deps.github.checkRun(
		repo.name,
		pull.head,
		{ status: "queued", title: "Waiting for a runner", summary: `Authorised by ${comment.user} (${why}). The checks are ${repo.base}'s at ${base.slice(0, 12)}.` },
		head.phase === "waiting" ? head.check_run : null,
	);
	await deps.db
		.prepare("UPDATE heads SET check_run = ? WHERE repo = ? AND pull = ? AND base_ref = ? AND head = ?")
		.bind(check, repo.name, number, repo.base, pull.head)
		.run();
	deps.log?.("queued", { repo: repo.name, pull: number, head: pull.head, run: run.id, by: comment.user });
	return `queued run ${run.id}`;
}

export interface Runner {
	id: string;
	projects: string[];
	operator: string;
}

/** The oldest queued run the runner may take, claimed by one conditional update; null when there is none. */
export async function lease(deps: Deps, runner: Runner) {
	const expires = deps.now() + LEASE_MS;
	const claimed = await deps.db
		.prepare(
			`UPDATE runs SET state = 'leased', runner = ?1, expires = ?2
			 WHERE state = 'queued' AND id = (
			   SELECT r.id FROM runs r JOIN repos p ON p.name = r.repo JOIN heads h
			     ON h.repo = r.repo AND h.pull = r.pull AND h.base_ref = r.base_ref AND h.head = r.head
			   WHERE r.state = 'queued' AND r.project IN (SELECT value FROM json_each(?3))
			     AND (p.independent = 0 OR (r.authorised_by != ?4 AND h.author != ?4))
			   ORDER BY r.created LIMIT 1)
			 RETURNING *`,
		)
		.bind(runner.id, expires, JSON.stringify(runner.projects), runner.operator)
		.first<any>();
	if (!claimed) return null;
	await deps.db
		.prepare("UPDATE heads SET phase = 'leased' WHERE repo = ? AND pull = ? AND base_ref = ? AND head = ?")
		.bind(claimed.repo, claimed.pull, claimed.base_ref, claimed.head)
		.run();
	const head = await headOf(deps.db, claimed.repo, claimed.pull, claimed.base_ref, claimed.head);
	if (head?.check_run != null)
		await deps.github.checkRun(
			claimed.repo,
			claimed.head,
			{ status: "in_progress", title: "Running in a Workbench sandbox", summary: `On runner ${runner.id}, by ${claimed.base_ref} at ${claimed.base.slice(0, 12)}.` },
			head.check_run,
		);
	deps.log?.("leased", { run: claimed.id, runner: runner.id });
	return {
		run: claimed.id,
		nonce: claimed.nonce,
		repo: claimed.repo,
		pull: claimed.pull,
		head: claimed.head,
		base: claimed.base,
		base_ref: claimed.base_ref,
		project: claimed.project,
		fetch: `refs/pull/${claimed.pull}/head`,
		url: `https://github.com/${claimed.repo}.git`,
		expires,
	};
}

/** The runner's lease, renewed; null when the run is no longer the runner's to finish (superseded or expired). */
export async function renew(deps: Deps, runner: Runner, run: string, nonce: string): Promise<number | null> {
	const expires = deps.now() + LEASE_MS;
	const renewed = await deps.db
		.prepare("UPDATE runs SET expires = ? WHERE id = ? AND nonce = ? AND runner = ? AND state = 'leased' AND expires > ? RETURNING expires")
		.bind(expires, run, nonce, runner.id, deps.now())
		.first<{ expires: number }>();
	return renewed?.expires ?? null;
}

export class Refused extends Error {
	constructor(
		message: string,
		readonly status: number,
	) {
		super(message);
	}
}

/** A runner's signed verdict completes the run's check. ``body`` is the verdict's exact text, which ``signature``
 * signed (already verified by the caller). Returns the conclusion. */
export async function verdict(deps: Deps, runner: Runner, body: string, signature: string): Promise<string> {
	const read = readVerdict(body);
	if (typeof read === "string") throw new Refused(read, 400);
	const run = await deps.db.prepare("SELECT * FROM runs WHERE id = ?").bind(read.run).first<any>();
	if (!run || run.runner !== runner.id || run.state !== "leased" || run.nonce !== read.nonce)
		throw new Refused("the verdict answers no lease this runner holds", 409);
	const record: RunRecord = run;
	const pull = await deps.github.pull(run.repo, run.pull);
	const current = !!pull && pull.state === "open" && pull.base_ref === run.base_ref && pull.head === run.head;
	const judged = current
		? conclude(record, read)
		: { conclusion: "cancelled" as const, title: "Superseded", summary: "The pull request's head or base moved, or it closed, while the run was out." };
	await deps.db.batch([
		deps.db
			.prepare("INSERT INTO verdicts (run, runner, body, signature, received, conclusion) VALUES (?, ?, ?, ?, ?, ?)")
			.bind(run.id, runner.id, body, signature, deps.now(), judged.conclusion),
		deps.db.prepare("UPDATE runs SET state = 'done', conclusion = ? WHERE id = ? AND state = 'leased'").bind(judged.conclusion, run.id),
		deps.db
			.prepare("UPDATE heads SET phase = ? WHERE repo = ? AND pull = ? AND base_ref = ? AND head = ?")
			.bind(current ? "done" : "superseded", run.repo, run.pull, run.base_ref, run.head),
	]);
	const head = await headOf(deps.db, run.repo, run.pull, run.base_ref, run.head);
	if (head?.check_run != null)
		await deps.github.checkRun(run.repo, run.head, { status: "completed", conclusion: judged.conclusion, title: judged.title, summary: judged.summary }, head.check_run);
	deps.log?.("judged", { run: run.id, runner: runner.id, conclusion: judged.conclusion });
	return judged.conclusion;
}

/** The cron round: leases that ran out give their runs back as cancelled, and open heads a missed delivery left
 * without wb/gate get it. */
export const DELIVERY_DAYS = 7; // GitHub redelivers within days; older ids need not be kept

export async function sweep(deps: Deps) {
	await deps.db.prepare("DELETE FROM deliveries WHERE received < ?").bind(deps.now() - DELIVERY_DAYS * 86_400_000).run();
	const { results: expired } = await deps.db
		.prepare("UPDATE runs SET state = 'cancelled', conclusion = 'cancelled' WHERE state = 'leased' AND expires <= ? RETURNING *")
		.bind(deps.now())
		.all<any>();
	for (const run of expired) {
		await deps.db
			.prepare("UPDATE heads SET phase = 'done' WHERE repo = ? AND pull = ? AND base_ref = ? AND head = ?")
			.bind(run.repo, run.pull, run.base_ref, run.head)
			.run();
		const head = await headOf(deps.db, run.repo, run.pull, run.base_ref, run.head);
		if (head?.check_run != null)
			await deps.github.checkRun(
				run.repo,
				run.head,
				{ status: "completed", conclusion: "cancelled", title: "The runner's lease ran out", summary: `Runner ${run.runner} stopped answering. Comment again to run it again.` },
				head.check_run,
			);
		deps.log?.("expired", { run: run.id, runner: run.runner });
	}
	for (const repo of await allWatched(deps.db)) {
		const open = (await deps.github.openPulls(repo.name)).filter((p) => p.base_ref === repo.base);
		for (const pull of open) {
			await supersede(deps, repo.name, pull.number, { base: repo.base, head: pull.head });
			await ensureHead(deps, repo, pull);
		}
		// a pull request whose closing or retargeting was missed
		const numbers = new Set(open.map((p) => p.number));
		const { results } = await deps.db
			.prepare("SELECT DISTINCT pull FROM heads WHERE repo = ? AND phase IN ('waiting', 'queued', 'leased')")
			.bind(repo.name)
			.all<{ pull: number }>();
		for (const { pull } of results) if (!numbers.has(pull)) await supersede(deps, repo.name, pull, null);
	}
}
