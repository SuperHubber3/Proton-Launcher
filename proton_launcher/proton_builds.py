# SPDX-License-Identifier: GPL-3.0-only
"""Download, install, update, and remove community Proton builds.

This module has no Qt dependency. Network access goes through an injectable
``opener`` so tests never touch the network.
"""

from __future__ import annotations

import gzip
import hashlib
import http.client
import json
import lzma
import os
import posixpath
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import zlib
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any, Protocol

import vdf

from .steam import discover_steam_roots

API_URL = "https://api.github.com/repos/{owner}/{repo}/releases?per_page={per_page}"
USER_AGENT = "proton-launcher"
API_TIMEOUT_SECONDS = 20.0
DOWNLOAD_TIMEOUT_SECONDS = 60.0
CACHE_VERSION = 1
CACHE_MAX_AGE_SECONDS = 15 * 60
CHUNK_SIZE = 1024 * 1024
CHECKSUM_LIMIT = 64 * 1024
# A release list of 20 releases is a few hundred KiB.
MAX_FEED_BYTES = 16 * 1024 * 1024
# Budgets for one extracted build. Current builds have about 10,000 entries
# and expand to well under 2 GiB, so these only stop runaway archives.
MAX_ARCHIVE_MEMBERS = 500_000
MAX_EXTRACTED_BYTES = 20 * 1024**3
# Decompressed bytes allowed after the tar end-of-archive marker, which is
# normally followed only by zero padding up to the 10 KiB record size.
MAX_TRAILING_BYTES = 16 * 1024 * 1024
TEMP_PREFIX = ".proton-launcher-"
STALE_TEMP_SECONDS = 60 * 60
# Names of temporary entries install_release() and remove_build() create in
# compatibilitytools.d (tempfile adds the random part).
_TEMP_FILE_RE = re.compile(re.escape(TEMP_PREFIX) + r"[a-z0-9_]+\.part$")
_TEMP_DIR_RE = re.compile(re.escape(TEMP_PREFIX) + r"(?:extract|remove)-[a-z0-9_]+$")
MAX_SYMLINK_HOPS = 40
FLATPAK_STEAM_ROOT = "~/.var/app/com.valvesoftware.Steam/data/Steam"
SNAP_STEAM_ROOT = "~/snap/steam/common/.steam/root"

ARCHIVE_SUFFIX = r"\.(?:tar\.gz|tgz|tar\.xz|txz|tar\.zst|tzst)"
_ARCHIVE_SUFFIX_RE = re.compile(ARCHIVE_SUFFIX + r"$", re.IGNORECASE)
# Rejected anywhere in an asset name outside the release tag itself.
_EXCLUDED_ASSET_RE = re.compile(
    r"aarch64|arm64|armhf|debug|beta|sha\d+sum|\.sig$|\.asc$|\.torrent$",
    re.IGNORECASE,
)
_CHECKSUM_SUFFIXES = {".sha512sum": "sha512", ".sha256sum": "sha256"}
_ARCH_SUFFIX_RE = re.compile(r"[-_](?:x86_64(?:_v[234])?|amd64)$", re.IGNORECASE)
_ARCH_LEVEL_RE = re.compile(r"[-_]x86_64_(v[234])$", re.IGNORECASE)
X86_64_V3_FLAGS: tuple[tuple[str, ...], ...] = (
    ("avx",),
    ("avx2",),
    ("bmi1",),
    ("bmi2",),
    ("f16c",),
    ("fma",),
    # Linux reports LZCNT as "abm" on both AMD and Intel CPUs.
    ("lzcnt", "abm"),
    ("movbe",),
    ("xsave",),
)


ProgressCallback = Callable[[str, int, int], None]
"""Called with a stage ("download", "verify", "extract"), done, and total."""
CancelCheck = Callable[[], bool]


class ProtonBuildError(Exception):
    """A user-facing failure while listing or managing Proton builds."""


class RateLimitError(ProtonBuildError):
    pass


class ChecksumError(ProtonBuildError):
    pass


class UnsafeArchiveError(ProtonBuildError):
    pass


class InstallCancelled(ProtonBuildError):
    pass


class AlreadyInstalledError(ProtonBuildError):
    def __init__(self, path: Path):
        super().__init__(f"{path.name} is already installed in {path.parent}")
        self.path = path


# --------------------------------------------------------------------------
# Catalog


@dataclass(frozen=True, slots=True)
class AssetVariant:
    """One downloadable flavour of a release, such as x86-64-v3.

    ``patterns`` are regular expressions for the asset name without its
    archive suffix. ``{tag}`` and ``{name}`` are replaced with the escaped
    release tag and release name. The first pattern that matches any asset
    wins, so put the most specific pattern first.
    """

    id: str
    label: str
    patterns: tuple[str, ...]
    requires_x86_64_v3: bool = False
    installed_hint: str = ""


@dataclass(frozen=True, slots=True)
class BuildSource:
    id: str
    name: str
    owner: str
    repo: str
    variants: tuple[AssetVariant, ...]
    installed_patterns: tuple[str, ...]
    description: str = ""

    @property
    def repository(self) -> str:
        return f"{self.owner}/{self.repo}"

    def api_url(self, per_page: int = 20) -> str:
        return API_URL.format(owner=self.owner, repo=self.repo, per_page=per_page)

    def variant(self, variant_id: str | None) -> AssetVariant:
        return next(
            (item for item in self.variants if item.id == variant_id),
            self.variants[0],
        )

    def matches_installed_name(self, name: str) -> bool:
        return any(
            re.match(pattern, name, re.IGNORECASE)
            for pattern in self.installed_patterns
        )


