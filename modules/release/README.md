# release: Forgejo releases, Maven Central and the mirror

`release.publish` sends one version's files to one channel, after an explicit yes on its plan (see
`wb_release/commands.py`). This page covers `forgejo`, releases on our own Forgejo, and the two Maven routes beside
the plain `maven` kind: `central` for Maven Central, through the Central Publisher Portal, and `mirror` for our own
public Maven repository at https://maven.orthrus.cc. The other kinds are described in `wb_release/channels.py`.

## github

A release of a line (`set=<project>@<revision>`) is made at the line's commit. When the line's branch on GitHub holds
snapshots (a mirror with `history = false`), the repository has none of the line's own commits, so the release is made
at the snapshot whose `Source-Commit` trailer names that commit, found in GitHub's own listing of the branch. A commit
no snapshot names is refused before anything is uploaded: run `wb mirror <remote>` first.

## forgejo

A channel of `kind = "forgejo"` makes a release on a Forgejo (or Gitea) server through its `/api/v1`, as a `github`
channel does on GitHub. `base_url` is the server's root, not its API (a trailing `/api/v1` is dropped), `project` is
the repository as `owner/repo`, and `secret` names a Forgejo access token with `write:repository`, sent as
`Authorization: token <token>` and only ever to `base_url`. Plain http is taken only to this machine, so a local
server is named by its loopback address (`http://127.0.0.1:3000`), not by the host name its `ROOT_URL` gives; its own
links (the release's `html_url`, each file's `browser_download_url`) name that host and are recorded but never
fetched.

What a publish does, in order:

