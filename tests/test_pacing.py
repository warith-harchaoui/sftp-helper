"""Pacing: jittered gaps between contacts, backoff only after earlier success."""

import hashlib
import logging
import os
import sys

import pytest

from sftp_helper import main as sftph_main

# Captured at import, before the conftest fixture stubs them for every other test.
REAL_ENSURE_MASTER = sftph_main._ensure_master
REAL_MASTER_ALIVE = sftph_main._master_alive

CRED = {"sftp_host": "example.org", "sftp_login": "u", "sftp_port": 22}
DENIED = "u@example.org: Permission denied (publickey,password).\n"


def _clock(monkeypatch):
    """Fake monotonic clock advanced by time.sleep; returns the list of sleeps."""
    now = [1000.0]
    sleeps = []
    monkeypatch.setattr(sftph_main.time, "monotonic", lambda: now[0])

    def fake_sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(sftph_main.time, "sleep", fake_sleep)
    return sleeps


def test_gap_between_two_contacts_is_random_and_in_range(monkeypatch):
    sleeps = _clock(monkeypatch)
    monkeypatch.setattr(sftph_main, "_PACE_CONNECT", (1.5, 4.0))
    monkeypatch.setattr(sftph_main, "_system", lambda argv, env: (0, "", ""))
    for _ in range(6):
        sftph_main._remote(CRED, ["sftp"], {})
    assert len(sleeps) == 5  # the first contact never waits
    assert all(1.5 <= s <= 4.0 for s in sleeps)
    assert len(set(sleeps)) > 1  # jittered, not a fixed interval


def test_live_master_uses_the_shorter_gap(monkeypatch):
    sleeps = _clock(monkeypatch)
    monkeypatch.setattr(sftph_main, "_PACE_CONNECT", (10.0, 10.0))
    monkeypatch.setattr(sftph_main, "_PACE_REUSE", (0.3, 1.5))
    monkeypatch.setattr(sftph_main, "_master_alive", lambda _c: True)
    monkeypatch.setattr(sftph_main, "_system", lambda argv, env: (0, "", ""))
    sftph_main._remote(CRED, ["sftp"], {})
    sftph_main._remote(CRED, ["sftp"], {})
    assert len(sleeps) == 1 and 0.3 <= sleeps[0] <= 1.5


def test_first_login_refused_is_not_retried(monkeypatch):
    sleeps = _clock(monkeypatch)
    calls = []

    def fake_system(argv, env):
        calls.append(argv)
        return 255, "", DENIED

    monkeypatch.setattr(sftph_main, "_system", fake_system)
    code, _out, err = sftph_main._remote(CRED, ["sftp"], {})
    assert code == 255 and "Permission denied" in err
    assert len(calls) == 1 and sleeps == []


def test_refusal_after_success_backs_off_at_least_a_minute(monkeypatch):
    sleeps = _clock(monkeypatch)
    answers = iter([(0, "ok", ""), (255, "", DENIED), (255, "", DENIED), (0, "ok", "")])
    monkeypatch.setattr(sftph_main, "_system", lambda argv, env: next(answers))
    sftph_main._remote(CRED, ["sftp"], {})
    code, out, _err = sftph_main._remote(CRED, ["sftp"], {})
    assert (code, out) == (0, "ok")
    assert len(sleeps) == 2 and all(s >= 60 for s in sleeps)


def test_refusals_stop_after_the_retry_budget(monkeypatch):
    _clock(monkeypatch)
    monkeypatch.setattr(sftph_main, "_REFUSAL_RETRIES", 2)
    answers = iter([(0, "", "")] + [(255, "", DENIED)] * 10)
    calls = []

    def fake_system(argv, env):
        calls.append(1)
        return next(answers)

    monkeypatch.setattr(sftph_main, "_system", fake_system)
    sftph_main._remote(CRED, ["sftp"], {})
    code, _o, _e = sftph_main._remote(CRED, ["sftp"], {})
    assert code == 255 and len(calls) == 1 + 3