SOURCES: tuple[BuildSource, ...] = (
    BuildSource(
        "ge-proton",
        "GE-Proton",
        "GloriousEggroll",
        "proton-ge-custom",
        (AssetVariant("x86_64", "x86-64", ("{tag}-x86_64", "{tag}", "GE-Proton.*")),),
        (r"GE-Proton", r"Proton-GE"),
        "Valve's Proton with extra game fixes and media codecs.",
    ),
    BuildSource(
        "proton-cachyos",
        "Proton-CachyOS",
        "CachyOS",
        "proton-cachyos",
        (
            AssetVariant(
                "x86_64_v3",
                "x86-64-v3",
                ("proton-{tag}-x86_64_v3", "proton-.*-x86_64_v3"),
                requires_x86_64_v3=True,
                installed_hint=r"_v3$",
            ),
            AssetVariant(
                "x86_64",
                "x86-64 baseline",
                ("proton-{tag}-x86_64", "proton-{tag}", "proton-.*-x86_64"),
            ),
        ),
        (r"proton-cachyos",),
        "CachyOS's Proton build with performance patches.",
    ),
    BuildSource(
        "dw-proton",
        "DW-Proton",
        "dawn-winery",
        "dwproton-mirror",
        (AssetVariant("x86_64", "x86-64", ("{tag}-x86_64", "{tag}", "dwproton-.*")),),
        (r"dwproton", r"DW-Proton"),
        "Dawn Winery's Proton build.",
    ),
    BuildSource(
        "proton-em",
        "Proton-EM",
        "BananaWorks07",
        "Proton",
        (
            AssetVariant(
                "x86_64",
                "x86-64",
                ("proton-{tag}", "proton-{name}", "proton-{tag}.*", "proton-{name}.*"),
            ),
        ),
        (r"proton-EM",),
        "Proton build with experimental HDR and Wayland changes.",
    ),
)
SOURCES_BY_ID = {source.id: source for source in SOURCES}


def source_for_name(*names: str) -> BuildSource | None:
    """Map an installed directory or tool name to a catalog source."""
    for name in names:
        for source in SOURCES:
            if name and source.matches_installed_name(name):
                return source
    return None


# --------------------------------------------------------------------------
# Releases and asset selection


@dataclass(frozen=True, slots=True)
class ReleaseAsset:
    name: str
    url: str
    size: int = 0
    digest: str = ""


@dataclass(frozen=True, slots=True)
class Release:
    tag: str
    name: str
    published_at: str
    prerelease: bool = False
    draft: bool = False
    assets: tuple[ReleaseAsset, ...] = ()
    html_url: str = ""

    @property
    def published_date(self) -> str:
        return self.published_at[:10]


@dataclass(frozen=True, slots=True)
class ReleaseFeed:
    source_id: str
    releases: tuple[Release, ...]
    fetched_at: float
    from_cache: bool = False
    warning: str = ""


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def parse_releases(payload: Any) -> list[Release]:
    """Parse GitHub's release-list JSON, skipping malformed entries."""
    if not isinstance(payload, list):
        raise ProtonBuildError("GitHub returned an unexpected release list")
    releases: list[Release] = []
    for entry in payload:
        if not isinstance(entry, dict) or not _text(entry.get("tag_name")):
            continue
        assets: list[ReleaseAsset] = []
        for raw in entry.get("assets") or []:
            if not isinstance(raw, dict):
                continue
            name = _text(raw.get("name"))
            url = _text(raw.get("browser_download_url"))
            size = raw.get("size")
            if not name or not url.startswith("https://"):
                continue
            assets.append(
                ReleaseAsset(
                    name,
                    url,
                    size if isinstance(size, int) and not isinstance(size, bool) else 0,
                    _text(raw.get("digest")),
                )
            )
        releases.append(
            Release(
                _text(entry.get("tag_name")),
                _text(entry.get("name")) or _text(entry.get("tag_name")),
                _text(entry.get("published_at")),
                entry.get("prerelease") is True,
                entry.get("draft") is True,
                tuple(assets),
                _text(entry.get("html_url")),
            )
        )
    return releases


def _trim_release_payload(payload: list[Any]) -> list[dict[str, Any]]:
    keys = ("tag_name", "name", "published_at", "prerelease", "draft", "html_url")
    asset_keys = ("name", "browser_download_url", "size", "digest")
    return [
        {
            **{key: entry.get(key) for key in keys},
            "assets": [
                {key: asset.get(key) for key in asset_keys}
                for asset in entry.get("assets") or []
                if isinstance(asset, dict)
            ],
        }
        for entry in payload
        if isinstance(entry, dict)
    ]


def archive_stem(name: str) -> str:
    """Return an asset name without its archive suffix."""
    return _ARCHIVE_SUFFIX_RE.sub("", name)


def is_supported_archive(name: str) -> bool:
    return bool(_ARCHIVE_SUFFIX_RE.search(name))


def is_excluded_asset(asset_name: str, release: Release) -> bool:
    remainder = asset_name.replace(release.tag, "") if release.tag else asset_name
    return bool(_EXCLUDED_ASSET_RE.search(remainder))


def _expand_pattern(pattern: str, release: Release) -> str | None:
    if "{name}" in pattern and not release.name:
        return None
    return pattern.replace("{tag}", re.escape(release.tag)).replace(
        "{name}", re.escape(release.name)
    )


def select_asset(
    source: BuildSource, release: Release, variant_id: str | None = None
) -> ReleaseAsset | None:
    """Choose the archive to install for one release and variant."""
    candidates = [
        asset
        for asset in release.assets
        if is_supported_archive(asset.name)
        and not is_excluded_asset(asset.name, release)
    ]
    for pattern in source.variant(variant_id).patterns:
        expanded = _expand_pattern(pattern, release)
        if expanded is None:
            continue
        regex = re.compile(expanded + ARCHIVE_SUFFIX, re.IGNORECASE)
        match = next((item for item in candidates if regex.fullmatch(item.name)), None)
        if match:
            return match
    return None


def checksum_assets(release: Release, asset: ReleaseAsset) -> list[ReleaseAsset]:
    """Return checksum files published for an asset, such as ``.sha512sum``."""
    stem = archive_stem(asset.name)
    wanted = {
        f"{base}{suffix}".casefold()
        for base in (stem, asset.name)
        for suffix in _CHECKSUM_SUFFIXES
    }
    return [item for item in release.assets if item.name.casefold() in wanted]


def newest_release(
    source: BuildSource, releases: Iterable[Release], variant_id: str | None = None
) -> Release | None:
    """Return the newest stable release with an installable asset."""
    return next(
        (
            release
            for release in releases
            if not release.prerelease
            and not release.draft
            and select_asset(source, release, variant_id)
        ),
        None,
    )


# --------------------------------------------------------------------------
# CPU detection


def read_cpu_flags(text: str | None = None) -> frozenset[str]:
    """Return the flags of the first CPU in ``/proc/cpuinfo``."""
    if text is None:
        try:
            text = Path("/proc/cpuinfo").read_text(encoding="utf-8", errors="replace")
        except OSError:
            return frozenset()
    for line in text.splitlines():
        key, separator, value = line.partition(":")
        if separator and key.strip() == "flags":
            return frozenset(value.split())
    return frozenset()


