# SPDX-License-Identifier: GPL-3.0-only
"""Install ReShade or BepInEx into a game's install folder, and remove them.

Unlike the mod managers in :mod:`mod_managers`, these go next to the game's
executable, not into the prefix:

* ReShade comes from the official setup program on reshade.me. The setup
  ``.exe`` carries a zip archive after its PE image (ReShade32.dll,
  ReShade64.dll, and Vulkan layer manifests), which :mod:`zipfile` reads
  without running anything. The DLL matching the game's bitness is copied
  next to the executable under the name of the graphics API it intercepts
  (``dxgi.dll``, ``d3d9.dll``, ``d3d8.dll``, or ``opengl32.dll``), with a
  ``ReShade.ini`` that points at the shared shader folder. Vulkan games load
  ReShade as a Vulkan layer instead, which is not supported here.
* BepInEx is a Unity mod loader. Mono games get BepInEx 5 from its GitHub
  releases; IL2CPP games need BepInEx 6, which only has usable bleeding-edge
  builds on builds.bepinex.dev. Both load through Doorstop's ``winhttp.dll``.

Every file written is recorded with its SHA-256 in a manifest under
``$XDG_DATA_HOME/proton-launcher/game-mods``. A file that already existed is
moved into the manifest's backup folder first and put back on uninstall.
Uninstall removes only files whose content is still what was installed.

This module has no Qt dependency. Network access goes through
:class:`proton_builds.ReleaseClient`, so tests never touch the network.
"""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
import shutil
import stat
import struct
import tempfile
import time
import zipfile
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO
from urllib.parse import unquote, urljoin

from .dll_overrides import normalize_mode, normalize_name
from .proton_builds import (
    TEMP_PREFIX,
    BuildSource,
    CancelCheck,
    ExpectedHash,
    InstallCancelled,
    ProgressCallback,
    ProtonBuildError,
    Release,
    ReleaseAsset,
    ReleaseClient,
    UnsafeArchiveError,
    _member_path,
    default_cache_dir,
    expected_hashes,
    verify_hashes,
)

RESHADE = "reshade"
BEPINEX = "bepinex"
COMPONENT_NAMES = {RESHADE: "ReShade", BEPINEX: "BepInEx"}

RESHADE_HOME = "https://reshade.me/"
SHADERS_URL = "https://github.com/crosire/reshade-shaders/archive/refs/heads/slim.zip"
SHADERS_FOLDER = "reshade-shaders-slim"
BEPINEX_OWNER = "BepInEx"
BEPINEX_REPO = "BepInEx"
BEPINEX_BE_URL = "https://builds.bepinex.dev/projects/bepinex_be"
D3DCOMPILER_VERB = "d3dcompiler_47"

PAGE_LIMIT = 4 * 1024 * 1024
# Limits for archives read here; real ones are far smaller.
MAX_ARCHIVE_MEMBERS = 20_000
MAX_ARCHIVE_BYTES = 2 * 1024 * 1024 * 1024
MAX_DLL_BYTES = 128 * 1024 * 1024
MANIFEST_NAME = "manifest.json"
MANIFEST_VERSION = 1
HASH_CHUNK = 1024 * 1024


class GameModError(ProtonBuildError):
    """A user-facing failure while installing or removing a game mod."""


# --------------------------------------------------------------------------
# PE headers


MACHINE_I386 = 0x14C
MACHINE_AMD64 = 0x8664
MACHINE_ARM64 = 0xAA64
_MAX_SECTIONS = 96
_MAX_DESCRIPTORS = 4096
_MAX_NAME = 256


@dataclass(frozen=True, slots=True)
class PeInfo:
    machine: int
    # 32 or 64 for x86 programs; 0 for other machines.
    bits: int
    # Lower-case DLL names from the import and delay-load tables.
    imports: tuple[str, ...] = ()


def _read_at(handle: BinaryIO, offset: int, size: int) -> bytes:
    handle.seek(offset)
    data = handle.read(size)
    if len(data) != size:
        raise GameModError("The executable is truncated")
    return data


def _read_name(handle: BinaryIO, offset: int) -> str:
    handle.seek(offset)
    data = handle.read(_MAX_NAME)
    end = data.find(b"\0")
    if end <= 0:
        return ""
    return data[:end].decode("ascii", errors="replace").lower()


def read_pe_info(path: Path) -> PeInfo:
    """Read the machine type and imported DLL names of a Windows executable."""
    try:
        with open(path, "rb") as handle:
            return _parse_pe(handle)
    except OSError as error:
        raise GameModError(f"Could not read {path}: {error}") from error
    except struct.error as error:
        raise GameModError(f"{path.name} is not a valid Windows program") from error


def _parse_pe(handle: BinaryIO) -> PeInfo:
    if _read_at(handle, 0, 2) != b"MZ":
        raise GameModError("The file is not a Windows program (no MZ header)")
    (pe_offset,) = struct.unpack("<I", _read_at(handle, 0x3C, 4))
    if _read_at(handle, pe_offset, 4) != b"PE\0\0":
        raise GameModError("The file is not a Windows program (no PE header)")
    coff = pe_offset + 4
    machine, section_count, _, _, _, optional_size, _ = struct.unpack(
        "<HHIIIHH", _read_at(handle, coff, 20)
    )
    bits = {MACHINE_I386: 32, MACHINE_AMD64: 64}.get(machine, 0)
    optional = coff + 20
    if optional_size < 2:
        return PeInfo(machine, bits)
    (magic,) = struct.unpack("<H", _read_at(handle, optional, 2))
    if magic == 0x10B:
        image_base_format, image_base_offset, directories_offset = "<I", 28, 96
    elif magic == 0x20B:
        image_base_format, image_base_offset, directories_offset = "<Q", 24, 112
    else:
        raise GameModError("The program has an unknown optional header")
    (image_base,) = struct.unpack(
        image_base_format,
        _read_at(handle, optional + image_base_offset, 8 if magic == 0x20B else 4),
    )
    (size_of_headers,) = struct.unpack("<I", _read_at(handle, optional + 60, 4))
    (directory_count,) = struct.unpack(
        "<I", _read_at(handle, optional + directories_offset - 4, 4)
    )
    directory_count = min(
        directory_count, 16, (optional_size - directories_offset) // 8
    )
    directories = [
        struct.unpack("<II", _read_at(handle, optional + directories_offset + 8 * i, 8))
        for i in range(max(directory_count, 0))
    ]
    sections = []
    table = optional + optional_size
    for index in range(min(section_count, _MAX_SECTIONS)):
        entry = _read_at(handle, table + 40 * index, 40)
        virtual_size, virtual_address, raw_size, raw_pointer = struct.unpack(
            "<IIII", entry[8:24]
        )
        sections.append(
            (virtual_address, max(virtual_size, raw_size), raw_pointer, raw_size)
        )

    def offset_of(rva: int) -> int | None:
        if 0 < rva < size_of_headers:
            return rva
        for address, size, pointer, raw_size in sections:
            if address <= rva < address + size and rva - address < raw_size:
                return pointer + rva - address
        return None

    names: list[str] = []
    if len(directories) > 1 and directories[1][0]:
        start = offset_of(directories[1][0])
        for index in range(_MAX_DESCRIPTORS if start is not None else 0):
            descriptor = _read_at(handle, start + 20 * index, 20)
            if descriptor == bytes(20):
                break
            (name_rva,) = struct.unpack("<I", descriptor[12:16])
            name_offset = offset_of(name_rva)
            if name_offset is not None:
                names.append(_read_name(handle, name_offset))
    if len(directories) > 13 and directories[13][0]:
        start = offset_of(directories[13][0])
        for index in range(_MAX_DESCRIPTORS if start is not None else 0):
            descriptor = _read_at(handle, start + 32 * index, 32)
            if descriptor == bytes(32):
                break
            attributes, name_rva = struct.unpack("<II", descriptor[:8])
            if not attributes & 1:
                # Old Visual C++ delay-load tables hold addresses, not RVAs.
                name_rva -= image_base
            name_offset = offset_of(name_rva) if name_rva > 0 else None
            if name_offset is not None:
                names.append(_read_name(handle, name_offset))
    unique = tuple(dict.fromkeys(name for name in names if name))
    return PeInfo(machine, bits, unique)


