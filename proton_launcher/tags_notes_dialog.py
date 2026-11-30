# SPDX-License-Identifier: GPL-3.0-only
"""Edit one game's tags and plain-text notes."""

from __future__ import annotations

from PySide6.QtCore import QStringListModel, Qt
from PySide6.QtWidgets import (
    QCompleter,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QWidget,
)

from .library_view import (
    MAX_NOTES_LENGTH,
    MAX_TAG_LENGTH,
    MAX_TAGS,
    normalize_notes,
    normalize_tags,
    tag_key,
)


class TagCompleter(QCompleter):
    """Complete the tag after the last comma, keeping the tags before it."""

    def __init__(self, tags: list[str], parent: QWidget | None = None):
        super().__init__(parent)
        self.setModel(QStringListModel(tags, self))
        self.setCaseSensitivity(Qt.CaseInsensitive)
        self.setFilterMode(Qt.MatchStartsWith)

    def splitPath(self, path: str) -> list[str]:  # noqa: N802 - Qt override
        return [path.rsplit(",", 1)[-1].strip()]

    def pathFromIndex(self, index) -> str:  # noqa: N802 - Qt override
        tag = str(self.model().data(index, Qt.DisplayRole) or "")
        widget = self.widget()
        text = widget.text() if isinstance(widget, QLineEdit) else ""
        before = text.rsplit(",", 1)[0] if "," in text else ""
        return f"{before.rstrip()}, {tag}" if before.strip() else tag


class TagsNotesDialog(QDialog):
    def __init__(
        self,
        game_name: str,
        tags: list[str],
        notes: str,
        known_tags: list[str],
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.setWindowTitle(f"Tags & notes: {game_name}")
        self.setMinimumSize(520, 380)
        form = QFormLayout(self)
        self.tags_edit = QLineEdit(", ".join(tags))
        self.tags_edit.setPlaceholderText("Comma-separated, e.g. co-op, finished")
        self.tags_edit.setToolTip(
            f"Up to {MAX_TAGS} tags of {MAX_TAG_LENGTH} characters; "
            "tags group games in the Filter menu and in couch mode"
        )
        own = {tag_key(tag) for tag in tags}
        self.completer = TagCompleter(
            [tag for tag in known_tags if tag_key(tag) not in own], self
        )
        self.tags_edit.setCompleter(self.completer)
        form.addRow("Tags", self.tags_edit)
        self.tags_status = QLabel()
        self.tags_status.setStyleSheet("color: palette(mid);")
        form.addRow("", self.tags_status)
        self.notes_edit = QPlainTextEdit(notes)
        self.notes_edit.setPlaceholderText(
            "Fixes, settings that worked, where you left off…"
        )
        form.addRow("Notes", self.notes_edit)
        self.notes_status = QLabel()
        form.addRow("", self.notes_status)
        self.buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        form.addRow(self.buttons)
        self.tags_edit.textChanged.connect(self._update_status)
        self.notes_edit.textChanged.connect(self._update_status)
        self._update_status()

    def tags(self) -> list[str]:
        return normalize_tags(self.tags_edit.text())

    def notes(self) -> str:
        return normalize_notes(self.notes_edit.toPlainText())

    def _update_status(self) -> None:
        raw = [item for item in self.tags_edit.text().split(",") if item.strip()]
        tags = self.tags()
        text = f"{len(tags)} of {MAX_TAGS} tags"
        if len(raw) > MAX_TAGS:
            text += f"; tags after the {MAX_TAGS}th are dropped"
        elif any(len(" ".join(item.split())) > MAX_TAG_LENGTH for item in raw):
            text += f"; long tags are cut to {MAX_TAG_LENGTH} characters"
        self.tags_status.setText(text)
        length = len(self.notes_edit.toPlainText())
        too_long = length > MAX_NOTES_LENGTH
        self.notes_status.setText(f"{length} / {MAX_NOTES_LENGTH} characters")
        self.notes_status.setStyleSheet(
            "color: #d64545;" if too_long else "color: palette(mid);"
        )
        self.buttons.button(QDialogButtonBox.Save).setEnabled(not too_long)
