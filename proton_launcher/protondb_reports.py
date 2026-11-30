# SPDX-License-Identifier: GPL-3.0-only
"""ProtonDB player reports: what Proton build and launch options worked.

ProtonDB documents no report API. The protondb.com web app loads a game's
reports from ``/data/reports/<device>/app/<key>.json``, where ``<key>`` is a
32-bit string hash of the app ID, the page number and the site-wide report
count and timestamp from ``/data/counts.json``. ``report_list_key`` mirrors
the web app's code (``main.*.js``, functions ``D``, ``R`` and ``I`` in the
module that also builds ``/reports/summaries`` URLs). The scheme is
undocumented and can change with any site release, so every failure here
degrades to the documented summary endpoint and a link to the game page.

Only the public Steam app ID is sent to ProtonDB.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from decimal import Decimal
from pathlib import Path
from typing import Any

from .launch_options import (
    ParsedLaunchOptions,
    apply_launch_options,
    parse_launch_options,
)
from .models import GameEntry, LaunchProfile, ProtonInstallation
from .protondb import MAX_APP_ID, summary_url

DATA_URL = "https://www.protondb.com/data"
COUNTS_URL = f"{DATA_URL}/counts.json"
REPORTS_URL = DATA_URL + "/reports/all-devices/app/{key}.json"
# Page 1 holds the 40 newest reports (about 80 KB); "all" can be megabytes.
REPORTS_PAGE = 1
USER_AGENT = "Proton Launcher/1.0"
FETCH_TIMEOUT_SECONDS = 15
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
NOTES_LIMIT = 4000

CACHE_VERSION = 1
CACHE_MAX_AGE_SECONDS = 24 * 60 * 60
CACHE_RETENTION_SECONDS = 30 * 24 * 60 * 60
CACHE_ENTRY_LIMIT = 32

# ProtonDB's "launch flags" checkboxes and the variables they stand for, from
# the report form in the web app.
LAUNCH_FLAG_VARIABLES = {
    "disableD3d10": "PROTON_NO_D3D10",
    "disableD3d11": "PROTON_NO_D3D11",
    "disableEsync": "PROTON_NO_ESYNC",
    "disableFsync": "PROTON_NO_FSYNC",
    "enableNvapi": "PROTON_ENABLE_NVAPI",
    "fullscreenIntegerScaling": "WINE_FULLSCREEN_INTEGER_SCALING",
    "heapDelayFree": "PROTON_HEAP_DELAY_FREE",
    "hideNvidia": "PROTON_HIDE_NVIDIA_GPU",
    "largeAddressAware": "PROTON_FORCE_LARGE_ADDRESS_AWARE",
    "noWriteWatch": "PROTON_NO_WRITE_WATCH",
    "noXim": "PROTON_NO_XIM",
    "oldGlString": "PROTON_OLD_GL_STRING",
    "useSeccomp": "PROTON_USE_SECCOMP",
    "useWineD3d11": "PROTON_USE_WINED3D",
    "useWineD9vk": "PROTON_USE_D9VK",
}
CUSTOMIZATION_LABELS = {
    "configChange": "game configuration file edits",
    "lutris": "Lutris",
    "mediaFoundation": "a Media Foundation fix",
    "native2Proton": "a native-to-Proton switch",
    "notListed": "other tweaks",
    "protonfixes": "protonfixes",
    "winetricks": "Winetricks",
}
DEVICE_LABELS = {"pc": "PC", "steamDeck": "Steam Deck", "chromeOs": "ChromeOS"}


class FetchError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class ReportFormatError(ValueError):
    """ProtonDB answered with data this module does not understand."""


class ReportsNotFound(Exception):
    """The report list URL does not exist for this game."""


Fetcher = Callable[[str], bytes]


@dataclass(frozen=True, slots=True)
class DataCounts:
    reports: int
    timestamp: int


def _js_number(value: int | float) -> str:
    """Format a number like JavaScript's String(number) for finite integers."""
    if isinstance(value, float):
        if value != value:
            return "NaN"
        if value.is_integer() and abs(value) < 1e21:
            # Shortest round-trip digits, then zeros, as JavaScript prints.
            return format(Decimal(repr(value)).normalize(), "f")
        return repr(value)
    return str(value)


