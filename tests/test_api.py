"""
Tests for the FastAPI HTTP surface.

The read/action endpoints below are tested functionally: the server-side
credential snapshot is patched via the ``authed`` fixture (so
``_cred_or_503()`` proceeds instead of always 503'ing, which is this
suite's default with no real SFTP target configured), and the single
``sftp_helper.main`` function each endpoint calls is monkeypatched — the
same boundary ``test_sftp_helper.py`` and ``test_cli.py`` mock at. No live
SFTP server is ever contacted.

Usage Example
-------------
>>> #   pytest tests/test_api.py

Author
------
Warith Harchaoui, Ph.D. — https://linkedin.com/in/warith-harchaoui/
"""

from __future__ import annotations

import contextlib
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest

# FastAPI is in the ``[api]`` optional extra — skip cleanly otherwise.
fastapi = pytest.importorskip("fastapi")
httpx = pytest.importorskip("httpx")

from fastapi import HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

FAKE_CRED = {
    "sftp_host": "sftp.example.com",
    "sftp_login": "alice",
    "sftp_https": "https://example.com/uploads",
    "sftp_destination_path": "/var/www/uploads",
    "sftp_passwd": "hunter2",
}


@pytest.fixture(scope="module")
def client():
    """Yield a TestClient bound to the sftp-helper FastAPI app."""
    from sftp_helper.api import app

    with TestClient(app) as c:
        yield c


@pytest.fixture
def authed(monkeypatch):
    """Patch the server-side credential snapshot so ``_cred_or_503()``
    proceeds instead of the always-503 branch this suite otherwise runs
    under (no real SFTP target configured). Returns the fake cred dict so
    tests can assert against its fields (e.g. the masked password)."""
    import sftp_helper.api as api_mod

    monkeypatch.setattr(api_mod, "_SERVER_CRED", dict(FAKE_CRED))
    return FAKE_CRED


# ---------------------------------------------------------------------------
# Meta / wiring
# ---------------------------------------------------------------------------


def test_health_returns_ok(client):
    """``/health`` should return 200 + ``{"status": "ok"}``."""
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_openapi_lists_expected_endpoints_with_expected_shapes(client):
    """The OpenAPI spec lists every route, and spot-checks two request/
    response contracts that matter to callers: ``/upload``'s ``overwrite``
    default and ``/remote-stat``'s required ``remote`` query param."""
    r = client.get("/openapi.json")
    assert r.status_code == 200
    schema = r.json()
    paths = schema["paths"]
    expected = {
        "/health",
        "/show-credentials",
        "/normalize-path",
        "/strip-path",
        "/exists",
        "/dir-exists",
        "/list",
        "/remote-stat",
        "/upload",
        "/download",
        "/delete",
        "/mkdir",
        "/tempfile",
    }
    assert expected.issubset(set(paths.keys()))

    body_schema_ref = paths["/upload"]["post"]["requestBody"]["content"]["multipart/form-data"][
        "schema"
    ]["$ref"]
    body_schema_name = body_schema_ref.rsplit("/", 1)[-1]
    props = schema["components"]["schemas"][body_schema_name]["properties"]
    # The flag is off-by-default on the wire: FastAPI 0.147 reads an omitted
    # boolean form field as False regardless of the declared default, so an
    # on-by-default `overwrite` could not survive. The retired name stays in
    # the schema -- a Form field cannot be hidden from the body model -- but
    # carries `deprecated` so clients and MCP consumers are warned off it.
    assert props["no_overwrite"]["type"] == "boolean"
    assert props["no_overwrite"]["default"] is False
    assert props["overwrite"]["deprecated"] is True

    stat_params = {p["name"]: p for p in paths["/remote-stat"]["get"]["parameters"]}
    assert stat_params["remote"]["required"] is True


def test_docs_endpoint_is_served(client):
    """``/docs`` should serve the Swagger UI landing HTML."""
    r = client.get("/docs")
    assert r.status_code == 200
    assert "swagger" in r.text.lower() or "openapi" in r.text.lower()


