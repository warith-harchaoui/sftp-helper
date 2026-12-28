"""The gzip decision of the bulk archives, tested on numbers alone (no server)."""

import os

import pytest

from sftp_helper import transfer_plan as tp

# ---------------------------------------------------------------------------
# ThroughputMeter
# ---------------------------------------------------------------------------


def test_the_meter_ignores_small_or_instant_transfers():
    """A small transfer measures the fixed cost of a call, not the link."""
    meter = tp.ThroughputMeter()
    meter.record("u@h", tp.MIN_SAMPLE_BYTES - 1, 1.0)
    meter.record("u@h", tp.MIN_SAMPLE_BYTES, 0.0)
    assert meter.throughput("u@h") is None


def test_the_meter_averages_per_host_and_forgets_on_reset():
    meter = tp.ThroughputMeter()
    size = tp.MIN_SAMPLE_BYTES
    meter.record("u@a", size, 1.0)
    assert meter.throughput("u@a") == pytest.approx(size)
    meter.record("u@a", size, 0.5)  # twice as fast: the average moves by 30 % of the gap
    assert meter.throughput("u@a") == pytest.approx(size * 1.3)
    assert meter.throughput("u@b") is None
    meter.reset()
    assert meter.throughput("u@a") is None


# ---------------------------------------------------------------------------
# cheapest_level / gzip_level
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("throughput", "expected"),
    [
        (100e6, 0),  # above the 65 MB/s break-even of level 1: send plain
        (8e6, 1),  # the assumed WAN uplink: level 1
        (1e6, 6),  # below the 3 MB/s break-even of level 6
    ],
)
def test_the_assumed_costs_give_the_documented_break_evens(throughput, expected):
    assert tp.cheapest_level(throughput, tp.ASSUMED_COSTS) == expected
    assert tp.gzip_level(throughput) == expected


def test_the_break_evens_are_where_the_docstring_says():
    (s1, r1), (s6, r6) = tp.ASSUMED_COSTS[1], tp.ASSUMED_COSTS[6]
    assert (1 / s1) * (1 - r1) == pytest.approx(65e6)
    assert (r1 - r6) / (s6 - s1) == pytest.approx(3e6)


def test_an_unknown_link_assumes_the_documented_uplink():
    assert tp.gzip_level(None) == tp.cheapest_level(tp.ASSUMED_THROUGHPUT, tp.ASSUMED_COSTS) == 1


def test_a_tie_keeps_the_archive_plain():
    """Compression that saves nothing and costs nothing is still skipped."""
    assert tp.cheapest_level(1e6, {1: (0.0, 1.0), 6: (0.0, 1.0)}) == 0


def test_incompressible_data_goes_plain_at_any_speed():
    """Random bytes (already-compressed media) come out of zlib no smaller."""
    sample = os.urandom(256 << 10)
    for throughput in (1e3, 1e6, 1e9):
        assert tp.gzip_level(throughput, sample) == 0


def test_compressible_data_is_gzipped_on_a_slow_link_only():
    sample = b"<p>hello, world</p>\n" * (64 << 10)
    assert tp.gzip_level(1e3, sample) in (1, 6)
    assert tp.gzip_level(1e15, sample) == 0


def test_measured_costs_have_the_shape_of_the_assumed_ones():
    costs = tp.measure_costs(b"a" * 4096)
    assert set(costs) == set(tp.ASSUMED_COSTS)
    for seconds_per_byte, ratio in costs.values():
        assert seconds_per_byte > 0
        assert 0 < ratio < 1
