# SPDX-License-Identifier: GPL-3.0-only
"""Result types shared by the diagnostic checks and the diagnostics dialog.

A result can carry fix actions. A fix only changes what Proton Launcher owns
(profile options) or opens something for the user (a dialog, Winetricks, the
clipboard); it never runs a privileged command.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class Status(StrEnum):
    OK = "ok"
    WARNING = "warning"
    PROBLEM = "problem"

    @property
    def label(self) -> str:
        return {"ok": "OK", "warning": "Warning", "problem": "Problem"}[self.value]


class FixKind(StrEnum):
    # Change profile options through the main window's editor.
    PROFILE = "profile"
    # Open the profile's launch options dialog on ``target`` (a tab name).
    RUNTIME_OPTIONS = "runtime_options"
    # Open Settings on ``target`` (a tab name).
    SETTINGS = "settings"
    PROTON_BUILDS = "proton_builds"
    # Install ``verbs`` into the profile's prefix with Winetricks; ``target``,
    # when set, is the prefix the fix was found for.
    WINETRICKS = "winetricks"
    # Put ``text`` (usually a command the user runs) on the clipboard.
    COPY = "copy"


# Profile options a fix may change; each is also an editor control.
FIXABLE_PROFILE_FIELDS = frozenset(
    {
        "gpu_device",
        "prefer_discrete_gpu",
        "disable_esync",
        "disable_fsync",
        "enable_gamescope",
        "enable_gamemode",
        "enable_mangohud",
        "lsfg_mode",
    }
)
RUNTIME_OPTION_TABS = ("general", "gamescope", "troubleshooting", "upscaling")


@dataclass(frozen=True, slots=True)
class FixAction:
    kind: FixKind
    # Button text.
    label: str
    # PROFILE: (field, value) pairs.
    values: tuple[tuple[str, object], ...] = ()
    # RUNTIME_OPTIONS and SETTINGS: the tab to open. WINETRICKS: the prefix.
    target: str = ""
    # WINETRICKS: verbs to install.
    verbs: tuple[str, ...] = ()
    # COPY: the text to copy.
    text: str = ""

    def __post_init__(self) -> None:
        unknown = {name for name, _ in self.values} - FIXABLE_PROFILE_FIELDS
        if unknown:
            raise ValueError(f"Fixes cannot change {', '.join(sorted(unknown))}")

    @classmethod
    def profile(cls, label: str, **values: object) -> FixAction:
        return cls(FixKind.PROFILE, label, values=tuple(values.items()))

    @classmethod
    def runtime_options(cls, label: str, tab: str) -> FixAction:
        return cls(FixKind.RUNTIME_OPTIONS, label, target=tab)

    @classmethod
    def settings(cls, label: str, tab: str = "general") -> FixAction:
        return cls(FixKind.SETTINGS, label, target=tab)

    @classmethod
    def proton_builds(cls, label: str = "Open Proton builds") -> FixAction:
        return cls(FixKind.PROTON_BUILDS, label)

    @classmethod
    def winetricks(
        cls, verbs: tuple[str, ...] | list[str], prefix: str = ""
    ) -> FixAction:
        verbs = tuple(verbs)
        return cls(
            FixKind.WINETRICKS,
            "Install " + ", ".join(verbs),
            target=prefix,
            verbs=verbs,
        )

    @classmethod
    def copy(cls, label: str, text: str) -> FixAction:
        return cls(FixKind.COPY, label, text=text)


@dataclass(frozen=True, slots=True)
class CheckResult:
    category: str
    title: str
    status: Status
    explanation: str
    fix: str = ""
    details: tuple[str, ...] = ()
    actions: tuple[FixAction, ...] = ()
