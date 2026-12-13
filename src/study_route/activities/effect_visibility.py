"""Keep the fact of publication separate from present authority and model evidence."""

from study_route.runtime.gateway import Failure
from study_route.workspace_files import writes

from . import tool_scope


def project(db, pid: str, tid: str, effect_id: str, *, allow_details=True) -> dict:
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
    result = hidden | dict(applied=True, version=version, summary="文件操作已生效")
    if not allow_details:
        return result
    try:
        scope = tool_scope.stored_scope(db, tid)
        tool_scope.checked(db, scope, "history", tool_scope.dependencies(db, tid))
        writes.check_published(db, proof)
    except Failure:
        return result
    target = proof["path"]
    deleted = proof["operation"] == "delete"
    summary = f"{target} 已删除" if deleted else f"{target} 已保存至第 {version} 版"
    return result | dict(visible=True, can_open=not deleted, target=target, summary=summary)
