"""
SFTP Helper

This module provides functions to interact with an SFTP server, allowing users
to perform file uploads, downloads, and deletions, as well as to check file
existence remotely.

Backed by the system OpenSSH client (the ``sftp`` binary driven in batch mode
via ``os_helper.system``) rather than an in-process SSH library. This is a
deliberate choice: OpenSSH is the reference SSH implementation, it ships on
macOS, Linux and Windows 10+/Server 2019+, and it authenticates exactly the
way the operator's own ``ssh`` / ``sftp`` commands do, which matters most of
all. In particular it honours the SSH agent and lets ``sftp_key`` point at
your *public* key (the recommended value: ``~/.ssh/id_ed25519.pub``, letting
the agent or a hardware token perform the signature, so no private-key
material is ever named in the config) as readily as at a private key, which
an in-process library cannot do.

Host key verification is on by default and cannot be disabled: every invocation
passes ``StrictHostKeyChecking=yes``, so a host whose key is not already in
``~/.ssh/known_hosts`` is rejected. A caller who wants to trust an additional
store may point ``cred["sftp_known_hosts"]`` at an extra known_hosts file.

The command is identical on every OS, so there is no per-platform branching:
the only cross-platform concern is whether the ``sftp`` binary is installed,
which is checked once, up front, with a clear error message.

Author:
- Warith HARCHAOUI (https://linkedin.com/in/warith-harchaoui)
"""

# ``from __future__ import annotations`` keeps every annotation a lazy string
# so the modern ``X | None`` / ``tuple[...]`` spellings evaluate on any of the
# supported interpreters (3.10+) without importing them at runtime.
from __future__ import annotations

import contextlib
import gzip
import hashlib
import logging
import os
import re
import secrets
import shlex
import shutil
import sys
import tarfile
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import os_helper as osh

from .transfer_plan import METER, SAMPLE_BYTES, gzip_level

logger = logging.getLogger(__name__)

# Diagnostics go through this module logger rather than bare ``print``. The
# suite-wide convention: libraries only emit records; the entry points
# configure handlers once, through ``osh.init_logging``.

# The external binary this module drives. OpenSSH ships on macOS, most Linux
# distributions, and Windows 10 1809+ / Server 2019+; the command line is
# byte-for-byte identical across all three, so the only portability question
# is "is it on PATH", answered by :func:`_require_sftp_binary`. Every transfer
# runs through ``sftp -b`` (batch mode) using ``reput``/``reget`` — OpenSSH's
# own resume-upload / resume-download commands — so retries continue instead
# of restarting (see :func:`_upload_resumable` / :func:`_download_resumable`).
_SFTP_BIN = "sftp"

# Deterministic suffix for the temp remote path an upload transfers into
# before being atomically published (renamed) onto the real destination — see
# :func:`_upload_resumable`.
_UPLOAD_TMP_SUFFIX = ".sftp-helper-upload"

# How long an SSH ControlMaster connection (see :func:`_control_path`) stays
# alive after its last client detaches, before OpenSSH closes it on its own.
# Long enough to cover a bulk operation's realistic total duration even
# across several separate sftp-helper calls; short enough that an idle
# socket does not linger indefinitely.
_CONTROL_PERSIST = "10m"

# Keepalive bounds for an *established* session, which ConnectTimeout does not
# cover.
#
# OpenSSH documents ConnectTimeout as "the timeout used when connecting to the
# SSH server": it bounds the TCP connect and the handshake, and nothing after
# them. Once a session is up, a server or network path that goes quiet mid
# transfer is waited on forever -- there is no read timeout. Elsewhere in this
# suite that exact failure mode held a process at 0 % CPU for over four hours
# before it was killed.
#
# ServerAliveInterval makes the client send an encrypted keepalive after this
# many seconds of silence; after ServerAliveCountMax unanswered ones it gives
# up. 15 x 4 means a dead session fails in about a minute instead of never.
#
# This matters more here than it would elsewhere because ControlMaster is on: a
# wedged master connection does not only hang its own transfer, every later
# call in the run attaches to the same socket and hangs with it.
#
# Override with SFTP_HELPER_SERVER_ALIVE_INTERVAL / _COUNT_MAX; set the
# interval to 0 to disable keepalives entirely (OpenSSH's own default).
_SERVER_ALIVE_INTERVAL = os.environ.get("SFTP_HELPER_SERVER_ALIVE_INTERVAL", "15").strip() or "15"
_SERVER_ALIVE_COUNT_MAX = os.environ.get("SFTP_HELPER_SERVER_ALIVE_COUNT_MAX", "4").strip() or "4"

# SSH compression (zlib, OpenSSH's fixed level 6) on every connection. The SFTP
# of Gandi Simple Hosting (OpenSSH 8.4p1, read from its banners on 2026-12-28,
# no login) offers "none,zlib@openssh.com" both ways, and accepts no command,
# so upload_many there goes file by file and no archive can be gzipped: this
# is the only compression such a server will ever apply. HTML, JSON, SVG and
# source code shrink to about a third; PDF, images, video and zip are already
# compressed and gain almost nothing, at the cost of client CPU. On a fast LAN
# zlib itself becomes the bottleneck: SFTP_HELPER_COMPRESSION=no turns it off.
# With ControlMaster, the master connection negotiates compression for every
# call attached to it, so _ensure_master builds its options here too, and a
# master opened before a change keeps its setting until it closes.
_COMPRESSION_OFF = ("no", "0", "false", "off")


def _compression_enabled(value: str | None) -> bool:
    """Read ``SFTP_HELPER_COMPRESSION``: on unless it says no, 0, false or off."""
    return (value or "yes").strip().lower() not in _COMPRESSION_OFF


_COMPRESSION = _compression_enabled(os.environ.get("SFTP_HELPER_COMPRESSION"))

# OpenSSH's own trace (-v) on every call, kept apart from stderr. On 2026-12-30
# Gandi refused a correct password all day to sftp-helper while FileZilla got
# in. The same argv run by hand was accepted, then refused seconds later.
# The bare "Permission denied" could not say whether the password had reached
# the server. Asking again with -v after a refusal would mean one more login on
# a host that is already refusing, so the trace is recorded on every call
# instead: _system strips it from stderr (callers classify stderr and must see
# what they always saw). _raise_if_connect_error quotes its authentication
# steps when a login fails. SFTP_HELPER_SSH_TRACE=no turns it off.
_SSH_TRACE = _compression_enabled(os.environ.get("SFTP_HELPER_SSH_TRACE"))

# Lines that -v adds to stderr besides the "debug1:" ones.
_TRACE_PREFIXES = (
    "debug",
    "Authenticated to ",
    "Transferred: sent ",
    "Bytes per second: ",
    "The following connections are open:",
    "  #",
)

# The trace lines worth quoting after a failed login, in the order they come.
_AUTH_TRACE_MARKERS = (
    "Remote protocol version",
    "Authenticating to ",
    "Authentications that can continue",
    "Next authentication method",
    "we sent a password packet",
    "Server accepts key",
    "Connection closed",
    "kex_exchange_identification",
)


def _split_trace(stderr: str) -> tuple[str, str]:
    """Split ``stderr`` into ``(what OpenSSH prints without -v, the -v trace)``."""
    kept, trace = [], []
    for line in stderr.splitlines(keepends=True):
        (trace if line.startswith(_TRACE_PREFIXES) else kept).append(line)
    return "".join(kept), "".join(trace)


def _auth_diagnosis(trace: str) -> tuple[str, str]:
    """Return ``(authentication steps quoted from trace, what they mean)``.

    Both are empty when the trace holds no authentication step (trace off, or
    a failure before the key exchange).
    """
    steps = [
        line.strip()
        for line in trace.splitlines()
        if any(marker in line for marker in _AUTH_TRACE_MARKERS)
    ][-12:]
    if not steps:
        return "", ""
    # At -v, OpenSSH does not log the password packet itself (that is -vv). The
    # server's answer shows it was sent: a new "can continue" list after the
    # password step means a password went out and was refused.
    lines = trace.splitlines()
    at_password = [
        i for i, line in enumerate(lines) if "Next authentication method: password" in line
    ]
    answered = bool(at_password) and any(
        "Authentications that can continue" in line for line in lines[at_password[0] + 1 :]
    )
    if answered or "we sent a password packet" in trace:
        meaning = (
            "the password reached the server, which refused it. Either it is wrong, "
            "or the server is refusing this account for now: such a lockout can "
            "last hours, can spare another client (FileZilla) and lifts on its own."
        )
    elif "Next authentication method: password" in trace:
        meaning = (
            "OpenSSH reached the password step but sent nothing: sshpass never "
            "answered the prompt. Check that sshpass is the one on PATH."
        )
    elif "Authentications that can continue" in trace:
        meaning = "the server offered no method this client could use."
    else:
        meaning = "the server closed the connection before any password was asked."
    return "\n\t".join(steps), meaning


# Substrings that mark a *connection / authentication* failure in OpenSSH's
# (English, never localized) stderr — as opposed to a per-file error such as
# "No such file". These are used to tell "the server said the file is missing"
# apart from "we never reached the server", so an existence probe never reports
# a dead connection as "file absent". The trailing "(" on the permission-denied
# markers scopes them to the auth phase: a *file* permission error reads
# "Couldn't delete file: Permission denied" (no paren) and must not be
# misclassified as an auth failure, since by then we are already connected.
_CONNECT_ERROR_MARKERS = (
    "Permission denied (",
    "Permission denied, please try again",
    "Host key verification failed",
    "Could not resolve hostname",
    "Name or service not known",
    "Connection refused",
    "Connection timed out",
    "Connection closed",
    "Connection reset",
    "No route to host",
    "Network is unreachable",
    "kex_exchange_identification",
    "Too many authentication failures",
    "no matching host key type",
    "Bad configuration option",
    "Operation timed out",
)

# The subset no retry can cure: a mistyped host name, an untrusted host key, a
# refused login. Retrying them cost a newcomer 24 s per typo (four attempts),
# and retrying a refused login is how a server's lockout gets triggered.
_PERMANENT_ERROR_MARKERS = (
    "Could not resolve hostname",
    "Name or service not known",
    "nodename nor servname provided",
    "Host key verification failed",
    "Permission denied (",
    "Permission denied, please try again",
    "Too many authentication failures",
)


def _is_permanent(err: BaseException) -> bool:
    """Whether ``err`` (or what it wraps) is a failure no retry can cure.

    A probe that swallows its own exception must still let a refused login
    through: the next call would be a second login straight after a refusal,
    the burst that trips a server's lockout.
    """
    return any(marker in str(err) for marker in _PERMANENT_ERROR_MARKERS)


class SFTPError(Exception):
    """A transfer, listing or command the SFTP server failed or refused.

    Every failure this module raises on its own is one of these, so a caller
    (the CLI's JSON envelope among them) tells "the server said no" from a
    bug. A subclass of ``Exception``: an existing ``except Exception`` still
    catches it.
    """


class SFTPConnectionError(SFTPError):
    """The server was never reached, or refused the login.

    A subclass of :class:`SFTPError`, hence of ``Exception``, so every
    existing ``except Exception`` still catches it; a caller who needs to
    tell "unreachable" from "file missing" catches this one.
    """


# Substrings that mark a benign "the path is simply not there" result. Seeing
# one of these lets an existence / directory probe answer ``False`` with
# confidence instead of raising.
_NOT_FOUND_MARKERS = (
    "No such file or directory",
    "not found",
    "Couldn't stat",
    "Can't ls",
    "Not a directory",
)

# Characters that must never reach an ``sftp -b`` batch command or a remote
# ``ssh ... command`` string, because both are built by interpolating a path
# into an ``f'... "{path}" ...'`` template rather than through a proper
# argv-style API. A bare ``"`` breaks out of that quoting; ``\n``/``\r`` break
# out of the batch file's one-command-per-line format entirely, letting a
# crafted path smuggle in an extra sftp command (including ``!command``,
# OpenSSH sftp's local-shell escape) on the next line; ``\x00`` cannot appear
# in a real path at all and only ever signals a truncation attack.
_UNSAFE_PATH_CHARS = ("\n", "\r", "\x00", '"')


def _assert_safe_path(path: str, *, what: str) -> str:
    """Reject a path that could break out of an ``sftp``/``ssh`` command string.

    Parameters
    ----------
    path : str
        A remote or local path about to be interpolated into a quoted
        ``sftp -b`` batch command or a remote ``ssh`` exec string.
    what : str
        Short label for the error message (e.g. ``"remote path"``).

    Returns
    -------
    str
        ``path``, unchanged, once proven safe.

    Raises
    ------
    ValueError
        If `path` contains a newline, carriage return, NUL byte, or double
        quote — see :data:`_UNSAFE_PATH_CHARS`.
    """
    if any(ch in path for ch in _UNSAFE_PATH_CHARS):
        raise ValueError(
            f"Unsafe {what} (contains a newline, NUL byte, or double quote, any "
            f"of which could break out of an sftp/ssh command string): {path!r}"
        )
    return path


# Only these three identify a reachable, addressable target: where to connect
# (host), as whom (login), and which public URL a remote file maps to
# (https, used to hand back shareable links). Everything else — how to
# authenticate and where to write — has a sensible default, so it is resolved
# separately as optional below.
_REQUIRED_KEYS = ["sftp_host", "sftp_login", "sftp_https"]

# Optional credentials, each with a documented fallback:
#   sftp_passwd            empty  -> authenticate with a key / the SSH agent
#   sftp_key               unset  -> the SSH agent + default identities
#                                     (recommended value: your *public* key,
#                                     e.g. ~/.ssh/id_ed25519.pub — the agent /
#                                     token signs, so no private key is named)
#   sftp_destination_path  empty  -> the server root "/"
#   sftp_port              unset  -> 22
#   sftp_known_hosts       unset  -> rely on ~/.ssh/known_hosts alone
_OPTIONAL_KEYS = [
    "sftp_passwd",
    "sftp_key",
    "sftp_destination_path",
    "sftp_port",
    "sftp_known_hosts",
]


def redacted(cred: dict) -> dict:
    """``cred`` fit to print: the SFTP keys alone, the password masked.

    A config file shared with other tools holds their secrets too (tokens,
    OAuth clients), and ``credentials`` returns every key it read. Masking
    ``sftp_passwd`` alone printed all of those in clear, so only the keys this
    helper reads are kept; the others are counted, never named.
    """
    known = _REQUIRED_KEYS + _OPTIONAL_KEYS
    shown = {key: cred[key] for key in known if key in cred}
    if shown.get("sftp_passwd"):
        shown["sftp_passwd"] = "***"
    hidden = len([key for key in cred if key not in known])
    if hidden:
        shown["other_keys_hidden"] = hidden
    return shown


def _required_from_file(config_path: str | None) -> dict | None:
    """Return the parsed config when a file under `config_path` holds the trio.

    Parameters
    ----------
    config_path : str | None
        Path to a JSON/YAML file or a directory containing one.

    Returns
    -------
    dict | None
        The whole parsed file (required and optional keys alike), or ``None``
        when no file there holds every required key, so the environment is
        the source to read.
    """
    if osh.emptystring(config_path):
        return None
    try:
        return osh.get_config(
            _REQUIRED_KEYS, "SFTP", config_path, env_files=[], allow_ambient_env=False
        )
    except RuntimeError:
        return None


def credentials(config_path: str | None = None) -> dict:
    """
    Retrieve SFTP credentials from a configuration file, folder, or environment.

    Only ``sftp_host``, ``sftp_login`` and ``sftp_https`` are mandatory.
    Authentication (``sftp_passwd`` / ``sftp_key``) and the write location
    (``sftp_destination_path``, default ``"/"``) are optional and fall back to
    documented defaults — so a key-based login writing to the server root needs
    just the three required fields.

    Optional keys come only from the source that supplied the required ones.
    A file that holds the three required keys gets nothing from ``.env`` or the
    environment; an ``SFTP_PASSWD`` exported beside it is ignored, with one
    warning that names the variable.

    Parameters
    ----------
    config_path : str
        Path to a JSON/YAML file, a directory containing one, or ``None`` to
        fall back to environment variables / ``.env``.

    Returns
    -------
    dict
        Dictionary with the three required keys always present, plus whichever
        optional keys were supplied. ``sftp_destination_path`` is always set
        (defaulting to ``"/"``).
    """
    # Optional keys come only from the source that supplied the required trio.
    # A key-auth file for host A next to an ``SFTP_PASSWD`` exported for host B
    # would otherwise hand host B's password to ``sshpass`` for host A. The
    # first call reads the file alone (no ``.env``, no process environment),
    # which tells a file source from an environment source without guessing
    # from the shape of the result.
    cred = _required_from_file(config_path)
    if cred is not None:
        ignored = [
            name
            for key in _OPTIONAL_KEYS
            if key not in cred
            for name in (key.upper(), key)
            if name in os.environ
        ]
        if ignored:
            # Names only, never values: this line reaches logs and MCP hosts.
            logger.warning(
                "SFTP credentials come from %s; ignoring environment variable(s) %s, "
                "which belong to another source. Put the key in that file to use it.",
                config_path,
                ", ".join(ignored),
            )
    else:
        # ``osh.get_config`` tries the file again, then ``.env`` / the
        # environment, and raises when no source holds the full trio. It has
        # merged any ``.env`` into ``os.environ`` by the time it returns, so the
        # optional keys below read the same environment as the required ones.
        cred = osh.get_config(_REQUIRED_KEYS, "SFTP", config_path)
        for key in _OPTIONAL_KEYS:
            if key in cred:
                continue
            value = os.environ.get(key.upper(), os.environ.get(key))
            if value is not None:
                cred[key] = value

    # The destination path is optional: an empty or absent value means "write
    # under the server root". Pin it so downstream code can always read it.
    if osh.emptystring(cred.get("sftp_destination_path")):
        cred["sftp_destination_path"] = "/"

    return cred


