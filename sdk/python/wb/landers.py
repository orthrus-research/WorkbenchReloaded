"""Who may publish a landing on this machine, and the credential a landing pushes with.

[modules.ci] in the machine config:

    landers = ['kim']                          # who may run wb land here; empty or absent: anyone
    lander_command = ['~/bin/who-am-i']        # prints the caller's name on its first line of stdout
    landing_user = 'lander'                    # the forge account a landing pushes as
    landing_token_file = '~/.config/wb/secrets/landing'   # that account's token, one line, mode 600

With ``landers`` set, wb land asks ``lander_command`` who is calling and goes on only for a name the list holds; a
command that is missing, fails, times out or prints nothing refuses the landing (it fails closed). A dry landing
(wb land --dry) is open to anyone, since it moves no ref and publishes nothing: one by anyone else validates project
targets only, finishes no open landing, and ends with the command to hand to a lander. wb work sync then finishes or
cleans up an open landing only for a lander, and tells anyone else that one is open.
The name comes from the machine, not from a flag or a variable wb reads, so a caller cannot name itself by accident.
It is a guard against mistakes, not a boundary: whoever can run the command as the same user can run anything else
that user can, and can edit the config.

With ``landing_token_file`` set, every push a landing makes to the landing remote (its landing refs, the rehearsal,
the Set's main, each set-named branch, its tag, and the refs it deletes) and the forge calls that mark its pull
requests merged authenticate as ``landing_user`` with that token, given to git as an HTTP header in git's environment
(never in argv or a URL, so never in what a refused push says), with every credential helper switched off, so a
refused token never falls back to the caller's own credential. A forge that protects its set-named branches for
that account alone then takes them from a landing and from nothing else. The file is read when a landing starts; a
file that is named and missing or empty refuses the landing."""

from __future__ import annotations

import base64
import os
import subprocess
from pathlib import Path

from .workspace import WorkspaceError

TIMEOUT = 15  # seconds lander_command may take before the landing is refused
USER = "lander"  # landing_user when it is not set: Forgejo reads the token, not the name


class Gate:
    def __init__(self, ci: dict, run=subprocess.run):
        self.run = run
        landers = ci.get("landers") or []
        if isinstance(landers, str) or not all(isinstance(n, str) and n.strip() for n in landers):
            raise WorkspaceError("[modules.ci] landers is a list of names, such as ['kim']")
        self.landers = [n.strip() for n in landers]
        command = ci.get("lander_command") or []
        if isinstance(command, str):
            command = [command]
        if not all(isinstance(word, str) for word in command):
            raise WorkspaceError("[modules.ci] lander_command is a command as a list of words, such as "
                                 "['~/bin/who-am-i']")
        self.command = [os.path.expanduser(command[0]), *command[1:]] if command else []
        self.user = str(ci.get("landing_user") or USER)
        self.token_file = str(ci.get("landing_token_file") or "")
        self._token: str | None = None

    # -- who is calling -------------------------------------------------------------------------------------------
    def who(self) -> tuple[str | None, str]:
        """The caller's name as lander_command prints it, and why there is none when there is none."""
        if not self.command:
            return None, "no [modules.ci] lander_command names the caller"
        try:
            done = self.run(self.command, capture_output=True, text=True, timeout=TIMEOUT,
                            stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError) as error:
            return None, f"lander_command could not run ({type(error).__name__})"
        lines = (done.stdout or "").strip().splitlines()
        if done.returncode != 0 or not lines or not lines[0].strip():
            said = (done.stderr or "").strip().splitlines()
            return None, "lander_command named no one" + (f": {said[-1][:200]}" if said else "")
        return lines[0].strip(), ""

    def check(self) -> str | None:
        """The lander's name when [modules.ci] landers is set and the caller is on it; None when anyone may land.
        Anyone else is refused with a WorkspaceError that says what to do instead."""
        if not self.landers:
            return None
        name, why = self.who()
        if name in self.landers:
            return name
        caller = f"this caller is {name}" if name else f"the caller is not known ({why})"
        raise WorkspaceError(f"only {', '.join(self.landers)} may land on this machine ([modules.ci] landers), and "
                             f"{caller}. Nothing was checked or moved: push your branch, open a pull request, and "
                             f"hand the landing to {' or '.join(self.landers)} (wb land --dry, which anyone may run, "
                             "checks it first and names the command to hand over)")

    def allows(self) -> bool:
        try:
            self.check()
            return True
        except WorkspaceError:
            return False

    # -- the landing credential -------------------------------------------------------------------------------
    def token(self) -> str | None:
        if not self.token_file:
            return None
        if self._token is None:
            path = Path(os.path.expanduser(self.token_file))
            try:
                value = path.read_text(encoding="utf-8").strip()
            except OSError:
                value = ""
            if not value:
                raise WorkspaceError(f"[modules.ci] landing_token_file names {path}, which is missing or empty, so "
                                     "nothing can land: put the landing account's token there")
            self._token = value
        return self._token

    def auth(self) -> str | None:
        """The Authorization header value a landing's pushes and forge calls carry; None: the caller's own."""
        token = self.token()
        if token is None:
            return None
        return "Basic " + base64.b64encode(f"{self.user}:{token}".encode()).decode()

    def git_env(self, environ=None) -> dict:
        """What to add to git's environment so it pushes with the landing credential and only with it: an
        http.extraHeader and a cleared credential.helper, after any GIT_CONFIG_* entries already set. Empty when no
        landing credential is configured."""
        auth = self.auth()
        if auth is None:
            return {}
        environ = os.environ if environ is None else environ
        try:
            start = int(environ.get("GIT_CONFIG_COUNT") or 0)
        except ValueError:
            start = 0
        entries = [("credential.helper", ""), ("http.extraHeader", f"Authorization: {auth}")]
        env = {"GIT_CONFIG_COUNT": str(start + len(entries)), "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "",
               "SSH_ASKPASS": ""}
        for offset, (key, value) in enumerate(entries):
            env[f"GIT_CONFIG_KEY_{start + offset}"] = key
            env[f"GIT_CONFIG_VALUE_{start + offset}"] = value
        return env
