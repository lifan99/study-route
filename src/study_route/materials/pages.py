"""Exact one-based unit reads. A visual page descriptor carries no pixels or invented text."""

import json

from . import library, turn_evidence


def read_page(db, editions, mid, page, view):
    missing = {"refs": [], "information": {"status": "unavailable"}}
    if (
        not isinstance(editions, library.LibraryEditions)
        or mid not in editions
        or type(page) is not int
        or page < 1
    ):
        return missing
    version = editions[mid]
    try:
        info = library.edition_info(db, editions, mid, version)
        if page > info["pages"]:
            return missing
        locator = {"material_id": mid, "version": version, "page": page, "view": view}
        result = {"refs": [], "information": {"page_ref": locator}}
        if view == "image":
            if library.FORMATS[info["format"]].preview not in ("image", "pdf"):
                return missing
            return result
        blocks = library.unit_contents(db, editions, mid, version, page)
    except FileNotFoundError:
        return missing
    hits = [
        {"id": b["id"], "material_id": mid, "version": version}
        for b in blocks
        if b["evidence_use"] == "eligible"
    ]
    for p in library.read_passages(db, editions, [mid], hits[:5]):
        ref = turn_evidence.reference(p)
        if len(json.dumps([*result["refs"], ref], ensure_ascii=False)) > 15000:
            break
        result["refs"].append(ref)
    count = len(result["refs"])
    result["information"].update(
        passage_count=count, truncated=count < len(hits), status="text" if count else "no_text"
    )
    return result


def render_page(db, root, editions, ref):
    from . import images, ocr

    mid, page, version = ref["material_id"], ref["page"], ref["version"]
    if editions.get(mid) != version:
        raise FileNotFoundError("资料版次不可用")
    owner = library.LibraryEditions({mid: version})
    path = library.resolve_original(db, root, owner, mid, version)
    info = library.edition_info(db, owner, mid, version)
    if info["format"] == "pdf":
        return ocr._render_png(path, page, None, color=True)
    if library.FORMATS[info["format"]].preview == "image" and page == 1:
        return images.preview_png(path)
    raise FileNotFoundError("没有对应页图")
