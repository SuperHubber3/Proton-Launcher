# SPDX-License-Identifier: GPL-3.0-only
"""Winetricks, protontricks and wineserver commands for a game's prefix."""

from __future__ import annotations

import re
import shlex
import shutil
from pathlib import Path

from .models import GameEntry, LaunchSpec
from .runner import process_environment
from .util import expanded_path

VERB = re.compile(r"^[A-Za-z0-9_.=+-]+$")
COMMON_VERBS = (
    ("vcrun2022", "Visual C++ 2015–2022 runtime"),
    ("d3dcompiler_47", "Direct3D shader compiler"),
    ("dotnet48", ".NET Framework 4.8"),
    ("dotnetdesktop8", ".NET 8 Desktop Runtime"),
    ("xact", "XACT audio"),
    ("corefonts", "Microsoft core fonts"),
    ("mfc140", "MFC 14 runtime"),
    ("physx", "NVIDIA PhysX"),
    ("vcrun2010", "Visual C++ 2010 runtime"),
    ("win10", "Report Windows 10 to programs"),
)


def proton_wine_directory(proton_launcher: str | Path) -> Path:
    """The bin directory holding the Proton build's wine and wineserver."""
    root = expanded_path(proton_launcher).parent
    for name in ("files", "dist"):
        candidate = root / name / "bin"
        if (candidate / "wine").is_file():
            return candidate
    raise ValueError(f"This Proton build has no bundled Wine: {root}")


def wine_dll_path(wine_bin: Path) -> list[Path]:
    """The WINEDLLPATH entries Proton's own script sets for this build.

    Current builds keep everything in files/lib/{vkd3d,wine} (Wine finds the
    x86_64-windows and i386-windows subfolders itself); older ones split
    64-bit libraries into lib64/.
    """
    files = wine_bin.parent
    return [
        files / lib / name
        for name in ("vkd3d", "wine")
        for lib in ("lib64", "lib", "lib32")
        if (files / lib / name).is_dir()
    ]


def winetricks_program(proton_launcher: str | Path = "") -> str:
    program = shutil.which("winetricks")
    if program:
        return program
    if proton_launcher:
        # GE-Proton and its derivatives ship a copy for protonfixes.
        bundled = expanded_path(proton_launcher).parent / "protonfixes" / "winetricks"
        if bundled.is_file():
            return str(bundled)
    raise ValueError("winetricks is not installed")


def parse_verbs(text: str) -> list[str]:
    verbs = shlex.split(text)
    invalid = [verb for verb in verbs if not VERB.match(verb)]
    if invalid:
        raise ValueError("Invalid winetricks verb: " + ", ".join(invalid))
    return verbs


def _wine_environment(proton_launcher: str | Path, prefix: Path) -> dict[str, str]:
    wine_bin = proton_wine_directory(proton_launcher)
    wine_prefix = prefix / "pfx"
    if not (wine_prefix / "system.reg").is_file():
        raise ValueError(
            "The prefix has not been created yet; launch the game once first"
        )
    environment = process_environment()
    environment.update(
        {
            "WINEPREFIX": str(wine_prefix),
            "WINE": str(wine_bin / "wine"),
            "WINELOADER": str(wine_bin / "wine"),
            "WINESERVER": str(wine_bin / "wineserver"),
            "WINEDLLPATH": ":".join(str(path) for path in wine_dll_path(wine_bin)),
            "PATH": f"{wine_bin}:{environment.get('PATH', '')}",
            "WINEDEBUG": environment.get("WINEDEBUG", "-all"),
        }
    )
    if not environment["WINEDLLPATH"]:
        environment.pop("WINEDLLPATH")
    return environment


def build_winetricks_spec(
    proton_launcher: str | Path, prefix: Path, verbs: list[str] | None = None
) -> LaunchSpec:
    """Open the winetricks GUI, or install ``verbs`` unattended."""
    environment = _wine_environment(proton_launcher, prefix)
    program = winetricks_program(proton_launcher)
    arguments = ["--unattended", *verbs] if verbs else ["--gui"]
    return LaunchSpec(program, arguments, environment, str(prefix))


def build_protontricks_spec(game: GameEntry, verbs: list[str] | None = None):
    """Protontricks uses the Proton version Steam assigned to the game."""
    if game.source.value != "steam":
        raise ValueError("Protontricks only works with Steam games")
    program = shutil.which("protontricks")
    if not program:
        raise ValueError("protontricks is not installed")
    # Options after the app ID go to winetricks; "--gui" there opens its GUI.
    arguments = ["--no-term", str(game.app_id)]
    arguments.extend(["--unattended", *verbs] if verbs else ["--gui"])
    return LaunchSpec(program, arguments, process_environment(), str(Path.home()))


def build_wineserver_kill_spec(proton_launcher: str | Path, prefix: Path) -> LaunchSpec:
    environment = _wine_environment(proton_launcher, prefix)
    wineserver = environment["WINESERVER"]
    return LaunchSpec(wineserver, ["-k"], environment, str(prefix))
