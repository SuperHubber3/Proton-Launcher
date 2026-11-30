# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import vdf  # noqa: E402
from PySide6.QtCore import QBuffer, QIODevice, Qt, QThreadPool  # noqa: E402
from PySide6.QtGui import QColor, QImage  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QDialog,
    QInputDialog,
    QMessageBox,
)

from proton_launcher import artwork_dialog, steam_shortcut_ui  # noqa: E402
from proton_launcher.artwork import game_artwork  # noqa: E402
from proton_launcher.artwork_dialog import (  # noqa: E402
    ArtworkDialog,
    SteamGridDBDialog,
)
from proton_launcher.cli import resolve_game  # noqa: E402
from proton_launcher.custom_artwork import custom_artwork  # noqa: E402
from proton_launcher.external_library import AddGameDialog  # noqa: E402
from proton_launcher.models import (  # noqa: E402
    GameEntry,
    GameSource,
    ProtonInstallation,
)
from proton_launcher.profiles import ConfigStore  # noqa: E402
from proton_launcher.settings_dialog import SettingsDialog  # noqa: E402
from proton_launcher.steam_shortcut_ui import RemoveShortcutsDialog  # noqa: E402
from proton_launcher.steam_shortcuts import (  # noqa: E402
    LAUNCHER_TAG,
    SteamUser,
    _launch_arguments,
    build_spec,
    launcher_command,
    load_shortcuts,
)
from proton_launcher.ui import MainWindow  # noqa: E402


def _png(width: int = 40, height: int = 60, colour: str = "red") -> bytes:
    image = QImage(width, height, QImage.Format_ARGB32)
    image.fill(QColor(colour))
    buffer = QBuffer()
    buffer.open(QIODevice.WriteOnly)
    image.save(buffer, "PNG")
    return bytes(buffer.data())


def _touch(path: Path, data: bytes | str = b"") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        path.write_text(data, encoding="utf-8")
    else:
        path.write_bytes(data)
    return path


def _wait(pool: QThreadPool, app: QApplication) -> None:
    for _ in range(50):
        pool.waitForDone(2000)
        app.processEvents()
        if pool.activeThreadCount() == 0:
            app.processEvents()
            return


