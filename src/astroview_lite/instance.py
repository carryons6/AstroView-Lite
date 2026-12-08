"""One window per user: a later launch hands its files to the running window.

The first process takes a lock file and listens on a local socket (a named
pipe on Windows). Later processes connect, send their paths and exit, so a
double-click in Explorer opens the file in the window that is already there
instead of starting a second copy.
"""
from __future__ import annotations

import getpass
import json
import os
import re
import sys
import time

from PySide6.QtCore import QDir, QLockFile, QObject, Signal
from PySide6.QtNetwork import QLocalServer, QLocalSocket

CONNECT_MS = 500
REPLY_MS = 3000
CLAIM_WAIT_S = 5.0


def server_name() -> str:
    try:
        user = getpass.getuser()
    except Exception:
        user = "user"
    return "AstroViewLite-" + (re.sub(r"[^A-Za-z0-9_.-]", "_", user) or "user")


def _allow_foreground() -> None:
    """Let the running window come to the front (Windows keeps that right for the active process)."""
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.user32.AllowSetForegroundWindow(-1)  # ASFW_ANY
        except Exception:
            pass


def forward(paths: list[str], name: str, timeout_ms: int = CONNECT_MS, reply_ms: int = REPLY_MS) -> bool:
    """Send paths to a running window. False when no window is listening."""
    socket = QLocalSocket()
    socket.connectToServer(name)
    if not socket.waitForConnected(timeout_ms):
        return False
    _allow_foreground()
    data = (json.dumps({"paths": paths}) + "\n").encode("utf-8")
    if socket.write(data) != len(data):
        socket.abort()
        return False
    socket.flush()
    # On Windows waitForBytesWritten() may report a timeout and finish the write
    # on the next call, or report False when nothing was left to write. Its
    # result is not trusted: wait until the queue is empty or time is up.
    deadline = time.monotonic() + timeout_ms / 1000
    while socket.bytesToWrite() > 0 and time.monotonic() < deadline:
        socket.waitForBytesWritten(50)
    if socket.bytesToWrite() > 0:
        socket.abort()
        return False
    socket.waitForReadyRead(reply_ms)  # the reply only confirms; the request is already delivered
    socket.disconnectFromServer()
    return True


class InstanceServer(QObject):
    pathsReceived = Signal(list)

    def __init__(self, name: str, parent=None):
        super().__init__(parent)
        self.name = name
        self._lock: QLockFile | None = None  # held for the life of the process
        self._clients: dict[QLocalSocket, bytearray] = {}  # connection -> bytes received so far
        self._server = QLocalServer(self)
        self._server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        self._server.newConnection.connect(self._accept)

    def listen(self) -> bool:
        if self._server.listen(self.name):
            return True
        QLocalServer.removeServer(self.name)  # stale socket file after a crash (Unix)
        return self._server.listen(self.name)

    def close(self) -> None:
        for socket in list(self._clients):
            self._drop(socket, abort=True)
        self._server.close()
        if self._lock is not None:
            self._lock.unlock()
            self._lock = None

    # Slots are bound methods (no lambdas capturing self), and each connection
    # is found through sender(): no hidden references keep objects alive or
    # delete them at an unexpected moment.
    def _accept(self) -> None:
        while self._server.hasPendingConnections():
            socket = self._server.nextPendingConnection()
            self._clients[socket] = bytearray()
            socket.readyRead.connect(self._on_ready_read)
            socket.disconnected.connect(self._on_disconnected)
            if socket.bytesAvailable():
                self._read(socket)

    def _on_ready_read(self) -> None:
        socket = self.sender()
        if socket in self._clients:
            self._read(socket)

    def _on_disconnected(self) -> None:
        socket = self.sender()
        if socket in self._clients:
            self._drop(socket)

    def _drop(self, socket: QLocalSocket, abort: bool = False) -> None:
        self._clients.pop(socket, None)
        socket.readyRead.disconnect(self._on_ready_read)
        socket.disconnected.disconnect(self._on_disconnected)
        if abort:
            socket.abort()
        socket.deleteLater()

    def _read(self, socket: QLocalSocket) -> None:
        buffer = self._clients[socket]
        if b"\n" in buffer:
            return  # this connection's message was already handled
        buffer += bytes(socket.readAll())
        if b"\n" not in buffer:
            return
        line = bytes(buffer).split(b"\n", 1)[0]
        try:
            paths = [str(p) for p in json.loads(line.decode("utf-8")).get("paths", [])]
        except (ValueError, AttributeError):
            paths = []
        socket.write(b"ok\n")
        socket.flush()
        self.pathsReceived.emit(paths)


def claim_or_forward(paths: list[str], name: str | None = None,
                     wait_s: float = CLAIM_WAIT_S) -> tuple[bool, InstanceServer | None]:
    """Hand ``paths`` to a running window, or become the window others hand theirs to.

    Returns (True, None) when another process took the paths, (False, server)
    when this process is now the primary one, and (False, None) when neither
    worked (the caller just opens its own window).
    """
    name = name or server_name()
    lock = QLockFile(os.path.join(QDir.tempPath(), name + ".lock"))
    lock.setStaleLockTime(0)  # only a dead owner makes the lock stale
    deadline = time.monotonic() + wait_s
    while True:
        if forward(paths, name):
            return True, None
        if lock.tryLock(0):
            server = InstanceServer(name)
            if server.listen():
                server._lock = lock
                return False, server
            lock.unlock()
            return False, None
        if time.monotonic() > deadline:
            return False, None
        time.sleep(0.1)  # another launch is starting up its window right now
