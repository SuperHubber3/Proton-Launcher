# SPDX-License-Identifier: GPL-3.0-only
"""Per-session performance summaries from MangoHud frame-time logs.

A profile with "Record performance" and MangoHud enabled gets its own output
folder under ``performance_root()``. The launcher adds MangoHud logging
options to ``MANGOHUD_CONFIG`` (see ``mangohud_logging_config``), MangoHud
writes a CSV log when the game exits, and the launcher summarizes the log
after the session ends.

Checked against MangoHud 0.8.4:

* Setting ``MANGOHUD_CONFIG`` without ``read_cfg`` makes MangoHud ignore
  ``MangoHud.conf`` completely. With ``read_cfg`` it reads the file first,
  then applies ``MANGOHUD_CONFIG`` on top.
* Options are applied in order, so values appended to an existing
  ``MANGOHUD_CONFIG`` override earlier ones.
* ``log_duration=0`` logs without a time limit and ``log_interval=0`` logs
  every frame. Both override values from ``MangoHud.conf``.
* An option value ends at ``,``, ``:`` or ``;``, so the output folder cannot
  contain those characters. Spaces are fine.
* MangoHud keeps the log in memory and writes it when logging stops or the
  program exits normally. A game killed by a signal leaves no log.
* Gamescope's ``--mangoapp`` overlay passes the environment to mangoapp,
  which writes the same format with ``mangoapp`` as the program name and no
  GPU name.
"""

from __future__ import annotations

import io
import json
import math
import os
import shutil
import time
import uuid
from array import array
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, TextIO

from .models import LaunchProfile
from .sessions import state_root

# Summaries kept per game in the configuration.
HISTORY_LIMIT = 20
# Raw logs are removed after this many days, or sooner when all raw logs
# together exceed RAW_LOG_MAX_BYTES (oldest summarized sessions first).
RAW_LOG_MAX_AGE_DAYS = 14
RAW_LOG_MAX_BYTES = 1 << 30
# Output folders that never got session metadata belong to failed launches.
ORPHAN_DIRECTORY_MAX_AGE = 86400
METADATA_NAME = "session.json"
# A frame slower than this multiple of the median frame time is a spike.
SPIKE_FACTOR = 2.0
# MangoHud starts the log this many seconds after the game creates its
# swapchain; 0 would disable automatic logging.
AUTOSTART_DELAY = 1
MANGOHUD_CONFIG_VARIABLE = "MANGOHUD_CONFIG"
# MangoHud ends an option value at any of these characters.
MANGOHUD_VALUE_DELIMITERS = frozenset(",:;")


def performance_root() -> Path:
    return state_root() / "performance"


def records_performance(profile: LaunchProfile) -> bool:
    """Whether a direct launch of ``profile`` writes a MangoHud frame-time log."""
    return bool(
        profile.record_performance
        and profile.enable_mangohud
        and not profile.launch_through_steam
    )


# Launch environment.


def mangohud_logging_config(existing: str | None, output_folder: Path) -> str:
    """Return ``MANGOHUD_CONFIG`` with per-frame logging into ``output_folder``.

    Without an existing value, ``read_cfg`` keeps the user's MangoHud.conf in
    effect, because setting the variable alone would make MangoHud skip it.
    An existing value is extended, not replaced. If it lacks ``read_cfg``,
    the user already chose to ignore the config file, and that choice stands.
    """
    folder = str(output_folder)
    bad = sorted(MANGOHUD_VALUE_DELIMITERS & set(folder))
    if bad:
        raise ValueError(
            "Record performance cannot use the log folder "
            f"{folder}: MangoHud cannot read paths containing "
            + " ".join(repr(character) for character in bad)
            + ". Set XDG_STATE_HOME to another directory or turn off Record "
            "performance"
        )
    logging = (
        f"output_folder={folder},autostart_log={AUTOSTART_DELAY},"
        "log_duration=0,log_interval=0"
    )
    base = (existing or "").strip().rstrip(",")
    if not base:
        return f"read_cfg,{logging}"
    return f"{base},{logging}"


