"""Export and relocate annotations using their project-authorized original anchors."""

import io
import json

from pypdf import PdfWriter
from pypdf.annotations import Text

from study_route.activities import reading
from study_route.materials import library
from study_route.turns import store


def passage(db, pid, ptr):
    blocks = library.unit_contents(
        db, pid, ptr.material_id, ptr.version, ptr.unit, parser=ptr.parser
    )
    return next((b["text"] for b in blocks if b["id"] == ptr.passage_id), "")


def update_edition(db, pid, mid, version):
    rows = db.execute(
        """SELECT a.id FROM reading_annotations a LEFT JOIN annotation_matches s ON s.id=a.id
        WHERE a.project_id=? AND json_extract(a.source,'$.material_id')=? AND json_extract(a.source,'$.version')!=?
        AND (s.version IS NULL OR s.version!=?)""",
        (pid, mid, version, version),
    ).fetchall()
    for row in rows:
        result = relocate(db, pid, row[0])
        db.execute(
            """INSERT INTO annotation_matches VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET version=excluded.version,status=excluded.status""",
            (row[0], version, result["status"]),
        )


def relocate(db, pid, aid):
    row = db.execute(
        "SELECT source FROM reading_annotations WHERE id=? AND project_id=?", (aid, pid)
    ).fetchone()
    if not row:
        raise KeyError("找不到批注")
    ptr = reading.Pointer.model_validate_json(row[0])
    origin = db.execute("SELECT source,quote FROM annotation_origins WHERE id=?", (aid,)).fetchone()
    quote = origin["quote"] if origin else passage(db, pid, ptr)
    current = next((m for m in library.list_materials(db, pid) if m["id"] == ptr.material_id), None)
    source = json.loads(row[0])
    if not current or not quote:
        return {"status": "missing", "source": source}
    if current["version"] == ptr.version:
        return {"status": "located", "source": source}
    matches = []
    for unit in range(1, current["pages"] + 1):
        for block in library.unit_contents(db, pid, ptr.material_id, current["version"], unit):
            pos = block["text"].find(quote)
            if pos >= 0:
                if matches or block["text"].find(quote, pos + 1) >= 0:
                    return {"status": "ambiguous", "source": source}
                matches.append(
                    {
                        "unit": unit,
                        "material_id": ptr.material_id,
                        "version": current["version"],
                        "passage_id": block["id"],
                    }
                )
    if not matches:
        return {"status": "missing", "source": source}
    db.execute("INSERT OR IGNORE INTO annotation_origins VALUES(?,?,?)", (aid, row[0], quote))
    db.execute(
        "UPDATE reading_annotations SET source=? WHERE id=?", (store.encode(matches[0]), aid)
    )
    return {"status": "located", "source": matches[0]}


def export(db, root, pid, mid, version, fmt):
    edition = library.edition_info(db, pid, mid, version)
    rows = db.execute(
        """SELECT a.source,a.text,o.quote FROM reading_annotations a LEFT JOIN annotation_origins o ON o.id=a.id WHERE a.project_id=? AND json_extract(a.source,'$.material_id')=? AND json_extract(a.source,'$.version')=? ORDER BY a.rowid""",
        (pid, mid, version),
    )
    if fmt == "pdf":
        writer = PdfWriter(clone_from=str(library.resolve_pdf(db, root, pid, mid, version)))
        for row in rows:
            ptr = reading.Pointer.model_validate_json(row["source"])
            box = writer.pages[ptr.unit - 1].cropbox
            left, top = float(box.left) + 8, float(box.top) - 8
            writer.add_annotation(
                ptr.unit - 1, Text(rect=(left, top - 18, left + 18, top), text=row["text"])
            )
        out = io.BytesIO()
        writer.write(out)
        return out.getvalue()
    if fmt != "md":
        raise ValueError("仅支持 Markdown 和 PDF")
    lines = [f"# {edition['name']}", f"版本 {version}"]
    for row in rows:
        ptr = reading.Pointer.model_validate_json(row["source"])
        lines.extend(
            [
                f"## 位置 {ptr.unit} · {ptr.passage_id or '整页'}",
                "\n".join("> " + x for x in (row["quote"] or passage(db, pid, ptr)).splitlines()),
                row["text"],
            ]
        )
    return "\n\n".join(lines).encode()
