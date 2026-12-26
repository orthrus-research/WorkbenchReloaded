# The drive agent

A small client mod for Minecraft 1.12.2 on Cleanroom that a session puts beside the game's own mods. It changes
nothing in the world and does nothing unless a system property turns a part of it on.

**Capture** (`-Dwb.capture=true`): a screenshot once the player has held still for `wb.capture.settleTicks` (400);
with `-Dwb.capture.tour=true`, one at every new viewpoint after the settle, so a session steps through views by
teleporting. Each capture logs marker lines (`WB VIEW n fps=.. avgFps=.. heap=..MB`, `WB CAPTURE n <path>`,
`WB HEAP AFTER GC ..MB`). Shots go to `screenshots/` of `wb.capture.dir`, by default the game folder.

**Driver** (`-Dwb.driver=true`): requests a session writes to `wb.driver.inbox` (by default `<game>/wb-inbox`) are
answered on the game's thread in `wb.driver.outbox` (`<game>/wb-outbox`): `status`, `screenshot`, `chat`, `key`
(through the game's key bindings), `move`, `click`, `press`, `type` (below), `close` and `quit`. `wb run drive.send inbox=...
action=status` sends one and waits for its answer.

**Input in a screen** (with the driver): these go in where the window's own mouse and keyboard events do, so the game
takes them off its input queue and the open screen, Forge's GUI input events and the mods that listen to them
(HadEnoughItems, ModularUI) see what a person's hand would give them.

| Request | Does |
|---|---|
| `{"action": "move", "x": 120, "y": 80}` | puts the pointer there, and it stays until the window's own pointer moves |
| `{"action": "click", "x": 120, "y": 80, "button": 0}` | moves there, presses and releases (0 left, the default; 1 right; 2 middle) |
| `{"action": "press", "key": "R"}` | presses and releases a key by its LWJGL name (`R`, `ESCAPE`, `RETURN`, `LSHIFT`), with or without a screen |
| `{"action": "type", "text": "oven"}` | types the text into the open screen |

`x` and `y` are GUI-scaled pixels from the top left of the screen, which `status` gives as `width` and `height` while
one is open; a point outside it is refused. Each answers once the game has taken the input and drawn a frame, a few
ticks later, with the `screen` that was open and the one open `after`; requests behind it wait for it. The mouse and
keyboard of the computer are not touched. While a request is going, moving the computer's mouse does not move the
pointer it put down, and that mouse's own events wait. They normally reach the game once the request is through, but
Cleanroom's queue holds 1024 and drops the oldest, so if a request stalls while the mouse keeps moving, real clicks or
releases can be lost.

A request ends early, with an error, when the game has not taken its input and drawn a frame within 10 seconds, or when
the screen changes before its press or all of its text is through (a key or click that itself opens or closes a screen
succeeds). What is left of it is then dropped, never done later, and a button or key it had put down comes up.

A click that stops the game (Quit Game) usually gets no answer: the game is gone before it could be written. Use the
`quit` request to stop a game.

A Cleanroom whose window has no LWJGLY bridge (0.6) has only `click`, which then calls the screen's own click method,
so mods that listen to Forge's events do not see it, and its answer says `"direct": true`.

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