# ---------------------------------------------------------------------------
# Exception mapping
# ---------------------------------------------------------------------------


def test_value_error_maps_to_400_not_500(client):
    """A library ValueError (e.g. an unsafe path) is a 400, not an opaque 500."""
    r = client.get("/normalize-path", params={"path": "foo\nbar"})
    assert r.status_code == 400
    assert "detail" in r.json()


def test_missing_credentials_maps_to_503_not_generic_500(client):
    """``_cred_or_503``'s HTTPException(503) isn't swallowed by the generic
    Exception handler — it must keep its own status code, not become a 502.
    This suite runs with no ``authed`` fixture applied here, so the server
    genuinely has no credentials loaded."""
    r = client.get("/show-credentials")
    assert r.status_code == 503


def test_sftp_error_handler_reraises_http_exception_unchanged():
    """``_sftp_error_handler``'s ``isinstance`` guard must pass an
    ``HTTPException`` through unchanged rather than flatten it to a 502.
    Under FastAPI's normal routing, a more specific default handler already
    catches ``HTTPException`` before this generic one ever sees it, so the
    guard can only be exercised by calling the handler directly — this is
    what keeps ``_cred_or_503``'s 503 correct if that routing precedence
    ever changes."""
    import sftp_helper.api as api_mod

    exc = HTTPException(status_code=503, detail="no creds")
    with pytest.raises(HTTPException) as excinfo:
        api_mod._sftp_error_handler(None, exc)
    assert excinfo.value is exc


# ---------------------------------------------------------------------------
# Pure / read endpoints
# ---------------------------------------------------------------------------


def test_normalize_path_endpoint_is_pure(client):
    """``/normalize-path`` needs no credentials and no network — pure helper."""
    r = client.get("/normalize-path", params={"path": "foo/bar///"})
    assert r.status_code == 200
    assert r.json() == {"path": "/foo/bar"}


def test_show_credentials_endpoint_masks_password(client, authed):
    r = client.get("/show-credentials")
    assert r.status_code == 200
    body = r.json()
    assert body["sftp_passwd"] == "***"
    assert body["sftp_host"] == authed["sftp_host"]


def test_strip_path_endpoint(client, authed, monkeypatch):
    import sftp_helper.api as api_mod

    monkeypatch.setattr(api_mod, "strip_sftp_path", lambda *_a, **_k: "/foo/bar")
    r = client.get("/strip-path", params={"address": "sftp://host/foo/bar"})
    assert r.status_code == 200
    assert r.json() == {"path": "/foo/bar"}


def test_exists_and_dir_exists_endpoints(client, authed, monkeypatch):
    """Both probes return ``{"exists": bool, "remote": ...}`` with a 200
    either way — unlike the CLI, the HTTP surface has no reason to encode
    "missing" as a non-2xx status."""
    import sftp_helper.api as api_mod

    monkeypatch.setattr(api_mod, "remote_file_exists", lambda *_a, **_k: True)
    r = client.get("/exists", params={"remote": "/var/www/uploads/a.txt"})
    assert r.status_code == 200
    assert r.json() == {"exists": True, "remote": "/var/www/uploads/a.txt"}

    monkeypatch.setattr(api_mod, "remote_file_exists", lambda *_a, **_k: False)
    r = client.get("/exists", params={"remote": "/var/www/uploads/a.txt"})
    assert r.json()["exists"] is False

    monkeypatch.setattr(api_mod, "remote_dir_exist", lambda *_a, **_k: True)
    r = client.get("/dir-exists", params={"remote": "/var/www/uploads"})
    assert r.status_code == 200
    assert r.json() == {"exists": True, "remote": "/var/www/uploads"}