def _install_hint(tool: str, *, apt: str, dnf: str, pacman: str, brew: str, windows: str) -> str:
    """Render a copy-pasteable install command for `tool`, picked by host OS.

    Parameters
    ----------
    tool : str
        Name of the missing binary, used only in the fallback line.
    apt, dnf, pacman : str
        Package-manager commands offered together on Linux (distro package
        managers cannot be told apart from ``platform.system()`` alone, so
        all three common ones are listed rather than guessed).
    brew : str
        Command offered on macOS (Homebrew).
    windows : str
        Command(s) offered on Windows (typically winget and/or a note about
        WSL, since some tools have no native Windows build).

    Returns
    -------
    str
        A single-line-per-option hint block, tailored to
        the host OS (macOS, Linux, Windows); a generic fallback line if
        the platform is none of those.
    """
    if osh.macos():
        return f"macOS: {brew}"
    if osh.linux():
        return f"Linux: {apt} (Debian/Ubuntu) | {dnf} (Fedora/RHEL) | {pacman} (Arch)"
    if osh.windows():
        return f"Windows: {windows}"
    return f"Install '{tool}' via your platform's package manager."


def _require_sftp_binary() -> None:
    """Fail early, and clearly, when the OpenSSH ``sftp`` client is not installed.

    Raises
    ------
    Exception
        With an actionable, per-OS message if ``sftp`` is not on ``PATH``.
        The command itself is identical everywhere once installed; only
        *how you install it* differs, hence :func:`_install_hint`.
    """
    if osh.which(_SFTP_BIN) is None:
        hint = _install_hint(
            "sftp",
            apt="sudo apt install openssh-client",
            dnf="sudo dnf install openssh-clients",
            pacman="sudo pacman -S openssh",
            brew="preinstalled on modern macOS; if missing, 'brew install openssh'",
            windows="Settings > Apps > Optional features > Add > 'OpenSSH Client' "
            "(or: Add-WindowsCapability -Online -Name OpenSSH.Client~~~~0.0.1.0 in PowerShell as Administrator)",
        )
        raise SFTPError(f"The OpenSSH 'sftp' client was not found on PATH. {hint}")


def _target(cred: dict) -> str:
    """Return the ``login@host`` token that names the SFTP endpoint."""
    return f"{cred['sftp_login']}@{cred['sftp_host']}"


def _password_prefix(cred: dict) -> tuple[list[str], dict[str, str], bool]:
    """Return the ``sshpass`` argv prefix + env for password auth (empty for key auth).

    Parameters
    ----------
    cred : dict
        Resolved credentials dict.

    Returns
    -------
    (prefix, env, use_password)
        ``prefix`` is ``["sshpass", "-e"]`` when a password is configured, else
        ``[]``. ``env`` carries ``SSHPASS`` (so the secret never appears in the
        argv / ``ps``). ``use_password`` reports which mode was chosen.

    Raises
    ------
    Exception
        If a password is configured but ``sshpass`` is not installed.
    """
    password = cred.get("sftp_passwd")
    if osh.emptystring(password):
        return [], {}, False
    # OpenSSH deliberately refuses to read a password from the CLI, so password
    # auth needs the ``sshpass`` shim. We feed the secret through the
    # environment (``sshpass -e`` reads ``$SSHPASS``) so it is never visible in
    # the argv.
    if osh.which("sshpass") is None:
        hint = _install_hint(
            "sshpass",
            apt="sudo apt install sshpass",
            dnf="sudo dnf install sshpass",
            pacman="sudo pacman -S sshpass",
            brew="'brew install hudochenkov/sshpass/sshpass' (sshpass is not in "
            "Homebrew core; that third-party tap builds it from source)",
            windows="no native sshpass build exists — use WSL (same as the Linux "
            "commands above) or switch to SSH-key auth (see below)",
        )
        raise SFTPError(
            "sftp_passwd is set but the 'sshpass' helper is not installed.\n"
            f"  {hint}\n"
            "  (recommended, works on every OS with no extra install): switch to "
            "SSH-key auth by setting sftp_key or loading your key into the SSH "
            "agent, and leaving sftp_passwd empty."
        )
    return ["sshpass", "-e"], {"SSHPASS": str(password)}, True


def _control_path(cred: dict) -> str:
    """Deterministic ControlMaster socket path for `cred`'s target.

    Parameters
    ----------
    cred : dict
        Resolved credentials dict.

    Returns
    -------
    str
        A path under the system temp directory (never ``~/.ssh/``: AF_UNIX
        socket paths are capped at ~104 bytes on macOS/BSD, and a temp-dir
        path stays comfortably short regardless of how long ``$HOME`` is).
        Keyed on host + login + port so distinct targets never collide on
        one socket, and stable across calls so repeated invocations against
        the same target in one run (or a short window after) attach to the
        same master connection instead of starting a new one.
    """
    key = f"{cred['sftp_login']}@{cred['sftp_host']}:{cred.get('sftp_port') or 22}"
    digest = osh.hash_string(key, size=16, algorithm="sha256")
    return str(Path(tempfile.gettempdir()) / f"sftp-helper-cm-{digest}.sock")


def _ssh_options(cred: dict, *, batch_mode: str) -> list[str]:
    """Build the shared OpenSSH option tokens (port, identity, host-key policy).

    Parameters
    ----------
    cred : dict
        Resolved credentials dict.
    batch_mode : str
        ``"yes"`` for key/agent auth (no interactive prompt), ``"no"`` when a
        password prompt must stay open for ``sshpass`` to answer.

    Returns
    -------
    list[str]
        Option tokens shared by ``sftp`` and ``scp`` (both accept them verbatim).
    """
    # Port (uppercase -P for sftp/scp; lowercase -p means "preserve times").
    opts = ["-P", str(int(cred.get("sftp_port") or 22))]

    # Identity file. Passed verbatim so OpenSSH's native handling applies. The
    # recommended value is the *public* key (``~/.ssh/id_ed25519.pub``): OpenSSH
    # then delegates the signature to the agent / a hardware token, so no
    # private-key material is ever named in the config. A private-key path is
    # equally accepted (read directly, for setups with no agent). Absent ->
    # OpenSSH falls back to the agent and the default ~/.ssh identities.
    key = cred.get("sftp_key")
    if not osh.emptystring(key):
        opts += ["-i", os.path.expanduser(str(key))]

    # BatchMode avoids any interactive hang; strict host-key checking is the
    # non-negotiable security posture inherited from the paramiko era.
    #
    # ConnectTimeout bounds reaching a dead host. It does NOT bound a session
    # that connects fine and then stalls -- see _SERVER_ALIVE_INTERVAL, which
    # covers that half. Both are needed: the first for a host that never
    # answers, the second for one that stops answering.
    opts += [
        "-o",
        f"BatchMode={batch_mode}",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "ConnectTimeout=30",
    ]
    # Password auth (BatchMode=no): OpenSSH prompts three times by default and
    # sshpass answers each prompt, so one refused call cost three failed logins
    # and sped up a fail2ban lockout. One prompt, one attempt.
    if batch_mode == "no":
        opts += ["-o", "NumberOfPasswordPrompts=1"]
    if _SERVER_ALIVE_INTERVAL != "0":
        opts += [
            "-o",
            f"ServerAliveInterval={_SERVER_ALIVE_INTERVAL}",
            "-o",
            f"ServerAliveCountMax={_SERVER_ALIVE_COUNT_MAX}",
        ]
    if _COMPRESSION:
        opts += ["-o", "Compression=yes"]  # see _COMPRESSION for when it pays
    if _SSH_TRACE:
        opts += ["-v"]  # see _SSH_TRACE: the trace never reaches the callers' stderr

    # An extra known_hosts file is *added* to the defaults (kept explicit so we
    # do not accidentally drop the system store while trusting the extra one).
    extra = cred.get("sftp_known_hosts")
    if not osh.emptystring(extra):
        stores = f"~/.ssh/known_hosts ~/.ssh/known_hosts2 {os.path.expanduser(str(extra))}"
        opts += ["-o", f"UserKnownHostsFile={stores}"]

    # Connection multiplexing: every _run_sftp call otherwise pays a full new
    # SSH handshake (TCP + key exchange + auth), which dominates the cost of
    # bulk operations — a directory walk or a many-file upload issues one
    # `sftp -b` invocation *per command*, not per file, so with N directories
    # or N files that is N handshakes. `ControlMaster=auto` makes the first
    # invocation in a run become a background master connection; every
    # subsequent invocation (any function, any call) attaches to it over the
    # local control socket instead of re-handshaking — transparent, and safe
    # to enable unconditionally since it is a pure client-side optimization
    # with no server-side requirement (works against any SSH server,
    # including SFTP-only/chrooted accounts). `ControlPersist` keeps the
    # master alive for a while after the last client detaches, so a script
    # issuing many calls in quick succession (a bulk upload, a recursive
    # stat walk) reuses one connection throughout; it then closes itself
    # (no daemon left running indefinitely).
    opts += [
        "-o",
        "ControlMaster=auto",
        "-o",
        f"ControlPath={_control_path(cred)}",
        "-o",
        f"ControlPersist={_CONTROL_PERSIST}",
    ]

    return opts


def _sftp_argv(cred: dict) -> tuple[list[str], dict[str, str]]:
    """Build the ``sftp`` argv prefix (up to ``-b <batchfile>`` and the target)."""
    prefix, env, use_password = _password_prefix(cred)
    batch_mode = "no" if use_password else "yes"
    argv = [*prefix, _SFTP_BIN, *_ssh_options(cred, batch_mode=batch_mode)]
    return argv, env


def _ssh_exec_argv(cred: dict, remote_command: str) -> tuple[list[str], dict[str, str]]:
    """Build a plain ``ssh host remote_command`` argv (not the ``sftp`` subsystem).

    Shares identity, host-key policy, known_hosts and ControlMaster options
    with :func:`_ssh_options`, but cannot reuse it verbatim: ``sftp``/``scp``
    take the port as ``-P`` (uppercase), while ``ssh`` itself takes ``-p``
    (lowercase) — the one flag that differs between the two tools.

    Parameters
    ----------
    cred : dict
        Resolved credentials dict.
    remote_command : str
        The command to run on the remote host's default shell.

    Returns
    -------
    (argv, env)
        Ready for :func:`_system`. ``env`` carries ``SSHPASS`` when password
        auth is configured, same as :func:`_sftp_argv`.
    """
    prefix, env, use_password = _password_prefix(cred)
    batch_mode = "no" if use_password else "yes"
    # _ssh_options()'s first two tokens are always ["-P", port] (the
    # sftp/scp spelling) — swap that one token's flag, keep everything after
    # it (identity, host-key policy, known_hosts, ControlMaster) untouched.
    shared = _ssh_options(cred, batch_mode=batch_mode)
    shared[0] = "-p"
    argv = [*prefix, "ssh", *shared, _target(cred), remote_command]
    return argv, env


#: Sentinel echoed by :func:`_probe_exec` — long and specific enough that a
#: forced-command / restricted-shell server's own error banner could never
#: coincidentally match it.
_EXEC_PROBE_MARKER = "sftp-helper-exec-probe-ok"


def _probe_exec(cred: dict) -> bool:
    """Return whether the server accepts an arbitrary shell command over SSH.

    Many SFTP-only hosting accounts (``ForceCommand internal-sftp`` or a
    restricted shell) accept SFTP connections but reject/ignore any other
    command — silently, without a clean error: the connection itself still
    succeeds, only the requested command never actually runs. Checking the
    *literal echoed output*, not just the exit code, is what makes this
    detection reliable — a rejected command commonly still exits 0.

    Parameters
    ----------
    cred : dict
        Resolved credentials dict.

    Returns
    -------
    bool
        ``True`` only if the server ran the probe command and returned
        exactly the expected marker.
    """
    argv, env = _ssh_exec_argv(cred, f"echo {_EXEC_PROBE_MARKER}")
    try:
        code, out, _err = _remote(cred, argv, env)
    except Exception:  # noqa: BLE001 — any failure to even ask means "assume no exec"
        return False
    return code == 0 and _EXEC_PROBE_MARKER in out


def _run_ssh_exec(cred: dict, command: str) -> dict:
    """Run one command over plain SSH exec and capture the result.

    The exec-channel counterpart to :func:`_run_sftp`: same return shape,
    but drives ``ssh host command`` instead of the ``sftp`` subsystem. Only
    meaningful when :func:`_probe_exec` has confirmed the server accepts
    exec at all.

    Returns
    -------
    dict
        ``{"code": <exit status>, "out": <stdout>, "err": <stderr>}``.
    """
    argv, env = _ssh_exec_argv(cred, command)
    code, out, err = _remote(cred, argv, env)
    return {"code": code, "out": out, "err": err}


def _system(argv: list[str], env: dict[str, str]) -> tuple[int, str, str]:
    """Run ``argv`` (no shell) and return ``(returncode, stdout, stderr)``.

    The **exit code** is the authoritative success signal: a modern OpenSSH
    client prints benign notices to stderr (e.g. the post-quantum key-exchange
    warning) on a fully successful transfer, so "stderr is non-empty" cannot
    mean "it failed". ``os_helper.system`` runs the process with
    ``encoding="utf-8"``: without it, os-helper reads a Windows line that is
    not valid UTF-8 in the ANSI code page, so one escaped byte from OpenSSH
    would garble the UTF-8 file name on that line of an ``ls`` listing; the
    explicit encoding turns that byte alone into U+FFFD. The child reads an
    empty stdin (``sftp -b`` takes its commands from a file). ``env`` is
    merged onto the current environment (used only to pass ``SSHPASS`` for
    password auth, keeping the secret out of the argv).
    """
    logger.info("Executing: " + " ".join(shlex.quote(token) for token in argv))
    # encoding="utf-8": OpenSSH escapes part of a multibyte character in its
    # messages (macOS client, `字` came back as b"\xe5\\255\\227"), which
    # is not valid UTF-8. A strict decode raised UnicodeDecodeError and the
    # transfer of any such file failed before its exit code was even read.
    # Replacement touches only bytes that are not UTF-8: a name printed in
    # UTF-8 or in octal escapes (see _unescape_ls_name) comes through intact.
    # log=False: the line above already names the command once.
    result = osh.system(
        argv,
        check_exitcode=False,
        env={**os.environ, **env},
        log=False,
        encoding="utf-8",
    )
    # Universal newlines, as text mode read them before: "\r\n" and a lone
    # "\r" both become "\n" on every platform (a Windows server's exec output).
    out, stderr = (_universal_newlines(result[key]) for key in ("out", "err"))
    # The -v trace goes aside, read only to explain a failed login (_SSH_TRACE).
    err, _last_call.trace = _split_trace(stderr)
    return result["code"], out, err


def _universal_newlines(text: str) -> str:
    """Turn every ``\\r\\n`` and lone ``\\r`` into ``\\n``, as text mode reads."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


# ---------------------------------------------------------------------------
# Pacing — one connection reused, jittered gaps, backoff on refusal.
# ---------------------------------------------------------------------------
#
# Why this exists. Every `sftp -b` / `ssh` call used to leave the server
# whenever the caller asked, so a loop of small calls (an existence check per
# file, a delete per file, the upload progress probe) became a burst of fresh
# logins. Hosts throttle that without saying so: on 2026-11-15 a shared host
# (Gandi Simple Hosting, which publishes no SFTP limit at all) began answering
# "Permission denied" to a correct password after a few calls in a row. A
# throttled login looks exactly like a wrong password, so the caller is told
# the credentials are bad.
#
# Three rules, applied here once so no caller has to remember them:
#
# 1. One connection, reused. ControlMaster (see _ssh_options) already does
#    this for key auth. For password auth it silently did nothing: the master
#    is a child of `sshpass`, and dies with it at the end of every call (a
#    known sshpass interaction, no upstream fix). _ensure_master opens the
#    master on its own, detached with `ssh -f -N`, so it survives and every
#    later call attaches to it without logging in again.
# 2. A random pause before every contact, measured from the previous one:
#    longer when a fresh login is needed, shorter on a live master. Random,
#    never fixed: fixed intervals line up across processes and look like a
#    bot to rate limiters (AWS Architecture Blog, "Exponential Backoff and
#    Jitter").
# 3. On a refusal after earlier success, wait with exponential backoff and
#    full jitter, at least a minute, a few times, then give up. A refusal on
#    the very first login is most likely a wrong password: retrying it only
#    feeds fail2ban, so it is reported at once.
#
# Tunable without code: SFTP_HELPER_PACE_CONNECT and SFTP_HELPER_PACE_REUSE as
# "min,max" seconds ("0,0" disables), SFTP_HELPER_REFUSAL_RETRIES.


def _env_range(name: str, default: tuple[float, float]) -> tuple[float, float]:
    """Read a ``"min,max"`` seconds range from the environment."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        low, high = (float(x) for x in raw.split(","))
    except ValueError:
        logger.warning(f"{name}={raw!r} is not 'min,max' seconds; using {default}")
        return default
    return (max(0.0, min(low, high)), max(0.0, low, high))


