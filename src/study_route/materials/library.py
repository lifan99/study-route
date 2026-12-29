"""Project-scoped, versioned material originals and their searchable passages."""

import hashlib
import heapq
import json
import math
import os
import sqlite3
from collections import Counter
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

from .formats import FORMATS, Preview, material_format, parser_version
from .ingest import prepare_material, tokens


def _active_parsers() -> str:
    """Bind one format-to-signature map to the SQLite lookup without modifying its connection."""
    return json.dumps({fmt: parser_version(fmt) for fmt in FORMATS})


# Missing qualification must never make a passage searchable.
_EVIDENCE_COLUMN = (
    "TEXT NOT NULL DEFAULT 'preview_only' CHECK(evidence_use IN ('eligible', 'preview_only'))"
)


def _backfill_evidence_use(conn: sqlite3.Connection) -> None:
    # A located PDF may have a null locator and a separate box. Pre-layout flat text
    # has no location row at all. Preserve the old reader's distinction.
    conn.execute("""
        UPDATE material_passages SET evidence_use='eligible' WHERE passage_rowid IN (
            SELECT passage_rowid FROM material_passage_locations
            WHERE COALESCE(json_extract(locator, '$.preview_only'), 0)=0
        )
    """)
    conn.execute("""
        DELETE FROM material_fts WHERE rowid IN (
            SELECT passage_rowid FROM material_passages WHERE evidence_use='preview_only'
        )
    """)
    conn.execute("""
        UPDATE material_passage_locations SET locator=json_remove(locator, '$.preview_only')
        WHERE json_type(locator, '$.preview_only') IS NOT NULL
    """)