1. The quote reads local files only. The plan names the tag (default `{version}`), the name, `release_type` and
   `visibility`, the commit the tag is made at (`commit`, or with `set=<project>@<revision>` the line's commit), the
   release list files are attached under (`upload_endpoint`) and whether they are read back.
2. After the yes, it pages through the repository's releases (drafts included, which the token sees) for one with
   the tag, and asks for the tag itself. A release with the tag stops the publish; so does a tag that exists at
   another commit than a commit id given, since Forgejo would make the release on the existing tag.
3. It creates the release: the notes are its body, `release` is a release and `beta` or `alpha` a prerelease,
   `draft` a draft (which makes no tag until it is published in Forgejo).
4. It attaches every file in a multipart form, in the field `attachment`, named as the plan names it. Forgejo keeps
   no digest of an attachment, so with `readback` (the default) each one is downloaded again from
   `<base_url>/attachments/<uuid>` and hashed: the receipt says by SHA-256 whether the server holds the file
   published, and other bytes are a finding. With `readback = false` the receipt compares by size alone.
5. It reads the tag again and records its commit in the receipt; a tag at another commit than the one given is a
   finding.

`release.status channel=<name> version=<version> 'files=[...]'` reads the release with the tag and, with readback,
hashes the files it holds of the names given, so it compares by SHA-256 too.

```toml
[secrets.release_forgejo]            # a Forgejo access token with write:repository
host = '<file>'

[modules.release.channels.forgejo-<project>]
kind = "forgejo"
base_url = "http://127.0.0.1:3000"
project = "orthrus-research/<repository>"
secret = "release_forgejo"
rules = "<rules name>"
# page_url = "http://127.0.0.1:3000/orthrus-research/<repository>/releases/tag/{tag}"   # else the server's html_url
# readback = true
defaults = { release_type = "beta", tag = "{version}", name = "{version}" }
```

Then `wb run release.publish channel=forgejo-<project> version=<version> set=<project>@<revision>` quotes the
plan, and nothing is sent before `wb approve`.

Both lay a version out as Maven does, under `<group path>/<artifact>/<version>/`, and both take the files in their
Maven names: `<artifact>-<version>.jar`, `<artifact>-<version>-sources.jar`, and so on (a build's `pom-default.xml`
and `module.json` are renamed by role). A POM or Gradle module file among the files must be of the channel's
coordinates.

## central

What a publish does, in order:

1. The quote reads local files only. Workbench writes the POM it will publish: the build's POM when one is among the
   files (its coordinates, packaging and dependencies) with the channel's `pom` metadata and the rules' `licence`
   set in it, or a POM of the coordinates alone. Central needs the JAR, its `-sources.jar` and its `-javadoc.jar`;
   with `javadoc = "placeholder"` Workbench writes a javadoc JAR holding only a README, and the plan says so. The
   written files are in the plan with their SHA-256, like every other file.
2. After the yes, it asks the Portal whether Central has published the version, and stops if it has, or if the
   Portal does not answer.
3. It signs every file with the channel's key: `gpg --batch --pinentry-mode loopback --detach-sign --armor`, the
   gpg on PATH, the passphrase given on gpg's standard input. With `signing.keyring`, the armored secret key is
   imported into a throwaway gpg home that is removed afterwards; without it, gpg's own home must hold the key.
   Each signature is verified to be by that key.
4. It builds the bundle (every file, its `.md5`, `.sha1`, `.sha256` and `.sha512`, and its `.asc`), uploads it with
   the user token, and polls the deployment until it is `VALIDATED` (`USER_MANAGED`, the default: a person then
   presses Publish in the Portal, which Workbench never does) or `PUBLISHED` (`AUTOMATIC`), or `FAILED`.
5. The receipt keeps the deployment id, its last state, the Portal's errors when it failed, and the bundle's
   SHA-256.

## mirror

What a publish does, in order:

1. Every request goes to the bucket's S3 API, signed with Signature Version 4 by the access key from Workbench
   secrets. The channel publishes its `group` and that group's subgroups only, and refuses any other at load.
2. Before writing anything, it reads every path of the version (each file and its four checksum files). A path
   that holds the same bytes is kept as it is; a path that holds other bytes stops the publish, so a published file
   is never replaced. A version whose every file is already there with the same bytes, and listed in the metadata,
   is reported as held and nothing is written.
3. It writes the missing paths, each with `If-None-Match: *`, so a writer racing the publish is refused rather
   than overwritten. Then it merges `maven-metadata.xml` with what the bucket holds (every version listed stays;
   latest and release name the newest) and writes it with `If-Match` on the ETag it read, then its checksums.
4. It reads every path back from `public_url`, past any cache, and records in the receipt whether each file served
   is the file published. A path served with other bytes is a finding.

## store

A channel of `kind = "store"` copies files into the same kind of bucket by SHA-256: each file goes to
`<project>/files/<sha256>/<name>` (`project` is the key prefix, such as `store`), the layout the Set's build logic
reads a file from when a build has no Store. There are no checksum files and no metadata, since the path names the
bytes, and the publication rules do not apply: it copies exactly the bytes it is given, development JARs included.
`version` only labels the receipt. With `set=<project>@<revision>` it copies the Store bytes that revision names for
the project's line. As with the mirror, every path is read first, a path holding other bytes stops the publish before
anything is written, each write is conditional (`If-None-Match: *`), and every file is read back from `public_url`.

```toml
[modules.release.channels.store]
kind = "store"
base_url = "<the account's S3 API endpoint>"
bucket = "orthrus-maven"
public_url = "https://maven.orthrus.cc"
project = "store"
key_id_secret = "release_mirror_key_id"
secret = "release_mirror_secret"
```

### At every landing

`wb land` keeps the mirror in step with the Set. With `[modules.release.landing]`, once a landing's branches have
moved it runs `release.land-copy landing=<id>`, which copies the artifacts listed for each line the landing moved,
from the Store by the SHA-256 the new set names, into the store channel named there. Only listed artifacts go out:
the bucket is public, so a project whose sources are not public lists its binaries alone.

```toml
[modules.release.landing]
channel = "store"
artifacts = { orthlib = ["mod", "mcp"] }   # what a plain clone of a consumer takes: the consumers' [uses]
```

`release.land-copy` takes no quote, and the rule that every publish waits for a yes still holds for
`release.publish`: the copy is a step of the landing the person ran, it reads the landing's record and refuses one
whose Set commit was never made, and it writes only to a channel of kind `store`, by SHA-256, once. Files already
there with the same bytes are kept, so running it again changes nothing. A copy that fails (the bucket unreachable,
or other bytes at a path, which is a finding) does not undo the landing: the record keeps `copy` as failed, and the
next `wb land` runs it again. It is plumbing of `wb land` (`internal = "land"`): the daemon refuses it from
anything else, so a copy still due runs at the next `wb land` (or `wb work sync`, for a lander).

## Config

Placeholders are in angle brackets. Secrets are files named in `[secrets.<name>]`; a channel names a secret, never
its value.

```toml
[secrets.release_central]          # the Portal user token, as <token username>:<token password>
host = '<file>'
[secrets.release_signing_passphrase]
host = '<file>'
[secrets.release_signing_key]      # the armored secret key: gpg --armor --export-secret-keys <FINGERPRINT>
host = '<file>'
[secrets.release_mirror_key_id]    # the bucket's access key id
host = '<file>'
[secrets.release_mirror_secret]    # the bucket's secret access key
host = '<file>'

[modules.release.rules.<rules name>]
java = 8
production = ["<artifact>-{version}.jar"]
dependencies = ["<group>:*"]
licence = { name = "<licence name>", url = "<licence URL>" }   # the licence the POM declares

[modules.release.channels.central]
kind = "central"
base_url = "https://central.sonatype.com"
project = "cc.orthrus:<artifact>"
secret = "release_central"
rules = "<rules name>"
publishing_type = "USER_MANAGED"   # or "AUTOMATIC"
javadoc = "built"                  # or "placeholder": a javadoc JAR holding only a README
signing = { key = "<FINGERPRINT>", secret = "release_signing_passphrase", keyring = "release_signing_key" }
# poll_interval = "10s", poll_timeout = "40m"; checksums = ["md5", "sha1", "sha256", "sha512"]

[modules.release.channels.central.pom]   # the POM's metadata
name = "<name>"
description = "<description>"
url = "<project URL>"
developers = [{ id = "<id>", name = "<name>", url = "<profile URL>" }]
scm = { url = "<repository URL>", connection = "scm:git:<clone URL>", developer_connection = "scm:git:<push URL>" }

[modules.release.channels.mirror]
kind = "mirror"
base_url = "<the account's S3 API endpoint>"
bucket = "orthrus-maven"
public_url = "https://maven.orthrus.cc"
group = "cc.orthrus"
project = "cc.orthrus:<artifact>"
key_id_secret = "release_mirror_key_id"
secret = "release_mirror_secret"
rules = "<rules name>"
# region = "auto"; checksums = ["md5", "sha1", "sha256", "sha512"]
```

Then `wb run release.publish channel=central version=<version> 'files=[...]'` (or `set=<project>@<revision>`)
quotes the plan, and nothing is sent before `wb approve`. The plan costs nothing, so its quote stays open for a day
(`[quotes] plan_ttl` in the core config, against five minutes for a priced one); when the job runs it builds the
plan again and asks again if anything differs. `release.status channel=<name> version=<version>` says
what the channel holds, and `release.check channel=<name>` checks files as a publish to it would, with no network.

## Release status

`release.status project=<name> version=<version>` answers, in one call, where a release made with `release.ship`
stands. It reads the record the release keeps (`<store>/releases/<project>/<version>.json`) and asks every channel in
it, and every channel `[modules.release.projects.<name>]` names, what it holds now. Each channel is one row:

| Field | Says |
|---|---|
| `channel` | the channel's name |
| `state` | what it holds now: `held`, `absent`, `unanswered` (it could not be asked; `error` says why) or `unknown` (no channel has the name any more) |
| `url` | where the release is, when it is held (its page, or its Maven coordinates) |
| `checked` | when it was asked |
| `recorded` | what the record says: `done`, `publishing`, `failed`, or `not attempted` when the release stopped before it |
| `files` | the recorded files it holds with the recorded bytes (`same`), and those it holds otherwise or no longer holds |

A channel the record says is done that holds nothing now, holds other bytes or lacks a recorded file is a finding,
and so is a channel that could not be asked. With no record it answers `no release of <name> <version> is recorded;
name channel= to ask one channel`. `channel=<name>` beside `project=` asks that one channel, recorded or not, with
`files=` and `tag=` as a plain `release.status channel=` takes them. `release.publish` is the one-channel manual
form; `release.ship` is the release.

## Before a first publish

- Central: a Portal account whose namespace `cc.orthrus` is verified, and a user token generated in the Portal
  (its username and password go in one secret file, joined by a colon).
- A signing key whose public key is on a key server Central reads, its full fingerprint in `signing.key`, its
  passphrase in a secret file, and its armored secret key in another (`signing.keyring`). The image carries gpg;
  rebuild it after updating if it was built before.
- The mirror: an API token for the bucket with object read and write, whose access key id and secret access key go
  in two secret files, the account's S3 endpoint in `base_url`, and the bucket served publicly at `public_url`.
- A `licence` in the rules the central channel names.