def test_list_endpoint_forwards_recursive_flag(client, authed, monkeypatch):
    import sftp_helper.api as api_mod

    calls = []

    def fake_list_dir(remote, cred, *, recursive):
        calls.append((remote, recursive))
        return ["a.txt", "sub/b.txt"] if recursive else ["a.txt"]

    monkeypatch.setattr(api_mod, "list_dir", fake_list_dir)

    r = client.get("/list", params={"remote": "/var/www/uploads"})
    assert r.status_code == 200
    assert r.json()["entries"] == ["a.txt"]
    assert calls[-1] == ("/var/www/uploads", False)

    r = client.get("/list", params={"remote": "/var/www/uploads", "recursive": "true"})
    assert r.json()["entries"] == ["a.txt", "sub/b.txt"]
    assert calls[-1] == ("/var/www/uploads", True)


def test_remote_stat_endpoint_found_and_missing(client, authed, monkeypatch):
    import sftp_helper.api as api_mod

    mtime = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    monkeypatch.setattr(api_mod, "remote_stat", lambda *_a, **_k: {"size": 42, "mtime": mtime})
    r = client.get("/remote-stat", params={"remote": "/var/www/uploads/a.txt"})
    assert r.status_code == 200
    body = r.json()
    assert body == {
        "exists": True,
        "remote": "/var/www/uploads/a.txt",
        "size": 42,
        "mtime": mtime.isoformat(),
    }

    monkeypatch.setattr(api_mod, "remote_stat", lambda *_a, **_k: None)
    r = client.get("/remote-stat", params={"remote": "/var/www/uploads/missing.txt"})
    assert r.status_code == 200
    assert r.json() == {"exists": False, "remote": "/var/www/uploads/missing.txt"}


# ---------------------------------------------------------------------------
# Action endpoints
# ---------------------------------------------------------------------------


def test_upload_endpoint_success_returns_address_and_cleans_up_temp_dir(
    client, authed, monkeypatch
):
    import sftp_helper.api as api_mod

    captured = {}

    def fake_upload(src, _cred, remote, *, overwrite):
        assert Path(src).exists()
        captured["tmp_dir"] = Path(src).parent
        captured["remote"] = remote
        captured["overwrite"] = overwrite
        return "/var/www/uploads/a.txt"

    monkeypatch.setattr(api_mod, "upload", fake_upload)
    r = client.post(
        "/upload", files={"file": ("a.txt", b"hello")}, data={"remote": "/var/www/uploads/a.txt"}
    )
    assert r.status_code == 200
    assert r.json() == {"sftp_address": "/var/www/uploads/a.txt"}
    assert captured["remote"] == "/var/www/uploads/a.txt"
    # Omitting the flag must still mean "overwrite". FastAPI 0.147 reads an
    # omitted boolean form field as False whatever default is declared, which
    # is why the wire field is the off-by-default `no_overwrite` and not an
    # on-by-default `overwrite`.
    assert captured["overwrite"] is True
    # The background cleanup task runs before TestClient returns.
    assert not captured["tmp_dir"].exists()


def test_upload_endpoint_no_overwrite_is_forwarded(client, authed, monkeypatch):
    """``no_overwrite=true`` must reach :func:`upload` as ``overwrite=False``.

    The off-by-default spelling is the whole point of the flag: it is the one
    shape FastAPI's unchecked-checkbox semantics cannot invert.
    """
    import sftp_helper.api as api_mod

    captured = {}

    def fake_upload(src, _cred, remote, *, overwrite):
        captured["overwrite"] = overwrite
        return "/var/www/uploads/a.txt"

    monkeypatch.setattr(api_mod, "upload", fake_upload)
    r = client.post(
        "/upload",
        files={"file": ("a.txt", b"hello")},
        data={"remote": "/var/www/uploads/a.txt", "no_overwrite": "true"},
    )
    assert r.status_code == 200
    assert captured["overwrite"] is False


