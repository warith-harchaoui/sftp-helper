"""``_system``, the one place a process starts, run on a real child.

Every other test stubs ``_system``; this one runs a Python child that writes
what OpenSSH writes in practice: a multibyte character half escaped
(``字`` came back as ``b"\\xe5\\\\255\\\\227"`` from the macOS client), CRLF
line ends from a Windows server, a ``-v`` trace line, a non-zero exit.
"""

import logging
import sys

from sftp_helper import main as sftph_main

SECRET = "s3cr3t-never-logged"

CHILD = r"""
import os, sys
sys.stdout.buffer.write(b"\xe5\\255\\227 name\r\nnext\rline\n")
sys.stdout.buffer.write(("env=" + os.environ["SFTP_HELPER_TEST_EXTRA"] + "\n").encode())
sys.stdout.buffer.write(("inherited=" + os.environ["SFTP_HELPER_TEST_INHERITED"] + "\n").encode())
sys.stderr.buffer.write(b"debug1: Reading configuration data\r\n")
sys.stderr.buffer.write(b"remote open \xe5\\255\\227: Permission denied\r\n")
sys.exit(3)
"""


def test_system_reads_code_stray_bytes_and_merged_env(monkeypatch, caplog) -> None:
    monkeypatch.setenv("SFTP_HELPER_TEST_INHERITED", "yes")
    env = {"SFTP_HELPER_TEST_EXTRA": "extra", "SSHPASS": SECRET}
    with caplog.at_level(logging.DEBUG):
        code, out, err = sftph_main._system([sys.executable, "-c", CHILD], env)

    # The exit code comes back as it is, never raised on.
    assert code == 3
    # The stray byte alone becomes U+FFFD; every line end reads as "\n".
    assert out == "�\\255\\227 name\nnext\nline\nenv=extra\ninherited=yes\n"
    # The -v trace goes aside; stderr keeps the rest.
    assert err == "remote open �\\255\\227: Permission denied\n"
    assert "debug1: Reading configuration data" in sftph_main._last_call.trace

    # One "Executing:" line, written by sftp-helper, none by os-helper, no secret.
    messages = [record.getMessage() for record in caplog.records]
    assert sum(m.startswith("Executing:") for m in messages) == 1
    assert not any("Executing system command" in m for m in messages)
    assert not any(SECRET in m for m in messages)


def test_system_names_utf8_so_windows_skips_the_code_page(monkeypatch) -> None:
    # On POSIX os-helper decodes UTF-8 either way; on Windows only an explicit
    # encoding stops a line with one stray byte from being read in cp1252.
    seen = {}

    def spy(argv, **kwargs):
        seen.update(kwargs)
        return {"out": "", "err": "", "code": 0}

    monkeypatch.setattr(sftph_main.osh, "system", spy)
    sftph_main._system(["sftp", "-b", "batch"], {})
    assert seen["encoding"] == "utf-8"
    assert seen["check_exitcode"] is False and seen["log"] is False