def _key_part(first: int | str, second: int, modulus: int) -> str:
    # JavaScript: `${second}p${first * (second % modulus)}`. A page of "all"
    # makes the product NaN.
    if isinstance(first, str):
        product: int | float = float("nan")
    else:
        # Doubles, as in JavaScript, so huge app IDs format the same way.
        product = float(first) * float(second % modulus) if modulus else float("nan")
    return f"{second}p{_js_number(product)}"


def _string_hash(text: str) -> int:
    """Math.abs of the Java-style 32-bit string hash used by the web app."""
    value = 0
    for character in text + "m":
        value = (value * 31 + ord(character)) & 0xFFFFFFFF
    if value >= 0x80000000:
        value -= 0x100000000
    return abs(value)


def report_list_key(app_id: int, counts: DataCounts, page: int | str = 1) -> int:
    """The hashed file name of a report page, as protondb.com computes it."""
    first = _key_part(app_id, counts.reports, counts.timestamp)
    # The second part is R(page, appId, timestamp) in the web app.
    if isinstance(page, str):
        second = f"{app_id}pNaN"
    else:
        second = _key_part(page, app_id, counts.timestamp)
    return _string_hash(f"p{first}*vRT{second}undefined")


def reports_url(app_id: int, counts: DataCounts, page: int | str = REPORTS_PAGE) -> str:
    return REPORTS_URL.format(key=report_list_key(app_id, counts, page))


def _json(data: bytes) -> Any:
    try:
        return json.loads(data)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ReportFormatError(f"ProtonDB returned invalid JSON: {exc}") from exc


def _integer(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def parse_counts(data: bytes) -> DataCounts:
    payload = _json(data)
    if not isinstance(payload, dict):
        raise ReportFormatError("ProtonDB counts are not an object")
    reports = _integer(payload.get("reports"))
    timestamp = _integer(payload.get("timestamp"))
    if not reports or not timestamp or reports < 0 or timestamp <= 0:
        raise ReportFormatError("ProtonDB counts lack a report count or timestamp")
    return DataCounts(reports, timestamp)


def _tier(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        return ""
    return value.strip().replace("-", " ").title()


@dataclass(frozen=True, slots=True)
class Summary:
    tier: str = ""
    best_reported_tier: str = ""
    trending_tier: str = ""
    confidence: str = ""
    score: float | None = None
    total: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier": self.tier,
            "best_reported_tier": self.best_reported_tier,
            "trending_tier": self.trending_tier,
            "confidence": self.confidence,
            "score": self.score,
            "total": self.total,
        }

    @classmethod
    def from_dict(cls, value: Any) -> Summary | None:
        if not isinstance(value, dict):
            return None
        score = value.get("score")
        total = _integer(value.get("total"))
        return cls(
            str(value.get("tier") or ""),
            str(value.get("best_reported_tier") or ""),
            str(value.get("trending_tier") or ""),
            str(value.get("confidence") or ""),
            (
                float(score)
                if isinstance(score, int | float) and not isinstance(score, bool)
                else None
            ),
            total if total and total > 0 else 0,
        )


def parse_summary(data: bytes) -> Summary | None:
    """Parse /api/v1/reports/summaries/<id>.json, keeping every useful field."""
    try:
        payload = _json(data)
    except ReportFormatError:
        return None
    if not isinstance(payload, dict):
        return None
    score = payload.get("score")
    total = _integer(payload.get("total"))
    summary = Summary(
        _tier(payload.get("tier")),
        _tier(payload.get("bestReportedTier")),
        _tier(payload.get("trendingTier")),
        _tier(payload.get("confidence")),
        (
            float(score)
            if isinstance(score, int | float) and not isinstance(score, bool)
            else None
        ),
        total if total and total > 0 else 0,
    )
    return summary if summary.tier or summary.total else None


@dataclass(frozen=True, slots=True)
class Report:
    id: str
    timestamp: int
    # True: the reporter could play; False: it did not work; None: unknown.
    works: bool | None
    proton: str
    launch_options: str = ""
    launch_flags: tuple[str, ...] = ()
    customizations: tuple[str, ...] = ()
    notes: str = ""
    device: str = ""
    gpu: str = ""
    os: str = ""

    @property
    def has_settings(self) -> bool:
        return bool(self.launch_options.strip() or self.launch_flags)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "timestamp": self.timestamp,
            "works": self.works,
            "proton": self.proton,
            "launch_options": self.launch_options,
            "launch_flags": list(self.launch_flags),
            "customizations": list(self.customizations),
            "notes": self.notes,
            "device": self.device,
            "gpu": self.gpu,
            "os": self.os,
        }

    @classmethod
    def from_dict(cls, value: Any) -> Report | None:
        if not isinstance(value, dict):
            return None
        timestamp = _integer(value.get("timestamp"))
        works = value.get("works")
        if timestamp is None or not (works is None or isinstance(works, bool)):
            return None

        def strings(key: str) -> tuple[str, ...]:
            items = value.get(key)
            if not isinstance(items, list):
                return ()
            return tuple(str(item) for item in items if isinstance(item, str))

        return cls(
            str(value.get("id") or ""),
            timestamp,
            works,
            str(value.get("proton") or ""),
            str(value.get("launch_options") or ""),
            strings("launch_flags"),
            strings("customizations"),
            str(value.get("notes") or ""),
            str(value.get("device") or ""),
            str(value.get("gpu") or ""),
            str(value.get("os") or ""),
        )


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def reported_proton(responses: dict[str, Any]) -> str:
    """The Proton build a report names, e.g. "GE-Proton9-20" or "Proton 9.0-4"."""
    variant = _text(responses.get("variant"))
    version = _text(responses.get("protonVersion"))
    custom = _text(responses.get("customProtonVersion"))
    if custom:
        return custom
    if variant == "experimental" or version.casefold() == "experimental":
        return "Proton Experimental"
    if variant == "ge":
        return "GE-Proton"
    if variant == "tkg":
        return "Proton-tkg"
    if variant == "notListed":
        return "Unlisted Proton build"
    if re.match(r"^\d", version):
        return f"Proton {version}"
    return version


