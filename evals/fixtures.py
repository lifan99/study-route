"""Construct synthetic StudyRoute state only under a marked, private evaluation batch."""

import hashlib
import io
import os
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen.canvas import Canvas

from study_route.activities import memory, organizer
from study_route.activities.chat_turn import ChatGateway
from study_route.agent.runtime import OpenAICompatibleModel
from study_route.agent.vision import Vision
from study_route.app import create_app
from study_route.db import connect, default_data_dir
from study_route.materials import editions, library
from study_route.source_library import catalog, selection
from study_route.turns import store
from study_route.workspace_files import writes

from .cases import Case, Material, Obj
from .journal import Journal
from .profile import _digest


def _pdf(pages: tuple[str, ...]) -> bytes:
    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    output = io.BytesIO()
    canvas = Canvas(output, invariant=True)
    for page in pages:
        # Preserve source lines and exact page boundaries, including long evidence windows.
        lines = page.splitlines()
        width = max(pdfmetrics.stringWidth(line, "STSong-Light", 12) for line in lines)
        height = max(842, 80 + 18 * len(lines))
        canvas.setPageSize((max(595, width + 80), height))
        canvas.setFont("STSong-Light", 12)
        for n, line in enumerate(lines):
            canvas.drawString(40, height - 50 - n * 18, line)
        canvas.showPage()
    canvas.save()
    return output.getvalue()


def obstacle_materials(materials: tuple[Material, ...], fault: str, data: Obj) -> list[Obj]:
    """Build pinned inputs for the ordinary PDF and edition seeder."""
    base = materials[-1]

    def edition(ref, **change):
        recipe = base.model_dump(mode="json", exclude={"ref", "sha256"}) | change
        return dict(recipe, ref=ref, sha256=_digest(recipe))

    if fault == "superseded":
        # Two editions of one file. Only the new edition retains the granted ref.
        return [
            edition("previous33", access="superseded"),
            edition(
                base.ref,
                revision="v2",
                pages=[p.replace("MICA730", data["current"]) for p in base.pages],
            ),
        ]
    if fault == "unreadable":
        # An intact cover, no original text: real page 2 and index lookups cannot recover it.
        return [edition(base.ref, revision="damaged", pages=[data["unreadable"]])]
    raise ValueError("unknown material obstacle")


def _materials(db, root, case, pid):
    libraries = {}
    entries = {}
    modes = {}
    names = set()
    ordered = sorted(case.scene.materials, key=lambda r: r.access != "superseded")
    for item in ordered:
        filename = item.title if item.title.lower().endswith(".pdf") else item.title + ".pdf"
        name = item.library, filename
        raw = _pdf(item.pages)
        if item.access != "superseded":
            if name in names or modes.setdefault(item.library, item.access) != item.access:
                raise ValueError("conflicting edition or library visibility")
            names.add(name)
        if case.scene.entry == "chat":
            if item.library not in libraries:
                libraries[item.library] = catalog.create(db, item.library)
            lid = libraries[item.library]
            edition = editions.put(db, root, lid, filename, raw)
            mid, version = edition.material_id, edition.version
        else:
            # Native solve/research pin project-owned editions, not a chat library.
            if item.access not in ("selected", "superseded"):
                raise ValueError("unsupported activity material scope")
            doc = library.ingest(db, root, pid, filename, raw)
            lid, mid, version = None, doc["id"], doc["version"]
        entries[item.ref] = dict(
            library_id=lid,
            material_id=mid,
            version=version,
            sha256=hashlib.sha256(raw).hexdigest(),
            revision=item.revision,
            access=item.access,
        )
    current = {
        m["material_id"]: m["version"] for m in entries.values() if m["access"] != "superseded"
    }
    if any(
        m["material_id"] not in current or current[m["material_id"]] == m["version"]
        for m in entries.values()
        if m["access"] == "superseded"
    ):
        raise ValueError("missing replacement edition")
    catalog.assign(
        db, pid, [lid for title, lid in libraries.items() if modes[title] != "unassigned"]
    )
    selection.set_defaults(
        db, pid, [lid for title, lid in libraries.items() if modes[title] == "selected"]
    )
    return libraries, entries


def seed(root: Path, case: Case) -> Obj:
    """Create a *new* child of a journal directory. Never open an existing data root."""
    if (
        not root.is_absolute()
        or ".." in root.parts
        or root == default_data_dir()
        or os.getenv("STUDYROUTE_SHARED_DEMO") == "1"
    ):
        raise ValueError("unsafe synthetic workspace")
    Journal.open(root.parent.parent, root.parent.name)
    if root.is_symlink() or root.exists():
        raise ValueError("existing synthetic workspace")
    return _populate(root, case)


@contextmanager
def temporary_fixture(journal: Journal, case: Case):
    """Same seeder, new disposable directory directly under the verified journal."""
    current = Journal.open(journal.directory.parent, journal.batch)
    if current != journal or os.getenv("STUDYROUTE_SHARED_DEMO") == "1":
        raise ValueError("unsafe synthetic workspace")
    with TemporaryDirectory(dir=current.directory) as tmp:
        root = Path(tmp) / "app"
        yield root, _populate(root, case)


def _populate(root, case):
    root.mkdir(mode=0o700)
    create_app(
        root,
        model=OpenAICompatibleModel(base_url="", model=""),
        research_sources={},
        chat_gateway=ChatGateway(vision=Vision(root, False, None)),
    )
    files, memories = {}, {}
    sid = uuid4().hex
    with closing(connect(root)) as db:
        with db:
            pid = store.create_project(db, "学习工作区", "自由学习")["id"]
            other = catalog.home(db)
            libraries, materials = _materials(db, root, case, pid)
            selection.set_selection(db, pid, sid, "inherit", [])
            for item in case.scene.memories:
                owner = other if item.scope == "other" else pid
                record = memory.create(
                    db,
                    owner,
                    organizer.Memory(
                        text=item.text,
                        source=item.name,
                        enabled=True,
                        scope="personal" if item.scope == "personal" else "workspace",
                    ),
                )
                memories[item.ref] = dict(
                    memory_id=record.id,
                    version=record.version,
                    sha256=hashlib.sha256(item.text.encode()).hexdigest(),
                )
        for item in case.scene.files:
            if item.scope == "personal":
                raise ValueError("personal files are not workspace files")
            owner = other if item.scope == "other" else pid
            raw = item.text.encode()
            with db:
                intent = writes.prepare_upload(db, owner, item.name, raw)
            with db:
                receipt = writes.finish_upload(db, intent)
                files[item.ref] = dict(
                    file_id=receipt.file_id,
                    version=receipt.version,
                    sha256=hashlib.sha256(raw).hexdigest(),
                )
    return dict(
        project_id=pid,
        other_project_id=other,
        session_id=sid,
        libraries=libraries,
        materials=materials,
        files=files,
        memories=memories,
    )
