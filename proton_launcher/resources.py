# SPDX-License-Identifier: GPL-3.0-only
"""Find bundled files and the command that starts this copy of the launcher.

A source checkout keeps ``assets/`` and ``helpers/`` next to the package and
starts through ``run.sh``. An installed copy (``pip install .`` or the Arch
package) carries the same folders inside the package, because the wheel maps
them to ``proton_launcher/assets`` and ``proton_launcher/helpers``, and starts
through the ``proton-launcher`` console script.
"""

from __future__ import annotations

import os
import shutil
import sys
import sysconfig
from pathlib import Path

PACKAGE_DIR = Path(__file__).resolve().parent
CHECKOUT_ROOT = PACKAGE_DIR.parent
CONSOLE_SCRIPT = "proton-launcher"


def data_path(*parts: str) -> Path:
    """A bundled file: inside the installed package, else in the checkout."""
    installed = PACKAGE_DIR.joinpath(*parts)
    if installed.exists():
        return installed
    return CHECKOUT_ROOT.joinpath(*parts)


def running_from_checkout(root: Path | None = None) -> bool:
    """Whether this copy runs from a source checkout (with run.sh), not a wheel.

    An installed package lives in ``site-packages``, which never holds the
    checkout's ``run.sh`` and ``pyproject.toml`` next to the package folder.
    """
    root = CHECKOUT_ROOT if root is None else root
    return (root / "run.sh").is_file() and (root / "pyproject.toml").is_file()


def _executable(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def installed_command() -> Path | None:
    """The ``proton-launcher`` script installed with this interpreter, if any.

    The script of the interpreter running now comes first (a virtual
    environment's ``bin``, or ``/usr/bin`` for the Arch package), then the
    per-user scripts folder of ``pip install --user``, then ``PATH``.
    """
    folders = [Path(sys.executable).parent]
    for scheme in (None, f"{os.name}_user"):
        try:
            folder = (
                sysconfig.get_path("scripts")
                if scheme is None
                else sysconfig.get_path("scripts", scheme)
            )
        except KeyError:
            continue
        if folder:
            folders.append(Path(folder))
    for folder in folders:
        candidate = folder / CONSOLE_SCRIPT
        if _executable(candidate):
            return candidate
    found = shutil.which(CONSOLE_SCRIPT)
    return Path(found) if found else None


def launcher_command() -> list[str]:
    """The command that starts this copy: run.sh, the console script, or -m."""
    if running_from_checkout():
        run_script = CHECKOUT_ROOT / "run.sh"
        if _executable(run_script):
            return [str(run_script)]
    else:
        script = installed_command()
        if script is not None:
            return [str(script)]
    return [sys.executable, "-m", "proton_launcher"]
