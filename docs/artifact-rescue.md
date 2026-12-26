# Artifact rescue

A build plugin or library version its public repositories no longer serve goes into toolchain's rescue repository, a
local Maven repository with a receipt for every file. `toolchain.repo-add coordinates=group:artifact:version` with
`file=` or `url=` and the expected `sha256=` refuses other bytes, never replaces bytes it holds, and writes a minimal
POM when the original is lost (`dependencies=`), a marker for each Gradle plugin a JAR implements (`plugins=`), the
metadata, and a receipt with its `reason=`. Coordinates that cannot come back under their own name (a renamed release,
a retained or patched build) are mapped in `[modules.toolchain] substitutions`. Every build `ci.run` runs reads both
through its Gradle home's `init.d`, and `toolchain.repo-init gradle_home=...` writes the same script for builds on the
host (the repository then lives under a root, such as the out root). Gradle asks the repository only for the exact
versions it holds, so it never stands in for what a public repository still serves. `repo-list` shows what it holds
and why; `repo-verify` hashes it all again.
