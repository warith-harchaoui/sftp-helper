"""Chunked upload for ``upload_many`` when the server runs no command.

A server that runs no command (Gandi Simple Hosting, any ``ForceCommand
internal-sftp`` account) gets the files of ``upload_many`` one by one. Through
:func:`sftp_helper.main.upload`, each file cost about six ``sftp`` calls: a
directory check of its parent, a stat of the temp file, the ``put``, a stat to
verify it, the publish, a final stat. Measured on 2026-12-28, 21 files took 135
calls in 17 minutes before Gandi closed the connection. Every call is a
contact the pacing has to space out, and a burst of them is what a host
throttles.

Two calls per file (2026-12-28) still meant about 4,500 logins for the 2,250
changed files of a site, more than a throttling host lets through in one
evening. Files now travel in chunks of at most ``_CHUNK_FILES`` files and
``_CHUNK_BYTES`` bytes, each chunk in two calls, plus one listing per
distinct directory:

1. one listing per parent directory, for the whole batch, several parents
   per call: it tells whether
   the directory exists, whether a partial temp file waits to be resumed and,
   with ``overwrite=False``, which files are already there with their size;
2. per chunk, one batch with the ``mkdir`` of every directory level not yet
   seen in this call, a ``put`` into the temp path of each file, then an
   ``ls`` of each temp file, whose size verifies its transfer;
3. per chunk, one batch with the publish of each verified file (an atomic
   ``rename`` over the old file, see :func:`sftp_helper.main._publish`),
   then an ``ls`` of each final path and of each temp path: a file is
   published when its final size matches and its temp file is gone.

Every command carries the ``-`` prefix, so one failed ``put`` does not stop
the rest of its chunk; the ``ls`` lines decide what went through. Within a
chunk no two files share a name, so each ``ls`` line maps to one file. Any
file that does not go through cleanly is handed to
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


#: At most this many files per ``sftp -b`` batch: one login carries them all.
_CHUNK_FILES = 50
#: At most this many bytes per chunk (a larger file travels alone), so that
#: one batch stays short enough for a failure to cost little to redo.
_CHUNK_BYTES = 32 * 1024 * 1024


def _listed_sizes(out: str) -> dict[str, int]:
    """``{basename: size}`` of every file line an ``sftp`` batch printed."""
    sizes: dict[str, int] = {}
    for line in out.splitlines():
        parsed = _m._parse_ls_long_line(line)
        if parsed is not None and not parsed["is_dir"]:
            sizes[posixpath.basename(parsed["name"])] = parsed["size"]
    return sizes


def _run_chunk(cred: dict, commands: list[str], context: str) -> dict:
    """Run one tolerant batch; a connection or login failure raises at once."""
    res = _m._run_sftp(cred, commands, extra_env=_C_LOCALE)
    if res["code"] != 0 or res["err"].strip():
        _m._raise_if_connect_error(res["err"], cred, context)
    return res


def _list_parents(cred: dict, parents: list[str]) -> dict[str, dict[str, int] | None]:
    """``{parent: {name: size}}`` for every parent, ``None`` when it may not exist.

    One parent costs one listing, as before. Several are listed together,
    ``_m._WALK_DIRS_PER_CALL`` per call: a site with 294 directories took
    294 listings before its first ``put``. A batched ``ls`` of a missing
    directory prints nothing, as an empty one does, so an empty listing
    counts as "may not exist": the ``mkdir`` of its chunk carries the ``-``
    prefix and costs nothing if the directory is there.
    """
    if len(parents) == 1:
        return {parents[0]: _list_parent(cred, parents[0])}
    listings: dict[str, dict[str, int] | None] = {}
    step = _m._WALK_DIRS_PER_CALL
    for i in range(0, len(parents), step):
        group = parents[i : i + step]
        for parent, entries in zip(group, _m._sftp_ls_long_many(cred, group), strict=True):
            files = {e["name"]: e["size"] for e in entries if not e["is_dir"]}
            listings[parent] = files if entries else None
    return listings


def _send_chunk(cred: dict, chunk: list[tuple[str, str, int]], new_levels: list[str]) -> set[str]:
    """Stage, verify, publish and verify ``chunk`` in two calls; return the local paths done."""
    temp = {local: f"{remote}{_m._UPLOAD_TMP_SUFFIX}" for local, remote, _size in chunk}
    commands = [f'-mkdir "{level}"' for level in new_levels]
    commands += [f'-put -p "{local}" "{temp[local]}"' for local, _remote, _size in chunk]
    commands += [f'-ls -la "{temp[local]}"' for local, _remote, _size in chunk]
    listed = _listed_sizes(_run_chunk(cred, commands, "upload")["out"])
    staged = []
    for item in chunk:
        if listed.get(posixpath.basename(temp[item[0]])) == item[2]:
            staged.append(item)
        else:
            logger.warning(f"batched upload of {item[0]}: not staged, retrying alone")
    if not staged:
        return set()
    _m.METER.record(_m._target(cred), sum(size for *_lr, size in staged), 0.0)

    commands = [f'-rename "{temp[local]}" "{remote}"' for local, remote, _size in staged]
    commands += [f'-ls -la "{remote}"' for _local, remote, _size in staged]
    commands += [f'-ls -la "{temp[local]}"' for local, _remote, _size in staged]
    listed = _listed_sizes(_run_chunk(cred, commands, "upload publish")["out"])
    done = set()
    for local, remote, size in staged:
        if listed.get(posixpath.basename(remote)) == size and (
            posixpath.basename(temp[local]) not in listed
        ):
            done.add(local)
        else:
            logger.warning(f"batched publish of {local}: not confirmed, retrying alone")
    return done


def _chunks(candidates: list[tuple[str, str, int]]) -> list[list[tuple[str, str, int]]]:
    """Cut ``candidates`` into chunks bounded in files and bytes, with unique names."""
    chunks: list[list[tuple[str, str, int]]] = []
    current: list[tuple[str, str, int]] = []
    names: set[str] = set()
    weight = 0
    for item in candidates:
        name = posixpath.basename(item[1])
        full = len(current) >= _CHUNK_FILES or (current and weight + item[2] > _CHUNK_BYTES)
        if full or name in names:
            chunks.append(current)
            current, names, weight = [], set(), 0
        current.append(item)
        names.add(name)
        weight += item[2]
    if current:
        chunks.append(current)
    return chunks


def upload_each(
    files: list[tuple[str, str]],
    cred: dict,
    *,
    retries: int = 3,
    overwrite: bool = True,
    resume: bool = True,
    progress: bool = True,
) -> dict[str, str]:
    """Upload ``files`` in chunks, two ``sftp`` calls each (see the module docstring).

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
        If a handed-over file fails in :func:`sftp_helper.main.upload`.
    """
    ensured: set[str] = set()  # directory levels known to exist during this call
    results: dict[str, str] = {}
    address: dict[str, str] = {}
    candidates: list[tuple[str, str, int]] = []
    handed: list[str] = []
    remote = {}
    for local_path, sftp_address in files:
        _m._assert_safe_path(local_path, what="local path")
        remote[local_path] = _m.strip_sftp_path(sftp_address, cred)
        address[local_path] = sftp_address
    parents = list(dict.fromkeys(posixpath.dirname(r) or "/" for r in remote.values()))
    listings = _list_parents(cred, parents)
    for parent, listing in listings.items():
        if listing is not None:
            ensured.update(_levels(parent))

    for local_path, _sftp_address in files:
        local_size = os.path.getsize(local_path)
        remote_path = remote[local_path]
        parent, name = posixpath.split(remote_path)
        parent = parent or "/"
        sftp_address = address[local_path]
        present = listings[parent] or {}

        if not overwrite and present.get(name) == local_size:
            logger.info(
                f"'{sftp_address}' already present; skipping (pass overwrite=True to force)"
            )
            results[local_path] = sftp_address
        elif resume and f"{name}{_m._UPLOAD_TMP_SUFFIX}" in present:
            # A partial temp file left by an interrupted run is resumed, which
            # only upload() knows how to do (stat, then reput from its length).
            handed.append(local_path)
        else:
            candidates.append((local_path, remote_path, local_size))

    for chunk in _chunks(candidates):
        new_levels: list[str] = []
        for _local, remote, _size in chunk:
            for level in _levels(posixpath.dirname(remote) or "/"):
                if level not in ensured and level not in new_levels:
                    new_levels.append(level)
        done = _send_chunk(cred, chunk, new_levels)
        ensured.update(new_levels)
        for local, _remote, _size in chunk:
            if local in done:
                logger.info(f"Upload successful: {local} -> {address[local]}")
                results[local] = address[local]
            else:
                handed.append(local)

    for local_path in handed:
        results[local_path] = _m.upload(
            local_path,
            cred,
            address[local_path],
            retries=retries,
            overwrite=overwrite,
            resume=resume,
            progress=progress,
        )
    return {local: results[local] for local, _addr in files}
