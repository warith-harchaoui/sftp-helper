"""Tests for sftp_helper.

The module now drives the system OpenSSH ``sftp`` client through
``os_helper.system``. Instead of a live server, we monkeypatch
``os_helper.system`` with a fake that records the command line and the ``sftp``
batch file it would have run, and returns a programmable ``{"out", "err"}``
result. ``shutil.which`` is patched too so the tests are hermetic regardless of
whether ``sftp`` / ``sshpass`` are installed on the machine running them.

Related scenarios are grouped into one test function per behaviour (rather
than one test per input) so a single read shows the whole picture and a
single failure still pinpoints the exact case via its assertion message or
its position in the function.
"""

import json
import os
import shlex
import tarfile
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
import yaml

import sftp_helper as sftph
from sftp_helper import main as sftph_main
from sftp_helper.transfer_plan import MIN_SAMPLE_BYTES

# ---------------------------------------------------------------------------
# Pure functions
# ---------------------------------------------------------------------------


def test_normalize_path():
    cases = {
        "foo/bar": "/foo/bar",
        "/foo/bar": "/foo/bar",
        "/foo/bar/": "/foo/bar",
        "/foo/bar///": "/foo/bar",
        "/": "/",
        "": "/",
    }
    for raw, expected in cases.items():
        assert sftph.normalize_path(raw) == expected, raw


def test_normalize_path_rejects_unsafe_characters():
    # Every remote-path funnel (normalize_path, and strip_sftp_path which
    # calls it) must reject characters that could break out of an sftp -b
    # batch command's quoting: a bare '"' breaks the quoted argument, '\n'/
    # '\r' inject an extra batch-file line (including OpenSSH sftp's local
    # shell escape, "!command"), and '\x00' can't occur in a real path.
    for unsafe in ('/foo"bar', "/foo\nbar", "/foo\rbar", "/foo\x00bar"):
        with pytest.raises(ValueError):
            sftph.normalize_path(unsafe)
    cred = {"sftp_host": "example.com"}
    with pytest.raises(ValueError):
        sftph.strip_sftp_path("sftp://example.com/foo\nbar", cred)


def test_strip_sftp_path():
    cred = {"sftp_host": "example.com"}
    assert sftph.strip_sftp_path("sftp://example.com/folder/file.txt", cred) == "/folder/file.txt"
    assert sftph.strip_sftp_path("example.com/folder/file.txt", cred) == "/folder/file.txt"
    # Idempotent: re-stripping an already-stripped path changes nothing.
    once = sftph.strip_sftp_path("/folder/file.txt", cred)
    twice = sftph.strip_sftp_path(once, cred)
    assert once == twice == "/folder/file.txt"


def test_strip_sftp_path_removes_only_a_leading_host():
    # The host is an authority, not a substring: it is removed only where an
    # address can carry one (the head), never from inside the path, and the
    # user / port that may surround it go with it.
    cred = {"sftp_host": "sftp.example.com"}
    cases = {
        # Bare paths are left alone, even when a directory bears the host name.
        "/www/sftp.example.com/a.txt": "/www/sftp.example.com/a.txt",
        "/sftp.example.com/a.txt": "/sftp.example.com/a.txt",
        "www/a.txt": "/www/a.txt",
        "/": "/",
        # Full URLs: user, port and host all belong to the authority.
        "sftp://sftp.example.com/a.txt": "/a.txt",
        "sftp://sftp.example.com:2222/a.txt": "/a.txt",
        "sftp://alice@sftp.example.com:2222/a.txt": "/a.txt",
        "SFTP://sftp.example.com/a.txt": "/a.txt",
        "sftp://sftp.example.com": "/",
        "sftp://sftp.example.com/www/sftp.example.com/a.txt": "/www/sftp.example.com/a.txt",
        # Host without the scheme, at the head only.
        "sftp.example.com/a.txt": "/a.txt",
        "sftp.example.com:2222/a.txt": "/a.txt",
        "alice@sftp.example.com/a.txt": "/a.txt",
        "sftp.example.com": "/",
        # A name that merely starts like the host is a directory, not the host.
        "sftp.example.community/a.txt": "/sftp.example.community/a.txt",
    }
    for raw, expected in cases.items():
        assert sftph.strip_sftp_path(raw, cred) == expected, raw
    # A host configured with its scheme is matched all the same.
    with_scheme = {"sftp_host": "sftp://sftp.example.com"}
    assert sftph.strip_sftp_path("sftp.example.com:2222/a.txt", with_scheme) == "/a.txt"
    assert (
        sftph.strip_sftp_path("/www/sftp.example.com/a", with_scheme) == "/www/sftp.example.com/a"
    )


# ---------------------------------------------------------------------------
# credentials() loader
# ---------------------------------------------------------------------------

# A full config (every key). host/login/https are required; the rest optional.
CRED_KEYS = {
    "sftp_host": "sftp.example.com",
    "sftp_login": "alice",
    "sftp_https": "https://example.com/uploads",
    "sftp_key": "~/.ssh/id_ed25519",
    "sftp_destination_path": "/var/www/uploads",
}


def test_credentials_from_file(tmp_path):
    for fmt, dump in (
        ("json", lambda p: p.write_text(json.dumps(CRED_KEYS))),
        ("yaml", lambda p: p.write_text(yaml.safe_dump(CRED_KEYS))),
    ):
        cfg = tmp_path / f"settings.{fmt}"
        dump(cfg)
        cred = sftph.credentials(str(cfg))
        for k, v in CRED_KEYS.items():
            assert cred[k] == v, f"{fmt}:{k}"


def test_credentials_from_env(monkeypatch, tmp_path):
    for k, v in CRED_KEYS.items():
        monkeypatch.setenv(k.upper(), v)
    # Point at a directory that contains no config so the loader falls back to
    # env; optional keys must be backfilled from the environment too.
    cred = sftph.credentials(str(tmp_path))
    for k, v in CRED_KEYS.items():
        assert cred[k] == v


def test_credentials_required_keys_enforced_and_optional_keys_default(tmp_path):
    """Dropping a *required* key (https) raises; a config with only the
    three required keys still loads, with password/destination path
    falling back to their documented defaults."""
    incomplete = {k: v for k, v in CRED_KEYS.items() if k != "sftp_https"}
    cfg = tmp_path / "settings.json"
    cfg.write_text(json.dumps(incomplete))
    with pytest.raises(RuntimeError):
        sftph.credentials(str(cfg))

    minimal = {
        "sftp_host": "sftp.example.com",
        "sftp_login": "alice",
        "sftp_https": "https://example.com/uploads",
    }
    cfg.write_text(json.dumps(minimal))
    cred = sftph.credentials(str(cfg))
    assert cred["sftp_login"] == "alice"
    assert "sftp_passwd" not in cred or sftph_main.osh.emptystring(cred.get("sftp_passwd"))
    assert cred["sftp_destination_path"] == "/"  # empty/absent -> server root


def test_a_file_without_password_never_takes_the_shell_password(monkeypatch, tmp_path, caplog):
    """A key-auth file for host A next to ``SFTP_PASSWD`` exported for host B:
    host B's password must never reach ``sshpass`` for host A. Optional keys
    come only from the source that supplied the required ones; the ignored
    variable is named in one warning, its value never."""
    secret = "host-b-password-do-not-leak"
    monkeypatch.setenv("SFTP_PASSWD", secret)
    monkeypatch.setenv("SFTP_PORT", "2222")
    cfg = tmp_path / "settings.yaml"
    cfg.write_text(
        yaml.safe_dump(
            {
                "sftp_host": "host-a.example.com",
                "sftp_login": "alice",
                "sftp_https": "https://host-a.example.com",
                "sftp_key": "~/.ssh/id_ed25519.pub",
            }
        )
    )
    with caplog.at_level("WARNING", logger="sftp_helper.main"):
        cred = sftph.credentials(str(cfg))
    assert "sftp_passwd" not in cred
    assert "sftp_port" not in cred
    assert sftph_main._password_prefix(cred) == ([], {}, False)
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1, warnings
    assert "SFTP_PASSWD" in warnings[0] and "SFTP_PORT" in warnings[0]
    assert secret not in caplog.text

    # The environment still supplies optional keys when it supplied the
    # required ones too.
    for k, v in CRED_KEYS.items():
        monkeypatch.setenv(k.upper(), v)
    cred = sftph.credentials(str(tmp_path / "absent"))
    assert cred["sftp_passwd"] == secret


# ---------------------------------------------------------------------------
# Fake ``sftp`` backend
# ---------------------------------------------------------------------------


@pytest.fixture
def sftp(monkeypatch):
    """Patch ``_system`` + ``shutil.which`` and record what would have run.

    ``_system`` is the direct-subprocess runner; the fake returns
    ``(returncode, stdout, stderr)`` so tests exercise the same exit-code-based
    logic the real code uses.

    Returns a handle with:
      * ``.calls`` — one SimpleNamespace per invocation (``argv``, ``batch``,
        ``sshpass`` env passed to the call).
      * ``.push(code=..., out=..., err=...)`` — queue a result for the next
        call. A queued ``err`` with no explicit ``code`` defaults to a non-zero
        exit (so "not found" / connection errors read as failures); calls past
        the queue get a clean success ``(0, "", "")``.
      * ``.enable_sshpass()`` / ``.hide_sftp()`` — toggle binary availability.
    """
    calls = []
    results = []
    which = {"sftp": "/usr/bin/sftp", "sshpass": None}

    def fake_system(argv, env):
        batch = None
        if "-b" in argv:
            batch_path = argv[argv.index("-b") + 1]
            with open(batch_path) as fh:
                batch = fh.read()
            # Emulate ``get``/``reget`` materializing the local (part) file so
            # downstream checks succeed, exactly as a real transfer would.
            for line in batch.splitlines():
                cmd = line.lstrip("-").split(maxsplit=1)[0] if line.lstrip("-") else ""
                if cmd in ("get", "reget"):
                    local = shlex.split(line)[-1]
                    open(local, "w").close()
        calls.append(SimpleNamespace(argv=argv, batch=batch, sshpass=env.get("SSHPASS")))
        res = results.pop(0) if results else {}
        code = res.get("code", 1 if res.get("err") else 0)
        return code, res.get("out", ""), res.get("err", "")

    def fake_which(name):
        return which.get(name)

    monkeypatch.setattr(sftph_main, "_system", fake_system)
    monkeypatch.setattr(sftph_main.shutil, "which", fake_which)
    # Retry backoff (`_upload_resumable` / `_download_resumable`) is real
    # `time.sleep` in production; tests exercise the retry loop without
    # actually waiting.
    monkeypatch.setattr(sftph_main.time, "sleep", lambda _seconds: None)

    return SimpleNamespace(
        calls=calls,
        push=lambda **kw: results.append(kw),
        enable_sshpass=lambda: which.__setitem__("sshpass", "/usr/bin/sshpass"),
        hide_sftp=lambda: which.__setitem__("sftp", None),
    )


@pytest.fixture
def cred():
    return {
        "sftp_host": "sftp.example.com",
        "sftp_login": "alice",
        "sftp_https": "https://example.com/uploads",
        "sftp_destination_path": "/var/www/uploads",
        "sftp_key": "~/.ssh/id_ed25519",
        "sftp_port": "22",
    }


# ---------------------------------------------------------------------------
# Command construction (auth, host-key policy, port, key, sshpass, binary)
# ---------------------------------------------------------------------------


