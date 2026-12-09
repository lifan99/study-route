"""Standalone ownership and immutable citations for local files."""

import json
import sqlite3
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from itertools import count
from pathlib import Path

from langchain_core.documents import Document

from .documents import load_pages
from .hybrid import Hybrid
from .lexical import tokens as terms

SCHEMA = (
    """CREATE VIRTUAL TABLE IF NOT EXISTS chunks USING fts5(
        terms, scope UNINDEXED, document UNINDEXED, version UNINDEXED,
        page UNINDEXED, start UNINDEXED, stop UNINDEXED, text UNINDEXED)""",
    """CREATE TABLE IF NOT EXISTS lexical_profile(name TEXT PRIMARY KEY)""",
    """CREATE TABLE IF NOT EXISTS originals(digest TEXT PRIMARY KEY, data BLOB NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS editions(scope TEXT, document TEXT, version TEXT,
        digest TEXT, eligible INTEGER NOT NULL, empty_pages TEXT NOT NULL, PRIMARY KEY(scope, document, version))""",
    """CREATE TABLE IF NOT EXISTS heads(scope TEXT, document TEXT, version TEXT NOT NULL,
        PRIMARY KEY(scope, document))""",
)

FIELDS = "c.scope,c.document,c.version,c.page,c.start,c.stop,c.text"
VISIBLE = """FROM chunks AS c JOIN heads AS h USING(scope, document, version)
    JOIN editions AS e USING(scope, document, version)
    WHERE c.scope=:scope AND e.eligible AND c.terms != ''
    AND (:documents IS NULL OR c.document IN (SELECT value FROM json_each(:documents)))
    AND (:versions IS NULL OR EXISTS (SELECT 1 FROM json_each(:versions) v
        WHERE v.key=c.document AND v.value=c.version))"""


@dataclass(frozen=True)
class ImportReport:
    version: str
    chunks: int
    empty_pages: tuple[int, ...]
    document: str


def _document(row: tuple) -> Document:
    scope, name, version, page, start, stop, text = row
    # Preserve the standalone prototype's citation IDs for existing FTS rows.
    identity = json.dumps([scope, name, version, page, start, stop]).encode()
    return Document(
        id=sha256(identity).hexdigest()[:24],
        page_content=text,
        metadata=dict(
            scope=scope, document=name, version=version, page=page, start=start, stop=stop
        ),
    )


def _target(db: sqlite3.Connection, scope: str, name: str, digest: str, replace: bool):
    path = Path(name)
    for number in count(1):
        candidate = (
            name if number == 1 else str(path.with_name(f"{path.stem} ({number}){path.suffix}"))
        )
        current = db.execute(
            "SELECT version,digest,eligible,empty_pages FROM heads JOIN editions USING(scope,document,version) "
            "WHERE scope=? AND document=?",
            (scope, candidate),
        ).fetchone()
        if replace and not current:
            raise ValueError("指定替换的文档不存在。")
        if replace or current is None or current[1] == digest:
            return candidate, current
    raise AssertionError("unreachable")


def _original(db: sqlite3.Connection, scope: str, document: str, version: str) -> bytes | None:
    row = db.execute(
        "SELECT digest,data FROM editions JOIN originals USING(digest) "
        "WHERE scope=? AND document=? AND version=?",
        (scope, document, version),
    ).fetchone()
    if row and sha256(row[1]).hexdigest() == row[0]:
        return row[1]
    return None


def _save_original(db: sqlite3.Connection, digest: str, data: bytes) -> None:
    db.execute(
        """INSERT INTO originals VALUES (?,?) ON CONFLICT(digest) DO UPDATE
        SET data=excluded.data WHERE originals.data != excluded.data""",
        (digest, data),
    )