class _FakeSGDB:
    """Canned SteamGridDB API and CDN responses; records every request."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.full = _png(60, 90, "blue")
        self.thumb = _png(20, 30, "green")

    def __call__(self, url, headers, timeout, limit):
        self.calls.append((url, dict(headers)))
        if "/search/autocomplete/" in url:
            data = [{"id": 7, "name": "My Game", "verified": True}]
        elif "/grids/game/7" in url:
            data = [
                {
                    "id": 70,
                    "url": "https://cdn2.steamgriddb.com/grid/full.png",
                    "thumb": "https://cdn2.steamgriddb.com/thumb/full.png",
                    "width": 600,
                    "height": 900,
                    "style": "alternate",
                }
            ]
        elif url.endswith("/thumb/full.png"):
            return 200, self.thumb, {}
        elif url.endswith("/grid/full.png"):
            return 200, self.full, {}
        elif "/games/steam/" in url:
            return 404, b'{"success":false,"errors":["Game not found"]}', {}
        else:
            return 500, b"", {}
        return 200, json.dumps({"success": True, "data": data}).encode(), {}


class _DeferredPool:
    """Stands in for QThreadPool: tasks run when the test says so."""

    def __init__(self):
        self.tasks = []

    def start(self, task) -> None:
        self.tasks.append(task)

    def run_next(self) -> None:
        self.tasks.pop(0).run()


class ArtworkUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.tmp = Path(self.directory.name)
        self.environment = patch.dict(
            os.environ,
            {
                "HOME": str(self.tmp),
                "XDG_CONFIG_HOME": str(self.tmp / ".config"),
                "XDG_DATA_HOME": str(self.tmp / ".local" / "share"),
                "XDG_STATE_HOME": str(self.tmp / "state"),
                "XDG_RUNTIME_DIR": str(self.tmp / "runtime"),
                "XDG_CACHE_HOME": str(self.tmp / "cache"),
            },
        )
        self.environment.start()
        self.exe = _touch(self.tmp / "Games" / "Custom" / "Custom.exe")
        self.windows: list[MainWindow] = []

    def tearDown(self):
        _wait(QThreadPool.globalInstance(), self.app)
        for window in self.windows:
            window.external_library.pool.waitForDone(5000)
            window._force_quit = True
            window.close()
        self.app.processEvents()
        self.environment.stop()
        self.directory.cleanup()

    def make_window(self) -> MainWindow:
        store = ConfigStore(self.tmp / "config.json")
        store.settings["check_proton_updates"] = False
        window = MainWindow(store)
        proton = _touch(self.tmp / "Proton" / "proton")
        installation = ProtonInstallation(
            "Test Proton", proton, proton.parent, "test", "test-proton"
        )
        window.protons = [installation]
        window.default_proton = installation
        window.external_library.wait_for_scan()
        self.windows.append(window)
        return window

    def add_game(self, window: MainWindow):
        def exec_(dialog: AddGameDialog) -> int:
            dialog.name_edit.setText("My Game")
            dialog.executable_edit.setText(str(self.exe))
            dialog.accept()
            return dialog.result()

        with patch.object(AddGameDialog, "exec", exec_):
            return window.external_library.add_game()

    # Set artwork -----------------------------------------------------------

    def test_choose_file_shows_in_list_and_header_then_remove(self):
        window = self.make_window()
        game = self.add_game(window)
        self.assertEqual(window.artwork_action.text(), "Set artwork…")
        self.assertEqual(window.add_to_steam_action.text(), "Add to Steam…")
        self.assertIsNone(window._game_icon(game))
        picture = _touch(self.tmp / "Pictures" / "icon.png", _png())
        header = _touch(self.tmp / "Pictures" / "header.png", _png(92, 43))
        dialog = ArtworkDialog(
            game,
            "",
            window,
            lambda changed: artwork_dialog.refresh_window_artwork(window, changed),
        )
        self.assertFalse(dialog.remove_buttons["icon"].isEnabled())
        self.assertEqual(dialog.previews["icon"].text(), "None")
        sentinel = object()
        window.library.model.thumbnails[game.key] = sentinel
        for kind, path in (("icon", picture), ("header", header)):
            with patch.object(
                artwork_dialog.QFileDialog,
                "getOpenFileName",
                return_value=(str(path), ""),
            ):
                dialog.choose_file(kind)
        stored = custom_artwork(game.key, "icon")
        self.assertIsNotNone(stored)
        self.assertNotEqual(stored, picture)
        self.assertEqual(game_artwork(game, "icon"), stored)
        self.assertTrue(dialog.remove_buttons["icon"].isEnabled())
        self.assertEqual(dialog.sources["icon"].text(), "Custom")
        self.assertFalse(dialog.previews["icon"].pixmap().isNull())
        # The main window shows the new icon and header without a restart.
        self.assertIsNot(window.library.model.thumbnails.get(game.key), sentinel)
        self.assertIsNotNone(window._game_icon(game))
        self.assertTrue(window.artwork_label.isVisibleTo(window))
        dialog.remove("icon")
        self.assertIsNone(custom_artwork(game.key, "icon"))
        self.assertIsNone(window._game_icon(game))
        dialog.deleteLater()

    def test_rejects_a_file_that_is_not_an_image(self):
        window = self.make_window()
        game = self.add_game(window)
        text = _touch(self.tmp / "notes.png", "hello")
        dialog = ArtworkDialog(game, "", window)
        with (
            patch.object(
                artwork_dialog.QFileDialog,
                "getOpenFileName",
                return_value=(str(text), ""),
            ),
            patch.object(artwork_dialog.QMessageBox, "warning") as warning,
        ):
            dialog.choose_file("capsule")
        warning.assert_called_once()
        self.assertIsNone(custom_artwork(game.key, "capsule"))
        dialog.deleteLater()

    def test_steamgriddb_needs_a_key(self):
        window = self.make_window()
        game = self.add_game(window)
        dialog = ArtworkDialog(game, "", window)
        with patch.object(artwork_dialog.QMessageBox, "information") as information:
            dialog.search_sgdb("capsule")
        information.assert_called_once()
        dialog.deleteLater()

    def test_steamgriddb_search_thumbnail_and_download(self):
        window = self.make_window()
        game = self.add_game(window)
        fake = _FakeSGDB()
        sgdb = SteamGridDBDialog("secret-key", game, "capsule", window, fake)
        sgdb.start()
        _wait(QThreadPool.globalInstance(), self.app)
        self.assertEqual(sgdb.game_combo.count(), 1)
        self.assertEqual(sgdb.images.count(), 1)
        item = sgdb.images.item(0)
        self.assertEqual(item.text(), "600×900 · alternate")
        self.assertFalse(item.icon().isNull())
        item.setSelected(True)
        self.assertTrue(sgdb.use_button.isEnabled())
        sgdb.use_selected()
        _wait(QThreadPool.globalInstance(), self.app)
        self.assertEqual(sgdb.result(), QDialog.Accepted)
        self.assertEqual(sgdb.image_data, fake.full)
        api_calls = [call for call in fake.calls if "/api/v2/" in call[0]]
        cdn_calls = [call for call in fake.calls if "/api/v2/" not in call[0]]
        self.assertTrue(api_calls and cdn_calls)
        self.assertIn("/search/autocomplete/My%20Game", api_calls[0][0])
        for _url, headers in api_calls:
            self.assertEqual(headers["Authorization"], "Bearer secret-key")
        for _url, headers in cdn_calls:
            self.assertNotIn("Authorization", headers)

        # The artwork dialog stores the downloaded image in the cache.
        dialog = ArtworkDialog(game, "secret-key", window)
        accepted = SteamGridDBDialog("secret-key", game, "capsule", window, fake)
        accepted.image_data = fake.full
        with (
            patch.object(dialog, "make_sgdb_dialog", return_value=accepted),
            patch.object(accepted, "exec", return_value=QDialog.Accepted),
        ):
            dialog.search_sgdb("capsule")
        self.assertEqual(custom_artwork(game.key, "capsule").read_bytes(), fake.full)
        dialog.deleteLater()
        sgdb.deleteLater()

    def test_steamgriddb_late_results_after_a_new_search_are_dropped(self):
        window = self.make_window()
        game = self.add_game(window)
        fake = _FakeSGDB()

        def transport(url, headers, timeout, limit):
            if "/search/autocomplete/Nothing" in url:
                body = json.dumps({"success": True, "data": []}).encode()
                return 200, body, {}
            return fake(url, headers, timeout, limit)

        pool = _DeferredPool()
        sgdb = SteamGridDBDialog("key", game, "capsule", window, transport, pool)
        sgdb.start()
        pool.run_next()  # the search finds a game and asks for its images
        images_task = pool.tasks.pop(0)
        sgdb.search_edit.setText("Nothing")
        sgdb.search()
        pool.run_next()  # no games: the list is emptied
        self.assertEqual(sgdb.game_combo.count(), 0)
        images_task.run()
        self.assertEqual(sgdb.images.count(), 0)
        self.assertIn("no matching game", sgdb.status.text())

        # A download started before the game list changed is not used either.
        sgdb.search_edit.setText("My Game")
        sgdb.search()
        pool.run_next()
        pool.run_next()
        pool.tasks.clear()  # thumbnails
        sgdb.images.item(0).setSelected(True)
        sgdb.use_selected()
        download_task = pool.tasks.pop()
        sgdb.search()
        pool.run_next()
        download_task.run()
        self.assertIsNone(sgdb.image_data)
        self.assertNotEqual(sgdb.result(), QDialog.Accepted)
        sgdb.deleteLater()

    def test_steamgriddb_error_is_shown(self):
        window = self.make_window()
        game = self.add_game(window)

        def unauthorized(url, headers, timeout, limit):
            return 401, b'{"success":false,"errors":["Authentication Required"]}', {}

        sgdb = SteamGridDBDialog("bad", game, "hero", window, unauthorized)
        sgdb.start()
        _wait(QThreadPool.globalInstance(), self.app)
        self.assertIn("rejected the API key", sgdb.status.text())
        self.assertEqual(sgdb.images.count(), 0)
        sgdb.deleteLater()

    def test_settings_saves_the_api_key(self):
        window = self.make_window()
        dialog = SettingsDialog(
            window.store,
            window.protons,
            window.steam_default_tool,
            window.steam_roots,
            window.libraries,
            window.sessions.backend_name,
            lambda: None,
            window,
            initial_tab="integrations",
        )
        dialog.steamgriddb_key.setText("  abc123  ")
        dialog._save()
        saved = json.loads((self.tmp / "config.json").read_text())
        self.assertEqual(saved["settings"]["steamgriddb_api_key"], "abc123")
        self.assertEqual((self.tmp / "config.json").stat().st_mode & 0o777, 0o600)
        dialog.deleteLater()

    # Add to Steam ----------------------------------------------------------

    def steam_setup(self, window: MainWindow, users=("1001",)) -> list[SteamUser]:
        root = self.tmp / "Steam"
        result = []
        for account in users:
            user = SteamUser(root, account)
            user.config_dir.mkdir(parents=True, exist_ok=True)
            result.append(user)
        _touch(
            result[0].shortcuts_path,
            vdf.binary_dumps(
                {
                    "shortcuts": {
                        "0": {
                            "appid": -5,
                            "AppName": "Mine",
                            "Exe": '"/usr/bin/mine"',
                            "LaunchOptions": "",
                        }
                    }
                }
            ),
        )
        window.steam_roots = [root]
        actions = window.steam_shortcuts
        actions.is_running = lambda _root: False
        return result

    def test_add_to_steam_writes_shortcut_and_art(self):
        window = self.make_window()
        game = self.add_game(window)
        (user,) = self.steam_setup(window)
        _touch(self.tmp / "art.png", _png())
        from proton_launcher.custom_artwork import store_artwork_file

        store_artwork_file(game.key, "capsule", self.tmp / "art.png")
        window.steam_shortcuts.add_current()
        entries = list(load_shortcuts(user.shortcuts_path)["shortcuts"].values())
        self.assertEqual([entry["AppName"] for entry in entries], ["Mine", "My Game"])
        ours = entries[1]
        self.assertIn(LAUNCHER_TAG, ours["tags"].values())
        self.assertIn(f"--launch {game.key}", ours["LaunchOptions"])
        self.assertIn("--profile default", ours["LaunchOptions"])
        app_id = ours["appid"] & 0xFFFFFFFF
        self.assertTrue((user.grid_dir / f"{app_id}p.png").is_file())
        self.assertIn("Added", window.status.text())
        # Adding again updates the same shortcut.
        window.steam_shortcuts.add_current()
        self.assertEqual(len(load_shortcuts(user.shortcuts_path)["shortcuts"]), 2)
        self.assertIn("Updated", window.status.text())

    def test_add_to_steam_stores_the_full_key_and_updates_legacy_shortcuts(self):
        window = self.make_window()
        self.add_game(window)
        (user,) = self.steam_setup(window)
        root = user.steam_root
        other_root = self.tmp / "Other Steam"
        game = GameEntry(GameSource.STEAM, 400, "Portal", root, root)
        twin = GameEntry(GameSource.STEAM, 400, "Portal", other_root, other_root)
        profile = window.current_profile
        document = load_shortcuts(user.shortcuts_path)
        # Written by an older version, before the second Steam root existed.
        legacy = build_spec(
            "Portal", "steam:400", profile.id, launcher_command()
        ).launch_options
        document["shortcuts"]["1"] = {
            "appid": -7,
            "AppName": "Portal",
            "Exe": '"/usr/bin/proton-launcher"',
            "LaunchOptions": legacy,
            "tags": {"0": LAUNCHER_TAG},
        }
        _touch(user.shortcuts_path, vdf.binary_dumps(document))
        window.games = [*window.games, game, twin]
        with patch.object(window, "current_game", return_value=game):
            window.steam_shortcuts.add_current()
        entries = list(load_shortcuts(user.shortcuts_path)["shortcuts"].values())
        self.assertEqual(len(entries), 2)
        self.assertIn("Updated", window.status.text())
        self.assertEqual(entries[1]["appid"], -7)
        reference, profile_id = _launch_arguments(entries[1]["LaunchOptions"])
        self.assertEqual((reference, profile_id), (game.key, profile.id))
        self.assertIs(resolve_game(window.games, reference), game)

    def test_add_to_steam_asks_for_the_account(self):
        window = self.make_window()
        self.add_game(window)
        first, second = self.steam_setup(window, ("1001", "2002"))
        with patch.object(
            steam_shortcut_ui.QInputDialog,
            "getItem",
            return_value=("Account 2002", True),
        ) as get_item:
            window.steam_shortcuts.add_current()
        get_item.assert_called_once()
        self.assertEqual(len(load_shortcuts(first.shortcuts_path)["shortcuts"]), 1)
        self.assertEqual(len(load_shortcuts(second.shortcuts_path)["shortcuts"]), 1)
        with patch.object(QInputDialog, "getItem", return_value=("", False)):
            window.steam_shortcuts.add_current()
        self.assertEqual(len(load_shortcuts(second.shortcuts_path)["shortcuts"]), 1)

    def test_running_steam_is_closed_first_or_nothing_changes(self):
        window = self.make_window()
        self.add_game(window)
        (user,) = self.steam_setup(window)
        before = user.shortcuts_path.read_bytes()
        actions = window.steam_shortcuts
        running = {"value": True}
        actions.is_running = lambda _root: running["value"]
        window._steam_executable = lambda _root: ["steam"]
        with patch.object(
            steam_shortcut_ui.QMessageBox, "question", return_value=QMessageBox.No
        ):
            actions.add_current()
        self.assertEqual(user.shortcuts_path.read_bytes(), before)

        started: list[list[str]] = []
        actions.start_steam = started.append

        def close(_root, executable):
            self.assertEqual(executable, ["steam"])
            running["value"] = False
            return True

        actions.close_steam = close
        with patch.object(
            steam_shortcut_ui.QMessageBox, "question", return_value=QMessageBox.Yes
        ):
            actions.add_current()
        _wait(QThreadPool.globalInstance(), self.app)
        self.assertEqual(len(load_shortcuts(user.shortcuts_path)["shortcuts"]), 2)
        self.assertEqual(started, [["steam"]])

    def test_steam_that_does_not_close_changes_nothing(self):
        window = self.make_window()
        self.add_game(window)
        (user,) = self.steam_setup(window)
        before = user.shortcuts_path.read_bytes()
        actions = window.steam_shortcuts
        actions.is_running = lambda _root: True
        actions.close_steam = lambda _root, _executable: False
        window._steam_executable = lambda _root: ["steam"]
        with (
            patch.object(
                steam_shortcut_ui.QMessageBox, "question", return_value=QMessageBox.Yes
            ),
            patch.object(steam_shortcut_ui.QMessageBox, "warning") as warning,
        ):
            actions.add_current()
            _wait(QThreadPool.globalInstance(), self.app)
        warning.assert_called_once()
        self.assertEqual(user.shortcuts_path.read_bytes(), before)

    def test_remove_from_steam_lists_only_launcher_shortcuts(self):
        window = self.make_window()
        game = self.add_game(window)
        (user,) = self.steam_setup(window)
        window.steam_shortcuts.add_current()
        seen: list[RemoveShortcutsDialog] = []

        def exec_(dialog: RemoveShortcutsDialog) -> int:
            seen.append(dialog)
            return QDialog.Accepted

        with patch.object(RemoveShortcutsDialog, "exec", exec_):
            window.steam_shortcuts.remove_dialog()
        self.assertEqual(seen[0].list.count(), 1)
        self.assertEqual(seen[0].list.item(0).checkState(), Qt.Checked)
        self.assertIn(game.key, seen[0].list.item(0).text())
        entries = list(load_shortcuts(user.shortcuts_path)["shortcuts"].values())
        self.assertEqual([entry["AppName"] for entry in entries], ["Mine"])
        # Nothing left to remove.
        with patch.object(steam_shortcut_ui.QMessageBox, "information") as info:
            window.steam_shortcuts.remove_dialog()
        info.assert_called_once()


if __name__ == "__main__":
    unittest.main()
