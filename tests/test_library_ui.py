# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QItemSelectionModel, Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QDialog,
    QDialogButtonBox,
    QMessageBox,
)

from proton_launcher.couch_mode import CouchModeController, CouchView  # noqa: E402
from proton_launcher.gamepad import (  # noqa: E402
    BTN_TL,
    BTN_TR,
    EV_KEY,
    EV_SYN,
    SYN_REPORT,
    GamepadMonitor,
    GamepadState,
    InputEvent,
    NavAction,
)
from proton_launcher.library_panel import LibraryController  # noqa: E402
from proton_launcher.library_view import MAX_NOTES_LENGTH, LibraryFilter  # noqa: E402
from proton_launcher.models import (  # noqa: E402
    GameEntry,
    GameSource,
    ProtonInstallation,
)
from proton_launcher.profiles import ConfigStore  # noqa: E402
from proton_launcher.sessions import SessionRecord  # noqa: E402
from proton_launcher.tags_notes_dialog import TagsNotesDialog  # noqa: E402
from proton_launcher.ui import MainWindow  # noqa: E402


class LibraryUiTests(unittest.TestCase):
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
                "XDG_STATE_HOME": str(self.tmp / "state"),
                "XDG_RUNTIME_DIR": str(self.tmp / "runtime"),
                "XDG_CACHE_HOME": str(self.tmp / "cache"),
                "XDG_DATA_HOME": str(self.tmp / "data"),
            },
        )
        self.environment.start()
        self.config_path = self.tmp / "config.json"
        self.window = self.make_window()

    def make_window(self) -> MainWindow:
        window = MainWindow(ConfigStore(self.config_path))
        steam = self.tmp / "Steam"
        library = self.tmp / "Library"
        proton = self.tmp / "Proton" / "proton"
        proton.parent.mkdir(exist_ok=True)
        proton.touch()
        self.games = []
        for source, app_id, name in (
            (GameSource.STEAM, 10, "Alpha"),
            (GameSource.SHORTCUT, 43, "Bravo"),
            (GameSource.SHORTCUT, 44, "Charlie"),
        ):
            executable = library / name / "Game.exe"
            executable.parent.mkdir(parents=True, exist_ok=True)
            executable.touch()
            self.games.append(
                GameEntry(
                    source,
                    app_id,
                    name,
                    steam,
                    library,
                    shortcut_exe=str(executable) if app_id != 10 else "",
                    default_executable=str(executable) if app_id == 10 else "",
                )
            )
        # A fresh cached rating: selecting the Steam game must not fetch it.
        window.protondb_cache.put(10, "gold")
        installation = ProtonInstallation(
            "Test Proton", proton, proton.parent, "test", "test-proton"
        )
        window.games = list(self.games)
        window.protons = [installation]
        window.default_proton = installation
        window._populate_game_combo(self.games[0].key)
        window.game_changed()
        return window

    def tearDown(self):
        self.close(self.window)
        self.environment.stop()
        self.directory.cleanup()

    def close(self, window: MainWindow) -> None:
        if window.couch_mode is not None:
            window.couch_mode.exit()
        window.library.shutdown()
        window._force_quit = True
        window.close()
        self.app.processEvents()

    @property
    def library(self) -> LibraryController:
        return self.window.library

    def combo_keys(self) -> list[str]:
        combo = self.window.game_combo
        return [combo.itemData(index) for index in range(combo.count())]

    def sidebar_keys(self) -> list[str]:
        return self.library.sidebar.visible_keys()

    def tag(self, index: int, tags: list[str], notes: str = "") -> None:
        """Tag a game the way the dialog does: it edits the selected game."""
        previous = self.window.current_game().name
        self.select(self.games[index].name)
        self.library.set_tags_and_notes(self.games[index], tags, notes)
        self.select(previous)

    def select(self, name: str) -> None:
        key = next(game.key for game in self.games if game.name == name)
        self.window.game_combo.setCurrentIndex(self.window.game_combo.findData(key))

    # Filters.

    def test_filter_is_remembered_in_settings(self):
        self.library.toggle("sources", "shortcut")
        self.library.toggle("statuses", "never-played")
        self.assertEqual(self.library.filter_button.text(), "Filter (2)")
        self.close(self.window)
        stored = ConfigStore(self.config_path).settings["library_filter"]
        self.assertEqual(
            stored,
            {"sources": ["shortcut"], "statuses": ["never-played"], "tags": []},
        )
        self.window = self.make_window()
        self.assertEqual(
            self.window.library.filter,
            LibraryFilter(frozenset({"shortcut"}), frozenset({"never-played"})),
        )
        self.library.clear_filter()
        self.assertEqual(self.library.filter_button.text(), "Filter")
        self.assertEqual(len(self.combo_keys()), 3)

    def test_filter_menu_lists_sources_statuses_tags_and_clear(self):
        self.tag(0, ["Co-op"])
        self.library.filter_menu.aboutToShow.emit()
        labels = [action.text() for action in self.library.filter_menu.actions()]
        for label in ("Steam", "Non-Steam shortcut", "Running", "Has notes", "Co-op"):
            self.assertIn(label, labels)
        # Only sources the library has.
        self.assertNotIn("Lutris", labels)
        action = next(
            action
            for action in self.library.filter_menu.actions()
            if action.text() == "Co-op"
        )
        action.trigger()
        self.assertEqual(self.library.filter.tags, frozenset({"co-op"}))
        clear = next(
            action
            for action in self.library.filter_menu.actions()
            if action.text() == "Clear filters"
        )
        self.library.filter_menu.aboutToShow.emit()
        clear = next(
            action
            for action in self.library.filter_menu.actions()
            if action.text() == "Clear filters"
        )
        clear.trigger()
        self.assertFalse(self.library.filter.active)

    def test_selected_game_outside_the_filter_stays_selected_with_a_hint(self):
        alpha, bravo, charlie = self.games
        self.select("Bravo")
        self.window.named_profile_dirty = True
        profile = self.window.current_profile
        with patch.object(QMessageBox, "question") as question:
            self.library.toggle("sources", "steam")
        question.assert_not_called()
        self.assertEqual(self.window.current_game().key, bravo.key)
        self.assertIs(self.window.current_profile, profile)
        self.assertTrue(self.window.named_profile_dirty)
        self.assertEqual(self.combo_keys(), [alpha.key, bravo.key])
        self.assertIn("(outside filter)", self.window.game_combo.currentText())
        self.assertIn("1 of 3 games", self.window.game_count_label.text())
        self.assertIn("outside the filter", self.window.game_count_label.text())
        self.window.named_profile_dirty = False

        # Once the user moves on, the game drops out of the list.
        self.select("Alpha")
        self.window._populate_game_combo()
        self.assertEqual(self.combo_keys(), [alpha.key])
        self.assertNotIn("outside", self.window.game_count_label.text())
        self.assertNotIn(charlie.key, self.combo_keys())

    def test_running_filter_follows_sessions(self):
        self.library.toggle("statuses", "running")
        self.assertEqual(self.combo_keys(), [self.games[0].key])  # kept selection
        record = SessionRecord(
            "s", "primary", self.games[2].key, "Charlie", "/p", "systemd"
        )
        self.library.sessions_changed([record])
        self.assertIn(self.games[2].key, self.combo_keys())
        self.assertEqual(self.library.model.running, {self.games[2].key})
        self.assertEqual(self.window.current_game().key, self.games[0].key)

    # Tags and notes.

    def test_tags_and_notes_are_stored_and_shown(self):
        alpha = self.games[0]
        self.library.set_tags_and_notes(alpha, ["RPG", "Co-op"], "Use DXVK 1.10")
        data = self.window.store.game_data(alpha.key)
        self.assertEqual(data["tags"], ["RPG", "Co-op"])
        self.assertEqual(data["notes"], "Use DXVK 1.10")
        self.assertFalse(self.library.info_label.isHidden())
        self.assertIn("Has notes", self.library.info_label.text())
        self.assertIn("RPG", self.library.info_label.text())
        self.assertIn("✎", self.window.game_combo.itemText(0))
        self.assertIn("✎", self.library.notes_button.text())
        self.assertTrue(self.library.notes_button.text().startswith("Tags && notes"))
        saved = ConfigStore(self.config_path).data["games"][alpha.key]
        self.assertEqual(saved["notes"], "Use DXVK 1.10")

        self.library.set_tags_and_notes(alpha, [], "")
        data = self.window.store.game_data(alpha.key)
        self.assertNotIn("tags", data)
        self.assertNotIn("notes", data)
        self.assertTrue(self.library.info_label.isHidden())

    def test_tags_dialog_normalises_and_completes(self):
        dialog = TagsNotesDialog(
            "Alpha", ["RPG"], "", ["Co-op", "RPG", "Roguelike"], self.window
        )
        dialog.tags_edit.setText(" RPG , rpg,  long   name ,")
        self.assertEqual(dialog.tags(), ["RPG", "long name"])
        # Already-used tags are not offered again; completion keeps the rest.
        self.assertEqual(dialog.completer.model().stringList(), ["Co-op", "Roguelike"])
        dialog.tags_edit.setText("RPG, ro")
        self.assertEqual(dialog.completer.splitPath("RPG, ro"), ["ro"])
        index = dialog.completer.model().index(1, 0)
        self.assertEqual(dialog.completer.pathFromIndex(index), "RPG, Roguelike")
        dialog.notes_edit.setPlainText("x" * (MAX_NOTES_LENGTH + 1))
        save = dialog.buttons.button(QDialogButtonBox.Save)
        self.assertFalse(save.isEnabled())
        dialog.notes_edit.setPlainText(" note \r\n")
        self.assertTrue(save.isEnabled())
        self.assertEqual(dialog.notes(), "note")
        dialog.close()

    def test_edit_dialog_saves_through_the_controller(self):
        class Dialog(TagsNotesDialog):
            def exec(self):
                self.tags_edit.setText("Indie")
                self.notes_edit.setPlainText("hello")
                return QDialog.Accepted

        with patch("proton_launcher.library_panel.TagsNotesDialog", Dialog):
            self.library.notes_button.click()
        data = self.window.store.game_data(self.games[0].key)
        self.assertEqual((data["tags"], data["notes"]), (["Indie"], "hello"))
        self.library.toggle("statuses", "has-notes")
        self.select("Alpha")
        self.assertEqual(self.combo_keys(), [self.games[0].key])

    # PCGamingWiki.

    def test_pcgamingwiki_button_opens_the_app_id_or_a_search(self):
        button = self.library.pcgamingwiki_button
        self.assertTrue(button.isEnabled())
        with patch(
            "proton_launcher.library_panel.QDesktopServices.openUrl",
            return_value=True,
        ) as open_url:
            button.click()
            self.select("Bravo")
            button.click()
        urls = [call.args[0].toString() for call in open_url.call_args_list]
        self.assertEqual(urls[0], "https://www.pcgamingwiki.com/api/appid.php?appid=10")
        self.assertEqual(
            urls[1], "https://www.pcgamingwiki.com/wiki/Special:Search?search=Bravo"
        )

    # Sidebar.

    def test_sidebar_is_off_by_default_and_remembered(self):
        self.assertFalse(self.library.sidebar_action.isChecked())
        self.assertFalse(self.library.sidebar.isVisibleTo(self.window))
        self.library.sidebar_action.setChecked(True)
        self.assertTrue(self.library.sidebar.isVisibleTo(self.window))
        self.assertTrue(ConfigStore(self.config_path).settings["show_library_sidebar"])

    def test_sidebar_and_combo_stay_in_sync(self):
        self.library.sidebar_action.setChecked(True)
        sidebar = self.library.sidebar
        self.assertEqual(self.sidebar_keys(), self.combo_keys())
        self.assertEqual(sidebar.selected_key(), self.games[0].key)

        # Sidebar -> combo.
        index = sidebar.proxy.index(2, 0)
        sidebar.view.setCurrentIndex(index)
        self.assertEqual(self.window.current_game().name, "Charlie")
        # Combo -> sidebar.
        self.select("Bravo")
        self.assertEqual(sidebar.selected_key(), self.games[1].key)

        # Cancelling the unsaved-profile question keeps the old game in both.
        self.window.named_profile_dirty = True
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Cancel):
            sidebar.view.setCurrentIndex(sidebar.proxy.index(0, 0))
        self.assertEqual(self.window.current_game().name, "Bravo")
        self.assertEqual(sidebar.selected_key(), self.games[1].key)
        # The same through the combo.
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Cancel):
            self.select("Charlie")
        self.assertEqual(self.window.current_game().name, "Bravo")
        self.assertEqual(sidebar.selected_key(), self.games[1].key)
        self.window.named_profile_dirty = False

    def test_sidebar_search_filters_rows_only(self):
        self.library.sidebar_action.setChecked(True)
        sidebar = self.library.sidebar
        self.tag(2, ["Co-op"])
        QTest.keyClicks(sidebar.search_edit, "co-op")
        self.assertEqual(self.sidebar_keys(), [self.games[2].key])
        self.assertEqual(len(self.combo_keys()), 3)
        # Searching does not switch games.
        self.assertEqual(self.window.current_game().name, "Alpha")
        sidebar.search_edit.clear()
        self.assertEqual(len(self.sidebar_keys()), 3)
        self.assertEqual(sidebar.selected_key(), self.games[0].key)

    def click_sidebar_row(self, row: int) -> None:
        view = self.library.sidebar.view
        rect = view.visualRect(self.library.sidebar.proxy.index(row, 0))
        QTest.mouseClick(view.viewport(), Qt.LeftButton, Qt.NoModifier, rect.center())

    def test_clicking_sidebar_rows_picks_games(self):
        self.library.sidebar_action.setChecked(True)
        self.window.show()
        self.click_sidebar_row(1)
        self.assertEqual(self.window.current_game().name, "Bravo")
        self.assertEqual(self.library.sidebar.selected_key(), self.games[1].key)

    def test_clicking_a_search_result_picks_it(self):
        self.library.sidebar_action.setChecked(True)
        self.window.show()
        sidebar = self.library.sidebar
        self.tag(2, ["Co-op"])
        QTest.keyClicks(sidebar.search_edit, "co-op")
        # The selected game is hidden, so nothing in the list is selected.
        self.assertEqual(sidebar.view.selectionModel().selectedIndexes(), [])
        self.click_sidebar_row(0)
        self.assertEqual(self.window.current_game().name, "Charlie")
        self.assertEqual(sidebar.selected_key(), self.games[2].key)

    def test_moving_the_current_row_without_selecting_does_not_pick(self):
        self.library.sidebar_action.setChecked(True)
        sidebar = self.library.sidebar
        sidebar.view.selectionModel().setCurrentIndex(
            sidebar.proxy.index(2, 0), QItemSelectionModel.NoUpdate
        )
        self.assertEqual(self.window.current_game().name, "Alpha")

    def test_sidebar_rows_show_badges_and_load_thumbnails_lazily(self):
        self.library.sidebar_action.setChecked(True)
        self.window.resize(1000, 700)
        self.window.show()
        model = self.library.model
        self.assertEqual(self.library.tier(self.games[0]), "gold")
        self.assertEqual(self.library.tier(self.games[1]), "")
        with patch("proton_launcher.library_panel.game_artwork", return_value=None):
            model.data(model.index(0))
            model.data(model.index(0), Qt.DecorationRole)
            model.pool.waitForDone(2000)
            self.app.processEvents()
        self.assertIn(self.games[0].key, model.thumbnails)
        # Rows that were never painted load nothing.
        self.assertNotIn(self.games[2].key, model.thumbnails)
        # Painting a row with a cached tier and running dot does not fail.
        model.set_running({self.games[0].key})
        self.library.sidebar.view.viewport().repaint()
        self.window.hide()

    # Couch mode.

    def couch(self) -> CouchView:
        controller = CouchModeController(
            self.window,
            GamepadMonitor(dev_root=self.tmp / "dev", sys_root=self.tmp / "sys"),
        )
        controller.input_allowed = lambda: True
        self.window.couch_mode = controller
        self.window.enter_couch_mode()
        return controller.view

    def test_couch_tabs_switch_with_page_keys_and_shoulder_buttons(self):
        self.tag(1, ["Co-op"])
        self.window.store.game_data(self.games[2].key)["favorite"] = True
        view = self.couch()
        self.assertEqual(
            [tab.label for tab in view.tabs],
            ["All", "Favourites", "Recent", "Co-op", "Steam", "Non-Steam shortcut"],
        )
        self.assertEqual(view.tab_bar.labels[0], "All")
        self.assertEqual(len(view.games), 3)
        QTest.keyClick(view, Qt.Key_PageDown)
        self.assertEqual(view.tab_id, "favorites")
        self.assertEqual([game.name for game in view.games], ["Charlie"])
        QTest.keyClick(view, Qt.Key_PageUp)
        QTest.keyClick(view, Qt.Key_PageUp)
        self.assertEqual(view.tab_id, "source:shortcut")
        self.assertEqual([game.name for game in view.games], ["Charlie", "Bravo"])
        with patch.object(QApplication, "activeModalWidget", return_value=None):
            self.window.couch_mode.gamepad_action("next-tab", "/dev/input/event3")
        self.assertEqual(view.tab_id, "all")
        view.handle_action(NavAction.NEXT_TAB)
        view.handle_action(NavAction.NEXT_TAB)
        view.handle_action(NavAction.NEXT_TAB)
        self.assertEqual(view.tab_id, "tag:co-op")
        self.assertEqual([game.name for game in view.games], ["Bravo"])
        # Shoulder buttons do nothing while a menu is open.
        view.open_menu()
        view.handle_action(NavAction.NEXT_TAB)
        self.assertEqual(view.tab_id, "tag:co-op")
        self.assertTrue(view.menu.opened)

    def test_couch_tab_keeps_the_focused_game_when_listed(self):
        self.window.store.game_data(self.games[1].key)["favorite"] = True
        view = self.couch()
        view.handle_action(NavAction.RIGHT)
        view.handle_action(NavAction.RIGHT)
        focused = view.focused_game().key
        view.handle_action(NavAction.NEXT_TAB)
        self.assertEqual(view.tab_id, "favorites")
        self.assertEqual(view.focused_game().key, self.games[1].key)
        view.handle_action(NavAction.PREVIOUS_TAB)
        self.assertEqual(view.focused_game().key, self.games[1].key)
        self.assertNotEqual(focused, "")

    def test_couch_recent_tab_and_tile_badges(self):
        store = self.window.store
        store.record_playtime(self.games[2].key, 5400, time.time())
        store.record_playtime(self.games[1].key, 60, time.time() - 60)
        view = self.couch()
        self.assertEqual(view.grid.badges[self.games[0].key], ("gold", ""))
        self.assertEqual(view.grid.badges[self.games[2].key], ("", "1.5 h"))
        view.handle_action(NavAction.NEXT_TAB)
        view.handle_action(NavAction.NEXT_TAB)
        self.assertEqual(view.tab_id, "recent")
        self.assertEqual([game.name for game in view.games], ["Charlie", "Bravo"])
        view.grid.resize(1200, 800)
        view.grid.repaint()


class ShoulderButtonTests(unittest.TestCase):
    def press(self, code: int) -> list[NavAction]:
        state = GamepadState()
        actions = []
        for event in (
            InputEvent(EV_KEY, code, 1),
            InputEvent(EV_SYN, SYN_REPORT, 0),
            InputEvent(EV_KEY, code, 2),
            InputEvent(EV_KEY, code, 0),
            InputEvent(EV_SYN, SYN_REPORT, 0),
        ):
            actions.extend(state.feed(event, 0.0))
        return actions

    def test_lb_and_rb_switch_tabs_once_per_press(self):
        self.assertEqual(self.press(BTN_TL), [NavAction.PREVIOUS_TAB])
        self.assertEqual(self.press(BTN_TR), [NavAction.NEXT_TAB])


if __name__ == "__main__":
    unittest.main()