def describe_machine(info: PeInfo) -> str:
    if info.bits:
        return f"{info.bits}-bit"
    if info.machine == MACHINE_ARM64:
        return "ARM64"
    return f"machine type 0x{info.machine:04x}"


# --------------------------------------------------------------------------
# Graphics APIs


@dataclass(frozen=True, slots=True)
class GraphicsApi:
    id: str
    label: str
    # The DLL ReShade is installed as; "" when it is not installed as a DLL.
    proxy: str
    # ReShade compiles HLSL with d3dcompiler_47 for Direct3D. Wine's builtin
    # compiler cannot build many of the standard shaders.
    needs_d3dcompiler: bool


API_D3D8 = GraphicsApi("d3d8", "Direct3D 8", "d3d8", True)
API_D3D9 = GraphicsApi("d3d9", "Direct3D 9", "d3d9", True)
API_DXGI = GraphicsApi("dxgi", "Direct3D 10/11/12", "dxgi", True)
API_OPENGL = GraphicsApi("opengl", "OpenGL", "opengl32", False)
API_VULKAN = GraphicsApi("vulkan", "Vulkan", "", False)
# Most likely first when a program imports more than one.
GRAPHICS_APIS: tuple[GraphicsApi, ...] = (
    API_DXGI,
    API_D3D9,
    API_D3D8,
    API_OPENGL,
    API_VULKAN,
)
APIS_BY_ID = {api.id: api for api in GRAPHICS_APIS}
_IMPORT_APIS = {
    "d3d8.dll": API_D3D8,
    "d3d9.dll": API_D3D9,
    "d3d10.dll": API_DXGI,
    "d3d10_1.dll": API_DXGI,
    "d3d10core.dll": API_DXGI,
    "d3d11.dll": API_DXGI,
    "d3d12.dll": API_DXGI,
    "dxgi.dll": API_DXGI,
    "opengl32.dll": API_OPENGL,
    "vulkan-1.dll": API_VULKAN,
}
VULKAN_UNSUPPORTED = (
    "ReShade hooks Vulkan games through a Vulkan layer registered in the "
    "prefix, not through a DLL next to the game. That is not supported here."
)


def apis_from_imports(imports: Iterable[str]) -> list[GraphicsApi]:
    found = {_IMPORT_APIS[name] for name in imports if name in _IMPORT_APIS}
    return [api for api in GRAPHICS_APIS if api in found]


@dataclass(frozen=True, slots=True)
class ReShadeTarget:
    executable: Path
    info: PeInfo
    apis: tuple[GraphicsApi, ...]
    # Where the APIs were found: the executable, or UnityPlayer.dll.
    detected_from: str = ""

    @property
    def game_dir(self) -> Path:
        return self.executable.parent

    @property
    def suggested(self) -> GraphicsApi | None:
        return self.apis[0] if self.apis else None


def detect_reshade_target(executable: Path) -> ReShadeTarget:
    """Read the executable's bitness and the graphics APIs it imports.

    Unity's launcher executable imports no graphics API itself, and
    ``UnityPlayer.dll`` imports only OpenGL while it loads Direct3D 11, its
    default on Windows, at run time. So a Unity game suggests Direct3D 11.
    """
    info = read_pe_info(executable)
    apis = apis_from_imports(info.imports)
    detected_from = executable.name if apis else ""
    player = executable.parent / "UnityPlayer.dll"
    if not apis and player.is_file():
        try:
            player_apis = apis_from_imports(read_pe_info(player).imports)
        except GameModError:
            player_apis = []
        apis = [API_DXGI, *(api for api in player_apis if api is not API_DXGI)]
        detected_from = "UnityPlayer.dll; Unity defaults to Direct3D 11"
    return ReShadeTarget(executable, info, tuple(apis), detected_from)


# --------------------------------------------------------------------------
# Downloads


def default_game_mods_cache_dir() -> Path:
    return default_cache_dir().parent / "game-mods"


def reshade_shaders_dir(cache_dir: Path) -> Path:
    return cache_dir / "reshade-shaders"


def default_manifest_dir() -> Path:
    data_home = Path(
        os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share"
    )
    return data_home / "proton-launcher" / "game-mods"


def _check_cancel(cancel: CancelCheck | None) -> None:
    if cancel and cancel():
        raise InstallCancelled("The installation was cancelled")


def download_file(
    client: ReleaseClient,
    url: str,
    destination: Path,
    size: int = 0,
    expected: list[ExpectedHash] | None = None,
    progress: ProgressCallback | None = None,
    cancel: CancelCheck | None = None,
) -> tuple[str, ...]:
    """Stream ``url`` into ``destination``; return what verified it."""
    expected = expected or []
    hashers = {item.algorithm: hashlib.new(item.algorithm) for item in expected}
    with open(destination, "wb") as handle:
        client.download(url, handle, size, progress, cancel, hashers.values())
    if progress and expected:
        progress("verify", 0, 0)
    return tuple(verify_hashes(expected, hashers))


