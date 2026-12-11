"""Reopen the edition-bound passages chosen when a transfer question was issued."""

import json

from study_route.materials import library


def issued_passages(conn, turn, goal, selected):
    origin = conn.execute(
        "SELECT result FROM study_turns WHERE id=? AND project_id=? AND state='completed'",
        (turn["situation_id"], turn["project_id"]),
    ).fetchone()
    basis = json.loads(origin["result"]).get("issued_question") if origin else None
    if (
        not isinstance(basis, dict)
        or basis.get("goal") != goal
        or basis.get("prompt") != turn["prompt"]
    ):
        return []
    return read_frozen_sources(conn, turn["project_id"], selected, basis.get("sources"))


def read_frozen_sources(
    conn,
    project_id: str,
    selected: list[str],
    refs: list[dict],
    *,
    current_editions: bool = True,
    parser: str | None = None,
) -> list[dict]:
    """Resolve the same eligible edition, original text, parser and locator at settlement."""

    if not isinstance(refs, list) or not 1 <= len(refs) <= 5:
        return []
    hits = []
    for ref in refs:
        if (
            not isinstance(ref, dict)
            or not all(
                isinstance(ref.get(key), str) for key in ("passage_id", "material_id", "version")
            )
            or type(ref.get("page")) is not int
        ):
            return []
        hits.append(
            {"id": ref["passage_id"], "material_id": ref["material_id"], "version": ref["version"]}
        )

    passages = library.read_passages(
        conn, project_id, selected, hits, current_editions=current_editions, parser=parser
    )
    if len(passages) != len(refs):
        return []
    unique = {}
    for ref, passage in zip(refs, passages, strict=True):
        quote = ref.get("quote")
        if (
            passage["page"] != ref.get("page")
            or passage["parser_version"] != ref.get("parser_version")
            or passage["box"] != ref.get("box")
            or passage.get("locator") != ref.get("locator")
            or passage["kind"] != ref.get("kind")
            or not isinstance(quote, str)
            or not quote.strip()
            or quote not in passage["text"]
        ):
            return []
        unique[passage["id"]] = passage
    return list(unique.values())
