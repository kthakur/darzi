"""The lock file and the control channel of the approval server (design 5.5).

One approval server runs for each data root. It holds an exclusive `flock` on
a lock file in the system temporary folder for its life (the same form as the
run lock of `darzi.runs.lock`), and writes one JSON line into it: its process
id, its port and the path of its control socket.

The control socket is a Unix socket in a new private folder (mode 0700) in the
system temporary folder. It is not on the TCP port, so a device on the private
network cannot reach it. `facts approve --request` sends one JSON line on it
(only the target paths) and reads one JSON line back.

The lock file and the control socket must belong to the current user. A lock
file that is a symbolic link, a named pipe or another file that is not a
regular file is refused.
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import socket
import stat
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from darzi.facts.repo import InputError
from darzi.runs.localweb import strict_json

LOCK_PREFIX = "darzi-approve-"
LOCK_SUFFIX = ".lock"
LOCK_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
# The private folder of the control socket, and the name of the socket.
CONTROL_PREFIX = "darzi-approve-ctl-"
CONTROL_NAME = "control"
# The largest lock file content and the largest control message, in bytes.
MAX_INFO = 4096
MAX_MESSAGE = 64 * 1024
# The largest reply of the server, in bytes.
MAX_REPLY = 1024 * 1024


@dataclass(frozen=True)
class LockInfo:
    """What the server writes into its lock file."""

    pid: int
    port: int
    socket: Path


def lock_path(repo: Path) -> Path:
    """Return the lock file of the approval server of the data root `repo`.

    The name holds the SHA-256 hash of the resolved data root path, so the
    same data root always gives the same lock file.
    """
    key = hashlib.sha256(os.fsencode(repo.resolve())).hexdigest()[:32]
    return Path(tempfile.gettempdir()) / f"{LOCK_PREFIX}{key}{LOCK_SUFFIX}"


def _bad_file(path: Path) -> InputError:
    return InputError(
        f"the lock file {path} is not a regular file of this user. "
        "Check the temporary folder."
    )


def _check_fd(fd: int, path: Path) -> None:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        raise _bad_file(path)
    if info.st_nlink != 1:
        # A hard link: a write to the lock file would change the other file.
        raise InputError(
            f"the lock file {path} has {info.st_nlink} hard links; it must have "
            "one. Remove the file and check the temporary folder."
        )


class ServerLock:
    """The lock of a running approval server. The system releases it at exit."""

    def __init__(self, path: Path, fd: int) -> None:
        """Keep the open, locked file `fd` of `path`."""
        self.path = path
        self.fd = fd
        info = os.fstat(fd)
        self.identity = (info.st_dev, info.st_ino)

    def write_info(self, info: LockInfo) -> None:
        """Write the one JSON line of `info` into the lock file."""
        data = {"pid": info.pid, "port": info.port, "socket": str(info.socket)}
        line = (json.dumps(data) + "\n").encode("utf-8")
        os.ftruncate(self.fd, 0)
        os.pwrite(self.fd, line, 0)
        os.fsync(self.fd)

    def still_ours(self) -> bool:
        """Return True when the lock path is still the file that this lock holds."""
        try:
            info = os.lstat(self.path)
        except OSError:
            return False
        return (info.st_dev, info.st_ino) == self.identity

    def release(self) -> None:
        """Empty the lock file, then close it (this also releases the lock)."""
        try:
            os.ftruncate(self.fd, 0)
        except OSError:
            pass
        os.close(self.fd)


def take_lock(repo: Path) -> ServerLock | None:
    """Take the lock of the approval server of `repo`; None when it is held.

    Raise InputError when the lock file cannot be opened or is not a regular
    file of the current user.
    """
    path = lock_path(repo)
    try:
        # O_NOFOLLOW refuses a symbolic link; O_NONBLOCK refuses a named pipe
        # with no reader at once.
        fd = os.open(path, LOCK_FLAGS, 0o600)
    except (OSError, RuntimeError) as exc:
        raise InputError(
            f"cannot open the lock file {path}: {exc}. Check the temporary folder."
        ) from exc
    try:
        _check_fd(fd, path)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BaseException as exc:
        os.close(fd)
        if isinstance(exc, OSError) and exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN):
            return None
        if isinstance(exc, OSError):
            raise InputError(
                f"cannot lock {path}: {exc.strerror}. Check the temporary folder."
            ) from exc
        raise
    return ServerLock(path, fd)


def _open_existing(path: Path) -> int | None:
    try:
        fd = os.open(path, READ_FLAGS)
    except FileNotFoundError:
        return None
    except (OSError, RuntimeError) as exc:
        raise InputError(
            f"cannot open the lock file {path}: {exc}. Check the temporary folder."
        ) from exc
    try:
        _check_fd(fd, path)
    except BaseException:
        os.close(fd)
        raise
    return fd


def is_held(repo: Path) -> bool:
    """Return True when an approval server of `repo` holds its lock now.

    Raise InputError when the lock file is not a regular file of this user.
    """
    path = lock_path(repo)
    fd = _open_existing(path)
    if fd is None:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN):
            return True
        raise InputError(
            f"cannot lock {path}: {exc.strerror}. Check the temporary folder."
        ) from exc
    finally:
        os.close(fd)
    return False


def read_info(repo: Path) -> LockInfo | None:
    """Return what the server wrote into the lock file of `repo`, or None.

    None means: no lock file, or no complete and good line in it yet. Raise
    InputError when the lock file is not a regular file of this user.
    """
    path = lock_path(repo)
    fd = _open_existing(path)
    if fd is None:
        return None
    try:
        data = os.read(fd, MAX_INFO + 1)
    finally:
        os.close(fd)
    if len(data) > MAX_INFO or not data.endswith(b"\n"):
        return None
    try:
        parsed = strict_json(data)
    except ValueError:
        return None
    pid: Any = parsed.get("pid")
    port: Any = parsed.get("port")
    where: Any = parsed.get("socket")
    if set(parsed) != {"pid", "port", "socket"}:
        return None
    if type(pid) is not int or type(port) is not int or not isinstance(where, str):
        return None
    if pid <= 0 or control_problem(Path(where)):
        return None
    return LockInfo(pid, port, Path(where))


# --- The control socket -------------------------------------------------------


def control_problem(path: Path) -> str:
    """Return why `path` is not a control socket of this user, or "" when it is.

    The socket must be `<temporary folder>/darzi-approve-ctl-*/control`, the
    folder must belong to this user with no access for others, and the socket
    must belong to this user.
    """
    folder = path.parent
    if (
        path.name != CONTROL_NAME
        or folder.parent != Path(tempfile.gettempdir())
        or not folder.name.startswith(CONTROL_PREFIX)
    ):
        return f"{path} is not a control socket of darzi"
    try:
        folder_info = os.lstat(folder)
        sock_info = os.lstat(path)
    except OSError as exc:
        return f"cannot read {path}: {exc.strerror}"
    uid = os.getuid()
    if (
        not stat.S_ISDIR(folder_info.st_mode)
        or folder_info.st_uid != uid
        or folder_info.st_mode & 0o077
    ):
        return f"the folder {folder} is not a private folder of this user"
    if not stat.S_ISSOCK(sock_info.st_mode) or sock_info.st_uid != uid:
        return f"{path} is not a socket of this user"
    return ""


def make_control() -> tuple[socket.socket, Path]:
    """Make the listening control socket in a new private folder.

    Raise OSError when it cannot be made, and InputError when the new socket
    fails `control_problem()`.
    """
    folder = Path(tempfile.mkdtemp(prefix=CONTROL_PREFIX))
    path = folder / CONTROL_NAME
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.bind(os.fspath(path))
        os.chmod(path, 0o600)
        sock.listen(8)
        problem = control_problem(path)
        if problem:
            raise InputError(f"{problem}. Check the temporary folder.")
    except BaseException:
        sock.close()
        remove_control(path)
        raise
    return sock, path


def remove_control(path: Path) -> None:
    """Remove the control socket and its folder. A missing file is no error."""
    try:
        path.unlink(missing_ok=True)
        path.parent.rmdir()
    except OSError:
        pass


def connect_control(path: Path, timeout: float) -> socket.socket:
    """Connect to the control socket `path`; raise OSError when it fails."""
    problem = control_problem(path)
    if problem:
        raise OSError(problem)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout)
        sock.connect(os.fspath(path))
    except BaseException:
        sock.close()
        raise
    return sock


def send_message(sock: socket.socket, data: dict[str, Any]) -> None:
    """Send `data` as one JSON line."""
    sock.sendall((json.dumps(data) + "\n").encode("utf-8"))


def read_message(
    sock: socket.socket,
    limit: int,
    deadline: float,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Read one JSON line of at most `limit` bytes before `deadline`.

    Raise TimeoutError at the deadline, and ValueError for a line that is too
    long, incomplete or not a JSON object.
    """
    data = b""
    while not data.endswith(b"\n"):
        left = deadline - clock()
        if left <= 0:
            raise TimeoutError("no complete message in time")
        sock.settimeout(left)
        chunk = sock.recv(min(65536, limit + 1 - len(data)))
        if not chunk:
            raise ValueError("the message is not complete")
        data += chunk
        if len(data) > limit:
            raise ValueError("the message is too long")
    return strict_json(data)