def apply_performance_logging(environment: dict[str, str], output_folder: Path) -> None:
    environment[MANGOHUD_CONFIG_VARIABLE] = mangohud_logging_config(
        environment.get(MANGOHUD_CONFIG_VARIABLE), output_folder
    )


# Log parsing.

# Frames kept one by one, for exact statistics. A longer log (about two hours
# at 144 FPS) is folded into a histogram and chart buckets instead, so memory
# stays bounded; its percentiles are then accurate to about 0.1 %
# (exact for frame times that repeat exactly).
EXACT_FRAME_LIMIT = 1_000_000
# Frame rows read from one log; later rows are ignored and the log is marked
# truncated. At about 100 bytes a row this is roughly 2 GB of log.
MAX_LOG_ROWS = 20_000_000
# Characters read per line; a longer line is not a MangoHud row and is skipped.
MAX_LINE_LENGTH = 64 * 1024
# Frame times above this (1000 s) are corrupt values, not frames.
MAX_FRAME_TIME_MS = 1e6
# Chart buckets kept while aggregating a long log.
CHART_BUCKETS = 3000

# Histogram for long logs: bins 0.1 % wide from 1 µs to MAX_FRAME_TIME_MS.
_HISTOGRAM_LOW = 1e-3
_HISTOGRAM_LOG_RATIO = math.log(1.001)
_HISTOGRAM_BINS = (
    math.ceil(math.log(MAX_FRAME_TIME_MS / _HISTOGRAM_LOW) / _HISTOGRAM_LOG_RATIO) + 1
)


class FrameAggregate:
    """Bounded-size statistics of a log too long to keep frame by frame."""

    __slots__ = (
        "counts",
        "sums",
        "frames",
        "total_ms",
        "max_ms",
        "first_ms",
        "first_elapsed",
        "last_elapsed",
        "elapsed_monotonic",
        "buckets",
        "bucket_size",
    )

    def __init__(self) -> None:
        self.counts = array("Q", bytes(8 * _HISTOGRAM_BINS))
        # Summed frame times per bin, so a bin reports the mean of its frames.
        self.sums = array("d", bytes(8 * _HISTOGRAM_BINS))
        self.frames = 0
        self.total_ms = 0.0
        self.max_ms = 0.0
        self.first_ms = 0.0
        self.first_elapsed: float | None = None
        self.last_elapsed: float | None = None
        self.elapsed_monotonic = True
        # [elapsed seconds at frame start, summed seconds at frame start,
        # slowest frame ms] for runs of bucket_size consecutive frames.
        self.buckets: list[list[float]] = []
        self.bucket_size = 1

    def add(self, frame_time: float, elapsed: float | None) -> None:
        if self.frames == 0:
            self.first_ms = frame_time
            self.first_elapsed = elapsed
        if elapsed is None or (
            self.last_elapsed is not None and elapsed < self.last_elapsed
        ):
            self.elapsed_monotonic = False
        self.last_elapsed = elapsed
        if self.frames % self.bucket_size == 0:
            if len(self.buckets) == CHART_BUCKETS:
                self.buckets = _merge_buckets(self.buckets)
                self.bucket_size *= 2
        if self.frames % self.bucket_size == 0:
            start = (elapsed or 0.0) - frame_time / 1000
            self.buckets.append([start, self.total_ms / 1000, frame_time])
        else:
            bucket = self.buckets[-1]
            bucket[2] = max(bucket[2], frame_time)
        self.frames += 1
        self.total_ms += frame_time
        self.max_ms = max(self.max_ms, frame_time)
        index = int(math.log(frame_time / _HISTOGRAM_LOW) / _HISTOGRAM_LOG_RATIO)
        index = min(_HISTOGRAM_BINS - 1, max(0, index))
        self.counts[index] += 1
        self.sums[index] += frame_time

    def kth(self, rank: int) -> float:
        """Approximate ``rank``-th fastest frame time (1-based)."""
        if rank >= self.frames:
            return self.max_ms
        seen = 0
        for index, count in enumerate(self.counts):
            seen += count
            if seen >= rank:
                return self.sums[index] / count
        return self.max_ms

    def count_above(self, threshold: float) -> int:
        """Frames slower than ``threshold``, by the mean of each bin."""
        return sum(
            count
            for count, total in zip(self.counts, self.sums, strict=True)
            if count and total / count > threshold
        )