def _works(responses: dict[str, Any]) -> bool | None:
    verdict = _text(responses.get("verdict")).casefold()
    if verdict in {"yes", "no"}:
        return verdict == "yes"
    medal = _text(responses.get("medalRating")).casefold()
    if medal:
        return medal != "borked"
    return None


def _notes(responses: dict[str, Any]) -> str:
    parts = [_text(responses.get("concludingNotes"))]
    notes = responses.get("notes")
    if isinstance(notes, dict):
        parts.extend(_text(value) for value in notes.values())
    elif isinstance(notes, str):
        parts.append(notes.strip())
    text = "\n\n".join(part for part in parts if part)
    return text[:NOTES_LIMIT]


def _report(value: Any) -> Report | None:
    if not isinstance(value, dict):
        return None
    responses = value.get("responses")
    timestamp = _integer(value.get("timestamp"))
    if not isinstance(responses, dict) or timestamp is None:
        return None
    flags_value = responses.get("launchFlagsUsed")
    flags = (
        tuple(
            LAUNCH_FLAG_VARIABLES[name]
            for name, used in flags_value.items()
            if used is True and name in LAUNCH_FLAG_VARIABLES
        )
        if isinstance(flags_value, dict)
        else ()
    )
    used = responses.get("customizationsUsed")
    customizations = (
        tuple(
            CUSTOMIZATION_LABELS.get(name, name)
            for name, enabled in used.items()
            if enabled is True
        )
        if isinstance(used, dict)
        else ()
    )
    device = value.get("device") if isinstance(value.get("device"), dict) else {}
    inferred = device.get("inferred") if isinstance(device, dict) else None
    steam = inferred.get("steam") if isinstance(inferred, dict) else None
    steam = steam if isinstance(steam, dict) else {}
    hardware = _text(device.get("hardwareType")) if isinstance(device, dict) else ""
    return Report(
        id=_text(value.get("id")),
        timestamp=timestamp,
        works=_works(responses),
        proton=reported_proton(responses),
        launch_options=_text(responses.get("launchOptions")),
        launch_flags=flags,
        customizations=customizations,
        notes=_notes(responses),
        device=DEVICE_LABELS.get(hardware, hardware),
        gpu=_text(steam.get("gpu")),
        os=_text(steam.get("os")),
    )


@dataclass(frozen=True, slots=True)
class ReportPage:
    total: int
    reports: tuple[Report, ...]


def parse_reports(data: bytes) -> ReportPage:
    """Parse a report page from /data/reports/…/app/<key>.json."""
    payload = _json(data)
    if not isinstance(payload, dict) or not isinstance(payload.get("reports"), list):
        raise ReportFormatError("ProtonDB report data has no report list")
    reports = tuple(
        report for item in payload["reports"] if (report := _report(item)) is not None
    )
    if payload["reports"] and not reports:
        raise ReportFormatError("ProtonDB reports are in an unknown format")
    total = _integer(payload.get("total"))
    reports = tuple(sorted(reports, key=lambda item: item.timestamp, reverse=True))
    return ReportPage(max(total or 0, len(reports)), reports)