def test_command_reflects_credentials(sftp, cred, tmp_path):
    """argv construction across the cred fields that shape it, one call each."""
    sftph.remote_file_exists("/folder/x.txt", cred)
    argv = sftp.calls[0].argv
    assert argv[0] == "sftp"
    assert "-i" in argv and argv[argv.index("-i") + 1] == os.path.expanduser("~/.ssh/id_ed25519")
    assert "-P" in argv and argv[argv.index("-P") + 1] == "22"
    assert "BatchMode=yes" in argv
    assert "StrictHostKeyChecking=yes" in argv
    assert f"{cred['sftp_login']}@{cred['sftp_host']}" in argv
    assert "sshpass" not in argv

    cred["sftp_port"] = "2022"
    sftph.remote_file_exists("/folder/x.txt", cred)
    assert sftp.calls[-1].argv[sftp.calls[-1].argv.index("-P") + 1] == "2022"

    cred.pop("sftp_key")
    sftph.remote_file_exists("/folder/x.txt", cred)
    assert "-i" not in sftp.calls[-1].argv

    extra = tmp_path / "known_hosts"
    extra.write_text("")
    cred["sftp_known_hosts"] = str(extra)
    sftph.remote_file_exists("/folder/x.txt", cred)
    ukh = [a for a in sftp.calls[-1].argv if a.startswith("UserKnownHostsFile=")]
    assert ukh and str(extra) in ukh[0]


def test_password_without_sshpass_raises_with_os_specific_hint(sftp, cred, monkeypatch):
    cred["sftp_passwd"] = "secret"
    # sshpass is unavailable by default in the fixture; the base message
    # always names it, so `match="sshpass"` holds regardless of platform —
    # the (None) case exercises the real, un-mocked test-runner platform.
    for system, expected in [
        (None, "sshpass"),
        ("Darwin", "macOS:"),
        ("Linux", "Linux:"),
        ("Windows", "Windows:"),
        ("FreeBSD", "Install 'sshpass'"),  # unrecognized platform -> generic fallback
    ]:
        if system is not None:
            monkeypatch.setattr("platform.system", lambda system=system: system)
        with pytest.raises(Exception, match=expected):
            sftph.remote_file_exists("/folder/x.txt", cred)


def test_missing_sftp_binary_raises_with_os_specific_hint(sftp, cred, monkeypatch):
    sftp.hide_sftp()
    with pytest.raises(Exception, match="sftp"):
        sftph.remote_file_exists("/folder/x.txt", cred)  # real test-runner platform

    monkeypatch.setattr("platform.system", lambda: "Windows")
    with pytest.raises(Exception, match="OpenSSH Client"):
        sftph.remote_file_exists("/folder/x.txt", cred)


def test_password_with_sshpass_uses_it(sftp, cred):
    cred["sftp_passwd"] = "secret"
    sftp.enable_sshpass()
    sftph.remote_file_exists("/folder/x.txt", cred)
    call = sftp.calls[0]
    assert call.argv[0] == "sshpass"
    assert "-e" in call.argv
    assert "BatchMode=no" in call.argv
    # The password is passed via the environment (SSHPASS), never in the argv.
    assert call.sshpass == "secret"
    assert "secret" not in " ".join(call.argv)
    assert os.environ.get("SSHPASS") is None


def test_password_auth_sends_the_password_once(sftp, cred):
    # OpenSSH asks three times by default and sshpass answers every prompt, so
    # one refused call would cost three failed logins against fail2ban.
    cred["sftp_passwd"] = "secret"
    sftp.enable_sshpass()
    sftph.remote_file_exists("/folder/x.txt", cred)
    assert "NumberOfPasswordPrompts=1" in sftp.calls[0].argv


def test_key_auth_leaves_password_prompts_alone(sftp, cred):
    sftph.remote_file_exists("/folder/x.txt", cred)
    assert "NumberOfPasswordPrompts=1" not in sftp.calls[0].argv


# ---------------------------------------------------------------------------
# Existence / directory probes
# ---------------------------------------------------------------------------


def test_remote_file_exists(sftp, cred, monkeypatch):
    # No throttling retries here: a refusal after a success would be retried
    # (see test_pacing.py); this test is about a refusal that stays refused.
    monkeypatch.setattr(sftph_main, "_REFUSAL_RETRIES", 0)
    assert sftph.remote_file_exists("/folder/x.txt", cred) is True
    assert 'ls "/folder/x.txt"' in sftp.calls[0].batch

    sftp.push(err="Can't ls: /folder/x.txt: No such file or directory")
    assert sftph.remote_file_exists("/folder/x.txt", cred) is False

    # A connection/auth failure is not a "missing file" — it must raise,
    # not silently read as False.
    sftp.push(err="alice@sftp.example.com: Permission denied (publickey).")
    with pytest.raises(Exception, match="Permission denied|reach"):
        sftph.remote_file_exists("/folder/x.txt", cred)


def test_remote_dir_exist(sftp, cred):
    assert sftph.remote_dir_exist("/srv/uploads", cred) is True
    assert 'cd "/srv/uploads"' in sftp.calls[0].batch

    sftp.push(err="Couldn't canonicalize: Not a directory")
    assert sftph.remote_dir_exist("/srv/uploads", cred) is False


# ---------------------------------------------------------------------------
# list_dir
# ---------------------------------------------------------------------------


def test_list_dir_flat(sftp, cred):
    sftp.push(out="a.txt\nb.txt\nsub\n")
    entries = sftph.list_dir("/srv/uploads", cred)
    assert entries == ["a.txt", "b.txt", "sub"]
    assert 'ls -1 "/srv/uploads"' in sftp.calls[0].batch

    sftp.push(out="")
    assert sftph.list_dir("/srv/uploads", cred) == []


def test_list_dir_drops_batch_echo_and_full_paths(sftp, cred):
    # Batch mode echoes the command, and some servers (Gandi) list full paths.
    sftp.push(out='sftp> ls -1 "/srv/uploads"\n/srv/uploads/a.txt\n/srv/uploads/sub\n')
    assert sftph.list_dir("/srv/uploads", cred) == ["a.txt", "sub"]


def test_list_dir_leaves_dotfiles_out_by_default(sftp, cred):
    # `ls -1` without -a: the default stays the same as the local folder walk.
    sftp.push(out="a.txt\n")
    assert sftph.list_dir("/srv/site", cred) == ["a.txt"]
    assert 'ls -1 "/srv/site"' in sftp.calls[0].batch


def test_list_dir_hidden_lists_dotfiles(sftp, cred):
    # A deploy script asked list_dir whether .htaccess was online, got no, and
    # replaced it without a backup. hidden=True asks `ls -1a`; `.` and `..`
    # are not entries.
    sftp.push(out=".\n..\n.htaccess\n.well-known\na.txt\n")
    assert sftph.list_dir("/srv/site", cred, hidden=True) == [".htaccess", ".well-known", "a.txt"]
    assert 'ls -1a "/srv/site"' in sftp.calls[0].batch


def test_list_dir_hidden_drops_dot_entries_given_as_full_paths(sftp, cred):
    # Gandi answers with full paths: "/srv/site/." must not become an entry.
    site = "/srv/site"
    sftp.push(out="".join(f"{site}/{n}\n" for n in (".", "..", ".htaccess")))
    assert sftph.list_dir(site, cred, hidden=True) == [".htaccess"]


def test_list_dir_hidden_recursive_walks_hidden_directories(sftp, cred, monkeypatch):
    monkeypatch.setattr(sftph_main, "_sftp_isdir", lambda c, p: p.endswith(".well-known"))
    sftp.push(out=".htaccess\n.well-known\n")  # ls -1a /srv/site
    sftp.push(out="security.txt\n")  # ls -1a /srv/site/.well-known
    entries = sftph.list_dir("/srv/site", cred, recursive=True, hidden=True)
    assert entries == [".htaccess", ".well-known/security.txt"]
    assert 'ls -1a "/srv/site/.well-known"' in sftp.calls[1].batch


def test_list_dir_decodes_octal_escaped_names(sftp, cred):
    # Gandi escapes every non-ASCII byte of a name as \ooo in `ls` output.
    sftp.push(out="Conditions_g\\303\\251n\\303\\251rales.pdf\nplain.txt\n")
    assert sftph.list_dir("/srv/files", cred) == ["Conditions_générales.pdf", "plain.txt"]


def test_download_creates_missing_parent(sftp, cred, tmp_path, monkeypatch):
    target = tmp_path / "deep" / "er" / "f.txt"
    seen = {}

    def fake_resumable(cred_, remote, local, **kw):
        seen["parent_exists"] = os.path.isdir(os.path.dirname(local))
        with open(local, "w") as fh:
            fh.write("x")

    monkeypatch.setattr(sftph.main, "_download_resumable", fake_resumable)
    monkeypatch.setattr(sftph.main, "remote_dir_exist", lambda *a, **k: False)
    assert sftph.download("/srv/f.txt", cred, str(target)) == str(target)
    assert seen["parent_exists"] is True


def test_unknown_host_key_error_explains_the_fix(sftp, cred):
    sftp.push(
        err="No ED25519 host key is known for example.org and you have requested "
        "strict checking.\nHost key verification failed.\nConnection closed",
        code=255,
    )
    with pytest.raises(Exception, match="ssh-keyscan"):
        sftph.list_dir("/srv/uploads", cred)


def test_list_dir_missing_raises(sftp, cred):
    sftp.push(err="Can't ls: /srv/missing: No such file or directory")
    with pytest.raises(Exception, match="No such remote directory"):
        sftph.list_dir("/srv/missing", cred)


def test_list_dir_recursive(sftp, cred):
    # No native recursive `ls` in OpenSSH sftp (its `-r` means reverse-sort,
    # not recurse), so list_dir emulates it: `ls -1` the top, then a `cd`
    # probe per entry to tell files from sub-directories, recursing into the
    # latter. Nested layout: /srv/uploads/{a.txt, sub/{b.txt}}.
    sftp.push(out="a.txt\nsub\n")  # ls -1 /srv/uploads
    sftp.push(err="Couldn't stat: No such file or directory")  # cd a.txt -> not a dir
    sftp.push()  # cd sub -> is a dir
    sftp.push(out="b.txt\n")  # ls -1 /srv/uploads/sub
    sftp.push(err="Couldn't stat: No such file or directory")  # cd sub/b.txt -> not a dir
    assert sftph.list_dir("/srv/uploads", cred, recursive=True) == ["a.txt", "sub/b.txt"]

    # Flat layout: no sub-directories at all.
    sftp.push(out="a.txt\nb.txt\n")
    sftp.push(err="Couldn't stat: No such file or directory")
    sftp.push(err="Couldn't stat: No such file or directory")
    assert sftph.list_dir("/srv/uploads", cred, recursive=True) == ["a.txt", "b.txt"]


# ---------------------------------------------------------------------------
# _parse_ls_long_line
# ---------------------------------------------------------------------------


def test_parse_ls_long_line():
    from datetime import datetime as _dt

    now = _dt(2026, 8, 11, 15, 0)

    row = sftph_main._parse_ls_long_line(
        "-rw-r--r--    1 user     group      1234 Aug 10 10:30 readme.txt", now=now
    )
    assert row == {
        "name": "readme.txt",
        "is_dir": False,
        "size": 1234,
        "mtime": _dt(2026, 8, 10, 10, 30),
    }

    row = sftph_main._parse_ls_long_line(
        "-rw-r--r--    1 user     group      1234 Jan 15  2023 old.txt", now=now
    )
    assert row["mtime"] == _dt(2023, 1, 15, 0, 0), "an explicit year is read as-is, not inferred"

    row = sftph_main._parse_ls_long_line(
        "drwxr-xr-x    3 user     group       512 Aug  5 09:00 sub", now=now
    )
    assert row["is_dir"] is True

    row = sftph_main._parse_ls_long_line(
        "-rw-r--r--    1 user     group      1234 Aug 10 10:30 my file (final).txt", now=now
    )
    assert row["name"] == "my file (final).txt", "a filename containing spaces parses whole"

    row = sftph_main._parse_ls_long_line(
        "-rw-r--r--    1 user     group      1234 Dec 25 10:30 futuredate.txt", now=now
    )
    assert row["mtime"].year == 2025, "a 'recent' date >1 day in the future rolls back a year"

    assert sftph_main._parse_ls_long_line("total 42", now=now) is None
    assert sftph_main._parse_ls_long_line("", now=now) is None

    # Some servers echo the full listed-directory path in front of each
    # entry's name instead of a bare filename; "/" can't be part of a real
    # filename, so the last path component is always the true name.
    row = sftph_main._parse_ls_long_line(
        "drwxr-xr-x  1 u g  512 Aug 10 10:30 /lamp0/web/vhosts/example.com/htdocs/css", now=now
    )
    assert row["name"] == "css"