def _merge_buckets(buckets: list[list[float]]) -> list[list[float]]:
    """Join neighbouring chart buckets, keeping the start and the slowest frame."""
    merged = []
    for index in range(0, len(buckets), 2):
        pair = buckets[index : index + 2]
        merged.append([pair[0][0], pair[0][1], max(item[2] for item in pair)])
    return merged


@dataclass(slots=True)
class FrameLog:
    """Frames read from one MangoHud CSV log.

    ``frame_times`` and ``elapsed`` hold every frame up to
    ``EXACT_FRAME_LIMIT``. Past it they are emptied and ``aggregate`` takes
    over, so a long log never needs memory per frame.
    """

    frame_times: list[float] = field(default_factory=list)  # milliseconds
    elapsed: list[float] = field(default_factory=list)  # seconds since log start
    cpu: str = ""
    gpu: str = ""
    # More than MAX_LOG_ROWS rows: the rest of the log was not read.
    truncated: bool = False
    aggregate: FrameAggregate | None = None

    def add(self, frame_time: float, elapsed: float | None) -> None:
        if self.aggregate is not None:
            self.aggregate.add(frame_time, elapsed)
            return
        self.frame_times.append(frame_time)
        if elapsed is not None:
            self.elapsed.append(elapsed)
        if len(self.frame_times) > EXACT_FRAME_LIMIT:
            aggregate = FrameAggregate()
            with_elapsed = len(self.elapsed) == len(self.frame_times)
            for index, value in enumerate(self.frame_times):
                aggregate.add(value, self.elapsed[index] if with_elapsed else None)
            self.aggregate = aggregate
            self.frame_times = []
            self.elapsed = []


def _number(value: str) -> float | None:
    try:
        number = float(value)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def _bounded_lines(stream: TextIO) -> Iterator[str]:
    """Complete lines of ``stream`` without their newline.

    A line longer than ``MAX_LINE_LENGTH`` is skipped without reading it into
    memory, and a final line without a newline is dropped: MangoHud ends
    every row with one, so the file was cut off.
    """
    while True:
        line = stream.readline(MAX_LINE_LENGTH)
        if not line:
            return
        if line.endswith("\n"):
            yield line[:-1]
            continue
        if len(line) < MAX_LINE_LENGTH:
            return  # end of file without a newline
        while line and not line.endswith("\n"):
            line = stream.readline(MAX_LINE_LENGTH)


def _parse_lines(lines: Iterable[str]) -> FrameLog:
    log = FrameLog()
    system_header: list[str] | None = None
    frame_columns: dict[str, int] | None = None
    rows = 0
    for raw in lines:
        line = raw.strip("\r")
        if not line.strip():
            continue
        fields = [item.strip() for item in line.split(",")]
        if frame_columns is None:
            if system_header is not None:
                system = dict(zip(system_header, fields, strict=False))
                log.cpu = system.get("cpu", "")
                log.gpu = system.get("gpu", "")
                system_header = None
                continue
            first = fields[0].casefold()
            if first == "os":
                system_header = [item.casefold() for item in fields]
            elif first == "fps":
                frame_columns = {
                    name.casefold(): index for index, name in enumerate(fields)
                }
            continue
        if rows >= MAX_LOG_ROWS:
            log.truncated = True
            break
        rows += 1
        if len(fields) < len(frame_columns):
            continue
        frame_time: float | None = None
        if "frametime" in frame_columns:
            frame_time = _number(fields[frame_columns["frametime"]])
        else:
            fps = _number(fields[frame_columns["fps"]])
            frame_time = 1000.0 / fps if fps and fps > 0 else None
        if frame_time is None or not 0 < frame_time <= MAX_FRAME_TIME_MS:
            continue
        elapsed: float | None = None
        if "elapsed" in frame_columns:
            elapsed = _number(fields[frame_columns["elapsed"]])
            if elapsed is None or elapsed < 0:
                continue
            elapsed /= 1e9  # MangoHud logs nanoseconds since logging started
        log.add(frame_time, elapsed)
    if len(log.elapsed) != len(log.frame_times):
        log.elapsed = []
    return log


