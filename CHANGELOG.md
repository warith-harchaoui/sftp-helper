# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Fixed

- **A refused password login now costs one attempt, not three.** OpenSSH asks for the password three times by default and `sshpass` answers every prompt, so each refused call counted as three failed logins and hastened a fail2ban lockout. Password auth now passes `NumberOfPasswordPrompts=1`; key auth is unchanged.

## [3.9.0] - 2026-12-31

### Fixed

- **Opening the shared connection no longer waits ten minutes.** In debug mode `ssh -f` keeps its stderr when it detaches. The master opened with `-v` held the pipe sftp-helper reads to the end, so the call that opened it waited for the master to die, `ControlPersist` later. The master now opens without `-v`; the other calls keep the trace.

### Changed (breaking)

- **The command line keeps the suite's JSON contract.** `remote-stat`, `tempfile` and `show-credentials` print one envelope, `{"ok": true, "data": ..., "error": null}`, in place of the bare object. A script reads `.data.size` where it read `.size`. `remote-stat` of an absent path prints `"data": null` and still exits 1. The other commands keep their plain line and take `--json` to print the envelope. A failure under `--json` prints `{"ok": false, "data": null, "error": {"type", "message"}}` on stdout.
- **`exists` and `dir-exists` exit 2 when the check could not run.** They exit 0 for yes and 1 for no, as before. A check that raised (refused login, unreachable host) used to exit 1 too, so a script could not tell "absent" from "could not ask".

### Added

- **`hidden=True` on `list_dir` and `list_dir_stat`.** Both leave names that start with a dot out by default, as the local folder walk does, so a sync compares the same files on both sides. A backup needs `.htaccess`: with `hidden=True` the listing keeps dotfiles and walks into hidden directories. `.` and `..` stay out.
- **A refused login says how far it went.** Each `ssh` or `sftp` call runs with `-v`. sftp-helper keeps the trace out of the stderr that callers read. A failed login quotes its authentication steps and names the case: the server refused the password it received, sshpass sent no password, no method matched, or the connection closed before the password step. A bare "Permission denied" could not tell a wrong password from a lockout. Its throttling hint also misled after hours without a single call. sftp-helper makes no extra call after a refusal. `SFTP_HELPER_SSH_TRACE=no` (or `0`, `false`, `off`) turns it off.
- **`sha256=` on `upload`.** The local file is hashed first, so a file with another digest stops before its first byte leaves. When the server runs commands, it then hashes the transferred copy with `sha256sum` (GNU, BusyBox) or `shasum -a 256` (macOS, BSD) before the copy takes its final name. A mismatch raises `ValueError` and leaves the destination untouched. An SFTP-only account checks the size alone and logs a warning. With `overwrite=False`, a remote file of the right size counts as in place only when the server's digest matches.
- **`SFTPError`, exported by `sftp_helper`.** The failures the library raises on its own now use it, in place of a bare `Exception`. `SFTPConnectionError` and `SFTPRenameError` subclass it. Since it subclasses `Exception`, an existing `except Exception` still catches it.

- **`rename` and `rename_many`, with `sftp-helper rename` and a `/rename` route.** The public API could not rename a remote file or directory, so swapping a published directory for a staged one meant calling the private `_run_sftp`. `rename_many` sends every pair in one `sftp` call, in order. The batch stops at the first refusal, so in a swap the second move never runs if the first one failed. `SFTPRenameError` lists the renames done before the refusal and the pair that was refused. A directory moves with everything under it.
- **`list_dir_stat` lists a whole depth level in one call.** The walk goes breadth first, with up to 100 directories per `sftp` batch. A site of 294 directories six levels deep took 294 logins, one directory at a time. It now takes about six.
- **SSH compression, on by default.** Each `ssh` or `sftp` call passes `-o Compression=yes`, the detached master connection included, since under ControlMaster the master negotiates compression for the calls attached to it. Gandi's SFTP offers `zlib@openssh.com` both ways but runs no command, so `upload_many` goes file by file there with SSH compression as its only compression. HTML, JSON or SVG shrink to about a third. PDF, images or zip files gain almost nothing. `SFTP_HELPER_COMPRESSION=no` (or `0`, `false`, `off`) turns it off on a fast LAN, where zlib becomes the bottleneck.
- **`SFTPConnectionError`, exported by `sftp_helper`.** It is raised when the server was never reached or refused the login. It subclasses `Exception`, so every existing `except Exception` catches it as before. A caller who needs to tell "unreachable" from "file missing" catches this one. The error message holds one level instead of two nested wrappers.

### Fixed

