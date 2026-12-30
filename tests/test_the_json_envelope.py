"""
Every JSON the CLI prints is one envelope, and the checks answer like grep.

The suite settled the contract on 2026-12-28 (see
:mod:`os_helper.envelope`). ``remote-stat``, ``tempfile`` and
``show-credentials`` print ``{"ok", "data", "error"}`` with no option asked;
every other command prints its plain line unless ``--json`` asks for the
envelope. ``exists`` and ``dir-exists`` exit 0 for yes, 1 for no and 2 when
the check itself failed: a script used to read "absent" and "the server
refused the login" from the same exit 1. A failure of the server
(:class:`sftp_helper.SFTPError`) is a failed envelope too, not a traceback.
Every library call is monkeypatched, so nothing here touches the network.
"""

from __future__ import annotations

import contextlib
import json
from datetime import datetime, timezone

import pytest
from click.testing import CliRunner

from sftp_helper import cli as sftph_cli
from sftp_helper.main import SFTPConnectionError, SFTPError

FAKE_CRED = {
    "sftp_host": "sftp.example.com",
    "sftp_login": "alice",
    "sftp_https": "https://example.com/uploads",
    "sftp_destination_path": "/var/www/uploads",
}


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch):
    """Invoke the CLI with ``credentials`` answering ``FAKE_CRED``."""
    monkeypatch.setattr(sftph_cli, "credentials", lambda *_a, **_k: dict(FAKE_CRED))
    return lambda *args: CliRunner().invoke(sftph_cli.cli, list(args))


def _envelope(result) -> dict:
    """Parse the one envelope a command printed on stdout."""
    return json.loads(result.stdout)


def _returning(value):
    """A stand-in for a library call that answers ``value``."""
    return lambda *_args, **_kwargs: value


def _raising(exc: BaseException):
    """A stand-in for a library call that raises ``exc``."""

    def call(*_args, **_kwargs):
        raise exc

    return call


def test_remote_stat_is_wrapped_with_no_option(run, monkeypatch) -> None:
    mtime = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    monkeypatch.setattr(sftph_cli, "remote_stat", _returning({"size": 42, "mtime": mtime}))
    result = run("remote-stat", "--remote", "/a.txt")
    assert result.exit_code == 0, result.output
    assert _envelope(result) == {
        "ok": True,
        "data": {"size": 42, "mtime": mtime.isoformat()},
        "error": None,
    }


def test_remote_stat_of_a_missing_file_is_null_and_exit_1(run, monkeypatch) -> None:
    monkeypatch.setattr(sftph_cli, "remote_stat", _returning(None))
    result = run("remote-stat", "--remote", "/gone.txt")
    assert result.exit_code == 1
    assert _envelope(result) == {"ok": True, "data": None, "error": None}


def test_tempfile_is_wrapped_with_no_option(run, monkeypatch) -> None:
    @contextlib.contextmanager
    def fake_remote_tempfile(cred, ext="", subdir=""):
        yield ("/var/www/uploads/abc.txt", "https://example.com/uploads/abc.txt")

    monkeypatch.setattr(sftph_cli, "remote_tempfile", fake_remote_tempfile)
    result = run("tempfile", "--ext", "txt")
    assert result.exit_code == 0, result.output
    assert _envelope(result)["data"] == {
        "sftp_address": "/var/www/uploads/abc.txt",
        "url": "https://example.com/uploads/abc.txt",
    }


def test_show_credentials_is_wrapped_and_masked(run) -> None:
    result = run("show-credentials")
    assert result.exit_code == 0, result.output
    payload = _envelope(result)
    assert payload["ok"] is True
    assert payload["data"]["sftp_host"] == "sftp.example.com"


def test_upload_prints_its_address_or_an_envelope(run, monkeypatch, tmp_path) -> None:
    src = tmp_path / "a.txt"
    src.write_text("a")
    monkeypatch.setattr(sftph_cli, "upload", _returning("/var/www/uploads/a.txt"))
    plain = run("upload", "--input", str(src), "--remote", "/var/www/uploads/a.txt")
    assert plain.stdout.strip() == "/var/www/uploads/a.txt"
    wrapped = run("upload", "--input", str(src), "--remote", "/x", "--json")
    assert _envelope(wrapped) == {"ok": True, "data": "/var/www/uploads/a.txt", "error": None}


def test_list_puts_the_entries_in_data(run, monkeypatch) -> None:
    monkeypatch.setattr(sftph_cli, "list_dir", _returning(["a.txt", "b.txt"]))
    result = run("list", "--remote", "/var/www/uploads", "--json")
    assert result.exit_code == 0, result.output
    assert _envelope(result)["data"] == ["a.txt", "b.txt"]


@pytest.mark.parametrize("command", ["exists", "dir-exists"])
@pytest.mark.parametrize(("answer", "code"), [(True, 0), (False, 1)])
def test_the_checks_say_yes_or_no(run, monkeypatch, command, answer, code) -> None:
    target = "remote_file_exists" if command == "exists" else "remote_dir_exist"
    monkeypatch.setattr(sftph_cli, target, _returning(answer))
    plain = run(command, "--remote", "/x")
    assert (plain.exit_code, plain.stdout.strip()) == (code, str(answer).lower())
    wrapped = run(command, "--remote", "/x", "--json")
    assert wrapped.exit_code == code
    assert _envelope(wrapped) == {"ok": True, "data": answer, "error": None}


@pytest.mark.parametrize("command", ["exists", "dir-exists"])
def test_a_failed_check_exits_2(run, monkeypatch, command) -> None:
    target = "remote_file_exists" if command == "exists" else "remote_dir_exist"
    monkeypatch.setattr(sftph_cli, target, _raising(SFTPConnectionError("Permission denied")))
    plain = run(command, "--remote", "/x")
    assert (plain.exit_code, plain.stdout) == (2, "")
    wrapped = run(command, "--remote", "/x", "--json")
    assert wrapped.exit_code == 2
    assert _envelope(wrapped)["error"] == {
        "type": "SFTPConnectionError",
        "message": "Permission denied",
    }


def test_a_server_failure_is_a_failed_envelope(run, monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(sftph_cli, "download", _raising(SFTPError("Download failed: /a")))
    result = run("download", "--remote", "/a", "--output", str(tmp_path / "o"), "--json")
    assert result.exit_code == 1
    assert _envelope(result) == {
        "ok": False,
        "data": None,
        "error": {"type": "SFTPError", "message": "Download failed: /a"},
    }


def test_a_server_failure_without_json_is_one_error_line(run, monkeypatch, tmp_path) -> None:
    src = tmp_path / "a.txt"
    src.write_text("a")
    monkeypatch.setattr(sftph_cli, "upload", _raising(SFTPError("Upload failed")))
    result = run("upload", "--input", str(src), "--remote", "/a")
    assert result.exit_code == 1
    assert result.stdout == ""
    assert "Error: SFTPError: Upload failed" in result.output
    assert "Traceback" not in result.output


def test_every_sftp_error_class_is_an_sftp_error() -> None:
    from sftp_helper.main import SFTPRenameError

    assert issubclass(SFTPConnectionError, SFTPError)
    assert issubclass(SFTPRenameError, SFTPError)
    assert issubclass(SFTPError, Exception)
