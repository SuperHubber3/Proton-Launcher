# SPDX-License-Identifier: GPL-3.0-only
"""Write per-game .desktop files that launch through Proton Launcher."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
from pathlib import Path

from . import resources
from .artwork import game_artwork
from .models import GameEntry

PROJECT_ROOT = resources.CHECKOUT_ROOT
APP_ICON = resources.data_path("assets", "proton-launcher.svg")
FILE_PREFIX = "proton-launcher-game-"
MARKER = "X-Proton-Launcher-Game"


def applications_dir() -> Path:
    base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return base / "applications"


def desktop_dir() -> Path | None:
    """The XDG desktop folder, when the session has one."""
    try:
        result = subprocess.run(
            ["xdg-user-dir", "DESKTOP"],
            capture_output=True,
            text=True,
            check=False,
            timeout=2,
        )
        value = result.stdout.strip()
    except OSError, subprocess.TimeoutExpired:
        value = ""
    path = Path(value) if value else Path.home() / "Desktop"
    return path if path.is_dir() and path != Path.home() else None


def entry_file_name(game: GameEntry) -> str:
    digest = hashlib.sha1(game.key.encode()).hexdigest()[:10]
    slug = re.sub(r"[^a-z0-9]+", "-", game.name.casefold()).strip("-")[:40]
    return f"{FILE_PREFIX}{slug or 'game'}-{digest}.desktop"


def _quote_exec_argument(value: str) -> str:
    """Quote one argument for the Exec key (Desktop Entry spec, "Exec key")."""
    escaped = value
    for character in ("\\", '"', "`", "$"):
        escaped = escaped.replace(character, "\\" + character)
    # The Exec value itself is a string value, so backslashes are escaped again
    # and a literal percent must be doubled.
    escaped = escaped.replace("\\", "\\\\").replace("%", "%%")
    return f'"{escaped}"'


def _escape_value(value: str) -> str:
    return (
        value.replace("\\", "\\\\")
        .replace("\n", "\\n")
        .replace("\t", "\\t")
        .replace("\r", "\\r")
    )


def launcher_command() -> list[str]:
    """run.sh in a source checkout, else the installed ``proton-launcher``."""
    return resources.launcher_command()


def render_entry(
    game: GameEntry,
    reference: str,
    profile_id: str = "",
    profile_name: str = "",
    icon: Path | None = None,
) -> str:
    arguments = [*launcher_command(), "--launch", reference]
    if profile_id:
        arguments.extend(("--profile", profile_id))
    name = (
        game.name
        if not profile_name or profile_name == "Default"
        else (f"{game.name} ({profile_name})")
    )
    lines = [
        "[Desktop Entry]",
        "Type=Application",
        f"Name={_escape_value(name)}",
        f"Comment={_escape_value(f'Launch {game.name} with Proton Launcher')}",
        "Exec=" + " ".join(_quote_exec_argument(item) for item in arguments),
        *(
            # run.sh finds the checkout itself; the folder only helps "-m".
            [f"Path={_escape_value(str(PROJECT_ROOT))}"]
            if resources.running_from_checkout()
            else []
        ),
        f"Icon={_escape_value(str(icon or APP_ICON))}",
        "Terminal=false",
        "Categories=Game;",
        "StartupNotify=false",
        f"{MARKER}={_escape_value(game.key)}",
        "",
    ]
    return "\n".join(lines)


def install_entry(
    game: GameEntry,
    reference: str,
    profile_id: str = "",
    profile_name: str = "",
    *,
    on_desktop: bool = False,
) -> list[Path]:
    """Write the menu entry (and optionally a desktop copy); return the paths."""
    content = render_entry(
        game, reference, profile_id, profile_name, game_artwork(game, "icon")
    )
    targets = [applications_dir() / entry_file_name(game)]
    if on_desktop:
        desktop = desktop_dir()
        if desktop is None:
            raise ValueError("No desktop folder was found")
        targets.append(desktop / entry_file_name(game))
    for target in targets:
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(f".{target.name}.tmp")
        temporary.write_text(content, encoding="utf-8")
        temporary.chmod(0o755)
        os.replace(temporary, target)
        if target.parent != applications_dir():
            # GNOME and KDE only run desktop-folder launchers marked trusted.
            if shutil.which("gio"):
                subprocess.run(
                    ["gio", "set", str(target), "metadata::trusted", "true"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                    timeout=5,
                )
    if shutil.which("update-desktop-database"):
        subprocess.run(
            ["update-desktop-database", str(applications_dir())],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=10,
        )
    return targets


def installed_entries(game: GameEntry) -> list[Path]:
    name = entry_file_name(game)
    candidates = [applications_dir() / name]
    desktop = desktop_dir()
    if desktop is not None:
        candidates.append(desktop / name)
    return [path for path in candidates if path.is_file()]


def remove_entries(game: GameEntry) -> list[Path]:
    removed: list[Path] = []
    for path in installed_entries(game):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        if f"{MARKER}=" not in text:
            continue
        path.unlink()
        removed.append(path)
    return removed
