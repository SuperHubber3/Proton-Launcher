# SPDX-License-Identifier: GPL-3.0-only
"""Notice newer releases of the Proton build families the user has installed.

The check runs at most once every :data:`CHECK_INTERVAL_SECONDS`. It looks at
the builds in every Steam install's ``compatibilitytools.d``, asks GitHub only
about the families found there (GE-Proton, Proton-CachyOS, DW-Proton,
Proton-EM), and reports each family whose newest stable release is not
installed. Releases the user dismissed are not reported again.

Settings keys (see ``profiles.default_settings``):

- ``check_proton_updates``: bool, whether to check on startup.
- ``proton_update_last_check``: Unix time of the last completed check.
- ``proton_update_dismissed``: ``"<source id>:<tag>"`` strings.

This module has no Qt dependency. Network access goes through
:class:`~proton_launcher.proton_builds.ReleaseClient`, so tests inject an
opener and never touch the network.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .proton_builds import (
    SOURCES,
    SOURCES_BY_ID,
    InstalledBuild,
    ProtonBuildError,
    ReleaseClient,
    ReleaseFeed,
    default_variant,
    discover_targets,
    infer_variant,
    installed_build_for,
    list_installed,
    list_system_builds,
    plan_updates,
    read_cpu_flags,
)

CHECK_INTERVAL_SECONDS = 24 * 60 * 60
MAX_DISMISSED = 200
ENABLED_KEY = "check_proton_updates"
LAST_CHECK_KEY = "proton_update_last_check"
DISMISSED_KEY = "proton_update_dismissed"

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class BuildUpdate:
    """A newer release of an installed build family."""

    source_id: str
    tag: str
    variant_id: str | None = None
    asset_name: str = ""
    installed: tuple[str, ...] = ()

    @property
    def key(self) -> str:
        return f"{self.source_id}:{self.tag}"

    @property
    def source_name(self) -> str:
        source = SOURCES_BY_ID.get(self.source_id)
        return source.name if source else self.source_id

    @property
    def label(self) -> str:
        """``GE-Proton10-25`` or ``Proton-CachyOS cachyos-10.0-20251001-slr``."""
        name = self.source_name
        if self.tag.casefold().startswith(name.casefold()):
            return self.tag
        return f"{name} {self.tag}"


@dataclass(slots=True)
class UpdateCheckResult:
    updates: list[BuildUpdate] = field(default_factory=list)
    # False when every release list failed to load; the check is retried at
    # the next start instead of waiting a day.
    completed: bool = True
    errors: list[str] = field(default_factory=list)


def _number(value: Any) -> float:
    if isinstance(value, int | float) and not isinstance(value, bool):
        return float(value)
    return 0.0


def is_check_due(settings: dict[str, Any], now: float) -> bool:
    """Return whether the startup check should run now."""
    if settings.get(ENABLED_KEY, True) is not True:
        return False
    last = _number(settings.get(LAST_CHECK_KEY, 0))
    # A last check in the future means the clock went back; check again.
    return last <= 0 or last > now or now - last >= CHECK_INTERVAL_SECONDS


def dismissed_keys(settings: dict[str, Any]) -> set[str]:
    value = settings.get(DISMISSED_KEY, [])
    if not isinstance(value, list):
        return set()
    return {item for item in value if isinstance(item, str)}


def undismissed(
    updates: Iterable[BuildUpdate], settings: dict[str, Any]
) -> list[BuildUpdate]:
    dismissed = dismissed_keys(settings)
    return [update for update in updates if update.key not in dismissed]


def dismiss(settings: dict[str, Any], updates: Iterable[BuildUpdate]) -> None:
    """Record ``updates`` as dismissed, keeping the newest entries."""
    current = settings.get(DISMISSED_KEY, [])
    values = (
        [item for item in current if isinstance(item, str)]
        if isinstance(current, list)
        else []
    )
    for update in updates:
        if update.key in values:
            values.remove(update.key)
        values.append(update.key)
    settings[DISMISSED_KEY] = values[-MAX_DISMISSED:]


def find_updates(
    builds: list[InstalledBuild],
    feeds: dict[str, ReleaseFeed],
    variants: dict[str, str] | None = None,
) -> list[BuildUpdate]:
    """Return the newest stable release of each installed family, if newer.

    :func:`~proton_launcher.proton_builds.plan_updates` picks the release and
    the variant (a Proton-CachyOS x86-64-v3 install is updated with the v3
    build). A family is skipped when a build of that release or of a later
    one (such as a pre-release) is installed in any variant, so a notice
    always names something newer than what the user has.
    """
    updates: list[BuildUpdate] = []
    for plan in plan_updates(builds, feeds, variants):
        releases = feeds[plan.source.id].releases
        newest = next(
            index
            for index, release in enumerate(releases)
            if release.tag == plan.release.tag
        )
        if any(
            installed_build_for(plan.source, release, builds)
            for release in releases[: newest + 1]
        ):
            continue
        variant = infer_variant(plan.source, builds) or (variants or {}).get(
            plan.source.id
        )
        installed = tuple(
            build.version or build.directory_name
            for build in builds
            if build.source_id == plan.source.id
        )
        updates.append(
            BuildUpdate(
                plan.source.id, plan.release.tag, variant, plan.asset.name, installed
            )
        )
    return updates


def installed_builds(steam_roots: Iterable[Path] | None) -> list[InstalledBuild]:
    """Every build in every Steam install's compatibilitytools.d.

    System packages are included so a release they already provide isn't
    announced; they never cause a notice on their own (see ``plan_updates``).
    """
    builds: list[InstalledBuild] = []
    for target in discover_targets(steam_roots):
        builds.extend(list_installed(target))
    builds.extend(list_system_builds())
    return builds


def default_variants(cpu_flags: Iterable[str] | None = None) -> dict[str, str]:
    flags = read_cpu_flags() if cpu_flags is None else frozenset(cpu_flags)
    return {
        source.id: default_variant(source, flags).id
        for source in SOURCES
        if len(source.variants) > 1
    }


def check_for_updates(
    steam_roots: Iterable[Path] | None,
    client: ReleaseClient | None = None,
    cpu_flags: Iterable[str] | None = None,
) -> UpdateCheckResult:
    """Look for newer releases of the installed families (blocking).

    Network and parsing failures are logged and returned in ``errors``; they
    never raise.
    """
    try:
        builds = installed_builds(steam_roots)
    except OSError as error:
        log.info("Could not list installed Proton builds: %s", error)
        return UpdateCheckResult(completed=False, errors=[str(error)])
    families = [
        source
        for source in SOURCES
        if any(build.source_id == source.id for build in builds)
    ]
    if not families:
        return UpdateCheckResult()
    client = client or ReleaseClient()
    feeds: dict[str, ReleaseFeed] = {}
    errors: list[str] = []
    for source in families:
        try:
            feed = client.fetch_releases(source)
        except (ProtonBuildError, OSError, ValueError) as error:
            log.info("Could not check %s releases: %s", source.name, error)
            errors.append(f"{source.name}: {error}")
            continue
        if feed.warning:
            log.info("%s releases: %s", source.name, feed.warning)
        feeds[source.id] = feed
    if not feeds:
        return UpdateCheckResult(completed=False, errors=errors)
    updates = find_updates(builds, feeds, default_variants(cpu_flags))
    return UpdateCheckResult(updates, True, errors)


def describe_updates(updates: Iterable[BuildUpdate]) -> str:
    labels = [update.label for update in updates]
    if not labels:
        return ""
    noun = "build is" if len(labels) == 1 else "builds are"
    return f"New Proton {noun} available: " + ", ".join(labels)