def test_upload_endpoint_rejects_the_retired_overwrite_flag(client, authed, monkeypatch):
    """A client still sending ``overwrite`` gets a 400, never a silent flip.

    FastAPI ignores unknown form fields, so without this guard an old client
    sending ``overwrite=false`` would be silently promoted to overwriting and
    would clobber the file it asked us to preserve. The upload must not even
    be attempted.
    """
    import sftp_helper.api as api_mod

    def fake_upload(*_a, **_k):  # pragma: no cover - must never run
        raise AssertionError("upload() must not be reached for a retired flag")

    monkeypatch.setattr(api_mod, "upload", fake_upload)
    r = client.post(
        "/upload",
        files={"file": ("a.txt", b"hello")},
        data={"remote": "/var/www/uploads/a.txt", "overwrite": "false"},
    )
    assert r.status_code == 400
    detail = r.json()["detail"]
    assert "`overwrite`" in detail
    assert "`no_overwrite`" in detail


def test_upload_endpoint_failure_cleans_up_temp_dir_synchronously(client, authed, monkeypatch):
    """FastAPI only wires a ``background: BackgroundTasks`` parameter onto
    the outgoing Response when the endpoint returns normally. When
    ``upload()`` raises, the generic Exception handler builds a brand-new
    JSONResponse that never carries this request's background tasks, so a
    task queued via ``background.add_task`` before the raise would silently
    never run. ``upload_endpoint`` must therefore clean up synchronously in
    an ``except`` block (mirroring ``download_endpoint``)."""
    import sftp_helper.api as api_mod

    captured: dict = {}

    def failing_upload(src, _cred, _remote, *, overwrite=True):
        assert Path(src).exists()
        captured["tmp_dir"] = Path(src).parent
        raise Exception("simulated SFTP failure")

    monkeypatch.setattr(api_mod, "upload", failing_upload)

    # Starlette's TestClient re-raises the original exception by default
    # (``raise_server_exceptions=True``) even though `_sftp_error_handler`
    # would turn it into a clean 502 for a real deployed server — see
    # `ServerErrorMiddleware`, which always re-raises after sending its
    # response so tooling like this can observe the underlying error. What
    # matters here is that `upload_endpoint`'s own `except` block (which
    # runs well before that middleware) has already fired by this point.
    with pytest.raises(Exception, match="simulated SFTP failure"):
        client.post("/upload", files={"file": ("a.txt", b"hello")})
    assert not captured["tmp_dir"].exists()


def test_download_endpoint_success_streams_file_and_cleans_up_temp_dir(client, authed, monkeypatch):
    import sftp_helper.api as api_mod

    captured = {}

    def fake_download(remote, _cred, local):
        captured["remote"] = remote
        captured["tmp_dir"] = Path(local).parent
        Path(local).write_bytes(b"file contents")
        return local

    monkeypatch.setattr(api_mod, "download", fake_download)
    r = client.get("/download", params={"remote": "/var/www/uploads/a.txt"})
    assert r.status_code == 200
    assert r.content == b"file contents"
    assert "a.txt" in r.headers["content-disposition"]
    assert not captured["tmp_dir"].exists()


def test_download_endpoint_failure_cleans_up_temp_dir_synchronously(client, authed, monkeypatch):
    """Mirrors the upload-side failure test: the ``except`` block must clean
    up synchronously since a raised exception never reaches the background
    task registered on the (never-sent) success response."""
    import sftp_helper.api as api_mod

    captured: dict = {}

    def failing_download(_remote, _cred, local):
        captured["tmp_dir"] = Path(local).parent
        raise Exception("simulated SFTP failure")

    monkeypatch.setattr(api_mod, "download", failing_download)
    with pytest.raises(Exception, match="simulated SFTP failure"):
        client.get("/download", params={"remote": "/var/www/uploads/a.txt"})
    assert not captured["tmp_dir"].exists()