- **A download no longer joins two versions of a file.** `reget` continues a `.part` file from its size, whatever it holds. A file rewritten on the server between two calls got the new tail appended to the old head. The remote file's size and mtime now live in `<local_path>.part.meta`. Before `reget`, a `.part` is dropped when that record differs or is missing. `ls -l` dates a recent file to the minute, so `sha256=` remains the only proof of content.
- **A batch upload resumes after a cut.** Until now the archive of `upload_many` had a random name. `tarfile` also stamped its gzip header with the current time, so each call built a new archive. A failure also deleted the partial. The name now comes from the batch (names, sizes, mtimes, gzip level). The gzip header holds no date, while a failed upload or extraction keeps the remote archive for the next call with the same files. A finished extraction removes it.
- **A batch download resumes after a cut.** The archive of `download_many` was built in a random scratch directory, deleted whatever the outcome. It now takes its name from the batch, on the server and in the local temp directory. A failed download or unpack keeps both. The next call reuses the server's archive when every file still exists and none is newer than the archive (`find -newer`), then resumes the local `.part`. Otherwise the server builds the archive again under a temporary name and moves it into place in one step. `find -newer` compares whole seconds on some systems, so a file rewritten within the second its archive was built goes unseen.
- **A published file stays online while it is replaced.** An upload used to remove the old file, then rename the temp file onto it, so between the two commands the destination did not exist: a 404 on a web host, or a site served without its `.htaccess`. The publish now sends `rename` alone, which OpenSSH carries out with the server's `posix-rename@openssh.com` extension (Gandi's 8.4p1 offers it), so the old file is replaced in one step. A server without the extension refuses to rename onto an existing file. Only then is the old file removed and the rename sent again. The publish still costs one call per file.

### Changed

- **os-helper 5.2.0 is the new minimum.** Every `ssh` or `sftp` process starts through `osh.system(encoding="utf-8")`. A byte OpenSSH escapes still turns into U+FFFD on its own, on Windows too. Line ends still read as `\n`. The process now reads an empty stdin in place of the caller's. `remote_tempfile` names its file with `osh.random_name(size=32)`, 32 hex characters as before. Auto-named uploads already hash the file with `osh.hashfile`, whose engine changed in os-helper 5.0: under the old floor, one file sent from two machines got two remote names. The probe of the shared connection runs through `osh.system(log=False)`, quiet in the log.
- **More plumbing comes from os-helper.** The batch file, the API's scratch folders, their cleanup, the platform and `PATH` checks go through os-helper. The control socket keeps its SHA-256 name, so a running master connection stays in use.
- **`upload_many` without exec sends files in chunks.** Two calls per file still meant about 4,500 logins for the 2,250 changed files of the livre-elephant site, the pace that made Gandi refuse logins for a whole evening on 28/12. A chunk now holds up to 50 files or 32 MiB, sent in two `sftp` calls: the puts with an `ls` of each temp file, then the renames with an `ls` of each final path. Ten files in one directory take 3 calls, against 21 before. The commands of a chunk are tolerant, so one failed `put` hands its file to `upload()` without stopping the others. Two files with the same name never share a chunk, since the `ls` lines are matched by name.
- **`upload_many` without exec makes two `sftp` calls per file instead of six.** On 28/12, 21 files sent to Gandi cost 135 calls in 17 minutes, before Gandi closed the connection. Part of the waste was a check of the same parent directory for each file. Each directory is now listed once per call. Each file then takes one batch (`mkdir` of the levels not seen yet, `put`, `ls` of the temp file) followed by a second batch that publishes it and checks the result. Ten files in one directory take 21 calls, against 60 before. A file that fails goes back to `upload()` as before, as does a file whose partial temp file waits to be resumed. A connection error stops the batch at once. This path shows no per-file byte bar, since polling it costs one stat per tick.
- **Bulk archives are gzipped only when it pays.** Under SSH compression the tar of `upload_many` / `download_many` goes plain, since gzipped bytes would go through zlib twice. With SSH compression off, the choice between gzip at level 1 or 6 and a plain tar rests on the throughput measured on earlier transfers to the host, plus a 1 MiB sample of the files for an upload. The rule lives in the new module `sftp_helper.transfer_plan`, tested without a server.
- **`download_many` archives files where they are.** The remote `tar` reads the requested files in place, without the staging copy that doubled the disk used on the server. Only the requested members are written locally, each through a `.part` file. A batch whose command would exceed Linux's 128 KiB argument limit is split into several archives.
- **One file never takes the archive path.** With a single file, `upload_many` and `download_many` skip the exec probe and the archive, which only added one round trip.

- **A permanent error is no longer retried.** An unknown host name, an untrusted host key or a refused login raises `SFTPConnectionError` at the first attempt of an upload or a download. Four attempts cost 24 s per typo. Retrying a refused login also trips a server's lockout.
- **`sftp-helper-mcp` listens on port 8007 by default, instead of 8000.** Nine bricks of the suite shared port 8000, so no two of them ran side by side. The suite's Code Mode gateway, one MCP endpoint in front of every running brick, found none of them to reach. `--port` and `SFTP_HELPER_PORT` choose another port as before.
- **The Windows console fix comes from os-helper.** The cp1252 fix of the previous release now calls os-helper's `console_never_refuses_a_character()` in place of a local copy of that function. os-helper 4.4.0 is the new minimum: its `envelope` module holds the JSON contract, while its `sha256_file` replaces a local copy.
- **No upper bound on any dependency.** `click`, `os-helper`, `fastapi`, `uvicorn`, `python-multipart`, `fastmcp` and `pytest-cov` keep their floor and lose their cap, which refused a newer release with no recorded reason. The test suite passes against os-helper 5.0.0.
- **The MCP (Model Context Protocol) surface runs on FastMCP.** Installing the `[mcp]` extra now pulls `fastmcp` in place of `fastapi-mcp` and its `mcp<2` cap, which clashed with every package needing version 2 of the `mcp` library. Python 3.11 and later get fastmcp 4, built on `mcp` 2.x, while Python 3.10 gets fastmcp 3, which stays on `mcp` 1.x. Every HTTP route is published as a tool at the same `/mcp` path, as before.