@dataclass(frozen=True, slots=True)
class ProtonDBHints:
    app_id: int
    summary: Summary | None
    reports: tuple[Report, ...] = ()
    total_reports: int = 0
    fetched_at: float = 0.0
    # Why reports are missing or old; empty when the list is current.
    reports_error: str = ""
    from_cache: bool = False

    @property
    def reports_loaded(self) -> bool:
        return not self.reports_error or bool(self.reports)


class ReportCache:
    """Recent report pages, so reopening the dialog does not refetch them."""

    def __init__(self, path: Path | None = None):
        cache_home = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
        self.path = path or cache_home / "proton-launcher" / "protondb-reports.json"
        self.entries: dict[int, ProtonDBHints] = {}
        self._load()

    def _load(self) -> None:
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
        except OSError, UnicodeDecodeError, json.JSONDecodeError:
            return
        if not isinstance(value, dict) or value.get("version") != CACHE_VERSION:
            return
        entries = value.get("entries")
        if not isinstance(entries, dict):
            return
        now = time.time()
        for raw_app_id, raw in entries.items():
            try:
                app_id = int(raw_app_id)
            except TypeError, ValueError:
                continue
            if not isinstance(raw, dict) or not 0 < app_id <= MAX_APP_ID:
                continue
            fetched_at = raw.get("fetched_at")
            if (
                not isinstance(fetched_at, int | float)
                or isinstance(fetched_at, bool)
                or fetched_at <= 0
                or now - fetched_at > CACHE_RETENTION_SECONDS
            ):
                continue
            raw_reports = raw.get("reports")
            reports = tuple(
                report
                for item in (raw_reports if isinstance(raw_reports, list) else [])
                if (report := Report.from_dict(item)) is not None
            )
            total = _integer(raw.get("total_reports")) or 0
            self.entries[app_id] = ProtonDBHints(
                app_id,
                Summary.from_dict(raw.get("summary")),
                reports,
                max(total, len(reports)),
                float(fetched_at),
            )

    def lookup(
        self, app_id: int, now: float | None = None
    ) -> tuple[ProtonDBHints | None, bool]:
        entry = self.entries.get(app_id)
        if entry is None:
            return None, False
        current_time = time.time() if now is None else now
        return entry, current_time - entry.fetched_at <= CACHE_MAX_AGE_SECONDS

    def put(self, hints: ProtonDBHints) -> None:
        self.entries[hints.app_id] = replace(hints, reports_error="", from_cache=False)
        newest = sorted(
            self.entries.values(), key=lambda item: item.fetched_at, reverse=True
        )
        self.entries = {item.app_id: item for item in newest[:CACHE_ENTRY_LIMIT]}
        try:
            self._save()
        except OSError:
            pass

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        value = {
            "version": CACHE_VERSION,
            "entries": {
                str(app_id): {
                    "fetched_at": entry.fetched_at,
                    "summary": entry.summary.to_dict() if entry.summary else None,
                    "total_reports": entry.total_reports,
                    "reports": [report.to_dict() for report in entry.reports],
                }
                for app_id, entry in sorted(self.entries.items())
            },
        }
        fd, temporary = tempfile.mkstemp(
            prefix=f".{self.path.name}-", dir=self.path.parent
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(value, handle, indent=1, sort_keys=True)
                handle.write("\n")
            os.replace(temporary, self.path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)


def http_get(url: str, timeout: float = FETCH_TIMEOUT_SECONDS) -> bytes:
    request = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"}
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise FetchError(f"ProtonDB answered HTTP {exc.code}", exc.code) from exc
    except urllib.error.URLError as exc:
        raise FetchError(f"ProtonDB could not be reached: {exc.reason}") from exc
    except (OSError, TimeoutError) as exc:
        raise FetchError(f"ProtonDB could not be reached: {exc}") from exc
    except http.client.HTTPException as exc:
        # IncompleteRead and friends: the body was cut off or malformed.
        raise FetchError(f"ProtonDB sent an incomplete response: {exc!r}") from exc
    if len(data) > MAX_RESPONSE_BYTES:
        raise FetchError("ProtonDB sent an unexpectedly large response")
    return data


def fetch_report_page(app_id: int, fetch: Fetcher = http_get) -> ReportPage:
    counts = parse_counts(fetch(COUNTS_URL))
    try:
        return parse_reports(fetch(reports_url(app_id, counts)))
    except FetchError as exc:
        if exc.status != 404:
            raise
    # The counts change when ProtonDB publishes new data; a page requested
    # with the old counts then no longer exists. Retry once with new ones.
    latest = parse_counts(fetch(COUNTS_URL))
    if latest == counts:
        raise ReportsNotFound
    try:
        return parse_reports(fetch(reports_url(app_id, latest)))
    except FetchError as exc:
        if exc.status == 404:
            raise ReportsNotFound from exc
        raise


def load_hints(
    app_id: int,
    fetch: Fetcher = http_get,
    cache: ReportCache | None = None,
    now: float | None = None,
    refresh: bool = False,
) -> ProtonDBHints:
    """Summary and newest reports for a game, from the cache when fresh.

    Never raises for network or format problems: the result then carries the
    summary alone (when that loaded) and ``reports_error`` says why.
    """
    current_time = time.time() if now is None else now
    cache = cache if cache is not None else ReportCache()
    cached, fresh = cache.lookup(app_id, current_time)
    if cached and fresh and not refresh:
        return replace(cached, from_cache=True)
    summary: Summary | None = None
    try:
        summary = parse_summary(fetch(summary_url(app_id)))
    except FetchError:
        pass
    try:
        page = fetch_report_page(app_id, fetch)
    except ReportsNotFound:
        if summary and summary.total:
            error = (
                "ProtonDB did not return this game's report list. The site may "
                "have changed how it loads reports."
            )
        else:
            hints = ProtonDBHints(app_id, summary, (), 0, current_time)
            cache.put(hints)
            return hints
    except (FetchError, ReportFormatError) as exc:
        error = f"Reports could not be loaded: {exc}"
    else:
        hints = ProtonDBHints(app_id, summary, page.reports, page.total, current_time)
        cache.put(hints)
        return hints
    if cached:
        date = time.strftime("%Y-%m-%d", time.localtime(cached.fetched_at))
        return replace(
            cached,
            summary=summary or cached.summary,
            reports_error=f"{error} Showing reports saved on {date}.",
            from_cache=True,
        )
    return ProtonDBHints(app_id, summary, (), 0, current_time, error)


# --- Matching reported Proton versions to installed builds ---------------


def _normalized(value: str) -> str:
    value = value.strip().casefold()
    value = re.sub(r"[\s_]+", "-", value)
    value = re.sub(r"-x86[-_]?64$", "", value)
    value = re.sub(r"[()]", "", value)
    return re.sub(r"-{2,}", "-", value).strip("-")


def _family(value: str) -> tuple[str, str] | None:
    """(family, series) of a normalized build name, e.g. ("ge", "9")."""
    match = re.search(r"ge-proton(\d+)", value)
    if match:
        return "ge", match.group(1)
    if value.startswith("ge-proton") or value in {"proton-ge", "ge"}:
        return "ge", ""
    if "experimental" in value:
        return "experimental", ""
    if "cachyos" in value:
        match = re.search(r"(\d+\.\d+)", value)
        return "cachyos", match.group(1) if match else ""
    match = re.match(r"^dw-?proton-?(\d+\.\d+)?", value)
    if match:
        return "dw", match.group(1) or ""
    if "tkg" in value:
        return "tkg", ""
    match = re.match(r"^proton-(\d+\.\d+)", value)
    if match:
        return "valve", match.group(1)
    return None


def installation_names(installation: ProtonInstallation) -> list[str]:
    """Names a build is known by; reads its small ``version`` file."""
    names: list[str] = []
    try:
        with (installation.root / "version").open(
            encoding="utf-8", errors="replace"
        ) as handle:
            line = handle.readline(256).strip()
        if line:
            names.append(line.split()[-1])
    except OSError:
        pass
    names.extend(
        name
        for name in (
            installation.steam_tool_id,
            installation.display_name,
            installation.root.name,
        )
        if name
    )
    return names


def _natural_key(value: str) -> list[Any]:
    return [
        (0, int(part)) if part.isdigit() else (1, part)
        for part in re.split(r"(\d+)", value)
    ]


@dataclass(frozen=True, slots=True)
class ProtonMatch:
    installation: ProtonInstallation
    # False when only the same series is installed (another GE-Proton9 build).
    exact: bool


def match_proton(
    reported: str,
    installations: Sequence[ProtonInstallation],
    names: dict[Path, list[str]] | None = None,
) -> ProtonMatch | None:
    """Find an installed build for a reported Proton version string."""
    wanted = _normalized(reported)
    if not wanted:
        return None
    if names is None:
        names = {item.launcher: installation_names(item) for item in installations}
    normalized = {
        item.launcher: [_normalized(name) for name in names.get(item.launcher, [])]
        for item in installations
    }
    for item in installations:
        if wanted in normalized[item.launcher]:
            return ProtonMatch(item, True)
    family = _family(wanted)
    if family is None:
        return None
    candidates: list[tuple[list[Any], ProtonInstallation]] = []
    for item in installations:
        for name in normalized[item.launcher]:
            found = _family(name)
            if (
                found
                and found[0] == family[0]
                and (not family[1] or found[1] == family[1])
            ):
                candidates.append((_natural_key(name), item))
                break
    if not candidates:
        return None
    best = max(candidates, key=lambda candidate: candidate[0])[1]
    return ProtonMatch(best, family[0] == "experimental")


# --- Profiles from reports -----------------------------------------------


def report_launch_text(report: Report) -> str:
    """Launch options plus the report's launch-flag checkboxes as variables."""
    extra = [
        f"{variable}=1"
        for variable in report.launch_flags
        if variable not in report.launch_options
    ]
    return " ".join([*extra, report.launch_options]).strip()


def report_date(report: Report) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(report.timestamp))


