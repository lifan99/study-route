"""A read-only, script-free view of the source units behind a material citation."""

from html import escape
from urllib.parse import urlencode

from fastapi.responses import HTMLResponse


def _body(block: dict) -> str:
    text = block["text"]
    if block["kind"] == "table":
        rows = [line.split("\t") for line in text.split("\n")]
        if len(rows) > 1 and all(len(row) == len(rows[0]) for row in rows):
            headings = "".join(f'<th scope="col">{escape(cell)}</th>' for cell in rows[0])
            contents = []
            for row in rows[1:]:
                cells = "".join(f"<td>{escape(cell)}</td>" for cell in row[1:])
                contents.append(f'<tr><th scope="row">{escape(row[0])}</th>{cells}</tr>')
            return f'<div class="scroll"><table><thead><tr>{headings}</tr></thead><tbody>{"".join(contents)}</tbody></table></div>'
    return f"<pre>{escape(text)}</pre>"


_PAGE_SIZE = 50
_REASONS = {
    "image": "图像内容待核对",
    "formula": "公式待核对",
    "table": "表格关系待核对",
    "reading_order": "阅读顺序待核对",
    "drawing": "图形待核对",
    "encoding": "字符待核对",
    "blank": "本处为空白",
    "needs_ocr": "图片文字待识别",
    "legacy": "旧版解析待核对",
}


def _entry(item: dict, unit: int, selected: bool) -> str:
    state = ' aria-current="location"' if selected else ""
    loc = item.get("locator") or {}
    if "text" in item:
        label = escape(loc.get("label", f"第 {unit} 页"))
        return (
            f'<section id="p-{escape(item["id"])}"{state}><h2>{label}</h2>{_body(item)}</section>'
        )
    reason = _REASONS.get(item["kind"], "此处结构待核对")
    detail = ""
    if loc.get("cache_status") in {"missing", "present"}:
        formula = escape(str(loc.get("formula") or ""))
        if loc["cache_status"] == "missing":
            cache = "原件未保存计算结果。"
        else:
            value = loc.get("cached_display")
            cache = (
                f"原件保存的上次结果为 {escape(str(value))}，请对照原件核对。"
                if value is not None
                else "原件有缓存，显示值待核对。"
            )
        detail = f"<pre>{formula}</pre><p>{cache}</p>"
    return (
        f'<aside id="i-{escape(item.get("anchor") or "")}"{state}><strong>'
        f"{escape(loc.get('label', ''))}</strong> {reason}{detail}</aside>"
    )


def render_unit(
    info: dict,
    unit: dict,
    parser: str | None,
    passage_id: str | None,
    issue_id: str | None,
    part: int = 1,
) -> HTMLResponse:
    current = unit["unit"]
    params = {"parser": parser} if parser else {}
    original = "../../original"
    if info.get("turn_id"):
        params["turn_id"] = info["turn_id"]
        original += "?" + urlencode({"turn_id": info["turn_id"]})
    suffix = "?" + escape(urlencode(params)) if params else ""
    nav = [f'<a href="{original}" download>下载同版原件</a>']
    if not info.get("turn_id") and current > 1:
        nav.append(f'<a href="../{current - 1}/view{suffix}">上一处</a>')
    if not info.get("turn_id") and current < info["pages"]:
        nav.append(f'<a href="../{current + 1}/view{suffix}">下一处</a>')
    items = [*unit["blocks"], *unit["issues"]]
    selected = next(
        (
            n
            for n, item in enumerate(items)
            if (passage_id and item.get("id") == passage_id)
            or (issue_id and item.get("anchor") == issue_id)
        ),
        None,
    )
    if selected is not None:
        part = selected // _PAGE_SIZE + 1
    count = max(1, (len(items) + _PAGE_SIZE - 1) // _PAGE_SIZE)
    if part > count:
        raise FileNotFoundError("此材料位置不存在。")
    if count > 1:
        for jump, label in ((part - 1, "上一组片段"), (part + 1, "下一组片段")):
            if 1 <= jump <= count:
                query = escape(urlencode({**params, "part": jump}))
                nav.append(f'<a href="?{query}">{label}</a>')
        nav.append(f"<span>本处片段 {part} / {count}</span>")
    start = (part - 1) * _PAGE_SIZE
    entries = [
        _entry(item, current, n == selected)
        for n, item in enumerate(items[start : start + _PAGE_SIZE], start)
    ]
    title = escape(info["name"])
    if info.get("historical"):
        title += " · 旧版 " + escape(info["version"][:8])
    body = "".join(entries) or "<p>此处没有可展示的正文。</p>"
    if info.get("page_image"):
        body = '<img src="image" alt="原页图像" style="max-width:100%" />' + body
    html = f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{title} · 材料位置</title>
<style>body{{max-width:54rem;margin:auto;padding:1.5rem;font:1rem/1.65 system-ui,sans-serif;color:#1a2836}}
nav{{display:flex;gap:1.25rem;flex-wrap:wrap}}h1{{font-size:1.45rem;overflow-wrap:anywhere}}h2{{font-size:1.05rem}}
section,aside{{margin-top:1rem;padding:.8rem;border:1px solid #ccc;border-radius:.4rem}}
[aria-current]{{border:2px solid #316453;background:#f2f8f3}}pre{{white-space:pre-wrap;overflow-wrap:anywhere}}
.scroll{{overflow:auto}}table{{border-collapse:collapse}}th,td{{text-align:left;padding:.35rem .6rem;border:1px solid #aaa}}</style>
<main><h1>{title}</h1><nav>{" ".join(nav)}</nav>{body}</main></html>"""
    return HTMLResponse(
        html,
        headers={
            "Content-Security-Policy": "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; frame-ancestors 'self'; base-uri 'none'; form-action 'none'"
        },
    )