### Fixed

- **`SFTP_HELPER_REFUSAL_RETRIES=0` means no retry.** The value went through `int(raw or 3)`, where `"0"` is false, so zero turned back into 3 and the retries after a refused login could not be switched off. Zero now stops at the first refusal. An empty or absent variable keeps 3. A value that is not a non-negative integer does the same and logs a warning.
- **Dotfiles are found on the server.** OpenSSH's `ls` hides names that start with a dot, so `remote_stat` never saw `.htaccess` or an upload's own temp file. Each upload of a dotfile then failed its size check on every retry. Listings now use `ls -la` and drop `.` and `..`. `list_dir_stat` still leaves dotfiles out, as `list_dir` and the local folder walk do.
- **An undecodable byte in OpenSSH's messages no longer kills a transfer.** The macOS client escapes part of a multibyte character in its messages; the strict UTF-8 decode raised `UnicodeDecodeError` before the exit code was read. Output is now decoded with replacement.

- **A settings file no longer borrows a password from the shell.** Before this fix, a key-auth `settings.yaml` for host A took the `SFTP_PASSWD` exported for host B. Then `sshpass` sent host B's password to host A. Optional keys now come only from the source that supplied the three required ones: the file, or the environment when no file holds them. Beside a complete file, an exported variable is ignored. One warning names it, without its value. Whoever kept the password in the shell next to a file now writes it in the file.
- **The quick start joins remote paths with `posixpath.join`.** Its `+ "/" +` produced `//example.txt`.
- **`sftp-helper-mcp` without its extra prints one line.** A missing extra ended in a traceback that buried the install command. The command, `--help` included, now prints that command (`pip install "sftp-helper[mcp]"`) on one line and exits 1. A library import of the module raises `ImportError` as before.

## [3.8.1] - 2026-12-07

### Fixed

- **`--help` survives a redirected Windows console.** Redirected on Windows (`--help > help.txt`, a CI log), stdout takes the cp1252 code page, which has neither ⭐️ nor →, so the last line of the help killed the command with a `UnicodeEncodeError`. stdout and stderr now print `?` for a character the code page lacks; a test replays the `--help` of each console script on a cp1252 stream.

## [3.8.0] - 2026-11-23

### Added

- Every command line ends its `--help` on one line, after a blank one: `⭐️ on GitHub: https://github.com/warith-harchaoui/sftp-helper`. A test checks it for each console script. README.md and LISEZMOI.md carry one invitation to star the repository, right after the paragraph that says what the tool does.

### Changed

- Every module that logs declares `logger = logging.getLogger(__name__)` at the top and logs through it instead of `osh.info(...)`, so each record carries the module's dotted name rather than `os_helper`, and a CLI that configures its own package logger now sees them. Logging is still configured only in the entry point.
- CODING.md and CONTRIBUTING.md state the logging rule (a module logger, configuration only in the entry point) and the modern typing syntax (`list[dict]`, `str | None`).

## [3.7.1] - 2026-11-15

### Changed

- **No upper bound on Python any more.** `requires-python` was capped at
  `>=3.10,<3.14` with no recorded reason, which refused every newer Python at install
  time; it is now `>=3.10`. Badges and prerequisites say "Python 3.10 or later".

## [3.7.0] - 2026-11-15

### Added

- **Pacing on every contact with the server** (`_remote`, the one door that
  `_run_sftp`, `_run_ssh_exec` and `_probe_exec` now go through): a random
  pause measured from the previous contact, 1.5 to 4 s when a fresh login is
  needed, 0.3 to 1.5 s on a live shared connection. Random, never fixed.
  Tunable with `SFTP_HELPER_PACE_CONNECT` / `SFTP_HELPER_PACE_REUSE`
  (`"min,max"`, `"0,0"` disables).
- **Backoff on a refusal after earlier success**: a host that refuses a login
  that worked minutes before is throttling, so the call waits (exponential
  backoff with full jitter, at least 60 s, `SFTP_HELPER_REFUSAL_RETRIES`, 3 by
  default) instead of failing. A refusal on the very first login is reported
  at once with a hint, since retrying a wrong password only feeds fail2ban.

### Fixed