def init_db(conn: sqlite3.Connection) -> None:
    from . import sync

    conn.execute(
        "CREATE TABLE IF NOT EXISTS source_libraries(id TEXT PRIMARY KEY,name TEXT UNIQUE NOT NULL)"
    )
    sync.init_db(conn)
    conn.execute("""CREATE VIEW IF NOT EXISTS current_materials AS SELECT m.* FROM materials m
        WHERE NOT EXISTS(SELECT 1 FROM source_members s WHERE s.material_id=m.id AND s.active=0)""")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS materials (
            id TEXT PRIMARY KEY, project_id TEXT, name TEXT NOT NULL,
            library_id TEXT REFERENCES source_libraries(id), relative_directory TEXT NOT NULL DEFAULT '',
            version TEXT NOT NULL, UNIQUE(project_id, name), CHECK ((project_id IS NULL) <> (library_id IS NULL))
        )
    """)
    if "library_id" in {r[1] for r in conn.execute("PRAGMA table_info(materials)")}:
        conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS library_path ON materials(library_id, relative_directory, name)
        WHERE library_id IS NOT NULL""")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS material_versions (
            material_id TEXT NOT NULL REFERENCES materials(id), version TEXT NOT NULL,
            pages INTEGER NOT NULL, format TEXT NOT NULL DEFAULT 'pdf', PRIMARY KEY(material_id, version)
        )
    """)
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS material_passages (
            passage_rowid INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE,
            material_id TEXT NOT NULL, version TEXT NOT NULL, page INTEGER NOT NULL,
            text TEXT NOT NULL, evidence_use {_EVIDENCE_COLUMN},
            FOREIGN KEY(material_id, version) REFERENCES material_versions(material_id, version)
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS material_passages_source
        ON material_passages(material_id, version, page)
    """)
    conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS material_fts USING fts5(words)")
    # Existing flat passages have no location row. Keep them for history, never for grading.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS material_layouts (
            material_id TEXT NOT NULL, version TEXT NOT NULL, parser_version TEXT NOT NULL,
            issues TEXT NOT NULL, units INTEGER,
            PRIMARY KEY(material_id, version, parser_version),
            FOREIGN KEY(material_id, version) REFERENCES material_versions(material_id, version)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS material_passage_locations (
            passage_rowid INTEGER PRIMARY KEY REFERENCES material_passages(passage_rowid),
            parser_version TEXT NOT NULL, box TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'text',
            locator TEXT
        )
    """)
    # All pre-multiformat editions were PDFs. Keep old rows and their passage IDs intact.
    for table, columns in (
        ("material_versions", {"format": "TEXT NOT NULL DEFAULT 'pdf'"}),
        ("material_layouts", {"units": "INTEGER"}),
        ("material_passage_locations", {"kind": "TEXT NOT NULL DEFAULT 'text'", "locator": "TEXT"}),
        ("material_passages", {"evidence_use": _EVIDENCE_COLUMN}),
    ):
        existing = {c[1] for c in conn.execute(f"PRAGMA table_info({table})")}
        for name, definition in columns.items():
            if name in existing:
                continue
            conn.execute("SAVEPOINT migrate_material_column")
            try:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
                if name == "evidence_use":
                    _backfill_evidence_use(conn)
            except BaseException as exc:
                conn.execute("ROLLBACK TO migrate_material_column")
                # Another process can finish the migration after the column check.
                if (
                    not isinstance(exc, sqlite3.OperationalError)
                    or str(exc) != f"duplicate column name: {name}"
                ):
                    raise
            finally:
                conn.execute("RELEASE migrate_material_column")


def _original_path(root: Path, material_id: str, version: str, fmt: str) -> Path:
    return root / "materials" / material_id / version / f"original.{fmt}"


def _store_original(path: Path, raw: bytes, validate=None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    staging = NamedTemporaryFile(dir=path.parent, suffix=path.suffix, delete=False)
    staged_path = Path(staging.name)
    try:
        with staging:
            staging.write(raw)
            staging.flush()
            os.fsync(staging.fileno())
        if validate:
            validate(staged_path)
        os.replace(staged_path, path)
    finally:
        staged_path.unlink(missing_ok=True)


def index_cached(conn: sqlite3.Connection, material_id: str, version: str, parser: str) -> None:
    rows = conn.execute(
        """SELECT p.passage_rowid,p.text,json_extract(l.locator,'$.label') AS label
        FROM material_passages p JOIN material_passage_locations l ON p.passage_rowid=l.passage_rowid
        WHERE p.material_id=? AND p.version=? AND l.parser_version=? AND p.evidence_use='eligible'
        AND NOT EXISTS(SELECT 1 FROM material_fts f WHERE f.rowid=p.passage_rowid)""",
        (material_id, version, parser),
    )
    conn.executemany(
        "INSERT INTO material_fts(rowid,words) VALUES(?,?)",
        ((r[0], " ".join(tokens(r[1]) + tokens(r[2] or ""))) for r in rows),
    )


class SourceChanged(FileNotFoundError):
    """The reference no longer identifies the current material."""


def require_current(
    conn: sqlite3.Connection, project_id: str, material_id: str, expected: str
) -> None:
    row = conn.execute(
        """SELECT m.version FROM current_materials m
        JOIN material_versions v ON v.material_id=m.id AND v.version=?
        WHERE m.project_id=? AND m.id=?""",
        (expected, project_id, material_id),
    ).fetchone()
    if row is None:
        raise FileNotFoundError("当前项目中找不到这份材料")
    if row["version"] != expected:
        raise SourceChanged("来源已更新。请在资料库打开当前文件，或用当前资料重新提问。")


def ingest(
    conn: sqlite3.Connection,
    root: Path,
    project_id: str | None,
    filename: str,
    raw: bytes,
    *,
    library_id: str | None = None,
    directory: str = "",
    from_source: bool = False,
    before_publish=None,
    after_publish=None,
    validate_candidate=None,
) -> dict:
    name = filename.strip()
    if (
        name.startswith("来源-")
        and not from_source
        and conn.execute(
            "SELECT 1 FROM source_members s JOIN materials m ON m.id=s.material_id WHERE m.project_id=? AND m.name=?",
            (project_id, name),
        ).fetchone()
    ):
        raise ValueError("同步材料请通过原来源更新")
    fmt = material_format(name)
    signature = parser_version(fmt)
    version = hashlib.sha256(raw).hexdigest()
    if library_id is None:
        prior = conn.execute(
            "SELECT id FROM materials WHERE project_id=? AND name=?", (project_id, name)
        ).fetchone()
    else:
        prior = conn.execute(
            "SELECT id FROM materials WHERE library_id=? AND relative_directory=? AND name=?",
            (library_id, directory, name),
        ).fetchone()
    cached = conn.execute(
        """SELECT COALESCE(l.units, v.pages) AS units
           FROM materials m JOIN material_versions v ON v.material_id=m.id
           JOIN material_layouts l ON l.material_id=v.material_id AND l.version=v.version
           WHERE m.id=? AND v.version=? AND l.parser_version=?""",
        (prior[0] if prior else None, version, signature),
    ).fetchone()
    if cached is not None:
        pages, passages, issues = cached["units"], [], []
    else:
        pages, passages, issues = prepare_material(raw, name)
    # Parse before taking the write lock. Publish the new index only when the file exists.
    if before_publish and not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    conn.execute("SAVEPOINT ingest_material")
    try:
        if before_publish:
            before_publish(conn, version)
        if library_id is not None:
            material_id = prior[0] if prior else uuid4().hex
            if prior:
                conn.execute("UPDATE materials SET version=? WHERE id=?", (version, material_id))
            else:
                conn.execute(
                    "INSERT INTO materials(id,library_id,relative_directory,name,version) VALUES(?,?,?,?,?)",
                    (material_id, library_id, directory, name, version),
                )
        else:
            material_id = conn.execute(
                """INSERT INTO materials(id, project_id, name, version) VALUES(?, ?, ?, ?)
                   ON CONFLICT(project_id, name) DO UPDATE SET version=excluded.version
                   RETURNING id""",
                (uuid4().hex, project_id, name, version),
            ).fetchone()["id"]
        conn.execute(
            """INSERT INTO material_versions(material_id, version, pages, format) VALUES(?, ?, ?, ?)
               ON CONFLICT(material_id, version) DO UPDATE SET pages=excluded.pages""",
            (material_id, version, pages, fmt),
        )
        # The same bytes may already have an older analysis. Give new passages fresh IDs.
        inserted = conn.execute(
            """INSERT INTO material_layouts(material_id, version, parser_version, issues, units)
               VALUES(?, ?, ?, ?, ?) ON CONFLICT(material_id, version, parser_version) DO NOTHING""",
            (material_id, version, signature, json.dumps(issues), pages),
        ).rowcount
        if inserted:
            for passage in passages:
                row = conn.execute(
                    """INSERT INTO material_passages(id, material_id, version, page, text, evidence_use)
                       VALUES(?, ?, ?, ?, ?, ?)""",
                    (
                        uuid4().hex,
                        material_id,
                        version,
                        passage.page,
                        passage.text,
                        passage.evidence_use,
                    ),
                )
                conn.execute(
                    """INSERT INTO material_passage_locations(passage_rowid, parser_version, box, kind, locator)
                       VALUES(?, ?, ?, ?, ?)""",
                    (
                        row.lastrowid,
                        signature,
                        json.dumps(passage.box),
                        passage.kind,
                        json.dumps(passage.locator),
                    ),
                )
                if passage.evidence_use == "eligible":
                    conn.execute(
                        "INSERT INTO material_fts(rowid, words) VALUES(?, ?)",
                        (row.lastrowid, passage.words),
                    )
        if not inserted:
            index_cached(conn, material_id, version, signature)
        if library_id is None:
            conn.execute(
                """DELETE FROM material_fts WHERE rowid IN (
                SELECT passage_rowid FROM material_passages WHERE material_id=? AND version<>?
            )""",
                (material_id, version),
            )
        original = _original_path(root, material_id, version, fmt)
        if validate_candidate:
            _store_original(
                original, raw, lambda path: validate_candidate(conn, material_id, version, path)
            )
        else:
            _store_original(original, raw)
        if after_publish:
            after_publish(conn, project_id, material_id, version)
        conn.execute("RELEASE ingest_material")
    except BaseException:
        conn.execute("ROLLBACK TO ingest_material")
        conn.execute("RELEASE ingest_material")
        raise
    return {"id": material_id, "name": name, "version": version, "pages": pages, "format": fmt}


class LibraryEditions(dict[str, str]):
    """Host-verified edition pairs. A plain client mapping is never a grant."""

    def __init__(self, editions, *, pin=None):
        super().__init__(editions)
        self.pin = pin


def _owner(owner):
    if isinstance(owner, LibraryEditions):
        return (
            "m.library_id IS NOT NULL AND EXISTS(SELECT 1 FROM json_each(?) permitted WHERE permitted.key=m.id AND permitted.value=v.version)",
            json.dumps(owner),
        )
    return "m.project_id=?", owner


def file_page(db, editions, name, offset):
    if not isinstance(editions, LibraryEditions):
        raise ValueError("目录需要已获准的资料库范围")
    source = """ FROM materials m JOIN json_each(?) j ON m.id=j.key
        JOIN material_versions v ON v.material_id=m.id AND v.version=j.value
        JOIN source_libraries s ON s.id=m.library_id
        WHERE m.library_id IS NOT NULL AND instr(lower(m.name),lower(?))>0"""
    args = (json.dumps(editions), name)
    total = db.execute("SELECT count(*)" + source, args).fetchone()[0]
    rows = db.execute(
        "SELECT m.id,m.name,m.relative_directory,v.pages,v.version,s.name AS library_name"
        + source
        + " ORDER BY m.name,m.relative_directory,m.id LIMIT 12 OFFSET ?",
        (*args, min(offset, total)),
    )
    return {
        "files": [dict(row) for row in rows],
        "total": total,
        "next_offset": offset + 12 if total > offset + 12 else None,
    }


def current_versions(
    conn: sqlite3.Connection, project_id: str, material_ids: list[str]
) -> dict[str, str]:
    """Read just the active versions of the requested materials."""
    if not material_ids:
        return {}
    selected = ",".join("?" for _ in material_ids)
    rows = conn.execute(
        f"""SELECT m.id, m.version FROM current_materials m
            JOIN material_versions v ON v.material_id=m.id AND v.version=m.version
            WHERE m.project_id=? AND m.id IN ({selected})""",
        (project_id, *material_ids),
    )
    return dict(rows)


def list_materials(conn: sqlite3.Connection, project_id: str) -> list[dict]:
    rows = conn.execute(
        """SELECT m.id, m.name, m.version, v.pages, v.format
           FROM current_materials m JOIN material_versions v
             ON v.material_id=m.id AND v.version=m.version
           WHERE m.project_id=? ORDER BY m.name, m.id""",
        (project_id,),
    )
    return [dict(row) for row in rows]


def _edition_layout(
    conn: sqlite3.Connection, project_id: str, material_id: str, version: str, parser: str | None
) -> sqlite3.Row:
    predicate, owner_arg = _owner(project_id)
    row = conn.execute(
        f"""SELECT m.id, m.name, m.version AS current_version, v.version, v.format, COALESCE(l.units, v.pages) AS pages,
                  l.parser_version, l.issues
           FROM material_versions v JOIN materials m ON m.id=v.material_id
           LEFT JOIN material_layouts l ON l.material_id=v.material_id AND l.version=v.version
               AND l.parser_version=COALESCE(?, json_extract(?, '$.' || v.format))
           WHERE {predicate} AND v.material_id=? AND v.version=?""",
        (parser, _active_parsers(), owner_arg, material_id, version),
    ).fetchone()
    if row is None or (parser is not None and row["parser_version"] is None):
        raise FileNotFoundError("此材料版本或解析记录不可用。")
    return row


def edition_info(
    conn: sqlite3.Connection,
    project_id: str,
    material_id: str,
    version: str,
    *,
    parser: str | None = None,
) -> dict:
    row = _edition_layout(conn, project_id, material_id, version, parser)
    info = {k: row[k] for k in ("id", "name", "version", "format", "pages")}
    if isinstance(project_id, LibraryEditions) and row["current_version"] != version:
        info["historical"] = True
    return info


def page_issues(
    conn: sqlite3.Connection,
    project_id: str,
    material_id: str,
    version: str,
    *,
    parser: str | None = None,
) -> list[dict]:
    """Return the requested edition's issues, optionally pinned to its historical parser."""
    row = _edition_layout(conn, project_id, material_id, version, parser)
    if row["issues"] is None:
        return [{"page": n, "kind": "legacy", "box": None} for n in range(1, row["pages"] + 1)]
    return json.loads(row["issues"])


