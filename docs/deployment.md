# Deployment

Workbench is deployed on Linux, as one of two kinds (`[core.deployment] kind`), each an instance of a name
(`[core.deployment] instance`, default `wb`) on a container engine (`[core.deployment] engine`, default `auto`).

| | workstation | server |
|---|---|---|
| config | `~/.config/wb` | `/etc/wb` (every user's, when they have no folder of their own) |
| token, compose file, deploy records | `~/.config/wb/run` (0600) | `/var/lib/wb-<instance>/run` (0640, group `wb`) |
| releases | `~/.local/share/wb/releases` | `/opt/wb/releases` |
| lab home, GPU lease | `~/.local/share/wb/lab` | `/var/lib/wb-host/<instance>/lab`; one lease for every GPU user in `/var/lib/wb-gpu` |
| started by | the engine (`unless-stopped`) and a `systemd --user` unit for wb-host, in the desktop session | system units `wb-core@<instance>`, `wb-display@<instance>` (Xorg on the GPU, or Xvfb) and `wb-host@<instance>` |

A second instance name keeps another Workbench on the same machine apart: its compose project, its state volume
(`<instance>-state`), its units and a server's folders.

The engine is Docker as root (the host's network), rootless Docker (a port on loopback, reaching wb-host at
RootlessKit's `10.0.2.2`; its RootlessKit must let containers reach the host's loopback,
`DOCKERD_ROOTLESS_ROOTLESSKIT_DISABLE_HOST_LOOPBACK=false`), rootless Podman (the host's network, `keep-id`) or
Docker Desktop. `auto` asks Docker, then Podman, and each whether it runs rootless; `docker-rootless` and
`podman-rootless` say so without asking. Only Docker as root has run end to end so far, with both kinds'
lifecycles (a server's without its units installed); rootless Docker and Podman, an installed server and its
headless Xorg display are written to their documentation and not yet run. `wb host install` shows what it would install for the kind, and
`--yes` installs it; a server's units are root's (`sudo wb host install --yes`), with `[runner] display` and
`[runner] headless` for the display game sessions run on. `wb up --foreground` is what `wb-core@<instance>` runs.

`wb deploy` restarts the daemon and the host runner together, so a deploy is the owner's call and is asked for
first. It drains before the restart: no new root job starts, queued jobs run after it, and running jobs get
`--wait` (default 10m) to end; they are cancelled only with `--now`, and without it a job still running stops the
deploy. A daemon too old to drain is restarted only when nothing runs, or with `--now`. Every session's `wb` MCP
server keeps the release it started from, which the new daemon refuses, so each one reconnects afterwards.

`wb restart` is that drain and restart alone, for a change that needs a fresh start but no new code (a fixed key of
the config, such as `[core.modules] park`, which `wb config reload` refuses and names it for): it drains as a deploy
does (`--wait`, default 10m; a job still running after it stops the restart), then restarts the daemon and the host
runner on the release already in service. It runs no gate, builds no image and makes no release, leaves the hooks as
they point, and adds one line under `restarts` in the deploy record. `wb restart --now` skips the drain and names the
running jobs it cuts. `wb config reload --restart` reloads by a restart, with the default wait.

## Toolchains in the image

Run the CLI from a checkout with `bin/wb`. The config folder is `~/.config/wb`; start from
`config.example`.

The image holds its JDKs; other toolchains are optional. `image/pins.toml` pins them (`[tool.<name>]`: a download
and its SHA-256, today Node and Zig), and a machine names the ones its projects need in `[core.image] tools =
["node"]`: `wb build` builds just those in, checked, with their programs on `PATH`. A toolchain another project needs
is one more `[tool]` table and `python image/pins.py lock`.