- **Password auth reused no connection at all.** `ControlMaster=auto` leaves
  its master as a child of `sshpass`, which takes it down at the end of every
  call, so each call logged in again; a loop of small calls became a burst of
  logins, and Gandi Simple Hosting started refusing the correct password after
  a few of them. A detached master (`ssh -f -N`) is now opened after the first
  successful call and every later call attaches to it. A failed attempt is not
  retried for ten minutes.
- The transfer retries slept a fixed `2**attempt`; they now use full jitter.
- The path-guard test flagged a bare `"/srv"` in a test added by `69fb66d`.
- **Accented names were not found.** `ls` answers octal escapes
  (`Conditions_g\303\251n\303\251rales.pdf` on Gandi); they are now decoded,
  where the file used to be reported missing and its transfer failed.
- `download` creates the destination's parent folder: `download_many` on its
  file-by-file path failed on every file of a new tree.
- `list_dir` no longer returns the `sftp> ls -1` echo, nor the full paths some
  servers (Gandi) answer.
- An unknown host key now says how to check it and pass it through
  `sftp_known_hosts`.

## [3.6.3] - 2026-11-05

### Fixed

- **`sftp-helper-mcp --help` started the server.** The entry point read its
  bind from `SFTP_HELPER_HOST` / `SFTP_HELPER_PORT` and ignored its arguments,
  so `--help` bound a port and never returned. It is now a click command:
  `--help` prints the usage, `--host` / `--port` are accepted, and a plain run
  behaves as before (same variables, same `127.0.0.1:8000` default, same
  banner). `tests/test_every_command_answers_help.py` runs every console script
  with `--help` under a timeout.
- **The two trigger catalogues had drifted apart.** `TRIGGERS.md` and the
  skill's `references/triggers.md` are now one text, written to both paths,
  and `scripts/check_triggers.py` fails when they differ. The `tempfile` row
  no longer calls the CLI and API path self-deleting: they mint a name and
  upload nothing; only the library `with` block deletes the file on exit.

## [3.6.2] - 2026-11-05

### Fixed

- **`strip_sftp_path` removed the host name from anywhere in the path and
  ignored the port.** It ran `str.replace(host, "")`, so
  `/www/sftp.example.com/a.txt` became `/www//a.txt` and
  `sftp://sftp.example.com:2222/a.txt` became `/:2222/a.txt`. Every remote
  path goes through it. The authority (`user@`, host, `:port`) is now removed
  from the head of the address only, with or without the `sftp://` scheme,
  and a directory bearing the host's name is left intact.
- **The MCP surface published `/show-credentials` as a tool** while its
  description promised that no MCP tool exposes the credentials. The route is
  now excluded from the MCP tools (it stays on the HTTP API), and the
  description lists the tools actually served.

## [3.6.1] - 2026-11-01

### Fixed

- **The published metadata capped `os-helper<4`, so nobody installing from the
  index could reach 4.0.0.** The ceiling was raised in this repository on
  2026-10-31, but a wheel's `Requires-Dist` is frozen at upload: until this
  release a fresh resolve still pulled os-helper 3.1.0 and the raised ceiling
  reached no installer at all. This release is what carries the `<5` to the
  index. The single call here, in `main.py`, hashes a path `osh.checkfile` has already
  proven present, so the stricter contract cannot reach it.

## [3.6.0] - 2026-10-25

### Changed
- **One command line, built with click.** `sftp-helper` now runs the click
  implementation; the argparse CLI and the `sftp-helper-click` twin are gone,
  with the `[cli]` extra. `click` is a core dependency, the CLI no longer being
  optional.

  Parity was verified before the removal by introspecting the `ArgumentParser`
  and `click.Group` objects rather than diffing help text: both doors agreed on
  all twelve subcommands and every flag.

- `cli_click.py` is now `cli.py`; `cli_argparse.py` is deleted, and the module
  no longer guards `import click` behind a try/except install hint.
- `os-helper` cap widened to `<4` (os-helper 3.0.0 dropped its own CLI).

### Fixed
- `--help` described the tool as the "click twin of the argparse CLI" — a
  layout that no longer exists. It now says what the tool does.
- `-V` had no short form, though the argparse door offered one.

### Tests
The `cli_driver` fixture was parametrized over both backends so the pair could
be checked for drift. It now has one backend and survives for what it still
does: run a command and pre-patch `credentials` for the fourteen subcommand
tests. No scenario was lost — the parametrization was the duplication.

### Migration
`sftp-helper-click <verb>` becomes `sftp-helper <verb>` — same verbs, same
flags. `pip install "sftp-helper[cli]"` fails on the unknown extra; plain
`pip install sftp-helper` carries the CLI.

## [3.5.2] - 2026-10-22

### Changed

- **The logger workaround is gone, because the cause was fixed upstream.**
  3.5.1 had to silence os-helper's logger around the credential probe: that
  package logged at ERROR *and* raised, so the absence this handler exists to
  absorb was still printed for us. os-helper 2.9.1 stopped logging what it
  raises, so catching the exception is now sufficient — which is what catching
  an exception should mean.

  The import is still silent; it is silent for the right reason now. The
  `os-helper` floor rises to `>=2.9.1` accordingly, since the quiet is a
  property of the dependency rather than of this file — and a test holds that
  floor, because an older os-helper would let the stderr noise back in for
  whoever pins, with nothing red to show for it.