# ---------------------------------------------------------------------------
# remote_stat / list_dir_stat
# ---------------------------------------------------------------------------


def test_remote_stat(sftp, cred):
    sftp.push(out="-rw-r--r--  1 u g  1234 Aug 10 10:30 x.txt\n")
    result = sftph.remote_stat("/srv/uploads/x.txt", cred)
    assert result is not None
    assert result["size"] == 1234
    assert 'ls -la "/srv/uploads"' in sftp.calls[0].batch

    sftp.push(out="other.txt\n")  # parent listing exists, but not our file
    assert sftph.remote_stat("/srv/uploads/missing.txt", cred) is None


def test_remote_stat_sees_dotfiles(sftp, cred):
    """OpenSSH's `ls` hides names starting with a dot unless given -a, so
    without it `.htaccess` and an upload's own temp file looked absent and
    every upload of a dotfile failed its size check on each retry."""
    sftp.push(
        out=(
            "drwxr-xr-x  3 u g  512 Aug 10 10:30 .\n"
            "drwxr-xr-x  9 u g  512 Aug 10 10:30 ..\n"
            "-rw-r--r--  1 u g   42 Aug 10 10:30 .htaccess\n"
        )
    )
    assert sftph.remote_stat("/srv/uploads/.htaccess", cred)["size"] == 42


def test_list_dir_stat_recursive(sftp, cred):
    sftp.push(
        out="-rw-r--r--  1 u g  100 Aug 10 10:30 a.txt\ndrwxr-xr-x 2 u g 512 Aug 5 09:00 sub\n"
    )
    sftp.push(out="-rw-r--r--  1 u g  200 Aug 9 08:00 b.txt\n")
    tree = sftph.list_dir_stat("/srv/uploads", cred)
    assert set(tree.keys()) == {"a.txt", "sub/b.txt"}
    assert tree["a.txt"]["size"] == 100
    assert tree["sub/b.txt"]["size"] == 200

    # Regression: a server that prints "/srv/uploads/sub" (not "sub") as the
    # directory entry's name must not get that full path re-appended onto
    # the next recursive `ls -l` call (the path-doubling bug this guards).
    sftp.push(out="drwxr-xr-x 2 u g 512 Aug 5 09:00 /srv/uploads/sub\n")
    sftp.push(out="-rw-r--r--  1 u g  200 Aug 9 08:00 /srv/uploads/sub/b.txt\n")
    tree = sftph.list_dir_stat("/srv/uploads", cred)
    assert set(tree.keys()) == {"sub/b.txt"}
    assert 'ls -la "/srv/uploads/sub"' in sftp.calls[-1].batch


def test_list_dir_stat_keeps_hidden_entries_out(sftp, cred):
    """`ls -la` lists `.`, `..` and dotfiles; the walk keeps all three out, as
    list_dir (`ls -1`) and the local folder walk do, so `.` is never walked
    into forever and a sync compares the same files on both sides."""
    sftp.push(
        out=(
            "drwxr-xr-x  3 u g  512 Aug 10 10:30 .\n"
            "drwxr-xr-x  9 u g  512 Aug 10 10:30 ..\n"
            "-rw-r--r--  1 u g   42 Aug 10 10:30 .htaccess\n"
            "drwxr-xr-x  2 u g  512 Aug 10 10:30 .git\n"
            "-rw-r--r--  1 u g  100 Aug 10 10:30 a.txt\n"
        )
    )
    tree = sftph.list_dir_stat("/srv/uploads", cred)
    assert set(tree) == {"a.txt"}
    assert len(sftp.calls) == 1  # neither `.` nor `.git` was walked into


def test_list_dir_stat_hidden_keeps_dotfiles_and_walks_hidden_directories(sftp, cred):
    """hidden=True: a backup sees `.htaccess` and walks into `.well-known`;
    `.` and `..` stay out, or the walk would list `.` forever."""
    sftp.push(
        out=(
            "drwxr-xr-x  3 u g  512 Aug 10 10:30 .\n"
            "drwxr-xr-x  9 u g  512 Aug 10 10:30 ..\n"
            "-rw-r--r--  1 u g   42 Aug 10 10:30 .htaccess\n"
            "drwxr-xr-x  2 u g  512 Aug 10 10:30 .well-known\n"
            "-rw-r--r--  1 u g  100 Aug 10 10:30 a.txt\n"
        )
    )
    sftp.push(
        out=(
            "drwxr-xr-x  2 u g  512 Aug 10 10:30 .\n"
            "drwxr-xr-x  3 u g  512 Aug 10 10:30 ..\n"
            "-rw-r--r--  1 u g    7 Aug 10 10:30 security.txt\n"
        )
    )
    tree = sftph.list_dir_stat("/srv/uploads", cred, hidden=True)
    assert set(tree) == {".htaccess", "a.txt", ".well-known/security.txt"}
    assert tree[".htaccess"]["size"] == 42
    assert len(sftp.calls) == 2
    assert 'ls -la "/srv/uploads/.well-known"' in sftp.calls[-1].batch


# ---------------------------------------------------------------------------
# mkdir -p
# ---------------------------------------------------------------------------


def test_make_remote_directory_creates_nested_or_noops_when_it_already_exists(sftp, cred):
    # First cd (isdir probe) says "missing", then the mkdir batch, then a final
    # cd confirming the target now exists.
    sftp.push(err="Couldn't stat remote file: No such file or directory")  # initial isdir -> False
    sftp.push()  # the -mkdir batch succeeds
    sftp.push()  # final isdir verify -> True
    sftph.make_remote_directory("/a/b/c", cred)
    mkdir_batch = sftp.calls[1].batch
    assert '-mkdir "/a"' in mkdir_batch
    assert '-mkdir "/a/b"' in mkdir_batch
    assert '-mkdir "/a/b/c"' in mkdir_batch

    # The very first isdir probe succeeds -> no mkdir batch is ever run.
    sftph.make_remote_directory("/a/b/c", cred)
    assert sftp.calls[-1].batch.startswith('cd "/a/b/c"')
    assert len(sftp.calls) == 4  # the 3 above + this single noop probe


# ---------------------------------------------------------------------------
# delete
# ---------------------------------------------------------------------------


def test_delete(sftp, cred):
    assert sftph.delete("sftp://sftp.example.com/folder/x.txt", cred) is True
    assert 'rm "/folder/x.txt"' in sftp.calls[0].batch

    sftp.push(err="Couldn't delete file: No such file or directory")
    assert sftph.delete("/folder/x.txt", cred) is True  # idempotent when already absent


# ---------------------------------------------------------------------------
# upload / download
# ---------------------------------------------------------------------------


# NOTE on the ``remote_stat`` stubs below: OpenSSH's ``reput``/``put -a`` only
# actually resumes — empirically (see ``_upload_resumable``'s docstring) it
# errors both on a wholly absent remote temp file and on one already the same
# size or larger. So each attempt stats the temp file *before* choosing a
# command: ``put`` when absent, ``reput`` only for a genuine smaller partial,
# and no transfer when already complete. Tests stub ``remote_stat`` with an
# explicit sequence matching exactly the calls that sequence of decisions
# makes: one "before" stat per attempt, one "after" verify per successful
# transfer, and one final stat verifying the atomic publish.


def test_upload_resumable_branches(sftp, cred, tmp_path, monkeypatch):
    """The four branches of _upload_resumable's before-check decision table."""

    def upload_and_new_calls(name, content, stats_seq):
        local = tmp_path / name
        local.write_text(content)
        stats = iter(stats_seq)
        monkeypatch.setattr(sftph_main, "remote_stat", lambda _p, _c: next(stats))
        before = len(sftp.calls)
        result = sftph.upload(str(local), cred, f"/inbox/{name}")
        assert result == f"/inbox/{name}"
        return sftp.calls[before:]

    size2 = len("hi")
    # before-check: absent -> plain put
    calls = upload_and_new_calls(
        "a.txt", "hi", [None, {"size": size2, "mtime": None}, {"size": size2, "mtime": None}]
    )
    put = next(c for c in calls if "put -p" in (c.batch or "") and "reput" not in (c.batch or ""))
    assert f'put -p "{tmp_path / "a.txt"}" "/inbox/a.txt.sftp-helper-upload"' in put.batch

    size10 = len("0123456789")
    # before-check: a genuine smaller partial (5/10 bytes) already exists -> reput
    calls = upload_and_new_calls(
        "b.txt",
        "0123456789",
        [
            {"size": 5, "mtime": None},
            {"size": size10, "mtime": None},
            {"size": size10, "mtime": None},
        ],
    )
    reput = next(c for c in calls if "reput -p" in (c.batch or ""))
    assert f'reput -p "{tmp_path / "b.txt"}" "/inbox/b.txt.sftp-helper-upload"' in reput.batch

    # before-check: a stale leftover LARGER than the current source -> rm, then put
    calls = upload_and_new_calls(
        "c.txt",
        "0123456789",
        [
            {"size": size10 + 100, "mtime": None},
            {"size": size10, "mtime": None},
            {"size": size10, "mtime": None},
        ],
    )
    assert any(
        c.batch and c.batch.strip() == '-rm "/inbox/c.txt.sftp-helper-upload"' for c in calls
    )
    put = next(c for c in calls if "put -p" in (c.batch or "") and "reput" not in (c.batch or ""))
    assert f'put -p "{tmp_path / "c.txt"}" "/inbox/c.txt.sftp-helper-upload"' in put.batch

    # before-check: already fully there from a previous run -> no transfer at all
    calls = upload_and_new_calls(
        "d.txt", "0123456789", [{"size": size10, "mtime": None}, {"size": size10, "mtime": None}]
    )
    assert not any("put -p" in (c.batch or "") or "reput -p" in (c.batch or "") for c in calls)


def test_upload_hashed_name_when_no_address(sftp, cred, tmp_path, monkeypatch):
    local = tmp_path / "clip.bin"
    local.write_text("payload")
    size = local.stat().st_size
    stats = iter([None, {"size": size, "mtime": None}, {"size": size, "mtime": None}])
    monkeypatch.setattr(sftph_main, "remote_stat", lambda _path, _cred: next(stats))
    result = sftph.upload(str(local), cred)
    assert result.startswith("/var/www/uploads/")
    assert result.endswith(".bin")


def test_upload_failure_raises(sftp, cred, tmp_path):
    local = tmp_path / "report.pdf"
    local.write_text("hi")
    sftp.push()  # parent isdir -> exists
    sftp.push()  # before-check remote_stat(temp) -> empty output -> absent -> put
    sftp.push(err="remote open failed: Permission denied")  # put fails (file perms)
    # remaining attempts default to success, but with no matching remote_stat
    # queued, verification never confirms — every retry exhausts the same way.
    with pytest.raises(Exception, match="Upload failed"):
        sftph.upload(str(local), cred, "/inbox/report.pdf")


def test_upload_retries_then_exhausts(sftp, cred, tmp_path, monkeypatch):
    # A transient failure on attempt 1 is retried with a fresh put (nothing
    # was actually created remotely) and succeeds on attempt 2...
    local = tmp_path / "clip.bin"
    local.write_text("0123456789")
    size = local.stat().st_size
    stats = iter([None, None, {"size": size, "mtime": None}, {"size": size, "mtime": None}])
    monkeypatch.setattr(sftph_main, "remote_stat", lambda _path, _cred: next(stats))
    sftp.push()  # parent isdir -> exists
    sftp.push(err="Connection reset")  # first put attempt fails
    result = sftph.upload(str(local), cred, "/inbox/clip.bin")
    assert result == "/inbox/clip.bin"
    put_calls = [
        c for c in sftp.calls if "put -p" in (c.batch or "") and "reput" not in (c.batch or "")
    ]
    assert len(put_calls) == 2

    # ...whereas a partial that NEVER completes exhausts every retry and raises.
    local2 = tmp_path / "clip2.bin"
    local2.write_text("0123456789")
    monkeypatch.setattr(sftph_main, "remote_stat", lambda _path, _cred: {"size": 1, "mtime": None})
    with pytest.raises(Exception, match=r"Upload failed after 2 attempt"):
        sftph.upload(str(local2), cred, "/inbox/clip2.bin", retries=1)


