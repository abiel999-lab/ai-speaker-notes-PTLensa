from __future__ import annotations

import io
import base64
import logging
import re
from collections import defaultdict
from itertools import chain

from PIL import Image
from pydantic import BaseModel, ConfigDict, Field, create_model, field_validator, model_validator
from typing import Literal

from app.services.deck_ai import generate_json
from app.services.ppt_editor import EditError, EditedDeck, open_deck, save_deck, text_frames
from app.services.update_slide_style import add_styled_slide, background_color

logger = logging.getLogger(__name__)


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
    text: str = Field(default="", max_length=490)
    template_slide: int | None = Field(default=None, ge=1, le=250)
    table: list[list[str]] | None = Field(default=None, min_length=2, max_length=7)
    image_prompt: str | None = Field(default=None, max_length=480)

    @model_validator(mode="after")
    def validate_content(self):
        if not self.text and not self.table:
            raise ValueError("A slide needs text or a table.")
        if self.table:
            width = len(self.table[0])
            if not 2 <= width <= 5 or any(len(row) != width for row in self.table):
                raise ValueError("Use a rectangular table with 2–5 columns.")
            if any(len(cell) > 64 or any(ord(char) < 32 for char in cell) for row in self.table for cell in row):
                raise ValueError("Use short, single-line cells.")
        return self


class AppendPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    add_slides: list[AddedSlide] = Field(max_length=12)
    copy_attachment: bool


class UpdatePlan(AppendPlan):
    replacements: list[Replacement] = Field(max_length=75)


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


def _image(client, *, model, prompt, title, palette):
    try:
        color = f"Use a color palette compatible with the source slide background #{palette}. " if palette else ""
        response = client.with_options(timeout=75, max_retries=0).images.generate(
            model=model, n=1, size="1024x1024", quality="medium",
            output_format="jpeg", output_compression=78,
            prompt=f"Create an editorial illustration for a presentation about {title}. "
                   f"Art direction: {prompt}. Compose for a square side panel. "
                   + color + "Keep text, numbers, and labels out of the artwork.",
        )
        encoded = response.data[0].b64_json
        if not encoded or len(encoded) > 4 * 1024 * 1024:
            return None
        data = base64.b64decode(encoded, validate=True)
        with Image.open(io.BytesIO(data)) as image:
            if image.format != "JPEG" or max(image.size) > 2048:
                return None
            image.verify()
        return data
    except Exception as exc:
        logger.warning("deck_update_image_unavailable type=%s status=%s",
                       type(exc).__name__, getattr(exc, "status_code", None))
        return None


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


def update_deck(path, *, client, model, instruction, language, attachment, attachment_excerpt=None,
                append_only=False, image_model=None, max_new_slides=None, exact_new_slides=None, progress=lambda *_: None,
                charge=lambda _: None, complete=generate_json):
    deck = open_deck(path)
    originals = list(deck.slides)
    progress("Planning new slides from your instructions and references…")
    task = (
        ("Append the requested exact number of slides. " if exact_new_slides is not None else "Append only the minimum new slides requested. ") +
        "If the request describes corrected information, "
        "present it in the new slides. Existing slides must remain unchanged. "
        if append_only else
        "Plan exact text replacements on existing slides and/or append new slides. Copy old strings exactly, "
        "as a single substring of a PowerPoint paragraph. Use a specific old substring for each replacement. "
    )
    response_schema = AppendPlan if append_only else UpdatePlan
    if exact_new_slides is not None:
        response_schema = create_model(
            "FixedAppendPlan", __base__=AppendPlan,
            add_slides=(list[AddedSlide], Field(min_length=exact_new_slides, max_length=exact_new_slides)),
            copy_attachment=(Literal[False], ...),
        )
    count_instruction = (
        f"Add exactly {exact_new_slides} new slides. Condense or omit secondary material to fit. "
        "Use distinct topics and use only supported source material. Set copy_attachment to false. "
        if exact_new_slides is not None else
        f"Add at most {max_new_slides} new slides in total, including any appendix. " if max_new_slides is not None else ""
    )
    plan = complete(
        client, model=model, schema=response_schema,
        instructions=(
            task +
            count_instruction +
            "Use only facts supported by the brief, slides, and references. "
            "Apply the requested language to new text; null means follow the deck unless the instruction specifies another. "
            "Choose template_slide as the original slide whose design best fits the content; prefer a body slide, "
            "not a title slide. Use an editable table only for structured data. If there is a table, keep any text brief. "
            "If visuals are enabled, use image_prompt for at most two slides where a new image helps. Describe the "
            "subject and suitable style. Do not request images with figures or text; put that information in editable content. " +
            ("For a fixed slide count, summarize the relevant material into the requested slides."
             if exact_new_slides is not None else
             "If the user requests a verbatim copy of the whole attachment and it exists, set copy_attachment true. "
             "Otherwise set it false. If the instruction cannot be represented, return empty operations.")
        ),
        data={"instruction": instruction, "output_language": language, "slides": _context(deck),
              "visuals_enabled": bool(image_model),
              "attachment_excerpt": attachment_excerpt or (attachment[:24_000] if attachment else None),
              "attachment_truncated": bool(attachment and len(attachment) > 24_000)},
        max_output_tokens=max(5000, (exact_new_slides or 0) * 400),
    )
    by_slide = defaultdict(list)
    for operation in getattr(plan, "replacements", []):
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
    if attachment and len(attachment) > 24_000 and not plan.copy_attachment and not append_only:
        raise EditError("The attachment is too long for a targeted update. Upload only the sections needed.")
    added = len(plan.add_slides) + len(copies)
    if append_only:
        if exact_new_slides is not None and added != exact_new_slides:
            raise EditError(f"The planner could not prepare exactly {exact_new_slides} new slides.")
        if not added:
            raise EditError("No new slides were planned. Describe the slides you want to add.")
        if max_new_slides is not None and added > max_new_slides:
            raise EditError(f"The update needs {added} new slides. Increase the slide limit or shorten the request.")
        charge(added)
    fallback = next((slide for slide in reversed(originals) if slide.element.get("show") != "0"), originals[-1])
    images = 0
    for index, item in enumerate(chain(
        plan.add_slides, (AddedSlide(title=f"Appendix {i}", text=page) for i, page in enumerate(copies, 1))
    ), 1):
        progress(f"Building new slide {index} of {added}…", index - 1, added + 1)
        source = originals[item.template_slide - 1] if item.template_slide and item.template_slide <= len(originals) else fallback
        image = None
        if image_model and item.image_prompt and images < 2:
            images += 1
            progress(f"Generating an image for new slide {index}…", index - 1, added + 1)
            image = _image(client, model=image_model, prompt=item.image_prompt, title=item.title,
                           palette=background_color(deck, source))
            if image is None:
                result.warnings.append(f"Image generation was unavailable for new slide {index}. Its editable content was added.")
        add_styled_slide(deck, source=source, title=item.title, text=item.text, table=item.table, image=image)
        result.record(len(deck.slides), "", item.title + "\n" + item.text)
    if append_only:
        progress("Saving the updated PowerPoint…", added, added + 1)
    return save_deck(deck, result, max_mb=65)
