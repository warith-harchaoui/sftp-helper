"""
SFTP Helper — click-based command-line interface.

The one command-line surface: same public surface (identical
subcommand names, identical flag semantics), but implemented with
:mod:`click` so users who already have a click-native shell setup
(bash / zsh completion via ``click.shell_completion``, colored `--help`,
nested command groups) can plug it in without friction. Installed as
the ``sftp-helper`` entry point in ``pyproject.toml``.

Design notes
------------
- Subcommands mirror ``sftp-helper`` (the argparse twin) so both CLIs
  can be introspected identically by higher layers (FastAPI).
- Flags reuse the argparse names (``--config`` / ``--remote`` / …) rather
  than the more idiomatic click positional style: consistency across
  the two CLIs beats micro-idiomaticity here.
- Output follows the suite's JSON contract (:mod:`os_helper.envelope`):
  ``remote-stat``, ``tempfile`` and ``show-credentials`` print
  ``{"ok", "data", "error"}`` with no option asked; every other command
  prints its plain line, or the envelope under ``--json``. A failure while
  JSON was asked for is a failed envelope.
- A failure from outside the code (a file, the network, a refusal of the
  server, :class:`sftp_helper.SFTPError`) is one ``Error: ...`` line on
  stderr and exit 1, never a traceback. ``exists`` and ``dir-exists`` answer
  like ``grep``: 0 yes, 1 no, 2 when the check itself failed.

Usage Example
-------------
>>> #   sftp-helper upload   --config settings.yaml --input local.txt --remote /uploads/local.txt
>>> #   sftp-helper download --config settings.yaml --remote /uploads/local.txt --output out.txt
>>> #   sftp-helper exists   --config settings.yaml --remote /uploads/local.txt --json
>>> #   sftp-helper mkdir    --config settings.yaml --remote /uploads/a/b/c

Author
------
Warith Harchaoui, Ph.D. — https://linkedin.com/in/warith-harchaoui/
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from typing import Any

import click
import os_helper as osh
from os_helper import envelope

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

# The same functions the library and the HTTP surface call — one source of truth.
from .main import SFTPError, redacted

# Keys of ``ctx.meta`` where the group keeps the mode and the sub-command
# path, read back when a server failure has to be written.
_JSON_MODE = "sftp_helper.cli.json"
_COMMAND_PATH = "sftp_helper.cli.path"

# ---------------------------------------------------------------------------
# Top-level group
#
# ``invoke_without_command=False`` forces the user to name a subcommand;
# ``context_settings`` widens the help output so long option lists stay
# readable on modern terminals.
# ---------------------------------------------------------------------------


class _Group(envelope.Group):
    """The command group: one JSON envelope, one error line (see envelope).

    It adds the server's own failures (:class:`SFTPError`, a bare
    ``Exception`` subclass) to the ones :class:`envelope.Group` already turns
    into one line, so a refused login reads like a missing file rather than
    a traceback.
    """

    json_by_default = frozenset({"remote-stat", "tempfile", "show-credentials"})
    # The checks answer yes (0) or no (1); a check that could not run exits 2.
    exit_codes_on_failure = {"exists": 2, "dir-exists": 2}

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        """Record the JSON mode and the sub-command path, then parse.

        Parameters
        ----------
        ctx : click.Context
            The group's context.
        args : list of str
            The raw arguments.

        Returns
        -------
        list of str
            What :meth:`envelope.Group.parse_args` returns.
        """
        ctx.meta[_JSON_MODE] = self.wants_json(args)
        ctx.meta[_COMMAND_PATH] = self.command_path(args)
        return super().parse_args(ctx, args)

    def invoke(self, ctx: click.Context) -> object:
        """Run the sub-command, turning a server failure into one line.

        Parameters
        ----------
        ctx : click.Context
            The group's context.

        Returns
        -------
        object
            What the sub-command returns.

        Raises
        ------
        click.ClickException
            For an :class:`SFTPError`, with the per-command exit code.
        """
        try:
            return super().invoke(ctx)
        except SFTPError as exc:
            kind = type(exc).__name__
            # Under JSON the failure is an envelope on stdout as well.
            if ctx.meta.get(_JSON_MODE):
                envelope.fail(kind, str(exc))
            failure = click.ClickException(f"{kind}: {exc}")
            failure.exit_code = self.exit_codes_on_failure.get(ctx.meta.get(_COMMAND_PATH, ""), 1)
            raise failure from exc


# ``--json`` on every command that prints a plain line by default. The flag is
# read by the group from the raw arguments (see ``envelope.Group``); the
# callback receives it too, to pick between the line and the envelope.
def _json_option(f: Callable[..., Any]) -> Callable[..., Any]:
    """Attach the shared ``--json`` flag to a command callback.

    Parameters
    ----------
    f : callable
        The click command callback to decorate.

    Returns
    -------
    callable
        The same callback with the ``--json`` flag registered.
    """
    return click.option(
        "--json",
        "as_json",
        is_flag=True,
        default=False,
        help='Print {"ok", "data", "error"} instead of the plain line.',
    )(f)


def _answer(as_json: bool, data: object, lines: str | list[str] | None) -> None:
    """Print a command's result, as the envelope or as its plain line(s).

    Parameters
    ----------
    as_json : bool
        Whether ``--json`` was asked for.
    data : object
        What the envelope carries under ``data``.
    lines : str, list of str or None
        What the plain mode prints, one item per line; ``None`` prints nothing.
    """
    if as_json:
        envelope.emit(data)
        return
    # A list prints one entry per line, as ``list`` always did.
    for line in [lines] if isinstance(lines, str) else lines or []:
        click.echo(line)


@click.group(
    cls=_Group,
    epilog="⭐️ on GitHub: https://github.com/warith-harchaoui/sftp-helper",
    context_settings={"help_option_names": ["-h", "--help"], "max_content_width": 100},
)
# ``-V`` beside ``--version``, as the argparse door offered.
@click.version_option(None, "-V", "--version", prog_name="sftp-helper")
def cli() -> None:
    """SFTP Helper — move files to and from an SFTP server."""
    # Nothing to do at the group level — every subcommand carries its
    # own arguments and side effects.


# ---------------------------------------------------------------------------
# upload
# ---------------------------------------------------------------------------


@cli.command(name="upload")
@click.option(
    "--config",
    "config_",
    default=None,
    type=click.Path(),
    help="Path to a JSON/YAML config file or dir.",
)
@click.option(
    "--input",
    "input_",
    required=True,
    type=click.Path(exists=True),
    help="Local file or directory path.",
)
@click.option("--remote", default=None, type=str, help="Full sftp:// address or plain remote path.")
@click.option(
    "--no-overwrite",
    "no_overwrite",
    is_flag=True,
    default=False,
    help="Skip destinations already present with a matching size (incremental sync).",
)
@click.option(
    "--no-resume",
    "no_resume",
    is_flag=True,
    default=False,
    help="Discard any stale partial transfer instead of resuming it.",
)
@click.option(
    "--no-progress",
    "no_progress",
    is_flag=True,
    default=False,
    help="Suppress the progress bar.",
)
@_json_option
def upload_cmd(
    config_: str | None,
    input_: str,
    remote: str | None,
    no_overwrite: bool,
    no_resume: bool,
    no_progress: bool,
    as_json: bool,
) -> None:
    """Upload a local file or directory to the SFTP server.
    \f
    Parameters
    ----------
    config_ : str or None
        ``--config``; ``None`` reads ``.env`` and the environment.
    input_ : str
        ``--input``, a local file or directory.
    remote : str or None
        ``--remote``; empty draws a name under ``sftp_destination_path``.
    no_overwrite, no_resume, no_progress : bool
        The ``--no-*`` flags, inverted into the library's keywords.
    as_json : bool
        ``--json``: print the envelope instead of the line.
    """
    cred = credentials(config_)
    address = upload(
        input_,
        cred,
        remote or "",
        overwrite=not no_overwrite,
        resume=not no_resume,
        progress=not no_progress,
    )
    _answer(as_json, address, address)


# ---------------------------------------------------------------------------
# download
# ---------------------------------------------------------------------------


@cli.command(name="download")
@click.option(
    "--config",
    "config_",
    default=None,
    type=click.Path(),
    help="Path to a JSON/YAML config file or dir.",
)
@click.option(
    "--remote", required=True, type=str, help="Full sftp:// address or plain remote path."
)
@click.option(
    "--output",
    default=None,
    type=click.Path(),
    help="Local output path (defaults to remote basename).",
)
@click.option(
    "--no-overwrite",
    "no_overwrite",
    is_flag=True,
    default=False,
    help="Skip destinations already present with a matching size (incremental sync).",
)
@click.option(
    "--no-resume",
    "no_resume",
    is_flag=True,
    default=False,
    help="Discard any stale partial transfer instead of resuming it.",
)
@click.option(
    "--no-progress",
    "no_progress",
    is_flag=True,
    default=False,
    help="Suppress the progress bar.",
)
@_json_option
def download_cmd(
    config_: str | None,
    remote: str,
    output: str | None,
    no_overwrite: bool,
    no_resume: bool,
    no_progress: bool,
    as_json: bool,
) -> None:
    """Download a remote file or directory to the local disk.
    \f
    Parameters
    ----------
    config_ : str or None
        ``--config``; ``None`` reads ``.env`` and the environment.
    remote : str
        ``--remote``, the file or directory.
    output : str or None
        ``--output``; empty keeps the remote basename.
    no_overwrite, no_resume, no_progress : bool
        The ``--no-*`` flags, inverted into the library's keywords.
    as_json : bool
        ``--json``: print the envelope instead of the line.
    """
    cred = credentials(config_)
    local = download(
        remote,
        cred,
        output or "",
        overwrite=not no_overwrite,
        resume=not no_resume,
        progress=not no_progress,
    )
    _answer(as_json, local, local)


# ---------------------------------------------------------------------------
# delete
# ---------------------------------------------------------------------------


@cli.command(name="delete")
@click.option(
    "--config",
    "config_",
    default=None,
    type=click.Path(),
    help="Path to a JSON/YAML config file or dir.",
)
@click.option(
    "--remote", required=True, type=str, help="Full sftp:// address or plain remote path."
)
@_json_option
def delete_cmd(config_: str | None, remote: str, as_json: bool) -> None:
    """Delete a remote file (no-op if absent).
    \f
    Parameters
    ----------
    config_ : str or None
        ``--config``; ``None`` reads ``.env`` and the environment.
    remote : str
        ``--remote``, the file.
    as_json : bool
        ``--json``: print the envelope instead of the line.
    """
    cred = credentials(config_)
    gone = delete(remote, cred)
    # The plain mode prints nothing, as before; the exit code carries the answer.
    _answer(as_json, gone, None)
    if not gone:
        sys.exit(1)


# ---------------------------------------------------------------------------
# exists
# ---------------------------------------------------------------------------


@cli.command()
@click.option(
    "--config",
    "config_",
    default=None,
    type=click.Path(),
    help="Path to a JSON/YAML config file or dir.",
)
@click.option(
    "--remote", required=True, type=str, help="Full sftp:// address or plain remote path."
)
@_json_option
def exists(config_: str | None, remote: str, as_json: bool) -> None:
    """Check whether a remote file exists (exit 0 = yes, 1 = no, 2 = failure).
    \f
    Parameters
    ----------
    config_ : str or None
        ``--config``; ``None`` reads ``.env`` and the environment.
    remote : str
        ``--remote``, the file.
    as_json : bool
        ``--json``: print the envelope instead of the line.
    """
    cred = credentials(config_)
    present = remote_file_exists(remote, cred)
    # "No" is an answer, not a failure: the envelope says ok, the exit says 1.
    _answer(as_json, present, "true" if present else "false")
    if not present:
        sys.exit(1)


# ---------------------------------------------------------------------------
# dir-exists
# ---------------------------------------------------------------------------


@cli.command(name="dir-exists")
@click.option(
    "--config",
    "config_",
    default=None,
    type=click.Path(),
    help="Path to a JSON/YAML config file or dir.",
)
@click.option("--remote", required=True, type=str, help="Remote directory path.")
@_json_option
def dir_exists(config_: str | None, remote: str, as_json: bool) -> None:
    """Check whether a remote directory exists (exit 0 = yes, 1 = no, 2 = failure).
    \f
    Parameters
    ----------
    config_ : str or None
        ``--config``; ``None`` reads ``.env`` and the environment.
    remote : str
        ``--remote``, the directory.
    as_json : bool
        ``--json``: print the envelope instead of the line.
    """
    cred = credentials(config_)
    present = remote_dir_exist(remote, cred)
    _answer(as_json, present, "true" if present else "false")
    if not present:
        sys.exit(1)


# ---------------------------------------------------------------------------
# list
# ---------------------------------------------------------------------------


@cli.command(name="list")
@click.option(
    "--config",
    "config_",
    default=None,
    type=click.Path(),
    help="Path to a JSON/YAML config file or dir.",
)
@click.option("--remote", required=True, type=str, help="Remote directory path.")
@click.option(
    "--recursive",
    is_flag=True,
    default=False,
    help="Walk sub-directories too (paths relative to --remote).",
)
@_json_option
def list_cmd(config_: str | None, remote: str, recursive: bool, as_json: bool) -> None:
    """List a remote directory's entries, one per line.
    \f
    Parameters
    ----------
    config_ : str or None
        ``--config``; ``None`` reads ``.env`` and the environment.
    remote : str
        ``--remote``, the directory.
    recursive : bool
        ``--recursive``: walk sub-directories too.
    as_json : bool
        ``--json``: print the envelope instead of the line.
    """
    cred = credentials(config_)
    entries = list_dir(remote, cred, recursive=recursive)
    _answer(as_json, entries, entries)


# ---------------------------------------------------------------------------
# remote-stat
# ---------------------------------------------------------------------------


@cli.command(name="remote-stat")
@click.option(
    "--config",
    "config_",
    default=None,
    type=click.Path(),
    help="Path to a JSON/YAML config file or dir.",
)
@click.option(
    "--remote", required=True, type=str, help="Full sftp:// address or plain remote path."
)
def remote_stat_cmd(config_: str | None, remote: str) -> None:
    """Print a remote file's size/mtime as JSON (exit 1 if missing).
    \f
    Parameters
    ----------
    config_ : str or None
        ``--config``; ``None`` reads ``.env`` and the environment.
    remote : str
        ``--remote``, the file.
    """
    cred = credentials(config_)
    info = remote_stat(remote, cred)
    # A missing file is an answer (data null, exit 1), like exists saying no.
    if info is None:
        envelope.emit(None)
        sys.exit(1)
    envelope.emit({"size": info["size"], "mtime": info["mtime"].isoformat()})


# ---------------------------------------------------------------------------
# mkdir
# ---------------------------------------------------------------------------


@cli.command()
@click.option(
    "--config",
    "config_",
    default=None,
    type=click.Path(),
    help="Path to a JSON/YAML config file or dir.",
)
@click.option("--remote", required=True, type=str, help="Remote directory path to create.")
@_json_option
def mkdir(config_: str | None, remote: str, as_json: bool) -> None:
    """Create a remote directory (mkdir -p semantics).
    \f
    Parameters
    ----------
    config_ : str or None
        ``--config``; ``None`` reads ``.env`` and the environment.
    remote : str
        ``--remote``, the directory to create.
    as_json : bool
        ``--json``: print the envelope instead of the line.
    """
    cred = credentials(config_)
    make_remote_directory(remote, cred)
    _answer(as_json, remote, remote)


# ---------------------------------------------------------------------------
# rename
# ---------------------------------------------------------------------------


@cli.command()
@click.option(
    "--config",
    "config_",
    default=None,
    type=click.Path(),
    help="Path to a JSON/YAML config file or dir.",
)
@click.argument("paths", nargs=-1, required=True)
@_json_option
def rename(config_: str | None, paths: tuple[str, ...], as_json: bool) -> None:
    """Rename remote files or directories: OLD NEW [OLD NEW ...], in one connection.

    The renames run in order and stop at the first one the server refuses;
    the ones after it are not sent.
    \f
    Parameters
    ----------
    config_ : str or None
        ``--config``; ``None`` reads ``.env`` and the environment.
    paths : tuple of str
        ``OLD NEW`` pairs, flattened.
    as_json : bool
        ``--json``: print the envelope instead of the line.
    """
    if len(paths) % 2:
        raise click.UsageError("give the paths in pairs: OLD NEW [OLD NEW ...]")
    cred = credentials(config_)
    done = rename_many(list(zip(paths[::2], paths[1::2], strict=True)), cred)
    # The new names, in order, one per line or as the envelope's list.
    _answer(as_json, [new for _old, new in done], [new for _old, new in done])


# ---------------------------------------------------------------------------
# normalize-path
# ---------------------------------------------------------------------------


@cli.command(name="normalize-path")
@click.option("--path", "path_", required=True, type=str, help="Path to normalize.")
@_json_option
def normalize_path_cmd(path_: str, as_json: bool) -> None:
    """Normalize a remote path (single leading '/', no trailing '/').
    \f
    Parameters
    ----------
    path_ : str
        ``--path`` to normalize.
    as_json : bool
        ``--json``: print the envelope instead of the line.
    """
    normalized = normalize_path(path_)
    _answer(as_json, normalized, normalized)


# ---------------------------------------------------------------------------
# strip-path
# ---------------------------------------------------------------------------


@cli.command(name="strip-path")
@click.option(
    "--config",
    "config_",
    default=None,
    type=click.Path(),
    help="Path to a JSON/YAML config file or dir.",
)
@click.option("--address", required=True, type=str, help="Full sftp:// address.")
@_json_option
def strip_path_cmd(config_: str | None, address: str, as_json: bool) -> None:
    """Strip 'sftp://<host>' prefix from an SFTP address.
    \f
    Parameters
    ----------
    config_ : str or None
        ``--config``; ``None`` reads ``.env`` and the environment.
    address : str
        ``--address``, a full ``sftp://`` address.
    as_json : bool
        ``--json``: print the envelope instead of the line.
    """
    cred = credentials(config_)
    path = strip_sftp_path(address, cred)
    _answer(as_json, path, path)


# ---------------------------------------------------------------------------
# tempfile
# ---------------------------------------------------------------------------


@cli.command(name="tempfile")
@click.option(
    "--config",
    "config_",
    default=None,
    type=click.Path(),
    help="Path to a JSON/YAML config file or dir.",
)
@click.option("--ext", default="", type=str, help="Optional file extension (without leading dot).")
@click.option(
    "--subdir", default="", type=str, help="Optional subdirectory under sftp_destination_path."
)
def tempfile_cmd(config_: str | None, ext: str, subdir: str) -> None:
    """Reserve a unique remote path and print {sftp_address, url} as JSON.
    \f
    Parameters
    ----------
    config_ : str or None
        ``--config``; ``None`` reads ``.env`` and the environment.
    ext : str
        ``--ext`` of the random name.
    subdir : str
        ``--subdir`` under ``sftp_destination_path``.
    """
    cred = credentials(config_)
    with remote_tempfile(cred, ext=ext, subdir=subdir) as (addr, url):
        envelope.emit({"sftp_address": addr, "url": url})


# ---------------------------------------------------------------------------
# show-credentials
# ---------------------------------------------------------------------------


@cli.command(name="show-credentials")
@click.option(
    "--config",
    "config_",
    default=None,
    type=click.Path(),
    help="Path to a JSON/YAML config file or dir.",
)
def show_credentials(config_: str | None) -> None:
    """Print the resolved credentials as JSON (password masked).
    \f
    Parameters
    ----------
    config_ : str or None
        ``--config``; ``None`` reads ``.env`` and the environment.
    """
    cred = credentials(config_)
    # redacted() masks the password and hides keys this helper does not read.
    envelope.emit(redacted(cred))


def main() -> None:
    """Console entry point (``sftp-helper``).

    Click's own ``main()`` only special-cases ``ClickException``/``Abort``
    (and a broken pipe); a plain library exception (e.g. from ``upload()``)
    would otherwise propagate as a raw Python traceback instead of a clean
    CLI error. This wraps the whole invocation and translates that last
    case into a one-line stderr message + exit 1 — click's own control flow
    (usage errors, ``--help``, an explicit ``sys.exit(1)`` in a subcommand)
    already raises ``SystemExit``, a ``BaseException`` this does not catch,
    so it passes through untouched.
    """
    osh.console_never_refuses_a_character()
    try:
        cli()
    except Exception as err:  # noqa: BLE001 — last resort: see docstring
        click.echo(f"Error: {err}", err=True)
        sys.exit(1)


if __name__ == "__main__":  # pragma: no cover
    main()