# ---------------------------------------------------------------------------
# upload() overwrite / resume / progress knobs
# ---------------------------------------------------------------------------


def test_upload_overwrite_false_behavior(sftp, cred, tmp_path, monkeypatch):
    # Auto-hashed address: mere presence is proof enough (see upload()'s
    # docstring) — no size comparison needed, any remote size still skips.
    local_a = tmp_path / "a.txt"
    local_a.write_text("A")
    monkeypatch.setattr(sftph_main, "remote_stat", lambda _p, _c: {"size": 12345, "mtime": None})
    out = sftph.upload(str(local_a), cred, overwrite=False)
    assert out.startswith("/var/www/uploads/")
    assert sftp.calls == []

    # Explicit address, remote size matches local -> skip.
    local_b = tmp_path / "b.txt"
    local_b.write_text("AB")
    monkeypatch.setattr(sftph_main, "remote_stat", lambda _p, _c: {"size": 2, "mtime": None})
    out = sftph.upload(str(local_b), cred, "/inbox/b.txt", overwrite=False)
    assert out == "/inbox/b.txt"
    assert sftp.calls == []

    # Explicit address, remote size differs -> re-uploads for real.
    local_c = tmp_path / "c.txt"
    local_c.write_text("AB")
    size = local_c.stat().st_size
    stats = iter(
        [
            {"size": 999, "mtime": None},
            None,
            {"size": size, "mtime": None},
            {"size": size, "mtime": None},
        ]
    )
    monkeypatch.setattr(sftph_main, "remote_stat", lambda _p, _c: next(stats))
    out = sftph.upload(str(local_c), cred, "/inbox/c.txt", overwrite=False)
    assert out == "/inbox/c.txt"
    put_call = next(
        c for c in sftp.calls if "put -p" in (c.batch or "") and "reput" not in (c.batch or "")
    )
    assert f'put -p "{local_c}" "/inbox/c.txt.sftp-helper-upload"' in put_call.batch


def test_upload_resume_false_discards_stale_temp_first(sftp, cred, tmp_path, monkeypatch):
    local = tmp_path / "a.txt"
    local.write_text("AB")
    size = local.stat().st_size
    stats = iter([None, {"size": size, "mtime": None}, {"size": size, "mtime": None}])
    monkeypatch.setattr(sftph_main, "remote_stat", lambda _path, _cred: next(stats))
    sftph.upload(str(local), cred, "/inbox/a.txt", resume=False)
    batches = [c.batch or "" for c in sftp.calls]
    rm_idx = next(
        i for i, b in enumerate(batches) if b.strip() == '-rm "/inbox/a.txt.sftp-helper-upload"'
    )
    put_idx = next(i for i, b in enumerate(batches) if "put -p" in b and "reput" not in b)
    assert rm_idx < put_idx


def test_upload_progress_false_forwarded_to_run_sftp_with_progress(
    sftp, cred, tmp_path, monkeypatch
):
    local = tmp_path / "a.txt"
    local.write_text("AB")
    size = local.stat().st_size
    stats = iter([None, {"size": size, "mtime": None}, {"size": size, "mtime": None}])
    monkeypatch.setattr(sftph_main, "remote_stat", lambda _path, _cred: next(stats))
    seen = {}
    real = sftph_main._run_sftp_with_progress

    def spy(cred_, commands, *, total, probe, desc, progress=True):
        seen["progress"] = progress
        return real(cred_, commands, total=total, probe=probe, desc=desc, progress=progress)

    monkeypatch.setattr(sftph_main, "_run_sftp_with_progress", spy)
    sftph.upload(str(local), cred, "/inbox/a.txt", progress=False)
    assert seen["progress"] is False


# ---------------------------------------------------------------------------
# _probe_exec — detecting whether the server accepts arbitrary shell exec
# ---------------------------------------------------------------------------


def test_probe_exec_true_when_marker_echoed_false_otherwise(sftp, cred, monkeypatch):
    sftp.push(out=f"{sftph_main._EXEC_PROBE_MARKER}\n")
    assert sftph_main._probe_exec(cred) is True
    # Plain `ssh`, not the `sftp` subsystem, and no -b batch file.
    assert sftp.calls[0].argv[0] not in ("sftp",) or "ssh" in sftp.calls[0].argv
    assert sftp.calls[0].batch is None

    # The real-world case this guards against: connection succeeds (exit 0)
    # but a forced-command / restricted-shell account never actually runs
    # our command, so the marker never comes back.
    sftp.push(out="", err="fatal: bad argument\n")
    assert sftph_main._probe_exec(cred) is False

    # Any failure to even ask (e.g. connection refused) also reads as False,
    # never propagates.
    def boom(_argv, _env):
        raise Exception("connection refused")

    monkeypatch.setattr(sftph_main, "_system", boom)
    assert sftph_main._probe_exec(cred) is False


# ---------------------------------------------------------------------------
# upload_many — archive acceleration with per-file fallback
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# upload(sha256=...): the local file, then the remote copy, against a digest
# ---------------------------------------------------------------------------

_HI_SHA256 = "8f434346648f6b96df89dda901c5176b10a6d83961dd3c1ac88b59b2dc327aa4"  # b"hi"


def _upload_hi(sftp, cred, tmp_path, monkeypatch, *, exec_out: str | None, sha256: str):
    """Upload b"hi" with ``sha256``; ``exec_out`` is what ``sha256sum`` prints,
    ``None`` for a server that refuses shell commands."""
    local = tmp_path / "hi.txt"
    local.write_bytes(b"hi")
    stats = iter([None, {"size": 2, "mtime": None}, {"size": 2, "mtime": None}])
    monkeypatch.setattr(sftph_main, "remote_stat", lambda _p, _c: next(stats))
    monkeypatch.setattr(sftph_main, "_probe_exec", lambda _c: exec_out is not None)
    commands: list[str] = []

    def fake_exec(_cred, command):
        commands.append(command)
        return {"code": 0, "out": exec_out or "", "err": ""}

    monkeypatch.setattr(sftph_main, "_run_ssh_exec", fake_exec)
    result = sftph.upload(str(local), cred, "/inbox/hi.txt", sha256=sha256)
    return result, commands


def _published(sftp) -> bool:
    """Whether a ``rename`` onto the destination was sent."""
    return any("rename " in (c.batch or "") for c in sftp.calls)


def test_upload_sha256_refuses_a_local_file_that_does_not_match(sftp, cred, tmp_path):
    local = tmp_path / "hi.txt"
    local.write_bytes(b"hi")
    with pytest.raises(ValueError, match="sha256 mismatch"):
        sftph.upload(str(local), cred, "/inbox/hi.txt", sha256="0" * 64)
    assert sftp.calls == []  # refused before any byte left


def test_upload_sha256_checks_the_remote_copy_before_publishing(sftp, cred, tmp_path, monkeypatch):
    out = f"{_HI_SHA256}  /inbox/hi.txt.sftp-helper-upload\n"
    result, commands = _upload_hi(
        sftp, cred, tmp_path, monkeypatch, exec_out=out, sha256=_HI_SHA256.upper()
    )
    assert result == "/inbox/hi.txt"
    assert any("sha256sum" in c and ".sftp-helper-upload" in c for c in commands)
    assert _published(sftp)


def test_upload_sha256_mismatch_on_the_server_never_publishes(sftp, cred, tmp_path, monkeypatch):
    out = f"{'f' * 64}  /inbox/hi.txt.sftp-helper-upload\n"
    with pytest.raises(ValueError, match="sha256 mismatch"):
        _upload_hi(sftp, cred, tmp_path, monkeypatch, exec_out=out, sha256=_HI_SHA256)
    assert not _published(sftp)
    assert any('-rm "/inbox/hi.txt.sftp-helper-upload"' in (c.batch or "") for c in sftp.calls)


def test_upload_sha256_without_shell_access_checks_the_size_and_says_so(
    sftp, cred, tmp_path, monkeypatch, caplog
):
    with caplog.at_level("WARNING", logger="sftp_helper.main"):
        result, commands = _upload_hi(
            sftp, cred, tmp_path, monkeypatch, exec_out=None, sha256=_HI_SHA256
        )
    assert result == "/inbox/hi.txt"
    assert commands == []
    assert _published(sftp)
    assert "size only" in caplog.text