## [3.5.1] - 2026-10-22

### Fixed

- **Importing `sftp_helper.api` or `.mcp` wrote to stderr when no credentials
  were configured.** `_load_server_cred` deliberately tolerates their absence
  — it returns `{}` and the endpoints raise 503 lazily — but os-helper's
  config loader logs at ERROR *and* raises, so the handled absence was still
  printed for the caller.

  Importing either module without credentials is an ordinary thing to do:
  inspecting the routes, running the smoke tests, or an MCP host starting up
  — and an MCP host shows that stderr to its user, who has no idea why an SFTP
  error appeared. The probe now silences os-helper's logger for its duration
  and restores it afterwards. Held by a test that imports in a subprocess with
  a cleared environment and asserts stderr is empty; proven by reverting the
  fix and watching it report the exact line.

## [3.5.0] - 2026-10-21

### Changed

- **`POST /upload` renames `overwrite` to `no_overwrite`, and the old name is
  now a 400.** FastAPI **0.147.0** (released 2026-10-19) changed how omitted
  boolean form fields resolve: they are read as `False` "matching unchecked
  HTML checkboxes", and the release notes are explicit that this applies to
  "individual `Form` parameters [...] including required fields and fields
  with defaults of `True` or `None`" (PR #16523).

  `overwrite` was declared `bool = Form(True)`. Every client that simply left
  it out — which is every client, since it was the documented default — began
  getting `overwrite=False` instead: an upload whose destination already
  matched in size was silently skipped. Nothing in this repository changed;
  CI simply resolved a newer FastAPI than any developer machine had, which is
  why the build went red on 2026-10-19 with no commit to blame.

  Declaring the field `bool | None = Form(None)` does **not** escape it — the
  upstream note names that exact case. The only shape the new semantics
  cannot invert is an off-by-default flag, so the wire field is now
  `no_overwrite`, matching the CLI's own `--no-overwrite` spelling. Omitting
  it still means "overwrite", as documented.

  The rename on its own would have been worse than the bug: FastAPI ignores
  unknown form fields, so a client still sending `overwrite=false` would have
  been silently promoted to overwriting and would have clobbered the file it
  asked to keep. Sending the retired name is therefore a **400** that names
  the replacement, before anything touches the network or the disk.

  Kept a MINOR bump rather than MAJOR deliberately: the Python API is
  untouched, `upload(..., overwrite=)` still means what it always did, and no
  default behaviour is reversed — the change restores the documented default
  that upstream had inverted. The HTTP field rename is the breaking part, it
  only affects callers that named the flag explicitly, and those callers get
  a loud error rather than a silent flip.

## [3.4.0] - 2026-10-19

### Fixed

- **An established SFTP session had no bound at all.** `_ssh_options` passed
  `ConnectTimeout=30` with a comment claiming it meant "a call never hangs
  indefinitely". The first half was true; the conclusion did not follow.
  OpenSSH documents `ConnectTimeout` as the timeout used *when connecting* to
  the server — it covers the TCP connect and the key exchange, and nothing
  after them. Once a session is up, a server or network path that goes quiet
  mid-transfer was waited on forever, because neither the protocol nor the
  client provides a read timeout.

  The package was therefore bounded against a host that never answers and
  unbounded against one that stops answering — and it is the second that
  actually occurs. Elsewhere in this suite the same failure mode held a process
  at 0 % CPU for over four hours on half-closed sockets before it had to be
  killed.

  Every `ssh` and `sftp` invocation now also passes `ServerAliveInterval=15`
  and `ServerAliveCountMax=4`: an encrypted keepalive after 15 s of silence,
  giving up after four unanswered ones, so a dead session fails in about a
  minute. Override with `SFTP_HELPER_SERVER_ALIVE_INTERVAL` and
  `SFTP_HELPER_SERVER_ALIVE_COUNT_MAX`; set the interval to `0` to restore
  OpenSSH's own default of sending none.

  This matters more here than in a one-shot client because `ControlMaster=auto`
  is on: a wedged master connection does not only hang its own transfer, every
  later call in the run attaches to the same control socket and hangs with it.
  The multiplexing that makes bulk operations fast also widens the blast radius
  of a missing bound.

### Documentation

- **README / LISEZMOI gain a "When a connection stalls" section.** Neither
  mentioned timeouts before. The new section draws the distinction explicitly —
  a host that never answers versus one that stops answering — since conflating
  the two is what the old code comment did, and spells out the `ControlMaster`
  amplification so a reader deciding whether to disable keepalives knows the
  cost is shared across the whole run.

## [3.3.0] - 2026-09-04

### Changed