def fetch_page(client: ReleaseClient, url: str) -> str:
    try:
        return client.fetch_bytes(url, PAGE_LIMIT).decode("utf-8", errors="replace")
    except OSError as error:
        raise GameModError(f"Could not read {url}: {error}") from error


# --------------------------------------------------------------------------
# ReShade releases


@dataclass(frozen=True, slots=True)
class ReShadeRelease:
    version: str
    name: str
    url: str
    addon: bool


_RESHADE_LINK = re.compile(
    r"""href\s*=\s*["']([^"']*/downloads/(ReShade_Setup_(\d+(?:\.\d+)+)(_Addon)?\.exe))["']""",
    re.IGNORECASE,
)


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", version))


def parse_reshade_page(text: str, base_url: str = RESHADE_HOME) -> list[ReShadeRelease]:
    """Find the setup downloads linked from the reshade.me home page."""
    found: dict[str, ReShadeRelease] = {}
    for match in _RESHADE_LINK.finditer(text):
        href, name, version, addon = match.groups()
        url = urljoin(base_url, html.unescape(href))
        if not url.startswith("https://reshade.me/"):
            continue
        found.setdefault(name, ReShadeRelease(version, name, url, bool(addon)))
    return sorted(
        found.values(), key=lambda item: _version_key(item.version), reverse=True
    )


def pick_reshade_release(
    releases: Iterable[ReShadeRelease], addon: bool
) -> ReShadeRelease | None:
    return next((item for item in releases if item.addon == addon), None)


def fetch_reshade_release(client: ReleaseClient, addon: bool) -> ReShadeRelease:
    found = pick_reshade_release(
        parse_reshade_page(fetch_page(client, RESHADE_HOME)), addon
    )
    if found is None:
        raise GameModError(
            "reshade.me did not link a ReShade setup download"
            + (" with add-on support" if addon else "")
            + ". The page may have changed."
        )
    return found


def extract_reshade_dll(setup: Path, bits: int, destination: Path) -> None:
    """Copy ReShade32.dll or ReShade64.dll out of the setup's embedded zip."""
    if bits not in (32, 64):
        raise GameModError("ReShade needs a 32-bit or 64-bit x86 game")
    member = f"ReShade{bits}.dll"
    try:
        with zipfile.ZipFile(setup) as archive:
            try:
                info = archive.getinfo(member)
            except KeyError:
                raise GameModError(
                    f"The ReShade setup does not contain {member}"
                ) from None
            if info.file_size > MAX_DLL_BYTES:
                raise UnsafeArchiveError(f"{member} in the setup is unexpectedly large")
            with archive.open(info) as source, open(destination, "wb") as target:
                shutil.copyfileobj(source, target, HASH_CHUNK)
    except zipfile.BadZipFile as error:
        raise GameModError(
            f"The ReShade setup has no readable archive inside: {error}"
        ) from error
    info = read_pe_info(destination)
    if info.bits != bits:
        raise GameModError(f"{member} from the setup is not a {bits}-bit DLL")


def wine_path(path: Path) -> str:
    """The ``Z:`` path Wine gives a host path."""
    return "Z:" + str(path.absolute()).replace("/", "\\")


def reshade_ini(shader_root: Path | None) -> str:
    """A minimal ReShade.ini; ReShade fills in the rest on first start."""
    if shader_root is None:
        effects = ".\\reshade-shaders\\Shaders\\**"
        textures = ".\\reshade-shaders\\Textures\\**"
    else:
        effects = wine_path(shader_root / "Shaders") + "\\**"
        textures = wine_path(shader_root / "Textures") + "\\**"
    lines = [
        "[GENERAL]",
        f"EffectSearchPaths={effects}",
        f"TextureSearchPaths={textures}",
        "PresetPath=.\\ReShadePreset.ini",
        "",
    ]
    return "\r\n".join(lines)


def install_shaders(
    client: ReleaseClient,
    cache_dir: Path,
    progress: ProgressCallback | None = None,
    cancel: CancelCheck | None = None,
) -> Path:
    """Download the standard shaders into the shared cache; return their root."""
    target = reshade_shaders_dir(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=TEMP_PREFIX, dir=cache_dir))
    try:
        archive = work / "shaders.zip"
        download_file(client, SHADERS_URL, archive, progress=progress, cancel=cancel)
        extracted = work / "extracted"
        extracted.mkdir()
        files = safe_extract_zip(archive, extracted, cancel)
        root = extracted / SHADERS_FOLDER
        if not any(name.startswith(SHADERS_FOLDER + "/Shaders/") for name in files):
            raise GameModError("The shader archive has no Shaders folder")
        old = work / "old"
        if target.is_symlink():
            raise GameModError(f"{target} is a link; refusing to replace it")
        if target.exists():
            os.rename(target, old)
        os.rename(root, target)
        return target
    finally:
        shutil.rmtree(work, ignore_errors=True)


# --------------------------------------------------------------------------
# Zip extraction


def _zip_member_name(info: zipfile.ZipInfo) -> str:
    raw = info.filename
    if "\\" in raw:
        raise UnsafeArchiveError(f"The archive contains a backslash path: {raw}")
    if re.match(r"^[A-Za-z]:", raw):
        raise UnsafeArchiveError(f"The archive contains a drive path: {raw}")
    # Only the file type bits matter; zips made on Windows have none.
    kind = stat.S_IFMT(info.external_attr >> 16)
    if kind and kind not in {stat.S_IFREG, stat.S_IFDIR}:
        raise UnsafeArchiveError(f"The archive contains a link or special file: {raw}")
    return _member_path(raw)


def safe_extract_zip(
    archive: Path, destination: Path, cancel: CancelCheck | None = None
) -> list[str]:
    """Extract a zip into the empty ``destination``; return the file names.

    Absolute paths, drive letters, backslashes, ``..``, links, and special
    files are refused, and sizes are capped, before anything is written.
    """
    try:
        with zipfile.ZipFile(archive) as source:
            members = source.infolist()
            if len(members) > MAX_ARCHIVE_MEMBERS:
                raise UnsafeArchiveError("The archive has too many entries")
            if sum(item.file_size for item in members) > MAX_ARCHIVE_BYTES:
                raise UnsafeArchiveError("The archive is unexpectedly large")
            plan: list[tuple[zipfile.ZipInfo, str]] = []
            seen: set[str] = set()
            for item in members:
                name = _zip_member_name(item)
                if not name:
                    continue
                folded = name.casefold()
                if folded in seen:
                    raise UnsafeArchiveError(f"The archive repeats {name}")
                seen.add(folded)
                plan.append((item, name))
            if not plan:
                raise UnsafeArchiveError("The archive is empty")
            if any(destination.iterdir()):
                raise GameModError(f"{destination} is not empty")
            files: list[str] = []
            for item, name in plan:
                _check_cancel(cancel)
                path = destination / name
                if item.is_dir():
                    path.mkdir(parents=True, exist_ok=True)
                    continue
                path.parent.mkdir(parents=True, exist_ok=True)
                with source.open(item) as reader, open(path, "xb") as writer:
                    shutil.copyfileobj(reader, writer, HASH_CHUNK)
                files.append(name)
            return files
    except zipfile.BadZipFile as error:
        raise UnsafeArchiveError(f"The archive is not a valid zip: {error}") from error


