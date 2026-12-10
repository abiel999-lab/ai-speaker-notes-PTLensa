import shutil
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from lxml import etree
from pptx import Presentation

from app.api.routes import _prepare_speaker_deck
from app.core.config import Settings
from app.core.security import UploadValidationError
from app.domain.models import NotesMode
from app.services.integrity import IntegrityCheckError, PptxIntegrityValidator
from app.services.notes_writer import PptxNotesWriter
from app.services.ppt_normalizer import PowerPointNormalizer
from app.services.ppt_parser import PptxParser
from app.services.ppt_renderer import LibreOfficeSlideRenderer, _prepare_render_copy


@pytest.fixture
def source(tmp_path):
    path = tmp_path / "source.pptx"
    deck = Presentation()
    for name in ("First", "Second", "Third"):
        slide = deck.slides.add_slide(deck.slide_layouts[5])
        slide.shapes.title.text = name
    deck.slides[0].notes_slide.notes_text_frame.text = "Presenter's existing notes"
    deck.save(path)
    return path


def rewrite(source, destination, transform):
    with zipfile.ZipFile(source) as original, zipfile.ZipFile(destination, "w") as output:
        for name in original.namelist():
            entry = transform(name, original.read(name))
            if entry is not None:
                output.writestr(*entry)


@pytest.mark.parametrize("suffix,kind,truncated,missing_root", [
    (".ppsx", b"slideshow", False, False),
    (".potx", b"template", False, False),
    (".bin", b"slideshow", False, False),
    (".pptx", b"presentation", False, True),
    (".pptx", b"presentation", True, False),
    (".pptx", b"presentation", True, True),
])
def test_speaker_upload_repairs_import_and_exports_notes_without_converter(
    tmp_path, source, monkeypatch, suffix, kind, truncated, missing_root,
):
    uploaded = tmp_path / ("upload" + suffix)

    def transform(name, payload):
        if name == "_rels/.rels" and missing_root:
            return None
        if name == "[Content_Types].xml":
            payload = payload.replace(b"presentationml.presentation.main+xml", b"presentationml." + kind + b".main+xml")
        return name, payload

    rewrite(source, uploaded, transform)
    if truncated:
        data = uploaded.read_bytes()
        directory_start = int.from_bytes(data[-6:-2], "little")
        uploaded.write_bytes(data[:directory_start])

    def unexpected_conversion(*_):
        pytest.fail("This repair should preserve the slide XML without invoking LibreOffice.")

    monkeypatch.setattr(PowerPointNormalizer, "executable", unexpected_conversion)
    parser = PptxParser()
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(settings=Settings(), parser=parser)))
    prepared, result = (tmp_path / name for name in ("prepared.pptx", "result.pptx"))
    deck = _prepare_speaker_deck(request, uploaded, prepared)
    assert deck.slide_count == 3 and deck.existing_notes_count == 1
    notes = {2: "New note for second slide", 3: "New note for third slide"}
    PptxNotesWriter().write(prepared, notes, result, mode=NotesMode.missing_only)
    PptxIntegrityValidator(parser).validate(prepared, result, generated_notes=notes, mode=NotesMode.missing_only)
    with zipfile.ZipFile(source) as original, zipfile.ZipFile(result) as generated:
        assert generated.testzip() is None
        for name in ("ppt/presentation.xml", "ppt/slides/slide1.xml", "ppt/slides/slide2.xml", "ppt/slides/slide3.xml"):
            assert original.read(name) == generated.read(name)


def test_import_checks_archive_before_opening(tmp_path, source, monkeypatch):
    def unexpected_open(*_):
        pytest.fail("Archive bounds must be checked before opening the deck.")

    monkeypatch.setattr(PowerPointNormalizer, "_verify_openable", unexpected_open)
    output = tmp_path / "prepared.pptx"
    with pytest.raises(UploadValidationError, match="too many"):
        PowerPointNormalizer().prepare(source, output, max_entries=2, max_uncompressed_bytes=20_000_000)
    assert not output.exists()


def test_sparse_notes_part_numbers_preserve_types_and_markup_compatibility(tmp_path, source):
    unusual = tmp_path / "sparse.pptx"
    result = tmp_path / "result.pptx"
    mc = "http://schemas.openxmlformats.org/markup-compatibility/2006"

    def transform(name, payload):
        if name == "ppt/notesSlides/notesSlide1.xml":
            payload = payload.replace(b"<p:notes ", (
                f'<p:notes xmlns:mc="{mc}" xmlns:vendor="urn:test:vendor" mc:Ignorable="vendor" '
            ).encode())
        if name.endswith((".xml", ".rels")):
            payload = payload.replace(b"notesSlide1.xml", b"notesSlide9.xml")
        return name.replace("notesSlide1.xml", "notesSlide9.xml"), payload

    rewrite(source, unusual, transform)
    notes = {1: "First note", 2: "Second note", 3: "Third note"}
    PptxNotesWriter().write(unusual, notes, result, mode=NotesMode.replace)
    PptxIntegrityValidator(PptxParser()).validate(unusual, result, generated_notes=notes, mode=NotesMode.replace)
    with zipfile.ZipFile(result) as generated:
        contents = etree.fromstring(generated.read("[Content_Types].xml"))
        overrides = {entry.get("PartName"): entry.get("ContentType") for entry in contents.findall("{*}Override")}
        for name in generated.namelist():
            if name.startswith("ppt/notesSlides/notesSlide"):
                assert overrides["/" + name].endswith(".notesSlide+xml")
        existing = etree.fromstring(generated.read("ppt/notesSlides/notesSlide9.xml"))
        assert existing.get(f"{{{mc}}}Ignorable") == "vendor" and existing.nsmap["vendor"] == "urn:test:vendor"


def test_hidden_slide_with_unusual_part_name_is_visible_in_render_copy(tmp_path, source):
    unusual = tmp_path / "hidden.pptx"
    result = tmp_path / "render.pptx"

    def transform(name, payload):
        if name == "ppt/slides/slide2.xml":
            payload = payload.replace(b"<p:sld ", b'<p:sld show="false" ', 1)
        if name.endswith((".xml", ".rels")):
            payload = payload.replace(b"slide2.xml", b"inserted-slide.xml")
        return name.replace("slide2.xml", "inserted-slide.xml"), payload

    rewrite(source, unusual, transform)
    assert PptxParser().parse(unusual).slides[1].hidden
    assert _prepare_render_copy(unusual, result) == 3
    assert not PptxParser().parse(result).slides[1].hidden


def test_render_rejects_shifted_pdf_page_mapping(tmp_path, source, monkeypatch):
    fitz = pytest.importorskip("fitz")
    renderer = LibreOfficeSlideRenderer()
    monkeypatch.setattr(renderer, "executable", lambda: "fixture-libreoffice")

    def fake_conversion(command, **_):
        with fitz.open() as document:
            document.new_page()
            document.new_page()
            document.save(Path(command[command.index("--outdir") + 1]) / "render-source.pdf")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr("app.services.ppt_renderer.subprocess.run", fake_conversion)
    with pytest.raises(RuntimeError, match="page count"):
        renderer.render(source, tmp_path / "images", slide_numbers={2})


def test_readable_export_with_wrong_notes_is_rejected_in_compatibility_mode(tmp_path, source):
    result = tmp_path / "wrong.pptx"
    shutil.copyfile(source, result)
    with pytest.raises(IntegrityCheckError, match="slide 2"):
        PptxIntegrityValidator(PptxParser()).validate(source, result, generated_notes={2: "Missing note"},
                                                    mode=NotesMode.replace, strict_package=False)
