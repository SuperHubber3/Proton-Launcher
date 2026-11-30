# SPDX-License-Identifier: GPL-3.0-only
"""Proton builds installed by the system package manager.

Arch and CachyOS ship Proton-CachyOS as ``proton-cachyos-slr`` in
``/usr/share/steam/compatibilitytools.d``. The build manager must show it as
installed, never remove or "update" it, and not download its release again.
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from unittest.mock import patch

from proton_launcher import proton_builds as pb
from proton_launcher.proton_updates import find_updates
from tests.test_proton_builds import (
    FIXTURES,
    V3_CPUINFO,
    FakeOpener,
    TempDirTest,
    make_build,
)

CACHYOS = pb.SOURCES_BY_ID["proton-cachyos"]


def cachyos_tag() -> str:
    return pb.parse_releases(FIXTURES[CACHYOS.id])[0].tag


def make_system_cachyos(directory: Path, tag: str) -> Path:
    # Named like the pacman package: no CPU level in the folder name.
    return make_build(
        directory,
        "proton-cachyos-slr",
        internal="proton-cachyos-slr",
        version=tag,
    )


def feeds() -> dict[str, pb.ReleaseFeed]:
    return {
        source_id: pb.ReleaseFeed(source_id, tuple(pb.parse_releases(payload)), 0.0)
        for source_id, payload in FIXTURES.items()
    }


class SystemBuildListingTests(TempDirTest):
    def test_system_builds_are_listed_and_marked(self):
        system = self.tmp / "usr/share/steam/compatibilitytools.d"
        make_system_cachyos(system, cachyos_tag())
        (system / "not-a-tool").mkdir()

        builds = pb.list_system_builds([system, system])

        self.assertEqual(len(builds), 1)
        build = builds[0]
        self.assertTrue(build.system)
        self.assertEqual(build.source_id, CACHYOS.id)
        self.assertEqual(build.version, cachyos_tag())

    def test_missing_folder_lists_nothing(self):
        self.assertEqual(pb.list_system_builds([self.tmp / "missing"]), [])

    def test_steam_install_builds_are_not_system(self):
        steam = self.tmp / "Steam"
        make_build(steam / "compatibilitytools.d", "GE-Proton10-1")
        builds = pb.list_installed(pb.InstallTarget("Native", steam))
        self.assertFalse(builds[0].system)


class SystemBuildMatchingTests(TempDirTest):
    def setUp(self):
        super().setUp()
        self.system = pb.list_system_builds(
            [make_system_cachyos(self.tmp / "system", cachyos_tag()).parent]
        )
        self.release = pb.parse_releases(FIXTURES[CACHYOS.id])[0]

    def test_counts_as_installed_for_every_cpu_level(self):
        for variant in ("x86_64_v3", "x86_64"):
            asset = pb.select_asset(CACHYOS, self.release, variant)
            with self.subTest(variant=variant):
                self.assertIsNotNone(asset)
                found = pb.installed_build_for(
                    CACHYOS, self.release, self.system, asset
                )
                self.assertIs(found, self.system[0])

    def test_system_package_alone_plans_no_download(self):
        self.assertEqual(pb.plan_updates(self.system, feeds(), {}), [])
        self.assertEqual(find_updates(self.system, feeds(), {}), [])

    def test_system_package_does_not_decide_the_variant(self):
        self.assertIsNone(pb.infer_variant(CACHYOS, self.system))

    def test_newest_release_from_the_system_is_not_downloaded_again(self):
        steam = self.tmp / "Steam"
        older = pb.parse_releases(FIXTURES[CACHYOS.id])[-1]
        make_build(
            steam / "compatibilitytools.d",
            f"proton-{older.tag}-x86_64_v3",
            version=older.tag,
        )
        builds = [
            *pb.list_installed(pb.InstallTarget("Native", steam)),
            *self.system,
        ]
        plans = pb.plan_updates(builds, feeds(), {CACHYOS.id: "x86_64_v3"})
        self.assertNotIn(CACHYOS.id, [plan.source.id for plan in plans])


class SystemBuildDialogTests(TempDirTest):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def make_dialog(self):
        from PySide6.QtCore import QCoreApplication, QThreadPool

        from proton_launcher.proton_manager_dialog import ProtonManagerDialog

        system = self.tmp / "system"
        make_system_cachyos(system, cachyos_tag())
        steam = self.tmp / "Steam"
        (steam / "compatibilitytools.d").mkdir(parents=True)
        client = pb.ReleaseClient(
            FakeOpener().add_feeds(FIXTURES), self.tmp / "cache", token=""
        )
        with patch.object(pb, "SYSTEM_TOOL_DIRS", (system,)):
            dialog = ProtonManagerDialog(
                client=client,
                cpu_flags=pb.read_cpu_flags(V3_CPUINFO),
                targets=[pb.InstallTarget("Native", steam)],
            )
            self.addCleanup(dialog.deleteLater)
            deadline = time.monotonic() + 10
            while dialog.is_busy() and time.monotonic() < deadline:
                QThreadPool.globalInstance().waitForDone(50)
                QCoreApplication.processEvents()
            QCoreApplication.processEvents()
        return dialog

    def test_installed_tab_shows_system_package_and_refuses_removal(self):
        dialog = self.make_dialog()
        dialog.tabs.setCurrentIndex(1)
        item = dialog.installed_tree.topLevelItem(0)
        self.assertEqual(item.text(1), "Proton-CachyOS (system package)")
        self.assertIn("package manager", item.toolTip(1))
        item.setSelected(True)
        self.assertFalse(dialog.remove_button.isEnabled())
        with patch.object(pb, "remove_build") as remove:
            dialog.remove_selected()
        remove.assert_not_called()

    def test_available_tab_shows_the_release_as_installed(self):
        dialog = self.make_dialog()
        tree = dialog.release_tree
        cachyos = next(
            tree.topLevelItem(index)
            for index in range(tree.topLevelItemCount())
            if tree.topLevelItem(index).text(0) == CACHYOS.name
        )
        self.assertEqual(cachyos.text(3), "Newest installed")
        self.assertEqual(cachyos.child(0).text(3), "Newest, Installed (system package)")
        self.assertFalse(dialog.update_button.isEnabled())