@pytest.mark.parametrize(("exec_out", "skipped"), [(_HI_SHA256, True), ("f" * 64, False)])
def test_upload_overwrite_false_with_sha256_asks_the_server(
    sftp, cred, tmp_path, monkeypatch, exec_out, skipped
):
    """Same size is not enough once a digest is given: the server's hash decides."""
    local = tmp_path / "hi.txt"
    local.write_bytes(b"hi")
    monkeypatch.setattr(sftph_main, "remote_stat", lambda _p, _c: {"size": 2, "mtime": None})
    monkeypatch.setattr(sftph_main, "_probe_exec", lambda _c: True)
    monkeypatch.setattr(
        sftph_main, "_run_ssh_exec", lambda _c, _cmd: {"code": 0, "out": exec_out, "err": ""}
    )
    sent = []
    monkeypatch.setattr(sftph_main, "_upload_resumable", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(sftph_main, "make_remote_directory", lambda *_a: None)
    sftph.upload(str(local), cred, "/inbox/hi.txt", overwrite=False, sha256=_HI_SHA256)
    assert (sent == []) is skipped


@pytest.mark.parametrize(
    ("out", "expected"),
    [
        (f"{_HI_SHA256}  /a\n", _HI_SHA256),
        (f"{_HI_SHA256.upper()} */a\n", _HI_SHA256),
        ("sha256sum: not found\n", None),
        ("", None),
    ],
)
def test_remote_sha256_reads_the_first_digest(cred, monkeypatch, out, expected) -> None:
    monkeypatch.setattr(
        sftph_main, "_run_ssh_exec", lambda _c, _cmd: {"code": 0, "out": out, "err": ""}
    )
    assert sftph_main._remote_sha256(cred, "/a") == expected


def test_upload_many_dispatch(cred, monkeypatch):
    """Which path upload_many takes, across exec support, an explicit archive
    override, an archive failure, and overwrite=False."""
    assert sftph.upload_many([], cred) == {}
    files = [("a.txt", "/inbox/a.txt"), ("b.txt", "/inbox/b.txt")]

    # exec available, no override -> archive path used, per-file never touched.
    monkeypatch.setattr(sftph_main, "_probe_exec", lambda _c: True)
    archive_calls = []
    monkeypatch.setattr(
        sftph_main, "_upload_many_archive", lambda fs, _c, **k: archive_calls.append(fs) or {}
    )
    monkeypatch.setattr(
        sftph_main,
        "_upload_each",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no per-file")),
    )
    sftph.upload_many(files, cred)
    assert archive_calls == [files]

    # no exec -> falls back to per-file, archive never called.
    monkeypatch.setattr(sftph_main, "_probe_exec", lambda _c: False)
    monkeypatch.setattr(
        sftph_main,
        "_upload_many_archive",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no archive")),
    )
    seen = []
    monkeypatch.setattr(sftph_main, "_upload_each", lambda fs, _c, **k: seen.extend(fs) or dict(fs))
    result = sftph.upload_many(files, cred)
    assert seen == files
    assert result == dict(files)

    # exec available but archive raises -> degrades to per-file.
    monkeypatch.setattr(sftph_main, "_probe_exec", lambda _c: True)
    monkeypatch.setattr(
        sftph_main,
        "_upload_many_archive",
        lambda *a, **k: (_ for _ in ()).throw(Exception("unzip: not found")),
    )
    seen.clear()
    result = sftph.upload_many(files, cred)
    assert seen == files
    assert result == dict(files)

    # archive=True forces the archive path without ever probing.
    monkeypatch.setattr(
        sftph_main, "_probe_exec", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no probe"))
    )
    archive_calls.clear()
    monkeypatch.setattr(
        sftph_main, "_upload_many_archive", lambda fs, _c, **k: archive_calls.append(fs) or {}
    )
    sftph.upload_many(files, cred, archive=True)
    assert archive_calls == [files]

    # archive=False forces per-file without ever probing.
    seen.clear()
    monkeypatch.setattr(sftph_main, "_upload_each", lambda fs, _c, **k: seen.extend(fs) or dict(fs))
    sftph.upload_many(files, cred, archive=False)
    assert seen == files

    # One file goes per-file even with archive=True: an archive would only
    # add an exec round trip. The probe is never asked either.
    seen.clear()
    sftph.upload_many(files[:1], cred, archive=True)
    assert seen == files[:1]

    # overwrite=False forces per-file even when archive=True is explicit.
    monkeypatch.setattr(
        sftph_main,
        "_upload_many_archive",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no archive")),
    )
    kwargs_seen = []
    monkeypatch.setattr(
        sftph_main, "_upload_each", lambda fs, _c, **k: kwargs_seen.append(k) or dict(fs)
    )
    sftph.upload_many(files, cred, archive=True, overwrite=False)
    assert kwargs_seen == [{"retries": 3, "overwrite": False, "resume": True, "progress": True}]


# ---------------------------------------------------------------------------
# _upload_many_archive — tar.gz -> put -> remote tar -x
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ssh_compression", "level", "ext", "flag"),
    [(True, 6, ".tar", "-xf"), (False, 1, ".tar.gz", "-xzf"), (False, 0, ".tar", "-xf")],
)
def test_upload_many_archive_packs_uploads_and_extracts(
    cred, tmp_path, monkeypatch, ssh_compression, level, ext, flag
):
    """Under SSH compression the tar goes plain whatever gzip_level would say
    (the SSH layer compresses it in flight); without it, gzip_level decides."""
    a = tmp_path / "a.txt"
    a.write_text("A")
    sub = tmp_path / "sub"
    sub.mkdir()
    b = sub / "b.txt"
    b.write_text("B")
    monkeypatch.setattr(sftph_main, "_COMPRESSION", ssh_compression)
    monkeypatch.setattr(sftph_main, "gzip_level", lambda *_a, **_k: level)

    uploaded = {}

    def fake_upload(local_path, _cred, sftp_address, **_k):
        uploaded["local"] = local_path
        uploaded["remote"] = sftp_address
        # Verify the tarball actually contains the right entries at the right arcnames.
        with tarfile.open(local_path) as tf:
            assert set(tf.getnames()) == {"a.txt", "sub/b.txt"}
            assert tf.extractfile("a.txt").read() == b"A"
            # The local account's name and ids stay home.
            assert {(m.uid, m.gid, m.uname, m.gname) for m in tf} == {(0, 0, "", "")}
        return sftp_address

    exec_calls = []

    def fake_exec(_cred, command):
        exec_calls.append(command)
        return {"code": 0, "out": "", "err": ""}

    deleted = []
    monkeypatch.setattr(sftph_main, "upload", fake_upload)
    monkeypatch.setattr(sftph_main, "_run_ssh_exec", fake_exec)
    monkeypatch.setattr(sftph_main, "delete", lambda addr, _cred: deleted.append(addr))

    files = [(str(a), "/var/www/uploads/a.txt"), (str(b), "/var/www/uploads/sub/b.txt")]
    result = sftph_main._upload_many_archive(files, cred)

    assert result == {str(a): "/var/www/uploads/a.txt", str(b): "/var/www/uploads/sub/b.txt"}
    # The remote tarball's path comes from remote_tempfile, not hand-rolled naming.
    assert uploaded["remote"].startswith("/var/www/uploads/")
    assert uploaded["remote"].endswith(ext)
    (cmd,) = exec_calls
    # Built with shlex.quote, not hand-rolled double quotes (see main.py) — a
    # plain path with no shell-special characters comes back unquoted.
    assert f"tar {flag} /var/www/uploads/" in cmd
    assert "-C /var/www/uploads" in cmd
    # remote_tempfile's own cleanup deletes the remote tarball on success —
    # no explicit "rm -f" baked into the extraction command.
    assert "rm -f" not in cmd
    assert deleted == [uploaded["remote"]]


def _archive_run(cred, tmp_path, monkeypatch, *, exec_code: int = 0, seen: dict | None = None):
    """Run ``_upload_many_archive`` on one file; return what reached the server."""
    a = tmp_path / "a.txt"
    if not a.exists():
        a.write_text("A")
    monkeypatch.setattr(sftph_main, "_COMPRESSION", False)
    monkeypatch.setattr(sftph_main, "gzip_level", lambda *_a, **_k: 6)
    seen = {"deleted": []} if seen is None else seen
    seen["deleted"] = []

    def fake_upload(local_path, _cred, sftp_address, **_k):
        seen["remote"] = sftp_address
        with open(local_path, "rb") as fh:
            seen["bytes"] = fh.read()
        return sftp_address

    monkeypatch.setattr(sftph_main, "upload", fake_upload)
    monkeypatch.setattr(
        sftph_main,
        "_run_ssh_exec",
        lambda _c, _cmd: {"code": exec_code, "out": "", "err": "tar: boom" if exec_code else ""},
    )
    monkeypatch.setattr(sftph_main, "delete", lambda addr, _c: seen["deleted"].append(addr))
    sftph_main._upload_many_archive([(str(a), "/var/www/uploads/a.txt")], cred)
    return seen


def test_upload_many_archive_name_and_bytes_repeat_for_the_same_files(cred, tmp_path, monkeypatch):
    """Same files, same archive: a later call resumes the earlier partial."""
    first = _archive_run(cred, tmp_path, monkeypatch)
    second = _archive_run(cred, tmp_path, monkeypatch)
    assert first["remote"] == second["remote"]
    assert first["bytes"] == second["bytes"]  # gzip header carries no clock
    assert "sftp-helper-bulk-" in first["remote"]


def test_upload_many_archive_name_changes_with_the_content(cred, tmp_path, monkeypatch):
    first = _archive_run(cred, tmp_path, monkeypatch)
    (tmp_path / "a.txt").write_text("A, edited")
    second = _archive_run(cred, tmp_path, monkeypatch)
    assert first["remote"] != second["remote"]


def test_upload_many_archive_keeps_the_archive_when_extraction_fails(cred, tmp_path, monkeypatch):
    """A failed ``tar -x`` leaves the uploaded archive for the next call."""
    failed: dict = {}
    with pytest.raises(sftph.SFTPError, match="tar extraction failed"):
        _archive_run(cred, tmp_path, monkeypatch, exec_code=2, seen=failed)
    assert failed["deleted"] == []
    seen_ok = _archive_run(cred, tmp_path, monkeypatch)
    assert seen_ok["deleted"] == [seen_ok["remote"]]


def test_upload_many_archive_rejects_file_outside_destination_root(cred, tmp_path, monkeypatch):
    a = tmp_path / "a.txt"
    a.write_text("A")
    monkeypatch.setattr(
        sftph_main, "upload", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no upload"))
    )
    with pytest.raises(ValueError, match="outside the destination root"):
        sftph_main._upload_many_archive([(str(a), "/somewhere/else/a.txt")], cred)
    with pytest.raises(ValueError, match="destination root itself"):
        sftph_main._upload_many_archive([(str(a), "/var/www/uploads")], cred)


def test_upload_many_archive_keeps_remote_tar_on_extraction_failure(cred, tmp_path, monkeypatch):
    a = tmp_path / "a.txt"
    a.write_text("A")
    monkeypatch.setattr(sftph_main, "upload", lambda *a, **k: None)
    monkeypatch.setattr(
        sftph_main, "_run_ssh_exec", lambda *a, **k: {"code": 1, "out": "", "err": "tar: not found"}
    )
    deleted = []
    monkeypatch.setattr(sftph_main, "delete", lambda addr, _cred: deleted.append(addr))
    with pytest.raises(Exception, match="Remote tar extraction failed"):
        sftph_main._upload_many_archive([(str(a), "/var/www/uploads/a.txt")], cred)
    # The archive stays on the server: its name repeats for the same files,
    # so the next call resumes or re-extracts it instead of sending it again.
    assert deleted == []


# ---------------------------------------------------------------------------
# upload() folder auto-detection -> upload_many
# ---------------------------------------------------------------------------


def test_upload_folder_delegates_to_upload_many(cred, tmp_path, monkeypatch):
    (tmp_path / "a.txt").write_text("A")
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "b.txt").write_text("B")
    (tmp_path / ".hidden").write_text("skip me")

    calls = []
    monkeypatch.setattr(
        sftph_main, "upload_many", lambda files, _cred, **k: calls.append(files) or {}
    )
    out = sftph.upload(str(tmp_path), cred, "/var/www/uploads/site")

    assert out == "/var/www/uploads/site"
    (files,) = calls
    assert sorted(files) == sorted(
        [
            (str(tmp_path / "a.txt"), "/var/www/uploads/site/a.txt"),
            (str(sub / "b.txt"), "/var/www/uploads/site/sub/b.txt"),
        ]
    )

    # An empty directory is a documented no-op — upload_many is never called.
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    monkeypatch.setattr(
        sftph_main,
        "upload_many",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("nothing to upload")),
    )
    out = sftph.upload(str(empty_dir), cred, "/var/www/uploads/empty")
    assert out == "/var/www/uploads/empty"


def test_upload_folder_requires_explicit_address(cred, tmp_path):
    with pytest.raises(ValueError, match="sftp_address is required"):
        sftph.upload(str(tmp_path), cred)


# ---------------------------------------------------------------------------
# download() core: transfer, retries, verification, idempotency
# ---------------------------------------------------------------------------


def test_download_reget_and_default_local_name(sftp, cred, tmp_path, monkeypatch):
    local = tmp_path / "out.txt"
    monkeypatch.setattr(sftph_main, "remote_stat", lambda _path, _cred: {"size": 0, "mtime": None})
    monkeypatch.setattr(sftph_main, "remote_dir_exist", lambda _addr, _cred: False)
    out = sftph.download("sftp://sftp.example.com/folder/out.txt", cred, str(local))
    reget_call = next(c for c in sftp.calls if "reget" in (c.batch or ""))
    assert f'reget -p "/folder/out.txt" "{local}.part"' in reget_call.batch
    assert out == str(local)
    assert local.exists()
    assert not os.path.exists(str(local) + ".part")  # published, sidecar gone

    # No local_path given -> defaults to the remote basename in the CWD.
    monkeypatch.chdir(tmp_path)
    out = sftph.download("sftp://sftp.example.com/folder/out.txt", cred)
    assert out == "out.txt"
    assert (tmp_path / "out.txt").exists()


def test_download_retries_after_transient_failure(sftp, cred, tmp_path, monkeypatch):
    local = tmp_path / "out.txt"
    monkeypatch.setattr(sftph_main, "remote_stat", lambda _path, _cred: {"size": 0, "mtime": None})
    monkeypatch.setattr(sftph_main, "remote_dir_exist", lambda _addr, _cred: False)
    sftp.push(err="Connection reset")  # first reget attempt fails
    out = sftph.download("sftp://sftp.example.com/folder/out.txt", cred, str(local))
    assert out == str(local)
    reget_calls = [c for c in sftp.calls if "reget" in (c.batch or "")]
    assert len(reget_calls) == 2