def _located_passage(row: sqlite3.Row) -> dict:
    return dict(row) | {
        "box": json.loads(row["box"]),
        "locator": json.loads(row["locator"]) if row["locator"] else None,
    }


def historical_parser(
    conn: sqlite3.Connection,
    project_id: str,
    material_id: str,
    version: str,
    unit: int,
    passage_id: str,
) -> str | None:
    """An old pointer without a parser still identifies exactly one stored passage."""
    predicate, owner_arg = _owner(project_id)
    row = conn.execute(
        f"""SELECT l.parser_version,v.format FROM material_passages p
        JOIN material_passage_locations l ON l.passage_rowid=p.passage_rowid
        JOIN material_versions v ON v.material_id=p.material_id AND v.version=p.version
        JOIN materials m ON m.id=p.material_id
        WHERE {predicate} AND p.material_id=? AND p.version=? AND p.page=? AND p.id=?""",
        (owner_arg, material_id, version, unit, passage_id),
    ).fetchone()
    if row is None:
        raise KeyError("找不到此版材料的原选段")
    return row["parser_version"] if row["parser_version"] != parser_version(row["format"]) else None


def unit_contents(
    conn: sqlite3.Connection,
    project_id: str,
    material_id: str,
    version: str,
    unit: int,
    *,
    parser: str | None = None,
) -> list[dict]:
    edition = _edition_layout(conn, project_id, material_id, version, parser)
    if not 1 <= unit <= edition["pages"]:
        raise FileNotFoundError("此材料位置不可用。")
    rows = conn.execute(
        """SELECT p.id, p.text, p.evidence_use, l.kind, l.locator, l.box FROM material_passages p
           JOIN material_passage_locations l ON l.passage_rowid=p.passage_rowid
           WHERE p.material_id=? AND p.version=? AND p.page=? AND l.parser_version=?
           ORDER BY p.passage_rowid""",
        (material_id, version, unit, edition["parser_version"]),
    )
    return [_located_passage(row) for row in rows]


