"""Content fingerprints for the delivered code and workbench; exclude learner data."""

import hashlib
from pathlib import Path


def _digest(folder: Path, extensions: set[str]) -> str | None:
    if not folder.is_dir():
        return None
    h = hashlib.sha256()
    for path in sorted(folder.rglob("*")):
        if path.suffix in extensions and path.is_file() and not path.is_symlink():
            h.update(path.relative_to(folder).as_posix().encode() + b"\0")
            h.update(hashlib.sha256(path.read_bytes()).digest())
    return h.hexdigest()


def audit(source: Path, web: Path) -> dict[str, str | None]:
    return {
        "source_sha256": _digest(source, {".py", ".ps1"}),
        "web_sha256": _digest(web, {".js", ".css", ".html", ".svg", ".woff2"}),
    }
