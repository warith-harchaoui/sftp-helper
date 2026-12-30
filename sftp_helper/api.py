"""
SFTP Helper — FastAPI HTTP surface.

Exposes every public function in :mod:`sftp_helper.main` as an HTTP
endpoint so ``sftp-helper`` can be dropped behind any reverse proxy and
consumed by other services. Kept intentionally minimal:

- Multipart uploads for local-to-remote transfers (``UploadFile``),
  streamed straight to a temporary file so large payloads do not blow
  up memory.
- ``FileResponse`` for downloads.
- JSON responses for the exists / delete / mkdir / show-credentials
  queries.
- ``BackgroundTasks`` cleans temp files after the response has been
  streamed, so no garbage is left on disk after a request.

Credentials
-----------
The credentials are loaded **once at import time** from the environment
(``SFTP_HOST`` / ``SFTP_LOGIN`` / …) or from the file pointed at by
``SFTP_HELPER_CONFIG``. We never accept credentials in a request body:
the API is meant to be the trusted server-side view of a single SFTP
target, not a multitenant relay.

Install the extra to get the runtime dependencies::

    pip install 'sftp-helper[api]'

Then run the app with any ASGI server::

    uvicorn sftp_helper.api:app --host 0.0.0.0 --port 8000

Usage Example
-------------
>>> # Start the server (env-configured credentials):
>>> #   SFTP_HELPER_CONFIG=./settings.yaml uvicorn sftp_helper.api:app --reload
>>> # Upload a file:
>>> #   curl -F 'file=@local.txt' -F 'remote=/uploads/local.txt' \\
>>> #        http://localhost:8000/upload
>>> # Check existence:
>>> #   curl "http://localhost:8000/exists?remote=/uploads/local.txt"
>>> # Full OpenAPI docs at http://localhost:8000/docs

Author
------
Warith Harchaoui, Ph.D. — https://linkedin.com/in/warith-harchaoui/
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import os_helper as osh

try:
    from fastapi import (
        BackgroundTasks,
        FastAPI,
        File,
        Form,
        HTTPException,
        Query,
        Request,
        UploadFile,
    )
    from fastapi.responses import FileResponse, JSONResponse
except ImportError as exc:  # pragma: no cover
    raise ImportError(
        "The FastAPI HTTP surface requires the [api] extra. "
        "Install with: pip install 'sftp-helper[api]'"
    ) from exc

from . import (
    credentials,
    delete,
    download,
    list_dir,
    make_remote_directory,
    normalize_path,
    remote_dir_exist,
    remote_file_exists,
    remote_stat,
    remote_tempfile,
    rename_many,
    strip_sftp_path,
    upload,
)
from .main import SFTPRenameError, redacted

# ---------------------------------------------------------------------------
# App factory + shared plumbing
# ---------------------------------------------------------------------------


def _package_version() -> str:
    """Resolve the installed ``sftp-helper`` version for the OpenAPI ``version``.

    Reading the version from installed package metadata (rather than hard-coding
    it here) means the API version can never drift from ``pyproject.toml`` on a
    release. Falls back to a literal only when metadata is unavailable (e.g. the
    package is imported from a source tree that was never installed).

    Returns
    -------
    str
        The resolved package version, or ``"0.0.0"`` if it cannot be read.
    """
    # importlib.metadata is stdlib on 3.10+; guard the lookup so an odd
    # environment (namespace packages, zip imports) never breaks app import.
    try:
        from importlib.metadata import version as _pkg_version

        return _pkg_version("sftp-helper")
    except Exception:  # pragma: no cover — never fatal, just a display string
        return "0.0.0"


app = FastAPI(
    title="SFTP Helper API",
    description=(
        "HTTP surface for the sftp-helper utilities: upload, download, delete, "
        "exists, dir-exists, mkdir, normalize-path, strip-path, tempfile, "
        "show-credentials. Strict host-key verification is always on."
    ),
    # Resolved from package metadata so the OpenAPI version tracks the release
    # automatically and can never go stale like a hard-coded literal.
    version=_package_version(),
    docs_url="/docs",
    redoc_url="/redoc",
)


def _load_server_cred() -> dict:
    """
    Load credentials once at server-side, from ``SFTP_HELPER_CONFIG`` or env.

    Returns
    -------
    dict
        The resolved credentials, or an empty ``dict`` if the loader failed
        (so unit tests / smoke tests can still import the app without a
        real config on disk). Endpoints that need credentials will raise
        HTTP 503 in that case.
    """
    cfg = os.environ.get("SFTP_HELPER_CONFIG")
    try:
        # ``credentials`` accepts ``None`` and falls back to env / .env.
        return credentials(cfg) if cfg else credentials(None)
    except Exception:
        # Import-time failure must not crash uvicorn — the smoke tests need
        # to be able to import the app even when there's no real SFTP
        # target on the host. Endpoints will surface a 503 lazily.
        #
        # This used to have to silence os-helper's logger around the call:
        # its config loader logged at ERROR *and* raised, so the absence this
        # handler exists to absorb was still printed for us. os-helper 2.9.1
        # stopped logging what it raises, so handling the exception is now
        # enough — which is what handling an exception should mean.
        return {}


# Snapshot the resolved credentials at import time. Reloading requires a
# server restart, which matches operational reality (creds live in env /
# mounted config file, both of which need a restart to change anyway).
_SERVER_CRED: dict = _load_server_cred()


# ---------------------------------------------------------------------------
# Exception handlers
#
# The library layer (sftp_helper.main) raises plain ValueError (malformed
# caller input: an unsafe path, a sha256 mismatch, an empty required field)
# and plain Exception (an SFTP-side failure: connection refused, auth
# failed, no such remote directory, ...). Without handlers here, both
# collapse into FastAPI's default 500 — indistinguishable from a genuine
# server bug, and unhelpful to a caller trying to tell "you sent something
# invalid" apart from "the SFTP backend failed". Map the two: ValueError is
# the caller's fault (400); everything else is the SFTP backend's fault, not
# this server's own bug (502 Bad Gateway, matching the "we are a client to
# your SFTP server" framing) — both keep the original message so the cause
# is still visible in the response body.
# ---------------------------------------------------------------------------


@app.exception_handler(ValueError)
def _value_error_handler(_request: Request, exc: ValueError) -> JSONResponse:
    """Malformed caller input -> 400, instead of an opaque 500."""
    return JSONResponse(status_code=400, content={"detail": str(exc)})


@app.exception_handler(Exception)
def _sftp_error_handler(_request: Request, exc: Exception) -> JSONResponse:
    """An SFTP-side failure (connection, auth, missing path, ...) -> 502.

    ``HTTPException`` is re-raised as-is: FastAPI already knows how to
    render it (e.g. :func:`_cred_or_503`'s 503), and this handler would
    otherwise flatten every deliberate status code to 502.
    """
    if isinstance(exc, HTTPException):
        raise exc
    return JSONResponse(status_code=502, content={"detail": str(exc)})


def _cred_or_503() -> dict:
    """Return the server credentials or raise HTTP 503 if none were loaded.

    Returns
    -------
    dict
        The non-empty credentials snapshot resolved at import time.

    Raises
    ------
    HTTPException
        With status 503 when the server was started without credentials, so
        clients get a clean, documented failure instead of an opaque 500.
    """
    # Guard: every network-touching endpoint calls this to guarantee we
    # emit a clean 503 when the server was started without credentials.
    if not _SERVER_CRED:
        raise HTTPException(
            status_code=503,
            detail=(
                "No SFTP credentials on the server. Set SFTP_HELPER_CONFIG or "
                "the required SFTP_HOST/SFTP_LOGIN/SFTP_HTTPS environment "
                "variables (auth via SFTP_KEY or the SSH agent; "
                "SFTP_DESTINATION_PATH optional, defaults to the server root)."
            ),
        )
    return _SERVER_CRED


def _spool(uploaded: UploadFile, dest_dir: Path, suffix_hint: str | None = None) -> Path:
    """
    Persist an ``UploadFile`` to a temp path on disk.

    We copy the stream instead of holding the bytes in memory so a
    multi-hundred-MB clip does not OOM the worker. The file inherits
    the caller's suffix when available so downstream tools can pick the
    right handler.

    Parameters
    ----------
    uploaded : UploadFile
        The FastAPI upload object.
    dest_dir : Path
        Temp directory that will hold the spooled file.
    suffix_hint : str, optional
        Extension override (with or without the leading dot). Falls back
        to the client-provided filename's suffix.

    Returns
    -------
    Path
        Path to the spooled file on disk.
    """
    ext = suffix_hint or (Path(uploaded.filename or "").suffix or ".bin")
    if not ext.startswith("."):
        ext = "." + ext
    out = dest_dir / (f"upload{ext}")
    with out.open("wb") as fp:
        shutil.copyfileobj(uploaded.file, fp)
    return out


def _cleanup(*paths: object) -> None:
    """Best-effort removal of temp files/dirs — a tidy-up failure never kills a response.

    Parameters
    ----------
    *paths : object
        One or more path-like objects (``str`` or ``Path``) to remove.
        Directories are removed recursively; missing paths are ignored.
    """
    for p in paths:
        try:
            path = Path(p)
            if path.is_dir():
                osh.remove_directory(str(path))
            elif path.exists():
                osh.remove_files([str(path)])
        except Exception:
            pass


def _new_tmpdir() -> Path:
    """Create a request-scoped temp directory under the system temp root.

    Returns
    -------
    Path
        A fresh, uniquely-named directory (prefix ``sftp-helper-``) that the
        caller is responsible for cleaning up (see :func:`_cleanup`).
    """
    return Path(osh.make_temporary_directory(prefix="sftp-helper-"))


def _reject_retired_flag(old: str, new: str, sent: str | None) -> None:
    """
    Fail loudly when a client sends a form flag that checkbox semantics retired.

    FastAPI 0.147.0 made an omitted ``bool`` form field evaluate to ``False``
    ("matching unchecked HTML checkboxes", PR #16523) regardless of the
    declared default. An on-by-default flag such as the old ``overwrite=True``
    therefore inverted for every client that simply left it out, so the flag
    was renamed to its off-by-default form -- which matches both the new
    semantics and the CLI's own ``--no-overwrite`` spelling.

    The rename on its own would be worse than the bug it fixes: FastAPI
    ignores unknown form fields, so a client still sending ``overwrite=false``
    would be silently promoted to overwriting and would clobber the very file
    it asked us to keep. This turns that silent data loss into a 400 the
    caller cannot miss.

    Parameters
    ----------
    old : str
        The retired field name, spelled as a stale client would still send it.
    new : str
        The field name that replaced it.
    sent : str or None
        The raw value received for ``old``; ``None`` when absent, which is the
        expected case for an up-to-date client.

    Raises
    ------
    HTTPException
        With status 400 when ``sent`` is anything other than ``None``.
    """
    if sent is None:
        return
    raise HTTPException(
        status_code=400,
        detail=(
            f"The `{old}` form field was retired in favour of `{new}`. "
            "FastAPI 0.147 reads an omitted boolean form field as False "
            f"(unchecked-checkbox semantics), which silently inverted `{old}`, "
            f"so the flag is now expressed off-by-default: send `{new}=true` "
            f"for what used to be `{old}=false`, and omit it otherwise."
        ),
    )


# ---------------------------------------------------------------------------
# Meta
# ---------------------------------------------------------------------------


@app.get("/health", tags=["meta"])
def health() -> dict:
    """Simple liveness probe — no dependency check, just proves the app is up."""
    return {"status": "ok"}


@app.get("/show-credentials", tags=["meta"])
def show_credentials() -> JSONResponse:
    """Return the resolved credentials (password masked)."""
    cred = _cred_or_503()
    return JSONResponse(redacted(cred))


# ---------------------------------------------------------------------------
# Pure helpers (no SFTP round-trip needed)
# ---------------------------------------------------------------------------


@app.get("/normalize-path", tags=["reads"])
def normalize_path_endpoint(
    path: str = Query(..., description="Path to normalize."),
) -> JSONResponse:
    """Normalize a remote path (single leading '/', no trailing '/')."""
    return JSONResponse({"path": normalize_path(path)})


@app.get("/strip-path", tags=["reads"])
def strip_path_endpoint(
    address: str = Query(..., description="Full sftp:// address."),
) -> JSONResponse:
    """Strip 'sftp://<host>' prefix from an SFTP address."""
    cred = _cred_or_503()
    return JSONResponse({"path": strip_sftp_path(address, cred)})


# ---------------------------------------------------------------------------
# Read endpoints
# ---------------------------------------------------------------------------


@app.get("/exists", tags=["reads"])
def exists_endpoint(
    remote: str = Query(..., description="Full sftp:// address or plain remote path."),
) -> JSONResponse:
    """Return whether a remote file exists."""
    cred = _cred_or_503()
    return JSONResponse({"exists": bool(remote_file_exists(remote, cred)), "remote": remote})


@app.get("/dir-exists", tags=["reads"])
def dir_exists_endpoint(
    remote: str = Query(..., description="Remote directory path."),
) -> JSONResponse:
    """Return whether a remote directory exists."""
    cred = _cred_or_503()
    return JSONResponse({"exists": bool(remote_dir_exist(remote, cred)), "remote": remote})


@app.get("/list", tags=["reads"])
def list_endpoint(
    remote: str = Query(..., description="Remote directory path."),
    recursive: bool = Query(
        False, description="Walk sub-directories too (paths relative to remote)."
    ),
) -> JSONResponse:
    """List a remote directory's entries."""
    cred = _cred_or_503()
    return JSONResponse({"entries": list_dir(remote, cred, recursive=recursive), "remote": remote})


@app.get("/remote-stat", tags=["reads"])
def remote_stat_endpoint(
    remote: str = Query(..., description="Full sftp:// address or plain remote path."),
) -> JSONResponse:
    """Stat a remote file: size + mtime. Returns ``{"exists": false}`` if missing."""
    cred = _cred_or_503()
    info = remote_stat(remote, cred)
    if info is None:
        return JSONResponse({"exists": False, "remote": remote})
    return JSONResponse(
        {"exists": True, "remote": remote, "size": info["size"], "mtime": info["mtime"].isoformat()}
    )


# ---------------------------------------------------------------------------
# Action endpoints
# ---------------------------------------------------------------------------


@app.post("/upload", tags=["actions"])
def upload_endpoint(
    background: BackgroundTasks,
    file: UploadFile = File(...),
    remote: str = Form(
        "", description="Full sftp:// address or plain remote path (auto if empty)."
    ),
    no_overwrite: bool = Form(
        False,
        description=(
            "Skip the transfer when the destination already matches in size. "
            "Mirrors the CLI's --no-overwrite; omit it to re-upload, which "
            "stays the default."
        ),
    ),
    # Declared, not hidden: `include_in_schema` is only honoured for query,
    # path and header parameters, so a Form field cannot be kept out of the
    # generated body model. Declaring it is also the only public way to see
    # that a stale client sent it -- hence `deprecated`, which is the signal
    # OpenAPI actually has for "present, but do not use".
    overwrite: str | None = Form(
        None,
        description="Retired -- send `no_overwrite` instead.",
        deprecated=True,
    ),
) -> JSONResponse:
    """Upload the multipart file to the SFTP server. Returns the remote address."""
    # Before anything touches the network or the disk: a stale client sending
    # the retired flag must hear about it, not have its intent inverted.
    _reject_retired_flag("overwrite", "no_overwrite", overwrite)
    cred = _cred_or_503()
    tmp = _new_tmpdir()
    src = _spool(file, tmp, suffix_hint=Path(file.filename or "").suffix)
    try:
        addr = upload(str(src), cred, remote, overwrite=not no_overwrite)
    except Exception:
        # FastAPI only wires a `background: BackgroundTasks` parameter onto
        # the outgoing Response when the endpoint returns normally; when
        # `upload()` raises, `_sftp_error_handler` builds a brand-new
        # JSONResponse that this `background` instance is never attached
        # to, so any task queued here would silently never run. Without
        # this explicit, synchronous cleanup the spooled upload file (and
        # its temp directory) would leak on disk on every failed upload.
        # See `download_endpoint` below for the same pattern.
        _cleanup(tmp)
        raise
    # Success path only: clean up after the response has been streamed, so
    # a slow client cannot leave the temp file lying around.
    background.add_task(_cleanup, tmp)
    return JSONResponse({"sftp_address": addr})


@app.get("/download", tags=["actions"])
def download_endpoint(
    background: BackgroundTasks,
    remote: str = Query(..., description="Full sftp:// address or plain remote path."),
    filename: str | None = Query(
        None, description="Suggested filename in the Content-Disposition header."
    ),
):
    """Download a remote file. The response body is the file bytes."""
    cred = _cred_or_503()
    tmp = _new_tmpdir()
    # Pick a sensible default local name — either from the query string or
    # the remote basename.
    base = filename or Path(remote.rstrip("/")).name or "download.bin"
    local = tmp / base
    try:
        download(remote, cred, str(local))
    except Exception:
        _cleanup(tmp)
        raise
    # Clean the whole temp dir after the response has been sent.
    background.add_task(_cleanup, tmp)
    return FileResponse(str(local), filename=base, media_type="application/octet-stream")


@app.delete("/delete", tags=["actions"])
def delete_endpoint(
    remote: str = Query(..., description="Full sftp:// address or plain remote path."),
) -> JSONResponse:
    """Delete a remote file. Idempotent — deleting a missing file returns True."""
    cred = _cred_or_503()
    ok = delete(remote, cred)
    return JSONResponse({"deleted": bool(ok), "remote": remote})


@app.post("/mkdir", tags=["actions"])
def mkdir_endpoint(
    remote: str = Form(..., description="Remote directory path to create."),
) -> JSONResponse:
    """Create a remote directory (mkdir -p semantics)."""
    cred = _cred_or_503()
    make_remote_directory(remote, cred)
    return JSONResponse({"created": True, "remote": remote})


@app.post("/rename", tags=["actions"])
def rename_endpoint(
    old: list[str] = Form(..., description="Remote paths to rename, in order."),
    new: list[str] = Form(..., description="Their new remote paths, same order."),
) -> JSONResponse:
    """Rename remote files or directories in one connection, stopping at the first refusal."""
    if len(old) != len(new):
        raise ValueError(f"{len(old)} old path(s) for {len(new)} new one(s)")
    cred = _cred_or_503()
    try:
        done = rename_many(list(zip(old, new, strict=True)), cred)
    except SFTPRenameError as exc:
        return JSONResponse(
            status_code=409,
            content={
                "error": str(exc),
                "done": [list(p) for p in exc.done],
                "failed": list(exc.failed),
            },
        )
    return JSONResponse({"renamed": [list(p) for p in done]})


@app.post("/tempfile", tags=["actions"])
def tempfile_endpoint(
    ext: str = Form("", description="Optional file extension (without leading dot)."),
    subdir: str = Form("", description="Optional subdirectory under sftp_destination_path."),
) -> JSONResponse:
    """Reserve a unique remote path (context immediately closed). Deletes on exit."""
    # NB: the library's ``remote_tempfile`` deletes the reserved address on
    # exit. For this stateless HTTP call the caller cannot hold the context
    # open across requests — so we return the coordinates *and* leave the
    # remote deleted on exit. That matches the CLI's behaviour and is the
    # honest translation of the semantics.
    cred = _cred_or_503()
    with remote_tempfile(cred, ext=ext, subdir=subdir) as (addr, url):
        payload = {"sftp_address": addr, "url": url}
    return JSONResponse(payload)
