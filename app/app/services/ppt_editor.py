"""Apply validated deck operations with python-pptx. Never execute document content."""
from __future__ import annotations

import io
from dataclasses import dataclass, field
from pathlib import Path

from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE
from pptx.enum.text import PP_ALIGN
from pptx.util import Pt

PPTX_TYPE = "application/vnd.openxmlformats-officedocument.presentationml.presentation"


class EditError(ValueError):
    pass


@dataclass
class EditedDeck:
    file: io.BytesIO
    changes: list[dict] = field(default_factory=list)
    total_changes: int = 0
    warnings: list[str] = field(default_factory=list)

    def record(self, slide: int, before: str, after: str) -> None:
        self.total_changes += 1
        if len(self.changes) < 200:
            self.changes.append({"slide": slide, "before": before[:420], "after": after[:420]})


def open_deck(path: Path):
    try:
        deck = Presentation(path)
    except Exception:
        raise EditError("The PowerPoint could not be opened. Save a new PPTX and try again.") from None
    if not 1 <= len(deck.slides) <= 250:
        raise EditError("Choose a presentation with 1 to 250 slides.")
    return deck


def save_deck(deck, result: EditedDeck, *, max_mb: int = 40) -> EditedDeck:
    if not result.total_changes:
        raise EditError("No matching edits were found. Try describing the text or slide more specifically.")
    deck.save(result.file)
    if result.file.tell() > max_mb * 1024 * 1024:
        raise EditError(f"The updated PowerPoint exceeds the {max_mb} MB download limit.")
    result.file.seek(0)
    return result


def text_frames(shapes):
    for shape in shapes:
        if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
            yield from text_frames(shape.shapes)
        elif shape.has_text_frame:
            yield shape, shape.text_frame
        elif shape.has_table:
            for cell in shape.table.iter_cells():
                if not cell.is_spanned:
                    yield shape, cell.text_frame


ALIGNMENTS = {
    "left": PP_ALIGN.LEFT, "center": PP_ALIGN.CENTER,
    "right": PP_ALIGN.RIGHT, "justify": PP_ALIGN.JUSTIFY,
}


def format_deck(path: Path, plan) -> EditedDeck:
    deck = open_deck(path)
    result = EditedDeck(io.BytesIO())
    apply_formatting(deck, plan.edits, result)
    return save_deck(deck, result)


def apply_formatting(deck, edits, result: EditedDeck) -> None:
    count = len(deck.slides)
    if any(number > count for op in edits for number in op.slides):
        raise EditError("The instruction refers to a slide outside this deck.")
    labels = {value: name for name, value in ALIGNMENTS.items()}

    for number, slide in enumerate(deck.slides, start=1):
        title = slide.shapes.title
        title_id = title.shape_id if title is not None else None
        operations = [op for op in edits if not op.slides or number in op.slides]
        if not operations:
            continue
        for shape, frame in text_frames(slide.shapes):
            is_title = shape.shape_id == title_id
            applicable = [
                op for op in operations
                if op.scope == "all" or (op.scope == "titles" and is_title)
                or (op.scope == "body" and not is_title)
            ]
            if not applicable:
                continue
            for paragraph in frame.paragraphs:
                if not paragraph.text.strip():
                    continue
                runs = list(paragraph.runs)
                settings = {}
                for op in applicable:
                    settings.update({
                        field: value for field in ("font", "size", "alignment", "bold")
                        if (value := getattr(op, field)) is not None
                    })
                before, after = [], []
                if "font" in settings and runs:
                    old = {run.font.name for run in runs}
                    if old != {settings["font"]}:
                        before.append("Font: " + ", ".join(sorted(name or "Theme" for name in old)))
                        for run in runs:
                            run.font.name = settings["font"]
                        after.append("Font: " + settings["font"])
                if "size" in settings and runs:
                    old = {run.font.size.pt if run.font.size is not None else None for run in runs}
                    if old != {settings["size"]}:
                        before.append("Size: " + ", ".join(sorted(
                            "Theme" if size is None else f"{size:g} pt" for size in old
                        )))
                        for run in runs:
                            run.font.size = Pt(settings["size"])
                        after.append(f'Size: {settings["size"]:g} pt')
                if "alignment" in settings:
                    value = ALIGNMENTS[settings["alignment"]]
                    if paragraph.alignment != value:
                        before.append("Alignment: " + labels.get(
                            paragraph.alignment, paragraph.alignment.name.lower() if paragraph.alignment else "Theme"
                        ))
                        paragraph.alignment = value
                        after.append("Alignment: " + settings["alignment"])
                if "bold" in settings and runs and any(run.font.bold != settings["bold"] for run in runs):
                    weights = {None: "Theme", True: "Bold", False: "Regular"}
                    before.append("Weight: " + ", ".join(sorted({weights[run.font.bold] for run in runs})))
                    for run in runs:
                        run.font.bold = settings["bold"]
                    after.append("Weight: " + weights[settings["bold"]])
                if after:
                    excerpt = paragraph.text[:135]
                    result.record(number, excerpt + "\n" + " · ".join(before), excerpt + "\n" + " · ".join(after))