_PACE_CONNECT = _env_range("SFTP_HELPER_PACE_CONNECT", (1.5, 4.0))
_PACE_REUSE = _env_range("SFTP_HELPER_PACE_REUSE", (0.3, 1.5))
_DEFAULT_REFUSAL_RETRIES = 3


def _env_retries(name: str, default: int) -> int:
    """Read a retry count from the environment: empty or absent keeps ``default``.

    ``0`` is a real value, meaning no retry at all: an ``int(raw or default)``
    turned it back into the default, so the retries after a refusal could
    never be switched off (Gandi's rule after a refusal is to wait an hour,
    which no retry inside one call respects). A value that is not a
    non-negative integer keeps the default, with a warning.
    """
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        value = -1
    if value < 0:
        logger.warning(f"{name}={raw!r} is not a non-negative integer; using {default}")
        return default
    return value


_REFUSAL_RETRIES = _env_retries("SFTP_HELPER_REFUSAL_RETRIES", _DEFAULT_REFUSAL_RETRIES)
_REFUSAL_MIN_WAIT = 60.0
_BACKOFF_CAP = 300.0

# Server answers that, after a login already worked, mean "slow down" rather
# than "wrong credentials".
_THROTTLE_MARKERS = (
    "Permission denied (",
    "Permission denied, please try again",
    "Too many authentication failures",
    "kex_exchange_identification",
    "Connection reset",
    "Connection closed by",
)

_pace_lock = threading.Lock()
_last_contact: dict[str, float] = {}
# Duration of this thread's last call to the server, pacing excluded. Per
# thread: a progress bar's probe polls the server from the main thread while
# the transfer it measures runs on a worker.
_last_call = threading.local()
_authenticated: set[str] = set()
# When opening a detached master last failed, per target: one refused login
# costs several password tries in the host's eyes, so never retry it per call.
_master_failed_at: dict[str, float] = {}
_MASTER_RETRY_AFTER = 600.0
_rng = secrets.SystemRandom()


def _backoff_delay(attempt: int, *, base: float = 2.0, floor: float = 0.0) -> float:
    """Full-jitter exponential backoff: uniform(0, min(cap, base * 2**attempt)), at least ``floor``."""
    return max(floor, _rng.uniform(0.0, min(_BACKOFF_CAP, base * 2**attempt)))


def _master_alive(cred: dict) -> bool:
    """Whether a ControlMaster socket for ``cred`` is up (local check, no server contact)."""
    path = _control_path(cred)
    if not os.path.exists(path):
        return False
    # log=False: a probe run before many calls would fill the log otherwise.
    check = ["ssh", "-O", "check", "-o", f"ControlPath={path}", _target(cred)]
    return osh.system(check, check_exitcode=False, log=False)["code"] == 0


def _ensure_master(cred: dict) -> None:
    """Open a detached ControlMaster for password auth, so it outlives ``sshpass``.

    Key auth needs nothing: ``ControlMaster=auto`` already leaves a master
    behind. A failure here is not fatal; the call that follows simply logs in
    on its own, and reports any real error itself.

    Opened only once a plain call has logged in with these credentials, and
    not again for ten minutes after a failure. Measured against Gandi on
    2026-11-15: a master opened before any call was refused twice, while the
    same password worked for the ``sftp`` call a second later, and a master
    opened after that first success held for every later call.
    """
    prefix, env, use_password = _password_prefix(cred)
    key = _control_path(cred)
    if not use_password or key not in _authenticated:
        return
    failed = _master_failed_at.get(key)
    if failed is not None and time.monotonic() - failed < _MASTER_RETRY_AFTER:
        return
    if _master_alive(cred):
        return
    opts = _ssh_options(cred, batch_mode="no")
    opts[0] = "-p"  # ssh spells the port flag lowercase (see _ssh_exec_argv)
    opts = [o.replace("ControlMaster=auto", "ControlMaster=yes") for o in opts]
    # No -v here: in debug mode `ssh -f` keeps its stderr when it detaches, so
    # the master held the pipe _system reads to the end and the call waited
    # ControlPersist (ten minutes) for it to die. A refused master needs no
    # trace: the next plain call logs in with one and explains the refusal.
    opts = [o for o in opts if o != "-v"]
    _wait_turn(cred, reuse=False)
    try:
        code, _out, err = _system([*prefix, "ssh", *opts, "-f", "-N", _target(cred)], env)
    finally:
        _last_contact[_control_path(cred)] = time.monotonic()
    if code == 0:
        _master_failed_at.pop(key, None)
    else:
        _master_failed_at[key] = time.monotonic()
        logger.warning(
            f"sftp: could not open a shared connection, each call will log in: {err.strip()[-200:]}"
        )


def _wait_turn(cred: dict, *, reuse: bool) -> None:
    """Sleep until a random gap has passed since the last contact with ``cred``'s host."""
    low, high = _PACE_REUSE if reuse else _PACE_CONNECT
    if high <= 0:
        return
    last = _last_contact.get(_control_path(cred))
    if last is None:
        return
    remaining = last + _rng.uniform(low, high) - time.monotonic()
    if remaining > 0:
        time.sleep(remaining)


def _remote(cred: dict, argv: list[str], env: dict[str, str]) -> tuple[int, str, str]:
    """Run one ``ssh``/``sftp`` invocation under the pacing rules above.

    Every contact with the server goes through here: :func:`_run_sftp`,
    :func:`_run_ssh_exec` and :func:`_probe_exec`. The lock covers the
    decision to wait, not the transfer: the upload progress probe can still
    poll a live master while a long ``reput`` runs, but two callers never
    start a contact inside the same gap.
    """
    key = _control_path(cred)
    attempt = 0
    while True:
        with _pace_lock:
            _ensure_master(cred)
            _wait_turn(cred, reuse=_master_alive(cred))
            _last_contact[key] = time.monotonic()
        started = time.monotonic()
        try:
            code, out, err = _system(argv, env)
        finally:
            _last_contact[key] = time.monotonic()
            # The call alone, pacing pause excluded: the throughput meter
            # divides by it (see _run_sftp's "seconds").
            _last_call.seconds = _last_contact[key] - started
        throttled = code != 0 and any(m in err for m in _THROTTLE_MARKERS)
        if not throttled:
            if code == 0 or not any(m in err for m in _CONNECT_ERROR_MARKERS):
                _authenticated.add(key)
            return code, out, err
        if key not in _authenticated or attempt >= _REFUSAL_RETRIES:
            return code, out, err
        delay = _backoff_delay(attempt, base=30.0, floor=_REFUSAL_MIN_WAIT)
        logger.warning(
            f"sftp: {_target(cred)} refused a login that worked before (throttling); "
            f"waiting {delay:.0f} s before retry {attempt + 1}/{_REFUSAL_RETRIES}"
        )
        time.sleep(delay)
        attempt += 1


def _run_sftp(cred: dict, commands: list[str], *, extra_env: dict[str, str] | None = None) -> dict:
    """Run a list of ``sftp`` batch commands against ``cred`` and capture the result.

    Parameters
    ----------
    cred : dict
        Resolved credentials dict.
    commands : list[str]
        Interactive ``sftp`` commands (``put``, ``get``, ``rm``, ``mkdir``,
        ``ls``, ``cd`` ...). Prefix a command with ``-`` to ignore its own
        failure (used for idempotent ``-mkdir``).
    extra_env : dict of str to str, optional
        Extra environment variables merged onto the subprocess env (on top
        of whatever :func:`_sftp_argv` already set, e.g. ``SSHPASS``).
        Used by the ``ls -l`` parsers to force ``LC_ALL=C`` so month names
        in the output are deterministic English abbreviations regardless of
        the caller's locale.

    Returns
    -------
    dict
        ``{"code": <exit status>, "out": <stdout>, "err": <stderr>}``. Callers
        decide success from ``code`` (0 = success, warnings on ``err`` and all),
        and only consult ``err`` to *classify* a non-zero exit.
    """
    _require_sftp_binary()
    argv, env = _sftp_argv(cred)
    if extra_env:
        env = {**env, **extra_env}

    # ``sftp -b`` reads its command list from a file (not stdin), which keeps us
    # fully non-interactive. A trailing newline ensures the last command runs.
    with osh.temporary_filename(suffix=".batch", prefix="sftp-helper") as batch_path:
        # `encoding="utf-8"` explicitly: these commands carry remote and local
        # PATHS, which routinely hold accents. A bare `open` asks the locale,
        # so under `LC_ALL=C` — a container, a cron job, a CI image — the
        # encoding is ASCII and transferring `résumé.pdf` dies with
        # UnicodeEncodeError before `sftp` is even invoked, naming the codec
        # rather than the file. Verified: the same write succeeds on a UTF-8
        # host and raises under `LC_ALL=C`.
        # The file is created owner-only and removed on exit: it may hold a
        # remote path but never a secret; still, nothing is left behind.
        with open(batch_path, "w", encoding="utf-8") as fout:
            fout.write("\n".join(commands) + "\n")
        argv += ["-b", batch_path, _target(cred)]
        _last_call.seconds = 0.0
        code, out, err = _remote(cred, argv, env)
        return {"code": code, "out": out, "err": err, "seconds": _last_call.seconds}


def _publish(
    cred: dict, temp_remote: str, remote_path: str, *, extra_env: dict[str, str] | None = None
) -> dict:
    """Rename a verified temp file onto ``remote_path``, then ``ls`` it: one call, two at worst.

    OpenSSH's ``rename`` uses the server's ``posix-rename@openssh.com``
    extension when it is offered (any OpenSSH server since 4.9, Gandi's
    8.4p1 among them), which replaces an existing file atomically: a reader
    sees the old file or the new one, never no file. Removing the old file
    first, as this module did until 2026-12-29, left ``remote_path`` absent
    between the two commands, which on a web host means a 404, or a site
    served without its ``.htaccess``.

    A server without the extension refuses to rename onto an existing file.
    Only then is the old file removed and the rename sent again.

    Returns
    -------
    dict
        The :func:`_run_sftp` result of the last call; its ``out`` holds the
        ``ls -la`` of ``remote_path`` when ``code`` is 0.
    """
    rename = [f'rename "{temp_remote}" "{remote_path}"', f'ls -la "{remote_path}"']
    pub = _run_sftp(cred, rename, extra_env=extra_env)
    if pub["code"] == 0:
        return pub
    _raise_if_connect_error(pub["err"], cred, "upload publish")
    logger.warning(f"atomic rename onto {remote_path} refused; removing it first")
    return _run_sftp(cred, [f'-rm "{remote_path}"', *rename], extra_env=extra_env)


def _raise_if_connect_error(err: str, cred: dict, context: str) -> None:
    """Raise a descriptive error if ``err`` looks like a connection/auth failure.

    Parameters
    ----------
    err : str
        Captured stderr from an ``sftp`` invocation.
    cred : dict
        Credentials dict (only used to name the target in the message).
    context : str
        Short label for what was being attempted (e.g. ``"existence check"``).

    Raises
    ------
    Exception
        If ``err`` contains any connection/authentication marker.
    """
    if any(marker in err for marker in _CONNECT_ERROR_MARKERS):
        target = f"sftp://{_target(cred)}"
        hint = ""
        if "host key" in err.lower() and (
            "not known" in err.lower()
            or "is known" in err.lower()
            or "verification failed" in err.lower()
        ):
            # Host-key checking is always on, so a first connection to a new
            # server stops here; say how to get past it without disabling it.
            host, port = cred["sftp_host"], cred.get("sftp_port") or 22
            hint = (
                "\nHint: the server's host key is not trusted yet. Fetch it with\n"
                f"\tssh-keyscan -p {port} {host} > known_hosts.{host}\n"
                f"\tssh-keygen -lf known_hosts.{host}   (add -E md5 for an MD5 fingerprint)\n"
                "compare the fingerprint with the one your host publishes, then point\n"
                "sftp_known_hosts (or SFTP_KNOWN_HOSTS) at that file."
            )
        elif "Permission denied" in err:
            steps, meaning = _auth_diagnosis(getattr(_last_call, "trace", ""))
            if steps:
                hint = f"\nAuthentication, as OpenSSH saw it:\n\t{steps}\nHint: {meaning}"
            else:
                hint = (
                    "\nHint: if the password is right, the server is probably throttling "
                    "logins after too many in a row. Wait several minutes before trying "
                    "again. Batch the work into fewer calls."
                )
        raise SFTPConnectionError(
            f"{context} failed to reach {target}.\nError:\n\t{err.strip()}{hint}"
        )


# ---------------------------------------------------------------------------
# Transfers — resumable, retried, atomic, verified (with an optional live
# progress bar), mirroring os_helper.download_file's design.
# ---------------------------------------------------------------------------
#
# Every transfer goes through ``reput``/``reget`` — OpenSSH's own resume
# commands (equivalent to ``put -a`` / ``get -a``): they continue from
# whatever bytes already exist at the destination instead of restarting, so a
# retry (within one call, or across separate calls days apart) picks up where
# the last attempt left off. Uploads land in a deterministic temp remote path
# and are only published (renamed) onto the real destination once verified —
# a caller only ever sees ``remote_path`` absent or complete, never truncated.
# Downloads use the exact same ``<file>.part`` sidecar + ``os.replace`` pattern
# ``download_file`` already uses locally.
#
# ``sftp -b`` batch mode is authoritative for correctness (reliable exit code
# + captured errors) but shows no live meter. On an interactive terminal, the
# blocking batch call runs on a worker thread while the main thread polls a
# cheap progress probe (local ``.part`` size for downloads; a remote ``ls -l``
# for uploads) and drives an ``os_helper.progress_bar`` — real byte counts,
# not scraped text. Off a TTY (CI, pipes) it runs with no thread and no bar,
# exactly like ``download_file`` auto-suppresses its own.


def _stderr_is_tty() -> bool:
    """Whether stderr is an interactive terminal — a seam kept for testability."""
    try:
        return bool(sys.stderr.isatty())
    except Exception:  # noqa: BLE001
        return False


def _run_sftp_with_progress(
    cred: dict,
    commands: list[str],
    *,
    total: int | None,
    probe,
    desc: str,
    progress: bool = True,
) -> dict:
    """Run :func:`_run_sftp` on a worker thread, driving a bar from ``probe()`` polls.

    Parameters
    ----------
    cred : dict
        Resolved credentials dict.
    commands : list[str]
        Passed straight through to :func:`_run_sftp`.
    total : int or None
        Known total bytes for the bar (``None`` leaves it open-ended).
    probe : Callable[[], int | None]
        Zero-arg callable returning the current known byte count. Must be
        cheap and safe to call repeatedly (roughly once a second); an
        exception or a ``None`` return just skips that update — a missed tick
        is harmless, the caller's own exit-code/size check is what actually
        decides success.
    desc : str
        Progress-bar label (the file name).
    progress : bool, optional
        Show a bar on an interactive terminal (default ``True``, matching
        ``os_helper.download_file``'s own ``progress`` flag). ``False``
        forces the inline no-thread path unconditionally — useful for a
        caller driving many transfers in a loop (e.g. :func:`upload_many`'s
        per-file fallback) that wants one bar's worth of noise, not N.

    Returns
    -------
    dict
        Exactly :func:`_run_sftp`'s ``{"code", "out", "err"}``.
    """
    if not progress or not _stderr_is_tty():
        # No bar off a TTY (or when explicitly disabled): run inline, no
        # thread, no polling overhead — matches ``os_helper.progress_bar``'s
        # own auto-suppress convention.
        return _run_sftp(cred, commands)

    result: dict = {}
    # A Python thread's default excepthook only prints an unhandled
    # exception to stderr and lets the thread die silently — the main
    # thread below would otherwise see `result` still empty (`{}`) and
    # crash later with a confusing ``KeyError: 'code'`` instead of the
    # real cause (e.g. the batch tempfile could not be created, disk
    # full). Capture it here and re-raise it on the main thread once the
    # bar is torn down, so this threaded path fails exactly like the
    # inline ``_run_sftp`` call above does.
    worker_error: list[BaseException] = []

    def worker() -> None:
        try:
            result.update(_run_sftp(cred, commands))
        except BaseException as exc:  # noqa: BLE001 — re-raised on the main thread below
            worker_error.append(exc)

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()

    bar = osh.progress_bar(total=total, desc=desc)
    last = 0
    while thread.is_alive():
        thread.join(timeout=1.0)
        try:
            cur = probe()
        except Exception:  # noqa: BLE001 — a missed progress tick is harmless
            cur = None
        if cur is not None and cur > last:
            bar.update(cur - last)
            last = cur
    try:
        cur = probe()
    except Exception:  # noqa: BLE001
        cur = None
    if cur is not None and cur > last:
        bar.update(cur - last)
    bar.close()
    if worker_error:
        raise worker_error[0]
    return result


#: A lowercase or uppercase hex SHA-256 digest, as ``sha256sum`` and ``shasum`` print it.
_SHA256_HEX = re.compile(r"^[0-9a-fA-F]{64}$")