def _nearby_text(anchor: dict, candidate: dict) -> bool:
    if (
        anchor["kind"] != "text"
        or candidate["kind"] != "text"
        or not anchor["box"]
        or not candidate["box"]
        or (anchor["material_id"], anchor["page"]) != (candidate["material_id"], candidate["page"])
    ):
        return False
    left, top, right, bottom = anchor["box"]
    x0, y0, x1, y1 = candidate["box"]
    overlap = min(right, x1) - max(left, x0)
    gap = max(y0 - bottom, top - y1)
    return overlap >= 0.75 * min(right - left, x1 - x0) and 0 <= gap <= min(
        0.035, 1.6 * min(bottom - top, y1 - y0)
    )


def _rank_scoped_matches(rows, terms, limit):
    """BM25 over matching authorized passages. Global FTS statistics include other libraries."""
    query = set(terms)
    candidates = []
    frequency = Counter()
    length = 0
    for row in rows:
        tokens_in_row = row["indexed_terms"].split()
        counts = Counter(t for t in tokens_in_row if t in query)
        frequency.update(counts.keys())
        length += len(tokens_in_row)
        candidates.append((row, len(tokens_in_row), counts))
    if not candidates:
        return []
    n = len(candidates)
    mean = max(length / n, 1)
    weights = {word: math.log1p((n - df + 0.5) / (df + 0.5)) for word, df in frequency.items()}

    def rank(item):
        row, size, counts = item
        scale = 1.2 * (0.25 + 0.75 * size / mean)
        score = sum(weights[t] * count * 2.2 / (count + scale) for t, count in counts.items())
        return -score, row["position"]

    return [
        {k: row[k] for k in row.keys() if k not in {"position", "indexed_terms"}}
        for row, _, _ in heapq.nsmallest(limit, candidates, key=rank)
    ]


