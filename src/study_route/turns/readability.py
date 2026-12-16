"""Describe authorized, unreadable material regions without turning them into learning evidence."""

from study_route.agent.runtime import TutorReply
from study_route.materials import library

_DESCRIPTIONS = {
    "needs_ocr": "扫描内容尚待文字识别",
    "image": "图片内容尚待核对",
    "formula": "公式排版尚待核对",
    "table": "表格行列关系尚待核对",
    "reading_order": "分栏顺序尚待核对",
    "encoding": "部分字符无法可靠读取",
    "drawing": "图形内容尚待核对",
    "legacy": "需要重新导入原件以核对版面",
}


def reading_limits(
    conn, project_id: str, materials: list[dict], passages: list[dict]
) -> list[dict]:
    # Stable ordering preserves the document order for equally relevant gaps.
    page_rank = {}
    material_rank = {}
    for rank, passage in enumerate(passages):
        material_rank.setdefault(passage["material_id"], rank)
        page_rank.setdefault((passage["material_id"], passage["page"]), rank)
    ranked = []
    for material in materials:
        issues = library.page_issues(conn, project_id, material["id"], material["version"])
        # The model needs the nature of the gap. Crops and source paths stay local.
        page_kinds = dict.fromkeys(
            (item["page"], item["kind"], (item.get("locator") or {}).get("label"))
            for item in issues
            if item["kind"] != "blank"
        )
        for page, kind, location in page_kinds:
            key = (material["id"], page)
            priority = (
                0 if key in page_rank else 1 if material["id"] in material_rank else 2,
                page_rank.get(key, material_rank.get(material["id"], 0)),
            )
            gap = {"name": material["name"], "page": page, "kind": kind}
            if location:
                gap["location"] = location
            ranked.append((priority, gap))
    return [issue for _, issue in sorted(ranked, key=lambda item: item[0])]


def review_reply(issues: list[dict], usage: dict) -> TutorReply:
    locations = [
        f"《{item['name']}》{item.get('location') or '第 ' + str(item['page']) + ' 页'}"
        + _DESCRIPTIONS.get(item["kind"], "内容尚待核对")
        for item in issues[:2]
    ]
    suffix = "。其余位置可在材料面板查看" if len(issues) > 2 else ""
    message = "；".join(locations) + suffix + "。可打开原材料复核，当前可读正文不足以判定这次作答。"
    return TutorReply("unknown", "", message, "clarification", [], "", usage=usage)