def supports_x86_64_v3(flags: Iterable[str]) -> bool:
    available = set(flags)
    return all(available.intersection(options) for options in X86_64_V3_FLAGS)


def default_variant(source: BuildSource, flags: Iterable[str]) -> AssetVariant:
    v3 = supports_x86_64_v3(flags)
    return next(
        (item for item in source.variants if v3 or not item.requires_x86_64_v3),
        source.variants[-1],
    )


# --------------------------------------------------------------------------
# GitHub client with cache


class Response(Protocol):
    status: int
    headers: Any

    def read(self, size: int = -1) -> bytes: ...

    def close(self) -> None: ...


Opener = Callable[[str, dict[str, str], float], Response]


def urllib_opener(url: str, headers: dict[str, str], timeout: float) -> Response:
    request = urllib.request.Request(url, headers=headers)
    try:
        return urllib.request.urlopen(request, timeout=timeout)
    except urllib.error.HTTPError as error:
        return error


def _header(response: Response, name: str) -> str:
    headers = getattr(response, "headers", None)
    if headers is None:
        return ""
    value = headers.get(name)
    if value is None:
        value = headers.get(name.lower())
    return str(value) if value is not None else ""


def _status(response: Response) -> int:
    status = getattr(response, "status", None)
    if status is None:
        status = getattr(response, "code", 200)
    return int(status or 200)


def _http_error(response: Response, url: str) -> ProtonBuildError:
    status = _status(response)
    remaining = _header(response, "x-ratelimit-remaining")
    if status == 429 or (
        status == 403 and (remaining == "0" or _header(response, "retry-after"))
    ):
        reset = _header(response, "x-ratelimit-reset")
        when = ""
        if reset.isdigit():
            when = "; it resets at " + time.strftime(
                "%H:%M", time.localtime(int(reset))
            )
        return RateLimitError(
            f"GitHub's API rate limit was reached{when}. "
            "Set the GITHUB_TOKEN environment variable to raise the limit."
        )
    return ProtonBuildError(f"GitHub returned HTTP {status} for {url}")


def default_cache_dir() -> Path:
    cache_home = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return cache_home / "proton-launcher" / "proton-builds"


class ReleaseClient:
    """Fetch release lists and assets from GitHub."""

    def __init__(
        self,
        opener: Opener | None = None,
        cache_dir: Path | None = None,
        token: str | None = None,
        clock: Callable[[], float] = time.time,
        max_age: float = CACHE_MAX_AGE_SECONDS,
    ):
        self.opener = opener or urllib_opener
        self.cache_dir = cache_dir or default_cache_dir()
        self.token = os.environ.get("GITHUB_TOKEN", "") if token is None else token
        self.clock = clock
        self.max_age = max_age

    def _api_headers(self) -> dict[str, str]:
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def _open(self, url: str, headers: dict[str, str], timeout: float) -> Response:
        try:
            response = self.opener(url, headers, timeout)
        except (OSError, ValueError) as error:
            reason = getattr(error, "reason", None) or error
            raise ProtonBuildError(f"Could not reach {url}: {reason}") from error
        if _status(response) >= 400:
            try:
                raise _http_error(response, url)
            finally:
                response.close()
        return response

    def cache_path(self, source: BuildSource) -> Path:
        return self.cache_dir / f"{source.id}.json"

    def read_cache(self, source: BuildSource) -> ReleaseFeed | None:
        try:
            value = json.loads(self.cache_path(source).read_text(encoding="utf-8"))
        except OSError, ValueError:
            return None
        if (
            not isinstance(value, dict)
            or value.get("version") != CACHE_VERSION
            or value.get("repository") != source.repository
        ):
            return None
        fetched_at = value.get("fetched_at")
        if not isinstance(fetched_at, int | float) or isinstance(fetched_at, bool):
            return None
        try:
            releases = parse_releases(value.get("releases"))
        except ProtonBuildError:
            return None
        return ReleaseFeed(source.id, tuple(releases), float(fetched_at), True)

    def is_fresh(self, feed: ReleaseFeed) -> bool:
        age = self.clock() - feed.fetched_at
        return 0 <= age <= self.max_age

    def _write_cache(self, source: BuildSource, payload: list[Any], now: float):
        value = {
            "version": CACHE_VERSION,
            "repository": source.repository,
            "fetched_at": now,
            "releases": _trim_release_payload(payload),
        }
        path = self.cache_path(source)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, temporary = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(value, handle)
                os.replace(temporary, path)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
        except OSError:
            pass

    def fetch_releases(self, source: BuildSource, force: bool = False) -> ReleaseFeed:
        """Return a source's releases, from a fresh cache when possible.

        When GitHub cannot be reached, a stale cache is returned with a
        warning instead of raising.
        """
        cached = self.read_cache(source)
        if cached and not force and self.is_fresh(cached):
            return cached
        try:
            with self._open(
                source.api_url(), self._api_headers(), API_TIMEOUT_SECONDS
            ) as response:
                body = response.read(MAX_FEED_BYTES + 1)
            if len(body) > MAX_FEED_BYTES:
                raise ProtonBuildError(
                    f"GitHub's release list for {source.name} is larger than "
                    "expected"
                )
            payload = json.loads(body)
            releases = parse_releases(payload)
        except (ProtonBuildError, OSError, ValueError) as error:
            if cached:
                return ReleaseFeed(
                    source.id,
                    cached.releases,
                    cached.fetched_at,
                    True,
                    f"Showing cached releases: {error}",
                )
            if isinstance(error, ProtonBuildError):
                raise
            raise ProtonBuildError(
                f"Could not read releases for {source.name}: {error}"
            ) from error
        now = self.clock()
        self._write_cache(source, payload, now)
        return ReleaseFeed(source.id, tuple(releases), now)

    def fetch_bytes(self, url: str, limit: int = CHECKSUM_LIMIT) -> bytes:
        headers = {"User-Agent": USER_AGENT}
        with self._open(url, headers, API_TIMEOUT_SECONDS) as response:
            data = response.read(limit + 1)
        if len(data) > limit:
            raise ProtonBuildError(f"{url} is larger than expected")
        return data

    def download(
        self,
        url: str,
        handle: IO[bytes],
        total_hint: int = 0,
        progress: ProgressCallback | None = None,
        cancel: CancelCheck | None = None,
        hashers: Iterable[Any] = (),
    ) -> int:
        """Stream ``url`` into ``handle`` and return the number of bytes.

        ``total_hint`` is the size the release lists; when it and the
        response's Content-Length are known, the download must match each.
        """
        hashers = list(hashers)
        headers = {"User-Agent": USER_AGENT}
        with self._open(url, headers, DOWNLOAD_TIMEOUT_SECONDS) as response:
            length = _header(response, "content-length").strip()
            announced = int(length) if length.isdigit() else None
            expected = total_hint if total_hint > 0 else None
            if announced is not None and expected is not None and announced != expected:
                raise ProtonBuildError(
                    f"The server announced {announced} bytes, but the release "
                    f"lists {expected}"
                )
            limit = expected if expected is not None else announced
            total = limit or 0
            done = 0
            if progress:
                progress("download", 0, total)
            while True:
                if cancel and cancel():
                    raise InstallCancelled("The download was cancelled")
                chunk = response.read(CHUNK_SIZE)
                if not chunk:
                    break
                if limit is not None and done + len(chunk) > limit:
                    raise ProtonBuildError(
                        f"The download is larger than expected ({limit} bytes)"
                    )
                handle.write(chunk)
                for hasher in hashers:
                    hasher.update(chunk)
                done += len(chunk)
                if progress:
                    progress("download", done, total)
        if limit is not None and done != limit:
            raise ProtonBuildError(
                f"The download ended early ({done} of {limit} bytes)"
            )
        return done


