from __future__ import annotations

import io
import re
from collections import defaultdict
from itertools import chain

from pptx.util import Pt
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.services.deck_ai import generate_json
from app.services.ppt_editor import EditError, EditedDeck, open_deck, save_deck, text_frames


class Replacement(BaseModel):
    model_config = ConfigDict(extra="forbid")
    slide: int = Field(ge=1, le=250)
    old: str = Field(min_length=1, max_length=600)
    new: str = Field(max_length=1200)

    @field_validator("old", "new")
    @classmethod
    def valid_paragraph_text(cls, text: str) -> str:
        if any(ord(char) < 32 for char in text):
            raise ValueError("A replacement must be contained within one paragraph.")
        return text

    @field_validator("old")
    @classmethod
    def old_is_not_blank(cls, text: str) -> str:
        if not text.strip():
            raise ValueError("Replacement source cannot be blank.")
        return text


class AddedSlide(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str = Field(min_length=1, max_length=100)
    text: str = Field(min_length=1, max_length=490)


class UpdatePlan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    replacements: list[Replacement] = Field(max_length=75)
    add_slides: list[AddedSlide] = Field(max_length=12)
    copy_attachment: bool


def _context(deck) -> list[dict]:
    budget = min(3200, 32_000 // len(deck.slides))
    return [
        {"slide": number, "text": "\n".join(text)[:budget]}
        for number, slide in enumerate(deck.slides, 1)
        if (text := [frame.text[:budget] for _, frame in text_frames(slide.shapes) if frame.text.strip()])
    ]


def _replace(paragraph, operations, found, result, number):
    runs = paragraph.runs
    original = "".join(run.text for run in runs)
    if not original or original != paragraph.text:
        return
    edits = []
    for operation in operations:
        if operation.old == operation.new:
            continue
        pattern = re.escape(operation.old)
        if operation.old[0].isalnum():
            pattern = r"(?<!\w)" + pattern
        if operation.old[-1].isalnum():
            pattern += r"(?!\w)"
        for match in re.finditer(pattern, original):
            if len(edits) >= 1000:
                raise EditError("Too many matches on one slide. Use a more specific update.")
            edits.append((match.start(), match.end(), operation.new))
            found.add(operation.old)
    previous = len(original)
    for start, end, new in sorted(edits, reverse=True):
        if end > previous:
            raise EditError("Suggested replacements overlap. Narrow the update instruction and try again.")
        previous = start
        offsets = []
        index = 0
        for run in runs:
            offsets.append(index)
            index += len(run.text)
        inserted = False
        for run, offset in zip(runs, offsets, strict=True):
            first = max(0, start - offset)
            last = min(len(run.text), end - offset)
            if first < last:
                run.text = run.text[:first] + (new if not inserted else "") + run.text[last:]
                inserted = True
    if edits:
        result.record(number, original, paragraph.text)


def _add_slide(deck, title: str, text: str, result: EditedDeck):
    # Explicitly position text so custom templates with no content layout still work.
    layout = min(deck.slide_layouts, key=lambda item: len(item.placeholders))
    slide = deck.slides.add_slide(layout)
    for shape in list(slide.placeholders):
        shape.element.getparent().remove(shape.element)
    width, height = deck.slide_width, deck.slide_height
    for top, high, value, size in ((0.065, 0.16, title, 24), (0.245, 0.65, text, 16)):
        frame = slide.shapes.add_textbox(int(width * .075), int(height * top), int(width * .85), int(height * high)).text_frame
        frame.word_wrap = True
        frame.text = value
        for paragraph in frame.paragraphs:
            paragraph.font.size = Pt(size)
    result.record(len(deck.slides), "", title + "\n" + text)


def _pages(text):
    # Chunk verbatim extracted text at line/break boundaries. Retain all characters.
    while text:
        window = text[:480]
        if len(text) > len(window):
            cut = max(window.rfind("\n"), window.rfind(" "))
            if cut > 200:
                window = window[:cut + 1]
        yield window
        text = text[len(window):]


def update_deck(path, *, client, model, instruction, language, attachment, attachment_excerpt=None):
    deck = open_deck(path)
    plan = generate_json(
        client, model=model, schema=UpdatePlan,
        instructions=(
            "Plan exact text replacements on existing slides and/or append new slides based on the user's instruction. "
            "Copy old strings exactly, as a single substring of a PowerPoint paragraph. "
            "Do not guess unsupported edits or values. Use a specific old substring for each intended replacement. "
            "Support replacing labels, dates, values and summaries, and appending slides with new or summarized content. "
            "Apply the requested language to new text; null means follow the deck unless the instruction specifies another. "
            "If the user requests a verbatim copy of the whole attachment, set copy_attachment true, without "
            "putting that text into add_slides. Otherwise set it false. "
            "Do not edit chart data, images, placeholders, or design. If the instruction cannot be represented, "
            "return empty operations with copy_attachment false."
        ),
        data={"instruction": instruction, "output_language": language, "slides": _context(deck),
              "attachment_excerpt": attachment_excerpt or (attachment[:24_000] if attachment else None),
              "attachment_truncated": bool(attachment and len(attachment) > 24_000)},
        max_output_tokens=5000,
    )
    by_slide = defaultdict(list)
    for operation in plan.replacements:
        if operation.slide > len(deck.slides):
            raise EditError("The requested slide is outside this PowerPoint.")
        by_slide[operation.slide].append(operation)

    result = EditedDeck(io.BytesIO())
    for number, operations in by_slide.items():
        slide = deck.slides[number - 1]
        found = set()
        for _, frame in text_frames(slide.shapes):
            for paragraph in frame.paragraphs:
                _replace(paragraph, operations, found, result, number)
        if found != {op.old for op in operations}:
            raise EditError(f"Some text on slide {number} could not be matched. Give a more specific instruction.")
    if plan.copy_attachment and not attachment:
        raise EditError("Attach a document or data file to copy into the slides.")
    copies = list(_pages(attachment)) if plan.copy_attachment else []
    if len(deck.slides) + len(plan.add_slides) + len(copies) > 250:
        raise EditError("The update would exceed 250 slides. Use a shorter attachment.")
    if attachment and len(attachment) > 24_000 and not plan.copy_attachment:
        raise EditError("The attachment is too long for a targeted update. Upload only the sections needed.")
    for title, text in chain(
        ((item.title, item.text) for item in plan.add_slides),
        ((f"Appendix {index}", page) for index, page in enumerate(copies, 1)),
    ):
        _add_slide(deck, title, text, result)
    return save_deck(deck, result, max_mb=65)
