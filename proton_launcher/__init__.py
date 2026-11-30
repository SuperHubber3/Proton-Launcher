# SPDX-License-Identifier: GPL-3.0-only
"""Proton Launcher."""

import sys

if sys.version_info < (3, 14):  # noqa: UP036 - explain instead of failing oddly
    raise SystemExit(
        "Proton Launcher needs Python 3.14 or newer; this is Python "
        + ".".join(map(str, sys.version_info[:3]))
    )

__version__ = "1.0.0"
