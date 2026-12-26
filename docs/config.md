# Config layers

A machine's config folder can lie over shared folders: `[core.config] layers = [...]` in its `workbench.toml`. A
team keeps its common config (launcher profiles, CI projects, card lists, plans) in one versioned folder, and each
machine adds only its paths and secrets. The machine folder merges last and wins, and `wb config show --origin` names
the layer behind every value.

A machine's paths are named once, as the host names them, in `[paths]`: `out` (the read-write root, mounted at
`/mnt/out`, holding the Store, the run records and the pin cache), `releases`, `backup`, and `[paths.roots.<name>]`
for the other folders the container may read or write (mounted at `/mnt/<name>`). The old spellings
`[paths.roots.out]` and a root's `container` are still read, each with a warning in `wb config show --local`, `wb
doctor` and the daemon's log. The retired keys are refused: a config that sets `[modules.ci] store`, `records` or
`pin_cache`, `[modules.toolchain] pin_cache`, a project's `workflow`, one of the ten retired `[modules.lab]` keys or
`[modules.vast] templates` or `root` stops the daemon at load, and `wb config show --local` and `wb doctor` say so, each
naming its file and line and what replaced it.

A machine that has no use for some modules parks them: `[core.modules] park = ["render", "profile"]`. A parked
module's manifest and config are still read, so a shared layer may configure it, but its commands are inactive, each
naming the setting as its reason, a module that requires it is inactive with it, and its startup hook, its schedules
and its host routines do not run. Nothing is removed: the person unparks it, and the next daemon start brings it
back (`wb restart`, which drains running jobs first and changes no release; or `wb deploy`, with a new one).