def test_download_sha256_mismatch_raises_and_discards_part(sftp, cred, tmp_path, monkeypatch):
    local = tmp_path / "out.txt"
    monkeypatch.setattr(sftph_main, "remote_stat", lambda _path, _cred: {"size": 0, "mtime": None})
    monkeypatch.setattr(sftph_main, "remote_dir_exist", lambda _addr, _cred: False)
    with pytest.raises(ValueError, match="sha256 mismatch"):
        sftph.download("sftp://sftp.example.com/folder/out.txt", cred, str(local), sha256="0" * 64)
    assert not local.exists()
    assert not (tmp_path / "out.txt.part").exists()


def test_download_overwrite_false_skips_existing(sftp, cred, tmp_path):
    local = tmp_path / "out.txt"
    local.write_text("already here")
    out = sftph.download(
        "sftp://sftp.example.com/folder/out.txt", cred, str(local), overwrite=False
    )
    assert out == str(local)
    assert sftp.calls == []  # pure local skip, no network round trip at all


# ---------------------------------------------------------------------------
# download() resume / progress knobs
# ---------------------------------------------------------------------------


def test_download_resumable_resume_false_discards_stale_part_first(
    sftp, cred, tmp_path, monkeypatch
):
    local = tmp_path / "out.txt"
    part = tmp_path / "out.txt.part"
    part.write_text("stale partial content")
    monkeypatch.setattr(sftph_main, "remote_stat", lambda _path, _cred: {"size": 0, "mtime": None})

    original_remove = os.remove
    removed = []

    def spy_remove(path):
        removed.append(path)
        original_remove(path)

    monkeypatch.setattr(os, "remove", spy_remove)
    sftph_main._download_resumable(
        cred, "/folder/out.txt", str(local), desc="out.txt", retries=3, sha256=None, resume=False
    )
    assert str(part) in removed
    assert local.exists()


def _remove_spy(monkeypatch) -> list[str]:
    """Record every path ``os.remove`` deletes, still deleting it."""
    original_remove = os.remove
    removed: list[str] = []

    def spy_remove(path):
        removed.append(str(path))
        original_remove(path)

    monkeypatch.setattr(os, "remove", spy_remove)
    return removed


_STAMPED = {"size": 0, "mtime": datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)}


def test_download_resumable_drops_a_part_of_another_remote_version(
    sftp, cred, tmp_path, monkeypatch
):
    """A ``.part`` stamped with another size or mtime belongs to an older file:
    resuming it would join two versions, so it is dropped before ``reget``."""
    local = tmp_path / "out.txt"
    part = tmp_path / "out.txt.part"
    part.write_text("bytes of the old version")
    (tmp_path / "out.txt.part.meta").write_text("999 2025-01-01T00:00:00+00:00")
    monkeypatch.setattr(sftph_main, "remote_stat", lambda _path, _cred: dict(_STAMPED))
    removed = _remove_spy(monkeypatch)
    sftph_main._download_resumable(
        cred, "/folder/out.txt", str(local), desc="out.txt", retries=0, sha256=None
    )
    assert str(part) in removed
    assert local.exists()


def test_download_resumable_keeps_a_part_of_the_same_remote_version(
    sftp, cred, tmp_path, monkeypatch
):
    """Same size and mtime as recorded: the sidecar is continued, not dropped."""
    local = tmp_path / "out.txt"
    part = tmp_path / "out.txt.part"
    part.write_text("")
    stamp = f"{_STAMPED['size']} {_STAMPED['mtime'].isoformat()}"
    (tmp_path / "out.txt.part.meta").write_text(stamp)
    monkeypatch.setattr(sftph_main, "remote_stat", lambda _path, _cred: dict(_STAMPED))
    removed = _remove_spy(monkeypatch)
    sftph_main._download_resumable(
        cred, "/folder/out.txt", str(local), desc="out.txt", retries=0, sha256=None
    )
    assert str(part) not in removed


def test_download_resumable_drops_a_part_with_no_record(sftp, cred, tmp_path, monkeypatch):
    """A ``.part`` with no ``.meta`` says nothing of the version it came from."""
    local = tmp_path / "out.txt"
    part = tmp_path / "out.txt.part"
    part.write_text("unknown origin")
    monkeypatch.setattr(sftph_main, "remote_stat", lambda _path, _cred: dict(_STAMPED))
    removed = _remove_spy(monkeypatch)
    sftph_main._download_resumable(
        cred, "/folder/out.txt", str(local), desc="out.txt", retries=0, sha256=None
    )
    assert str(part) in removed


def test_download_resumable_writes_then_removes_its_record(sftp, cred, tmp_path, monkeypatch):
    """The stamp is on disk while bytes arrive, gone once the file is published."""
    local = tmp_path / "out.txt"
    meta = tmp_path / "out.txt.part.meta"
    monkeypatch.setattr(sftph_main, "remote_stat", lambda _path, _cred: dict(_STAMPED))
    seen = {}
    real = sftph_main._run_sftp_with_progress

    def spy(cred_, commands, **kwargs):
        seen["meta"] = meta.read_text() if meta.exists() else None
        return real(cred_, commands, **kwargs)

    monkeypatch.setattr(sftph_main, "_run_sftp_with_progress", spy)
    sftph_main._download_resumable(
        cred, "/folder/out.txt", str(local), desc="out.txt", retries=0, sha256=None
    )
    assert seen["meta"] == f"0 {_STAMPED['mtime'].isoformat()}"
    assert not meta.exists()


def test_download_progress_false_forwarded_to_run_sftp_with_progress(
    sftp, cred, tmp_path, monkeypatch
):
    local = tmp_path / "out.txt"
    monkeypatch.setattr(sftph_main, "remote_stat", lambda _path, _cred: {"size": 0, "mtime": None})
    monkeypatch.setattr(sftph_main, "remote_dir_exist", lambda _addr, _cred: False)
    seen = {}
    real = sftph_main._run_sftp_with_progress

    def spy(cred_, commands, *, total, probe, desc, progress=True):
        seen["progress"] = progress
        return real(cred_, commands, total=total, probe=probe, desc=desc, progress=progress)

    monkeypatch.setattr(sftph_main, "_run_sftp_with_progress", spy)
    sftph.download("sftp://sftp.example.com/folder/out.txt", cred, str(local), progress=False)
    assert seen["progress"] is False


# ---------------------------------------------------------------------------
# download() folder auto-detection -> download_many
# ---------------------------------------------------------------------------


def test_download_folder_delegates_to_download_many(cred, tmp_path, monkeypatch):
    monkeypatch.setattr(sftph_main, "remote_dir_exist", lambda _addr, _cred: True)
    monkeypatch.setattr(sftph_main, "list_dir", lambda _addr, _cred, **k: ["a.txt", "sub/b.txt"])
    calls = []
    monkeypatch.setattr(
        sftph_main, "download_many", lambda files, _cred, **k: calls.append(files) or {}
    )

    out = sftph.download("/var/www/uploads/site", cred, str(tmp_path / "site"))

    assert out == str(tmp_path / "site")
    assert os.path.isdir(str(tmp_path / "site"))
    (files,) = calls
    assert sorted(files) == sorted(
        [
            ("/var/www/uploads/site/a.txt", str(tmp_path / "site" / "a.txt")),
            ("/var/www/uploads/site/sub/b.txt", str(tmp_path / "site" / "sub" / "b.txt")),
        ]
    )

    # No local_path given -> defaults to the remote directory's basename in the CWD.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sftph_main, "list_dir", lambda _addr, _cred, **k: ["a.txt"])
    monkeypatch.setattr(sftph_main, "download_many", lambda files, _cred, **k: {})
    out = sftph.download("/var/www/uploads/site2", cred)
    assert out == "site2"
    assert os.path.isdir("site2")

    # An empty remote directory is a documented no-op — download_many is never called.
    monkeypatch.setattr(sftph_main, "list_dir", lambda _addr, _cred, **k: [])
    monkeypatch.setattr(
        sftph_main,
        "download_many",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("nothing to download")),
    )
    out = sftph.download("/var/www/uploads/empty", cred, str(tmp_path / "empty"))
    assert out == str(tmp_path / "empty")
    assert os.path.isdir(str(tmp_path / "empty"))


def test_download_folder_rejects_sha256(cred, tmp_path, monkeypatch):
    monkeypatch.setattr(sftph_main, "remote_dir_exist", lambda _addr, _cred: True)
    with pytest.raises(ValueError, match="not a directory"):
        sftph.download("/var/www/uploads/site", cred, str(tmp_path / "site"), sha256="0" * 64)


# ---------------------------------------------------------------------------
# download_many — archive acceleration with per-file fallback
# ---------------------------------------------------------------------------


def test_download_many_dispatch(cred, monkeypatch):
    """Which path download_many takes, across exec support, an explicit archive
    override, an archive failure, and overwrite=False."""
    assert sftph.download_many([], cred) == {}
    files = [("/inbox/a.txt", "a.txt"), ("/inbox/b.txt", "b.txt")]

    monkeypatch.setattr(sftph_main, "_probe_exec", lambda _c: True)
    archive_calls = []
    monkeypatch.setattr(
        sftph_main, "_download_many_archive", lambda fs, _c, **k: archive_calls.append(fs) or {}
    )
    monkeypatch.setattr(
        sftph_main, "download", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no per-file"))
    )
    sftph.download_many(files, cred)
    assert archive_calls == [files]

    monkeypatch.setattr(sftph_main, "_probe_exec", lambda _c: False)
    monkeypatch.setattr(
        sftph_main,
        "_download_many_archive",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no archive")),
    )
    seen = []
    monkeypatch.setattr(
        sftph_main, "download", lambda addr, _c, local, **k: seen.append((addr, local)) or local
    )
    result = sftph.download_many(files, cred)
    assert seen == files
    assert result == dict(files)

    monkeypatch.setattr(sftph_main, "_probe_exec", lambda _c: True)
    monkeypatch.setattr(
        sftph_main,
        "_download_many_archive",
        lambda *a, **k: (_ for _ in ()).throw(Exception("zip: not found")),
    )
    seen.clear()
    result = sftph.download_many(files, cred)
    assert seen == files
    assert result == dict(files)

    monkeypatch.setattr(
        sftph_main, "_probe_exec", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no probe"))
    )
    archive_calls.clear()
    monkeypatch.setattr(
        sftph_main, "_download_many_archive", lambda fs, _c, **k: archive_calls.append(fs) or {}
    )
    sftph.download_many(files, cred, archive=True)
    assert archive_calls == [files]

    seen.clear()
    monkeypatch.setattr(
        sftph_main, "download", lambda addr, _c, local, **k: seen.append((addr, local)) or local
    )
    sftph.download_many(files, cred, archive=False)
    assert seen == files

    # One file goes per-file even with archive=True (see upload_many).
    seen.clear()
    sftph.download_many(files[:1], cred, archive=True)
    assert seen == files[:1]

    monkeypatch.setattr(
        sftph_main,
        "_download_many_archive",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no archive")),
    )
    kwargs_seen = []
    monkeypatch.setattr(
        sftph_main, "download", lambda addr, _c, local, **k: kwargs_seen.append(k) or local
    )
    sftph.download_many(files, cred, archive=True, overwrite=False)
    assert kwargs_seen == [{"retries": 3, "overwrite": False, "resume": True, "progress": True}] * 2


# ---------------------------------------------------------------------------
# _download_many_archive — remote stage+tar -> get -> local tar -x
# ---------------------------------------------------------------------------


def _fake_remote_archive(tmp_path, ext, members=None):
    """A ``download`` stand-in that writes the archive the server would send."""
    members = (
        members
        if members is not None
        else (
            ("var/www/uploads/a.txt", b"A"),
            ("var/www/uploads/sub/b.txt", b"B"),
            ("../escape.txt", b"X"),
        )
    )
    downloaded = []

    def fake_download(sftp_address, _cred, local_path, **_k):
        downloaded.append((sftp_address, local_path))
        # The requested entries at their arcname (remote path minus leading
        # slash), plus a member nobody asked for, which is never written.
        with tarfile.open(local_path, "w:gz" if ext == ".tar.gz" else "w") as tf:
            for arcname, data in members:
                staged = tmp_path / "_staged_src" / arcname.replace("..", "up")
                staged.parent.mkdir(parents=True, exist_ok=True)
                staged.write_bytes(data)
                tf.add(staged, arcname=arcname)
        return local_path

    return fake_download, downloaded