def test_backoff_is_full_jitter_and_capped():
    for attempt in range(12):
        d = sftph_main._backoff_delay(attempt)
        assert 0 <= d <= min(sftph_main._BACKOFF_CAP, 2.0 * 2**attempt)
    assert sftph_main._backoff_delay(0, floor=60) >= 60


def test_env_range_parsing(monkeypatch):
    monkeypatch.setenv("X_PACE", "4,1")
    assert sftph_main._env_range("X_PACE", (0, 0)) == (1.0, 4.0)
    monkeypatch.setenv("X_PACE", "nope")
    assert sftph_main._env_range("X_PACE", (2.0, 3.0)) == (2.0, 3.0)


def _password_auth(monkeypatch):
    monkeypatch.setattr(
        sftph_main, "_password_prefix", lambda _c: (["sshpass", "-e"], {"SSHPASS": "x"}, True)
    )
    calls = []

    def fake_system(argv, env):
        calls.append(argv)
        return 0, "", ""

    monkeypatch.setattr(sftph_main, "_system", fake_system)
    return calls


def test_master_waits_for_a_first_successful_login(monkeypatch):
    _clock(monkeypatch)
    calls = _password_auth(monkeypatch)
    REAL_ENSURE_MASTER(CRED)
    assert calls == []  # never logged in yet: no master attempt
    sftph_main._authenticated.add(sftph_main._control_path(CRED))
    REAL_ENSURE_MASTER(CRED)
    assert len(calls) == 1 and calls[0][-3:] == ["-f", "-N", "u@example.org"]
    assert "ControlMaster=yes" in calls[0]


def test_failed_master_is_not_retried_for_ten_minutes(monkeypatch):
    _clock(monkeypatch)
    _password_auth(monkeypatch)
    calls = []

    def refusing(argv, env):
        calls.append(argv)
        return 255, "", DENIED

    monkeypatch.setattr(sftph_main, "_system", refusing)
    sftph_main._authenticated.add(sftph_main._control_path(CRED))
    REAL_ENSURE_MASTER(CRED)
    REAL_ENSURE_MASTER(CRED)
    assert len(calls) == 1
    sftph_main.time.sleep(sftph_main._MASTER_RETRY_AFTER + 1)
    REAL_ENSURE_MASTER(CRED)
    assert len(calls) == 2


def test_key_auth_never_opens_a_master_by_hand(monkeypatch):
    _clock(monkeypatch)
    monkeypatch.setattr(sftph_main, "_password_prefix", lambda _c: ([], {}, False))
    calls = []
    monkeypatch.setattr(sftph_main, "_system", lambda argv, env: calls.append(argv) or (0, "", ""))
    sftph_main._authenticated.add(sftph_main._control_path(CRED))
    REAL_ENSURE_MASTER(CRED)
    assert calls == []


def _refusing_server(monkeypatch):
    """Every contact refused at login; returns the list of contacts made."""
    _clock(monkeypatch)
    calls = []

    def fake_system(argv, env):
        calls.append(argv)
        return 255, "", DENIED

    monkeypatch.setattr(sftph_main, "_system", fake_system)
    return calls


def test_upload_stops_at_the_first_refused_login(monkeypatch, tmp_path):
    calls = _refusing_server(monkeypatch)
    local = tmp_path / "f.txt"
    local.write_text("hi")
    try:
        sftph_main._upload_resumable(CRED, str(local), "/a", desc="f", retries=3, progress=False)
    except sftph_main.SFTPConnectionError:
        pass
    else:
        raise AssertionError("a refused login must raise SFTPConnectionError")
    assert len(calls) == 1


def test_download_stops_at_the_first_refused_login(monkeypatch, tmp_path):
    calls = _refusing_server(monkeypatch)
    try:
        sftph_main._download_resumable(
            CRED, "/a", str(tmp_path / "a"), desc="a", retries=3, sha256=None, progress=False
        )
    except sftph_main.SFTPConnectionError:
        pass
    else:
        raise AssertionError("a refused login must raise SFTPConnectionError")
    assert len(calls) == 1


