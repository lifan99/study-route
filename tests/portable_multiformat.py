"""从解压后的 Windows 便携包检查材料原件、结构引用、离线教学边界和备份。"""

import argparse
import hashlib
import json
import subprocess
import sys
import tempfile
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import httpx
from docx import Document
from openpyxl import Workbook
from PIL import Image, ImageDraw
from pptx import Presentation
from pptx.util import Inches

from study_route import app
from study_route.backup import export_backup, restore_backup


def as_bytes(document):
    target = BytesIO()
    document.save(target)
    return target.getvalue()


def board(fmt):
    output = BytesIO()
    with Image.new("RGB", (420, 140), "white") as img:
        ImageDraw.Draw(img).text((20, 24), "ORBIT 57", fill="black", font_size=54)
        exif = Image.Exif()
        if fmt == "JPEG":
            exif[274] = 6
        img.save(output, fmt, exif=exif)
    return output.getvalue()


def epub():
    output = BytesIO()
    with ZipFile(output, "w") as book:
        book.writestr("mimetype", "application/epub+zip")
        book.writestr(
            "META-INF/container.xml",
            '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="Book/main.opf" '
            'media-type="application/oebps-package+xml"/></rootfiles></container>',
        )
        book.writestr(
            "Book/main.opf",
            '<package xmlns="http://www.idpf.org/2007/opf" version="3.0"><manifest>'
            '<item id="a" href="a.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="z" href="z.xhtml" media-type="application/xhtml+xml"/></manifest>'
            '<spine><itemref idref="z"/><itemref idref="a"/></spine></package>',
        )
        for key, paragraph in [("a", "复测条件"), ("z", "温度定义")]:
            book.writestr(
                f"Book/{key}.xhtml",
                '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>温度</title>'
                "<style>.omitted { display: none }</style></head>"
                f'<body><h1>实验</h1><p>{paragraph}</p><p class="omitted">隐藏答案标记</p></body></html>',
            )
    return output.getvalue()


def fixtures():
    doc = Document()
    doc.add_heading("速度", level=1)
    doc.add_paragraph("汽车转弯时速度的方向改变。")
    slides = Presentation()
    for i in range(1, 4):
        slide = slides.slides.add_slide(slides.slide_layouts[6])
        if i == 2:
            slide.shapes.add_picture(BytesIO(board("PNG")), 0, 0, width=Inches(3))
        else:
            slide.shapes.add_textbox(0, 0, Inches(4), Inches(1)).text = f"第{i}张的转弯例子"
    book = Workbook()
    data = book.active
    data.title = "采样结果"
    header = ["实验", "2024 温度（℃）", "2025 温度（℃）"]
    data.append(header)
    data.append(["火山组乙", 24, 24])
    for idx in range(100):
        data.append([f"其他样本{idx}", 24, 20])
    distractor = book.create_sheet("复核记录")
    distractor.append(header)
    distractor.append(["另一次观测", 24, 24])
    return {
        "notes.txt": "开始\n先记录观测条件。\n".encode("utf-8-sig"),
        "outline.md": "# 实验目的\n\n漂移观测\n\n![图片替代文字标记](figure.png)\n".encode(),
        "other.markdown": "同一份 Markdown 格式也可用长后缀。".encode(),
        "direction.docx": as_bytes(doc),
        "curve.pptx": as_bytes(slides),
        "trials.xlsx": as_bytes(book),
        "sensor.csv": '实验,温度（℃）\r\n"试验\n乙",24\r\n'.encode(),
        "sensor.tsv": "实验\t温度（℃）\n测站丁\t28\n".encode(),
        "book.epub": epub(),
        "board.png": board("PNG"),
        "turn.jpg": board("JPEG"),
        "turn.jpeg": board("JPEG"),
    }


class OfflineProvider:
    def __init__(self):
        self.selected = None

    def respond(self, request):
        body = json.loads(request.content)
        phase = body["response_format"]["json_schema"]["name"]
        data = json.loads(body["messages"][-1]["content"])
        if phase == "material_coverage":
            if "黑板" in data["goal"]:
                result = {"status": "missing", "missing_basis": "黑板", "readable_basis": False}
            else:
                result = {"status": "full", "missing_basis": ""}
        else:
            assert phase == "teaching_suggestion"
            self.selected = next(
                p
                for p in data["passages"]
                if all(word in p["text"] for word in ("火山组乙", "2025", "24"))
            )
            cite = {"passage_id": self.selected["id"], "quote": "24"}
            result = {
                "sufficiency": "unknown",
                "answer_excerpt_id": "",
                "support": [cite],
                "help_kind": "key_hint",
                "citations": [cite],
                "text": "请核对 24 所在列的年份和单位。",
                "transfer_prompt": "",
            }
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps(result)},
                    }
                ]
            },
        )