# --------------------------------------------------------------------------
# Unity and BepInEx


@dataclass(frozen=True, slots=True)
class UnityGame:
    executable: Path
    data_dir: Path
    runtime: str  # "mono" or "il2cpp"
    bits: int

    @property
    def game_dir(self) -> Path:
        return self.executable.parent

    @property
    def bepinex_major(self) -> int:
        return 6 if self.runtime == "il2cpp" else 5

    @property
    def runtime_label(self) -> str:
        return "IL2CPP" if self.runtime == "il2cpp" else "Mono"


def _data_dirs(executable: Path) -> list[Path]:
    preferred = executable.parent / f"{executable.stem}_Data"
    others: list[Path] = []
    try:
        others = sorted(
            item
            for item in executable.parent.iterdir()
            if item.name.endswith("_Data") and item.is_dir() and item != preferred
        )
    except OSError:
        pass
    return ([preferred] if preferred.is_dir() else []) + others


def detect_unity(executable: Path) -> UnityGame:
    """Tell whether ``executable`` is a Unity game and which scripting backend.

    IL2CPP games ship ``GameAssembly.dll`` and ``<Game>_Data/il2cpp_data``;
    Mono games ship ``<Game>_Data/Managed`` (with a MonoBleedingEdge or Mono
    runtime). Raises :class:`GameModError` for anything else.
    """
    directory = executable.parent
    data_dirs = _data_dirs(executable)
    has_player = (directory / "UnityPlayer.dll").is_file()
    il2cpp = (directory / "GameAssembly.dll").is_file() or any(
        (item / "il2cpp_data").is_dir() for item in data_dirs
    )
    managed = [item for item in data_dirs if (item / "Managed").is_dir()]
    if not (has_player or il2cpp or managed) or not data_dirs:
        raise GameModError(
            f"{executable.name} is not a Unity game: there is no UnityPlayer.dll "
            "or <Game>_Data folder next to it. BepInEx only works with Unity "
            "games."
        )
    if il2cpp:
        runtime = "il2cpp"
        data_dir = next(
            (item for item in data_dirs if (item / "il2cpp_data").is_dir()),
            data_dirs[0],
        )
    elif managed:
        runtime = "mono"
        data_dir = managed[0]
    else:
        raise GameModError(
            f"{executable.name} looks like a Unity game, but neither "
            "<Game>_Data/Managed (Mono) nor il2cpp_data (IL2CPP) was found."
        )
    bits = read_pe_info(executable).bits
    if not bits and has_player:
        bits = read_pe_info(directory / "UnityPlayer.dll").bits
    if bits not in (32, 64):
        raise GameModError("BepInEx needs a 32-bit or 64-bit x86 Windows game")
    return UnityGame(executable, data_dir, runtime, bits)


def _arch(bits: int) -> str:
    return "x64" if bits == 64 else "x86"


def bepinex_source() -> BuildSource:
    return BuildSource(
        "game-mods-bepinex", "BepInEx", BEPINEX_OWNER, BEPINEX_REPO, (), ()
    )


def select_bepinex5_asset(
    releases: Iterable[Release], bits: int
) -> tuple[Release, ReleaseAsset] | None:
    """The newest stable BepInEx 5 release's Windows zip for ``bits``.

    Since 5.4.23 the zips are named ``BepInEx_win_x64_5.4.23.6.zip``; older
    ones were ``BepInEx_x64_5.4.22.0.zip``.
    """
    pattern = re.compile(
        rf"BepInEx_(?:win_)?{_arch(bits)}_5(?:\.\d+)+\.zip", re.IGNORECASE
    )
    for release in releases:
        if release.prerelease or release.draft:
            continue
        for asset in release.assets:
            if pattern.fullmatch(asset.name):
                return release, asset
    return None


@dataclass(frozen=True, slots=True)
class BleedingEdgeBuild:
    number: int
    name: str
    url: str

    @property
    def version(self) -> str:
        match = re.search(r"-(6\.[^-]+-be\.\d+\+[0-9a-f]+)\.zip$", self.name)
        return match.group(1) if match else self.name


_BE_LINK = re.compile(
    r"""href\s*=\s*["'](/projects/bepinex_be/(\d+)/([^"'/]+\.zip))["']""",
    re.IGNORECASE,
)


def parse_bepinex_be_page(
    text: str, bits: int, runtime: str = "il2cpp", base_url: str = BEPINEX_BE_URL
) -> BleedingEdgeBuild | None:
    """The newest bleeding-edge Unity build for ``runtime`` and ``bits``.

    Artifacts are named like
    ``BepInEx-Unity.IL2CPP-win-x64-6.0.0-be.793+dbc82f0.zip``.
    """
    flavour = "IL2CPP" if runtime == "il2cpp" else "Mono"
    wanted = re.compile(
        rf"BepInEx-Unity\.{flavour}-win-{_arch(bits)}-6\.[\w.+-]+\.zip", re.IGNORECASE
    )
    best: BleedingEdgeBuild | None = None
    for match in _BE_LINK.finditer(text):
        href, number, quoted = match.groups()
        name = unquote(html.unescape(quoted))
        if not wanted.fullmatch(name):
            continue
        build = BleedingEdgeBuild(
            int(number), name, urljoin(base_url, html.unescape(href))
        )
        if best is None or build.number > best.number:
            best = build
    return best


@dataclass(frozen=True, slots=True)
class BepInExDownload:
    version: str
    name: str
    url: str
    size: int = 0
    release: Release | None = None
    asset: ReleaseAsset | None = None
    source: str = ""


