from study_route.api.unit_view import render_unit


def test_long_worksheet_opens_at_quoted_cell_and_pages_remain_navigable():
    blocks = [
        {"id": str(n), "text": f"Cell-{n:04}", "kind": "text", "locator": {"label": f"A{n}"}}
        for n in range(135)
    ]
    unit = {"unit": 1, "blocks": blocks, "issues": []}
    info = {"name": "表.xlsx", "pages": 1}
    body = render_unit(info, unit, "xlsx-1", "121", None).body.decode()
    assert "Cell-0121" in body and "Cell-0001" not in body and 'aria-current="location"' in body
    assert "part=2" in body
    first = render_unit(info, unit, None, None, None).body.decode()
    assert "Cell-0001" in first and "Cell-0121" not in first


def test_sheet_formula_preview_marks_missing_cached_value_and_escapes_formula():
    info = {"name": "测量.xlsx", "pages": 1}
    unit = {
        "unit": 1,
        "blocks": [],
        "issues": [
            {
                "kind": "formula",
                "anchor": "abc",
                "locator": {"label": "读数!C2", "formula": "=B2<24", "cache_status": "missing"},
            }
        ],
    }
    body = render_unit(info, unit, None, None, "abc").body.decode()
    assert "=B2&lt;24" in body and "原件未保存计算结果" in body