- **Bulk archive acceleration (`upload_many`/`download_many`) now uses
  `tar.gz` instead of `zip`/`unzip`**: `tar` ships on effectively every
  POSIX box (including minimal containers that lack `unzip`), so this
  widens which servers the accelerator actually engages on. As a side
  effect, fixes a latent bug where a caller passing an explicit dotfile
  path (e.g. `.env`) to `upload_many` would have it silently dropped by
  `os_helper.zip_folder`'s hidden-file skip on the archive path, while
  the per-file fallback path uploaded it fine — an inconsistency between
  the two code paths behind the same public call. Local extraction now
  also passes `filter="data"` (PEP 706) as defense in depth.

## [3.2.3] - 2026-08-21

### Fixed

- **`api.py` upload/download endpoints leaked the spooled temp file on a
  failed transfer**: FastAPI only wires a `background: BackgroundTasks`
  onto the outgoing response on the success path, so queuing cleanup via
  `background.add_task` inside a `finally` never ran it when the handler
  raised (the error response is a fresh `JSONResponse` the task was never
  attached to). Cleanup is now synchronous on the exception path and
  still deferred to after the response on success.
- **`_run_sftp_with_progress`'s worker thread silently swallowed
  exceptions**: an error inside the background `sftp`/batch call left
  `result` empty instead of propagating, surfacing later as a confusing
  `KeyError: 'code'` instead of the real cause. The worker now captures
  the exception and the main thread re-raises it after the progress bar
  is torn down, matching the inline (non-threaded) call path's behavior.

## [3.2.2] - 2026-08-17

### Changed

- **Docs**: README.md/LISEZMOI.md now explain what SFTP actually is and why
  an AI pipeline would use it, and ground host-key verification in the
  attack it prevents (a spoofed server intercepting an upload/download)
  instead of stating it as a bare mechanism. Module docstrings
  (`__init__.py`, `api.py`, `cli_click.py`, `main.py`, `mcp.py`) had their
  punctuation-dash asides rewritten as commas/colons/parentheses per the
  suite's writing charter. No behavior change.

## [3.2.1] - 2026-08-14

### Security