def fetch_bepinex(client: ReleaseClient, game: UnityGame) -> BepInExDownload:
    if game.runtime == "il2cpp":
        build = parse_bepinex_be_page(
            fetch_page(client, BEPINEX_BE_URL), game.bits, "il2cpp"
        )
        if build is None:
            raise GameModError(
                "No BepInEx 6 IL2CPP build for "
                f"{_arch(game.bits)} was found on builds.bepinex.dev"
            )
        return BepInExDownload(
            build.version, build.name, build.url, source="builds.bepinex.dev"
        )
    feed = client.fetch_releases(bepinex_source())
    found = select_bepinex5_asset(feed.releases, game.bits)
    if found is None:
        raise GameModError(
            f"No stable BepInEx 5 release for {_arch(game.bits)} was found on GitHub"
        )
    release, asset = found
    return BepInExDownload(
        release.tag.removeprefix("v"),
        asset.name,
        asset.url,
        asset.size,
        release,
        asset,
        "GitHub",
    )


# --------------------------------------------------------------------------
# DLL overrides


@dataclass(frozen=True, slots=True)
class OverrideChange:
    """One override this installer set, and the value it replaced."""

    mode: str
    # None when the profile had no override for the DLL.
    previous: str | None = None


def add_overrides(
    current: Mapping[str, str], wanted: Mapping[str, str]
) -> tuple[dict[str, str], dict[str, OverrideChange]]:
    """Add ``wanted`` to ``current``; return the result and what changed.

    Entries the profile already has with the same load order are left alone
    and not recorded, so uninstalling never removes them.
    """
    result = {
        normalize_name(name): normalize_mode(mode) for name, mode in current.items()
    }
    changes: dict[str, OverrideChange] = {}
    for raw, mode in wanted.items():
        name, mode = normalize_name(raw), normalize_mode(mode)
        if not name or result.get(name) == mode:
            continue
        changes[name] = OverrideChange(mode, result.get(name))
        result[name] = mode
    return result, changes


def remove_overrides(
    current: Mapping[str, str], changes: Mapping[str, OverrideChange]
) -> dict[str, str]:
    """Undo ``changes`` where the profile still has the value that was set."""
    result = {
        normalize_name(name): normalize_mode(mode) for name, mode in current.items()
    }
    for name, change in changes.items():
        if result.get(name) != change.mode:
            continue
        if change.previous is None:
            del result[name]
        else:
            result[name] = change.previous
    return result


# --------------------------------------------------------------------------
# Manifests


@dataclass(slots=True)
class InstalledFile:
    # Relative to the game folder, with forward slashes.
    path: str
    sha256: str
    # Relative to the component's backup folder; "" when nothing was there.
    backup: str = ""


@dataclass(slots=True)
class ComponentInstall:
    component: str
    game_dir: str
    version: str = ""
    installed_at: float = 0.0
    files: list[InstalledFile] = field(default_factory=list)
    # Folders this install created, relative to the game folder.
    directories: list[str] = field(default_factory=list)
    overrides: dict[str, OverrideChange] = field(default_factory=dict)
    profile_id: str = ""
    # ReShade: graphics API id; BepInEx: "mono" or "il2cpp".
    variant: str = ""
    complete: bool = False

    def to_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value["overrides"] = {
            name: {"mode": change.mode, "previous": change.previous}
            for name, change in self.overrides.items()
        }
        return value

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> ComponentInstall:
        files = [
            InstalledFile(
                str(item.get("path", "")),
                str(item.get("sha256", "")),
                str(item.get("backup", "")),
            )
            for item in value.get("files", [])
            if isinstance(item, dict) and item.get("path")
        ]
        overrides: dict[str, OverrideChange] = {}
        raw_overrides = value.get("overrides", {})
        if isinstance(raw_overrides, dict):
            for name, item in raw_overrides.items():
                if isinstance(item, dict) and isinstance(item.get("mode"), str):
                    previous = item.get("previous")
                    overrides[str(name)] = OverrideChange(
                        item["mode"], previous if isinstance(previous, str) else None
                    )
        installed_at = value.get("installed_at", 0.0)
        return cls(
            component=str(value.get("component", "")),
            game_dir=str(value.get("game_dir", "")),
            version=str(value.get("version", "")),
            installed_at=(
                float(installed_at)
                if isinstance(installed_at, int | float)
                and not isinstance(installed_at, bool)
                else 0.0
            ),
            files=files,
            directories=[str(item) for item in value.get("directories", []) if item],
            overrides=overrides,
            profile_id=str(value.get("profile_id", "")),
            variant=str(value.get("variant", "")),
            complete=bool(value.get("complete", False)),
        )


class ManifestStore:
    """Per-game manifests and backups under one data folder."""

    def __init__(self, root: Path | None = None):
        self.root = root or default_manifest_dir()

    def slot(self, game_key: str) -> Path:
        digest = hashlib.sha256(game_key.encode("utf-8")).hexdigest()[:20]
        return self.root / digest

    def backup_dir(self, game_key: str, component: str) -> Path:
        return self.slot(game_key) / "backups" / component

    def _path(self, game_key: str) -> Path:
        return self.slot(game_key) / MANIFEST_NAME

    def load(self, game_key: str) -> dict[str, ComponentInstall]:
        try:
            value = json.loads(self._path(game_key).read_text(encoding="utf-8"))
        except OSError, ValueError:
            return {}
        if not isinstance(value, dict) or value.get("game_key") != game_key:
            return {}
        components = value.get("components", {})
        if not isinstance(components, dict):
            return {}
        return {
            str(name): ComponentInstall.from_dict(item)
            for name, item in components.items()
            if isinstance(item, dict)
        }

    def get(self, game_key: str, component: str) -> ComponentInstall | None:
        return self.load(game_key).get(component)

    def put(self, game_key: str, install: ComponentInstall) -> None:
        components = self.load(game_key)
        components[install.component] = install
        self._write(game_key, components)

    def remove(self, game_key: str, component: str) -> None:
        components = self.load(game_key)
        if components.pop(component, None) is None:
            return
        if components:
            self._write(game_key, components)
            return
        self._path(game_key).unlink(missing_ok=True)
        try:
            self.slot(game_key).rmdir()
        except OSError:
            pass  # Backups of another component, or the folder is gone.

    def _write(self, game_key: str, components: dict[str, ComponentInstall]) -> None:
        path = self._path(game_key)
        value = {
            "version": MANIFEST_VERSION,
            "game_key": game_key,
            "components": {
                name: item.to_dict() for name, item in sorted(components.items())
            },
        }
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, temporary = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(value, handle, indent=2)
                os.replace(temporary, path)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
        except OSError as error:
            raise GameModError(
                f"Could not write the install record {path}: {error}"
            ) from error