def project(client, goal):
    result = client.post("/api/projects", json={"title": "便携包多格式校验", "goal": goal})
    return "/api/projects/" + result.raise_for_status().json()["id"]


def upload(client, base, name, data):
    return client.post(
        base + "/materials", files={"file": (name, data, "application/octet-stream")}
    )


def check_sources(client, editions, sources):
    for name, edition in editions.items():
        assert client.get(edition + "/original").raise_for_status().content == sources[name], name


def verify(client, source, provider, require_ocr):
    extensions = client.get("/api/material-formats").raise_for_status().json()["extensions"]
    assert set(extensions) == {".pdf", *(Path(name).suffix for name in source)}, extensions
    base = project(client, "在采样结果找到火山组乙 2025 温度及单位。")
    other = project(client, "综合电子书的温度定义与黑板上写的公式。")
    all_materials = {}
    editions = {}
    for name, raw in source.items():
        res = upload(client, base, name, raw).raise_for_status().json()
        assert res["version"] == hashlib.sha256(raw).hexdigest(), name
        editions[name] = f"{base}/materials/{res['id']}/versions/{res['version']}"
        all_materials[name] = res
    check_sources(client, editions, source)

    def unit(name, number):
        return client.get(f"{editions[name]}/units/{number}").raise_for_status().json()

    def block(name, number, text, cell=None):
        matches = [
            b
            for b in unit(name, number)["blocks"]
            if text in b["text"] and (cell is None or cell == b["locator"].get("range"))
        ]
        assert len(matches) == 1, (name, number, text, matches)
        matched = matches[0]
        locator = matched["locator"]
        assert locator["unit"] == number and locator["label"], locator
        view = client.get(
            f"{editions[name]}/units/{number}/view", params={"passage_id": matched["id"]}
        )
        assert view.raise_for_status().headers["content-type"].startswith("text/html")
        assert text in view.text
        assert f'id="p-{matched["id"]}" aria-current="location"' in view.text
        return locator

    assert "行" in block("notes.txt", 1, "先记录观测条件")["label"]
    assert block("outline.md", 2, "漂移观测")["start_line"] == 3
    md_units = [unit("outline.md", n) for n in range(1, all_materials["outline.md"]["pages"] + 1)]
    assert all("图片替代文字标记" not in b["text"] for u in md_units for b in u["blocks"])
    assert any(i["kind"] == "image" for u in md_units for i in u["issues"])
    assert block("direction.docx", 2, "汽车转弯")["heading_path"] == ["速度"]
    assert block("curve.pptx", 3, "第3张")["shape_id"] == 2
    slide = unit("curve.pptx", 2)
    assert not slide["blocks"] and any(i["kind"] == "image" for i in slide["issues"])
    table = unit("trials.xlsx", 1)
    (target,) = [b for b in table["blocks"] if b["locator"].get("range") == "C2"]
    assert all(w in target["text"] for w in ["火山组乙", "2025", "℃", "24"]), target
    csv = block("sensor.csv", 1, "温度", "B2")
    assert csv["line_start"] == 2 and csv["line_end"] == 3 and csv["records"] == [1, 2]
    assert block("sensor.tsv", 1, "测站丁", "B2")["records"] == [1, 2]
    loc = block("book.epub", 1, "温度定义")
    assert (loc["resource"], loc["paragraph"]) == ("Book/z.xhtml", 2)
    assert block("book.epub", 2, "复测条件")["resource"] == "Book/a.xhtml"
    assert all(
        "隐藏答案标记" not in b["text"] for n in (1, 2) for b in unit("book.epub", n)["blocks"]
    )

    image = unit("board.png", 1)
    assert not image["blocks"] and image["issues"][0]["locator"]["box"] == [0, 0, 1, 1]
    preview = client.get(editions["turn.jpg"] + "/image").raise_for_status()
    with Image.open(BytesIO(preview.content)) as oriented:
        assert oriented.size == (140, 420)
    if require_ocr:
        crop = {"left": 0, "top": 0, "right": 1, "bottom": 1}
        draft = client.post(editions["board.png"] + "/image/ocr", params=crop)
        assert "ORBIT" in draft.raise_for_status().json()["text"].upper(), draft.text
        assert not unit("board.png", 1)["blocks"]

    def submit(base_url, key, answer, ids):
        res = (
            client.post(
                base_url + "/turns",
                json={
                    "submission_id": key,
                    "in_reply_to": None,
                    "answer": answer,
                    "material_ids": ids,
                },
            )
            .raise_for_status()
            .json()
        )
        assert res["answer"] == answer and res["state"] == "completed", res
        return res

    turn = submit(
        base, "table", "火山组乙 2025 温度看起来是 24℃。", [all_materials["trials.xlsx"]["id"]]
    )
    assert provider.selected and turn["citations"], turn
    (cite,) = turn["citations"]
    assert (
        cite["locator"] == target["locator"]
        and cite["version"] == all_materials["trials.xlsx"]["version"]
    )
    assert all(word in cite["quote"] for word in ("火山组乙", "2025", "℃", "24")), cite
    selected = [
        upload(client, other, n, source[n]).raise_for_status().json()["id"]
        for n in ("book.epub", "board.png")
    ]
    missing = submit(other, "mixed", "黑板公式需要再辨认，我先保留这个解释。", selected)
    assert (
        missing["status"] == "unconfirmed" and not missing["citations"] and not missing["support"]
    ), missing

    # A genuine XLSX container with a Word filename cannot supersede the verified DOCX edition.
    assert upload(client, base, "direction.docx", source["trials.xlsx"]).status_code == 422
    original = editions["direction.docx"]
    assert client.get(original.replace(base, other) + "/original").status_code == 404
    assert client.get(original.replace(base, other) + "/units/2").status_code == 404
    changed = Document()
    changed.add_paragraph("修订后的表述")
    changed_raw = as_bytes(changed)
    revised = upload(client, base, "direction.docx", changed_raw).raise_for_status().json()
    assert revised["id"] == all_materials["direction.docx"]["id"]
    assert revised["version"] != all_materials["direction.docx"]["version"]
    assert "汽车转弯" in unit("direction.docx", 2)["blocks"][0]["text"]
    editions["revision.docx"] = f"{base}/materials/{revised['id']}/versions/{revised['version']}"
    source["revision.docx"] = changed_raw
    return editions, base, cite