def _remote_sha256(cred: dict, remote_path: str) -> str | None:
    """SHA-256 of a remote file, computed on the server; ``None`` when it cannot be.

    GNU coreutils and BusyBox ship ``sha256sum``; macOS and the BSDs ship
    ``shasum -a 256`` instead. Both print ``<digest>  <name>``. Only call
    this once :func:`_probe_exec` said the server runs commands.

    Parameters
    ----------
    cred : dict
        Resolved credentials dict.
    remote_path : str
        Absolute remote path, already validated.

    Returns
    -------
    str or None
        The lowercase hex digest, ``None`` when neither tool answered with one.
    """
    quoted = shlex.quote(remote_path)
    # One exec, two tools: the second runs only when the first is missing.
    res = _run_ssh_exec(cred, f"{{ sha256sum {quoted} || shasum -a 256 {quoted}; }} 2>/dev/null")
    first = (res["out"].split() or [""])[0]
    return first.lower() if _SHA256_HEX.match(first) else None


def _check_remote_sha256(cred: dict, temp_remote: str, remote_path: str, expected: str) -> None:
    """Compare the uploaded temp file with ``expected`` before it is published.

    Parameters
    ----------
    cred : dict
        Resolved credentials dict.
    temp_remote : str
        The temp file the transfer wrote.
    remote_path : str
        Its final name, for the messages.
    expected : str
        Lowercase hex SHA-256 of the local file.

    Raises
    ------
    ValueError
        When the server's digest differs; the temp file is removed first, so
        the next call sends the file again from zero.
    """
    # Without a shell (ForceCommand internal-sftp, a chroot) the server
    # cannot hash anything: the size check already done is all there is.
    actual = _remote_sha256(cred, temp_remote) if _probe_exec(cred) else None
    if actual is None:
        logger.warning(
            f"{remote_path}: the server runs no sha256sum or shasum; checked by size only"
        )
        return
    if actual != expected:
        _run_sftp(cred, [f'-rm "{temp_remote}"'])
        raise ValueError(
            f"sha256 mismatch for {remote_path} on the server: expected {expected}, got {actual}"
        )


def _upload_resumable(
    cred: dict,
    local_path: str,
    remote_path: str,
    *,
    desc: str,
    retries: int,
    resume: bool = True,
    progress: bool = True,
    sha256: str | None = None,
) -> None:
    """Upload ``local_path`` -> ``remote_path``: resumable, retried, atomic, size-verified.

    Transfers into a deterministic temp remote path (``remote_path +
    _UPLOAD_TMP_SUFFIX``) so a retry — within this call, or a later call to
    :func:`upload` for the same destination — continues instead of
    restarting. Each attempt is verified by comparing the temp file's remote
    size to the local file's size; only a size-verified transfer is
    published onto ``remote_path`` by :func:`_publish`: an atomic rename over
    any existing file, with remove-then-rename only on a server that refuses
    it. A file only ever appears at ``remote_path`` complete — never
    truncated.

    OpenSSH's ``reput`` (``put -a``) only actually *resumes*: empirically (not
    just per ``man sftp``) it errors both when the remote temp file is wholly
    absent ("stat remote: No such file or directory") and when it is already
    the same size or larger ("destination file same size or larger") — it is
    not the drop-in "upload or continue" primitive its description suggests.
    Each attempt therefore stats the temp file first and picks the right
    command: plain ``put`` when absent (or when a stale, oversized leftover
    is removed first), ``reput`` only when a genuine smaller partial exists,
    and no transfer at all when it is already complete.

    Without ``sha256``, like ``os_helper.download_file`` without a pin, this
    verifies *completeness* (size) but not byte-for-byte content — a
    corruption that preserves length would slip through. With ``sha256``,
    the server hashes the temp file (``sha256sum`` or ``shasum -a 256``)
    before it is published. That needs a remote exec channel, which many
    SFTP-only accounts (chrooted, ``ForceCommand internal-sftp``) do not
    expose: there, a warning says the check fell back to the size.

    Parameters
    ----------
    resume : bool, optional
        Continue a partial temp remote file (default ``True``, mirroring
        ``os_helper.download_file``'s own ``resume`` flag). ``False``
        discards any existing temp remote file up front and uploads from
        scratch — for a caller that knows a prior partial is unusable
        (e.g. the local source changed) rather than merely interrupted.
    progress : bool, optional
        Show a bar on an interactive terminal (default ``True``). Forwarded
        to :func:`_run_sftp_with_progress`.
    sha256 : str, optional
        Lowercase hex SHA-256 of ``local_path``, checked on the server
        before the publish when the server runs commands.

    Raises
    ------
    ValueError
        If the server's SHA-256 of the transfer differs from ``sha256``.
    Exception
        If every attempt fails, or the atomic publish fails. On total
        failure the temp remote file is left in place so a later call
        resumes rather than starts over.
    """
    # ``remote_path`` arrives already validated (every caller resolves it via
    # strip_sftp_path -> normalize_path first); ``local_path`` does not go
    # through that funnel, and is what gets embedded in the ``put``/``reput``
    # batch command below, so it needs the same guard here.
    _assert_safe_path(local_path, what="local path")
    temp_remote = f"{remote_path}{_UPLOAD_TMP_SUFFIX}"
    local_size = os.path.getsize(local_path)

    if not resume:
        # Best-effort: a stale/absent temp file either way just means the
        # next attempt starts with a plain ``put`` (see ``before is None``
        # below) — no need to check the result.
        _run_sftp(cred, [f'-rm "{temp_remote}"'])

    def probe() -> int | None:
        st = remote_stat(temp_remote, cred)
        return st["size"] if st else 0

    last_err = ""
    for attempt in range(retries + 1):
        try:
            before = remote_stat(temp_remote, cred)
        except Exception as err:  # noqa: BLE001 — an inconclusive stat just means "assume absent"
            if _is_permanent(err):
                raise
            before = None
        if before is None:
            command = f'put -p "{local_path}" "{temp_remote}"'
        elif before["size"] == local_size:
            break  # a prior attempt already finished this transfer
        elif before["size"] > local_size:
            # Stale/corrupt leftover larger than the current source: reput
            # would refuse it too ("same size or larger") — start clean.
            _run_sftp(cred, [f'-rm "{temp_remote}"'])
            command = f'put -p "{local_path}" "{temp_remote}"'
        else:
            command = f'reput -p "{local_path}" "{temp_remote}"'

        res = _run_sftp_with_progress(
            cred, [command], total=local_size, probe=probe, desc=desc, progress=progress
        )
        if res["code"] == 0:
            st = remote_stat(temp_remote, cred)
            if st and st["size"] == local_size:
                sent = local_size - (
                    before["size"] if before and command.startswith("reput") else 0
                )
                METER.record(_target(cred), sent, res.get("seconds", 0.0))
                break
            logger.warning(
                f"sftp upload: size mismatch after attempt {attempt + 1} "
                f"(local {local_size}, remote {st['size'] if st else 0}) — retrying"
            )
        else:
            last_err = res["err"]
            if any(marker in last_err for marker in _PERMANENT_ERROR_MARKERS):
                _raise_if_connect_error(last_err, cred, "upload")
            logger.warning(f"sftp upload attempt {attempt + 1} failed: {last_err.strip()}")
        if attempt < retries:
            time.sleep(_backoff_delay(attempt))
    else:
        if last_err:
            _raise_if_connect_error(last_err, cred, "upload")
        raise SFTPError(
            f"Upload failed after {retries + 1} attempt(s): {local_path} -> {remote_path}. "
            f"Partial data kept at {temp_remote} for a future resumed retry."
        )

    # Content check before the publish: a bad copy never takes the real name.
    if sha256 is not None:
        _check_remote_sha256(cred, temp_remote, remote_path, sha256)

    pub = _publish(cred, temp_remote, remote_path)
    if pub["code"] != 0:
        _raise_if_connect_error(pub["err"], cred, "upload publish")
        raise SFTPError(f"Failed to publish {remote_path}: {pub['err'].strip()}")
    final = remote_stat(remote_path, cred)
    if not final or final["size"] != local_size:
        raise SFTPError(f"Publish verification failed for {remote_path}")


def _version_stamp(info: dict) -> str:
    """One line naming a remote file's version: its size and its mtime.

    Parameters
    ----------
    info : dict
        What :func:`remote_stat` answered, ``{"size": int, "mtime": datetime or None}``.

    Returns
    -------
    str
        ``"<size> <ISO mtime>"``, ``"<size> None"`` when the listing gave no date.

    Examples
    --------
    >>> from datetime import datetime, timezone
    >>> _version_stamp({"size": 3, "mtime": datetime(2026, 1, 2, tzinfo=timezone.utc)})
    '3 2026-01-02T00:00:00+00:00'
    """
    mtime = info.get("mtime")
    return f"{info['size']} {mtime.isoformat() if mtime else None}"


def _read_text(path: str) -> str | None:
    """Content of a small local text file, stripped; ``None`` when it is missing.

    Parameters
    ----------
    path : str
        The file to read.

    Returns
    -------
    str or None
        Its text without surrounding whitespace.
    """
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip()
    except FileNotFoundError:
        return None


def _drop_local(*paths: str) -> None:
    """Delete those of ``paths`` that exist; a missing one is not an error.

    Parameters
    ----------
    *paths : str
        Local sidecar files.
    """
    for path in paths:
        if os.path.exists(path):
            os.remove(path)


def _download_resumable(
    cred: dict,
    remote_path: str,
    local_path: str,
    *,
    desc: str,
    retries: int,
    sha256: str | None,
    resume: bool = True,
    progress: bool = True,
) -> dict:
    """Download ``remote_path`` -> ``local_path``: resumable, retried, atomic, verified.

    Mirrors ``os_helper.download_file`` on the SFTP side: bytes land in a
    ``<local_path>.part`` sidecar via ``reget``, which resumes from the
    sidecar's current size; retried with exponential backoff; only
    ``os.replace``-d onto ``local_path`` once size-verified (and, if
    ``sha256`` is given, content-verified too — always possible here since
    the hash runs locally, unlike the upload side's remote-exec limitation).

    The remote file's size and mtime are kept in ``<local_path>.part.meta``
    while bytes arrive, the SFTP twin of the ETag bucket-helper pins. A
    ``.part`` whose record names another size or mtime, or that has no
    record, came from another version of the file: it is dropped before
    ``reget``, which would otherwise append the new version's tail to the old
    version's head. ``ls -l`` gives minute precision for recent files, so a
    rewrite to the same size within the same minute goes unseen; ``sha256``
    closes that gap.

    Parameters
    ----------
    resume : bool, optional
        Continue a partial ``.part`` sidecar (default ``True``, mirroring
        ``os_helper.download_file``'s own ``resume`` flag). ``False``
        discards any existing sidecar up front and downloads from scratch.
    progress : bool, optional
        Show a bar on an interactive terminal (default ``True``). Forwarded
        to :func:`_run_sftp_with_progress`.

    Returns
    -------
    dict
        ``{"bytes": <size on disk>, "sha256": <hex or "">}``.

    Raises
    ------
    ValueError
        If ``sha256`` is given and the finished file's digest does not match
        (the bad sidecar is discarded).
    Exception
        If every attempt fails. On total failure the ``.part`` sidecar is
        left in place so a later call resumes rather than starts over.
    """
    # local_path gets embedded (as the ".part" sidecar) in the ``reget``
    # batch command below — same guard as _upload_resumable's local_path,
    # same reasoning.
    _assert_safe_path(local_path, what="local path")
    part_path = local_path + ".part"
    meta_path = part_path + ".meta"
    if not resume:
        _drop_local(part_path, meta_path)

    def probe() -> int | None:
        """Bytes in the sidecar so far: the bar's position and reget's offset."""
        return os.path.getsize(part_path) if os.path.exists(part_path) else 0

    try:
        remote_info = remote_stat(remote_path, cred)
    except Exception as err:  # noqa: BLE001 — an inconclusive stat just means "no known size yet"
        if _is_permanent(err):
            raise
        remote_info = None
    remote_size = remote_info["size"] if remote_info else None

    # Pin the version a resume continues. Without a stat there is no version
    # to compare with, so the sidecar is kept as it is (the behaviour before
    # the record existed).
    if remote_info is not None:
        stamp = _version_stamp(remote_info)
        if os.path.exists(part_path) and _read_text(meta_path) != stamp:
            logger.info(f"'{part_path}' belongs to another version of {remote_path}; restarting")
            _drop_local(part_path)
        with open(meta_path, "w", encoding="utf-8") as fh:
            fh.write(stamp)

    last_err = ""
    for attempt in range(retries + 1):
        had = probe() or 0
        res = _run_sftp_with_progress(
            cred,
            [f'reget -p "{remote_path}" "{part_path}"'],
            total=remote_size,
            probe=probe,
            desc=desc,
            progress=progress,
        )
        if res["code"] == 0:
            have = os.path.getsize(part_path) if os.path.exists(part_path) else 0
            if remote_size is None or have == remote_size:
                METER.record(_target(cred), have - had, res.get("seconds", 0.0))
                break
            logger.warning(
                f"sftp download: size mismatch after attempt {attempt + 1} "
                f"(local {have}, remote {remote_size}) — retrying"
            )
        else:
            last_err = res["err"]
            if any(marker in last_err for marker in _PERMANENT_ERROR_MARKERS):
                _raise_if_connect_error(last_err, cred, "download")
            logger.warning(f"sftp download attempt {attempt + 1} failed: {last_err.strip()}")
        if attempt < retries:
            time.sleep(_backoff_delay(attempt))
    else:
        if last_err:
            _raise_if_connect_error(last_err, cred, "download")
        raise SFTPError(
            f"Download failed after {retries + 1} attempt(s): {remote_path} -> {local_path}. "
            f"Partial data kept at {part_path} for a future resumed retry."
        )

    digest = ""
    if sha256 is not None:
        digest = osh.sha256_file(part_path)
        if digest != sha256.lower():
            _drop_local(part_path, meta_path)
            raise ValueError(
                f"sha256 mismatch for {remote_path}: expected {sha256.lower()}, got {digest}"
            )

    os.replace(part_path, local_path)
    # The file is whole: its record has nothing left to pin.
    _drop_local(meta_path)
    return {"bytes": os.path.getsize(local_path), "sha256": digest}


@contextmanager
def get_client_sftp(cred: dict) -> Iterator[dict]:
    """Deprecated compatibility shim — validate the connection and yield ``cred``.

    The module used to hand back a live ``paramiko.SFTPClient``. Now every
    operation runs as its own short-lived ``sftp`` batch, so there is no
    persistent client object to expose. This context manager is kept only so
    older ``with get_client_sftp(cred) as ...:`` call sites keep importing; it
    performs a cheap connectivity check (an ``ls`` of the server root, which
    also validates auth and the host key) and yields the credentials dict.

    Yields
    ------
    dict
        The credentials dict, after a successful connection has been proven.

    Raises
    ------
    Exception
        If the server cannot be reached or authentication fails.
    """
    # A bare ``ls`` of the root exercises exactly the connect + auth + host-key
    # path without touching any user file, so a bad target fails loudly here.
    res = _run_sftp(cred, ['ls "/"'])
    if res["code"] != 0:
        _raise_if_connect_error(res["err"], cred, "connection")
        raise SFTPError(f"Connection check failed:\n\t{res['err'].strip()}")
    yield cred


def normalize_path(path: str) -> str:
    """Normalize a remote path: ensure single leading '/', strip trailing slashes.

    Parameters
    ----------
    path : str
        A raw remote path, possibly missing the leading slash or carrying
        redundant trailing slashes.

    Returns
    -------
    str
        The canonical form (single leading '/', no trailing '/'); the root
        ``"/"`` is preserved rather than collapsed to the empty string.

    Examples
    --------
    >>> normalize_path("foo/bar///")
    '/foo/bar'

    Raises
    ------
    ValueError
        If `path` contains a newline, carriage return, NUL byte, or double
        quote — see :func:`_assert_safe_path`. Every remote-path-accepting
        function in this module funnels through here (directly or via
        :func:`strip_sftp_path`), so this is the one choke point that keeps
        such a path from ever reaching an ``sftp -b`` batch command or a
        remote ``ssh`` exec string, where it could break out of the quoting.
    """
    _assert_safe_path(path, what="remote path")
    # Guarantee an absolute-looking path so downstream string comparisons and
    # ``sftp://host`` stripping behave predictably.
    if not path.startswith("/"):
        path = "/" + path
    # Drop trailing slashes, but fall back to "/" so the root never becomes "".
    return path.rstrip("/") or "/"


_SFTP_SCHEME = re.compile(r"^sftp://", re.IGNORECASE)