# --------------------------------------------------------------------------
# Installing and removing files


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(HASH_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def _relative(name: str) -> PurePosixPath:
    path = PurePosixPath(name)
    if (
        not name
        or path.is_absolute()
        or "\\" in name
        or any(part in {"", ".", ".."} for part in path.parts)
    ):
        raise GameModError(f"Refusing to write outside the game folder: {name}")
    return path


def _match_case(
    game_dir: Path, relative: PurePosixPath, listings: dict[Path, dict[str, str]]
) -> PurePosixPath:
    """Use the spelling of names that already exist in the game folder.

    Wine looks files up case-insensitively, so writing ``dxgi.dll`` next to
    an existing ``DXGI.dll`` would leave two files Wine cannot tell apart.
    """
    current = game_dir
    parts: list[str] = []
    for part in relative.parts:
        if current not in listings:
            try:
                listings[current] = {
                    entry.name.casefold(): entry.name for entry in os.scandir(current)
                }
            except OSError:
                listings[current] = {}
        actual = listings[current].get(part.casefold(), part)
        parts.append(actual)
        current = current / actual
    return PurePosixPath(*parts)


def _lstat(path: Path) -> os.stat_result | None:
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def _check_no_links(game_dir: Path, relative: PurePosixPath) -> None:
    """Refuse when a folder between ``game_dir`` and ``relative`` is a link.

    A folder replaced by a link since the install would make an uninstall
    delete or overwrite files somewhere else, such as another copy of the
    game. A missing folder or a file in a folder's place is left for the
    caller to report as missing.
    """
    root = game_dir.resolve()
    current = game_dir
    for part in relative.parts[:-1]:
        current = current / part
        try:
            info = current.lstat()
        except OSError:
            return
        if stat.S_ISLNK(info.st_mode):
            raise GameModError(
                f"{current} is now a link; refusing to remove files through it"
            )
        if not stat.S_ISDIR(info.st_mode):
            return
    if not (game_dir / relative).parent.resolve().is_relative_to(root):
        raise GameModError(
            f"{game_dir / relative} is outside the game folder; refusing to "
            "remove it"
        )


def _ensure_directories(
    game_dir: Path, relative: PurePosixPath, created: list[str]
) -> Path:
    """Create the parents of ``relative``; refuse links on the way."""
    current = game_dir
    parts: list[str] = []
    for part in relative.parts[:-1]:
        parts.append(part)
        current = current / part
        info = _lstat(current)
        if info is None:
            current.mkdir()
            created.append("/".join(parts))
        elif stat.S_ISLNK(info.st_mode):
            raise GameModError(f"{current} is a link; refusing to write through it")
        elif not stat.S_ISDIR(info.st_mode):
            raise GameModError(f"{current} is a file, not a folder")
    return current / relative.name


def _copy_into_place(source: Path, target: Path) -> None:
    fd, temporary = tempfile.mkstemp(prefix=TEMP_PREFIX, dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as writer, open(source, "rb") as reader:
            shutil.copyfileobj(reader, writer, HASH_CHUNK)
        os.chmod(temporary, 0o644)
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _move(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.replace(source, target)
    except OSError:
        # Another file system: copy, then remove the original.
        shutil.copy2(source, target)
        source.unlink()


def install_files(
    store: ManifestStore,
    game_key: str,
    install: ComponentInstall,
    staged: Mapping[str, Path],
    cancel: CancelCheck | None = None,
) -> ComponentInstall:
    """Copy ``staged`` (relative name → file) into ``install.game_dir``.

    Existing files are moved into the backup folder first. The manifest is
    written before the first change, so an interrupted install can still be
    uninstalled, and a failure or cancellation rolls everything back.
    """
    game_dir = Path(install.game_dir)
    if not game_dir.is_dir() or game_dir.is_symlink():
        raise GameModError(f"{game_dir} is not a folder")
    backup_root = store.backup_dir(game_key, install.component)
    if backup_root.exists() and any(backup_root.rglob("*")):
        raise GameModError(
            f"An earlier {COMPONENT_NAMES[install.component]} backup still exists "
            f"in {backup_root}. Uninstall first, or move that folder away."
        )
    plan: list[tuple[PurePosixPath, Path, str]] = []
    seen: set[str] = set()
    listings: dict[Path, dict[str, str]] = {}
    for name, source in sorted(staged.items()):
        relative = _match_case(game_dir, _relative(name), listings)
        if relative.as_posix().casefold() in seen:
            raise GameModError(f"{name} is listed twice")
        seen.add(relative.as_posix().casefold())
        plan.append((relative, source, file_sha256(source)))
    install.files = []
    install.directories = []
    install.complete = False
    for relative, _source, digest in plan:
        target = game_dir / relative
        info = _lstat(target)
        backup = ""
        if info is not None:
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                raise GameModError(
                    f"{target} exists and is not a regular file; refusing to "
                    "replace it"
                )
            backup = relative.as_posix()
        install.files.append(InstalledFile(relative.as_posix(), digest, backup))
    install.installed_at = time.time()
    store.put(game_key, install)
    written: list[tuple[Path, InstalledFile]] = []
    try:
        for (relative, source, _digest), record in zip(
            plan, install.files, strict=True
        ):
            _check_cancel(cancel)
            target = _ensure_directories(game_dir, relative, install.directories)
            if record.backup:
                _move(target, backup_root / record.backup)
            written.append((target, record))
            _copy_into_place(source, target)
        install.complete = True
        store.put(game_key, install)
        return install
    except BaseException:
        for target, record in reversed(written):
            target.unlink(missing_ok=True)
            if record.backup:
                backup = backup_root / record.backup
                if backup.is_file():
                    _move(backup, target)
        _remove_empty_directories(game_dir, install.directories)
        shutil.rmtree(backup_root, ignore_errors=True)
        store.remove(game_key, install.component)
        raise


def _remove_empty_directories(game_dir: Path, directories: Iterable[str]) -> list[str]:
    """Remove the given folders when empty, deepest first; return the rest."""
    kept: list[str] = []
    for name in sorted(
        set(directories), key=lambda item: item.count("/"), reverse=True
    ):
        path = game_dir / name
        info = _lstat(path)
        if info is None:
            continue
        if not stat.S_ISDIR(info.st_mode):
            continue
        try:
            path.rmdir()
        except OSError:
            kept.append(name)
    return kept


@dataclass(slots=True)
class UninstallResult:
    component: str
    removed: list[str] = field(default_factory=list)
    restored: list[str] = field(default_factory=list)
    # Changed since the install, so left in place (unless forced).
    modified: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    # Folders left because they hold files the install did not write.
    kept_directories: list[str] = field(default_factory=list)
    overrides: dict[str, OverrideChange] = field(default_factory=dict)
    profile_id: str = ""
    # True when the manifest entry is gone; False when modified files remain.
    finished: bool = True


_INTACT = "intact"
_MODIFIED = "modified"
_NOT_A_FILE = "not a file"
_MISSING = "missing"


def _inspect_install(
    install: ComponentInstall,
) -> tuple[Path, list[tuple[InstalledFile, str]]]:
    """Check an install's files without changing anything.

    Returns the game folder and each file's state: intact, modified, not a
    regular file any more, or missing. A link anywhere on the way fails.
    """
    game_dir = Path(install.game_dir)
    if game_dir.is_symlink():
        raise GameModError(
            f"The game folder {game_dir} is now a link; refusing to remove "
            "files through it"
        )
    if not game_dir.is_dir():
        raise GameModError(
            f"The game folder {game_dir} does not exist. Is its drive mounted?"
        )
    # Check every path first so a link anywhere changes nothing at all.
    for name in [record.path for record in install.files] + list(install.directories):
        _check_no_links(game_dir, _relative(name))
    states: list[tuple[InstalledFile, str]] = []
    for record in install.files:
        target = game_dir / _relative(record.path)
        info = _lstat(target)
        if info is None:
            state = _MISSING
        elif not stat.S_ISREG(info.st_mode):
            state = _NOT_A_FILE
        elif file_sha256(target) != record.sha256:
            state = _MODIFIED
        else:
            state = _INTACT
        states.append((record, state))
    return game_dir, states


def uninstall_component(
    store: ManifestStore,
    game_key: str,
    component: str,
    remove_modified: bool = False,
) -> UninstallResult:
    """Remove the files an install wrote and restore what they replaced.

    A file whose content changed since it was installed is left in place,
    with its backup, unless ``remove_modified`` is set; the manifest then
    keeps only those files so a later uninstall can finish the job.
    """
    install = store.get(game_key, component)
    if install is None:
        raise GameModError(
            f"{COMPONENT_NAMES.get(component, component)} is not installed"
        )
    game_dir, states = _inspect_install(install)
    backup_root = store.backup_dir(game_key, component)
    result = UninstallResult(component, profile_id=install.profile_id)
    remaining: list[InstalledFile] = []
    for record, state in states:
        relative = _relative(record.path)
        target = game_dir / relative
        backup = backup_root / record.backup if record.backup else None
        if state == _MISSING:
            result.missing.append(record.path)
        elif state == _NOT_A_FILE:
            result.modified.append(record.path)
            remaining.append(record)
            continue
        elif state == _MODIFIED:
            result.modified.append(record.path)
            if not remove_modified:
                remaining.append(record)
                continue
            target.unlink()
            result.removed.append(record.path)
        else:
            target.unlink()
            result.removed.append(record.path)
        if backup is not None and backup.is_file():
            _ensure_directories(game_dir, relative, [])
            _move(backup, target)
            result.restored.append(record.path)
    result.kept_directories = _remove_empty_directories(game_dir, install.directories)
    result.overrides = dict(install.overrides)
    if remaining:
        install.files = remaining
        install.overrides = {}
        install.complete = False
        store.put(game_key, install)
        result.finished = False
    else:
        shutil.rmtree(backup_root, ignore_errors=True)
        store.remove(game_key, component)
    return result


# --------------------------------------------------------------------------
# Prefix checks


def native_d3dcompiler_installed(prefix: Path, bits: int) -> bool:
    """Whether the prefix has Microsoft's d3dcompiler_47.dll for ``bits``.

    Wine's own copy is a builtin (it contains "Wine builtin DLL") or a link
    into the Proton build.
    """
    windows = prefix / "pfx" / "drive_c" / "windows"
    folder = "system32" if bits == 64 else "syswow64"
    path = windows / folder / "d3dcompiler_47.dll"
    if bits == 32 and not (windows / "syswow64").is_dir():
        path = windows / "system32" / "d3dcompiler_47.dll"
    try:
        if path.is_symlink() or not path.is_file():
            return False
        with open(path, "rb") as handle:
            head = handle.read(4096)
    except OSError:
        return False
    return b"Wine builtin DLL" not in head and b"Wine placeholder DLL" not in head


# --------------------------------------------------------------------------
# Whole installs


@dataclass(frozen=True, slots=True)
class InstallOutcome:
    install: ComponentInstall
    # Overrides to add to the profile (DLL name → load order).
    wanted_overrides: dict[str, str]
    # Overrides of the install this one replaced, to undo first.
    replaced_overrides: dict[str, OverrideChange]
    verified_by: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    needs_d3dcompiler: bool = False


def _changed_files_error(component: str, paths: Iterable[str]) -> GameModError:
    return GameModError(
        f"The installed {COMPONENT_NAMES[component]} files below were changed "
        "since they were installed, so they were left in place. Uninstall "
        "and choose to remove them, then install again:\n" + "\n".join(paths)
    )


def _replace_and_install(
    store: ManifestStore,
    game_key: str,
    install: ComponentInstall,
    staged: Mapping[str, Path],
    work: Path,
    cancel: CancelCheck | None,
) -> dict[str, OverrideChange]:
    """Install ``staged``, replacing an earlier install of the component.

    Every file of the earlier install is checked before anything changes, so
    a changed file refuses the update with the earlier install untouched.
    Copies of its files wait in ``work`` until the new install is complete;
    when that fails, the earlier install is put back. Returns the earlier
    install's overrides, for the caller to undo.
    """
    component = install.component
    previous = store.get(game_key, component)
    if previous is None:
        install_files(store, game_key, install, staged, cancel)
        return {}
    game_dir, states = _inspect_install(previous)
    changed = [
        record.path for record, state in states if state in (_MODIFIED, _NOT_A_FILE)
    ]
    if changed:
        raise _changed_files_error(component, changed)
    saved: dict[str, Path] = {}
    saved_root = Path(tempfile.mkdtemp(prefix="previous-", dir=work))
    for record, state in states:
        if state == _INTACT:
            copy = saved_root / _relative(record.path)
            copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(game_dir / record.path, copy)
            saved[record.path] = copy
    result = uninstall_component(store, game_key, component)
    if not result.finished:
        # A file changed after the check above.
        raise _changed_files_error(component, result.modified)
    try:
        install_files(store, game_key, install, staged, cancel)
    except BaseException as error:
        _restore_previous(store, game_key, previous, saved, error)
        raise
    return result.overrides


def _restore_previous(
    store: ManifestStore,
    game_key: str,
    previous: ComponentInstall,
    saved: Mapping[str, Path],
    error: BaseException,
) -> None:
    """Reinstall the copies of an earlier install after an update failed."""
    restored = ComponentInstall(
        previous.component,
        previous.game_dir,
        previous.version,
        overrides=dict(previous.overrides),
        profile_id=previous.profile_id,
        variant=previous.variant,
    )
    try:
        install_files(store, game_key, restored, saved)
        restored.installed_at = previous.installed_at
        restored.complete = previous.complete
        store.put(game_key, restored)
    except Exception as restore_error:
        raise GameModError(
            f"{error}\n\nThe earlier {COMPONENT_NAMES[previous.component]} could "
            f"not be put back either: {restore_error}"
        ) from error


def install_reshade(
    store: ManifestStore,
    game_key: str,
    profile_id: str,
    target: ReShadeTarget,
    api: GraphicsApi,
    client: ReleaseClient,
    cache_dir: Path,
    addon: bool = False,
    shaders: bool = True,
    progress: ProgressCallback | None = None,
    cancel: CancelCheck | None = None,
) -> InstallOutcome:
    if not api.proxy:
        raise GameModError(VULKAN_UNSUPPORTED)
    bits = target.info.bits
    if bits not in (32, 64):
        raise GameModError(
            f"{target.executable.name} is a {describe_machine(target.info)} "
            "program; ReShade supports 32-bit and 64-bit x86 games."
        )
    release = fetch_reshade_release(client, addon)
    shader_root: Path | None = None
    cache_dir.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=TEMP_PREFIX, dir=cache_dir))
    try:
        setup = work / release.name
        download_file(client, release.url, setup, progress=progress, cancel=cancel)
        _check_cancel(cancel)
        if progress:
            progress("extract", 0, 0)
        dll = work / f"{api.proxy}.dll"
        extract_reshade_dll(setup, bits, dll)
        if shaders:
            shader_root = install_shaders(client, cache_dir, progress, cancel)
        ini = work / "ReShade.ini"
        ini.write_text(reshade_ini(shader_root), encoding="utf-8", newline="")
        _check_cancel(cancel)
        install = ComponentInstall(
            RESHADE,
            str(target.game_dir),
            release.version + (" (add-on support)" if addon else ""),
            profile_id=profile_id,
            variant=api.id,
        )
        if progress:
            progress("install", 0, 0)
        replaced = _replace_and_install(
            store,
            game_key,
            install,
            {f"{api.proxy}.dll": dll, "ReShade.ini": ini},
            work,
            cancel,
        )
    finally:
        shutil.rmtree(work, ignore_errors=True)
    notes = [
        f"Installed ReShade {release.version} as {api.proxy}.dll in {target.game_dir}.",
        "ReShade publishes no checksum, so the download was not verified.",
    ]
    if shader_root is not None:
        notes.append(f"Shaders: {shader_root}")
    notes.append("Press Home in the game to open ReShade.")
    return InstallOutcome(
        install,
        {api.proxy: "n,b"},
        replaced,
        (),
        tuple(notes),
        api.needs_d3dcompiler,
    )


def install_bepinex(
    store: ManifestStore,
    game_key: str,
    profile_id: str,
    game: UnityGame,
    client: ReleaseClient,
    cache_dir: Path,
    progress: ProgressCallback | None = None,
    cancel: CancelCheck | None = None,
) -> InstallOutcome:
    download = fetch_bepinex(client, game)
    cache_dir.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=TEMP_PREFIX, dir=cache_dir))
    try:
        archive = work / "bepinex.zip"
        expected = (
            expected_hashes(download.release, download.asset, client)
            if download.release is not None and download.asset is not None
            else []
        )
        verified = download_file(
            client,
            download.url,
            archive,
            download.size,
            expected,
            progress,
            cancel,
        )
        if progress:
            progress("extract", 0, 0)
        extracted = work / "extracted"
        extracted.mkdir()
        files = safe_extract_zip(archive, extracted, cancel)
        if "winhttp.dll" not in {name.casefold() for name in files}:
            raise GameModError(f"{download.name} does not contain winhttp.dll")
        _check_cancel(cancel)
        install = ComponentInstall(
            BEPINEX,
            str(game.game_dir),
            download.version,
            profile_id=profile_id,
            variant=game.runtime,
        )
        if progress:
            progress("install", 0, 0)
        replaced = _replace_and_install(
            store,
            game_key,
            install,
            {name: extracted / name for name in files},
            work,
            cancel,
        )
    finally:
        shutil.rmtree(work, ignore_errors=True)
    notes = [
        f"Installed BepInEx {download.version} ({game.runtime_label}, "
        f"{_arch(game.bits)}) in {game.game_dir}.",
        (
            "Verified by " + ", ".join(verified) + "."
            if verified
            else f"{download.source} publishes no checksum for this build, so "
            "it was not verified."
        ),
        "Start the game once so BepInEx creates its config and plugins folders.",
    ]
    if game.runtime == "il2cpp":
        notes.append(
            "The first start of an IL2CPP game with BepInEx takes several "
            "minutes while it generates interop assemblies."
        )
    return InstallOutcome(
        install, {"winhttp": "n,b"}, replaced, verified, tuple(notes), False
    )


