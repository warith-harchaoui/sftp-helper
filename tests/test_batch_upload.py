"""upload_many's per-file path, counted call by call against a fake server.

The fake replaces ``_system``, the single place a process is started, and
plays a small remote file system from each ``sftp -b`` batch: every
invocation is counted, which is what a host such as Gandi sees and throttles.
"""

import os
import shlex

import pytest

import sftp_helper as sftph
from sftp_helper import batch_upload
from sftp_helper import main as sftph_main
from sftp_helper.batch_upload import _levels

# The site root on the simulated server, and every directory above it.
ROOT = "/var/www/site"
ROOT_LEVELS = ("/", *_levels(ROOT))

CRED = {
    "sftp_host": "example.org",
    "sftp_login": "u",
    "sftp_https": "https://example.org",
    "sftp_destination_path": ROOT,
}


class FakeServer:
    """A remote tree (``files``: path -> size, ``dirs``) driven by sftp batches."""

    def __init__(self, dirs=ROOT_LEVELS, files=None):
        self.dirs = set(dirs)
        self.files = dict(files or {})
        self.calls: list[list[str]] = []
        self.fail_put_with: str | None = None
        self.size_skew = 0  # bytes added to every size `ls` reports
        # True plays a server without posix-rename@openssh.com: a rename onto
        # an existing file is refused, as SFTP version 3 specifies.
        self.legacy_rename = False
        self.absent_during_publish: list[str] = []  # destinations seen missing mid-batch

    def _long_line(self, path, size):
        return f"-rw-r--r--    1 u  g  {size + self.size_skew} Dec 28 16:30 {path}"

    def _ls(self, path):
        if path in self.files:
            return [self._long_line(path, self.files[path])]
        if path not in self.dirs:
            return None
        rows = [
            "drwxr-xr-x    2 u  g  4096 Dec 28 16:30 .",
            "drwxr-xr-x    2 u  g  4096 Dec 28 16:30 ..",
        ]
        for name, size in self.files.items():
            if os.path.dirname(name) == path:
                rows.append(self._long_line(name, size))
        for sub in sorted(self.dirs):
            if sub != path and os.path.dirname(sub) == path:
                rows.append(f"drwxr-xr-x    2 u  g  4096 Dec 28 16:30 {sub}")
        return rows

    def _run(self, line):
        """One command: ``(ok, stdout lines, stderr)``."""
        op, *args = shlex.split(line)
        if op == "mkdir":
            (path,) = args
            if path in self.dirs or os.path.dirname(path) not in self.dirs:
                return False, [], f"Couldn't create directory: {path}"
            self.dirs.add(path)
            return True, [], ""
        if op == "put":
            local, remote = args[-2:]
            if self.fail_put_with:
                return False, [], self.fail_put_with
            if os.path.dirname(remote) not in self.dirs:
                return False, [], f'dest open "{remote}": No such file or directory'
            self.files[remote] = os.path.getsize(local)
            return True, [], ""
        if op == "ls":
            rows = self._ls(args[-1])
            if rows is None:
                return False, [], f'Can\'t ls: "{args[-1]}" not found'
            return True, rows, ""
        if op == "rm":
            (path,) = args
            if not path.endswith(sftph_main._UPLOAD_TMP_SUFFIX):
                self.absent_during_publish.append(path)
            if path not in self.files:
                return False, [], "Couldn't delete file: No such file or directory"
            del self.files[path]
            return True, [], ""
        if op == "rename":
            old, new = args
            if self.legacy_rename and new in self.files:
                return False, [], f'Couldn\'t rename file "{old}" to "{new}": Failure'
            if old in self.dirs and new not in self.dirs:
                moved = {d for d in self.dirs if d == old or d.startswith(old + "/")}
                self.dirs = (self.dirs - moved) | {new + d[len(old) :] for d in moved}
                self.files = {
                    (new + f[len(old) :] if f.startswith(old + "/") else f): n
                    for f, n in self.files.items()
                }
                return True, [], ""
            if old not in self.files or new in self.dirs:
                return False, [], f'Couldn\'t rename file "{old}" to "{new}": Failure'
            self.files[new] = self.files.pop(old)
            return True, [], ""
        if op == "cd":
            return (args[0] in self.dirs), [], "" if args[0] in self.dirs else "Not a directory"
        raise AssertionError(f"unexpected sftp command {line!r}")

    def system(self, argv, env):
        with open(argv[argv.index("-b") + 1]) as fh:
            batch = [ln for ln in fh.read().splitlines() if ln]
        self.calls.append(batch)
        out, err = [], []
        for line in batch:
            tolerant = line.startswith("-")
            out.append(f"sftp> {line}")
            ok, rows, msg = self._run(line.lstrip("-"))
            out += rows
            if msg:
                err.append(msg)
            if not ok and not tolerant:
                return 1, "\n".join(out) + "\n", "\n".join(err) + "\n"
        return 0, "\n".join(out) + "\n", "\n".join(err) + ("\n" if err else "")


