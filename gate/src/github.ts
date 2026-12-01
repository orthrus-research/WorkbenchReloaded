// The GitHub REST calls the gate makes, as the organization's GitHub App, behind an interface the tests stand in for.

import { appJwt, importAppKey } from "./crypto.ts";

export interface Pull {
	number: number;
	state: string; // open | closed
	head: string;
	base_ref: string;
	author: string;
}

export interface CheckOutput {
	status: "queued" | "in_progress" | "completed";
	conclusion?: "success" | "failure" | "cancelled";
	title: string;
	summary: string;
}

export interface GitHub {
	pull(repo: string, number: number): Promise<Pull | null>;
	openPulls(repo: string): Promise<Pull[]>;
	branchTip(repo: string, branch: string): Promise<string>;
	/** Why ``login`` may authorise runs in ``repo``'s organization (an owner, or an active member of a team), or null. */
	mayAuthorise(repo: string, login: string, teams: string[]): Promise<string | null>;
	/** Makes the check run ``name`` on ``head``, or updates ``id``; returns its id. */
	checkRun(repo: string, head: string, output: CheckOutput, id?: number | null): Promise<number>;
}

export class GitHubError extends Error {
	constructor(
		message: string,
		readonly status: number,
	) {
		super(message);
	}
}

const API = "https://api.github.com";
const PAGES = 10;

interface Token {
	value: string;
	expires: number;
}

/** The App's view of GitHub. Installation tokens are kept until five minutes before they expire. */
export class AppGitHub implements GitHub {
	private key: Promise<CryptoKey> | null = null;
	private installations = new Map<string, number>();
	private tokens = new Map<number, Token>();

	constructor(
		private readonly appKeyPem: string,
		private readonly appId: string,
		private readonly check: string,
		private readonly api = API,
		private readonly now = () => Date.now(),
	) {}

	private async jwt(): Promise<string> {
		this.key ??= importAppKey(this.appKeyPem);
		return appJwt(await this.key, this.appId, this.now());
	}

	private async call<T>(method: string, path: string, auth: string, body?: unknown, missing = false): Promise<T | null> {
		const response = await fetch(`${this.api}${path}`, {
			method,
			// The runtime takes "follow" or "manual" only. Manual, and a redirect is refused below: the token goes
			// only to the API it was made for.
			redirect: "manual",
			headers: {
				Accept: "application/vnd.github+json",
				Authorization: `Bearer ${auth}`,
				"User-Agent": "workbench-gate",
				"X-GitHub-Api-Version": "2022-11-28",
				...(body === undefined ? {} : { "Content-Type": "application/json" }),
			},
			body: body === undefined ? undefined : JSON.stringify(body),
		});
		if (response.status >= 300 && response.status < 400)
			throw new GitHubError(`${method} ${path} was redirected (HTTP ${response.status}); a token never follows a redirect`, response.status);
		if (missing && response.status === 404) return null;
		if (!response.ok) {
			const text = (await response.text()).slice(0, 300);
			throw new GitHubError(`${method} ${path} -> HTTP ${response.status}: ${text}`, response.status);
		}
		return response.status === 204 ? null : ((await response.json()) as T);
	}

	private async token(repo: string): Promise<string> {
		let installation = this.installations.get(repo);
		if (installation === undefined) {
			const found = await this.call<{ id: number }>("GET", `/repos/${repo}/installation`, await this.jwt(), undefined, true);
			if (!found) throw new GitHubError(`the GitHub App is not installed on ${repo}`, 404);
			installation = found.id;
			this.installations.set(repo, installation);
		}
		const held = this.tokens.get(installation);
		if (held && held.expires - 300_000 > this.now()) return held.value;
		const made = await this.call<{ token: string; expires_at: string }>(
			"POST",
			`/app/installations/${installation}/access_tokens`,
			await this.jwt(),
			{},
		);
		if (!made) throw new GitHubError(`GitHub gave no installation token for ${repo}`, 502);
		this.tokens.set(installation, { value: made.token, expires: Date.parse(made.expires_at) });
		return made.token;
	}

	private static pull(raw: any): Pull {
		return {
			number: raw.number,
			state: raw.state,
			head: raw.head?.sha,
			base_ref: raw.base?.ref,
			author: raw.user?.login ?? "",
		};
	}

	async pull(repo: string, number: number): Promise<Pull | null> {
		const raw = await this.call<any>("GET", `/repos/${repo}/pulls/${number}`, await this.token(repo), undefined, true);
		return raw ? AppGitHub.pull(raw) : null;
	}

	async openPulls(repo: string): Promise<Pull[]> {
		const token = await this.token(repo);
		const out: Pull[] = [];
		for (let page = 1; page <= PAGES; page++) {
			const listed = (await this.call<any[]>("GET", `/repos/${repo}/pulls?state=open&per_page=100&page=${page}`, token)) ?? [];
			out.push(...listed.map(AppGitHub.pull));
			if (listed.length < 100) break;
		}
		return out;
	}

	async branchTip(repo: string, branch: string): Promise<string> {
		const raw = await this.call<any>("GET", `/repos/${repo}/branches/${encodeURIComponent(branch)}`, await this.token(repo));
		const sha = raw?.commit?.sha;
		if (typeof sha !== "string") throw new GitHubError(`GitHub gave no commit for ${repo} ${branch}`, 502);
		return sha;
	}

	async mayAuthorise(repo: string, login: string, teams: string[]): Promise<string | null> {
		if (!login) return null;
		const org = repo.split("/")[0];
		const token = await this.token(repo);
		const user = encodeURIComponent(login);
		const membership = await this.call<any>("GET", `/orgs/${org}/memberships/${user}`, token, undefined, true);
		if (membership?.state === "active" && membership?.role === "admin") return "owner";
		for (const team of teams) {
			const found = await this.call<any>("GET", `/orgs/${org}/teams/${encodeURIComponent(team)}/memberships/${user}`, token, undefined, true);
			if (found?.state === "active") return `team ${team}`;
		}
		return null;
	}

	async checkRun(repo: string, head: string, output: CheckOutput, id?: number | null): Promise<number> {
		const body = {
			status: output.status,
			...(output.conclusion ? { conclusion: output.conclusion } : {}),
			output: { title: output.title.slice(0, 255), summary: output.summary.slice(0, 60000) },
		};
		const token = await this.token(repo);
		const made =
			id == null
				? await this.call<{ id: number }>("POST", `/repos/${repo}/check-runs`, token, { name: this.check, head_sha: head, ...body })
				: await this.call<{ id: number }>("PATCH", `/repos/${repo}/check-runs/${id}`, token, body);
		if (!made || typeof made.id !== "number") throw new GitHubError(`GitHub gave no check run id on ${repo} ${head.slice(0, 12)}`, 502);
		return made.id;
	}
}