def _exec_recorder(monkeypatch, *, build_code: int = 0, answer: str = "built"):
    """Record every remote command; the archive build answers ``build_code``."""
    calls = []

    def fake_exec(_cred, command):
        calls.append(command)
        if "tar -cf" in command:
            return {"code": build_code, "out": answer if not build_code else "", "err": "tar: boom"}
        return {"code": 0, "out": "", "err": ""}

    monkeypatch.setattr(sftph_main, "_run_ssh_exec", fake_exec)
    return calls


@pytest.mark.parametrize(
    ("ssh_compression", "level", "ext"),
    [(True, 6, ".tar"), (False, 1, ".tar.gz"), (False, 0, ".tar")],
)
def test_download_many_archive_tars_in_place_downloads_and_unpacks(
    cred, tmp_path, monkeypatch, ssh_compression, level, ext
):
    dest_a = tmp_path / "a.txt"
    dest_b = tmp_path / "nested" / "b.txt"
    dest_b_copy = tmp_path / "copy" / "b.txt"
    monkeypatch.setattr(sftph_main, "_COMPRESSION", ssh_compression)
    monkeypatch.setattr(sftph_main, "gzip_level", lambda *_a, **_k: level)
    calls = _exec_recorder(monkeypatch)
    fake_download, downloaded = _fake_remote_archive(tmp_path, ext)
    monkeypatch.setattr(sftph_main, "download", fake_download)

    files = [
        ("/var/www/uploads/a.txt", str(dest_a)),
        ("/var/www/uploads/sub/b.txt", str(dest_b)),
        ("/var/www/uploads/sub/b.txt", str(dest_b_copy)),  # one remote file, two targets
    ]
    result = sftph_main._download_many_archive(files, cred)

    assert result == dict(files)
    assert dest_a.read_text() == "A"
    assert dest_b.read_text() == "B"
    assert dest_b_copy.read_text() == "B"
    assert not (tmp_path.parent / "escape.txt").exists()
    assert not list(tmp_path.rglob("*.part"))
    (build,) = [c for c in calls if "tar -cf" in c]
    # tar reads the files where they are, through sh whatever the login shell.
    assert build.startswith("sh -c ")
    assert "cp -p" not in build
    assert "-- var/www/uploads/a.txt var/www/uploads/sub/b.txt" in build
    # An archive kept from an earlier call is reused only if no file is newer.
    assert "find ./var/www/uploads/a.txt ./var/www/uploads/sub/b.txt -newer" in build
    assert ("gzip -1" in build) == (ext == ".tar.gz")
    ((archive, local_tar),) = downloaded
    assert "/var/www/uploads/sftp-helper-bulk-" in archive and archive.endswith(ext)
    assert os.path.basename(local_tar) == os.path.basename(archive)
    # A finished extraction removes the archive on both sides.
    assert any(c.startswith("rm -f ") and archive in c for c in calls)
    assert not os.path.exists(local_tar)


def test_download_many_archive_names_repeat_for_the_same_batch(cred, tmp_path, monkeypatch):
    """Same files, same archive: the next call finds the kept one and the local .part."""
    monkeypatch.setattr(sftph_main, "gzip_level", lambda *_a, **_k: 0)
    _exec_recorder(monkeypatch)
    names = []
    for order in ([0, 1], [1, 0]):
        fake_download, downloaded = _fake_remote_archive(tmp_path, ".tar")
        monkeypatch.setattr(sftph_main, "download", fake_download)
        pairs = [
            ("/var/www/uploads/a.txt", str(tmp_path / "a.txt")),
            ("/var/www/uploads/sub/b.txt", str(tmp_path / "b.txt")),
        ]
        sftph_main._download_many_archive([pairs[i] for i in order], cred)
        names.append(downloaded[0])
    assert names[0] == names[1]


def test_download_many_archive_keeps_the_archive_when_the_download_fails(
    cred, tmp_path, monkeypatch
):
    calls = _exec_recorder(monkeypatch)

    def cut(*_a, **_k):
        raise sftph.SFTPError("Download failed after 4 attempt(s)")

    monkeypatch.setattr(sftph_main, "download", cut)
    with pytest.raises(sftph.SFTPError, match="Download failed"):
        sftph_main._download_many_archive(
            [("/var/www/uploads/a.txt", str(tmp_path / "a.txt"))], cred
        )
    assert not any(c.startswith("rm -f ") for c in calls)


def test_download_many_archive_fails_when_a_file_is_missing(cred, tmp_path, monkeypatch):
    """A member absent from the archive raises, so download_many falls back
    to per-file and reports the real error for that file."""
    _exec_recorder(monkeypatch)
    fake_download, _ = _fake_remote_archive(tmp_path, ".tar", members=())
    monkeypatch.setattr(sftph_main, "download", fake_download)
    with pytest.raises(Exception, match="missing 1 file"):
        sftph_main._download_many_archive(
            [("/var/www/uploads/a.txt", str(tmp_path / "a.txt"))], cred
        )


def test_download_many_archive_reports_a_failed_build(cred, tmp_path, monkeypatch):
    _exec_recorder(monkeypatch, build_code=1)
    monkeypatch.setattr(
        sftph_main, "download", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no download"))
    )
    with pytest.raises(Exception, match="Remote archive staging/tar failed"):
        sftph_main._download_many_archive(
            [("/var/www/uploads/a.txt", str(tmp_path / "a.txt"))], cred
        )


def test_command_batches_stay_under_the_argument_limit():
    """Linux caps one argument at 128 KiB, and `sh -c` gets the whole command
    as one: a large batch is split, and no name is lost or repeated."""
    names = [f"var/www/{i:06d}-" + "x" * 200 for i in range(2000)]
    batches = sftph_main._command_batches(names)
    assert len(batches) > 1
    assert [n for b in batches for n in b] == names
    for batch in batches:
        assert sum(len(shlex.quote(n)) + 1 for n in batch) <= sftph_main._MAX_REMOTE_COMMAND
    assert sftph_main._command_batches(["a"]) == [["a"]]
    # A tighter limit, for a command that names each file more than once.
    small = sftph_main._command_batches(names, limit=sftph_main._MAX_REMOTE_COMMAND // 3)
    assert len(small) > len(batches)


# ---------------------------------------------------------------------------
# Progress bar (threaded polling wrapper around _run_sftp)
# ---------------------------------------------------------------------------


def test_run_sftp_with_progress_off_tty_delegates_inline(sftp, cred):
    # pytest's stderr is never a TTY, so this exercises the default path every
    # upload/download test above already relies on.
    res = sftph_main._run_sftp_with_progress(
        cred, ["ls -l /"], total=100, probe=lambda: 0, desc="x"
    )
    assert res["code"] == 0
    assert len(sftp.calls) == 1


def test_run_sftp_with_progress_tty_runs_on_worker_thread(sftp, cred, monkeypatch):
    monkeypatch.setattr(sftph_main, "_stderr_is_tty", lambda: True)
    probe_calls = {"n": 0}

    def probe():
        probe_calls["n"] += 1
        return min(probe_calls["n"] * 25, 100)

    res = sftph_main._run_sftp_with_progress(cred, ["ls -l /"], total=100, probe=probe, desc="x")
    assert res["code"] == 0
    assert len(sftp.calls) == 1  # the underlying transfer still ran exactly once
    assert probe_calls["n"] >= 1  # progress was actually polled


def test_run_sftp_with_progress_tty_survives_probe_errors(sftp, cred, monkeypatch):
    # A probe that always raises must never break the transfer itself.
    monkeypatch.setattr(sftph_main, "_stderr_is_tty", lambda: True)

    def bad_probe():
        raise RuntimeError("boom")

    res = sftph_main._run_sftp_with_progress(
        cred, ["ls -l /"], total=100, probe=bad_probe, desc="x"
    )
    assert res["code"] == 0


def test_run_sftp_with_progress_tty_propagates_worker_exception(cred, monkeypatch):
    # Regression test: a Python-level exception inside the worker thread
    # (as opposed to an ordinary non-zero sftp exit code) used to be
    # swallowed by the thread's default excepthook, leaving `result` an
    # empty dict and surfacing as a confusing `KeyError: 'code'` at the
    # call site instead of the real failure. It must now propagate on the
    # main thread, exactly like the inline (non-TTY) path would raise.
    monkeypatch.setattr(sftph_main, "_stderr_is_tty", lambda: True)

    def raising_run_sftp(_cred, _commands, *, extra_env=None):
        raise RuntimeError("disk full")

    monkeypatch.setattr(sftph_main, "_run_sftp", raising_run_sftp)
    with pytest.raises(RuntimeError, match="disk full"):
        sftph_main._run_sftp_with_progress(cred, ["ls -l /"], total=100, probe=lambda: 0, desc="x")


# ---------------------------------------------------------------------------
# remote_tempfile
# ---------------------------------------------------------------------------


def test_remote_tempfile_cleanup_on_success_and_subdir_inclusion(sftp, cred):
    with sftph.remote_tempfile(cred, ext="txt") as (addr, url):
        assert addr.startswith(cred["sftp_destination_path"] + "/")
        assert addr.endswith(".txt")
        assert url.startswith(cred["sftp_https"] + "/")
    # On exit, a delete (rm) is issued for the reserved path.
    assert any(c.batch and c.batch.startswith("rm ") for c in sftp.calls)

    with sftph.remote_tempfile(cred, subdir="batch-42") as (addr, url):
        assert "/batch-42/" in addr
        assert "/batch-42/" in url


def test_remote_tempfile_preserves_original_exception(sftp, cred):
    class UserError(RuntimeError):
        pass

    # Make the cleanup delete fail; the user's exception must still win.
    def boom(*_a, **_k):
        raise RuntimeError("cleanup blew up")

    # Patch delete only for this test so the finally-branch cleanup raises.
    import sftp_helper.main as m

    original_delete = m.delete
    m.delete = boom
    try:
        with pytest.raises(UserError), sftph.remote_tempfile(cred) as (_addr, _url):
            raise UserError("the real problem")
    finally:
        m.delete = original_delete


# ---------------------------------------------------------------------------
# Bounding an established session, not just the connect
# ---------------------------------------------------------------------------
# ConnectTimeout is documented by OpenSSH as "the timeout used when connecting
# to the SSH server": it bounds the TCP connect and the handshake, and nothing
# after them. A session that comes up and then goes quiet mid-transfer is
# waited on forever. ServerAliveInterval/CountMax is the half that covers that,
# and it matters more here because ControlMaster is on -- a wedged master does
# not only hang its own transfer, every later call attaches to the same socket.

_CRED = {"sftp_login": "u", "sftp_host": "h"}


def _opt_values(cred=None, **kw) -> list[str]:
    """Return just the `-o VALUE` payloads from a built option list."""
    opts = sftph_main._ssh_options(cred or _CRED, batch_mode="yes", **kw)
    return [opts[i + 1] for i, tok in enumerate(opts) if tok == "-o"]


def test_both_halves_of_the_timeout_story_are_present() -> None:
    values = _opt_values()
    assert any(v.startswith("ConnectTimeout=") for v in values), "dead host unbounded"
    assert any(v.startswith("ServerAliveInterval=") for v in values), (
        "an established session that stops answering is unbounded"
    )
    assert any(v.startswith("ServerAliveCountMax=") for v in values)


def test_the_keepalive_budget_is_finite() -> None:
    """interval x countmax is how long a dead session survives before failing."""
    values = _opt_values()
    interval = next(int(v.split("=")[1]) for v in values if v.startswith("ServerAliveInterval="))
    count = next(int(v.split("=")[1]) for v in values if v.startswith("ServerAliveCountMax="))
    assert interval > 0
    assert count > 0
    assert interval * count <= 300, "a dead session should fail in minutes, not hours"


def test_the_interval_is_overridable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sftph_main, "_SERVER_ALIVE_INTERVAL", "30")
    assert "ServerAliveInterval=30" in _opt_values()


