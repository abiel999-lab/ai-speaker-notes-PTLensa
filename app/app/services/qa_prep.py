from __future__ import annotations

from itertools import chain

from pydantic import BaseModel, ConfigDict, Field

from app.domain.models import Language, PresentationDeck
from app.services.deck_ai import generate_json


class Question(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    question: str = Field(min_length=1, max_length=400)
    answer: str = Field(min_length=1, max_length=1200)
    slides: list[int] = Field(max_length=6)


class Questions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[Question] = Field(min_length=1, max_length=8)


def slide_context(
    deck: PresentationDeck, notes: dict[int, str] | None = None, *, budget: int = 26_000,
) -> list[dict]:
    notes = notes or {}
    slides = [
        slide for slide in deck.slides
        if not slide.hidden and (slide.title or slide.texts or slide.tables or notes.get(slide.number))
    ]
    if not slides:
        return []
    count = min(120, len(slides))
    if len(slides) > count:
        # Evenly sample very long decks instead of skipping the last sections.
        slides = [slides[i * (len(slides) - 1) // (count - 1)] for i in range(count)]
    limit = min(2200, budget // count)
    context = []
    for slide in slides:
        fields = chain(
            [slide.title or ""], slide.texts,
            (" | ".join(row) for table in slide.tables for row in table),
            [notes.get(slide.number, "")[:500]],
        )
        text = ""
        seen = set()
        for field in fields:
            if field and field not in seen:
                seen.add(field)
                text += field[:limit - len(text)] + "\n"
            if len(text) >= limit:
                break
        if text.strip():
            context.append({"slide": slide.number, "text": text.strip()})
    return context


def prepare_questions(
    client, model: str, context: list[dict], language: Language | None, *,
    audience: str = "general", count: int = 6, focus: str = "", complete=generate_json,
) -> Questions:
    result = complete(
        client,
        model=model,
        instructions=(
            "Prepare the requested number of distinct questions for the specified audience, when supported by the deck. "
            "Give a concise suggested answer for each. Base answers solely on the provided slides. "
            "If an important detail is missing, state the gap so the presenter can prepare. "
            "Cite only slide numbers whose content supports the answer, or use an empty array. "
            "Write both the question and answer in the requested output language. "
            "If output_language is null, use the predominant language of the slide text. Use the optional focus only to prioritize relevant topics."
        ),
        data={"output_language": language, "slides": context, "audience": audience, "question_count": count, "focus": focus},
        schema=Questions,
        max_output_tokens=2700,
    )
    result.items = result.items[:count]
    known = {slide["slide"] for slide in context}
    for item in result.items:
        item.slides = sorted(known.intersection(item.slides))
    return result
