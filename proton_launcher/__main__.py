# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
from copy import deepcopy
from pathlib import Path

from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QApplication, QInputDialog, QMessageBox

from .profiles import ConfigStore, ConfigValidationError, ConfigValidator
from .ui import MainWindow

# How long a second invocation waits for a starting instance to answer.
STARTUP_WAIT_SECONDS = 30.0


def _recover_store(app: QApplication) -> ConfigStore | None:
    del app
    while True:
        try:
            return ConfigStore()
        except ConfigValidationError as exc:
            box = QMessageBox()
            box.setIcon(QMessageBox.Critical)
            box.setWindowTitle("Configuration needs attention")
            details = "\n".join(
                f"{issue.path}: {issue.message}" for issue in exc.issues
            )
            box.setText(str(exc))
            if details:
                box.setDetailedText(details)
            backup = exc.path.with_name(f"{exc.path.name}.bak.1")
            restore = box.addButton("Restore last good backup", QMessageBox.AcceptRole)
            restore.setEnabled(backup.is_file())
            repair = box.addButton("Repair invalid values…", QMessageBox.ActionRole)
            repair.setEnabled(bool(exc.issues) and exc.path.is_file())
            open_button = box.addButton("Open config folder", QMessageBox.ActionRole)
            retry = box.addButton("Retry", QMessageBox.ActionRole)
            temporary = box.addButton(
                "Use temporary read-only defaults", QMessageBox.ActionRole
            )
            exit_button = box.addButton(QMessageBox.Close)
            box.exec()
            clicked = box.clickedButton()
            if clicked == restore:
                try:
                    shutil.copy2(backup, exc.path)
                except OSError as restore_error:
                    QMessageBox.critical(None, "Restore failed", str(restore_error))
                continue
            if clicked == repair:
                _interactive_repair(exc)
                continue
            if clicked == open_button:
                exc.path.parent.mkdir(parents=True, exist_ok=True)
                QDesktopServices.openUrl(QUrl.fromLocalFile(str(exc.path.parent)))
                continue
            if clicked == retry:
                continue
            if clicked == temporary:
                path = (
                    Path(tempfile.mkdtemp(prefix="proton-launcher-read-only-"))
                    / "config.json"
                )
                return ConfigStore(path, read_only=True)
            if clicked == exit_button:
                return None


def _find_json_value(value, wanted: str, path: str = "$"):
    if path == wanted:
        return None, None, value
    if isinstance(value, dict):
        for key, child in value.items():
            child_path = f"{path}.{key}"
            if child_path == wanted:
                return value, key, child
            result = _find_json_value(child, wanted, child_path)
            if result is not None:
                return result
        # Validator errors also name keys that are absent (e.g. a missing
        # schema_version); attach them here so the replacement does not become
        # the whole document.
        if wanted.startswith(f"{path}."):
            remainder = wanted[len(path) + 1 :]
            if "." not in remainder:
                return value, remainder, None
    return None


def _interactive_repair(error: ConfigValidationError) -> None:
    try:
        original = json.loads(error.path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        QMessageBox.warning(None, "Cannot repair interactively", str(exc))
        return
    repaired = deepcopy(original)
    for issue in error.issues:
        if issue.severity != "error":
            continue
        located = _find_json_value(repaired, issue.path)
        current = located[2] if located else None
        prompt = (
            f"{issue.path}\n{issue.message}\n\n"
            "Enter the replacement as JSON. Strings need double quotes."
        )
        text, accepted = QInputDialog.getMultiLineText(
            None,
            "Repair configuration value",
            prompt,
            json.dumps(current, indent=2),
        )
        if not accepted:
            return
        try:
            replacement = json.loads(text)
        except json.JSONDecodeError as exc:
            QMessageBox.warning(
                None,
                "Invalid replacement",
                f"Line {exc.lineno}, column {exc.colno}: {exc.msg}",
            )
            return
        if located is None or located[0] is None:
            repaired = replacement
        else:
            parent, key, _old = located
            parent[key] = replacement
    report = ConfigValidator.validate(repaired)
    if report.errors:
        QMessageBox.warning(
            None,
            "Configuration still invalid",
            "\n".join(f"{item.path}: {item.message}" for item in report.errors),
        )
        return
    final = report.repaired or repaired
    error.path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix="config-repair-", dir=error.path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(final, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, error.path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _list_games() -> int:
    from .cli import short_reference
    from .steam import discover_games

    try:
        store = ConfigStore(read_only=True)
    except ConfigValidationError as error:
        print(f"Configuration error: {error}", file=sys.stderr)
        return 1
    settings = store.settings
    games, _issues = discover_games(
        settings["custom_steam_roots"], settings["custom_libraries"]
    )
    for game in sorted(games, key=lambda item: item.name.casefold()):
        print(f"{short_reference(game, games)}\t{game.name}")
        for profile in (
            store.profiles(game.key) if game.key in store.data["games"] else []
        ):
            print(f"    profile {profile.id}\t{profile.name}")
    return 0


def main(argv: list[str] | None = None) -> int:
    from .cli import build_parser
    from .instance import InstanceLock, InstanceServer, forward_request

    arguments = sys.argv[1:] if argv is None else argv
    parser = build_parser()
    # Qt consumes its own options (for example -platform) from sys.argv.
    options, _unknown = parser.parse_known_args(arguments)
    if options.list:
        return _list_games()
    if options.profile and not options.launch:
        parser.error("--profile requires --launch")

    app = QApplication(sys.argv)
    app.setApplicationName("Proton Launcher")
    app.setQuitOnLastWindowClosed(False)
    request = {
        "launch": options.launch or "",
        "profile": options.profile,
        "show": not options.launch and not options.hidden,
    }
    lock = InstanceLock()
    if not lock.acquire():
        # Another instance owns the name; it may still be starting up.
        deadline = time.monotonic() + STARTUP_WAIT_SECONDS
        reply = forward_request(request)
        while reply is None and time.monotonic() < deadline:
            time.sleep(0.2)
            reply = forward_request(request)
        if reply is None:
            print(
                "Another Proton Launcher is running but did not answer",
                file=sys.stderr,
            )
            return 1
        message = str(reply.get("message", ""))
        if not reply.get("ok", False):
            print(
                message or "The running Proton Launcher rejected the request",
                file=sys.stderr,
            )
            return 1
        if message and options.launch:
            print(message)
        return 0

    # Listen before the slow startup so later invocations wait for this one
    # instead of starting a second window; requests queue until it is ready.
    server = InstanceServer(app)
    server.listen()
    store = _recover_store(app)
    if store is None:
        return 1
    try:
        window = MainWindow(store)
    except Exception as exc:
        QMessageBox.critical(None, "Proton Launcher could not start", str(exc))
        return 1
    if options.launch:
        ok, message = window.launch_from_request(options.launch, options.profile)
        server.set_handler(window.handle_instance_request)
        if ok and not options.hidden:
            window.exit_after_request_sessions()
        elif not ok:
            print(message, file=sys.stderr)
            window.show()
    else:
        server.set_handler(window.handle_instance_request)
        if not (options.hidden and window.tray.isVisible()):
            window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
