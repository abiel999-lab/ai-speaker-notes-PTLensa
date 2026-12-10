import posixpath
import xml.etree.ElementTree as ET
import zipfile

from pptx import Presentation

from app.domain.models import NotesMode
from app.services.notes_writer import PptxNotesWriter


def test_notes_follow_display_order_and_link_back_to_original_parts(tmp_path):
    plain = tmp_path / "plain.pptx"
    source = tmp_path / "reordered.pptx"
    output = tmp_path / "output.pptx"
    deck = Presentation()
    for index in range(1, 4):
        slide = deck.slides.add_slide(deck.slide_layouts[5])
        slide.shapes.title.text = f"Slide {index}"
        if index != 1:
            slide.notes_slide.notes_text_frame.text = f"Original note {index}"
    deck.save(plain)

    with zipfile.ZipFile(plain) as original, zipfile.ZipFile(source, "w") as reordered:
        for entry in original.infolist():
            data = original.read(entry)
            if entry.filename == "ppt/presentation.xml":
                xml = ET.fromstring(data)
                order = xml.find("{*}sldIdLst")
                first = order[0]
                order.remove(first)
                order.insert(1, first)
                data = ET.tostring(xml)
            reordered.writestr(entry, data)

    PptxNotesWriter().write(
        source, {1: "Updated existing note", 2: "New note"}, output, mode=NotesMode.replace,
    )

    result = Presentation(output)
    assert [slide.shapes.title.text for slide in result.slides] == ["Slide 2", "Slide 1", "Slide 3"]
    assert [slide.notes_slide.notes_text_frame.text for slide in result.slides] == [
        "Updated existing note", "New note", "Original note 3",
    ]
    with zipfile.ZipFile(source) as original, zipfile.ZipFile(output) as updated:
        for name in ("ppt/presentation.xml", "ppt/slides/slide1.xml", "ppt/slides/slide2.xml",
                     "ppt/slides/slide3.xml", "ppt/slides/_rels/slide3.xml.rels"):
            assert updated.read(name) == original.read(name)

        rel = PptxNotesWriter._find_relationship(
            updated.read("ppt/slides/_rels/slide1.xml.rels"), "notesSlide",
        )
        note = posixpath.normpath(posixpath.join("ppt/slides", rel[1]))
        back = PptxNotesWriter._find_relationship(
            updated.read(PptxNotesWriter._rels_name_for_part(note)), "slide",
        )
        assert posixpath.normpath(posixpath.join(posixpath.dirname(note), back[1])) == "ppt/slides/slide1.xml"