def search_candidates(
    conn: sqlite3.Connection,
    project_id: str,
    material_ids: list[str],
    query: str,
    limit: int = 5,
    *,
    editions: dict[str, str] | None = None,
    reserved_id: str | None = None,
) -> list[dict]:
    """Rank eligible passages, counting a previously selected passage against the limit."""
    if not material_ids or limit <= 0:
        return []
    terms = list(dict.fromkeys(tokens(query)))[:64]
    if not terms:
        return []
    match = " OR ".join(f'"{word}"' for word in terms)
    placeholders = ",".join("?" for _ in material_ids)
    pinned = json.dumps(editions) if editions is not None else None
    current = "" if isinstance(project_id, LibraryEditions) else "AND m.version=p.version"
    predicate, owner_arg = _owner(project_id)
    scoped = isinstance(project_id, LibraryEditions)
    extra = ",material_fts.words AS indexed_terms,p.passage_rowid AS position" if scoped else ""
    ranking = "" if scoped else "ORDER BY rank,p.passage_rowid LIMIT ?"
    args = (pinned, pinned, match, _active_parsers(), owner_arg, *material_ids)
    rows = conn.execute(
        f"""SELECT p.id, p.material_id, p.version, p.page, m.name, l.parser_version, l.box, l.kind, l.locator{extra}
            FROM material_fts
            JOIN material_passages p ON p.passage_rowid=material_fts.rowid
            JOIN material_passage_locations l ON l.passage_rowid=p.passage_rowid
            JOIN material_versions v ON v.material_id=p.material_id AND v.version=p.version
            JOIN current_materials m ON m.id=p.material_id {current}
            WHERE p.version=CASE WHEN ? IS NULL THEN m.version ELSE (SELECT value FROM json_each(?) WHERE key=m.id) END
                AND material_fts MATCH ? AND l.parser_version=json_extract(?, '$.' || v.format)
                AND p.evidence_use='eligible' AND {predicate} AND m.id IN ({placeholders})
            {ranking}""",
        args if scoped else (*args, 2 * limit),
    )
    if scoped:
        rows = _rank_scoped_matches(rows, terms, 2 * limit)
    ranked = [_located_passage(row) for row in rows]
    # Keep the original ranking pool and its anchor even if that anchor is already reserved.
    room = limit - int(reserved_id is not None)
    available = [hit for hit in ranked if hit["id"] != reserved_id]
    selected = available[:room]
    if len(available) > room and room > 1:
        # A definition and its example can occupy separate physical blocks. Reserve
        # one slot for a nearby lexical match while keeping their locators separate.
        neighbor = next((hit for hit in ranked[1:] if _nearby_text(ranked[0], hit)), None)
        if neighbor is not None and neighbor["id"] != reserved_id and neighbor not in selected:
            selected[-1] = neighbor
    return selected