def strip_sftp_path(sftp_address: str, cred: dict) -> str:
    """
    Strip ``sftp://`` and the authority (``user@host:port``) from an address.

    Only the head of the address is touched: with the scheme, everything up
    to the first ``/`` is the authority; without it, the configured host is
    removed only when the address starts with it (optionally preceded by
    ``user@`` and followed by ``:port``). A path that merely contains the
    host name (``/www/sftp.example.com/a.txt``) comes back as it was.
    Idempotent: passing an already-stripped path returns it unchanged
    (modulo normalization).

    Parameters
    ----------
    sftp_address : str
        A full ``sftp://[user@]host[:port]/path`` address, the same without
        the scheme, or a plain remote path.
    cred : dict
        Credentials dict; only ``cred["sftp_host"]`` is read, to recognise a
        leading host written without the scheme.

    Returns
    -------
    str
        The normalized remote path with scheme and host removed.
    """
    # The host is an authority, never a substring of the path: it is removed
    # only from the head of the address, together with the ``user@`` and
    # ``:port`` that may surround it. A directory that happens to bear the
    # host's name (``/www/sftp.example.com/``) is left untouched.
    if _SFTP_SCHEME.match(sftp_address):
        # ``sftp://[user@]host[:port]/path``: the authority runs up to the
        # first '/'. Split by hand rather than with ``urllib.parse.urlsplit``,
        # which would read a '?' or '#' in a file name as a query / fragment
        # and silently drop the rest of the path.
        rest = _SFTP_SCHEME.sub("", sftp_address, count=1)
        slash = rest.find("/")
        stripped = "" if slash == -1 else rest[slash:]
    else:
        # No scheme: a plain path, or ``[user@]host[:port]/path`` written
        # without it. The host only counts when it is followed by a port, a
        # '/' or the end, so ``sftp.example.community/`` stays a directory.
        host = _SFTP_SCHEME.sub("", str(cred["sftp_host"]), count=1).rstrip("/")
        head = (
            re.match(
                rf"(?:[^/@]+@)?{re.escape(host)}(?::\d*)?(?=/|$)",
                sftp_address,
                re.IGNORECASE,
            )
            if host
            else None
        )
        stripped = sftp_address[head.end() :] if head else sftp_address
    # Idempotent: an already-stripped path has no scheme and no leading host.
    return normalize_path(stripped)


def _sftp_exists(cred: dict, remote_path: str) -> bool:
    """Return whether ``remote_path`` exists on the server.

    Parameters
    ----------
    cred : dict
        Credentials dict.
    remote_path : str
        Absolute remote path to probe.

    Returns
    -------
    bool
        ``True`` if ``ls`` of the path succeeds, ``False`` if the server reports
        it missing.

    Raises
    ------
    Exception
        If the connection/auth fails, or the server returns an error we cannot
        confidently read as "missing".
    """
    # ``ls`` is the cheapest probe: exit 0 means the path is there (a benign
    # stderr notice is irrelevant), a non-zero exit with "No such file" means
    # absent, and anything else is a real fault we surface.
    res = _run_sftp(cred, [f'ls "{remote_path}"'])
    if res["code"] == 0:
        return True
    err = res["err"]
    if any(marker in err for marker in _NOT_FOUND_MARKERS):
        return False
    _raise_if_connect_error(err, cred, "existence check")
    raise SFTPError(f"Unexpected error probing {remote_path}:\n\t{err.strip()}")


def _sftp_isdir(cred: dict, remote_path: str) -> bool:
    """Return whether ``remote_path`` exists *and* is a directory.

    Parameters
    ----------
    cred : dict
        Credentials dict.
    remote_path : str
        Absolute remote path to probe.

    Returns
    -------
    bool
        ``True`` only when the path exists and is a directory; ``False`` when it
        is missing or is a plain file.

    Raises
    ------
    Exception
        If the connection/auth fails.
    """
    # ``cd`` is a clean directory test: it exits 0 only for a directory, and
    # fails for a file ("Not a directory") or a missing path.
    res = _run_sftp(cred, [f'cd "{remote_path}"'])
    if res["code"] == 0:
        return True
    _raise_if_connect_error(res["err"], cred, "directory check")
    return False


#: Parses one ``ls -l`` output line. The name is captured greedily to the end
#: of the line (not the naive "last whitespace-split token") because remote
#: filenames may contain spaces. The date is either "Mon DD HH:MM" (recent —
#: year omitted, inferred) or "Mon DD  YYYY" (older — time omitted, midnight
#: assumed), exactly like GNU/BSD ``ls -l`` itself.
_LS_LONG_RE = re.compile(
    r"^(?P<type>[-dlbcps])\S*\s+\S+\s+\S+\s+\S+\s+(?P<size>\d+)\s+"
    r"(?P<mon>[A-Za-z]{3})\s+(?P<day>\d{1,2})\s+(?P<tv>\d{1,2}:\d{2}|\d{4})\s+(?P<name>.+)$"
)

_MONTHS = {
    m: i + 1
    for i, m in enumerate(
        ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    )
}


def _parse_ls_long_line(line: str, *, now: datetime | None = None) -> dict | None:
    """Parse one ``ls -l`` line into ``{"name", "is_dir", "size", "mtime"}``.

    Parameters
    ----------
    line : str
        One line of ``ls -l`` output (English month names — the caller must
        run the command with ``LC_ALL=C``, see :func:`_sftp_ls_long`).
    now : datetime, optional
        Reference "current time" for the omitted-year heuristic. Defaults to
        ``datetime.now(timezone.utc)``; overridable for deterministic tests.

    Returns
    -------
    dict or None
        ``{"name": str, "is_dir": bool, "size": int, "mtime": datetime}``
        (``mtime`` is UTC-naive — the server's ``ls -l`` has no timezone
        info to give us, so this is a best-effort local-clock reading, good
        enough for "is the source newer" comparisons at day/minute
        granularity). ``None`` when the line does not match a long-listing
        entry (blank lines, a leading "total N" line, etc.).
    """
    m = _LS_LONG_RE.match(line.rstrip())
    if not m or m.group("mon") not in _MONTHS:
        return None
    now = now or datetime.now(timezone.utc)
    month = _MONTHS[m.group("mon")]
    day = int(m.group("day"))
    tv = m.group("tv")
    if ":" in tv:
        hour, minute = (int(p) for p in tv.split(":"))
        year = now.year
        try:
            candidate = datetime(year, month, day, hour, minute)
        except ValueError:
            return None
        # Standard ls heuristic: a "recent" (time-shown) date more than a day
        # in the future must actually be from last year (clock skew aside).
        if candidate > now.replace(tzinfo=None) + timedelta(days=1):
            candidate = candidate.replace(year=year - 1)
    else:
        try:
            candidate = datetime(int(tv), month, day)
        except ValueError:
            return None
    # Some servers echo the full path (not a bare filename) in `ls -l` output
    # for a directory target — observed in the wild, not just a theoretical
    # case. "/" can never be part of a real POSIX filename itself, so taking
    # the last path component is always safe and always correct, whichever
    # style the server used.
    name = _unescape_ls_name(m.group("name").rsplit("/", 1)[-1])
    return {
        "name": name,
        "is_dir": m.group("type") == "d",
        "size": int(m.group("size")),
        "mtime": candidate,
    }


_LS_OCTAL_ESCAPE = re.compile(rb"\\([0-7]{3})")


def _unescape_ls_name(name: str) -> str:
    """Undo the octal escapes some servers put in ``ls`` names.

    Gandi Simple Hosting answers ``Conditions_générales.pdf`` as
    ``Conditions_g\\303\\251n\\303\\251rales.pdf``: each byte of the UTF-8 name
    outside ASCII is written as a backslash and three octal digits. Kept as
    is, the name matches no file on the server and every transfer of it fails.
    Names without such escapes come back unchanged.
    """
    if "\\" not in name:
        return name
    raw = _LS_OCTAL_ESCAPE.sub(lambda m: bytes([int(m.group(1), 8)]), name.encode("utf-8"))
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return name


def _sftp_ls_long(cred: dict, remote_path: str) -> list[dict]:
    """Immediate children of ``remote_path`` with type/size/mtime, via ``ls -la``.

    Dotfiles are listed (``remote_stat`` must see ``.htaccess``); ``.`` and
    ``..`` are not.

    Parameters
    ----------
    cred : dict
        Credentials dict.
    remote_path : str
        Absolute remote directory to list.

    Returns
    -------
    list of dict
        One ``{"name", "is_dir", "size", "mtime"}`` per entry (see
        :func:`_parse_ls_long_line`); unparsable lines (e.g. a leading
        "total N" line some servers emit) are silently skipped. Empty when
        the directory has no entries.

    Raises
    ------
    Exception
        If the connection/auth fails, or the path is not a directory.
    """
    # LC_ALL=C: forces English month abbreviations regardless of the
    # server's or the operator's own locale, so _LS_LONG_RE's month table
    # is reliable. This overrides only this subprocess's environment, not
    # the caller's.
    # -a: OpenSSH's `ls` hides names that begin with a dot (`man sftp`: "-a
    # List files beginning with a dot"). Without it, remote_stat never saw
    # `.htaccess` or the `.env.sftp-helper-upload` temp file, and every
    # upload of a dotfile failed its size check four times over.
    res = _run_sftp(cred, [f'ls -la "{remote_path}"'], extra_env={"LC_ALL": "C", "LANG": "C"})
    if res["code"] != 0:
        err = res["err"]
        if any(marker in err for marker in _NOT_FOUND_MARKERS):
            raise SFTPError(f"No such remote directory: {remote_path}")
        _raise_if_connect_error(err, cred, "directory listing")
        raise SFTPError(f"Unexpected error listing {remote_path}:\n\t{err.strip()}")
    entries = []
    for line in res["out"].splitlines():
        parsed = _parse_ls_long_line(line)
        if parsed is not None and parsed["name"] not in (".", ".."):
            entries.append(parsed)
    return entries


def _sftp_ls_flat(cred: dict, remote_path: str, *, hidden: bool = False) -> list[str]:
    """Immediate children of ``remote_path`` via a batch-mode ``ls -1``.

    With ``hidden=True`` the command is ``ls -1a``: names starting with a dot
    are listed too, ``.`` and ``..`` left out.

    Parameters
    ----------
    cred : dict
        Credentials dict.
    remote_path : str
        Absolute remote directory to list.

    Returns
    -------
    list of str
        Entry names (files and sub-directory names, not their contents), in
        the order the server returned them. Empty when the directory has no
        entries.

    Raises
    ------
    Exception
        If the connection/auth fails, or the path is not a directory.
    """
    flags = "-1a" if hidden else "-1"
    res = _run_sftp(cred, [f'ls {flags} "{remote_path}"'])
    if res["code"] != 0:
        err = res["err"]
        if any(marker in err for marker in _NOT_FOUND_MARKERS):
            raise SFTPError(f"No such remote directory: {remote_path}")
        _raise_if_connect_error(err, cred, "directory listing")
        raise SFTPError(f"Unexpected error listing {remote_path}:\n\t{err.strip()}")
    names = []
    for ln in res["out"].splitlines():
        ln = ln.strip()
        # OpenSSH's batch mode echoes each command as "sftp> <command>" on
        # stdout; that line is not an entry.
        if not ln or ln.startswith("sftp> "):
            continue
        # Some servers answer `ls -1 <dir>` with full paths rather than bare
        # names (seen on Gandi Simple Hosting). "/" cannot be part of a POSIX
        # filename, so the last component is the name either way, as in
        # _parse_ls_long_line.
        name = _unescape_ls_name(ln.rsplit("/", 1)[-1])
        if name not in (".", ".."):
            names.append(name)
    return names


def _sftp_list(
    cred: dict, remote_path: str, *, recursive: bool = False, hidden: bool = False
) -> list[str]:
    """List entries under ``remote_path``.

    Parameters
    ----------
    cred : dict
        Credentials dict.
    remote_path : str
        Absolute remote directory to list.
    recursive : bool, optional
        When ``True``, walks sub-directories too. OpenSSH's interactive
        ``sftp`` client has **no recursive `ls` flag** (its `ls` only
        supports ``-1afhlnrSt`` — the ``-r`` there means reverse-sort, not
        recurse, unlike GNU ``ls -R``), so recursion is emulated: `ls -1`
        the directory, then :func:`_sftp_isdir` each entry to tell files
        from sub-directories, recursing (depth-first) into the latter. This
        costs one round trip per entry found, on top of one `ls` per
        directory level — fine for a typical site tree, but a large/deep
        remote directory will be slow to walk this way. When ``False``
        (default), lists only the immediate children.

    Returns
    -------
    list of str
        Entry names (non-recursive) or paths relative to `remote_path`
        using ``/`` separators (recursive, files only — directories
        themselves are walked into, not listed). Empty when the directory
        has no entries.

    Raises
    ------
    Exception
        If the connection/auth fails, or the path is not a directory.
    """
    top = _sftp_ls_flat(cred, remote_path, hidden=hidden)
    if not recursive:
        return top

    entries: list[str] = []
    for name in top:
        child = f"{remote_path.rstrip('/')}/{name}"
        if _sftp_isdir(cred, child):
            entries.extend(
                f"{name}/{sub}" for sub in _sftp_list(cred, child, recursive=True, hidden=hidden)
            )
        else:
            entries.append(name)
    return entries


#: Directories listed in one ``sftp -b`` batch by :func:`_sftp_walk_long`.
_WALK_DIRS_PER_CALL = 100


def _sftp_ls_long_many(cred: dict, directories: list[str]) -> list[list[dict]]:
    """Children of each of ``directories``, in one ``sftp`` call.

    OpenSSH's batch mode echoes each command as ``sftp> <command>`` before
    its output, so the output splits back into one listing per directory, in
    order. Every ``ls`` carries the ``-`` prefix: a directory that vanished
    since its parent was listed gives an empty listing instead of stopping
    the batch.
    """
    commands = [f'-ls -la "{d}"' for d in directories]
    res = _run_sftp(cred, commands, extra_env={"LC_ALL": "C", "LANG": "C"})
    if res["code"] != 0 or res["err"].strip():
        _raise_if_connect_error(res["err"], cred, "directory listing")
    listings: list[list[dict]] = []
    for line in res["out"].splitlines():
        if line.startswith("sftp> "):
            listings.append([])
            continue
        parsed = _parse_ls_long_line(line)
        if listings and parsed is not None and parsed["name"] not in (".", ".."):
            listings[-1].append(parsed)
    if len(listings) != len(directories):
        raise SFTPError(
            f"Batched listing of {len(directories)} directories returned {len(listings)} listings"
        )
    return listings


def _sftp_walk_long(cred: dict, remote_path: str, *, hidden: bool = False) -> dict[str, dict]:
    """Recursively stat every **file** under ``remote_path``, one call per depth level.

    Each listing comes from ``ls -la``, which gives the file/directory
    distinction *and* size/mtime of every entry. The walk goes breadth
    first: every directory found at one depth is listed in the same batch
    (:func:`_sftp_ls_long_many`, at most ``_WALK_DIRS_PER_CALL`` per call).
    A site of 294 directories six levels deep took 294 logins one directory
    at a time; it now takes about six. Names starting with a dot stay out
    unless ``hidden=True``; ``.`` and ``..`` stay out always.

    Parameters
    ----------
    cred : dict
        Credentials dict.
    remote_path : str
        Absolute remote directory to walk.

    Returns
    -------
    dict of str to dict
        ``{relative_posix_path: {"size": int, "mtime": datetime}}``, one
        entry per **file** (directories are walked into, not listed).
    """
    out: dict[str, dict] = {}
    root = remote_path.rstrip("/") or "/"
    level = [("", root)]
    while level:
        if len(level) == 1:
            listings = [_sftp_ls_long(cred, level[0][1])]
        else:
            listings = []
            for i in range(0, len(level), _WALK_DIRS_PER_CALL):
                group = [d for _rel, d in level[i : i + _WALK_DIRS_PER_CALL]]
                listings += _sftp_ls_long_many(cred, group)
        deeper = []
        for (rel, directory), entries in zip(level, listings, strict=True):
            for entry in entries:
                if entry["name"] in (".", ".."):
                    continue
                if entry["name"].startswith(".") and not hidden:
                    continue  # hidden entries stay out of a walk, as in list_dir and the local walk
                child_rel = f"{rel}/{entry['name']}" if rel else entry["name"]
                if entry["is_dir"]:
                    deeper.append((child_rel, f"{directory.rstrip('/')}/{entry['name']}"))
                else:
                    out[child_rel] = {"size": entry["size"], "mtime": entry["mtime"]}
        level = deeper
    return out


def remote_file_exists(sftp_address: str, cred: dict) -> bool:
    """Return True iff the remote path exists.

    Parameters
    ----------
    sftp_address : str
        Full ``sftp://`` address or a plain remote path.
    cred : dict
        Credentials dict.

    Returns
    -------
    bool
        Whether the remote file exists.

    Raises
    ------
    Exception
        Wrapped with the address if the connection or probe fails.
    """
    remote_path = strip_sftp_path(sftp_address, cred)
    try:
        exists = _sftp_exists(cred, remote_path)
        logger.info(f"SFTP file {sftp_address} existence check: {exists}")
        return exists
    except SFTPConnectionError:
        raise  # keep the type: a caller tells unreachable from missing by it
    except Exception as err:
        raise SFTPError(
            f"Failed to check SFTP file existence for {sftp_address}.\nError: {err}"
        ) from err


def remote_dir_exist(ftp_dir: str, cred: dict) -> bool:
    """Return True iff the remote directory exists.

    Parameters
    ----------
    ftp_dir : str
        Full ``sftp://`` address or a plain remote directory path.
    cred : dict
        Credentials dict.

    Returns
    -------
    bool
        Whether the remote path exists and is a directory.
    """
    remote_path = strip_sftp_path(ftp_dir, cred)
    return _sftp_isdir(cred, remote_path)


