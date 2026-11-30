# SPDX-License-Identifier: GPL-3.0-only
"""Proton Launcher tests."""

# Tests must not see Proton builds the host's package manager installed (such
# as pacman's proton-cachyos-slr in /usr/share/steam/compatibilitytools.d):
# results would depend on the machine. Tests that cover system builds pass
# their own folders to list_system_builds().
from proton_launcher import proton_builds as _proton_builds  # noqa: E402

_proton_builds.SYSTEM_TOOL_DIRS = ()
