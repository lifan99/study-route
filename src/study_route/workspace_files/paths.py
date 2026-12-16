"""Only the caller's SQLite data root and server-issued IDs can select physical objects."""

import errno
import os
import re
import stat
import unicodedata
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path

AVAILABLE = (
    os.name == "posix"
    and os.open in os.supports_dir_fd
    and os.stat in os.supports_dir_fd
    and hasattr(os, "O_NOFOLLOW")
    and hasattr(os, "O_DIRECTORY")
    and hasattr(os, "setxattr")
    and hasattr(os, "getxattr")
    and os.link in os.supports_dir_fd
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
    return _read(folder, name)[0]


def _read(folder: int, name: str, *, fingerprint=False):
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
        stamp = None
        if fingerprint:
            try:
                tag = os.getxattr(fd, "user.studyroute.effect")
            except OSError as error:
                if error.errno != errno.ENODATA:
                    raise
                tag = b""  # Untagged originals may predate managed publication.
            stamp = f"{before.st_dev}:{before.st_ino}:{before.st_ctime_ns}:{tag.hex()}"
        after = os.stat(name, dir_fd=folder, follow_symlinks=False)
        if (
            not os.path.samestat(before, after)
            or after.st_ctime_ns != before.st_ctime_ns
            or after.st_nlink != 1
            or len(raw) != before.st_size
        ):
            raise FileNotFoundError
        return bytes(raw), stamp
    finally:
        os.close(fd)


def _identity(folder, name):
    if not re.fullmatch(r"[0-9a-f]{32}\.[0-9]{1,19}", name):
        raise OSError
    info = os.stat(name, dir_fd=folder, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode):
        raise OSError
    return f"{info.st_dev}:{info.st_ino}"


def identity(folder, name, digest):
    """Capture both a directory entry's identity and its exact content before retirement."""
    raw, stamp = _read(folder, name, fingerprint=True)
    if sha256(raw).hexdigest() != digest:
        raise FileNotFoundError
    return stamp


def stage(folder, effect_id, raw):
    """Reserve a single inode. Its operation tag survives hard-link publication and restart."""
    if not _ID.fullmatch(effect_id):
        raise ValueError("无效的写入编号")
    name = effect_id + ".0"
    fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=folder)
    try:
        # Establish recovery support before writing any private bytes.
        os.setxattr(fd, "user.studyroute.effect", effect_id.encode("ascii"))
        with os.fdopen(fd, "wb", closefd=False) as output:
            output.write(raw)
        os.fsync(fd)
        os.fsync(folder)
        stat_result = os.fstat(fd)
        return f"{stat_result.st_dev}:{stat_result.st_ino}"
    except OSError:
        if os.path.samestat(os.fstat(fd), os.stat(name, dir_fd=folder, follow_symlinks=False)):
            os.unlink(name, dir_fd=folder)
        raise
    finally:
        os.close(fd)


def reclaim_untracked(folder, registered):
    """With the DB writer lock, reclaim only our tagged, single-link staging files."""
    for name in os.listdir(folder):
        if not name.endswith(".0"):
            continue
        effect_id = name[:-2]
        if not _ID.fullmatch(effect_id) or registered(effect_id):
            continue
        try:
            stamp = _identity(folder, name)
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
            try:
                info = os.fstat(fd)
                if (
                    stat.S_ISREG(info.st_mode)
                    and info.st_nlink == 1
                    and stamp == f"{info.st_dev}:{info.st_ino}"
                    and os.getxattr(fd, "user.studyroute.effect") == effect_id.encode("ascii")
                    and _identity(folder, name) == stamp
                ):
                    os.unlink(name, dir_fd=folder)
                    os.fsync(folder)
            finally:
                os.close(fd)
        except OSError:
            continue


def staged_object(folder, effect_id, stamp, target, digest, *, publish=False, discard=False):
    """Resume only this exact intent. Never replace a different file at the target."""
    if not _ID.fullmatch(effect_id):
        raise FileNotFoundError
    temp = effect_id + ".0"
    found = []
    for name in (temp, target):
        if name is None and discard:
            continue
        try:
            current = _identity(folder, name)
        except FileNotFoundError:
            continue
        if current != stamp:
            raise FileNotFoundError
        found.append(name)
    if not found:
        raise FileNotFoundError
    fd = os.open(found[0], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != len(found)
            or f"{info.st_dev}:{info.st_ino}" != stamp
            or os.getxattr(fd, "user.studyroute.effect") != effect_id.encode("ascii")
        ):
            raise FileNotFoundError
        raw = os.read(fd, MAX_BYTES + 1)
        if sha256(raw).hexdigest() != digest:
            raise FileNotFoundError
        if discard:
            for name in found:
                if _identity(folder, name) != stamp:
                    raise FileNotFoundError
                os.unlink(name, dir_fd=folder)
            os.fsync(folder)
            return
        if publish and temp in found:
            if target not in found:
                os.link(temp, target, src_dir_fd=folder, dst_dir_fd=folder, follow_symlinks=False)
                os.fsync(folder)
            # An interruption between link and unlink leaves two known names for one inode.
            if _identity(folder, temp) != stamp or _identity(folder, target) != stamp:
                raise FileNotFoundError
            os.unlink(temp, dir_fd=folder)
            os.fsync(folder)
        if publish and (os.fstat(fd).st_nlink != 1 or _identity(folder, target) != stamp):
            raise FileNotFoundError
        return raw
    finally:
        os.close(fd)


def retire(folder, name, stamp, digest):
    if identity(folder, name, digest) != stamp:
        raise FileNotFoundError
    os.unlink(name, dir_fd=folder)
    os.fsync(folder)