def list_dir(
    ftp_dir: str, cred: dict, *, recursive: bool = False, hidden: bool = False
) -> list[str]:
    """List a remote directory's contents.

    The missing counterpart to :func:`upload` for tooling that needs to know
    what is already on the server before deciding what to transfer (e.g. a
    mirror-style sync that skips or removes files, rather than
    :func:`upload`'s unconditional overwrite).

    Parameters
    ----------
    ftp_dir : str
        Full ``sftp://`` address or a plain remote directory path.
    cred : dict
        Credentials dict.
    recursive : bool, optional
        When ``True``, walks sub-directories too and returns paths relative
        to `ftp_dir` (e.g. ``"css/app.css"``). When ``False`` (default),
        returns only the immediate entries (one path component each).
    hidden : bool, optional
        When ``True``, names starting with a dot (``.htaccess``,
        ``.well-known``) are listed too. ``False`` by default, like the local
        folder walk, so a sync compares the same files on both sides. Ask
        for them whenever "absent from the listing" decides something, a
        backup before overwriting for instance.

    Returns
    -------
    list of str
        Entry names/relative paths, in the order the server returned them.

    Raises
    ------
    Exception
        Wrapped with the address if the connection fails or `ftp_dir` does
        not exist.

    Examples
    --------
    >>> import sftp_helper as sftph
    >>> cred = sftph.credentials("settings.yaml")
    >>> sftph.list_dir("/uploads", cred)  # doctest: +SKIP
    ['2026-06', 'readme.txt']
    >>> sftph.list_dir("/uploads", cred, recursive=True)  # doctest: +SKIP
    ['readme.txt', '2026-06/report.pdf']
    """
    remote_path = strip_sftp_path(ftp_dir, cred)
    try:
        entries = _sftp_list(cred, remote_path, recursive=recursive, hidden=hidden)
        logger.info(f"SFTP list {ftp_dir}: {len(entries)} entrie(s)")
        return entries
    except SFTPConnectionError:
        raise  # keep the type: a caller tells unreachable from missing by it
    except Exception as err:
        raise SFTPError(f"Failed to list SFTP directory {ftp_dir}.\nError: {err}") from err


def remote_stat(sftp_address: str, cred: dict) -> dict | None:
    """Return ``{"size": int, "mtime": datetime}`` for a remote file, or ``None``.

    Parses the server's ``ls -l`` output (see :func:`_parse_ls_long_line`);
    ``mtime`` has minute resolution and no timezone (the server sends none
    over this interface), so treat it as an approximate local-clock reading
    good enough for "is the source newer" comparisons, not for anything
    requiring second-level or timezone-aware precision.

    Parameters
    ----------
    sftp_address : str
        Full ``sftp://`` address or a plain remote path to a **file** (not a
        directory).
    cred : dict
        Credentials dict.

    Returns
    -------
    dict or None
        ``{"size": int, "mtime": datetime}``, or ``None`` if the path does
        not exist (or is a directory — this is a file stat, not `list_dir`).

    Raises
    ------
    Exception
        Wrapped with the address if the connection fails.

    Examples
    --------
    >>> import sftp_helper as sftph
    >>> cred = sftph.credentials("settings.yaml")
    >>> sftph.remote_stat("/uploads/readme.txt", cred)  # doctest: +SKIP
    {'size': 1234, 'mtime': datetime.datetime(2026, 6, 19, 10, 30)}
    """
    remote_path = strip_sftp_path(sftp_address, cred)
    parent = remote_path.rsplit("/", 1)[0] or "/"
    name = remote_path.rsplit("/", 1)[-1]
    try:
        for entry in _sftp_ls_long(cred, parent):
            if entry["name"] == name and not entry["is_dir"]:
                return {"size": entry["size"], "mtime": entry["mtime"]}
        return None
    except SFTPConnectionError:
        raise  # keep the type: a caller tells unreachable from missing by it
    except Exception as err:
        raise SFTPError(f"Failed to stat SFTP file {sftp_address}.\nError: {err}") from err


def list_dir_stat(ftp_dir: str, cred: dict, *, hidden: bool = False) -> dict[str, dict]:
    """Recursively stat every file under a remote directory, in one walk.

    The bulk counterpart to :func:`stat`: builds a full ``{relative_path:
    {"size", "mtime"}}`` map for an entire remote tree in one pass (one
    call per depth level, not per directory or file), so a sync tool can decide
    what to upload by comparing against local files entirely in memory —
    no per-file remote round trip needed.

    Parameters
    ----------
    ftp_dir : str
        Full ``sftp://`` address or a plain remote directory path.
    cred : dict
        Credentials dict.
    hidden : bool, default False
        Also list names starting with a dot (``.htaccess``) and walk into
        hidden directories. Off by default so a sync compares the same files
        as the local folder walk; a backup wants it on.

    Returns
    -------
    dict of str to dict
        ``{relative_posix_path: {"size": int, "mtime": datetime}}``, one
        entry per file found anywhere under `ftp_dir` (directories are
        walked into, not listed). Empty if `ftp_dir` has no files.

    Raises
    ------
    Exception
        Wrapped with the address if the connection fails or `ftp_dir` does
        not exist.

    Examples
    --------
    >>> import sftp_helper as sftph
    >>> cred = sftph.credentials("settings.yaml")
    >>> sftph.list_dir_stat("/uploads", cred)  # doctest: +SKIP
    {'readme.txt': {'size': 1234, 'mtime': ...}, '2026-06/report.pdf': {'size': 98765, 'mtime': ...}}
    """
    remote_path = strip_sftp_path(ftp_dir, cred)
    try:
        tree = _sftp_walk_long(cred, remote_path, hidden=hidden)
        logger.info(f"SFTP stat {ftp_dir}: {len(tree)} file(s)")
        return tree
    except SFTPConnectionError:
        raise  # keep the type: a caller tells unreachable from missing by it
    except Exception as err:
        raise SFTPError(f"Failed to stat SFTP directory {ftp_dir}.\nError: {err}") from err


def make_remote_directory(ftp_directory: str, cred: dict) -> None:
    """Ensure the specified remote directory exists, creating intermediate levels as needed.

    Parameters
    ----------
    ftp_directory : str
        Full ``sftp://`` address or a plain remote directory path. Every
        missing intermediate level is created (``mkdir -p`` semantics).
    cred : dict
        Credentials dict.

    Raises
    ------
    AssertionError
        If the target directory is still absent after the create loop.
    """
    target = strip_sftp_path(ftp_directory, cred)
    # Split into non-empty path components so we can create them one level at a
    # time. An empty ``parts`` means the target was the root — nothing to do.
    parts = [p for p in target.split("/") if p]
    if not parts:
        return

    # Fast path: already there, skip the create round-trip entirely.
    if _sftp_isdir(cred, target):
        logger.info(f"Directory already exists: {ftp_directory}")
        return

    # Build one batch that creates every level from the root down. Each mkdir is
    # prefixed with ``-`` so an "already exists" on an intermediate level does
    # not abort the batch; a genuine connection failure still shows up in stderr.
    levels: list[str] = []
    current = ""
    for part in parts:
        current = f"{current}/{part}"
        levels.append(f'-mkdir "{current}"')
    res = _run_sftp(cred, levels)
    if res["code"] != 0:
        _raise_if_connect_error(res["err"], cred, "directory creation")

    # Post-condition: re-stat the full target so a real failure (e.g. a
    # permission problem the ``-`` prefix swallowed) surfaces loudly.
    assert _sftp_isdir(cred, target), f"Remote directory creation failed:\n\t{ftp_directory}"


def delete(sftp_address: str, cred: dict) -> bool:
    """
    Delete a remote file. Returns True if the file is gone afterwards
    (including the case where it never existed).

    Parameters
    ----------
    sftp_address : str
        Full ``sftp://`` address or a plain remote path.
    cred : dict
        Credentials dict.

    Returns
    -------
    bool
        Always ``True`` on success — deleting an absent file is a no-op, which
        makes the operation idempotent.

    Raises
    ------
    Exception
        Wrapped with the address if the connection or removal fails.
    """
    remote_path = strip_sftp_path(sftp_address, cred)
    try:
        # ``rm`` (no ``-`` prefix) so a real removal failure is visible; a
        # "No such file" is read as success to keep the operation idempotent.
        res = _run_sftp(cred, [f'rm "{remote_path}"'])
        err = res["err"]
        if res["code"] == 0 or any(m in err for m in _NOT_FOUND_MARKERS):
            logger.info(f"SFTP file {sftp_address} successfully deleted (or already absent).")
            return True
        _raise_if_connect_error(err, cred, "deletion")
        raise SFTPError(f"Failed to delete {sftp_address}:\n\t{err.strip()}")
    except SFTPConnectionError:
        raise  # keep the type: a caller tells unreachable from missing by it
    except Exception as err:
        raise SFTPError(f"Failed to delete SFTP file:\n\t{sftp_address}.\nError:\n\t{err}") from err


class SFTPRenameError(SFTPError):
    """A rename of :func:`rename_many` failed; the ones before it are done, the rest not sent.

    Attributes
    ----------
    done : list of (str, str)
        Pairs renamed before the failure, in order.
    failed : (str, str)
        The pair the server refused.
    """

    def __init__(self, message: str, *, done: list[tuple[str, str]], failed: tuple[str, str]):
        super().__init__(message)
        self.done = done
        self.failed = failed


def rename_many(pairs: list[tuple[str, str]], cred: dict) -> list[tuple[str, str]]:
    """Rename remote files or directories, in order, in ONE ``sftp`` call.

    The batch stops at the first rename the server refuses: what came before it
    is done, what comes after is never sent. Swapping a published directory for
    a staged one (``site`` → ``site.bak``, then ``site.next`` → ``site``) is
    therefore one login, and the second move never runs if the first failed.

    Parameters
    ----------
    pairs : list of (str, str)
        ``(old, new)`` addresses, full ``sftp://`` or plain remote paths. A
        directory moves with everything under it. On a server with
        ``posix-rename@openssh.com`` (OpenSSH), a file ``new`` that already
        exists is replaced; an existing directory ``new`` is refused.
    cred : dict
        Credentials dict.

    Returns
    -------
    list of (str, str)
        The resolved ``(old, new)`` remote paths, all renamed.

    Raises
    ------
    SFTPConnectionError
        If the server could not be reached or refused the login: nothing renamed.
    SFTPRenameError
        If a rename was refused; ``done`` lists the ones that went through.
    """
    resolved = [(strip_sftp_path(old, cred), strip_sftp_path(new, cred)) for old, new in pairs]
    if not resolved:
        return []
    res = _run_sftp(cred, [f'rename "{old}" "{new}"' for old, new in resolved])
    if res["code"] == 0:
        logger.info(f"Renamed {len(resolved)} remote path(s) in one call")
        return resolved
    _raise_if_connect_error(res["err"], cred, "rename")
    # sftp -b echoes each command as it runs it: the last echoed rename is the refused one.
    sent = sum(1 for line in res["out"].splitlines() if line.startswith("sftp> rename"))
    index = min(max(sent - 1, 0), len(resolved) - 1)
    old, new = resolved[index]
    raise SFTPRenameError(
        f"Remote rename refused: {old} -> {new}\n\t{res['err'].strip()}\n"
        f"{index} rename(s) done before it, {len(resolved) - index - 1} not sent",
        done=resolved[:index],
        failed=resolved[index],
    )


def rename(old: str, new: str, cred: dict) -> str:
    """Rename one remote file or directory; returns the new remote path.

    See :func:`rename_many`, which this calls with a single pair.
    """
    return rename_many([(old, new)], cred)[0][1]


def _local_walk_files(folder: str) -> list[tuple[str, str]]:
    """Every non-hidden file under ``folder``, paired with its ``folder``-relative POSIX path.

    Mirrors ``os_helper.zip_folder``'s own convention: any file or directory
    whose name starts with ``"."`` is skipped.

    Parameters
    ----------
    folder : str
        Local directory to walk (recursively).

    Returns
    -------
    list of (str, str)
        ``(absolute_local_path, relative_posix_path)`` pairs, in walk order.
    """
    out: list[tuple[str, str]] = []
    for root, dirs, filenames in os.walk(folder):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for name in filenames:
            if name.startswith("."):
                continue
            abs_path = os.path.join(root, name)
            rel = os.path.relpath(abs_path, folder).replace(os.sep, "/")
            out.append((abs_path, rel))
    return out


def upload(
    local_path: str,
    cred: dict,
    sftp_address: str = "",
    *,
    retries: int = 3,
    overwrite: bool = True,
    resume: bool = True,
    progress: bool = True,
    sha256: str | None = None,
) -> str:
    """
    Upload a local file (or directory) to the SFTP server: resumable, retried, atomic, size-verified.

    If ``local_path`` is a directory, every non-hidden file under it is
    uploaded (recursively) via :func:`upload_many` instead — see
    :func:`_upload_folder`. ``sftp_address`` is then required (there is no
    single file to derive a content-hashed default from) and names the
    destination directory; the return value is `sftp_address` itself rather
    than a single file's address.

    If ``sftp_address`` is empty (single-file case), a content-hashed name
    under ``cred['sftp_destination_path']`` is used.

    Mirrors ``os_helper.download_file``'s smart-transfer design: the file is
    sent into a temp remote path via ``reput`` (OpenSSH's resume-upload
    command), retried with exponential backoff on failure — each retry
    continuing rather than restarting — and only published (renamed) onto
    ``sftp_address`` once its remote size matches the local file exactly. A
    caller only ever observes ``sftp_address`` absent or complete, never
    truncated. See :func:`_upload_resumable` for the full design (including
    its one honest gap versus ``download_file``: size is verified, not a
    full content hash — that would need a remote exec channel many SFTP-only
    accounts don't expose).

    Parameters
    ----------
    local_path : str
        Path to the local file or directory to upload.
    cred : dict
        Credentials dict.
    sftp_address : str, optional
        Destination address (or destination directory, for a folder upload).
        When empty for a single file, a deterministic content-hashed name is
        generated so identical files map to the same remote path.
    retries : int, optional
        Extra attempts on a failed or size-mismatched transfer, with
        exponential backoff (default ``3``, so up to four tries total). Each
        retry resumes rather than restarts.
    overwrite : bool, optional
        Re-upload even if `sftp_address` already exists (default ``True``,
        matching :func:`download`'s own default). Set ``False`` to reuse an
        already-present destination without re-transferring: when
        `sftp_address` was auto-derived from the file's content hash, mere
        presence already proves the right bytes are there (no further check
        needed — see the derivation above); when it was given explicitly,
        the skip only applies if the remote size already matches (upload has
        no cheap way to content-verify a remote file — see
        :func:`_upload_resumable`).
    resume : bool, optional
        Continue a partial temp remote file (default ``True``). Set
        ``False`` to discard any existing partial and upload from scratch.
    progress : bool, optional
        Show a bar on an interactive terminal (default ``True``). Set
        ``False`` to suppress it even on a TTY (e.g. to keep a bulk loop's
        output to one summary line instead of N bars).
    sha256 : str, optional
        Expected lowercase hex SHA-256 of the file (case ignored). The local
        file is checked first, before any byte leaves. When the server runs
        commands, it then hashes the transferred copy before the publish; on
        an SFTP-only account, a warning says the check stopped at the size.
        Single files only.

    Returns
    -------
    str
        The full ``sftp://`` address (or plain remote path) of the file, or
        `sftp_address` itself for a folder upload.

    Raises
    ------
    ValueError
        If `local_path` is a directory and `sftp_address` is empty, if
        ``sha256`` is given for a directory, or on a SHA-256 mismatch
        (local, or on the server: nothing is published then).
    Exception
        If every attempt fails, or the atomic publish fails. On total
        failure the file is left in place at its temp remote path — see
        :data:`_UPLOAD_TMP_SUFFIX` — so a later call to :func:`upload` for
        the same destination resumes instead of starting over.
    """
    if os.path.isdir(local_path):
        if sha256 is not None:
            raise ValueError("sha256 is only meaningful for a single-file upload, not a directory.")
        return _upload_folder(
            local_path,
            cred,
            sftp_address,
            retries=retries,
            overwrite=overwrite,
            resume=resume,
            progress=progress,
        )

    osh.checkfile(local_path, msg=f"Cannot upload missing local file: {local_path}")

    # A local file that is not the one the caller meant never leaves.
    expected = sha256.lower() if sha256 is not None else None
    if expected is not None:
        local_digest = osh.sha256_file(local_path)
        if local_digest != expected:
            raise ValueError(
                f"sha256 mismatch for {local_path} before upload: "
                f"expected {expected}, got {local_digest}"
            )

    # No explicit destination: derive a stable, collision-resistant name from
    # the file's content hash (plus date) so re-uploading the same bytes is
    # deterministic and de-duplicated by the server-side path. ``rstrip`` keeps
    # the join clean when the base is the root ("/") or has a trailing slash.
    auto_named = osh.emptystring(sftp_address)
    if auto_named:
        _, _, ext = osh.folder_name_ext(local_path)
        h = osh.hashfile(local_path, hash_content=True, date=True)
        base = cred["sftp_destination_path"].rstrip("/")
        sftp_address = f"{base}/{h}.{ext}"

    if not overwrite:
        existing = remote_stat(sftp_address, cred)
        in_place = existing is not None and (
            auto_named or existing["size"] == os.path.getsize(local_path)
        )
        # With a digest asked for, the same size is not proof enough: the
        # server's hash decides, and no hash (no shell) means "send it again".
        if in_place and expected is not None and not auto_named:
            target = strip_sftp_path(sftp_address, cred)
            remote_digest = _remote_sha256(cred, target) if _probe_exec(cred) else None
            in_place = remote_digest == expected
        if in_place:
            logger.info(
                f"'{sftp_address}' already present; skipping (pass overwrite=True to force)"
            )
            return sftp_address
        if existing is not None:
            logger.warning(f"'{sftp_address}' exists but size differs from local; re-uploading")

    remote_path = strip_sftp_path(sftp_address, cred)
    try:
        # sftp does not create missing parents, so ensure the directory exists
        # first. This makes upload robust to a fresh tree.
        parent = remote_path.rsplit("/", 1)[0]
        if parent and parent != remote_path:
            make_remote_directory(parent, cred)

        _upload_resumable(
            cred,
            local_path,
            remote_path,
            desc=os.path.basename(remote_path),
            retries=retries,
            resume=resume,
            progress=progress,
            sha256=expected,
        )
        logger.info(f"Upload successful: {local_path} -> {sftp_address}")
        return sftp_address
    except ValueError:
        # A sha256 mismatch keeps its type, as in download().
        raise
    except SFTPConnectionError:
        # Already says what failed and where; wrapping it again repeated the
        # same cause twice over nine lines and hid its type from the caller.
        raise
    except Exception as err:
        raise SFTPError(
            f"Upload failed:\n\t{local_path}\n\t->{sftp_address}.\nError:\n\t{err}"
        ) from err


