# jdk

Finds an installed JDK by major version, exact version or vendor, the same way on Windows,
Linux and macOS. Build scripts use it instead of hard-coding install paths.

## Use

```sh
wb run toolchain.jdk argv=find argv=26                       # the java executable of a Java 26 JDK
wb run toolchain.jdk argv=find argv=26 argv=--exact argv=26.0.2.1      # only that release (a +build suffix may follow)
wb run toolchain.jdk argv=find argv=25 argv=--vendor argv=Adoptium argv=--home
wb run toolchain.jdk argv=list
```

```python
from orthrus_tools.jdk import find

java = find(26, exact="26.0.2.1").java
```

## Where it looks

In order, the first match wins:

1. `--java`, a java executable or a JDK home.
2. `JAVA_HOME_<major>_X64` or `_ARM64`, which GitHub's `setup-java` sets for each version.
3. `JAVA_HOME`, then `java` on `PATH`.
4. Per platform:
   - Windows: `Program Files` under Eclipse Adoptium, Java, Microsoft, Zulu, Amazon Corretto
     and BellSoft; per-user installs under `%LOCALAPPDATA%\Programs`; Scoop.
   - Linux: `/usr/lib/jvm`, `/usr/java`, `/opt/java`, `/opt`.
   - macOS: `/Library/Java/JavaVirtualMachines` and the per-user equivalent.
5. IntelliJ's `~/.jdks`, Gradle's `~/.gradle/jdks` and SDKMAN.

A JDK's version and vendor come from its `release` file, so nothing is run unless that file is
missing. Exit status: 0 found, 2 usage error, 3 no matching JDK on this machine. With `--json`
the `result` holds the JDK's `home`, `java`, `version`, `major` and `vendor`.

## Resolve and install a build

`resolve` asks a vendor for its build of a Java version; `install` puts a build under a JDK root, checked against
its SHA-256. Temurin is the default vendor; Amazon Corretto is the fallback where Temurin has no build.

```sh
wb run toolchain.jdk argv=resolve argv=26 argv=--platform argv=linux-aarch64              # Temurin's latest 26: version, URL, SHA-256
wb run toolchain.jdk argv=resolve argv=8 argv=--release argv=jdk8u514-b01                 # exactly that Temurin release, this machine's platform
wb run toolchain.jdk argv=resolve argv=26 argv=--vendor argv=corretto argv=--verify            # Corretto's, downloaded and hashed before it is trusted
wb run toolchain.jdk argv=install argv=26 argv=--lock argv=image/jdks.lock argv=--into argv=~/.jdks   # the build a lock names for this machine
```

- A build is named by its key (`26`, `8`, `28-ea` for early access), vendor and platform (`linux-x64`,
  `linux-aarch64`, `windows-x64`, `mac-aarch64`, `mac-x64`).
- Temurin answers the link and its SHA-256 in one response. Corretto's `latest` link redirects to the versioned file
  and `latest_sha256` gives its checksum: two answers a new release could fall between, so `--verify` downloads and
  hashes the file, and a lock refresh always does for Corretto.
- `install` downloads through the pin cache (`WB_PIN_CACHE`) when there is one, refuses bytes that do not match,
  unpacks only inside the build's own folder (`temurin-26.0.2.1+1`, `corretto-26.0.2.11.1`) and keeps an install
  that is already there. A macOS bundle's home is its `Contents/Home`.
- Nothing swaps one vendor's build for another's: a project that pins Gradle's toolchain vendor (OrthLib asks for
  `JvmVendorSpec.ADOPTIUM`) needs that vendor's build, so the lock records the vendor of each.

Workbench's image and rentals take their JDKs from `image/jdks.lock`, which `python image/pins.py refresh` makes from
the policy in `image/jdks.toml`.
