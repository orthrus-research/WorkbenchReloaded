// The gate's rules, with no I/O: which comment authorises a head, what the check says, and what a verdict concludes.

const COMMAND = /^\/wb\s+check\s+([0-9a-fA-F]{40}|[0-9a-fA-F]{64})\s*$/;
const COMMIT = /^([0-9a-f]{40}|[0-9a-f]{64})$/;
const CHECK_STATUS = new Set(["passed", "failed", "skipped", "missing"]);
const OUTCOMES = new Set(["ok", "finding", "usage", "environment", "cancelled"]);

/** The commit a comment names, when the whole comment is ``/wb check <full commit id>``; else null. */
export function namedCommit(body: string): string | null {
	const lines = body
		.trim()
		.split(/\r?\n/)
		.map((l) => l.trim())
		.filter(Boolean);
	if (lines.length !== 1) return null;
	const found = COMMAND.exec(lines[0]);
	return found ? found[1].toLowerCase() : null;
}

export function isCommit(value: unknown): value is string {
	return typeof value === "string" && COMMIT.test(value);
}

export function waitingText(head: string, base: string, teams: string[]): { title: string; summary: string } {
	const who = "an organization owner" + (teams.length ? ` or a member of ${teams.join(", ")}` : "");
	return {
		title: "Waiting for authorisation",
		summary:
			`Workbench runs this pull request's checks only once ${who} authorises this commit, by commenting:\n\n` +
			"```\n/wb check " +
			head +
			"\n```\n\n" +
			`The checks are ${base}'s, run in a throwaway sandbox on a Workbench runner. A new push needs a new comment ` +
			"naming the new commit, by its full id. If nothing happens within a few minutes of the comment, comment again.",
	};
}

/** Text from a runner shown as a code block, so nothing in it formats the check page. */
export function fenced(text: string): string {
	return "```\n" + String(text).replaceAll("```", "'''").slice(0, 2000) + "\n```";
}

export interface Verdict {
	run: string;
	nonce: string;
	repo: string;
	pull: number;
	head: string;
	tree: string;
	base: string;
	base_ref: string;
	outcome: string;
	checks: Record<string, string>;
	required: string[];
	covers_gate: boolean;
	summary: string;
}

/** The verdict in ``body``, read strictly: every field present and of its kind; else why not. */
export function readVerdict(body: string): Verdict | string {
	let value: unknown;
	try {
		value = JSON.parse(body);
	} catch {
		return "the verdict is not JSON";
	}
	if (typeof value !== "object" || value === null || Array.isArray(value)) return "the verdict is not an object";
	const v = value as Record<string, unknown>;
	const strings = ["run", "nonce", "repo", "base_ref", "outcome", "summary"] as const;
	for (const key of strings) if (typeof v[key] !== "string") return `the verdict's ${key} is not a string`;
	for (const key of ["head", "tree", "base"] as const) if (!isCommit(v[key])) return `the verdict's ${key} is not a full object id`;
	if (typeof v.pull !== "number" || !Number.isInteger(v.pull)) return "the verdict's pull is not a number";
	if (!OUTCOMES.has(v.outcome as string)) return "the verdict's outcome is not one the gate knows";
	if (typeof v.covers_gate !== "boolean") return "the verdict's covers_gate is not true or false";
	if (!Array.isArray(v.required) || !v.required.every((r) => typeof r === "string")) return "the verdict's required is not a list of names";
	if (typeof v.checks !== "object" || v.checks === null || Array.isArray(v.checks)) return "the verdict's checks are not an object";
	for (const status of Object.values(v.checks as object)) if (!CHECK_STATUS.has(status as string)) return "a check's status is not one the gate knows";
	return v as unknown as Verdict;
}

export interface RunRecord {
	id: string;
	nonce: string;
	repo: string;
	pull: number;
	base_ref: string;
	head: string;
	base: string;
}

/** The check's conclusion for a verdict that answers ``run``: success only for an ok run of that head by that base,
 * covering the whole gate list, with every required check passed. */
export function conclude(run: RunRecord, verdict: Verdict): { conclusion: "success" | "failure"; title: string; summary: string } {
	const lines =
		Object.entries(verdict.checks)
			.sort(([a], [b]) => a.localeCompare(b))
			.map(([name, status]) => `- \`${name}\`: ${status}`)
			.join("\n") || "- (no checks reported)";
	const by = `By ${run.base_ref} at ${run.base.slice(0, 12)}:\n${lines}`;
	const fail = (title: string, why = "") => ({ conclusion: "failure" as const, title, summary: [why, by].filter(Boolean).join("\n\n") });
	if (verdict.head !== run.head || verdict.base !== run.base || verdict.repo !== run.repo || verdict.pull !== run.pull)
		return fail("The verdict is of another run", "It names another head, base, repository or pull request than the run it answers.");
	if (verdict.outcome !== "ok") {
		const kind = verdict.outcome === "finding" ? "did not pass" : `could not be judged (${verdict.outcome})`;
		return fail(`The sandboxed run ${kind}`, fenced(verdict.summary));
	}
	if (!verdict.covers_gate || verdict.required.length === 0) return fail("The run did not cover the gate list");
	const missing = verdict.required.filter((name) => verdict.checks[name] !== "passed");
	if (missing.length) return fail("A check did not pass", `Not passed: ${missing.map((m) => `\`${m}\``).join(", ")}.`);
	return { conclusion: "success", title: "Every check passed in the sandbox", summary: by };
}