@pytest.fixture
def server(monkeypatch):
    fake = FakeServer()
    monkeypatch.setattr(sftph_main, "_system", fake.system)
    return fake


def _files(tmp_path, remote_dir, count, *, prefix="f"):
    pairs = []
    for i in range(count):
        local = tmp_path / f"{prefix}{i}.html"
        local.write_bytes(b"<p>x</p>" * (i + 1))
        pairs.append((str(local), f"{remote_dir}/{prefix}{i}.html"))
    return pairs


def _no_temp_left(server):
    return not [p for p in server.files if p.endswith(sftph_main._UPLOAD_TMP_SUFFIX)]


def test_ten_files_in_one_directory_take_one_listing_plus_two_calls(server, tmp_path):
    """The 28/12 run on Gandi cost about 6.4 calls per file; ten files now cost three."""
    files = _files(tmp_path, ROOT, 10)
    result = sftph.upload_many(files, CRED, archive=False)
    assert result == dict(files)
    assert len(server.calls) == 1 + 2
    for local, remote in files:
        assert server.files[remote] == os.path.getsize(local)
    assert _no_temp_left(server)
    # The directory existed: no mkdir was ever sent.
    assert not any("mkdir" in cmd for batch in server.calls for cmd in batch)


def test_a_new_directory_is_created_once_inside_the_first_put(server, tmp_path):
    files = _files(tmp_path, f"{ROOT}/livre/chapitres/fr", 10)
    sftph.upload_many(files, CRED, archive=False)
    assert len(server.calls) == 1 + 2
    mkdir_batches = [b for b in server.calls if any("mkdir" in c for c in b)]
    assert len(mkdir_batches) == 1  # the first file's put batch, nothing after
    assert f"{ROOT}/livre/chapitres/fr" in server.dirs
    assert all(server.files[remote] for _local, remote in files)


def test_two_directories_are_listed_in_one_call(server, tmp_path):
    server.dirs.update({f"{ROOT}/a", f"{ROOT}/b"})
    files = _files(tmp_path, f"{ROOT}/a", 3, prefix="a") + _files(
        tmp_path, f"{ROOT}/b", 4, prefix="b"
    )
    sftph.upload_many(files, CRED, archive=False)
    assert len(server.calls) == 1 + 2  # one listing call, one chunk for both


def test_overwrite_false_skips_present_files_from_the_listing(server, tmp_path):
    files = _files(tmp_path, ROOT, 5)
    server.files.update({remote: os.path.getsize(local) for local, remote in files[:4]})
    sftph.upload_many(files, CRED, archive=False, overwrite=False)
    # One listing for the directory, then two calls for the only missing file.
    assert len(server.calls) == 1 + 2


