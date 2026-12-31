"""``remote_tempfile`` mints the name it documents: 128 bits as 32 hex chars."""

import re

from sftp_helper import main as sftph_main

CRED = {
    "sftp_host": "sftp.example.com",
    "sftp_login": "alice",
    "sftp_https": "https://example.com/uploads",
    "sftp_destination_path": "/var/www/uploads",
}


def test_remote_tempfile_name_is_32_hex_chars_and_fresh(monkeypatch) -> None:
    monkeypatch.setattr(sftph_main, "delete", lambda *_a, **_k: None)
    names = set()
    for _ in range(3):
        with sftph_main.remote_tempfile(CRED, ext="txt") as (addr, url):
            name = addr.rsplit("/", 1)[1]
            assert re.fullmatch(r"[0-9a-f]{32}\.txt", name), name
            assert url == f"{CRED['sftp_https']}/{name}"
            names.add(name)
    assert len(names) == 3
