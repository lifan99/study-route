"""Retain text rise and paint visibility when pdfminer builds pdfplumber's geometry."""

from math import hypot

from pdfminer.layout import LTLine, LTPage, LTRect
from pdfminer.pdfinterp import PDFPageInterpreter
from pdfminer.psparser import literal_name
from pdfplumber.page import PdfminerException, PDFPageAggregatorWithMarkedContent

from .pdf_geometry import intersects


def _near_white(space, color) -> bool:
    values = color if isinstance(color, (tuple, list)) else (color,)
    if not all(isinstance(v, (int, float)) for v in values):
        return False
    if space.name in {"DeviceGray", "DeviceRGB"}:
        return all(v >= 0.98 for v in values)
    return space.name == "DeviceCMYK" and all(v <= 0.02 for v in values)


def _tone(space, color, low, high):
    components = (color,) if isinstance(color, (int, float)) else color
    size = {"DeviceGray": 1, "DeviceRGB": 3}.get(space.name)
    return (
        isinstance(components, (tuple, list))
        and len(components) == size
        and all(isinstance(v, (int, float)) and low <= v <= high for v in components)
    )


class _PaintDevice(PDFPageAggregatorWithMarkedContent):
    def __init__(self, page):
        super().__init__(page.pdf.rsrcmgr, pageno=page.page_number, laparams=page.pdf.laparams)
        self.uncertain = False
        self.unknown_page = False
        self.marked = []
        self.light_underlays = []
        self.grid_strokes = []
        self.wide_strokes = []
        self.underlay_scan_budget = 20000

    def render_string(self, state, seq, ncs, graphics):
        if state.render == 3:
            kind = "hidden"
        elif self.uncertain or state.render not in (0, 1, 2):
            kind = "unsupported_layout"
        elif (
            _near_white(graphics.ncs, graphics.ncolor)
            and state.render != 1
            or _near_white(graphics.scs, graphics.scolor)
            and state.render == 1
        ):
            kind = "unsupported_layout"
        elif state.rise:
            kind = "formula"
        else:
            kind = ""
        start = len(self.cur_item)
        super().render_string(state, seq, ncs, graphics)
        if kind:
            # pdfplumber's own marked-content device annotates new LT items
            # in the same container. Using the rendered glyph includes TJ
            # advances, nested transformations and the actual font baseline.
            self.marked.extend((kind, obj) for obj in self.cur_item._objs[start:])

        # A tinted heading is eligible only when every glyph above it uses
        # simple, strongly contrasting ink in its actual PDF rendering mode.
        if self.light_underlays:
            if kind or state.render != 0 or not _tone(graphics.ncs, graphics.ncolor, 0, 0.4):
                glyphs = self.cur_item._objs[start:]
                self.light_underlays = [
                    rect
                    for rect in self.light_underlays
                    if not any(intersects(rect.bbox, glyph.bbox) for glyph in glyphs)
                ]

    def paint_path(self, state, stroke, fill, evenodd, path):
        start = len(self.cur_item)
        super().paint_path(state, stroke, fill, evenodd, path)
        # Account for the pen's extent, even when its centerline falls outside
        # the table. Stroke width is in the current user coordinate system.
        a, b, c, d, _, _ = self.ctm
        width = (state.linewidth or 1.0) * max(hypot(a, c), hypot(b, d))
        if stroke and width > 1.5:
            for obj in self.cur_item._objs[start:]:
                miter = state.miterlimit if isinstance(state.miterlimit, (int, float)) else 10
                reach = width if isinstance(obj, LTLine) else width * max(1, miter)
                self.wide_strokes.append((obj, reach))
        if self.uncertain:
            self.marked.extend(("unsupported_layout", obj) for obj in self.cur_item._objs[start:])
        elif isinstance(self.cur_item, LTPage) and len(self.cur_item) == start + 1:
            obj = self.cur_item._objs[start]
            if (
                isinstance(obj, LTRect)
                and fill
                and not stroke
                and _tone(state.ncs, state.ncolor, 0.85, 1)
                and start < self.underlay_scan_budget
            ):
                self.underlay_scan_budget -= start + 1
                if any(intersects(obj.bbox, prior.bbox) for prior in self.cur_item._objs[:start]):
                    return
                # First paint in this region: a later opaque cover of existing
                # text or a previously painted grid cannot qualify.
                self.light_underlays.append(obj)
            elif (
                self.light_underlays
                and isinstance(obj, LTLine)
                and stroke
                and not fill
                and _tone(state.scs, state.scolor, 0, 0.65)
            ):
                if 0 < width <= 1.5:
                    self.grid_strokes.append(obj)


class _PaintInterpreter(PDFPageInterpreter):
    def __init__(self, rsrcmgr, device):
        super().__init__(rsrcmgr, device)
        self.saved = []

    def do_q(self):
        self.saved.append(self.device.uncertain)
        super().do_q()

    def do_Q(self):
        if self.saved:
            self.device.uncertain = self.saved.pop()
        super().do_Q()

    def do_Do(self, name):
        # A nested Form executes within an implicit save/restore pair.
        previous = self.device.uncertain
        try:
            super().do_Do(name)
        finally:
            self.device.uncertain = previous

    def do_W(self):
        self.device.uncertain = True

    do_W_a = do_W

    def do_gs(self, name):
        # pdfminer does not implement external graphics-state parameters (soft
        # masks, blending and opacity). Restrict abstention to painted objects
        # in this frame instead of invalidating the rest of the page.
        self.device.uncertain = True

    def do_Tr(self, mode):
        super().do_Tr(mode)
        if self.textstate.render >= 4:
            self.device.uncertain = True

    def do_sh(self, name):
        self.device.unknown_page = True

    def do_BDC(self, tag, props):
        if literal_name(tag) == "OC":
            self.device.unknown_page = True
        super().do_BDC(tag, props)


def paint_regions(
    page,
) -> tuple[bool, list[tuple[str, dict]], list[dict], list[dict], list[tuple[dict, float]]]:
    device = _PaintDevice(page)
    try:
        _PaintInterpreter(page.pdf.rsrcmgr, device).process_page(page.page_obj)
        # Populate the same cached LTPage consumed by Page.chars, lines and
        # find_tables. This keeps geometry and visibility in one render pass.
        page._layout = device.get_result()
        marked = [(kind, page.process_object(obj)) for kind, obj in device.marked]
        if not device.light_underlays:
            return device.unknown_page, marked, [], [], []
        return (
            device.unknown_page,
            marked,
            [page.process_object(obj) for obj in device.light_underlays],
            [page.process_object(obj) for obj in device.grid_strokes],
            [(page.process_object(obj), reach) for obj, reach in device.wide_strokes],
        )
    except Exception as exc:
        raise PdfminerException(exc) from exc
