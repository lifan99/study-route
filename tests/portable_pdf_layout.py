"""Run with the unpacked Windows package's Python. Uses synthetic PDFs and a temporary project."""

import argparse
import asyncio
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from PIL import Image, ImageDraw
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from study_route import app


def fixture() -> bytes:
    image = Image.new("RGB", (440, 180), "white")
    ImageDraw.Draw(image).text((40, 55), "LESSON PAGE TWO", fill="black", font_size=34)
    raster = BytesIO()
    image.save(raster, format="PDF", resolution=100)
    writer = PdfWriter()
    page = writer.add_blank_page(width=450, height=500)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
    )
    stream = DecodedStreamObject()
    stream.set_data(b"BT /F1 12 Tf 40 420 Td (A readable caption.) Tj ET")
    page.replace_contents(stream)
    writer.append(PdfReader(raster))
    data = BytesIO()
    writer.write(data)
    return data.getvalue()


async def verify(source: bytes, *, require_ocr: bool = False) -> None:
    with TemporaryDirectory() as data:
        transport = httpx.ASGITransport(app=app.create_app(Path(data)))
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8787"
        ) as client:
            await exercise(client, source, require_ocr)


async def exercise(client: httpx.AsyncClient, source: bytes, require_ocr: bool) -> None:
    async def project(title):
        r = await client.post(
            "/api/projects", json={"title": title, "goal": "Explain the printed scan."}
        )
        return "/api/projects/" + r.raise_for_status().json()["id"]

    first = await project("Material geometry")
    other = await project("Other project")
    upload = await client.post(
        first + "/materials", files={"file": ("layout.pdf", source, "application/pdf")}
    )
    m = upload.raise_for_status().json()
    assert m["pages"] == 2
    suffix = f"/materials/{m['id']}/versions/{m['version']}"
    assert (await client.get(first + suffix + "/pdf")).raise_for_status().content == source
    quality = (await client.get(first + suffix + "/quality")).raise_for_status().json()
    area = next(x for x in quality["issues"] if x["kind"] == "needs_ocr" and x["page"] == 2)
    assert (await client.get(other + suffix + "/quality")).status_code == 404
    params = dict(zip(("left", "top", "right", "bottom"), area["box"] or (0, 0, 1, 1), strict=True))
    cropped = (
        await client.get(first + suffix + "/pages/2/region", params=params)
    ).raise_for_status()
    assert len(PdfReader(BytesIO(cropped.content)).pages) == 1
    if require_ocr:
        recognized = (
            await client.post(first + suffix + "/pages/2/ocr", params=params)
        ).raise_for_status()
        assert "LESSON" in recognized.json()["text"].upper(), recognized.text
        assert (
            await client.post(other + suffix + "/pages/2/ocr", params=params)
        ).status_code == 404
    assert (await client.get(other + suffix + "/pages/2/region", params=params)).status_code == 404
    assert (await client.get(first + suffix + "/pages/3/region", params=params)).status_code in {
        404,
        422,
    }
    # The only relevant words are pixels on the scan. Never turn that absence into a wrong answer.
    result = (
        (
            await client.post(
                first + "/turns",
                json={
                    "submission_id": "native-scan",
                    "answer": "The printed scan says LESSON.",
                    "material_ids": [m["id"]],
                    "in_reply_to": None,
                },
            )
        )
        .raise_for_status()
        .json()
    )
    assert result["state"] == "completed" and result["status"] == "unconfirmed", result
    assert result["coverage"] is None and "第 2 页" in result["text"]
    print(
        "PDF layout HTTP: mixed scan, physical page, crop, project scope and ungraded answer passed."
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("package", type=Path)
    parser.add_argument("--require-ocr", action="store_true")
    args = parser.parse_args()
    package = args.package.resolve()
    assert Path(app.__file__).resolve().is_relative_to(package / "app"), "请使用本次发行包的 Python"
    asyncio.run(verify(fixture(), require_ocr=args.require_ocr))