# --------------------------------------------------------------------------
# Checksums


def parse_digest(digest: str) -> tuple[str, str] | None:
    """Parse GitHub's ``algorithm:hex`` asset digest."""
    algorithm, separator, value = digest.strip().partition(":")
    algorithm = algorithm.casefold()
    value = value.strip().casefold()
    if (
        not separator
        or algorithm not in hashlib.algorithms_guaranteed
        or not re.fullmatch(r"[0-9a-f]+", value)
    ):
        return None
    return algorithm, value


def parse_checksum_file(
    text: str, asset_name: str, checksum_name: str = ""
) -> tuple[str, str]:
    """Return ``(algorithm, hex)`` for ``asset_name`` from a ``*sum`` file."""
    entries: list[tuple[str, str]] = []
    for line in text.splitlines():
        match = re.match(r"^\s*([0-9a-fA-F]{32,128})\s+\*?(.*?)\s*$", line)
        if match:
            entries.append((match.group(1).casefold(), match.group(2)))
    chosen = next(
        (value for value, name in entries if posixpath.basename(name) == asset_name),
        None,
    )
    if chosen is None and len(entries) == 1:
        chosen = entries[0][0]
    if chosen is None:
        raise ChecksumError(f"{checksum_name or 'The checksum file'} has no entry")
    suffix = next(
        (alg for ext, alg in _CHECKSUM_SUFFIXES.items() if checksum_name.endswith(ext)),
        None,
    )
    by_length = {64: "sha256", 128: "sha512"}.get(len(chosen))
    algorithm = suffix or by_length
    if not algorithm or (by_length and by_length != algorithm):
        raise ChecksumError(f"Unrecognized checksum in {checksum_name}")
    return algorithm, chosen


@dataclass(slots=True)
class ExpectedHash:
    algorithm: str
    value: str
    origin: str


def verify_hashes(expected: list[ExpectedHash], hashers: dict[str, Any]) -> list[str]:
    """Compare finished hashers with expected values; fail closed."""
    verified: list[str] = []
    for item in expected:
        actual = hashers[item.algorithm].hexdigest()
        if actual != item.value:
            raise ChecksumError(
                f"The {item.origin} does not match the download "
                f"({item.algorithm} {actual} != {item.value})"
            )
        verified.append(item.origin)
    return verified


def expected_hashes(
    release: Release, asset: ReleaseAsset, client: ReleaseClient
) -> list[ExpectedHash]:
    expected: list[ExpectedHash] = []
    if asset.digest:
        parsed = parse_digest(asset.digest)
        if parsed:
            expected.append(ExpectedHash(*parsed, f"GitHub {parsed[0]} digest"))
    for checksum in checksum_assets(release, asset):
        data = client.fetch_bytes(checksum.url)
        algorithm, value = parse_checksum_file(
            data.decode("utf-8", errors="replace"), asset.name, checksum.name
        )
        expected.append(ExpectedHash(algorithm, value, checksum.name))
    return expected


# --------------------------------------------------------------------------
# Safe extraction

# tarfile's own member checks run on top of the ones below; tests switch
# them off to prove the launcher's checks hold without them.
_TAR_FILTER = "data"


def _zstd_module() -> Any:
    try:
        from compression import zstd  # type: ignore[import-not-found]
    except ImportError:
        return None
    return zstd


def _member_path(name: str) -> str:
    if name.startswith("/"):
        raise UnsafeArchiveError(f"The archive contains an absolute path: {name}")
    parts = [part for part in name.split("/") if part not in ("", ".")]
    if ".." in parts:
        raise UnsafeArchiveError(f"The archive contains a parent path: {name}")
    return "/".join(parts)


