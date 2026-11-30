# SPDX-License-Identifier: GPL-3.0-only
"""Find drop-in DLL mods (ReShade, ASI loaders, BepInEx, ...) in a game folder.

Windows loads a DLL from the executable's folder before the system copy, so
mods install themselves as ``dxgi.dll``, ``dinput8.dll``, ``winhttp.dll`` and
similar. Under Wine the builtin DLL wins unless ``WINEDLLOVERRIDES`` asks for
the native one, which is why these mods need an ``n,b`` override.

Proton installs DXVK and VKD3D-Proton into the prefix's system folders, not
the game folder, so a graphics DLL next to the game is almost always a mod;
findings still say "probably". The scan reads directory listings only (no
file contents) and goes at most two folder levels below each root. Run it off
the GUI thread: game folders can sit on slow or sleeping drives.
"""

from __future__ import annotations

import os
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

DROPIN_DLLS = (
    "dxgi",
    "d3d8",
    "d3d9",
    "d3d10core",
    "d3d11",
    "d3d12",
    "dinput8",
    "version",
    "winmm",
    "winhttp",
    "dbghelp",
    "xinput1_3",
    "xinput1_4",
    "opengl32",
)
# DLLs some games ship themselves, so a bare copy is weaker evidence of a mod.
SOMETIMES_SHIPPED = frozenset({"dbghelp", "xinput1_3", "xinput1_4", "d3d8", "d3d9"})
RESHADE_DLLS = ("dxgi", "d3d9", "d3d11", "d3d12", "opengl32", "d3d8", "d3d10core")
ASI_LOADER_DLLS = (
    "dinput8",
    "version",
    "winmm",
    "winhttp",
    "dxgi",
    "d3d9",
    "d3d11",
    "xinput1_3",
    "xinput1_4",
    "d3d8",
)
SPECIAL_K_DLLS = ("dxgi", "d3d11", "d3d9", "d3d12", "opengl32", "dinput8", "d3d8")
BEPINEX_DLLS = ("winhttp", "version", "winmm")
MAX_DEPTH = 2
# Stop listing a tree after this many entries (a huge asset folder).
MAX_ENTRIES = 20000


@dataclass(frozen=True, slots=True)
class DropInFinding:
    """One detected mod or loose DLL.

    ``dll`` is the normalised DLL name to override (empty for a note-only
    finding such as a script extender) and ``mode`` the suggested load order.
    """

    kind: str
    reason: str
    folder: Path
    dll: str = ""
    mode: str = "n,b"
    files: tuple[str, ...] = ()

    @property
    def actionable(self) -> bool:
        return bool(self.dll)


@dataclass(slots=True)
class _Folder:
    path: Path
    files: dict[str, str] = field(default_factory=dict)  # lower name → name
    dirs: dict[str, str] = field(default_factory=dict)

    def has_file(self, name: str) -> str:
        return self.files.get(name.lower(), "")

    def has_dir(self, name: str) -> str:
        return self.dirs.get(name.lower(), "")

    def matching(self, prefix: str = "", suffix: str = "") -> list[str]:
        return sorted(
            original
            for lower, original in self.files.items()
            if lower.startswith(prefix) and lower.endswith(suffix)
        )

    def dll(self, name: str) -> str:
        return self.has_file(f"{name}.dll")

    @property
    def has_executable(self) -> bool:
        return any(name.endswith(".exe") for name in self.files)


def _list_folder(path: Path) -> _Folder | None:
    folder = _Folder(path)
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                try:
                    is_dir = entry.is_dir(follow_symlinks=True)
                except OSError:
                    continue
                target = folder.dirs if is_dir else folder.files
                target[entry.name.lower()] = entry.name
    except OSError:
        return None
    return folder


def _walk(root: Path, max_depth: int, budget: list[int]) -> list[tuple[int, _Folder]]:
    """Breadth-first listing of ``root`` and folders up to ``max_depth`` below."""
    result: list[tuple[int, _Folder]] = []
    queue: list[tuple[int, Path]] = [(0, root)]
    seen: set[Path] = set()
    while queue and budget[0] > 0:
        depth, path = queue.pop(0)
        try:
            key = path.resolve(strict=True)
        except OSError:
            continue
        if key in seen:
            continue
        seen.add(key)
        folder = _list_folder(path)
        if folder is None:
            continue
        budget[0] -= len(folder.files) + len(folder.dirs)
        result.append((depth, folder))
        if depth < max_depth:
            queue.extend(
                (depth + 1, path / name) for name in sorted(folder.dirs.values())
            )
    return result


def _first_dll(folder: _Folder, candidates: Iterable[str]) -> str:
    return next((name for name in candidates if folder.dll(name)), "")


def _list_names(names: list[str], limit: int = 3) -> str:
    shown = ", ".join(names[:limit])
    extra = len(names) - limit
    return f"{shown} and {extra} more" if extra > 0 else shown


