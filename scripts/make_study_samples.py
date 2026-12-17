"""Regenerate the two short Chinese PDFs used in the first study session."""

from pathlib import Path

from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen.canvas import Canvas


def write_pdf(path: Path, pages: list[tuple[str, list[str]]]) -> None:
    doc = Canvas(str(path), pagesize=(595, 842), invariant=True)
    doc.setTitle(path.stem)
    for number, (heading, paragraphs) in enumerate(pages, 1):
        doc.setFont("STSong-Light", 23)
        doc.drawString(55, 747, heading)
        doc.setFont("STSong-Light", 14)
        for index, paragraph in enumerate(paragraphs):
            doc.drawString(55, 680 - 33 * index, paragraph)
        doc.drawString(55, 63, f"StudyRoute自编学习材料    {number}")
        doc.showPage()
    doc.save()


if __name__ == "__main__":
    dest = Path(__file__).resolve().parents[1] / "examples" / "materials"
    dest.mkdir(exist_ok=True)
    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    write_pdf(
        dest / "速度与方向.pdf",
        [
            ("怎样描述速度", ["比较两段运动时，先说明观察对象和时刻。"]),
            (
                "转弯时的速度",
                [
                    "速度既有大小，也有方向。",
                    "汽车以不变的速率转弯时，速度的方向改变，所以速度发生变化。",
                ],
            ),
        ],
    )
    write_pdf(
        dest / "仪表盘观察.pdf",
        [
            (
                "仪表盘能告诉我们什么",
                [
                    "行车记录中，汽车在两个时刻的仪表盘读数都是每小时三十千米。",
                    "试说明这两次读数可以用来比较什么。",
                ],
            ),
        ],
    )