def test_keepalives_can_be_disabled_deliberately(monkeypatch: pytest.MonkeyPatch) -> None:
    """0 restores OpenSSH's own default of sending none."""
    monkeypatch.setattr(sftph_main, "_SERVER_ALIVE_INTERVAL", "0")
    values = _opt_values()
    assert not any(v.startswith("ServerAlive") for v in values)
    # The connect bound must survive the opt-out.
    assert any(v.startswith("ConnectTimeout=") for v in values)


# ---------------------------------------------------------------------------
# SSH compression: on by default, off by SFTP_HELPER_COMPRESSION=no
# ---------------------------------------------------------------------------
# Gandi's SFTP offers zlib@openssh.com and runs no command, so upload_many goes
# file by file there and SSH compression is the only one it will ever apply.

_REAL_ENSURE_MASTER = sftph_main._ensure_master  # conftest stubs it per test


def test_compression_is_on_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sftph_main, "_COMPRESSION", True)
    assert "Compression=yes" in _opt_values()
    argv, _ = sftph_main._sftp_argv(_CRED)
    assert "Compression=yes" in argv
    argv, _ = sftph_main._ssh_exec_argv(_CRED, "true")
    assert "Compression=yes" in argv


def test_compression_can_be_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sftph_main, "_COMPRESSION", False)
    values = _opt_values()
    assert not any(v.startswith("Compression") for v in values)
    # The other bounds survive the opt-out.
    assert any(v.startswith("ConnectTimeout=") for v in values)
    assert any(v.startswith("ServerAliveInterval=") for v in values)


@pytest.mark.parametrize(
    ("value", "enabled"),
    [
        (None, True),
        ("", True),
        ("yes", True),
        ("1", True),
        ("no", False),
        (" NO ", False),
        ("0", False),
        ("false", False),
        ("off", False),
    ],
)
def test_the_compression_variable_is_read_as_documented(value, enabled) -> None:
    assert sftph_main._compression_enabled(value) is enabled


@pytest.mark.parametrize("enabled", [True, False])
def test_the_master_connection_negotiates_compression_too(
    monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    """Under ControlMaster the master negotiates compression for every call
    attached to it: a master built without the option would silently turn it
    off for the whole run."""
    monkeypatch.setattr(sftph_main, "_COMPRESSION", enabled)
    monkeypatch.setattr(
        sftph_main, "_password_prefix", lambda _c: (["sshpass", "-e"], {"SSHPASS": "x"}, True)
    )
    calls = []
    monkeypatch.setattr(sftph_main, "_system", lambda argv, env: calls.append(argv) or (0, "", ""))
    sftph_main._authenticated.add(sftph_main._control_path(_CRED))
    _REAL_ENSURE_MASTER(_CRED)
    (argv,) = calls
    assert argv[-3:-1] == ["-f", "-N"]
    assert ("Compression=yes" in argv) is enabled


def test_the_master_connection_is_opened_without_the_trace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``ssh -f`` sends its stdio to /dev/null when it detaches, except in
    debug mode: with ``-v`` the detached master kept the stderr pipe that
    _system reads to the end, so every call that opened a master waited for
    it to die, ControlPersist (ten minutes) later. Seen on 2026-12-31: a
    thirteen-file upload to Gandi took forty minutes, one step every ten."""
    monkeypatch.setattr(sftph_main, "_SSH_TRACE", True)
    monkeypatch.setattr(
        sftph_main, "_password_prefix", lambda _c: (["sshpass", "-e"], {"SSHPASS": "x"}, True)
    )
    calls = []
    monkeypatch.setattr(sftph_main, "_system", lambda argv, env: calls.append(argv) or (0, "", ""))
    sftph_main._authenticated.add(sftph_main._control_path(_CRED))
    _REAL_ENSURE_MASTER(_CRED)
    (argv,) = calls
    assert argv[-3:-1] == ["-f", "-N"]
    assert "-v" not in argv
    # The plain calls keep the trace that explains a refused login.
    plain, _ = sftph_main._sftp_argv(_CRED)
    assert "-v" in plain


def test_sftp_and_ssh_share_one_option_builder() -> None:
    """One chokepoint, so a bound cannot be added to one path and miss the other.

    This is the mistake youtube-helper made in the same audit: a timeout added
    to the option builders did not reach the code that built its own options.
    """
    argv, _ = sftph_main._sftp_argv(_CRED)
    assert "ServerAliveInterval=15" in argv


@pytest.mark.parametrize(
    "err",
    [
        "ssh: Could not resolve hostname sftp.exmaple.com: nodename nor servname provided",
        "Host key verification failed.",
        "user@host: Permission denied (publickey,password).",
    ],
)
def test_a_definitive_failure_is_not_retried(cred, tmp_path, monkeypatch, err):
    """The DX review of 2026-12-21 lost 24 s to a mistyped host: four attempts
    at a name that would never resolve. A refused login is never retried
    either, since repeating it is what trips a server's lockout."""
    local = tmp_path / "a.txt"
    local.write_text("AB")
    monkeypatch.setattr(sftph_main, "remote_stat", lambda _path, _cred: None)
    monkeypatch.setattr(
        sftph_main, "_run_sftp", lambda *_a, **_k: {"code": 0, "out": "", "err": ""}
    )
    calls = []

    def refuse(cred_, commands, *, total, probe, desc, progress=True):
        calls.append(commands)
        return {"code": 255, "out": "", "err": err}

    monkeypatch.setattr(sftph_main, "_run_sftp_with_progress", refuse)
    monkeypatch.setattr(sftph_main.time, "sleep", lambda _s: pytest.fail("slept before a retry"))
    with pytest.raises(sftph.SFTPConnectionError) as info:
        sftph.upload(str(local), cred, "/inbox/a.txt", retries=3)
    assert len(calls) == 1
    assert "Upload failed:" not in str(info.value)  # one level of message, not two


def test_a_resumed_upload_feeds_only_its_tail_to_the_meter(cred, tmp_path, monkeypatch):
    """The meter learns the link from bytes actually sent: a reput that
    continues a partial counts the missing tail, not the whole file."""
    size = 3 * MIN_SAMPLE_BYTES
    local = tmp_path / "big.bin"
    local.write_bytes(b"\0" * size)
    commands = []

    def stat(_path, _cred):  # a third is already there until the reput runs
        return {"size": size if commands else size // 3, "mtime": None}

    monkeypatch.setattr(sftph_main, "remote_stat", stat)
    monkeypatch.setattr(
        sftph_main, "_run_sftp", lambda *_a, **_k: {"code": 0, "out": "", "err": ""}
    )

    def transfer(cred_, cmds, *, total, probe, desc, progress=True):
        commands.extend(cmds)
        return {"code": 0, "out": "", "err": "", "seconds": 4.0}

    monkeypatch.setattr(sftph_main, "_run_sftp_with_progress", transfer)
    sftph_main._upload_resumable(cred, str(local), "/inbox/big.bin", desc="x", retries=0)
    assert commands[0].startswith("reput")
    host = sftph_main._target(cred)
    assert sftph_main.METER.throughput(host) == pytest.approx((size - size // 3) / 4.0)


def test_redacted_keeps_the_sftp_keys_and_hides_the_rest():
    """A config shared with other tools: their secrets are counted, never shown."""
    cred = {
        "sftp_host": "h",
        "sftp_login": 1234,
        "sftp_https": "https://h",
        "sftp_passwd": "hunter2",
        "nextcloud_token": "nc",
        "gdrive_client_secret": "gd",
    }
    shown = sftph_main.redacted(cred)
    assert shown == {
        "sftp_host": "h",
        "sftp_login": 1234,
        "sftp_https": "https://h",
        "sftp_passwd": "***",
        "other_keys_hidden": 2,
    }
    assert cred["sftp_passwd"] == "hunter2"  # the input is not mutated


# --- OpenSSH trace (-v) kept apart from stderr, quoted on a refused login ----

_TRACE_DENIED = (
    "debug1: Authenticating to sftp.example.com:22 as 'alice'\n"
    "debug1: Authentications that can continue: publickey,password\n"
    "debug1: Next authentication method: password\n"
    "debug2: we sent a password packet, wait for reply\n"
)


def test_the_trace_is_split_off_and_stderr_keeps_what_it_always_said() -> None:
    stderr = (
        "** WARNING: connection is not using a post-quantum key exchange algorithm.\n"
        + _TRACE_DENIED
        + 'Authenticated to sftp.example.com ([192.0.2.1]:22) using "password".\n'
        "remote open failed: Permission denied\n"
        "Transferred: sent 2652, received 3364 bytes, in 2.9 seconds\n"
        "Bytes per second: sent 908.7, received 1152.6\n"
    )
    kept, trace = sftph_main._split_trace(stderr)
    assert kept == (
        "** WARNING: connection is not using a post-quantum key exchange algorithm.\n"
        "remote open failed: Permission denied\n"
    )
    assert "we sent a password packet" in trace and "Bytes per second" in trace


@pytest.mark.parametrize(
    ("trace", "meaning"),
    [
        (_TRACE_DENIED, "the password reached the server"),
        (
            _TRACE_DENIED.replace("debug2: we sent a password packet, wait for reply\n", "")
            + "debug1: Authentications that can continue: publickey,password\n",
            "the password reached the server",
        ),
        (
            _TRACE_DENIED.replace("debug2: we sent a password packet, wait for reply\n", ""),
            "sent nothing",
        ),
        ("debug1: Authentications that can continue: publickey\n", "no method"),
        (
            "debug1: Remote protocol version 2.0, remote software version OpenSSH_8.4p1\n",
            "before any password",
        ),
    ],
)
def test_the_diagnosis_names_how_far_the_login_went(trace, meaning) -> None:
    steps, said = sftph_main._auth_diagnosis(trace)
    assert steps and meaning in said


def test_no_trace_means_no_diagnosis() -> None:
    assert sftph_main._auth_diagnosis("") == ("", "")


def test_a_refused_login_quotes_the_authentication_steps(monkeypatch) -> None:
    cred = {"sftp_host": "sftp.example.com", "sftp_login": "alice", "sftp_port": 22}
    monkeypatch.setattr(sftph_main._last_call, "trace", _TRACE_DENIED, raising=False)
    with pytest.raises(sftph_main.SFTPConnectionError) as caught:
        sftph_main._raise_if_connect_error(
            "alice@sftp.example.com: Permission denied (publickey,password).", cred, "listing"
        )
    message = str(caught.value)
    assert "we sent a password packet" in message
    assert "the password reached the server" in message
    assert "throttling" not in message


def test_without_a_trace_the_refusal_keeps_the_throttling_hint(monkeypatch) -> None:
    cred = {"sftp_host": "sftp.example.com", "sftp_login": "alice", "sftp_port": 22}
    monkeypatch.setattr(sftph_main._last_call, "trace", "", raising=False)
    with pytest.raises(sftph_main.SFTPConnectionError, match="throttling"):
        sftph_main._raise_if_connect_error(
            "alice@sftp.example.com: Permission denied (publickey,password).", cred, "listing"
        )


@pytest.mark.parametrize("enabled", [True, False])
def test_the_trace_flag_follows_its_variable(monkeypatch, enabled) -> None:
    monkeypatch.setattr(sftph_main, "_SSH_TRACE", enabled)
    cred = {"sftp_host": "sftp.example.com", "sftp_login": "alice", "sftp_port": 22}
    assert ("-v" in sftph_main._ssh_options(cred, batch_mode="yes")) is enabled