- **Path-injection guard**: `normalize_path()` (and therefore every
  remote-path-accepting function) and the two resumable-transfer local-path
  entry points now reject a path containing a newline, carriage return, NUL
  byte, or double quote — any of which could previously break out of an
  `sftp -b` batch command's quoting, including injecting an extra batch line
  (e.g. OpenSSH sftp's `!command` local-shell escape). Reachable via any
  caller-supplied `remote`/`local_path` on the HTTP API (e.g. `/exists`,
  `/download`) or an uploaded file's client-supplied filename.
- The remote `ssh`-exec shell commands built by the archive-accelerated bulk
  upload/download path (`_upload_many_archive`, `_download_many_archive`,
  `_remote_scratch_dir`) now use `shlex.quote()` instead of hand-rolled
  `f'"..."'` interpolation — a bare double-quoted path still lets
  `$(...)`/backtick command substitution through in a POSIX shell.

### Fixed

- **CLI**: an exception from the library (e.g. a connection failure, or the
  new path-injection guard above) now prints one clean `Error: ...` line to
  stderr and exits 1, instead of a raw Python traceback, on both CLI twins.
  `sftp-helper-click`'s console-script entry point now points at a new
  `cli_click.main()` wrapper (was `cli` directly) to make this possible.
- **API**: a library `ValueError` (malformed input) now maps to HTTP 400, and
  any other library exception (an SFTP-side failure: connection, auth, a
  missing remote path) maps to 502 — previously both collapsed into FastAPI's
  generic 500, indistinguishable from an actual server bug. Deliberate
  `HTTPException`s (e.g. `_cred_or_503`'s 503) keep their own status code.

## [3.2.0] - 2026-08-13

### Added

- **Bulk/folder transfers**: `upload()`/`download()` now handle a directory
  transparently — every file underneath goes through the new
  `upload_many`/`download_many`, which zip-and-ship as a single archive (one
  `put`/`get` plus one remote `unzip`/`zip`) whenever the server accepts exec,
  falling back to the per-file path automatically otherwise.
- **`overwrite`/`resume`/`progress` knobs** on `upload()`/`download()` (CLI:
  `--no-overwrite`/`--no-resume`/`--no-progress`; API: `overwrite` on
  `/upload`), mirroring `os_helper.download_file`'s design — `overwrite=False`
  turns a repeat call into an incremental sync.
- **`list_dir`/`list_dir_stat`/`remote_stat`**: read-side building blocks for
  the above. `list_dir` (optionally `recursive`) and `remote_stat` (size +
  mtime for one file) ship with full CLI (`list`, `remote-stat`) and API
  (`GET /list`, `GET /remote-stat`) surfaces; `list_dir_stat` and the
  `upload_many`/`download_many` batch primitives (arbitrary `(local, remote)`
  pairs, not just one directory tree) are library-only for now — the primary
  directory-transfer use case is already covered end-to-end by `upload`/
  `download`.

## [3.1.0] - 2026-08-08

### Added

- **MCP surface** (`sftp_helper.mcp`, `[mcp]` extra, entry point
  `sftp-helper-mcp`): exposes the existing FastAPI app (upload, download,
  delete, exists, dir-exists, mkdir, normalize-path, strip-path, tempfile) as
  MCP tools via `fastapi-mcp`, so any MCP-aware agent host can call them
  directly. Mirrors the pattern already shipped in `standpoint` /
  `vocal-helper` / `md2star` / `os-helper`. Closes the CLI/API/MCP surface
  gap for sftp-helper flagged in `ai-helpers/.private/do.md` §7.

## [3.0.0] - 2026-08-04

Swaps the SSH backend from the in-process **paramiko** library to the system
**OpenSSH `sftp` client**, and relaxes the credentials contract around
key-based auth. This is a breaking release.

### Changed

- **Backend: system OpenSSH `sftp` instead of paramiko.** Every operation now
  runs as a short-lived `sftp -b` batch subprocess, with success decided by the
  process **exit code** (so a benign stderr notice — e.g. OpenSSH's
  post-quantum key-exchange warning — on a successful transfer is never
  mistaken for a failure). A 30 s `ConnectTimeout` bounds a dead host.
  Authentication matches the operator's own `ssh`/`sftp`: the SSH agent,
  `~/.ssh` default identities, hardware tokens, and `~/.ssh/config` all work.
  Requires the `sftp` binary on `PATH` (preinstalled on macOS, most Linux, and
  Windows 10 1809+ / Server 2019+); a clear error is raised if it is missing.
- **Credentials contract relaxed.** Only `sftp_host`, `sftp_login` and
  `sftp_https` are required. `sftp_passwd` is now optional (empty ⇒ key / agent
  auth) and `sftp_destination_path` is optional, defaulting to the server root
  `/`.
- **Strict host-key verification** is now enforced via OpenSSH
  `StrictHostKeyChecking=yes` (was `paramiko.RejectPolicy()`); still no opt-out.
  `sftp_known_hosts` is added to the default stores via `UserKnownHostsFile`.

### Added

- **`sftp_key` credential** — path to your SSH key for password-less auth. The
  templates and docs now recommend pointing it at your **public** key
  (`~/.ssh/id_ed25519.pub`): OpenSSH signs via the agent / a hardware token, so
  no private-key material is ever named in — let alone copied into — a config
  file. A private-key path is still accepted (for setups with no agent); empty ⇒
  SSH agent + default identities.
- **`.env.example` template** and step-by-step `ssh-keygen` instructions
  (macOS / Ubuntu / Windows) added across the example files and the READMEs.
- **Live progress bar on upload *and* download**, matching
  `os_helper.download_file`: on an interactive terminal the transfer runs
  through `scp` under a pseudo-terminal and its meter drives
  `os_helper.progress_bar` (byte-scaled, ETA). Auto-suppressed off a TTY (CI /
  pipes), on Windows (no pty), or under password auth — those fall back to the
  plain `sftp -b` transfer.

### Removed

- **`paramiko` dependency dropped** — the package now has no Python SSH
  dependency beyond `os-helper`; the SSH backend is the system OpenSSH client.
- **Live `paramiko.SFTPClient`** is gone. `get_client_sftp` is kept as a thin,
  deprecated compatibility shim that validates connectivity and yields the
  credentials dict (there is no longer a persistent client object to expose).

### Notes

- Password auth (`sftp_passwd`) now requires the `sshpass` helper, since OpenSSH
  never reads a password from the command line; key-based auth is recommended.
  The progress bar is unavailable under password auth (it falls back to the
  plain, non-streamed transfer).

## [2.5.0] - 2026-08-02

Adopts the hardened AI Helpers foundation and tightens the CI gate.

### Changed

- **Requires os-helper 2.x** (`os-helper>=2.0.0,<3`, was `>=1.5.3`). The shared
  transfer progress bar (`osh.progress_bar`, used by upload / download) now
  comes from the stable 2.x foundation.
- **CI trimmed to a super-light gate:** the test matrix drops to a single Python
  (the full multi-version sweep runs locally before push), and the vestigial
  `ffmpeg` system-deps step (a template leftover; sftp-helper never touches
  ffmpeg) is removed. Lint stays fully blocking (`ruff check` + `ruff format
  --check`).

### Fixed

- README / LISEZMOI / EXAMPLES install commands no longer self-pin to a git tag
  (`@v2.4.0`); they use `pip install sftp-helper` (and `"sftp-helper[cli]"` /
  `"sftp-helper[api]"`), which always resolves to the latest published release.

### Added

- `tests/test_readme_install_pin.py` guards against the stale git self-pin ever
  returning to any Markdown file.

## [2.4.0] - 2026-08-01

### Removed

- **MCP surface dropped.** `fastapi-mcp`'s latest release (0.4.0) is
  incompatible with the latest `mcp` SDK (`Server.__init__()` signature
  mismatch), breaking CI with no available version pairing to pin around.
  Removed `sftp_helper/mcp.py`, the `sftp-helper-mcp` entry point, the
  `mcp` extra, and every doc mention. The library, both CLIs, and the
  FastAPI HTTP surface are unaffected — sftp-helper now ships **three**
  surfaces instead of four.
- **Agent skill dropped from the public repo.** Without an MCP surface,
  the Claude/OpenCode skill (`skills/`) no longer earns its keep as public
  distribution — moved to the gitignored `.private/skills/` (kept locally
  as reference, never published). `TRIGGERS.md` stays public; its
  skill-specific framing and dead `skills/` links are removed.

## [2.3.0] - 2026-07-20

### Added

- **Agent skill (Claude + OpenCode).** New `skills/sftp-helper/` package with a
  trigger-rich `SKILL.md` (third-person description, exhaustive enforced TRIGGER
  clause + SKIP clause) and progressive-disclosure references
  (`cli-reference.md`, `surfaces.md`, `config.md`, `triggers.md`), plus
  `skills/README.md` with install instructions. Symlinkable into
  `~/.claude/skills/` and `~/.opencode/skills/`.
- **`TRIGGERS.md`** at the repo root — the user-facing, exhaustive catalogue of
  phrasings, commands, functions, and context cues that should invoke
  sftp-helper (and when to reach for `bucket-helper` / `youtube-helper`
  instead). Referenced from README and LISEZMOI.
- **Features section** in README and LISEZMOI (French mirror) enumerating every
  operation, the four surfaces, and the strict host-key policy.

### Changed

- The FastAPI OpenAPI `version` is now resolved dynamically from installed
  package metadata instead of a hard-coded literal, so it can never drift from
  `pyproject.toml` on a release.

### Fixed

- `ruff format` compliance in `sftp_helper/main.py` (a `sftp.put(...)` call that
  the formatter collapses onto one line), so the CI lint job stays green.

### Notes

- No public API changes — `sftp_helper.__all__` is unchanged and
  backward-compatible. No GUI and no local-first claim are added (by design:
  sftp-helper transfers data to/from a remote server).

## [2.2.5] - 2026-07-20

### Changed

- **Upload and download now show a progress bar.** `upload` (`put`) and
  `download` (`get`) thread paramiko's transfer callback into the shared
  `os_helper.progress_bar` (byte scaled, ETA, auto-quiet on a non-TTY), so moving
  a large file gives live feedback. A small adapter converts paramiko's
  cumulative `(transferred, total)` callback to the bar's delta updates; download
  stats the remote file first to seed the bar total. Requires `os-helper>=1.5.3`.

## [2.2.4] - 2026-07-15

### Documentation

- Harmonize README/LISEZMOI to the AI Helpers common structure (single
  H1, PyPI + source install paths, refreshed pins to v2.2.4); no code
  changes.

## [2.2.3] - 2026-07-14

### Maintenance

- Apply the project coding standards across the package and `tests/`:
  Numpy-style docstrings on every function/class (including private and
  nested helpers), full type annotations with `from __future__ import
  annotations`, and comment density raised above the floor in every
  module. No public API or behavior changes.
- Route library logging through the os-helper logging surface
  (`osh.info/warning/error`) and adopt os-helper path/file utilities
  more widely; pin `os-helper>=1.5.0`.
- Refresh the project logo asset.

## [2.2.2] - 2026-07-08

### Documentation

- Cross-platform Install prerequisites (macOS / Ubuntu / Windows).

## [2.2.1] - 2026-07-07

### Documentation

- Establish suite-wide Python coding-style mandate in `CONTRIBUTING.md`:
  numpy-style docstrings on every function and class, module-level
  docstring header (with usage example + author), full type annotations,
  generous explanatory comments.
- `EXAMPLES.md` cookbook present at the repo root and linked from
  README + LISEZMOI.
- `print(...)` in docs (EXAMPLES.md / README / LISEZMOI) is followed by
  a `#`-comment showing the expected output (doctest / REPL style);
  library `.py` code uses `osh.info` / `osh.warning` / `osh.error`
  instead of bare `print`.
- Every `brew install <pkg>` mention is paired with a brew.sh hint when
  not already obvious from context.
- `.gitignore` updated to drop accidental `*config.json` commits while
  keeping `*config.json.example` templates tracked.
- Ship `sftp_config.json.example` template at the repo root for first-time setup.

### Changed

- Drop `requirements.txt` and `environment.yml` (redundant with
  `pyproject.toml`).
- Add GitHub Actions CI.

## [2.1.0] - 2026-06-28

### Changed

- Bump `os-helper` pin to v1.3.0.
- Remove xfail markers (paramiko issues no longer reproducible).
- Codebase / docstring cleanup.

## [2.0.1] - 2026-06-23

### Changed

- Bump `os-helper` pin to v1.1.0.

## [2.0.0] - 2026-05-23

### Changed (breaking)

- Replace `pysftp` with `paramiko` to enable strict host-key
  verification (no more silent host-key trust).

### Added

- `remote_tempfile` context manager for stage-and-share flows.

## [1.0.0] - 2024-11-05

First tagged release (pysftp-based).
