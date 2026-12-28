"""Per-file upload for ``upload_many``, in two ``sftp`` calls per file.

A server that runs no command (Gandi Simple Hosting, any ``ForceCommand
internal-sftp`` account) gets the files of ``upload_many`` one by one. Through
:func:`sftp_helper.main.upload`, each file cost about six ``sftp`` calls: a
directory check of its parent, a stat of the temp file, the ``put``, a stat to
verify it, the publish, a final stat. Measured on 2026-12-28, 21 files took 135
calls in 17 minutes before Gandi closed the connection. Every call is a
contact the pacing has to space out, and a burst of them is what a host
throttles.

Here each file takes two calls, plus one listing per distinct directory:

1. one listing per parent directory, for the whole batch: it tells whether
   the directory exists, whether a partial temp file waits to be resumed and,
   with ``overwrite=False``, which files are already there with their size;
2. per file, one batch with the ``mkdir`` of every directory level not yet
   seen in this call, the ``put`` into the temp path and an ``ls`` of the
   temp file, whose size verifies the transfer;
3. per file, one batch with the publish (``rm`` then ``rename``) and an
   ``ls`` of the final path, which verifies the publish.

``sftp -b`` stops at the first command that fails unless it carries a ``-``
prefix, so a failed ``put`` never reaches its ``ls``, and a failed ``rename``
never reports success. Any file that does not go through cleanly is handed to
:func:`sftp_helper.main.upload`, which resumes, retries and reports, and a
connection error stops the whole batch at once.

No byte bar is shown per file: the bar polls the server with one stat per
tick, the very calls this path exists to save. One log line per file says
where it went.
"""

from __future__ import annotations

import logging
import os
import posixpath

from . import main as _m

logger = logging.getLogger(__name__)

#: ``ls`` output is parsed for sizes; English month names keep the parser
#: (see ``main._parse_ls_long_line``) independent of every locale involved.
_C_LOCALE = {"LC_ALL": "C", "LANG": "C"}


def _listed_size(out: str) -> int | None:
    """Size of the single file an ``ls -la <file>`` printed, ``None`` if absent."""
    for line in out.splitlines():
        parsed = _m._parse_ls_long_line(line)
        if parsed is not None and not parsed["is_dir"]:
            return parsed["size"]
    return None


def _levels(directory: str) -> list[str]:
    """``/a/b/c`` -> ``["/a", "/a/b", "/a/b/c"]``; the root has no level."""
    parts = [p for p in directory.split("/") if p]
    return ["/" + "/".join(parts[: i + 1]) for i in range(len(parts))]


def _list_parent(cred: dict, directory: str) -> dict[str, int] | None:
    """``{name: size}`` of the files in ``directory``, ``None`` when it does not exist."""
    try:
        entries = _m._sftp_ls_long(cred, directory)
    except _m.SFTPConnectionError:
        raise
    except Exception as err:  # noqa: BLE001 — only "no such directory" is expected here
        if "No such remote directory" in str(err):
            return None
        raise
    return {e["name"]: e["size"] for e in entries if not e["is_dir"]}


def _send(cred: dict, local_path: str, remote_path: str, new_levels: list[str]) -> bool:
    """mkdir + put + verify, then publish + verify: two calls. ``False`` hands the file over."""
    temp = f"{remote_path}{_m._UPLOAD_TMP_SUFFIX}"
    size = os.path.getsize(local_path)
    commands = [f'-mkdir "{level}"' for level in new_levels]
    commands += [f'put -p "{local_path}" "{temp}"', f'ls -la "{temp}"']
    res = _m._run_sftp(cred, commands, extra_env=_C_LOCALE)
    if res["code"] != 0:
        _m._raise_if_connect_error(res["err"], cred, "upload")
        logger.warning(f"batched upload of {local_path} failed: {res['err'].strip()[-200:]}")
        return False
    if _listed_size(res["out"]) != size:
        logger.warning(f"batched upload of {local_path}: size mismatch, retrying alone")
        return False
    _m.METER.record(_m._target(cred), size, res.get("seconds", 0.0))

    pub = _m._run_sftp(
        cred,
        [f'-rm "{remote_path}"', f'rename "{temp}" "{remote_path}"', f'ls -la "{remote_path}"'],
        extra_env=_C_LOCALE,
    )
    if pub["code"] != 0:
        _m._raise_if_connect_error(pub["err"], cred, "upload publish")
        raise Exception(f"Failed to publish {remote_path}: {pub['err'].strip()}")
    if _listed_size(pub["out"]) != size:
        raise Exception(f"Publish verification failed for {remote_path}")
    return True


def upload_each(
    files: list[tuple[str, str]],
    cred: dict,
    *,
    retries: int = 3,
    overwrite: bool = True,
    resume: bool = True,
    progress: bool = True,
) -> dict[str, str]:
    """Upload ``files`` one by one, two ``sftp`` calls each (see the module docstring).

    Parameters
    ----------
    files : list of (str, str)
        ``(local_path, sftp_address)`` pairs.
    cred : dict
        Credentials dict.
    retries, resume, progress
        Forwarded to :func:`sftp_helper.main.upload` for a file handed over.
    overwrite : bool, optional
        ``False`` skips a file already present with the same size, read from
        the listing of its directory rather than one stat per file.

    Returns
    -------
    dict of str to str
        ``{local_path: sftp_address}`` for every file.

    Raises
    ------
    SFTPConnectionError
        At the first connection or login failure: no further call is made.
    Exception
        If a handed-over file fails in :func:`sftp_helper.main.upload`, or a
        publish fails.
    """
    listings: dict[str, dict[str, int] | None] = {}
    ensured: set[str] = set()  # directory levels known to exist during this call
    results: dict[str, str] = {}
    for local_path, sftp_address in files:
        _m._assert_safe_path(local_path, what="local path")
        local_size = os.path.getsize(local_path)
        remote_path = _m.strip_sftp_path(sftp_address, cred)
        parent, name = posixpath.split(remote_path)
        parent = parent or "/"
        if parent not in listings:
            listings[parent] = _list_parent(cred, parent)
            if listings[parent] is not None:
                ensured.update(_levels(parent))
        present = listings[parent] or {}

        if not overwrite and present.get(name) == local_size:
            logger.info(
                f"'{sftp_address}' already present; skipping (pass overwrite=True to force)"
            )
            results[local_path] = sftp_address
            continue

        # A partial temp file left by an interrupted run is resumed, which
        # only upload() knows how to do (stat, then reput from its length).
        if resume and f"{name}{_m._UPLOAD_TMP_SUFFIX}" in present:
            sent = False
        else:
            new_levels = [lvl for lvl in _levels(parent) if lvl not in ensured]
            sent = _send(cred, local_path, remote_path, new_levels)
        if sent:
            ensured.update(_levels(parent))
            logger.info(f"Upload successful: {local_path} -> {sftp_address}")
            results[local_path] = sftp_address
            continue

        results[local_path] = _m.upload(
            local_path,
            cred,
            sftp_address,
            retries=retries,
            overwrite=overwrite,
            resume=resume,
            progress=progress,
        )
        ensured.update(_levels(parent))  # upload() created the parent or raised
    return results