def read_passages(
    conn: sqlite3.Connection,
    project_id: str,
    material_ids: list[str],
    hits: list[dict],
    *,
    current_editions: bool = True,
    parser: str | None = None,
) -> list[dict]:
    """Read the original text only for authorized candidate locators, in ranked order."""
    if not material_ids or not hits:
        return []
    keys = [(hit.get("id"), hit.get("material_id"), hit.get("version")) for hit in hits]
    ids = [key[0] for key in keys]
    selected = ",".join("?" for _ in material_ids)
    current = (
        "AND m.version=p.version AND NOT EXISTS(SELECT 1 FROM source_members s WHERE s.material_id=m.id AND s.active=0)"
        if current_editions and not isinstance(project_id, LibraryEditions)
        else ""
    )
    requested = ",".join("?" for _ in ids)
    predicate, owner_arg = _owner(project_id)
    rows = conn.execute(
        f"""SELECT p.id, p.material_id, p.version, p.page, p.text, m.name, l.parser_version, l.box, l.kind, l.locator
            FROM material_passages p
            JOIN material_passage_locations l ON l.passage_rowid=p.passage_rowid
            JOIN material_versions v ON v.material_id=p.material_id AND v.version=p.version
            JOIN materials m ON m.id=p.material_id {current}
            WHERE l.parser_version=COALESCE(?,json_extract(?, '$.' || v.format))
                AND p.evidence_use='eligible' AND {predicate} AND m.id IN ({selected}) AND p.id IN ({requested})""",
        (parser, _active_parsers(), owner_arg, *material_ids, *ids),
    )
    sources = {(r["id"], r["material_id"], r["version"]): _located_passage(r) for r in rows}
    return [sources[key] for key in keys if key in sources]