def test_a_call_is_timed_without_its_pacing_pause(monkeypatch):
    """The throughput meter divides by "seconds": a 0.3 to 4 s pause counted
    in it would make a link look several times slower than it is."""
    now = [1000.0]
    monkeypatch.setattr(sftph_main.time, "monotonic", lambda: now[0])

    def fake_sleep(seconds):
        now[0] += seconds

    def fake_system(argv, env):
        now[0] += 2.0  # the transfer itself
        return 0, "", ""

    monkeypatch.setattr(sftph_main.time, "sleep", fake_sleep)
    monkeypatch.setattr(sftph_main, "_PACE_CONNECT", (5.0, 5.0))
    monkeypatch.setattr(sftph_main, "_system", fake_system)
    assert sftph_main._run_sftp(CRED, ["ls"])["seconds"] == 2.0
    # The second contact waits 5 s first; only the 2 s of the call count.
    assert sftph_main._run_sftp(CRED, ["ls"])["seconds"] == 2.0


def test_refusal_retries_read_zero_as_zero(monkeypatch):
    """`int(raw or 3)` turned "0" into 3: retries after a refusal could not be
    switched off. Empty or absent keeps the default; garbage keeps it too."""
    name = "SFTP_HELPER_REFUSAL_RETRIES"
    default = sftph_main._DEFAULT_REFUSAL_RETRIES
    monkeypatch.delenv(name, raising=False)
    assert sftph_main._env_retries(name, default) == default
    for raw, expected in [("0", 0), (" 0 ", 0), ("", default), ("  ", default), ("5", 5)]:
        monkeypatch.setenv(name, raw)
        assert sftph_main._env_retries(name, default) == expected, raw
    for raw in ("-1", "three", "1.5"):
        monkeypatch.setenv(name, raw)
        assert sftph_main._env_retries(name, default) == default, raw


def test_zero_refusal_retries_never_retries(monkeypatch):
    """With 0, a refusal after an earlier success comes back at once: one
    call, no backoff sleep, no second login."""
    sleeps = _clock(monkeypatch)
    monkeypatch.setattr(sftph_main, "_REFUSAL_RETRIES", 0)
    answers = iter([(0, "", ""), (255, "", DENIED), (0, "ok", "")])
    calls = []

    def fake_system(argv, env):
        calls.append(1)
        return next(answers)

    monkeypatch.setattr(sftph_main, "_system", fake_system)
    sftph_main._remote(CRED, ["sftp"], {})
    code, _o, err = sftph_main._remote(CRED, ["sftp"], {})
    assert code == 255 and "Permission denied" in err
    assert len(calls) == 2
    assert all(s < 60 for s in sleeps)  # pacing gaps only, never the refusal backoff


def test_control_socket_name_is_the_sha256_of_the_target():
    """The socket name must not move: a running master would be orphaned."""
    key = f"{CRED['sftp_login']}@{CRED['sftp_host']}:{CRED['sftp_port']}"
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
    assert sftph_main._control_path(CRED).endswith(f"sftp-helper-cm-{digest}.sock")


@pytest.mark.skipif(sys.platform == "win32", reason="a POSIX shell script stands in for ssh")
@pytest.mark.parametrize(("exit_code", "alive"), [(0, True), (255, False)])
def test_master_alive_reads_the_exit_code_quietly(
    monkeypatch, tmp_path, caplog, exit_code, alive
):
    """``ssh -O check`` decides from its exit code, without logging the probe."""
    fake_ssh = tmp_path / "ssh"
    fake_ssh.write_text(f"#!/bin/sh\nexit {exit_code}\n")
    fake_ssh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    socket = tmp_path / "cm.sock"
    socket.write_text("")
    monkeypatch.setattr(sftph_main, "_control_path", lambda _cred: str(socket))
    with caplog.at_level(logging.INFO):
        assert REAL_MASTER_ALIVE(CRED) is alive
    assert "-O check" not in caplog.text
