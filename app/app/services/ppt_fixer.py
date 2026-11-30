from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.services.deck_ai import generate_json
from app.services.ppt_editor import EditError, format_deck


class FormatEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    scope: Literal["all", "titles", "body"]
    slides: list[int] = Field(max_length=250)
    font: str | None = Field(default=None, min_length=1, max_length=64, pattern=r"^[\w .+-]+$")
    size: float | None = Field(default=None, ge=6, le=96)
    alignment: Literal["left", "center", "right", "justify"] | None = None

    @model_validator(mode="after")
    def validate_edit(self):
        if any(n < 1 for n in self.slides):
            raise ValueError("Slide numbering starts at one.")
        if self.font is None and self.size is None and self.alignment is None:
            raise ValueError("An edit needs a formatting change.")
        return self


class FormatPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    edits: list[FormatEdit] = Field(max_length=12)


def fix_deck(path, *, client, model: str, instruction: str, formatting: FormatEdit | None = None):
    if not instruction and formatting:
        return format_deck(path, FormatPlan(edits=[formatting]))
    plan = generate_json(
        client, model=model, schema=FormatPlan,
        instructions=(
            "Convert the user's requested PowerPoint formatting into edits. Supported changes are "
            "font family, font size in points, and paragraph alignment. An empty slides array means "
            "all slides. Titles scope means PowerPoint title placeholders, body means other text. "
            "Never guess a formatting preference or broaden an unsupported target such as a named "
            "shape or a specific phrase. If any requested edit cannot be represented, return edits: []."
        ),
        data={"instruction": instruction}, max_output_tokens=1800,
    )
    if formatting:
        plan.edits.append(formatting)
    if not plan.edits:
        raise EditError("Try asking for a font, text size, or alignment for titles, body text, or all text.")
    return format_deck(path, plan)
