# SPDX-License-Identifier: GPL-3.0-only
"""Single-instance handoff: a second invocation forwards its request and exits."""

from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject
from PySide6.QtNetwork import QLocalServer, QLocalSocket

CONNECT_TIMEOUT_MS = 500
# The running instance answers after the launch is built, which can include a
# save backup or a question about unsaved profile changes.
REPLY_TIMEOUT_MS = 120000


def server_name() -> str:
    # The override lets tests and side-by-side checkouts run separate instances.
    return (
        os.environ.get("PROTON_LAUNCHER_INSTANCE") or f"proton-launcher-{os.getuid()}"
    )


def lock_path(name: str | None = None) -> Path:
    from .sessions import runtime_root

    return runtime_root() / f"{name or server_name()}.lock"


class InstanceLock:
    """Exclusive ownership of the instance name for the life of the process.

    A socket alone cannot tell a stale file from a server that is still
    starting, so the first process to take this lock owns the name and is the
    only one allowed to replace the socket.
    """

    def __init__(self, name: str | None = None):
        self.path = lock_path(name)
        self._handle = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self.path, "a+", encoding="utf-8")
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.close()
            return False
        self._handle = handle
        return True

    def release(self) -> None:
        if self._handle is not None:
            self._handle.close()
            self._handle = None


def forward_request(
    request: dict[str, Any], name: str | None = None
) -> dict[str, Any] | None:
    """Send ``request`` to a running instance; None when no instance answers."""
    socket = QLocalSocket()
    socket.connectToServer(name or server_name())
    if not socket.waitForConnected(CONNECT_TIMEOUT_MS):
        return None
    socket.write(json.dumps(request).encode() + b"\n")
    socket.flush()
    socket.waitForBytesWritten(CONNECT_TIMEOUT_MS)
    data = b""
    while b"\n" not in data:
        if not socket.waitForReadyRead(REPLY_TIMEOUT_MS):
            break
        data += bytes(socket.readAll())
    socket.disconnectFromServer()
    try:
        reply = json.loads(data.split(b"\n", 1)[0] or b"{}")
    except ValueError:
        reply = {}
    return reply if isinstance(reply, dict) else {}


class InstanceServer(QObject):
    """Receive requests from later invocations and answer each one."""

    def __init__(self, parent: QObject | None = None, name: str | None = None):
        super().__init__(parent)
        self.name = name or server_name()
        self.server = QLocalServer(self)
        self.server.newConnection.connect(self._accept)
        self._handler = None
        self._pending: list[tuple[dict[str, Any], Any]] = []

    def listen(self) -> bool:
        """Listen on the name; call only while holding the InstanceLock."""
        if self.server.listen(self.name):
            return True
        # The lock proves no live instance owns the name, so this socket file
        # was left behind by a crashed one.
        QLocalServer.removeServer(self.name)
        return self.server.listen(self.name)

    def set_handler(self, handler) -> None:
        """Deliver requests to ``handler(request, reply)``, including queued ones."""
        self._handler = handler
        pending, self._pending = self._pending, []
        for request, reply in pending:
            handler(request, reply)

    def _dispatch(self, request: dict[str, Any], reply) -> None:
        if self._handler is None:
            self._pending.append((request, reply))
        else:
            self._handler(request, reply)

    def _accept(self) -> None:
        while self.server.hasPendingConnections():
            socket = self.server.nextPendingConnection()
            buffer = bytearray()

            def read(socket=socket, buffer=buffer) -> None:
                buffer.extend(bytes(socket.readAll()))
                if b"\n" not in buffer:
                    return
                socket.readyRead.disconnect()
                line = bytes(buffer).split(b"\n", 1)[0]
                try:
                    request = json.loads(line)
                except ValueError:
                    request = None
                if not isinstance(request, dict):
                    self._reply(socket, {"ok": False, "error": "Invalid request"})
                    return
                self._dispatch(
                    request, lambda reply, socket=socket: self._reply(socket, reply)
                )

            socket.readyRead.connect(read)
            if socket.bytesAvailable():
                read()

    @staticmethod
    def _reply(socket: QLocalSocket, reply: dict[str, Any]) -> None:
        if socket.state() != QLocalSocket.ConnectedState:
            return
        socket.write(json.dumps(reply).encode() + b"\n")
        socket.flush()
        socket.disconnectFromServer()