def summarize_uninstall(result: UninstallResult) -> str:
    name = COMPONENT_NAMES.get(result.component, result.component)
    lines = [f"Removed {len(result.removed)} {name} file(s)."]
    if result.restored:
        lines.append("Restored the original " + ", ".join(result.restored) + ".")
    if result.missing:
        lines.append(f"{len(result.missing)} file(s) were already gone.")
    if result.modified and not result.finished:
        lines.append(
            "These files changed since they were installed and were left in "
            "place:\n  " + "\n  ".join(result.modified)
        )
    if result.kept_directories:
        lines.append(
            "These folders hold other files (logs, settings, or plugins) and "
            "were kept:\n  " + "\n  ".join(result.kept_directories)
        )
    return "\n".join(lines)


def describe_install(install: ComponentInstall) -> str:
    name = COMPONENT_NAMES.get(install.component, install.component)
    detail = install.version or "version unknown"
    if install.component == RESHADE and install.variant in APIS_BY_ID:
        api = APIS_BY_ID[install.variant]
        detail += f", {api.label} as {api.proxy}.dll"
    elif install.component == BEPINEX and install.variant:
        detail += ", IL2CPP" if install.variant == "il2cpp" else ", Mono"
    state = "" if install.complete else " (incomplete)"
    return f"{name} {detail}{state}"