def render_edge(browser, profile, url):
    process = subprocess.run(
        [
            str(browser),
            "--headless",
            "--disable-gpu",
            "--no-first-run",
            "--disable-extensions",
            "--disable-background-networking",
            "--virtual-time-budget=4000",
            "--dump-dom",
            f"--user-data-dir={profile}",
            url,
        ],
        capture_output=True,
        check=True,
        timeout=45,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return process.stdout.decode("utf-8")


def run(package=None, require_ocr=False, browser=None):
    # The embedded runtime isolates sys.path; load the existing offline loopback test server.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from portable_study_http import serve

    if package:
        assert Path(sys.executable).samefile(package / "runtime/python.exe")
        assert Path(app.__file__).resolve().is_relative_to(package / "app")
    sources = fixtures()
    if package:
        sample = next((package / "samples").glob("*.pdf"))
        sources[sample.name] = sample.read_bytes()
    provider = OfflineProvider()
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        with serve(folder / "live", provider) as client:
            editions, project_url, cite = verify(client, sources, provider, require_ocr)
        export_backup(folder / "live", folder / "materials.zip")
        restore_backup(folder / "materials.zip", folder / "restored")
        with serve(folder / "restored", provider) as client:
            check_sources(client, editions, sources)
            saved = client.get(project_url).raise_for_status().json()["turns"][-1]
            assert saved["citations"] == [cite]
            still = client.get(editions["trials.xlsx"] + "/units/1").raise_for_status().json()
            assert any(b["locator"] == cite["locator"] for b in still["blocks"])
            if browser:
                from urllib.parse import urlencode

                profile = folder / "edge-profile"
                dom = render_edge(browser, profile, str(client.base_url))
                assert 'aria-label="导入学习材料"' in dom and "下载原件" in dom, (
                    "请核对构建后的材料面板"
                )
                advertised = dom.split('accept="', 1)[1].split('"', 1)[0].split(",")
                assert {".pdf", ".docx", ".pptx", ".xlsx", ".epub", ".png"}.issubset(advertised)
                query = urlencode(
                    {"parser": cite["parser_version"], "passage_id": cite["passage_id"]}
                )
                url = (
                    str(client.base_url).rstrip("/")
                    + editions["trials.xlsx"]
                    + "/units/1/view?"
                    + query
                )
                located = render_edge(browser, profile, url)
                assert f'id="p-{cite["passage_id"]}" aria-current="location"' in located
                assert all(word in located for word in ("C2", "火山组乙", "2025", "℃", "24"))
                print("Edge 已渲染恢复后的多格式材料面板和高亮到 C2 的同版引文。")
    print("离线 HTTP 已验证材料原件、各格式定位、表格引文、视觉待核、历史版本与混合备份恢复。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("package", type=Path)
    parser.add_argument("--require-ocr", action="store_true")
    parser.add_argument("--browser", type=Path, help="Windows Edge 可执行文件")
    args = parser.parse_args()
    run(args.package.resolve(), args.require_ocr, args.browser)
