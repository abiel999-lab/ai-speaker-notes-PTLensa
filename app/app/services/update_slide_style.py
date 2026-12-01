"""Add editable slides using the source presentation's own PowerPoint theme."""

from copy import deepcopy
from io import BytesIO

from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_SHAPE_TYPE
from pptx.oxml.ns import qn
from pptx.util import Pt

from app.services.ppt_editor import text_frames

_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"


def _copy_xml(element, source, target):
    clone = deepcopy(element)
    for node in clone.iter():
        for name, value in node.attrib.items():
            if not name.startswith(_REL):
                continue
            relationship = source.part.rels.get(value)
            if relationship is None or relationship.is_external:
                return None
            node.set(name, target.part.relate_to(relationship.target_part, relationship.reltype))
    return clone


def _backdrop(shape, width, height):
    return (
        shape.shape_type in (MSO_SHAPE_TYPE.PICTURE, MSO_SHAPE_TYPE.AUTO_SHAPE)
        and not getattr(shape, "text", "").strip()
        and shape.left <= width * .05 and shape.top <= height * .05
        and shape.left + shape.width >= width * .95
        and shape.top + shape.height >= height * .95
    )


def _source_text(slide):
    frames = [(shape, frame) for shape, frame in text_frames(slide.shapes) if frame.text.strip()]
    title = slide.shapes.title
    if title is None or not title.text.strip():
        candidates = [shape for shape, frame in frames if shape.has_text_frame and len(frame.text) <= 110]
        if candidates:
            title = min(candidates, key=lambda shape: shape.top)
    body = [frame for shape, frame in frames if title is None or shape.shape_id != title.shape_id]
    return (title.text_frame if title is not None else None, body[0] if body else None)


def _sample_properties(frame):
    if frame is None:
        return None
    for paragraph in frame.paragraphs:
        for run in paragraph.runs:
            if run.text.strip() and run._r.rPr is not None:
                properties = deepcopy(run._r.rPr)
                for hyperlink in properties.xpath("./a:hlinkClick | ./a:hlinkMouseOver"):
                    properties.remove(hyperlink)
                return properties
    return None


def _solid_color(element):
    matches = element.xpath("./a:solidFill/a:srgbClr")
    return matches[0].get("val") if matches else None


def _background_color(part):
    background = part.element.cSld.find(qn("p:bg"))
    props = background.find(qn("p:bgPr")) if background is not None else None
    return _solid_color(props) if props is not None else None


def background_color(deck, slide):
    solid = (_background_color(slide) or _background_color(slide.slide_layout)
             or _background_color(slide.slide_layout.slide_master))
    for shape in slide.shapes:
        if _backdrop(shape, deck.slide_width, deck.slide_height):
            props = shape.element.find(qn("p:spPr"))
            if props is not None:
                solid = _solid_color(props) or solid
    return solid


def _table_fill(slide, row, fallback):
    table = next((shape.table for shape in slide.shapes if shape.has_table), None)
    if table is None or row >= len(table.rows):
        return fallback
    try:
        return table.cell(row, 0).fill.fore_color.rgb
    except (TypeError, AttributeError):
        return fallback


def _text_color(background):
    if background and len(background) == 6:
        try:
            r, g, b = bytes.fromhex(background)
            if (.2126 * r + .7152 * g + .0722 * b) < 128:
                return RGBColor.from_string("FFFFFF")
        except ValueError:
            pass
    return RGBColor.from_string("172B4D")


def _write(frame, text, sample, fallback, size, *, bold=False):
    frame.word_wrap = True
    for index, line in enumerate(text.splitlines() or [""]):
        paragraph = frame.paragraphs[0] if index == 0 else frame.add_paragraph()
        run = paragraph.add_run()
        if sample is not None:
            run._r.insert(0, deepcopy(sample))
        run.text = line
        run.font.size = Pt(min(run.font.size.pt, size)) if run.font.size else Pt(size)
        if sample is None or run.font.color.type is None:
            run.font.color.rgb = fallback
        if bold:
            run.font.bold = True


def add_styled_slide(deck, *, source, title, text, table=None, image=None):
    slide = deck.slides.add_slide(source.slide_layout)
    for placeholder in list(slide.placeholders):
        placeholder.element.getparent().remove(placeholder.element)
    for name in ("showMasterSp", "showMasterPhAnim"):
        value = source.element.get(name)
        if value is not None:
            slide.element.set(name, value)
    background = source.element.cSld.find(qn("p:bg"))
    solid = background_color(deck, source)
    if background is not None:
        copy = _copy_xml(background, source, slide)
        if copy is not None:
            slide.element.cSld.insert(0, copy)
    colors = source.element.find(qn("p:clrMapOvr"))
    if colors is not None:
        current = slide.element.find(qn("p:clrMapOvr"))
        if current is not None:
            slide.element.replace(current, deepcopy(colors))
        else:
            slide.element.append(deepcopy(colors))

    width, height = deck.slide_width, deck.slide_height
    for shape in source.shapes:
        if _backdrop(shape, width, height):
            copy = _copy_xml(shape.element, source, slide)
            if copy is not None:
                slide.shapes._spTree.append(copy)

    title_frame, body_frame = _source_text(source)
    title_style, body_style = map(_sample_properties, (title_frame, body_frame))
    foreground = _text_color(solid)
    left, top, full = int(width * .075), int(height * .09), int(width * .85)
    title_box = slide.shapes.add_textbox(left, top, full, int(height * .18))
    _write(title_box.text_frame, title, title_style, foreground, 30 if len(title) < 65 else 24, bold=True)
    content_width = int(full * .53) if image else full
    if text:
        body = slide.shapes.add_textbox(left, int(height * .29), content_width,
                                        int(height * (.18 if table else .60)))
        _write(body.text_frame, text, body_style if body_style is not None else title_style,
               foreground, 17 if len(text) < 320 else 14)
    if image:
        box = slide.shapes.add_picture(BytesIO(image), left + int(full * .57), int(height * .30))
        scale = min(full * .43 / box.width, height * .54 / box.height)
        box.width, box.height = int(box.width * scale), int(box.height * scale)
    if table:
        grid = slide.shapes.add_table(len(table), len(table[0]), left, int(height * (.49 if text else .31)),
                                      content_width, int(height * (.40 if text else .56))).table
        header_fill = _table_fill(source, 0, RGBColor.from_string("203955"))
        body_fill = _table_fill(source, 1, RGBColor.from_string(
            "253851" if foreground == RGBColor.from_string("FFFFFF") else "EEF3F8"
        ))
        for row, values in enumerate(table):
            for column, value in enumerate(values):
                cell = grid.cell(row, column)
                cell.fill.solid()
                fill = body_fill if row else header_fill
                cell.fill.fore_color.rgb = fill
                _write(cell.text_frame, value, None, _text_color(str(fill)), 13 if len(table) < 6 else 11, bold=row == 0)
    return slide