def _upload_folder(
    local_dir: str,
    cred: dict,
    sftp_address: str,
    *,
    retries: int = 3,
    overwrite: bool = True,
    resume: bool = True,
    progress: bool = True,
) -> str:
    """Upload every file under ``local_dir`` (recursively) via :func:`upload_many`.

    The directory counterpart to :func:`upload`'s single-file path: walks
    `local_dir` (skipping hidden entries, see :func:`_local_walk_files`) and
    hands the whole batch to :func:`upload_many` in one call, so a server
    that accepts exec gets the archive-accelerated path for free.

    Parameters
    ----------
    local_dir : str
        Local directory to upload (recursively).
    cred : dict
        Credentials dict.
    sftp_address : str
        Destination directory. Required — unlike the single-file path,
        there is no single content hash to derive a default from.
    retries, overwrite, resume, progress
        Forwarded to :func:`upload_many` (see its docstring — `overwrite`,
        in particular, turns a repeat call into an incremental sync that
        skips files already present with a matching size).

    Returns
    -------
    str
        `sftp_address`, unchanged, once every file has landed under it.

    Raises
    ------
    ValueError
        If `sftp_address` is empty.
    Exception
        If any file fails to upload — see :func:`upload_many`.
    """
    if osh.emptystring(sftp_address):
        raise ValueError(
            "sftp_address is required when uploading a folder "
            "(there is no single file to derive a content-hashed default from)."
        )
    remote_root = strip_sftp_path(sftp_address, cred)
    files = [(abs_path, f"{remote_root}/{rel}") for abs_path, rel in _local_walk_files(local_dir)]
    if not files:
        logger.warning(f"Upload skipped: '{local_dir}' has no files to upload.")
        return sftp_address

    upload_many(files, cred, retries=retries, overwrite=overwrite, resume=resume, progress=progress)
    logger.info(f"Upload successful (folder): {local_dir} -> {sftp_address} ({len(files)} file(s))")
    return sftp_address


#: Longest remote command a bulk download sends in one go. ``sh -c`` receives
#: the whole command as one argument, and Linux caps a single argument at
#: 128 KiB (MAX_ARG_STRLEN); a larger batch is split into several archives.
_MAX_REMOTE_COMMAND = 100_000


def _archive_gzip_level(cred: dict, paths: list[str] | None = None) -> int:
    """gzip level for a bulk archive to or from ``cred``'s host, 0 for a plain tar.

    Always 0 under SSH compression: the SSH layer compresses the plain tar
    while it streams, and a gzipped one would go through zlib a second time
    for nothing. Otherwise :func:`transfer_plan.gzip_level` weighs the
    measured throughput against a sample of ``paths`` (local files, for an
    upload) or against typical zlib costs (no paths, for a download).
    """
    if _COMPRESSION:
        return 0
    sample = _batch_sample(paths) if paths else b""
    return gzip_level(METER.throughput(_target(cred)), sample)