def test_delete_endpoint_returns_deleted_flag(client, authed, monkeypatch):
    import sftp_helper.api as api_mod

    monkeypatch.setattr(api_mod, "delete", lambda *_a, **_k: True)
    r = client.delete("/delete", params={"remote": "/var/www/uploads/a.txt"})
    assert r.status_code == 200
    assert r.json() == {"deleted": True, "remote": "/var/www/uploads/a.txt"}

    monkeypatch.setattr(api_mod, "delete", lambda *_a, **_k: False)
    r = client.delete("/delete", params={"remote": "/var/www/uploads/a.txt"})
    assert r.json()["deleted"] is False


def test_mkdir_endpoint_creates_and_confirms(client, authed, monkeypatch):
    import sftp_helper.api as api_mod

    calls = []
    monkeypatch.setattr(api_mod, "make_remote_directory", lambda remote, cred: calls.append(remote))
    r = client.post("/mkdir", data={"remote": "/var/www/uploads/a/b/c"})
    assert r.status_code == 200
    assert r.json() == {"created": True, "remote": "/var/www/uploads/a/b/c"}
    assert calls == ["/var/www/uploads/a/b/c"]


def test_tempfile_endpoint_reserves_and_returns_payload(client, authed, monkeypatch):
    import sftp_helper.api as api_mod

    @contextlib.contextmanager
    def fake_remote_tempfile(cred, ext="", subdir=""):
        assert ext == "txt"
        assert subdir == "batch-42"
        yield ("/var/www/uploads/abc123.txt", "https://example.com/uploads/abc123.txt")

    monkeypatch.setattr(api_mod, "remote_tempfile", fake_remote_tempfile)
    r = client.post("/tempfile", data={"ext": "txt", "subdir": "batch-42"})
    assert r.status_code == 200
    assert r.json() == {
        "sftp_address": "/var/www/uploads/abc123.txt",
        "url": "https://example.com/uploads/abc123.txt",
    }


def test_importing_the_api_writes_nothing_to_stderr() -> None:
    """A library module must be silent about a condition it handles.

    `_load_server_cred` deliberately tolerates absent credentials — it returns
    `{}` and the endpoints raise 503 lazily — but os-helper's config loader
    logs at ERROR *and* raises, so the handled absence was still printed for
    the caller. Importing `sftp_helper.api` with no credentials is normal
    (inspecting routes, the smoke tests, an MCP host starting up), and an MCP
    host shows that stderr to the user.

    Run in a subprocess with a cleared environment: in-process the module is
    already imported, and the whole point is what happens on a fresh import
    with nothing configured.
    """
    import subprocess
    import sys

    result = subprocess.run(
        [sys.executable, "-c", "import sftp_helper.api, sftp_helper.mcp"],
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", "")},
    )
    assert result.returncode == 0, result.stderr
    assert result.stderr.strip() == "", f"import wrote to stderr: {result.stderr!r}"


def test_the_declared_os_helper_floor_carries_the_quiet_config_loader() -> None:
    """The silence above is a property of os-helper >= 2.9.1, not of this file.

    Until 2.9.1 the config loader logged at ERROR *and* raised, so this package
    had to silence that logger around its credential probe to get a quiet
    import. The workaround is gone, which means the quiet now comes entirely
    from the dependency — and a floor that admits an older os-helper would let
    the stderr noise back in for whoever pins, with nothing red to show for it.
    """
    import re
    from pathlib import Path

    text = (Path(__file__).resolve().parent.parent / "pyproject.toml").read_text(encoding="utf-8")
    bound = re.search(r'"os-helper>=(\d+)\.(\d+)(?:\.(\d+))?', text)
    assert bound, "pyproject.toml declares no os-helper lower bound"
    floor = tuple(int(part or 0) for part in bound.groups())
    assert floor >= (2, 9, 1), (
        f"declared floor {bound.group(0)!r} predates the quiet config loader (2.9.1)"
    )


