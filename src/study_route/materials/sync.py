"""Synchronize complete source inventories into a single local project."""

import argparse
import base64
import hashlib
import sqlite3
import time
from collections.abc import Iterator
from contextlib import closing
from html.parser import HTMLParser
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote, urlsplit
from uuid import uuid4

import httpx
from defusedxml.ElementTree import fromstring

from study_route.db import connect
from study_route.turns.store import get_project

from . import formats, library

FILE_LIMIT = 24 * 1024 * 1024
SOURCE_LIMIT = 64 * 1024 * 1024


def init_db(db: sqlite3.Connection) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS material_sources(
        id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id), kind TEXT NOT NULL,
        location TEXT NOT NULL, period INTEGER NOT NULL, generation INTEGER NOT NULL DEFAULT 0,
        next_due REAL NOT NULL DEFAULT 0, error TEXT, UNIQUE(project_id,kind,location))""")
    db.execute("""CREATE TABLE IF NOT EXISTS source_captures(material_id TEXT,version TEXT,digest TEXT,content BLOB NOT NULL,
        PRIMARY KEY(material_id,version,digest),FOREIGN KEY(material_id,version) REFERENCES material_versions(material_id,version))""")
    db.execute("""CREATE TABLE IF NOT EXISTS source_members(
        material_id TEXT PRIMARY KEY REFERENCES materials(id),source_id TEXT NOT NULL REFERENCES material_sources(id),
        resource TEXT NOT NULL,active INTEGER NOT NULL, UNIQUE(source_id,resource))""")


def register(db: sqlite3.Connection, project_id: str, kind: str, location: str, period: int) -> str:
    get_project(db, project_id)
    if period < 60 or kind not in {"folder", "github", "web"}:
        raise ValueError("来源类型或间隔无效")
    if kind == "folder":
        location = str(Path(location).resolve(strict=True))
        if not Path(location).is_dir():
            raise ValueError("需要本机材料目录")
    elif kind == "web":
        _origin(location)
    else:
        _repository(location)
    return db.execute(
        """INSERT INTO material_sources(id,project_id,kind,location,period)
        VALUES(?,?,?,?,?) ON CONFLICT(project_id,kind,location) DO UPDATE SET period=excluded.period,next_due=CASE WHEN next_due<0 THEN 0 ELSE next_due END RETURNING id""",
        (uuid4().hex, project_id, kind, location, period),
    ).fetchone()[0]


def _repository(location):
    import re

    match = re.fullmatch(r"([\w.-]+/[\w.-]+)@([\w./-]+)", location)
    if not match or ".." in location:
        raise ValueError("仓库来源格式为 owner/repo@ref")
    return match.groups()


def _origin(url):
    p = urlsplit(url)
    if p.scheme != "https" or not p.hostname or p.username or p.password:
        raise ValueError("网页来源需要无凭据的 HTTPS 地址")
    return (p.scheme, p.hostname, p.port or 443)


def _get(client, url):
    with client.stream("GET", url, follow_redirects=False) as response:
        response.raise_for_status()
        body = bytearray()
        for chunk in response.iter_bytes():
            body.extend(chunk)
            if len(body) > FILE_LIMIT:
                raise ValueError("来源文件超过读取限额")
        return bytes(body)


def _files(folder):
    # Propagate directory enumeration failures so a partial inventory cannot retire files.
    for item in sorted(folder.iterdir()):
        if item.is_symlink():
            continue
        if item.is_dir():
            yield from _files(item)
        elif item.is_file() and item.suffix.lower() in formats.supported_extensions():
            yield item


class _PageText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.hidden = 0
        self.words = []

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "head"):
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style", "head"):
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data):
        if not self.hidden and data.strip():
            self.words.append(data.strip())


def _snapshot(source, client) -> Iterator[tuple[str, str, bytes, bytes | None]]:
    import json

    location = source["location"]
    if source["kind"] == "folder":
        root = Path(location)
        for path in _files(root):
            with path.open("rb") as f:
                yield path.relative_to(root).as_posix(), path.name, f.read(FILE_LIMIT + 1), None
    elif source["kind"] == "github":
        repo, ref = _repository(location)
        base = "https://api.github.com/repos/" + repo + "/git/"
        tree = json.loads(_get(client, base + "trees/" + quote(ref, safe="") + "?recursive=1"))
        if tree.get("truncated") is not False:
            raise ValueError("仓库文件清单不完整")
        for entry in tree["tree"]:
            name = Path(entry["path"]).name
            if (
                entry["type"] == "blob"
                and entry["mode"] in {"100644", "100755"}
                and Path(name).suffix.lower() in formats.supported_extensions()
            ):
                sha = entry["sha"]
                response = json.loads(_get(client, base + "blobs/" + sha))
                if response["encoding"] != "base64":
                    raise ValueError("无法核对仓库文件")
                raw = base64.b64decode("".join(response["content"].split()), validate=True)
                if hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest() != sha:
                    raise ValueError("仓库文件哈希不符")
                yield entry["path"], name, raw, None
    else:
        from xml.etree.ElementTree import ParseError

        try:
            root = fromstring(_get(client, location))
        except ParseError as exc:
            raise ValueError("网页清单 XML 不完整") from exc
        if root.tag.split("}")[-1] != "urlset":
            raise ValueError("网页清单需要完整的 sitemap urlset")
        for entry in root:
            loc = entry.find("{*}loc")
            if (
                entry.tag.split("}")[-1] != "url"
                or loc is None
                or not loc.text
                or _origin(loc.text) != _origin(location)
            ):
                raise ValueError("网页清单包含无效或跨站页面")
            parser = _PageText()
            capture = _get(client, loc.text)
            parser.feed(capture.decode("utf-8-sig"))
            parser.close()
            if not parser.words:
                raise ValueError("网页没有可读取正文")
            yield (
                loc.text,
                (Path(urlsplit(loc.text).path).name or "index") + ".txt",
                "\n".join(parser.words).encode(),
                capture,
            )


def rebuild(db: sqlite3.Connection, project_id: str) -> None:
    get_project(db, project_id)
    db.execute(
        """DELETE FROM material_fts WHERE rowid IN (SELECT p.passage_rowid FROM material_passages p
        JOIN materials m ON m.id=p.material_id WHERE m.project_id=?)""",
        (project_id,),
    )
    for m in library.list_materials(db, project_id):
        library.index_cached(db, m["id"], m["version"], formats.parser_version(m["format"]))


def refresh(root: Path, source_id: str, *, client: httpx.Client) -> None:
    with closing(connect(root)) as db:
        source = db.execute("SELECT * FROM material_sources WHERE id=?", (source_id,)).fetchone()
        if source is None:
            raise KeyError("找不到来源")
        if source["next_due"] < 0:
            raise ValueError("来源已归档")
        generation = source["generation"]
        try:
            snapshot = {}
            total = 0
            for key, name, raw, capture in _snapshot(source, client):
                total += len(raw) + len(capture or b"")
                if (
                    len(raw) > FILE_LIMIT
                    or total > SOURCE_LIMIT
                    or len(snapshot) >= 512
                    or key in snapshot
                ):
                    raise ValueError("来源清单重复或超限")
                snapshot[key] = (name, raw, capture)
            with TemporaryDirectory(dir=root) as staging, db:
                db.execute("BEGIN IMMEDIATE")
                updated = db.execute(
                    """UPDATE material_sources SET generation=generation+1,error=NULL,next_due=? WHERE id=? AND generation=?""",
                    (time.time() + source["period"], source_id, generation),
                )
                if not updated.rowcount:
                    raise ValueError("另一轮同步已提交，请重试")
                db.execute("UPDATE source_members SET active=0 WHERE source_id=?", (source_id,))
                for key, (name, raw, capture) in snapshot.items():
                    tag = hashlib.sha256(key.encode()).hexdigest()[:16]
                    filename = f"来源-{source_id}-{tag}-{name}"
                    owned = db.execute(
                        "SELECT s.resource,s.source_id FROM materials m LEFT JOIN source_members s ON m.id=s.material_id WHERE m.project_id=? AND m.name=?",
                        (source["project_id"], filename),
                    ).fetchone()
                    if owned and tuple(owned) != (key, source_id):
                        raise ValueError("来源文件名与现有材料冲突")
                    doc = library.ingest(
                        db, Path(staging), source["project_id"], filename, raw, from_source=True
                    )
                    db.execute(
                        """INSERT INTO source_members VALUES(?,?,?,1) ON CONFLICT(source_id,resource) DO UPDATE SET active=1""",
                        (doc["id"], source_id, key),
                    )
                    if capture is not None:
                        db.execute(
                            "INSERT OR IGNORE INTO source_captures VALUES(?,?,?,?)",
                            (
                                doc["id"],
                                doc["version"],
                                hashlib.sha256(capture).hexdigest(),
                                capture,
                            ),
                        )
                    from study_route.activities.margins import update_edition

                    update_edition(db, source["project_id"], doc["id"], doc["version"])
                rebuild(db, source["project_id"])
                for path in Path(staging).glob("materials/*/*/original.*"):
                    target = root / path.relative_to(staging)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    path.replace(target)
        except Exception:
            with db:
                db.execute(
                    "UPDATE material_sources SET next_due=?,error=? WHERE id=? AND generation=?",
                    (time.time() + 60, "同步失败，保留上次索引", source_id, generation),
                )
            raise


def archive(db: sqlite3.Connection, source_id: str) -> None:
    row = db.execute(
        "UPDATE material_sources SET generation=generation+1,next_due=-1 WHERE id=? RETURNING project_id",
        (source_id,),
    ).fetchone()
    if not row:
        raise KeyError("找不到来源")
    db.execute("UPDATE source_members SET active=0 WHERE source_id=?", (source_id,))
    rebuild(db, row[0])


def poll(root: Path, client: httpx.Client) -> list[str]:
    with closing(connect(root)) as db:
        ids = [
            r[0]
            for r in db.execute(
                "SELECT id FROM material_sources WHERE next_due BETWEEN 0 AND ? ORDER BY id",
                (time.time(),),
            )
        ]
    for sid in ids:
        try:
            refresh(root, sid, client=client)
        except (ValueError, KeyError, OSError, httpx.HTTPError):
            print("同步失败，稍后重试", sid, flush=True)
    return ids


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("add")
    add.add_argument("project")
    add.add_argument("kind", choices=["folder", "github", "web"])
    add.add_argument("location")
    add.add_argument("--interval", type=int, default=86400)
    commands.add_parser("refresh").add_argument("source")
    commands.add_parser("rebuild").add_argument("project")
    commands.add_parser("archive").add_argument("source")
    commands.add_parser("list").add_argument("project")
    commands.add_parser("watch")
    args = parser.parse_args()
    with closing(connect(args.data_dir)) as db, httpx.Client(timeout=15, trust_env=False) as client:
        if args.command == "add":
            with db:
                print(register(db, args.project, args.kind, args.location, args.interval))
        elif args.command == "refresh":
            refresh(args.data_dir, args.source, client=client)
        elif args.command == "list":
            for row in db.execute(
                "SELECT id,kind,generation,next_due,error FROM material_sources WHERE project_id=?",
                (args.project,),
            ):
                print(*row)
        elif args.command == "archive":
            with db:
                archive(db, args.source)
        elif args.command == "rebuild":
            with db:
                rebuild(db, args.project)
        else:
            while True:
                poll(args.data_dir, client)
                time.sleep(30)


if __name__ == "__main__":
    main()
