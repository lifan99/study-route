"""Only the caller's SQLite data root and server-issued IDs can select physical objects."""

import os
import re
import stat
import unicodedata
from contextlib import contextmanager
from pathlib import Path

AVAILABLE = (
    os.name == "posix"
    and os.open in os.supports_dir_fd
    and os.stat in os.supports_dir_fd
    and hasattr(os, "O_NOFOLLOW")
    and hasattr(os, "O_DIRECTORY")
)
MAX_BYTES = 1024 * 1024
_ID = re.compile("[0-9a-f]{32}")


def relative(name: str, *, folder=False) -> str:
    """A logical display name. No segment is ever interpolated into an OS path."""
    if folder and not name:
        return ""
    if (
        not name
        or len(name) > 240
        or '"' in name
        or any(ch in "\\:" or unicodedata.category(ch).startswith("C") for ch in name)
        or any(part.strip() != part or part in {"", ".", ".."} for part in name.split("/"))
    ):
        raise ValueError("请使用工作区内的相对路径")
    if not folder and Path(name).suffix.lower() not in {".txt", ".md", ".csv", ".json"}:
        raise ValueError("仅支持 UTF-8 的 TXT、Markdown、CSV 和 JSON 文件")
    return name


def decode(raw: bytes) -> str:
    if len(raw) > MAX_BYTES:
        raise ValueError("工作区文本文件不能超过 1 MiB")
    if b"\0" in raw:
        raise ValueError("不支持二进制文件")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("请使用 UTF-8 编码的文本文件") from None


def object_name(file_id: str, version: int) -> str:
    if not _ID.fullmatch(file_id) or type(version) is not int or not 1 <= version < 2**63:
        raise FileNotFoundError
    return f"{file_id}.{version}"


@contextmanager
def _open(root: Path, pid: str, create: bool):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
    fd = os.open("/", flags)
    try:
        for i, name in enumerate((*root.parts[1:], "workspace-files", pid), start=1):
            if create and i >= len(root.parts):
                try:
                    os.mkdir(name, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                else:
                    os.fsync(fd)
            child = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


@contextmanager
def directory(db, pid: str, *, create=False):
    """Pin the actual directory. A renamed or substituted ancestor invalidates the result."""
    if not AVAILABLE or not _ID.fullmatch(pid):
        raise FileNotFoundError
    filename = db.execute("PRAGMA database_list").fetchone()[2]
    if not os.path.isabs(filename):
        raise FileNotFoundError
    root = Path(filename).parent
    with _open(root, pid, create) as fd:
        yield fd
        with _open(root, pid, False) as current:
            if not os.path.samestat(os.fstat(fd), os.fstat(current)):
                raise FileNotFoundError


def read_object(folder: int, name: str) -> bytes:
    """Read once by handle. Do not follow links or block on special objects."""
    if not re.fullmatch(r"[0-9a-f]{32}\.[0-9]{1,19}", name):
        raise FileNotFoundError
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > MAX_BYTES:
            raise FileNotFoundError
        raw = bytearray()
        while part := os.read(fd, min(65536, MAX_BYTES + 1 - len(raw))):
            raw.extend(part)
        after = os.stat(name, dir_fd=folder, follow_symlinks=False)
        if (
            not os.path.samestat(before, after)
            or after.st_ctime_ns != before.st_ctime_ns
            or after.st_nlink != 1
            or len(raw) != before.st_size
        ):
            raise FileNotFoundError
        return bytes(raw)
    finally:
        os.close(fd)