def test_a_partial_temp_file_is_resumed_by_upload(server, tmp_path, monkeypatch):
    files = _files(tmp_path, ROOT, 3)
    server.files[files[1][1] + sftph_main._UPLOAD_TMP_SUFFIX] = 1
    handed = []
    monkeypatch.setattr(
        sftph_main, "upload", lambda local, _c, addr, **k: handed.append((local, k)) or addr
    )
    sftph.upload_many(files, CRED, archive=False)
    assert [local for local, _k in handed] == [files[1][0]]
    assert handed[0][1]["resume"] is True


def test_a_size_mismatch_hands_the_file_to_upload(server, tmp_path, monkeypatch):
    server.size_skew = 1
    files = _files(tmp_path, ROOT, 2)
    handed = []
    monkeypatch.setattr(
        sftph_main, "upload", lambda local, _c, addr, **k: handed.append(local) or addr
    )
    sftph.upload_many(files, CRED, archive=False)
    assert handed == [local for local, _remote in files]
    # Listing, then the chunk's put batch: no file staged, no publish batch.
    assert len(server.calls) == 1 + 1


def test_a_connection_error_stops_the_batch_at_once(server, tmp_path, monkeypatch):
    server.fail_put_with = "ssh: connect to host example.org port 22: Connection timed out"
    monkeypatch.setattr(
        sftph_main, "upload", lambda *a, **k: pytest.fail("no fallback after a connection error")
    )
    files = _files(tmp_path, ROOT, 5)
    with pytest.raises(sftph.SFTPConnectionError):
        sftph.upload_many(files, CRED, archive=False)
    assert len(server.calls) == 1 + 1  # the listing, the failed put, nothing after


def test_the_old_per_file_route_cost_about_three_times_as_many_calls(server, tmp_path):
    """upload() alone per file, as upload_many did before: kept as the yardstick."""
    files = _files(tmp_path, ROOT, 10)
    for local, remote in files:
        sftph.upload(local, CRED, remote, progress=False)
    assert len(server.calls) >= 10 * 5


def test_a_published_file_replaces_the_old_one_without_ever_being_absent(server, tmp_path):
    """posix-rename overwrites in place: no rm of the destination, so no 404 window."""
    files = _files(tmp_path, ROOT, 2)
    for _local, remote in files:
        server.files[remote] = 1
    sftph.upload_many(files, CRED, archive=False)
    for local, remote in files:
        assert server.files[remote] == os.path.getsize(local)
    assert server.absent_during_publish == []
    assert len(server.calls) == 1 + 2
    assert _no_temp_left(server)


def test_a_server_without_posix_rename_gets_rm_then_rename(server, tmp_path):
    server.legacy_rename = True
    files = _files(tmp_path, ROOT, 1)
    ((local, remote),) = files
    server.files[remote] = 1
    sftph.upload_many(files, CRED, archive=False)
    assert server.files[remote] == os.path.getsize(local)
    assert server.absent_during_publish == [remote]
    assert _no_temp_left(server)


def test_single_upload_publishes_by_atomic_rename(server, tmp_path):
    ((local, remote),) = _files(tmp_path, ROOT, 1)
    server.files[remote] = 1
    sftph.upload(local, CRED, remote, progress=False)
    assert server.files[remote] == os.path.getsize(local)
    assert server.absent_during_publish == []


def test_chunks_are_bounded_in_files(server, tmp_path, monkeypatch):
    monkeypatch.setattr(batch_upload, "_CHUNK_FILES", 4)
    files = _files(tmp_path, ROOT, 10)
    sftph.upload_many(files, CRED, archive=False)
    assert len(server.calls) == 1 + 3 * 2  # chunks of 4, 4 and 2
    assert all(server.files[remote] == os.path.getsize(local) for local, remote in files)