class Index:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.hybrid = Hybrid(self.path)
        with self.snapshot(write=True) as db:
            legacy = db.execute("SELECT 1 FROM sqlite_master WHERE name='heads'").fetchone() is None
            for statement in SCHEMA:
                db.execute(statement)
            if legacy:
                # Older stores kept only their current chunks and no original file bytes.
                db.execute(
                    "INSERT INTO editions SELECT DISTINCT scope,document,version,NULL,1,'[]' FROM chunks"
                )
                db.execute("INSERT INTO heads SELECT scope,document,version FROM editions")

            if not db.execute("SELECT 1 FROM lexical_profile WHERE name='jieba-1'").fetchone():
                # Rewrite only the search copy. Keep historical IDs, offsets, document
                # versions and source bytes exactly as they were when published.
                last = 0
                while batch := db.execute(
                    "SELECT rowid,text FROM chunks WHERE rowid>? ORDER BY rowid LIMIT 256", (last,)
                ).fetchall():
                    db.executemany(
                        "UPDATE chunks SET terms=? WHERE rowid=?",
                        ((" ".join(terms(text)), rowid) for rowid, text in batch),
                    )
                    last = batch[-1][0]
                db.execute("INSERT INTO lexical_profile VALUES ('jieba-1')")

    @contextmanager
    def snapshot(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, check_same_thread=False)
        try:
            with db:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield db
        finally:
            db.close()

    def query(
        self,
        query: str,
        scope: str,
        limit: int = 5,
        *,
        documents: Sequence[str] | None = None,
        versions: Mapping[str, str] | None = None,
    ) -> list[Document]:
        if limit < 1:
            raise ValueError("top-k 必须为正数。")
        if not query.strip():
            return []
        params = dict(
            scope=scope,
            documents=None if documents is None else json.dumps(list(documents)),
            versions=None if versions is None else json.dumps(dict(versions)),
        )

        with self.snapshot() as db:
            visible = [_document(row) for row in db.execute(f"SELECT {FIELDS} {VISIBLE}", params)]
            eligible = {d.id: d for d in visible}

            def lexical(question: str, depth: int) -> list[Document]:
                words = list(dict.fromkeys(terms(question)))[:128]
                if not words:
                    return []
                expression = " OR ".join(f'"{word}"' for word in words)
                rows = db.execute(
                    f"SELECT {FIELDS} {VISIBLE} AND chunks MATCH :expression "
                    "ORDER BY bm25(chunks), c.rowid LIMIT :depth",
                    dict(params, expression=expression, depth=depth),
                )
                return [_document(row) for row in rows]

            return self.hybrid.retrieve(query, eligible=eligible, lexical=lexical, limit=limit)

    def resolve(self, scope: str, document: str, version: str, evidence_id: str) -> Document | None:
        with self.snapshot() as db:
            if _original(db, scope, document, version) is None:
                return None
            rows = db.execute(
                f"""SELECT {FIELDS} FROM chunks AS c JOIN editions AS e
                USING (scope,document,version) WHERE c.scope=? AND c.document=? AND c.version=?
                AND e.eligible""",
                (scope, document, version),
            )
            return next((hit for row in rows if (hit := _document(row)).id == evidence_id), None)

    def source(self, scope: str, document: str, version: str) -> bytes | None:
        with self.snapshot() as db:
            return _original(db, scope, document, version)

    def ingest(
        self,
        path: Path,
        *,
        scope: str,
        document: str,
        replace: bool = False,
        parser: str = "mineru",
        evidence_eligible: bool = True,
    ) -> ImportReport:
        if not scope.strip() or not document.strip() or document in {".", ".."}:
            raise ValueError("知识库和文档标识必填。")
        data = path.read_bytes()
        digest = sha256(data).hexdigest()
        with self.snapshot() as db:
            name, current = _target(db, scope, document, digest, replace)
            if current and not replace:
                if bool(current[2]) != evidence_eligible:
                    raise ValueError("变更证据资格需要显式替换。")
                # Reuse the original parser/token boundaries, even if the caller now
                # uses a different search mode. Staging can repair missing vectors.
                stored = db.execute(
                    f"SELECT {FIELDS},c.terms FROM chunks AS c WHERE "
                    "c.scope=? AND c.document=? AND c.version=?",
                    (scope, name, current[0]),
                ).fetchall()
            else:
                stored = None
        if stored is not None:
            if evidence_eligible:
                self.hybrid.stage([(_document(row[:-1]).id, row[-2]) for row in stored if row[-1]])
            with self.snapshot() as db:
                if _target(db, scope, document, digest, replace) != (name, current):
                    raise ValueError("文档在索引期间发生变化，请重试。")
            with self.snapshot(write=True) as db:
                if _target(db, scope, document, digest, replace) != (name, current):
                    raise ValueError("文档在索引期间发生变化，请重试。")
                _save_original(db, digest, data)
            return ImportReport(current[0], len(stored), tuple(json.loads(current[3])), name)
        pages = load_pages(path, data=data, parser=parser)
        pdf = path.suffix.lower() == ".pdf"
        pieces = [
            (page_number if pdf else None, start, stop, text)
            for page_number, page in enumerate(pages, 1)
            for start, stop, text in self.hybrid.spans(page)
            if text.strip()
        ]
        lexical = [" ".join(terms(chunk[-1])) for chunk in pieces]
        if not any(lexical):
            raise ValueError("没有可索引的文字；扫描 PDF 需要 OCR。")
        # Include parsed spans: the same bytes under another parser/token budget can
        # have different offsets. An older citation must retain its original text.
        version = sha256(
            json.dumps([digest, pieces, evidence_eligible], ensure_ascii=False).encode()
        ).hexdigest()
        empty = tuple(i for i, page in enumerate(pages, 1) if not page.strip())
        rows = [(scope, name, version, *part) for part in pieces]
        if evidence_eligible:
            records = [
                (_document(row).id, row[-1])
                for words, row in zip(lexical, rows, strict=True)
                if words
            ]
            self.hybrid.stage(records)
        with self.snapshot(write=True) as db:
            if _target(db, scope, document, digest, replace) != (name, current):
                raise ValueError("文档在索引期间发生变化，请重试。")
            _save_original(db, digest, data)
            inserted = db.execute(
                "INSERT OR IGNORE INTO editions VALUES (?,?,?,?,?,?)",
                (scope, name, version, digest, evidence_eligible, json.dumps(empty)),
            ).rowcount
            if inserted:
                db.executemany(
                    "INSERT INTO chunks VALUES (?,?,?,?,?,?,?,?)",
                    ((words, *row) for words, row in zip(lexical, rows, strict=True)),
                )
            db.execute(
                "INSERT INTO heads VALUES (?,?,?) ON CONFLICT(scope,document) DO UPDATE "
                "SET version=excluded.version",
                (scope, name, version),
            )
        return ImportReport(version, len(rows), empty, name)
