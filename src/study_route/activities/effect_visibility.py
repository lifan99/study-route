"""Keep the fact of publication separate from present authority and model evidence."""

import json

from study_route.runtime.gateway import Failure
from study_route.workspace_files import writes

from . import tool_scope


def project(db, pid: str, tid: str, effect_id: str, *, allow_details=True, viewer=None) -> dict:
    """No filenames or source text on a withdrawn grant, even after re-enabling."""
    hidden = dict(applied=False, visible=False, can_open=False, version=None)
    proof = next(
        (
            p
            for p in writes.committed(db, tid)
            if p["effect_id"] == effect_id and p["project_id"] == pid
        ),
        None,
    )
    if proof is None:
        return hidden
    version = proof["version"]
    result = hidden | dict(
        area="file",
        effect_id=proof["effect_id"],
        file_id=proof["file_id"],
        operation=proof["operation"],
        applied=True,
        version=version,
        summary="文件操作已生效",
    )
    if not allow_details:
        return result
    try:
        # A new task segment cannot revive details withdrawn on the producing turn.
        if viewer is not None:
            # A later read in the same segment is not an input to an earlier write.
            from . import task_inputs

            row = db.execute(
                "SELECT json_extract(draft,'$.refs') FROM runtime_effects WHERE effect_id=? AND turn_id=?",
                (effect_id, proof["turn_id"]),
            ).fetchone()
            if not row or not row[0]:
                return result
            refs = tuple(json.loads(row[0])) + (task_inputs.WINDOW,)
            tool_scope.check_origin(db, viewer, proof["turn_id"], refs, None)
        else:
            for origin in dict.fromkeys((tid, proof["turn_id"])):
                scope = tool_scope.stored_scope(db, origin)
                tool_scope.checked(db, scope, "history", ())
        writes.check_published(db, proof)
    except Failure:
        return result
    target = proof["path"]
    deleted = proof["operation"] == "delete"
    summary = f"{target} 已删除" if deleted else f"{target} 已保存至第 {version} 版"
    return result | dict(visible=True, can_open=not deleted, target=target, summary=summary)