def parse_mangohud_log(text: str) -> FrameLog:
    """Parse a MangoHud CSV log.

    The log has a system-information header (``os,cpu,gpu,...`` and a value
    row), optionally surrounded by ``log_versioning`` lines, followed by a
    frame header starting with ``fps`` and one row per logged frame.
    Columns are found by name, so older and newer column sets both work.
    Logs without a ``frametime`` column use ``1000 / fps``. The final line is
    dropped when it does not end with a newline (MangoHud ends every row with
    one, so the file was cut off), and rows that do not parse or hold
    impossible values are skipped.
    """
    return _parse_lines(_bounded_lines(io.StringIO(text, newline="\n")))


def read_mangohud_log(path: Path) -> FrameLog:
    """Parse a log file as a stream, without reading it into memory at once."""
    with path.open(encoding="utf-8", errors="replace", newline="\n") as stream:
        return _parse_lines(_bounded_lines(stream))


# Statistics.


def percentile(sorted_values: list[float], percent: float) -> float:
    """Nearest-rank percentile of values sorted in ascending order.

    The result is the smallest value with at least ``percent`` % of the
    values at or below it, so it is always one of the inputs.
    """
    if not sorted_values:
        raise ValueError("percentile of no values")
    return sorted_values[_rank(len(sorted_values), percent) - 1]


def _rank(count: int, percent: float) -> int:
    # The tolerance keeps float error from pushing an exact rank up by one.
    rank = math.ceil(percent * count / 100 - 1e-9)
    return min(count, max(1, rank))


@dataclass(slots=True)
class PerformanceSummary:
    """Frame-time statistics for one session.

    * ``avg_fps``: frames divided by the time they took,
      ``1000 * frames / sum(frame times in ms)``. This is not the mean of
      per-frame FPS values, which overweights fast frames.
    * ``low_1_fps``: ``1000 / p99`` where ``p99`` is the 99th percentile
      frame time (nearest rank). 99 % of frames were at least this fast.
    * ``low_01_fps``: the same with the 99.9th percentile. With fewer than
      1000 frames it equals the slowest frame.
    * ``max_frame_time``: the slowest frame, in milliseconds.
    * ``spikes``: frames slower than ``SPIKE_FACTOR`` (2) times the median
      frame time.
    * ``duration``: seconds covered by the log, from MangoHud's ``elapsed``
      column when present, otherwise the sum of the frame times.
    * ``truncated``: the log was longer than ``MAX_LOG_ROWS`` and only its
      start was read.
    """

    frames: int = 0
    duration: float = 0.0
    avg_fps: float = 0.0
    low_1_fps: float = 0.0
    low_01_fps: float = 0.0
    max_frame_time: float = 0.0
    median_frame_time: float = 0.0
    spikes: int = 0
    cpu: str = ""
    gpu: str = ""
    truncated: bool = False


