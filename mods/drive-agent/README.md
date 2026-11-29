# The drive agent

A small client mod for Minecraft 1.12.2 on Cleanroom that a session puts beside the game's own mods. It changes
nothing in the world and does nothing unless a system property turns a part of it on.

**Capture** (`-Dwb.capture=true`): a screenshot once the player has held still for `wb.capture.settleTicks` (400);
with `-Dwb.capture.tour=true`, one at every new viewpoint after the settle, so a session steps through views by
teleporting. Each capture logs marker lines (`WB VIEW n fps=.. avgFps=.. heap=..MB`, `WB CAPTURE n <path>`,
`WB HEAP AFTER GC ..MB`). Shots go to `screenshots/` of `wb.capture.dir`, by default the game folder.

**Driver** (`-Dwb.driver=true`): requests a session writes to `wb.driver.inbox` (by default `<game>/wb-inbox`) are
answered on the game's thread in `wb.driver.outbox` (`<game>/wb-outbox`): `status`, `screenshot`, `chat`, `key`
(through the game's key bindings), `click` (on the open screen), `close` and `quit`. `wb run drive.send inbox=...
action=status` sends one and waits for its answer.

**Route** (with the driver): `{"action": "route", "file": "<absolute path>", "name": "01-flight"}` flies a camera route
(`wb/route/v1`, from `wb run drive.path`): each client tick the player takes the pose of frame `floor(tick * fps / 20)`,
and the game sends its moves to the server as a player's. A route never cuts and never moves more than 8 blocks a tick
(the server refuses 10). Each tick goes to `<game>/wb-route/<name>.csv`; the lines `WB ROUTE start`, `WB ROUTE done
<name> poses=.. frames=.. planned=..s actual=..s ticks=..` and `WB ROUTE stopped` mark it. `route-status` and `route-stop`
follow and stop it. A tour view with a `route` key has lab.run do all of this after the view's capture.

Build it with its wrapper (JDK 26 runs Gradle; the bytecode is Java 21, the oldest Java Cleanroom runs on):

```
cd mods/drive-agent
./gradlew build          # build/libs/wbdrive-<version>.jar, remapped for the game
```

Give it to a session as a member of the launch it plays (once its JAR is in the Store, a third entry or a
project's artifact), with the parts it should run as the session's JVM options:

```
wb play <project>:<launch> --jvm client:-Dwb.driver=true --jvm client:-Dwb.capture=true
```