def _batch_sample(paths: list[str]) -> bytes:
    """Up to ``SAMPLE_BYTES`` read from the start of the first files of a batch."""
    head = paths[:8]
    share = max(1, SAMPLE_BYTES // max(1, len(head)))
    chunks = []
    for path in head:
        with open(path, "rb") as fh:
            chunks.append(fh.read(share))
    return b"".join(chunks)


def _add_regular_file(tf: tarfile.TarFile, local_path: str, arcname: str) -> None:
    """Add ``local_path`` under ``arcname`` as a regular file, whatever it points at.

    ``gettarinfo`` with an open file stats the file itself (``fstat``), so a
    symlink is archived as the bytes it points at, exactly as ``sftp put``
    sends them. Owner names and ids are blanked: they would only disclose
    the local account, and a non-root extraction ignores them anyway.
    """
    with open(local_path, "rb") as fh:
        info = tf.gettarinfo(arcname=arcname, fileobj=fh)
        info.uid = info.gid = 0
        info.uname = info.gname = ""
        tf.addfile(info, fh)


#: Bump when the archive layout changes, so an old partial is never resumed.
_ARCHIVE_FORMAT = "1"


def _archive_remote_name(entries: list[tuple[str, str, str]], level: int) -> str:
    """Name of a batch's remote archive, derived from what goes into it.

    The same files (same names, sizes and mtimes) at the same gzip level give
    the same name, so a call after a cut finds the partial ``upload`` left and
    resumes it. Any change to the batch gives another name.

    Parameters
    ----------
    entries : list of (str, str, str)
        ``(local_path, sftp_address, arcname)`` triples.
    level : int
        Gzip level, ``0`` for a plain tar.

    Returns
    -------
    str
        ``"sftp-helper-bulk-<32 hex>.<tar or tar.gz>"``.
    """
    h = hashlib.sha256(f"{_ARCHIVE_FORMAT}|{level}".encode())
    # Sorted: the order of the caller's list does not change the archive's name.
    for local_path, _addr, arcname in sorted(entries, key=lambda e: e[2]):
        st = os.stat(local_path)
        h.update(f"\0{arcname}\0{st.st_size}\0{st.st_mtime_ns}".encode())
    ext = "tar.gz" if level else "tar"
    return f"sftp-helper-bulk-{h.hexdigest()[:32]}.{ext}"


def _write_archive(tar_path: str, entries: list[tuple[str, str, str]], level: int) -> None:
    """Write the batch's tar, byte for byte the same from one call to the next.

    ``tarfile.open(mode="w:gz")`` stamps the gzip header with the current
    time, so two builds of the same files differ and a resumed upload would
    join two archives. The gzip stream is opened here with ``mtime=0``.

    Parameters
    ----------
    tar_path : str
        Local file to write.
    entries : list of (str, str, str)
        ``(local_path, sftp_address, arcname)`` triples, archived in order.
    level : int
        Gzip level, ``0`` for a plain tar.
    """
    with open(tar_path, "wb") as raw:
        # tarfile's own default for "w:gz" is compresslevel=9, the slowest;
        # the level is always passed explicitly.
        # Built only when it compresses: GzipFile writes its header on creation.
        stream = (
            gzip.GzipFile(filename="", mode="wb", fileobj=raw, compresslevel=level, mtime=0)
            if level
            else contextlib.nullcontext(raw)
        )
        with stream as out, tarfile.open(fileobj=out, mode="w") as tf:
            for local_path, _addr, arcname in entries:
                _add_regular_file(tf, local_path, arcname)


def _upload_many_archive(
    files: list[tuple[str, str]], cred: dict, *, progress: bool = True
) -> dict[str, str]:
    """Bulk-upload via one local tar (gzipped when it pays) -> one ``put`` -> one remote ``tar -x``.

    Only called by :func:`upload_many` after :func:`_probe_exec` has
    confirmed the server accepts arbitrary exec: a plain SFTP subsystem
    cannot run ``tar``, and many hosting accounts restrict exec entirely
    (see :func:`_probe_exec`), which is why this is an accelerator, never
    the only path. ``tar`` rather than ``zip``: it ships on every POSIX box,
    BusyBox included, and keeps file modes.

    Compression follows :func:`_archive_gzip_level`. Under SSH compression
    (the default) the tar goes plain and the SSH layer compresses it in
    flight. Without it, a sample of the batch is compressed at levels 1 and
    6, and the level that minimises "build time + send time" at the
    measured throughput wins, plain tar included.

    Every file must resolve under ``cred["sftp_destination_path"]`` (one
    archive can only explode under one root); a caller mixing destinations
    should split into separate :func:`upload_many` calls instead.

    Parameters
    ----------
    files : list of (str, str)
        ``(local_path, sftp_address)`` pairs.
    cred : dict
        Credentials dict.
    progress : bool, optional
        Bar for the archive's own upload (default ``True``).

    Returns
    -------
    dict of str to str
        ``{local_path: sftp_address}`` for every file, on success.

    Raises
    ------
    ValueError
        If any `sftp_address` falls outside the shared destination root, or
        names the root itself.
    Exception
        If the upload or the remote tar extraction fails.
    """
    dest_root = cred["sftp_destination_path"].rstrip("/")  # "" for the server root

    entries: list[tuple[str, str, str]] = []  # (local_path, sftp_address, arcname)
    for local_path, sftp_address in files:
        remote_path = strip_sftp_path(sftp_address, cred)
        if dest_root and not (remote_path == dest_root or remote_path.startswith(dest_root + "/")):
            raise ValueError(
                f"{sftp_address!r} is outside the destination root "
                f"{cred['sftp_destination_path']!r}; bulk archive upload requires "
                "every target under one root."
            )
        arcname = remote_path[len(dest_root) :].lstrip("/")
        if not arcname:
            raise ValueError(f"{sftp_address!r} names the destination root itself, not a file.")
        entries.append((local_path, sftp_address, arcname))

    paths = [local_path for local_path, _addr, _arc in entries]
    total = sum(os.path.getsize(path) for path in paths)
    level = _archive_gzip_level(cred, paths)
    ext = "tar.gz" if level else "tar"
    # A name drawn from the batch, not at random: after a cut, the next call
    # with the same files finds the partial and continues it.
    remote_tar = f"{dest_root}/{_archive_remote_name(entries, level)}"

    with osh.temporary_filename(suffix=f".{ext}", prefix="sftp-helper-bulk") as tar_path:
        _write_archive(tar_path, entries, level)
        # Any failure from here on keeps the remote archive (or its partial)
        # for the next call; only a finished extraction removes it.
        try:
            upload(tar_path, cred, remote_tar, progress=progress)

            # -C extracts straight into target_dir and tar creates missing
            # subdirectories itself. An existing file is replaced.
            target_dir = dest_root or "/"
            # shlex.quote (POSIX shell quoting), not a hand-rolled f'"..."':
            # this command runs through the target's shell, where a bare
            # double-quoted "{...}" still lets $(...) / `...` through.
            flag = "-xzf" if level else "-xf"
            cmd = f"tar {flag} {shlex.quote(remote_tar)} -C {shlex.quote(target_dir)}"
            res = _run_ssh_exec(cred, cmd)
            if res["code"] != 0:
                raise SFTPError(
                    f"Remote tar extraction failed (exit {res['code']}): "
                    f"{res['err'].strip() or res['out'].strip()}"
                )
        except Exception:
            logger.warning(f"Bulk upload stopped; {remote_tar} is kept for the next call to resume")
            raise
        delete(remote_tar, cred)
        logger.info(
            f"Bulk archive upload: {len(entries)} file(s), {total} bytes, "
            f"gzip level {level}, via {os.path.basename(remote_tar)}"
        )

    return {local_path: sftp_address for local_path, sftp_address, _arc in entries}


def upload_many(
    files: list[tuple[str, str]],
    cred: dict,
    *,
    retries: int = 3,
    archive: bool | None = None,
    overwrite: bool = True,
    resume: bool = True,
    progress: bool = True,
) -> dict[str, str]:
    """Upload several files in one bulk operation, archive-accelerated when possible.

    Every SFTP command in this package pays a fresh SSH handshake unless
    ControlMaster reuse kicks in (see :func:`_control_path`); on a server
    that also accepts exec, this collapses N file transfers into one tar.gz
    upload plus one remote extraction — the biggest possible win, since it avoids
    even the reduced per-file overhead ControlMaster leaves behind (one
    `put` conversation, one directory-creation round trip, one publish-rename
    per file). :func:`_probe_exec` detects that capability up front; a
    server that does not have it (most SFTP-only hosting accounts) falls
    back to the ordinary per-file :func:`upload` loop, unaffected, since
    ControlMaster reuse still applies there.

    Parameters
    ----------
    files : list of (str, str)
        ``(local_path, sftp_address)`` pairs to upload.
    cred : dict
        Credentials dict.
    retries : int, optional
        Forwarded to :func:`upload` for the per-file fallback path (the
        archive path has its own upload+extract retry-free flow — a failure
        there falls all the way back to per-file, which does retry).
    archive : bool or None, optional
        Force the archive path (``True``), force the per-file path
        (``False``), or auto-detect via :func:`_probe_exec` (``None``,
        default). Ignored (treated as ``False``) when `overwrite` is
        ``False`` — see below.
    overwrite : bool, optional
        Re-upload every file unconditionally (default ``True``). Set
        ``False`` to skip files already present with a matching size —
        turning a repeat call into an incremental sync. This *forces the
        per-file path* regardless of `archive`: the archive path packs and
        extracts the whole batch in one shot with no per-entry stat, so it
        has no way to honour a per-file skip.
    resume, progress
        Forwarded to :func:`upload` for a file the per-file path hands over.
        The per-file path itself (:mod:`sftp_helper.batch_upload`) sends each
        file in two ``sftp`` calls, checks each directory once per call and
        shows no byte bar, whose polling would cost one stat per tick.

    Returns
    -------
    dict of str to str
        ``{local_path: sftp_address}`` for every file.
    """
    if not files:
        return {}

    # One file gains nothing from an archive: it costs an exec round trip more.
    use_archive = (
        False
        if not overwrite or len(files) < 2
        else (_probe_exec(cred) if archive is None else archive)
    )
    if use_archive:
        try:
            return _upload_many_archive(files, cred, progress=progress)
        except Exception as exc:  # noqa: BLE001 — degrade to the always-available path
            logger.warning(f"Bulk archive upload failed ({exc}); falling back to per-file upload.")

    return _upload_each(
        files, cred, retries=retries, overwrite=overwrite, resume=resume, progress=progress
    )


def _upload_each(files: list[tuple[str, str]], cred: dict, **options) -> dict[str, str]:
    """Per-file path of :func:`upload_many`: two ``sftp`` calls per file.

    See :mod:`sftp_helper.batch_upload`, imported here because it builds on
    this module's own helpers.
    """
    from .batch_upload import upload_each

    return upload_each(files, cred, **options)


def download(
    sftp_address: str,
    cred: dict,
    local_path: str = "",
    *,
    retries: int = 3,
    sha256: str | None = None,
    overwrite: bool = True,
    resume: bool = True,
    progress: bool = True,
) -> str:
    """
    Download a remote SFTP file (or directory) to ``local_path``: resumable, retried, atomic, verified.

    If `sftp_address` is a remote directory, every file under it is
    downloaded (recursively) via :func:`download_many` instead — see
    :func:`_download_folder`. `sha256` is meaningless there (there is no
    single file to verify) and must be left ``None``; the return value is
    `local_path` itself rather than a single file's local path.

    Mirrors ``os_helper.download_file``'s design exactly, on the SFTP side
    (single-file case): bytes land in a ``<local_path>.part`` sidecar via
    ``reget`` (OpenSSH's resume-download command), retried with exponential
    backoff — each retry continuing rather than restarting — and only
    ``os.replace``-d onto ``local_path`` once size-verified (and, if
    ``sha256`` is given, content-verified too). See :func:`_download_resumable`
    for the full design.

    Parameters
    ----------
    sftp_address : str
        Full ``sftp://`` address or a plain remote path (file or directory)
        to fetch.
    cred : dict
        Credentials dict.
    local_path : str, optional
        Destination on the local disk. Defaults to the remote basename.
    retries : int, optional
        Extra attempts on a failed or size-mismatched transfer, with
        exponential backoff (default ``3``, so up to four tries total). Each
        retry resumes rather than restarts.
    sha256 : str or None, optional
        Expected lowercase hex SHA-256. When given, the finished file is
        verified and a mismatch raises :class:`ValueError` (the bad sidecar
        is discarded). Only valid for a single-file download.
    overwrite : bool, optional
        Re-download even if ``local_path`` already exists (default ``True``,
        matching this function's historical behaviour). Set ``False`` to
        reuse a complete destination without re-downloading — its digest is
        re-checked when ``sha256`` is given. Ignored for a folder download.
    resume : bool, optional
        Continue a partial ``.part`` sidecar (default ``True``). Set
        ``False`` to discard any existing partial and download from
        scratch.
    progress : bool, optional
        Show a bar on an interactive terminal (default ``True``). Set
        ``False`` to suppress it even on a TTY (e.g. to keep a bulk loop's
        output to one summary line instead of N bars).

    Returns
    -------
    str
        The local path of the downloaded file, or `local_path` itself for a
        folder download.

    Raises
    ------
    ValueError
        If ``sha256`` is given and the finished file's digest does not
        match, or if ``sha256`` is given for a directory `sftp_address`.
    Exception
        If every attempt fails. On total failure the ``.part`` sidecar is
        left in place so a later call to :func:`download` for the same
        destination resumes instead of starting over.
    """
    remote_path = strip_sftp_path(sftp_address, cred)
    # No local destination given: mirror the remote file name into the CWD.
    if osh.emptystring(local_path):
        local_path = remote_path.split("/")[-1]

    # Purely local, zero-round-trip fast path: an already-complete destination
    # needs no server contact at all — checked before the directory probe
    # below (also a round trip) so this optimization still holds even when
    # `sftp_address` happens to be a directory.
    if not overwrite and osh.file_exists(local_path):
        if sha256 is None or osh.sha256_file(local_path) == sha256.lower():
            logger.info(f"'{local_path}' already present; skipping (pass overwrite=True to force)")
            return local_path
        logger.warning(f"'{local_path}' exists but sha256 mismatch; re-downloading")

    if remote_dir_exist(sftp_address, cred):
        if sha256 is not None:
            raise ValueError(
                "sha256 is only meaningful for a single-file download, not a directory."
            )
        return _download_folder(
            sftp_address,
            cred,
            local_path,
            retries=retries,
            overwrite=overwrite,
            resume=resume,
            progress=progress,
        )

    # The per-file path must create the destination's parent itself, like the
    # archive path of download_many already does: without it, a batch into a
    # fresh tree failed on every file ("Download failed after 4 attempt(s)").
    parent = os.path.dirname(local_path)
    if parent:
        osh.make_directory(parent)

    try:
        _download_resumable(
            cred,
            remote_path,
            local_path,
            desc=os.path.basename(local_path),
            retries=retries,
            sha256=sha256,
            resume=resume,
            progress=progress,
        )
        # Assert the file actually materialized before reporting success.
        osh.checkfile(local_path, msg=f"Download failed for {sftp_address}")
        logger.info(f"Download successful: {sftp_address} -> {local_path}")
        return local_path
    except ValueError:
        # A sha256 mismatch is a distinct, actionable failure (matches
        # os_helper.download_file's contract) — let it propagate as-is
        # rather than blurring it into the generic wrapped Exception below.
        raise
    except SFTPConnectionError:
        raise  # one level of message, and the type the caller can catch
    except Exception as err:
        raise SFTPError(
            f"Download failed:\n\t{sftp_address}\n\t->{local_path}.\nError:\n\t{err}"
        ) from err


def _download_folder(
    sftp_address: str,
    cred: dict,
    local_path: str,
    *,
    retries: int = 3,
    overwrite: bool = True,
    resume: bool = True,
    progress: bool = True,
) -> str:
    """Download every file under a remote directory (recursively) via :func:`download_many`.

    The directory counterpart to :func:`download`'s single-file path: lists
    `sftp_address` recursively via :func:`list_dir` and hands the whole
    batch to :func:`download_many` in one call, so a server that accepts
    exec gets the archive-accelerated path for free.

    Parameters
    ----------
    sftp_address : str
        Remote directory to download (recursively). Full ``sftp://``
        address or a plain remote path.
    cred : dict
        Credentials dict.
    local_path : str
        Local destination directory. When empty, defaults to the remote
        directory's basename in the current working directory.
    retries, overwrite, resume, progress
        Forwarded to :func:`download_many` (see its docstring — `overwrite`,
        in particular, turns a repeat call into an incremental sync that
        skips files already present locally with a matching size).

    Returns
    -------
    str
        The resolved `local_path`, once every file has landed under it.

    Raises
    ------
    Exception
        If any file fails to download — see :func:`download_many`.
    """
    remote_root = strip_sftp_path(sftp_address, cred)
    if osh.emptystring(local_path):
        local_path = remote_root.rsplit("/", 1)[-1] or remote_root

    rel_paths = list_dir(sftp_address, cred, recursive=True)
    osh.make_directory(local_path)
    if not rel_paths:
        logger.warning(f"Download skipped: '{sftp_address}' has no files to download.")
        return local_path

    files = [
        (f"{remote_root}/{rel}", os.path.join(local_path, *rel.split("/"))) for rel in rel_paths
    ]
    download_many(
        files, cred, retries=retries, overwrite=overwrite, resume=resume, progress=progress
    )
    logger.info(
        f"Download successful (folder): {sftp_address} -> {local_path} ({len(files)} file(s))"
    )
    return local_path


def _command_batches(arcnames: list[str], *, limit: int = _MAX_REMOTE_COMMAND) -> list[list[str]]:
    """Split ``arcnames`` so each quoted list stays under ``limit`` characters.

    Parameters
    ----------
    arcnames : list of str
        Names to pass on one remote command line.
    limit : int, optional
        Characters per batch, :data:`_MAX_REMOTE_COMMAND` by default; a
        command that names each file several times passes a fraction of it.

    Returns
    -------
    list of list of str
        The names, in order, cut into batches.
    """
    batches: list[list[str]] = []
    current: list[str] = []
    length = 0
    for arc in arcnames:
        cost = len(shlex.quote(arc)) + 1
        if current and length + cost > limit:
            batches.append(current)
            current, length = [], 0
        current.append(arc)
        length += cost
    if current:
        batches.append(current)
    return batches


def _unpack_wanted(tar_path: str, wanted: dict[str, list[str]]) -> None:
    """Write each wanted member of ``tar_path`` to its local path(s), nothing else.

    Only members whose name is a key of ``wanted`` and that are regular
    files are read; the bytes go to ``<local_path>.part`` and are renamed
    into place once complete, like :func:`download`. Nothing is ever written
    to a path the archive names, so a hostile member name cannot escape.
    Modes follow Python's ``data`` extraction filter (PEP 706): owner read
    and write added, setuid, setgid, sticky and group/other write removed;
    the remote mtime is kept, as ``get -p`` keeps it.

    Raises
    ------
    Exception
        If a wanted file is absent from the archive.
    """
    seen: set[str] = set()
    with tarfile.open(tar_path) as tf:  # mode "r": gzip or plain, detected
        for member in tf:
            targets = wanted.get(member.name)
            if targets is None or not member.isfile():
                continue
            source = tf.extractfile(member)
            mode = (member.mode & 0o755) | 0o600
            for local_path in targets:
                parent = os.path.dirname(local_path)
                if parent:
                    osh.make_directory(parent)
                part = local_path + ".part"
                source.seek(0)
                with open(part, "wb") as out:
                    shutil.copyfileobj(source, out, 1 << 20)
                os.chmod(part, mode)
                os.utime(part, (member.mtime, member.mtime))
                os.replace(part, local_path)
            seen.add(member.name)
    missing = sorted(set(wanted) - seen)
    if missing:
        raise SFTPError(f"Bulk archive is missing {len(missing)} file(s), first: /{missing[0]}")


def _remote_archive_script(remote_tar: str, batch: list[str], level: int) -> str:
    """The ``sh`` script that reuses a kept archive of ``batch`` or builds it anew.

    A kept archive is reused only when every file still exists and none is
    newer than it (``find -newer``); otherwise it is rebuilt under a
    temporary name (``$$``, the shell's pid, so two callers never write the
    same file) and moved onto ``remote_tar`` in one step. The script prints
    ``reuse`` or ``built``.

    Parameters
    ----------
    remote_tar : str
        Absolute remote path of the archive.
    batch : list of str
        Remote paths without their leading ``/``.
    level : int
        Gzip level, ``0`` for a plain tar.

    Returns
    -------
    str
        The script, to run as ``sh -c <script>``.
    """
    names = " ".join(shlex.quote(arc) for arc in batch)
    # "./name" keeps a name that starts with "-" from reading as an option of
    # find, which BusyBox's find takes no "--" for.
    probes = " ".join(shlex.quote(f"./{arc}") for arc in batch)
    target = shlex.quote(remote_tar)
    # gzip runs as a second step joined by &&: POSIX sh has no pipefail, and a
    # `tar | gzip` pipe would hide tar's exit.
    finish = f'gzip -{level} "$B" && mv -f "$B.gz" "$T"' if level else 'mv -f "$B" "$T"'
    return (
        f"cd / || exit 1; T={target}; "
        f'if [ -f "$T" ] && new=$(find {probes} -newer "$T" -print 2>/dev/null) '
        '&& [ -z "$new" ]; then echo reuse; '
        f'else B="$T.$$" && rm -f "$B" "$B.gz" && tar -cf "$B" -- {names} '
        f"&& {finish} && echo built; fi"
    )


def _download_many_archive(
    files: list[tuple[str, str]], cred: dict, *, progress: bool = True
) -> dict[str, str]:
    """Bulk-download via one remote ``tar -c`` (gzipped when it pays) -> one ``get`` -> local unpack.

    Only called by :func:`download_many` after :func:`_probe_exec` has
    confirmed the server accepts exec. The mirror image of
    :func:`_upload_many_archive`: the remote ``tar`` reads every file in
    place (relative names from ``/``, no staging copy, so no extra disk on
    the server), compresses it with ``gzip -1`` or ``gzip -6`` when SSH
    compression is off and the measured throughput says it pays
    (:func:`_archive_gzip_level`), and the archive comes back in one
    ``get``. Each file then goes straight to its requested `local_path`,
    which may sit anywhere on the local disk.

    The archive is named after the batch, on the server and locally, and is
    kept when the download or the unpack fails. The next call with the same
    files reuses the server's archive when no file changed since it was
    built (see :func:`_remote_archive_script`), then resumes the local
    ``.part`` that :func:`download` left. A finished unpack removes both.
    ``find -newer`` compares whole seconds on some systems: a file rewritten
    within the second its archive was built goes unseen.

    A batch whose remote command would exceed :data:`_MAX_REMOTE_COMMAND`
    is split into several archives.

    Parameters
    ----------
    files : list of (str, str)
        ``(sftp_address, local_path)`` pairs, mirroring :func:`download`.
    cred : dict
        Credentials dict.
    progress : bool, optional
        Bar for the archive's own download (default ``True``).

    Returns
    -------
    dict of str to str
        ``{sftp_address: local_path}`` for every file, on success.

    Raises
    ------
    Exception
        If the remote archiving, the download, or the local unpack fails.
    """
    wanted: dict[str, list[str]] = {}
    for sftp_address, local_path in files:
        arcname = strip_sftp_path(sftp_address, cred).lstrip("/")
        wanted.setdefault(arcname, []).append(local_path)

    level = _archive_gzip_level(cred)
    suffix = ".tar.gz" if level else ".tar"
    dest_root = cred["sftp_destination_path"].rstrip("/")
    # Each name appears twice in the script (find, then tar), quoted again
    # by sh -c: a third of the limit keeps the whole command under it.
    for batch in _command_batches(sorted(wanted), limit=_MAX_REMOTE_COMMAND // 3):
        # Named after the batch, so the next call with the same files finds
        # both the server's archive and the local .part.
        digest = hashlib.sha256(f"{_ARCHIVE_FORMAT}|{level}|".encode())
        digest.update("\0".join(batch).encode())
        name = f"sftp-helper-bulk-{digest.hexdigest()[:32]}{suffix}"
        remote_tar = f"{dest_root}/{name}"
        local_tar = os.path.join(tempfile.gettempdir(), name)

        res = _run_ssh_exec(
            cred, f"sh -c {shlex.quote(_remote_archive_script(remote_tar, batch, level))}"
        )
        if res["code"] != 0:
            raise SFTPError(
                f"Remote archive staging/tar failed (exit {res['code']}): "
                f"{res['err'].strip() or res['out'].strip()}"
            )
        # Any failure from here keeps both archives for the next call.
        try:
            download(remote_tar, cred, local_tar, progress=progress)
            _unpack_wanted(local_tar, {arc: wanted[arc] for arc in batch})
        except Exception:
            logger.warning(
                f"Bulk download stopped; {remote_tar} is kept for the next call to resume"
            )
            raise
        _drop_local(local_tar)
        cleanup = _run_ssh_exec(cred, f"rm -f {shlex.quote(remote_tar)}")
        if cleanup["code"] != 0:
            logger.warning(
                f"Failed to remove remote archive {remote_tar}: {cleanup['err'].strip()}"
            )
        logger.info(
            f"Bulk archive download: {len(batch)} file(s), gzip level {level}, "
            f"archive {res['out'].strip() or 'built'}"
        )

    return dict(files)


def download_many(
    files: list[tuple[str, str]],
    cred: dict,
    *,
    retries: int = 3,
    archive: bool | None = None,
    overwrite: bool = True,
    resume: bool = True,
    progress: bool = True,
) -> dict[str, str]:
    """Download several files in one bulk operation, archive-accelerated when possible.

    The download-side mirror of :func:`upload_many`: on a server that also
    accepts exec, this collapses N downloads into one remote stage+tar, one
    ``get``, and one local extraction — avoiding even the reduced per-file
    overhead ControlMaster reuse leaves behind (one `get` conversation per
    file otherwise). :func:`_probe_exec` detects that capability up front; a
    server without it (most SFTP-only hosting accounts) falls back to the
    ordinary per-file :func:`download` loop, unaffected, since ControlMaster
    reuse still applies there.

    Parameters
    ----------
    files : list of (str, str)
        ``(sftp_address, local_path)`` pairs to download — mirrors
        :func:`download`'s own argument order.
    cred : dict
        Credentials dict.
    retries : int, optional
        Forwarded to :func:`download` for the per-file fallback path (the
        archive path has its own stage+tar+get+extract flow — a failure
        there falls all the way back to per-file, which does retry).
    archive : bool or None, optional
        Force the archive path (``True``), force the per-file path
        (``False``), or auto-detect via :func:`_probe_exec` (``None``,
        default). Ignored (treated as ``False``) when `overwrite` is
        ``False`` — see below.
    overwrite : bool, optional
        Re-download every file unconditionally (default ``True``). Set
        ``False`` to skip files already present locally — turning a repeat
        call into an incremental sync. This *forces the per-file path*
        regardless of `archive`: the archive path downloads and extracts the
        whole batch in one shot with no per-entry check, so it has no way to
        honour a per-file skip.
    resume, progress
        Forwarded to :func:`download` for the per-file fallback path.

    Returns
    -------
    dict of str to str
        ``{sftp_address: local_path}`` for every file.
    """
    if not files:
        return {}

    # One file gains nothing from an archive: it costs an exec round trip more.
    use_archive = (
        False
        if not overwrite or len(files) < 2
        else (_probe_exec(cred) if archive is None else archive)
    )
    if use_archive:
        try:
            return _download_many_archive(files, cred, progress=progress)
        except Exception as exc:  # noqa: BLE001 — degrade to the always-available path
            logger.warning(
                f"Bulk archive download failed ({exc}); falling back to per-file download."
            )

    results: dict[str, str] = {}
    for sftp_address, local_path in files:
        results[sftp_address] = download(
            sftp_address,
            cred,
            local_path,
            retries=retries,
            overwrite=overwrite,
            resume=resume,
            progress=progress,
        )
    return results


@contextmanager
def remote_tempfile(
    cred: dict,
    ext: str = "",
    subdir: str = "",
) -> Iterator[tuple[str, str]]:
    """
    Reserve a unique remote path under ``cred['sftp_destination_path']`` and
    delete it on exit.

    Parameters
    ----------
    cred : dict
        Credentials dict.
    ext : str, optional
        File extension for the reserved name (with or without the leading dot).
    subdir : str, optional
        Subdirectory under ``sftp_destination_path``; created if missing.

    Yields
    ------
    (sftp_address, https_url)
        The reserved remote location -- the file does *not* exist yet; the
        caller is expected to upload to it (or skip entirely, in which case
        cleanup is a no-op).

    Cleanup
    -------
    The remote file is deleted in ``finally``. Cleanup failures re-raise only
    if no other exception is already propagating; otherwise they are logged
    so the original error survives.

    Example
    -------
    >>> with remote_tempfile(cred, ext="txt") as (addr, url):
    ...     upload("local.txt", cred, addr)
    ...     assert osh.is_working_url(url)
    """
    # 128 bits of randomness makes an accidental collision on the reserved
    # name effectively impossible, so two concurrent callers never clash.
    name = osh.random_name(size=32)
    if not osh.emptystring(ext):
        # Accept both "txt" and ".txt" from callers.
        name = f"{name}.{ext.lstrip('.')}"

    # Build the remote and HTTPS bases in lock-step so the returned address and
    # URL always point at the same object.
    base_remote = cred["sftp_destination_path"].rstrip("/")
    base_https = cred["sftp_https"].rstrip("/")
    if not osh.emptystring(subdir):
        # A subdir must exist server-side before we hand out a path under it,
        # otherwise the caller's upload would fail on a missing parent.
        clean_sub = subdir.strip("/")
        base_remote = f"{base_remote}/{clean_sub}"
        base_https = f"{base_https}/{clean_sub}"
        make_remote_directory(base_remote, cred)

    sftp_address = f"{base_remote}/{name}"
    url = f"{base_https}/{name}"

    try:
        # Hand the reserved coordinates to the caller. The file does not exist
        # yet — the caller is expected to upload to it inside the block.
        yield sftp_address, url
    except BaseException:
        # An error is propagating out of the with-block. Attempt cleanup, but
        # never let a cleanup failure mask the original exception: log it and
        # re-raise the user's error unchanged.
        try:
            delete(sftp_address, cred)
        except Exception as cleanup_err:
            logger.warning(
                f"remote_tempfile cleanup failed for {sftp_address} during error propagation: {cleanup_err}"
            )
        raise
    else:
        # Normal exit: remove the reserved file so it truly behaves like a
        # temporary. A no-op when the caller never uploaded anything.
        delete(sftp_address, cred)