def search(
    conn: sqlite3.Connection,
    project_id: str,
    material_ids: list[str],
    query: str,
    limit: int = 5,
    *,
    editions: dict[str, str] | None = None,
    reserved_id: str | None = None,
) -> list[dict]:
    hits = search_candidates(
        conn, project_id, material_ids, query, limit, editions=editions, reserved_id=reserved_id
    )
    return read_passages(conn, project_id, material_ids, hits)


def eligible_excerpt(
    conn: sqlite3.Connection, project_id: str, material_id: str, limit: int = 5
) -> list[dict]:
    """Read a template in document order through the same project and eligibility checks."""
    hits = conn.execute(
        """SELECT p.id,p.material_id,p.version FROM material_passages p
        JOIN current_materials m ON m.id=p.material_id AND m.version=p.version
        WHERE m.project_id=? AND m.id=? AND p.evidence_use='eligible'
        ORDER BY p.page,p.passage_rowid LIMIT ?""",
        (project_id, material_id, limit),
    )
    return read_passages(conn, project_id, [material_id], [dict(r) for r in hits])


def resolve_original(
    conn: sqlite3.Connection,
    root: Path,
    project_id: str,
    material_id: str,
    version: str,
    *,
    preview: Preview | None = None,
) -> Path:
    predicate, owner_arg = _owner(project_id)
    row = conn.execute(
        f"""SELECT v.format FROM material_versions v JOIN materials m ON m.id=v.material_id
           WHERE {predicate} AND v.material_id=? AND v.version=?""",
        (owner_arg, material_id, version),
    ).fetchone()
    if row is None:
        raise FileNotFoundError("此材料版本不可用。")
    if preview is not None:
        entry = FORMATS.get(row["format"])
        if entry is None or entry.preview != preview:
            raise FileNotFoundError("此材料版本不支持该预览方式。")
    path = _original_path(root, material_id, version, row["format"])
    if path.is_file():
        with path.open("rb") as original:
            if hashlib.file_digest(original, "sha256").hexdigest() == version:
                return path
    raise FileNotFoundError("此材料版本的原件缺失或已损坏。")


def resolve_pdf(
    conn: sqlite3.Connection, root: Path, project_id: str, material_id: str, version: str
) -> Path:
    return resolve_original(conn, root, project_id, material_id, version, preview="pdf")