def _folder_findings(
    folder: _Folder, near_game: bool, listed: dict[Path, _Folder]
) -> list[DropInFinding]:
    """Findings for one folder; ``near_game`` marks the executable or root.

    ``listed`` holds the other scanned folders by path, for looking into
    subfolders such as ``scripts/``.
    """
    findings: list[DropInFinding] = []
    claimed: set[str] = set()

    def add(kind: str, reason: str, dll: str, files: Iterable[str]) -> None:
        claimed.add(dll)
        findings.append(
            DropInFinding(kind, reason, folder.path, dll, "n,b", tuple(files))
        )

    # ReShade: ReShade.ini / reshade-shaders next to its renamed DLL.
    reshade_marker = (
        folder.has_file("reshade.ini")
        or folder.has_dir("reshade-shaders")
        or next(iter(folder.matching("reshade", ".ini")), "")
    )
    if reshade_marker:
        dll = _first_dll(folder, RESHADE_DLLS)
        if dll:
            add(
                "reshade",
                f"ReShade found: {folder.dll(dll)} + {reshade_marker}",
                dll,
                (folder.dll(dll), reshade_marker),
            )
        else:
            findings.append(
                DropInFinding(
                    "reshade",
                    f"ReShade files found ({reshade_marker}) but no ReShade DLL "
                    "next to them",
                    folder.path,
                    "",
                    "",
                    (reshade_marker,),
                )
            )

    # Special K installed locally: SpecialK*.ini or SpecialK64.dll renamed.
    special_k = folder.matching("specialk", ".ini")
    if special_k:
        dll = _first_dll(
            folder, (name for name in SPECIAL_K_DLLS if name not in claimed)
        )
        if dll:
            add(
                "specialk",
                f"Special K found: {folder.dll(dll)} + {special_k[0]}",
                dll,
                (folder.dll(dll), special_k[0]),
            )

    # BepInEx: BepInEx/ folder or doorstop_config.ini, loaded by winhttp.dll.
    bepinex = folder.has_file("doorstop_config.ini") or (
        f"{folder.has_dir('bepinex')}/" if folder.has_dir("bepinex") else ""
    )
    if bepinex:
        dll = _first_dll(folder, BEPINEX_DLLS) or "winhttp"
        present = folder.dll(dll)
        add(
            "bepinex",
            f"BepInEx found: {present or 'winhttp.dll (missing)'} + {bepinex}",
            dll,
            tuple(item for item in (present, bepinex) if item),
        )

    # ASI loaders: *.asi plugins here or in scripts/ or plugins/.
    asi = folder.matching(suffix=".asi")
    for name in ("scripts", "plugins"):
        subfolder = folder.has_dir(name)
        child = listed.get(folder.path / subfolder) if subfolder else None
        if child is not None:
            asi += [f"{subfolder}/{item}" for item in child.matching(suffix=".asi")]
    if asi:
        dll = _first_dll(
            folder, (name for name in ASI_LOADER_DLLS if name not in claimed)
        )
        if dll:
            marker = f"{len(asi)} .asi plugin{'s' if len(asi) != 1 else ''}"
            add(
                "asi",
                f"ASI loader found: {folder.dll(dll)} + {marker}",
                dll,
                (folder.dll(dll), *asi),
            )

    # Script extenders start through their own loader; no override needed.
    for loader in folder.matching(suffix="_loader.exe"):
        findings.append(
            DropInFinding(
                "extender",
                f"Script extender found: {loader}. Launch it instead of the "
                "game executable; it needs no DLL override",
                folder.path,
                "",
                "",
                (loader,),
            )
        )

    # Any other drop-in DLL beside the game.
    if near_game or folder.has_executable:
        for name in DROPIN_DLLS:
            if name in claimed or not folder.dll(name):
                continue
            likelihood = "may be" if name in SOMETIMES_SHIPPED else "probably"
            findings.append(
                DropInFinding(
                    "dll",
                    f"{folder.dll(name)} next to the game {likelihood} a mod "
                    "(Proton keeps DXVK and system DLLs in the prefix, not the "
                    "game folder)",
                    folder.path,
                    name,
                    "n,b",
                    (folder.dll(name),),
                )
            )
    return findings


def scan_game_folder(
    executable: Path | None,
    install_root: Path | None,
    max_depth: int = MAX_DEPTH,
) -> list[DropInFinding]:
    """Scan the executable's folder and the install root for drop-in mods.

    Each root is listed together with folders up to ``max_depth`` levels below
    it. Loose DLLs are only reported in the roots themselves and in folders
    that contain an ``.exe``; mod markers are reported anywhere in range.
    """
    roots: list[Path] = []
    for candidate in (
        executable.parent if executable is not None else None,
        install_root,
    ):
        if candidate is None or not candidate.is_dir():
            continue
        if candidate not in roots:
            roots.append(candidate)
    budget = [MAX_ENTRIES]
    walked: list[tuple[int, _Folder]] = []
    seen_folders: set[Path] = set()
    for root in roots:
        for depth, folder in _walk(root, max_depth, budget):
            try:
                key = folder.path.resolve(strict=True)
            except OSError:
                continue
            if key in seen_folders:
                continue
            seen_folders.add(key)
            walked.append((depth, folder))
    listed = {folder.path: folder for _depth, folder in walked}
    findings: list[DropInFinding] = []
    for depth, folder in walked:
        findings.extend(_folder_findings(folder, depth == 0, listed))
    return findings


def suggested_overrides(findings: Iterable[DropInFinding]) -> dict[str, str]:
    """DLL → load order for every actionable finding."""
    return {finding.dll: finding.mode for finding in findings if finding.actionable}
