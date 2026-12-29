"""rename / rename_many against the fake server of test_batch_upload: one call, stop at a refusal."""

import pytest

import sftp_helper as sftph
from tests.test_batch_upload import CRED, ROOT, FakeServer, server  # noqa: F401 - fixture


@pytest.fixture
def site(server):  # noqa: F811 - the imported fixture
    """A published site, a staged next version, one file in each."""
    for d in ("mageiros", "mageiros/atlas", "mageiros.next"):
        server.dirs.add(f"{ROOT}/{d}")
    server.files[f"{ROOT}/mageiros/atlas/index.html"] = 10
    server.files[f"{ROOT}/mageiros.next/index.html"] = 20
    return server


def test_a_swap_is_two_renames_in_one_call(site):
    """site -> site.bak then site.next -> site: one login, the tree moves with its files."""
    done = sftph.rename_many(
        [
            (f"{ROOT}/mageiros", f"{ROOT}/mageiros.bak"),
            (f"{ROOT}/mageiros.next", f"{ROOT}/mageiros"),
        ],
        CRED,
    )

    assert len(done) == 2
    assert len(site.calls) == 1
    assert site.files[f"{ROOT}/mageiros.bak/atlas/index.html"] == 10
    assert site.files[f"{ROOT}/mageiros/index.html"] == 20
    assert f"{ROOT}/mageiros.next" not in site.dirs


def test_a_refused_rename_stops_the_batch_and_says_what_was_done(site):
    """The first move fails (its target exists): the second one is never sent."""
    site.dirs.add(f"{ROOT}/mageiros.bak")

    with pytest.raises(sftph.SFTPRenameError) as caught:
        sftph.rename_many(
            [
                (f"{ROOT}/mageiros", f"{ROOT}/mageiros.bak"),
                (f"{ROOT}/mageiros.next", f"{ROOT}/mageiros"),
            ],
            CRED,
        )

    assert caught.value.done == []
    assert caught.value.failed == (f"{ROOT}/mageiros", f"{ROOT}/mageiros.bak")
    assert f"{ROOT}/mageiros.next" in site.dirs  # untouched
    assert len(site.calls) == 1


def test_a_failure_after_the_first_rename_reports_it_done(site):
    with pytest.raises(sftph.SFTPRenameError) as caught:
        sftph.rename_many(
            [(f"{ROOT}/mageiros", f"{ROOT}/mageiros.bak"), (f"{ROOT}/absent", f"{ROOT}/mageiros")],
            CRED,
        )

    assert caught.value.done == [(f"{ROOT}/mageiros", f"{ROOT}/mageiros.bak")]
    assert caught.value.failed == (f"{ROOT}/absent", f"{ROOT}/mageiros")


def test_rename_one_file_returns_its_new_path(site):
    assert (
        sftph.rename(f"{ROOT}/mageiros.next/index.html", f"{ROOT}/mageiros.next/a.html", CRED)
        == f"{ROOT}/mageiros.next/a.html"
    )
    assert site.files[f"{ROOT}/mageiros.next/a.html"] == 20


def test_no_pair_makes_no_call(server):  # noqa: F811
    assert sftph.rename_many([], CRED) == []
    assert server.calls == []


def test_a_quote_in_a_path_is_refused_before_any_call(server):  # noqa: F811
    with pytest.raises(ValueError):
        sftph.rename(f'{ROOT}/a" "b', f"{ROOT}/c", CRED)
    assert server.calls == []