def test_a_batch_file_survives_an_accented_path_under_an_ascii_locale() -> None:
    """Remote paths carry accents; the batch file must not depend on the locale.

    `sftp -b` reads its command list from a file this package writes, and those
    commands embed the remote and local PATHS verbatim. A bare `open(..., "w")`
    asks `locale.getpreferredencoding()`, which under `LC_ALL=C` — a container,
    a cron job, a CI image — is ASCII. Transferring `résumé.pdf` then died with
    `UnicodeEncodeError` before `sftp` was invoked at all, naming the codec
    instead of the file.

    Unlike JSON, there is no `ensure_ascii` here to hide behind: the path goes
    to the file as written.

    Run in a subprocess, because the encoding is fixed when the file is opened
    and nothing set in this process can change that. All three variables are
    needed: `PYTHONUTF8=0` turns off UTF-8 mode (PEP 540) and
    `PYTHONCOERCECLOCALE=0` stops Python quietly upgrading `C` to `C.UTF-8`
    (PEP 538) — without the latter the test cannot fail.
    """
    import subprocess
    import sys

    # The accented characters are written as `\uXXXX` escapes on purpose, so
    # this script stays **pure ASCII as argv**. Under `LC_ALL=C` the child
    # decodes its command line with the ASCII codec: a literal `é` here would
    # fail before a single statement ran, which is how the first version of
    # this test turned the suite red on Ubuntu while passing on macOS, where
    # argv is UTF-8 regardless. The runtime string still carries the accents,
    # which is the property under test.
    script = (
        "import os_helper as osh\n"
        "name = 'r\\u00e9sum\\u00e9.pdf'\n"
        "with osh.temporary_filename(suffix='.batch') as p:\n"
        "    with open(p, 'w', encoding='utf-8') as f:\n"
        "        f.write('get \"/remote/' + name + '\"\\n')\n"
        "    assert open(p, encoding='utf-8').read().count(name) == 1\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
        env={
            **os.environ,
            "LC_ALL": "C",
            "LANG": "C",
            "PYTHONUTF8": "0",
            "PYTHONCOERCECLOCALE": "0",
        },
    )
    assert result.returncode == 0, f"accented path failed under LC_ALL=C:\n{result.stderr}"


def test_the_batch_writer_states_its_encoding() -> None:
    """The call site above is only safe while it keeps `encoding=`.

    The behavioural test proves the *pattern* works; this pins the real call
    site to it, so removing the argument is a red build rather than a bug that
    only appears on a non-UTF-8 host nobody develops on.
    """
    from pathlib import Path

    source = (Path(__file__).resolve().parent.parent / "sftp_helper" / "main.py").read_text(
        encoding="utf-8"
    )
    assert 'open(batch_path, "w", encoding="utf-8") as fout' in source, (
        "the sftp batch file is written without an explicit encoding again"
    )


def test_rename_sends_the_pairs_in_order(client, authed, monkeypatch):
    import sftp_helper.api as api_mod

    seen = []
    monkeypatch.setattr(api_mod, "rename_many", lambda pairs, cred: seen.extend(pairs) or pairs)
    r = client.post("/rename", data={"old": ["/a", "/b.next"], "new": ["/a.bak", "/b"]})
    assert r.status_code == 200
    assert seen == [("/a", "/a.bak"), ("/b.next", "/b")]


def test_a_refused_rename_answers_409_with_what_was_done(client, authed, monkeypatch):
    import sftp_helper.api as api_mod
    from sftp_helper import main as sftph_main

    def refuse(pairs, cred):
        raise sftph_main.SFTPRenameError("refused", done=[pairs[0]], failed=pairs[1])

    monkeypatch.setattr(api_mod, "rename_many", refuse)
    r = client.post("/rename", data={"old": ["/a", "/b.next"], "new": ["/a.bak", "/b"]})
    assert r.status_code == 409
    assert r.json()["done"] == [["/a", "/a.bak"]]
    assert r.json()["failed"] == ["/b.next", "/b"]
