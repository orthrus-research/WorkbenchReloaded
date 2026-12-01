# The gate

The GitHub side of Workbench's checks: a Cloudflare Worker that posts the `wb/gate` check run on pull requests, so
a ruleset can require it. It holds the organization's GitHub App key, and nothing runs build code beside it. The
checks run on Workbench installs (runners), which hold no GitHub credentials: a runner leases a run from the gate,
runs it in its sandbox (`ci.sandbox-run`) and sends back the verdict signed with its own key. A green `wb/gate` says
that a runner the gate trusts signed a verdict that this exact commit passed every check of the gate list of the
judged branch's commit the gate chose.

```
GitHub --webhook--> gate (this Worker) <--lease-- runner (a Workbench install)
  ^                  | App key; repos and runners   | ci.sandbox-run, on its host
  +---- wb/gate -----+ in its database               +--signed verdict--> gate
```

## What it watches, and who runs it

Two tables of the gate's database say so; neither is in this repository, since both name machines and repositories.

- `repos`: a repository (`owner/name`), its judged branch, the Workbench project its runs are judged as, the teams
  whose active members may authorise a run (organization owners always may), and whether a run must go to a runner
  whose operator neither wrote nor authorised the pull request (`independent`).
- `runners`: a runner's id, its public key (PEM), the projects it may run, its operator's GitHub login, and whether
  it is active. Setting `active = 0` revokes it at once.

Rows are written with `cf d1 execute` by the organization's owner; see `migrations/` for the columns.

Only pull requests into a repository's judged branch get `wb/gate`. The ruleset of that branch requires it.

## A pull request's head, round by round

1. **Waiting.** A pull request is opened, reopened, pushed to or retargeted to the judged branch (webhook
   `pull_request`): its head gets `wb/gate` as queued, with the line that authorises it.
2. **Authorised.** A comment (webhook `issue_comment`, action `created`; an edit never counts, nor a bot's) that is
   exactly `/wb check <commit>`, naming the pull request's current head by its full id, by an organization owner or
   an active member of one of the repository's teams, queues a run. The gate reads the judged branch's tip from
   GitHub then: that commit is the run's base, whose gate list judges the head. The check says it waits for a runner.
3. **Leased.** A runner that serves the project (and, for an `independent` repository, whose operator neither wrote
   nor authorised the pull request) leases the run. The check is in progress.
4. **Judged.** The runner's signed verdict completes the check: success only when the signature is an active
   runner's, the verdict answers that runner's lease (run and nonce), names the run's head and base, the head is
   still the pull request's head into the judged branch, and every check of the base's gate list ran and passed.
   Anything else is a failure, with why. A head that moved, a retargeted or closed pull request, or a lease that ran
   out completes the check as cancelled; a new comment naming the head runs it again, as a new check run.

Webhooks can arrive late, twice or out of order: each delivery is taken once (by its id), and every handler reads the
pull request again from GitHub rather than trusting the delivery. A cron round every five minutes expires leases
that ran out and posts `wb/gate` on open heads a missed delivery left without one; a comment whose delivery was
missed is not recovered, so the waiting check says to comment again when nothing happens.

## Runners

A runner is a Workbench install with a key pair of its own, made by `github.runner-key` on its host. The private key
stays there, outside every folder Workbench's container mounts (the runner refuses one inside them). A round
(`github.runner`) leases a run, runs `ci.sandbox-run` on it as a child job, and signs the verdict only when the result
names the leased commit and base.

What a runner's signature vouches for is that install's word. Its host jobs take their configuration from
Workbench's daemon, which runs in the container beside `ci.run`'s steps, so a check's code that could change the
daemon could change what the sandbox runs. Until those steps run without that reach, list a runner only on a machine
whose Workbench runs projects you trust, and revoke it (`active = 0`) the moment that is in doubt.

### Requests

Every runner request is signed. The header is

```
Authorization: WB-Runner runner=<id>, time=<unix seconds>, signature=<base64url RS256>
```

and the signature is over the four lines `<METHOD>\n<path>\n<time>\n<hex SHA-256 of the body>`. The gate refuses a
runner that is not active, a time more than five minutes from its own, and a signature that does not verify.

| Request | Body | Answer |
|---|---|---|
| `POST /runner/lease` | `{}` | `204` when there is nothing to do; else the run: `{"run", "nonce", "repo", "pull", "head", "base", "base_ref", "project", "fetch", "url", "expires"}` |
| `POST /runner/renew` | `{"run", "nonce"}` | `200` with the new `expires`; `410` when the run was superseded or expired, and the runner stops it |
| `POST /runner/verdict` | the verdict below | `200` with the conclusion the check was given |

A lease lasts fifteen minutes and the runner renews it every five, so a runner that dies gives its run back soon. A
runner leases one run at a time, and a lease is claimed by one conditional update, so two runners never hold one run.

### The verdict

```json
{
  "run": "<the lease's run id>", "nonce": "<the lease's nonce>",
  "repo": "owner/name", "pull": 7, "head": "<40 or 64 hex>",
  "tree": "<the head's tree>", "base": "<the lease's base commit>", "base_ref": "main",
  "outcome": "ok | finding | usage | environment | cancelled",
  "checks": {"build": "passed", "format": "passed"},
  "required": ["build", "format"], "covers_gate": true,
  "summary": "<the run's own summary, at most 2000 characters>"
}
```

It is the body of `POST /runner/verdict`, so the request's signature is the runner's signature of the verdict: of
the commit, tree and base hashes in it, for that lease alone. The gate keeps the exact bytes, the signature and the
time it took them, so a verdict can be verified again later.

## Secrets

| Secret | What |
|---|---|
| `APP_KEY` | the GitHub App's private key, as GitHub gives it (PKCS#1 PEM) |
| `WEBHOOK_SECRET` | the App's webhook secret; every delivery's `X-Hub-Signature-256` is checked against it |

They are uploaded with the version (`cf deploy --secrets-file`), from a file made outside the repository and removed
afterwards. The App's client ID, the issuer of the tokens the key signs, is not secret: it is `APP_ID` in
`cloudflare.config.ts`.