def _inside(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


class _TarSource:
    """Open a compressed tar archive as a stream and report read progress."""

    def __init__(self, archive: Path):
        self.archive = archive
        self.raw: IO[bytes] | None = None
        self.stream: IO[bytes] | None = None
        self.process: subprocess.Popen[bytes] | None = None

    def __enter__(self) -> _TarSource:
        # Unbuffered, so the fd offset is exact when shared with zstd.
        self.raw = open(self.archive, "rb", buffering=0)
        magic = self.raw.read(6)
        self.raw.seek(0)
        if magic.startswith(b"\x1f\x8b"):
            self.stream = gzip.GzipFile(fileobj=self.raw)
        elif magic.startswith(b"\xfd7zXZ\x00"):
            self.stream = lzma.LZMAFile(self.raw)
        elif magic.startswith(b"\x28\xb5\x2f\xfd"):
            zstd = _zstd_module()
            if zstd is not None:
                self.stream = zstd.ZstdFile(self.raw)
            elif shutil.which("zstd"):
                # The child shares the file offset, so position() still works.
                self.process = subprocess.Popen(
                    ["zstd", "-dc"],
                    stdin=self.raw,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                )
                self.stream = self.process.stdout
            else:
                self.raw.close()
                raise ProtonBuildError(
                    "This build is compressed with Zstandard. Install the zstd "
                    "command or use Python 3.14 or newer."
                )
        else:
            self.raw.close()
            raise ProtonBuildError("The download is not a supported tar archive")
        return self

    def position(self) -> int:
        try:
            return os.lseek(self.raw.fileno(), 0, os.SEEK_CUR) if self.raw else 0
        except OSError:
            return 0

    def __exit__(self, *_exc) -> None:
        if self.process:
            if self.process.poll() is None:
                self.process.kill()
            self.process.wait()
        if self.stream:
            self.stream.close()
        if self.raw:
            self.raw.close()

    def check_finished(self) -> None:
        """Read past the tar end so the decompressor checks its trailer.

        tarfile stops at the end-of-archive marker; a missing or wrong
        gzip CRC, xz footer or zstd checksum only shows once the
        decompressor reaches the end of its stream.
        """
        if self.stream:
            left = MAX_TRAILING_BYTES
            while chunk := self.stream.read(min(CHUNK_SIZE, left + 1)):
                left -= len(chunk)
                if left < 0:
                    raise UnsafeArchiveError(
                        "The archive has unexpected data after the end of the "
                        "tar archive"
                    )
        if self.process and self.process.wait() != 0:
            raise UnsafeArchiveError("zstd could not decompress the archive")


def _archive_errors() -> tuple[type[BaseException], ...]:
    """Exceptions that mean the archive or its compression is corrupt."""
    errors: list[type[BaseException]] = [
        tarfile.TarError,
        EOFError,
        gzip.BadGzipFile,
        lzma.LZMAError,
        zlib.error,
    ]
    zstd = _zstd_module()
    zstd_error = getattr(zstd, "ZstdError", None) if zstd is not None else None
    if isinstance(zstd_error, type) and issubclass(zstd_error, BaseException):
        errors.append(zstd_error)
    return tuple(errors)


class _ExtractState:
    """What has been extracted so far, by archive path.

    The extraction directory starts empty, so the archive is the only thing
    that can put a symbolic link there. Recording every link lets the checks
    work without ``realpath``, which can be fooled by long link chains
    (CVE-2025-4517) or by links whose targets appear later in the archive.
    """

    def __init__(self, destination: Path):
        self.destination = destination
        self.links: dict[str, str] = {}
        self.files: set[str] = set()
        self.real_dirs: set[str] = set()

    def lstat(self, relative: str) -> os.stat_result | None:
        try:
            return os.lstat(os.path.join(self.destination, relative))
        except FileNotFoundError:
            return None

    def record(self, member: tarfile.TarInfo, relative: str) -> None:
        if member.issym():
            self.links[relative] = member.linkname
            self.files.discard(relative)
        elif member.isdir():
            self.real_dirs.add(relative)
        else:
            self.files.add(relative)


def safe_extract(
    archive: Path,
    destination: Path,
    progress: ProgressCallback | None = None,
    cancel: CancelCheck | None = None,
) -> Path:
    """Extract ``archive`` into the empty ``destination``; return its top directory.

    Every member must live under one top-level directory. Absolute paths,
    ``..`` components, special files, hard links to anything but an earlier
    file, and members written through a symbolic link are rejected before
    anything is written for them. Once every member is known, each symbolic
    link is resolved through the archive's own links and must stay inside the
    top directory. tarfile's ``data`` filter runs as well.
    """
    destination = destination.resolve()
    total = archive.stat().st_size
    members = 0
    expanded = 0
    top: str | None = None
    state = _ExtractState(destination)
    archive_errors = _archive_errors()
    with _TarSource(archive) as source:
        try:
            tar = tarfile.open(fileobj=source.stream, mode="r|")
        except archive_errors as error:
            raise UnsafeArchiveError(f"The archive is not readable: {error}") from error
        with tar:
            try:
                for member in tar:
                    if cancel and cancel():
                        raise InstallCancelled("The installation was cancelled")
                    members += 1
                    if members > MAX_ARCHIVE_MEMBERS:
                        raise UnsafeArchiveError(
                            f"The archive has more than {MAX_ARCHIVE_MEMBERS} "
                            "entries"
                        )
                    if member.isfile():
                        expanded += member.size
                        if expanded > MAX_EXTRACTED_BYTES:
                            raise UnsafeArchiveError(
                                "The archive would be larger than "
                                f"{format_size(MAX_EXTRACTED_BYTES)} when extracted"
                            )
                    relative = _member_path(member.name)
                    if not relative:
                        continue
                    first = relative.split("/", 1)[0]
                    if first.startswith("."):
                        raise UnsafeArchiveError(
                            f"The archive's top-level entry is hidden: {first}"
                        )
                    if top is None:
                        top = first
                    elif first != top:
                        raise UnsafeArchiveError(
                            "The archive has more than one top-level entry "
                            f"({top} and {first})"
                        )
                    if relative == top and not member.isdir():
                        raise UnsafeArchiveError(
                            "The archive's top-level entry is not a directory"
                        )
                    _check_member(member, relative, top, state)
                    member.name = relative
                    if member.islnk():
                        member.linkname = _member_path(member.linkname)
                    tar.extract(member, destination, filter=_TAR_FILTER)
                    state.record(member, relative)
                    if progress:
                        progress("extract", min(source.position(), total), total)
                source.check_finished()
            except archive_errors as error:
                raise UnsafeArchiveError(
                    f"The archive could not be extracted: {error}"
                ) from error
    if top is not None:
        for link, target in state.links.items():
            if not _link_stays_inside(link, state.links, top):
                raise UnsafeArchiveError(f"{link} links outside the build: {target}")
    return validate_extracted(destination)


def _check_member(
    member: tarfile.TarInfo, relative: str, top: str, state: _ExtractState
) -> None:
    if not (member.isfile() or member.isdir() or member.issym() or member.islnk()):
        raise UnsafeArchiveError(f"The archive contains a special file: {relative}")
    parts = relative.split("/")
    # Nothing may be written through a link, wherever that link points now
    # or after later members are extracted.
    for index in range(1, len(parts)):
        ancestor = "/".join(parts[:index])
        if ancestor in state.links:
            raise UnsafeArchiveError(
                f"{relative} would be written through the link {ancestor}"
            )
        if ancestor in state.real_dirs:
            continue
        info = state.lstat(ancestor)
        if info is None:
            break
        if stat.S_ISLNK(info.st_mode):
            raise UnsafeArchiveError(
                f"{relative} would be written through the link {ancestor}"
            )
        if not stat.S_ISDIR(info.st_mode):
            raise UnsafeArchiveError(f"{relative} is inside a file: {ancestor}")
        state.real_dirs.add(ancestor)
    existing = state.lstat(relative)
    if relative in state.links or (
        existing is not None and stat.S_ISLNK(existing.st_mode)
    ):
        raise UnsafeArchiveError(f"{relative} would replace a link")
    if existing is not None and stat.S_ISDIR(existing.st_mode) and not member.isdir():
        raise UnsafeArchiveError(f"{relative} would replace a directory")
    if member.issym():
        link = member.linkname
        lexical = posixpath.normpath(posixpath.join(posixpath.dirname(relative), link))
        if not link or link.startswith("/") or not _inside(lexical, top):
            raise UnsafeArchiveError(f"{relative} links outside the build: {link}")
    elif member.islnk():
        target = _member_path(member.linkname)
        if target == relative or target not in state.files:
            raise UnsafeArchiveError(
                f"{relative} hard-links to something that is not a file in the "
                f"build: {member.linkname}"
            )


def _link_stays_inside(path: str, links: dict[str, str], top: str) -> bool:
    """Resolve ``path`` through the archive's links; check it stays in ``top``.

    Components that do not exist are taken literally, as the kernel would
    fail on them rather than go elsewhere. Leaving ``top`` at any step,
    an absolute target, or a link loop counts as escaping.
    """
    pending = list(reversed(path.split("/")))
    resolved: list[str] = []
    hops = 0
    while pending:
        part = pending.pop()
        if part in ("", "."):
            continue
        if part == "..":
            if len(resolved) <= 1:
                return False
            resolved.pop()
            continue
        resolved.append(part)
        target = links.get("/".join(resolved))
        if target is None:
            continue
        hops += 1
        if hops > MAX_SYMLINK_HOPS or not target or target.startswith("/"):
            return False
        resolved.pop()
        pending.extend(reversed(target.split("/")))
    return bool(resolved) and resolved[0] == top


def validate_extracted(destination: Path) -> Path:
    """Require exactly one top-level directory that looks like a tool."""
    try:
        entries = list(destination.iterdir())
    except OSError as error:
        raise ProtonBuildError(
            f"Could not read the extracted build: {error}"
        ) from error
    if len(entries) != 1 or entries[0].is_symlink() or not entries[0].is_dir():
        raise UnsafeArchiveError(
            "The archive must contain exactly one top-level directory"
        )
    root = entries[0]
    if (
        not (root / "proton").is_file()
        and not (root / "compatibilitytool.vdf").is_file()
    ):
        raise UnsafeArchiveError(
            f"{root.name} has neither a proton script nor a compatibilitytool.vdf"
        )
    return root


# --------------------------------------------------------------------------
# Install targets and installed builds


@dataclass(frozen=True, slots=True)
class InstallTarget:
    kind: str
    steam_root: Path

    @property
    def tools_dir(self) -> Path:
        return self.steam_root / "compatibilitytools.d"

    @property
    def label(self) -> str:
        home = str(Path.home())
        root = str(self.steam_root)
        shown = "~" + root[len(home) :] if _inside(root, home) else root
        return f"{self.kind} ({shown})"


def _target_kind(path: Path, home: Path) -> str:
    for kind, base in (
        ("Flatpak", home / ".var/app/com.valvesoftware.Steam"),
        ("Snap", home / "snap/steam"),
    ):
        if _inside(str(path), str(base.resolve(strict=False))) or _inside(
            str(path), str(base)
        ):
            return kind
    return "Native"


def discover_targets(
    steam_roots: Iterable[Path] | None = None, home: Path | None = None
) -> list[InstallTarget]:
    """List Steam installations whose compatibilitytools.d can be managed."""
    home = home or Path.home()
    roots = list(discover_steam_roots() if steam_roots is None else steam_roots)
    for raw in (FLATPAK_STEAM_ROOT, SNAP_STEAM_ROOT):
        roots.append(home / raw.removeprefix("~/"))
    targets: list[InstallTarget] = []
    seen: set[Path] = set()
    for root in roots:
        resolved = Path(root).expanduser().resolve(strict=False)
        if resolved in seen or not resolved.is_dir():
            continue
        seen.add(resolved)
        targets.append(InstallTarget(_target_kind(resolved, home), resolved))
    return targets


@dataclass(frozen=True, slots=True)
class InstalledBuild:
    path: Path
    internal_names: tuple[str, ...]
    display_name: str
    source_id: str | None
    has_proton: bool = True
    is_symlink: bool = False
    version: str = ""
    # Installed by the system package manager (for example pacman's
    # proton-cachyos-slr) in a read-only folder such as
    # /usr/share/steam/compatibilitytools.d. Such builds count as installed but
    # are never removed or updated here.
    system: bool = False

    @property
    def directory_name(self) -> str:
        return self.path.name

    @property
    def source_name(self) -> str:
        source = SOURCES_BY_ID.get(self.source_id or "")
        return source.name if source else "Other"

    def names(self) -> set[str]:
        return {
            name.casefold()
            for name in (
                self.directory_name,
                self.display_name,
                self.version,
                *self.internal_names,
            )
            if name
        }


def _ci_get(mapping: Any, key: str) -> Any:
    if not isinstance(mapping, dict):
        return None
    if key in mapping:
        return mapping[key]
    folded = key.casefold()
    return next(
        (value for name, value in mapping.items() if str(name).casefold() == folded),
        None,
    )


def read_tool_manifest(directory: Path) -> tuple[tuple[str, ...], str]:
    """Return a tool's internal names and display name."""
    try:
        with (directory / "compatibilitytool.vdf").open(
            encoding="utf-8", errors="replace"
        ) as handle:
            parsed = vdf.load(handle)
    except OSError, ValueError, SyntaxError, TypeError, AttributeError:
        return (), directory.name
    tools = _ci_get(_ci_get(parsed, "compatibilitytools"), "compat_tools")
    if not isinstance(tools, dict) or not tools:
        return (), directory.name
    names = tuple(str(name) for name in tools)
    first = tools[next(iter(tools))]
    display = _ci_get(first, "display_name")
    return names, str(display) if display else names[0]


def read_build_version(directory: Path) -> str:
    """Return the release tag recorded in a build's ``version`` file.

    Proton builds write ``<timestamp> <tag>``; ProtonPlus keeps it when it
    renames a build to "... Latest".
    """
    try:
        with (directory / "version").open(encoding="utf-8", errors="replace") as handle:
            words = handle.read(4096).split()
    except OSError:
        return ""
    if len(words) >= 2 and words[0].isdigit():
        return words[1]
    return words[0] if len(words) == 1 and not words[0].isdigit() else ""


def _natural_key(value: str) -> list[Any]:
    return [
        (0, int(part), "") if part.isdigit() else (1, 0, part.casefold())
        for part in re.split(r"(\d+)", value)
        if part
    ]


# Folders where distribution packages install Steam compatibility tools. Steam
# reads them too, so a build there is as usable as one in the Steam install.
SYSTEM_TOOL_DIRS: tuple[Path, ...] = (
    Path("/usr/share/steam/compatibilitytools.d"),
    Path("/usr/local/share/steam/compatibilitytools.d"),
)


def list_installed(target: InstallTarget) -> list[InstalledBuild]:
    """List compatibility tools under a target's compatibilitytools.d."""
    return _list_tools_dir(target.tools_dir)


def list_system_builds(
    directories: Iterable[Path] | None = None,
) -> list[InstalledBuild]:
    """List compatibility tools installed by the system package manager."""
    builds: list[InstalledBuild] = []
    seen: set[Path] = set()
    for directory in SYSTEM_TOOL_DIRS if directories is None else directories:
        resolved = Path(directory).resolve(strict=False)
        if resolved in seen:
            continue
        seen.add(resolved)
        builds.extend(_list_tools_dir(Path(directory), system=True))
    return builds


def _list_tools_dir(directory: Path, system: bool = False) -> list[InstalledBuild]:
    try:
        children = list(directory.iterdir())
    except OSError:
        return []
    builds: list[InstalledBuild] = []
    for child in children:
        if child.name.startswith(".") or not child.is_dir():
            continue
        if not (child / "compatibilitytool.vdf").is_file():
            continue
        names, display = read_tool_manifest(child)
        version = read_build_version(child)
        source = source_for_name(child.name, *names, display, version)
        builds.append(
            InstalledBuild(
                child,
                names,
                display,
                source.id if source else None,
                (child / "proton").is_file(),
                child.is_symlink(),
                version,
                system,
            )
        )
    builds.sort(key=lambda item: _natural_key(item.directory_name), reverse=True)
    return builds


def _normalized_name(name: str) -> str:
    value = archive_stem(name).casefold()
    value = _ARCH_SUFFIX_RE.sub("", value)
    return value.removeprefix("proton-")


def release_names(release: Release) -> set[str]:
    names = {release.tag}
    names.update(
        archive_stem(asset.name)
        for asset in release.assets
        if is_supported_archive(asset.name)
        and not is_excluded_asset(asset.name, release)
    )
    return {_normalized_name(name) for name in names if name}


def arch_level(name: str) -> str:
    """Return the x86-64 microarchitecture level a name ends with ("v3"), or ""."""
    match = _ARCH_LEVEL_RE.search(archive_stem(name))
    return match.group(1).casefold() if match else ""


def build_arch_level(build: InstalledBuild) -> str:
    """Return the microarchitecture level of an installed build, or "".

    The ``version`` file only holds the release tag, so the directory and tool
    names decide.
    """
    for name in (build.directory_name, *build.internal_names, build.display_name):
        level = arch_level(name)
        if level:
            return level
    return ""


def installed_build_for(
    source: BuildSource,
    release: Release,
    builds: Iterable[InstalledBuild],
    asset: ReleaseAsset | None = None,
) -> InstalledBuild | None:
    """Return the installed build that corresponds to a release.

    With ``asset``, only a build of the same microarchitecture level counts,
    so Proton-CachyOS's baseline and x86-64-v3 builds of one release are
    different installs. Without it, a build of any level matches.
    """
    wanted = release_names(release)
    level = None if asset is None else arch_level(asset.name)
    for build in builds:
        if build.source_id not in (source.id, None):
            continue
        # A system package's folder name doesn't say which CPU level it was
        # built for, and either way the release is installed.
        if level is not None and not build.system and build_arch_level(build) != level:
            continue
        if wanted & {_normalized_name(name) for name in build.names()}:
            return build
    return None


def infer_variant(source: BuildSource, builds: Iterable[InstalledBuild]) -> str | None:
    """Guess the variant of a source's newest installed build."""
    mine = [
        build for build in builds if build.source_id == source.id and not build.system
    ]
    if not mine or len(source.variants) < 2:
        return None
    names = (mine[0].directory_name, mine[0].version)
    for variant in source.variants:
        if variant.installed_hint and any(
            re.search(variant.installed_hint, name) for name in names if name
        ):
            return variant.id
    fallback = [variant for variant in source.variants if not variant.installed_hint]
    return fallback[0].id if fallback else None


@dataclass(frozen=True, slots=True)
class UpdatePlan:
    source: BuildSource
    release: Release
    asset: ReleaseAsset


def plan_updates(
    builds: list[InstalledBuild],
    feeds: dict[str, ReleaseFeed],
    variants: dict[str, str] | None = None,
) -> list[UpdatePlan]:
    """Plan installing the newest release of each source already in use.

    Only builds in a Steam install count as "in use": a system package is
    updated by the package manager, so it never starts a download here. It
    still counts as installed, so a newest release it provides isn't
    downloaded again.
    """
    plans: list[UpdatePlan] = []
    for source in SOURCES:
        feed = feeds.get(source.id)
        if not feed or not any(
            build.source_id == source.id and not build.system for build in builds
        ):
            continue
        variant = infer_variant(source, builds) or (variants or {}).get(source.id)
        release = newest_release(source, feed.releases, variant)
        if not release:
            continue
        asset = select_asset(source, release, variant)
        if asset and not installed_build_for(source, release, builds, asset):
            plans.append(UpdatePlan(source, release, asset))
    return plans


# --------------------------------------------------------------------------
# Usage from Steam's config.vdf


@dataclass(frozen=True, slots=True)
class CompatToolUsage:
    default_tool: str = ""
    app_tools: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class BuildUsage:
    app_count: int
    is_default: bool

    @property
    def in_use(self) -> bool:
        return self.is_default or self.app_count > 0

    @property
    def label(self) -> str:
        parts: list[str] = []
        if self.is_default:
            parts.append("Steam default")
        if self.app_count:
            noun = "game" if self.app_count == 1 else "games"
            parts.append(f"Used by {self.app_count} {noun}")
        return ", ".join(parts) or "Not used"


def read_compat_tool_usage(steam_root: Path) -> CompatToolUsage:
    """Read Steam's per-app CompatToolMapping."""
    config = steam_root / "config" / "config.vdf"
    try:
        with config.open(encoding="utf-8", errors="replace") as handle:
            parsed = vdf.load(handle)
    except OSError, ValueError, SyntaxError, TypeError, AttributeError:
        return CompatToolUsage()
    mapping: Any = parsed
    for key in (
        "InstallConfigStore",
        "Software",
        "Valve",
        "Steam",
        "CompatToolMapping",
    ):
        mapping = _ci_get(mapping, key)
    if not isinstance(mapping, dict):
        return CompatToolUsage()
    default = ""
    apps: dict[str, str] = {}
    for app_id, entry in mapping.items():
        name = str(_ci_get(entry, "name") or "").strip()
        if not name:
            continue
        if str(app_id) == "0":
            default = name
        else:
            apps[str(app_id)] = name
    return CompatToolUsage(default, apps)


def build_usage(build: InstalledBuild, usage: CompatToolUsage) -> BuildUsage:
    names = {name.casefold() for name in (*build.internal_names, build.directory_name)}
    count = sum(1 for name in usage.app_tools.values() if name.casefold() in names)
    return BuildUsage(count, usage.default_tool.casefold() in names)


# --------------------------------------------------------------------------
# Install and remove


@dataclass(frozen=True, slots=True)
class InstallResult:
    path: Path
    verified_by: tuple[str, ...]


def sweep_stale_temp_files(
    tools_dir: Path, max_age: float = STALE_TEMP_SECONDS, now: float | None = None
) -> list[Path]:
    """Delete temporary entries an interrupted install or removal left behind.

    Only regular files and directories (never links) named like the entries
    install_release() and remove_build() create, and not modified for
    ``max_age`` seconds, are removed. Returns the removed paths.
    """
    now = time.time() if now is None else now
    removed: list[Path] = []
    try:
        entries = list(os.scandir(tools_dir))
    except OSError:
        return removed
    for entry in entries:
        is_file = bool(_TEMP_FILE_RE.fullmatch(entry.name))
        if not is_file and not _TEMP_DIR_RE.fullmatch(entry.name):
            continue
        try:
            info = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if now - info.st_mtime < max_age:
            continue
        path = Path(entry.path)
        try:
            if is_file and stat.S_ISREG(info.st_mode):
                path.unlink()
            elif not is_file and stat.S_ISDIR(info.st_mode):
                shutil.rmtree(path)
            else:
                continue
        except OSError:
            continue
        removed.append(path)
    return removed


def install_release(
    target: InstallTarget,
    source: BuildSource,
    release: Release,
    asset: ReleaseAsset,
    client: ReleaseClient,
    progress: ProgressCallback | None = None,
    cancel: CancelCheck | None = None,
) -> InstallResult:
    """Download, verify, extract, and move one build into place."""
    tools_dir = target.tools_dir
    try:
        tools_dir.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise ProtonBuildError(f"Could not create {tools_dir}: {error}") from error
    sweep_stale_temp_files(tools_dir)
    for guess in {archive_stem(asset.name), release.tag}:
        existing = tools_dir / guess
        if guess and not guess.startswith(".") and existing.exists():
            raise AlreadyInstalledError(existing)

    download_path: Path | None = None
    extract_dir: Path | None = None
    try:
        expected = expected_hashes(release, asset, client)
        hashers = {item.algorithm: hashlib.new(item.algorithm) for item in expected}
        fd, name = tempfile.mkstemp(prefix=TEMP_PREFIX, suffix=".part", dir=tools_dir)
        download_path = Path(name)
        with os.fdopen(fd, "wb") as handle:
            client.download(
                asset.url,
                handle,
                asset.size,
                progress,
                cancel,
                hashers.values(),
            )
        if progress:
            progress("verify", 0, 0)
        verified = verify_hashes(expected, hashers)
        extract_dir = Path(
            tempfile.mkdtemp(prefix=TEMP_PREFIX + "extract-", dir=tools_dir)
        )
        root = safe_extract(download_path, extract_dir, progress, cancel)
        if cancel and cancel():
            raise InstallCancelled("The installation was cancelled")
        destination = tools_dir / root.name
        if destination.exists() or destination.is_symlink():
            raise AlreadyInstalledError(destination)
        os.rename(root, destination)
        return InstallResult(destination, tuple(verified))
    except ProtonBuildError:
        raise
    except (OSError, http.client.HTTPException, *_archive_errors()) as error:
        raise ProtonBuildError(f"Could not install {asset.name}: {error}") from error
    finally:
        if download_path is not None:
            download_path.unlink(missing_ok=True)
        if extract_dir is not None:
            shutil.rmtree(extract_dir, ignore_errors=True)


def remove_build(target: InstallTarget, path: Path) -> None:
    """Delete one installed build, refusing anything outside the target."""
    path = Path(path)
    tools_dir = target.tools_dir.resolve()
    if path.is_symlink():
        raise ProtonBuildError(f"{path} is a symbolic link; remove it manually")
    if (
        path.name in ("", ".", "..")
        or path.name.startswith(".")
        or path.parent.resolve() != tools_dir
        or not path.is_dir()
    ):
        raise ProtonBuildError(f"{path} is not a build in {tools_dir}")
    if not (path / "compatibilitytool.vdf").is_file():
        raise ProtonBuildError(f"{path} has no compatibilitytool.vdf")
    staging = Path(tempfile.mkdtemp(prefix=TEMP_PREFIX + "remove-", dir=tools_dir))
    try:
        # Move the build away first so Steam never sees a half-deleted tool.
        os.rename(tools_dir / path.name, staging / path.name)
    except OSError as error:
        shutil.rmtree(staging, ignore_errors=True)
        raise ProtonBuildError(f"Could not remove {path}: {error}") from error
    shutil.rmtree(staging, ignore_errors=True)


def format_size(size: int) -> str:
    if size <= 0:
        return ""
    units = ("B", "KiB", "MiB", "GiB")
    value = float(size)
    unit = 0
    while value >= 1024 and unit < len(units) - 1:
        value /= 1024
        unit += 1
    return f"{value:.0f} {units[unit]}" if unit < 2 else f"{value:.1f} {units[unit]}"