def suggested_profile_name(report: Report) -> str:
    return f"ProtonDB {report_date(report)} ({report.proton or 'Proton'})"


def unique_profile_name(name: str, existing: Sequence[str]) -> str:
    taken = {item.casefold() for item in existing}
    if name.casefold() not in taken:
        return name
    number = 2
    while f"{name} ({number})".casefold() in taken:
        number += 1
    return f"{name} ({number})"


def report_base_profile(
    game: GameEntry, name: str, current: LaunchProfile | None = None
) -> LaunchProfile:
    """A new profile for ``game`` that runs what the current profile runs."""
    profile = LaunchProfile(
        str(uuid.uuid4()),
        name,
        game.key,
        executable=game.shortcut_exe or game.default_executable,
        working_directory=game.shortcut_start_dir,
        overlay_app_id="480" if game.source.value == "shortcut" else str(game.app_id),
    )
    if current is None or current.game_key != game.key:
        return profile
    return replace(
        profile,
        mode=current.mode,
        executable=current.executable,
        command=current.command,
        arguments=current.arguments,
        working_directory=current.working_directory,
        overlay_app_id=current.overlay_app_id,
    )


@dataclass(slots=True)
class ReportProfile:
    profile: LaunchProfile
    applied: list[str] = field(default_factory=list)
    not_applied: list[str] = field(default_factory=list)
    parsed: ParsedLaunchOptions | None = None

    def summary_text(self) -> str:
        lines = ["Applied:"]
        lines.extend(f"  • {item}" for item in self.applied or ["nothing"])
        if self.not_applied:
            lines.append("")
            lines.append("Not applied:")
            lines.extend(f"  • {item}" for item in self.not_applied)
        return "\n".join(lines)


def profile_from_report(
    base: LaunchProfile,
    report: Report,
    installations: Sequence[ProtonInstallation],
    names: dict[Path, list[str]] | None = None,
) -> ReportProfile:
    """Apply a report's Proton build and launch options to ``base``."""
    parsed = parse_launch_options(report_launch_text(report))
    profile = apply_launch_options(base, parsed)
    applied = list(parsed.applied)
    not_applied = list(parsed.not_applied)
    match = match_proton(report.proton, installations, names)
    if match:
        note = "" if match.exact else " (closest installed build)"
        profile = replace(
            profile,
            proton_path=str(match.installation.launcher),
            use_default_proton=False,
            use_native_runtime=False,
        )
        applied.insert(
            0, f"Proton {report.proton} → {match.installation.display_name}{note}"
        )
    else:
        profile = replace(
            profile, proton_path="", use_default_proton=True, use_native_runtime=False
        )
        if report.proton:
            not_applied.insert(
                0,
                f"{report.proton} is not installed; the profile uses "
                "the launcher default (install builds from Tools → Proton builds…)",
            )
    not_applied.extend(
        f"The reporter also used {item}" for item in report.customizations
    )
    return ReportProfile(profile, applied, not_applied, parsed)
