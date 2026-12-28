"""Whether a bulk archive is gzipped, chosen from the measured throughput.

One decision lives here, as pure functions of numbers so it tests without a
server: :func:`gzip_level` tells whether the archive that ``upload_many`` /
``download_many`` ship over an exec-capable server is compressed, and how
hard. Compression pays only while the link is slower than the compressor: on
a fast link, ``gzip -6`` costs more seconds than the bytes it saves.

:data:`METER` measures the throughput itself: every completed transfer of at
least :data:`MIN_SAMPLE_BYTES` feeds an exponential moving average per host.

The archive is gzipped only when SSH compression is off (see
``SFTP_HELPER_COMPRESSION`` in :mod:`sftp_helper.main`). With it on, the SSH
layer already runs zlib over the stream, and gzipped bytes fed to it again
gain nothing and cost a second pass.
"""

from __future__ import annotations

import threading
import time
import zlib

#: Transfers smaller than this are ignored by :class:`ThroughputMeter`. One
#: ``sftp`` call on a live shared connection still pays a fixed cost (process
#: start, channel and subsystem setup), about 0.1 s. At the assumed 8 MB/s an
#: 8 MiB transfer lasts about a second, so that fixed cost biases the sample
#: by about 10 %, always downward, which only makes compression look a little
#: more worthwhile than it is.
MIN_SAMPLE_BYTES = 8 << 20

#: Weight of the newest sample in the moving average. 0.3 lets the estimate
#: follow a link that changes within three or four transfers, while a single
#: outlier moves it by less than a third of its error.
_EWMA_WEIGHT = 0.3

#: Throughput assumed before the first measurement: 8 MB/s, a 64 Mbit/s WAN
#: uplink, the order of magnitude of a home or small-office line. It sits
#: below the 65 MB/s break-even of level 1 (see :func:`gzip_level`), so a
#: first batch of compressible data on an unknown link is compressed.
ASSUMED_THROUGHPUT = 8e6

#: Bytes of the batch sampled to measure how well it compresses. 1 MiB takes
#: zlib about 10 ms at level 1 and 30 ms at level 6: negligible next to any
#: transfer it decides about, large enough to span several files' headers.
SAMPLE_BYTES = 1 << 20

#: ``{level: (seconds per input byte, output/input ratio)}`` assumed when no
#: sample of the data is at hand, as for a bulk download, where the remote
#: side builds the archive. Single-core zlib runs at about 100 MB/s at level 1
#: and 30 MB/s at level 6 on text; HTML, JSON or source code shrink to about
#: 35 % and 28 % of their size. A guess about unseen data must pick a side:
#: text-like data gains a factor of three, while incompressible media lose
#: only the compression time (about 8 % at 8 MB/s).
ASSUMED_COSTS: dict[int, tuple[float, float]] = {1: (1 / 100e6, 0.35), 6: (1 / 30e6, 0.28)}


class ThroughputMeter:
    """Bytes per second per host, as a moving average of completed transfers."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._rate: dict[str, float] = {}

    def record(self, host: str, nbytes: int, seconds: float) -> None:
        """Fold one completed transfer into the host's average (small ones are ignored).

        Parameters
        ----------
        host : str
            ``user@host`` the transfer went to or came from.
        nbytes : int
            Bytes actually moved (a resumed transfer counts only its tail).
        seconds : float
            Duration of the transfer itself, pacing pauses excluded.
        """
        if nbytes < MIN_SAMPLE_BYTES or seconds <= 0:
            return
        rate = nbytes / seconds
        with self._lock:
            old = self._rate.get(host)
            self._rate[host] = rate if old is None else old + _EWMA_WEIGHT * (rate - old)

    def throughput(self, host: str) -> float | None:
        """Measured bytes per second for ``host``, ``None`` before the first sample."""
        with self._lock:
            return self._rate.get(host)

    def reset(self) -> None:
        """Forget every measurement (tests, or after a network change)."""
        with self._lock:
            self._rate.clear()


METER = ThroughputMeter()


def measure_costs(sample: bytes) -> dict[int, tuple[float, float]]:
    """Time zlib at levels 1 and 6 on ``sample``.

    Returns
    -------
    dict of int to (float, float)
        ``{level: (seconds per input byte, output/input ratio)}``, the shape
        of :data:`ASSUMED_COSTS`.
    """
    costs = {}
    for level in (1, 6):
        start = time.perf_counter()
        out = zlib.compress(sample, level)
        elapsed = max(time.perf_counter() - start, 1e-9)
        costs[level] = (elapsed / len(sample), len(out) / len(sample))
    return costs


def cheapest_level(throughput: float, costs: dict[int, tuple[float, float]]) -> int:
    """Level whose "compress, then send" time per byte is the lowest; 0 sends plain.

    Every term is proportional to the archive size, so the size drops out
    of the comparison. A tie keeps the archive plain.
    """
    per_byte = {0: 1 / throughput}
    for level, (seconds_per_byte, ratio) in costs.items():
        per_byte[level] = seconds_per_byte + ratio / throughput
    return min(per_byte, key=per_byte.get)


def gzip_level(throughput: float | None, sample: bytes = b"") -> int:
    """Compression level for a bulk archive: 0 (plain tar), 1 or 6.

    The archive is built, then sent: the two durations add up. Per input
    byte, level ``L`` costs ``1/speed_L + ratio_L/throughput`` and no
    compression costs ``1/throughput``; the cheapest wins. Hence two
    break-evens. Level 1 beats none while
    ``throughput < speed_1 * (1 - ratio_1)``; level 6 beats level 1 while
    ``throughput < (ratio_1 - ratio_6) / (1/speed_6 - 1/speed_1)``. With
    :data:`ASSUMED_COSTS` they fall at 65 MB/s and 3 MB/s.

    Parameters
    ----------
    throughput : float or None
        Measured link throughput in bytes per second; ``None`` assumes
        :data:`ASSUMED_THROUGHPUT`.
    sample : bytes, optional
        Up to :data:`SAMPLE_BYTES` of the files being archived, which gives
        the real speed and ratio. Without it, :data:`ASSUMED_COSTS` apply.

    Returns
    -------
    int
        ``0`` (no compression), ``1`` (fast) or ``6`` (gzip's default).
    """
    costs = measure_costs(sample) if sample else ASSUMED_COSTS
    return cheapest_level(throughput or ASSUMED_THROUGHPUT, costs)