def _summarize_aggregate(
    aggregate: FrameAggregate, summary: PerformanceSummary
) -> PerformanceSummary:
    count = aggregate.frames
    median = aggregate.kth((count - 1) // 2 + 1)
    if count % 2 == 0:
        median = (median + aggregate.kth(count // 2 + 1)) / 2
    summary.frames = count
    summary.avg_fps = 1000.0 * count / aggregate.total_ms
    summary.low_1_fps = 1000.0 / aggregate.kth(_rank(count, 99))
    summary.low_01_fps = 1000.0 / aggregate.kth(_rank(count, 99.9))
    summary.max_frame_time = aggregate.max_ms
    summary.median_frame_time = median
    summary.spikes = aggregate.count_above(SPIKE_FACTOR * median)
    first, last = aggregate.first_elapsed, aggregate.last_elapsed
    if aggregate.elapsed_monotonic and first is not None and last is not None:
        summary.duration = last - first + aggregate.first_ms / 1000
    else:
        summary.duration = aggregate.total_ms / 1000
    return summary


def summarize_frames(log: FrameLog) -> PerformanceSummary:
    summary = PerformanceSummary(cpu=log.cpu, gpu=log.gpu, truncated=log.truncated)
    if log.aggregate is not None:
        return _summarize_aggregate(log.aggregate, summary)
    times = log.frame_times
    if not times:
        return summary
    ordered = sorted(times)
    total_ms = math.fsum(times)
    median = ordered[(len(ordered) - 1) // 2]
    if len(ordered) % 2 == 0:
        median = (median + ordered[len(ordered) // 2]) / 2
    summary.frames = len(times)
    summary.avg_fps = 1000.0 * len(times) / total_ms
    summary.low_1_fps = 1000.0 / percentile(ordered, 99)
    summary.low_01_fps = 1000.0 / percentile(ordered, 99.9)
    summary.max_frame_time = ordered[-1]
    summary.median_frame_time = median
    summary.spikes = sum(1 for value in times if value > SPIKE_FACTOR * median)
    if log.elapsed and log.elapsed[-1] > log.elapsed[0]:
        # elapsed marks the end of each frame; add the first frame itself.
        summary.duration = log.elapsed[-1] - log.elapsed[0] + times[0] / 1000
    else:
        summary.duration = total_ms / 1000
    return summary


def _monotonic_points(points: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Keep x from going backwards when frame times and elapsed disagree."""
    result = []
    previous = 0.0
    for seconds, value in points:
        previous = max(previous, seconds)
        result.append((previous, value))
    return result


def chart_points(log: FrameLog, max_points: int = 1500) -> list[tuple[float, float]]:
    """(seconds, frame time ms) points for a chart, at most ``max_points``.

    Each point is the slowest frame of a run of consecutive frames, so
    downsampling never hides a spike. A point's time is when its first frame
    started, from MangoHud's ``elapsed`` column when it never goes backwards
    (so pauses in logging show as gaps), otherwise from the summed frame
    times.
    """
    max_points = max(1, max_points)
    aggregate = log.aggregate
    if aggregate is not None:
        buckets = aggregate.buckets
        while len(buckets) > max_points:
            buckets = _merge_buckets(buckets)
        if not buckets:
            return []
        if aggregate.elapsed_monotonic:
            origin = buckets[0][0]
            points = [(start - origin, slowest) for start, _, slowest in buckets]
        else:
            points = [(summed, slowest) for _, summed, slowest in buckets]
        return _monotonic_points(points)
    times = log.frame_times
    if not times:
        return []
    elapsed = log.elapsed
    use_elapsed = len(elapsed) == len(times) and all(
        later >= earlier for earlier, later in zip(elapsed, elapsed[1:])
    )
    origin = elapsed[0] - times[0] / 1000 if use_elapsed else 0.0
    bucket = max(1, math.ceil(len(times) / max_points))
    points: list[tuple[float, float]] = []
    clock = 0.0
    for start in range(0, len(times), bucket):
        chunk = times[start : start + bucket]
        if use_elapsed:
            seconds = elapsed[start] - times[start] / 1000 - origin
        else:
            seconds = clock / 1000
        points.append((seconds, max(chunk)))
        clock += math.fsum(chunk)
    return _monotonic_points(points) if use_elapsed else points


# Session folders.


def create_session_directory(root: Path | None = None) -> Path:
    directory = (root or performance_root()) / uuid.uuid4().hex
    directory.mkdir(mode=0o700, parents=True)
    return directory


def write_session_metadata(
    directory: Path,
    *,
    session_id: str,
    game_key: str,
    profile_name: str,
    started_at: float,
) -> None:
    metadata = {
        "session_id": session_id,
        "game_key": game_key,
        "profile": profile_name,
        "started_at": started_at,
    }
    temporary = directory / f".{METADATA_NAME}.tmp"
    temporary.write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, directory / METADATA_NAME)


def _read_metadata(directory: Path) -> dict[str, Any] | None:
    try:
        value = json.loads((directory / METADATA_NAME).read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    return value if isinstance(value, dict) else None


def find_session_directory(session_id: str, root: Path | None = None) -> Path | None:
    base = root or performance_root()
    try:
        candidates = [path for path in base.iterdir() if path.is_dir()]
    except OSError:
        return None
    for directory in candidates:
        metadata = _read_metadata(directory)
        if metadata and metadata.get("session_id") == session_id:
            return directory
    return None


def session_logs(directory: Path) -> list[Path]:
    """Frame logs in a session folder; MangoHud's own summaries are skipped."""
    try:
        return sorted(
            path
            for path in directory.glob("*.csv")
            if path.is_file() and not path.name.endswith("_summary.csv")
        )
    except OSError:
        return []


def main_session_log(directory: Path) -> Path | None:
    """The log covering the game itself: the largest one in the folder.

    A session can leave several logs: a launcher that renders through DXVK
    gets its own, and toggling logging with MangoHud's hotkey starts a new
    file. The game's log is normally the longest, while the newest can be a
    launcher that stays open after the game exits.
    """
    logs = []
    for path in session_logs(directory):
        try:
            logs.append((path.stat().st_size, path.stat().st_mtime, path))
        except OSError:
            continue
    return max(logs)[2] if logs else None


def summarize_session(session_id: str, root: Path | None = None) -> dict | None:
    """Summarize a finished session's log; None if it did not record one.

    Runs file reads, so call it off the GUI thread. The returned entry is
    what ``add_history_entry`` stores; a session that wrote no log yields an
    entry with zero frames, so the UI can say so.
    """
    base = root or performance_root()
    directory = find_session_directory(session_id, base)
    if directory is None:
        return None
    metadata = _read_metadata(directory) or {}
    log_path = main_session_log(directory)
    summary = PerformanceSummary()
    if log_path is not None:
        try:
            summary = summarize_frames(read_mangohud_log(log_path))
        except OSError:
            log_path = None
    try:
        merged = {**metadata, "summarized": True}
        temporary = directory / f".{METADATA_NAME}.tmp"
        temporary.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, directory / METADATA_NAME)
    except OSError:
        pass
    started_at = metadata.get("started_at", 0.0)
    return history_entry(
        summary,
        session_id=session_id,
        profile=str(metadata.get("profile", "")),
        started_at=float(started_at) if _non_negative(started_at) else 0.0,
        log=(
            PurePosixPath(directory.name, log_path.name).as_posix() if log_path else ""
        ),
    )


def _directory_size(directory: Path) -> int:
    total = 0
    try:
        paths = list(directory.iterdir())
    except OSError:
        return 0
    for path in paths:
        try:
            if path.is_file():
                total += path.stat().st_size
        except OSError:
            continue
    return total


def cleanup_raw_logs(
    root: Path | None = None,
    now: float | None = None,
    max_age_days: float = RAW_LOG_MAX_AGE_DAYS,
    max_bytes: int = RAW_LOG_MAX_BYTES,
) -> list[Path]:
    """Delete old session folders and return the removed ones.

    Folders older than ``max_age_days`` go first, then folders of launches
    that never started, then the oldest summarized folders until the rest
    fit in ``max_bytes``. Folders of sessions that may still run are only
    removed by age.
    """
    base = root or performance_root()
    now = time.time() if now is None else now
    try:
        directories = [path for path in base.iterdir() if path.is_dir()]
    except OSError:
        return []
    removed: list[Path] = []
    kept: list[tuple[float, int, Path]] = []
    for directory in directories:
        try:
            modified = directory.stat().st_mtime
        except OSError:
            continue
        metadata = _read_metadata(directory)
        age = now - modified
        if age > max_age_days * 86400 or (
            metadata is None and age > ORPHAN_DIRECTORY_MAX_AGE
        ):
            shutil.rmtree(directory, ignore_errors=True)
            removed.append(directory)
        elif metadata and metadata.get("summarized"):
            kept.append((modified, _directory_size(directory), directory))
        else:
            # Running or unsummarized sessions still count toward the budget.
            max_bytes -= _directory_size(directory)
    total = sum(size for _, size, _ in kept)
    for _, size, directory in sorted(kept):
        if total <= max_bytes:
            break
        shutil.rmtree(directory, ignore_errors=True)
        removed.append(directory)
        total -= size
    return removed


def resolve_log(entry: dict, root: Path | None = None) -> Path | None:
    """Path of an entry's raw log while it still exists."""
    relative = entry.get("log", "")
    if not isinstance(relative, str) or not _safe_relative(relative):
        return None
    path = (root or performance_root()) / relative
    return path if path.is_file() else None


# History stored in the configuration.

ENTRY_NUMBERS = (
    "started_at",
    "duration",
    "avg_fps",
    "low_1_fps",
    "low_01_fps",
    "max_frame_time",
)
ENTRY_INTEGERS = ("frames", "spikes")
ENTRY_STRINGS = ("session_id", "profile", "cpu", "gpu", "log")


def history_entry(
    summary: PerformanceSummary,
    *,
    session_id: str,
    profile: str,
    started_at: float,
    log: str = "",
) -> dict[str, Any]:
    return {
        "session_id": session_id,
        "profile": profile,
        "started_at": round(started_at, 3),
        "duration": round(summary.duration, 2),
        "frames": summary.frames,
        "avg_fps": round(summary.avg_fps, 2),
        "low_1_fps": round(summary.low_1_fps, 2),
        "low_01_fps": round(summary.low_01_fps, 2),
        "max_frame_time": round(summary.max_frame_time, 2),
        "spikes": summary.spikes,
        "cpu": summary.cpu,
        "gpu": summary.gpu,
        "log": log,
    }


def _non_negative(value: Any) -> bool:
    return (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value >= 0
    )


def _safe_relative(value: str) -> bool:
    if not value:
        return True
    path = PurePosixPath(value)
    return not path.is_absolute() and ".." not in path.parts and "\\" not in value


def valid_history_entry(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    if not all(_non_negative(entry.get(key)) for key in ENTRY_NUMBERS):
        return False
    if not all(
        isinstance(entry.get(key), int)
        and not isinstance(entry.get(key), bool)
        and entry[key] >= 0
        for key in ENTRY_INTEGERS
    ):
        return False
    if not all(isinstance(entry.get(key), str) for key in ENTRY_STRINGS):
        return False
    return bool(entry["session_id"]) and _safe_relative(entry["log"])


def valid_history(value: Any) -> bool:
    """Validator rule for a game's ``performance_sessions`` list."""
    return (
        isinstance(value, list)
        and len(value) <= HISTORY_LIMIT
        and all(valid_history_entry(entry) for entry in value)
    )


def add_history_entry(game_data: dict[str, Any], entry: dict[str, Any]) -> None:
    """Store a summary, replacing one for the same session, oldest dropped."""
    current = game_data.get("performance_sessions")
    entries = [
        item
        for item in (current if isinstance(current, list) else [])
        if valid_history_entry(item) and item["session_id"] != entry["session_id"]
    ]
    entries.append(entry)
    entries.sort(key=lambda item: item["started_at"])
    game_data["performance_sessions"] = entries[-HISTORY_LIMIT:]


def performance_history(game_data: dict[str, Any]) -> list[dict[str, Any]]:
    """Stored summaries, newest first."""
    current = game_data.get("performance_sessions")
    if not isinstance(current, list):
        return []
    entries = [item for item in current if valid_history_entry(item)]
    return sorted(entries, key=lambda item: item["started_at"], reverse=True)


# Formatting.


def format_length(seconds: float) -> str:
    seconds = max(0, int(round(seconds)))
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours} h {minutes} min"
    if minutes:
        return f"{minutes} min {seconds} s"
    return f"{seconds} s"


def format_fps(value: float) -> str:
    return f"{value:.0f}" if value >= 10 else f"{value:.1f}"


def format_last_session(entry: dict[str, Any]) -> str:
    if not entry.get("frames"):
        return (
            "Last session: MangoHud wrote no frame-time log (the game may have "
            "been stopped instead of closed)"
        )
    spikes = int(entry["spikes"])
    return (
        f"Last session: {format_fps(entry['avg_fps'])} FPS average · "
        f"1% low {format_fps(entry['low_1_fps'])} · "
        f"0.1% low {format_fps(entry['low_01_fps'])} · "
        f"{spikes} spike{'s' if spikes != 1 else ''} · "
        f"{format_length(entry['duration'])}"
    )
