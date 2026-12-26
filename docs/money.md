# Money

A command that spends money (`vast.rent`, `vast.probe`) stops in `awaiting_approval` with one exact quote (card,
driver, host, price, cap, the most it can cost) and a ready-made prompt. It runs only after an explicit yes:
`wb approve JOB --quote Q`, given by you, or relayed by another program after your yes. A priced quote expires after
five minutes (`[quotes] ttl`) and is replaced if the price rises; no setting, budget or schedule can approve. A
`release.publish` quote is a plan at no cost (every file by SHA-256) and stays open for a day (`[quotes] plan_ttl`,
which applies only to a command that declares `quote_kind = "plan"` and only while its quote costs nothing); the
job builds the plan again when it runs and asks again if anything differs. Through `wb mcp`, `approve` asks the
person through the client; where the client cannot ask, or answers without a yes, it gives the `wb approve` line
for the person to run. A rental is destroyed in
`finally`, at its cap, when billed above its quote, by its own dead man's switch, and by the next start's clean-up.

`vast.rent` rents one exact offer: the one `offer=` names, or with `gpu=<card>` alone the cheapest offer of that
card at or below `max_dph` that fits the bundle (cores, memory, disk), which the quote picks and pins with its host
and price. A run that finds the pinned offer gone, no longer fitting or dearer quotes again (the cheapest match then),
and the new quote is a new question. `wb rent [project][@set|@head][:launch] --tour <file> --gpu "RTX 3060" --max-dph
0.30 [--cap 90m] [--disk <GB>]` does the whole preparation in one call: it resolves the launch as `wb play` does,
has the daemon make the bundle (`vast.bundle-launch`, on the host) and check it (`vast.bundle-check`), and submits
`vast.rent gpu= max_dph=`. It stops at the quote with exit code 6 and the `wb approve` line; `wb job <job> --wait`
follows the rental once the person has said yes. A step that does not pass stops it before anything is quoted.
