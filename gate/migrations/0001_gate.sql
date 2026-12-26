-- The gate's database: what it watches, who may run its checks, and each pull request head's round.

-- A watched repository. Only pull requests into `base` get wb/gate; `teams` is a JSON list of team slugs whose
-- active members may authorise a run (organization owners always may); `independent` sends a run only to a runner
-- whose operator neither wrote nor authorised the pull request.
CREATE TABLE repos (
	name TEXT PRIMARY KEY,                -- owner/name
	base TEXT NOT NULL DEFAULT 'main',
	project TEXT NOT NULL,                -- the Workbench project its runs are judged as
	teams TEXT NOT NULL DEFAULT '[]',
	independent INTEGER NOT NULL DEFAULT 0
);

-- A runner: a Workbench install whose signed verdicts the gate takes. `projects` is a JSON list; `active = 0`
-- revokes it at once.
CREATE TABLE runners (
	id TEXT PRIMARY KEY,
	public_key TEXT NOT NULL,             -- SPKI PEM (BEGIN PUBLIC KEY)
	projects TEXT NOT NULL DEFAULT '[]',
	operator TEXT NOT NULL,               -- the GitHub login of whoever runs the machine
	active INTEGER NOT NULL DEFAULT 1,
	added INTEGER NOT NULL
);

-- A pull request's head into a judged branch, and its wb/gate check run.
CREATE TABLE heads (
	repo TEXT NOT NULL,
	pull INTEGER NOT NULL,
	base_ref TEXT NOT NULL,
	head TEXT NOT NULL,
	author TEXT NOT NULL,                 -- who opened the pull request
	check_run INTEGER,                    -- the check run on the head now shown (waiting, running or done)
	phase TEXT NOT NULL,                  -- waiting | queued | leased | done | superseded
	after_comment INTEGER NOT NULL DEFAULT 0, -- only a comment newer than this one authorises a run again
	seen INTEGER NOT NULL,
	PRIMARY KEY (repo, pull, base_ref, head)
);

-- A run of a head's checks: queued by an authorising comment, leased by one runner, judged by its signed verdict.
CREATE TABLE runs (
	id TEXT PRIMARY KEY,
	nonce TEXT NOT NULL,
	repo TEXT NOT NULL,
	pull INTEGER NOT NULL,
	base_ref TEXT NOT NULL,
	head TEXT NOT NULL,
	base TEXT NOT NULL,                   -- the judged branch's commit the gate chose when it queued the run
	project TEXT NOT NULL,
	authorised_by TEXT NOT NULL,
	comment INTEGER NOT NULL,
	state TEXT NOT NULL,                  -- queued | leased | done | cancelled
	runner TEXT,
	expires INTEGER,
	conclusion TEXT,
	created INTEGER NOT NULL
);
CREATE INDEX runs_waiting ON runs (state, created);
CREATE INDEX runs_head ON runs (repo, pull, base_ref, head);

-- Each verdict as it came: its exact bytes, the runner and signature, and when, so it can be verified again.
CREATE TABLE verdicts (
	run TEXT PRIMARY KEY,
	runner TEXT NOT NULL,
	body TEXT NOT NULL,
	signature TEXT NOT NULL,
	received INTEGER NOT NULL,
	conclusion TEXT NOT NULL
);

-- Webhook deliveries already taken, by GitHub's delivery id.
CREATE TABLE deliveries (
	id TEXT PRIMARY KEY,
	received INTEGER NOT NULL
);