def test_chunks_are_bounded_in_bytes(server, tmp_path, monkeypatch):
    monkeypatch.setattr(batch_upload, "_CHUNK_BYTES", 20)
    files = _files(tmp_path, ROOT, 3)  # 8, 16 and 24 bytes
    sftph.upload_many(files, CRED, archive=False)
    assert len(server.calls) == 1 + 3 * 2  # 8+16 > 20: each file alone, the last too big
    assert _no_temp_left(server)


def test_two_files_with_one_name_never_share_a_chunk(server, tmp_path):
    server.dirs.update({f"{ROOT}/fr", f"{ROOT}/en"})
    (tmp_path / "fr").mkdir()
    (tmp_path / "en").mkdir()
    files = []
    for lang, body in (("fr", b"bonjour"), ("en", b"hello, world")):
        local = tmp_path / lang / "index.html"
        local.write_bytes(body)
        files.append((str(local), f"{ROOT}/{lang}/index.html"))
    sftph.upload_many(files, CRED, archive=False)
    assert len(server.calls) == 1 + 2 * 2
    assert server.files[f"{ROOT}/fr/index.html"] == 7
    assert server.files[f"{ROOT}/en/index.html"] == 12


def test_one_failed_put_does_not_stop_the_rest_of_its_chunk(server, tmp_path, monkeypatch):
    files = _files(tmp_path, ROOT, 4)
    broken = files[1][1] + sftph_main._UPLOAD_TMP_SUFFIX
    run = server._run

    def flaky(line):
        if line.startswith("put") and line.endswith(f'"{broken}"'):
            return False, [], "remote write failed: Failure"
        return run(line)

    monkeypatch.setattr(server, "_run", flaky)
    handed = []
    monkeypatch.setattr(
        sftph_main, "upload", lambda local, _c, addr, **k: handed.append(local) or addr
    )
    sftph.upload_many(files, CRED, archive=False)
    assert handed == [files[1][0]]
    for i in (0, 2, 3):
        local, remote = files[i]
        assert server.files[remote] == os.path.getsize(local)
    assert len(server.calls) == 1 + 2


def test_list_dir_stat_lists_each_depth_in_one_call(server):
    """294 directories cost 294 logins one at a time; a walk now costs one per depth."""
    for lang in ("fr", "en"):
        for i in range(30):
            d = f"{ROOT}/{lang}/p{i}"
            server.dirs.update({f"{ROOT}/{lang}", d, f"{d}/img"})
            server.files[f"{d}/index.html"] = 10 + i
            server.files[f"{d}/img/a.png"] = 100
    server.files[f"{ROOT}/index.html"] = 5
    tree = sftph.list_dir_stat(ROOT, CRED)
    assert len(tree) == 1 + 2 * 30 * 2
    assert tree["fr/p7/index.html"]["size"] == 17
    assert tree["en/p0/img/a.png"]["size"] == 100
    # The root, then fr+en, then 60 pages, then 60 img folders.
    assert len(server.calls) == 4


def test_a_walk_level_wider_than_one_call_is_split(server, monkeypatch):
    monkeypatch.setattr(sftph_main, "_WALK_DIRS_PER_CALL", 7)
    for i in range(20):
        server.dirs.add(f"{ROOT}/d{i}")
        server.files[f"{ROOT}/d{i}/x.txt"] = i
    tree = sftph.list_dir_stat(ROOT, CRED)
    assert len(tree) == 20
    assert len(server.calls) == 1 + 3  # the root, then 20 directories in 7 + 7 + 6


def test_a_missing_parent_among_several_is_created_by_its_chunk(server, tmp_path):
    server.dirs.add(f"{ROOT}/a")
    files = _files(tmp_path, f"{ROOT}/a", 2, prefix="a") + _files(
        tmp_path, f"{ROOT}/new/deep", 2, prefix="n"
    )
    sftph.upload_many(files, CRED, archive=False)
    assert {f"{ROOT}/new", f"{ROOT}/new/deep"} <= server.dirs
    assert all(server.files[remote] == os.path.getsize(local) for local, remote in files)
    assert len(server.calls) == 1 + 2
