from __future__ import annotations

import posixpath
import gc
import shutil
import zipfile
from pathlib import Path
from typing import Iterable

from lxml import etree as ET
from pptx import Presentation

from app.domain.models import NotesMode

_APPEND_SEPARATOR = "\n\n---\n\n"
_REL_NS_URI = "http://schemas.openxmlformats.org/package/2006/relationships"
_CT_NS_URI = "http://schemas.openxmlformats.org/package/2006/content-types"
_P_NS_URI = "http://schemas.openxmlformats.org/presentationml/2006/main"
_DOC_REL_NS_URI = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_A_NS_URI = "http://schemas.openxmlformats.org/drawingml/2006/main"
_XML_NS_URI = "http://www.w3.org/XML/1998/namespace"

_REL_NS = {"r": _REL_NS_URI}
_CT_NS = {"ct": _CT_NS_URI}
_P_NS = {"p": _P_NS_URI, "a": _A_NS_URI}


def _parse_xml(payload: bytes):
    # Keep namespace declarations used by markup-compatibility attributes.
    return ET.fromstring(payload, parser=ET.XMLParser(resolve_entities=False, no_network=True))


class PptxNotesWriter:
    """Surgically writes speaker notes while preserving non-notes OOXML parts.

    python-pptx is used only as a *template generator* when a slide does not yet
    have a notes part. The final PPTX is rebuilt from the original package and
    only notes-related parts/relationships are changed. This avoids a full
    python-pptx round-trip rewriting unrelated PowerPoint XML in complex decks.
    """

    def write(
        self,
        input_path: Path,
        notes_by_slide: dict[int, str],
        output_path: Path,
        *,
        mode: NotesMode,
    ) -> None:
        try:
            self._write(input_path, notes_by_slide, output_path, mode=mode)
        finally:
            # python-pptx packages contain cycles holding every embedded image.
            # Release them between stages/retries, before LibreOffice starts again.
            gc.collect()

    def _write(
        self,
        input_path: Path,
        notes_by_slide: dict[int, str],
        output_path: Path,
        *,
        mode: NotesMode,
    ) -> None:
        output_path.parent.mkdir(parents=True, exist_ok=True)

        if not notes_by_slide:
            shutil.copy2(input_path, output_path)
            return

        presentation = Presentation(input_path)
        desired: dict[int, str] = {}
        existing_note_slides: set[int] = set()
        new_note_slides: set[int] = set()

        for number, slide in enumerate(presentation.slides, start=1):
            generated = notes_by_slide.get(number)
            if generated is None:
                continue

            existing = ""
            if slide.has_notes_slide:
                existing_note_slides.add(number)
                frame = slide.notes_slide.notes_text_frame
                if frame is not None:
                    existing = frame.text.strip()

            if mode == NotesMode.missing_only and existing:
                # Defense in depth: the pipeline normally filters these out.
                continue

            if mode == NotesMode.append and existing:
                desired[number] = f"{existing}{_APPEND_SEPARATOR}{generated}"
            else:
                desired[number] = generated

            if not slide.has_notes_slide:
                new_note_slides.add(number)

        if not desired:
            shutil.copy2(input_path, output_path)
            return

        # Do not retain a second complete presentation while building scaffolding.
        presentation = slide = frame = None
        gc.collect()

        template_path: Path | None = None
        try:
            # Only missing notes slides require python-pptx to generate the
            # notesSlide/notesMaster scaffolding. Existing notes are patched
            # directly in the original notes XML below.
            if new_note_slides:
                template_path = output_path.with_suffix(".notes-template.pptx")
                template_path.unlink(missing_ok=True)
                shutil.copy2(input_path, template_path)
                template = Presentation(template_path)
                for number in sorted(new_note_slides):
                    # Touching notes_slide asks python-pptx to create the notesSlide/
                    # notesMaster scaffolding when it is absent. Some real-world decks
                    # contain a malformed/minimal notes master with no body placeholder;
                    # in that case notes_text_frame is None. Do not fail here. The OOXML
                    # writer below repairs/adds a body placeholder directly.
                    _ = template.slides[number - 1].notes_slide
                template.save(template_path)
                template = _ = None
                gc.collect()

            self._build_preserved_package(
                input_path=input_path,
                output_path=output_path,
                desired=desired,
                existing_note_slides=existing_note_slides,
                new_note_slides=new_note_slides,
                template_path=template_path,
            )
        finally:
            if template_path is not None:
                template_path.unlink(missing_ok=True)

    def _build_preserved_package(
        self,
        *,
        input_path: Path,
        output_path: Path,
        desired: dict[int, str],
        existing_note_slides: set[int],
        new_note_slides: set[int],
        template_path: Path | None,
    ) -> None:
        working = output_path.with_suffix(".working.pptx")
        working.unlink(missing_ok=True)

        with zipfile.ZipFile(input_path, "r") as original_zip:
            original_names = set(original_zip.namelist())
            original_slide_parts = self._ordered_slide_parts(original_zip)
            replacements: dict[str, bytes] = {}
            additions: dict[str, tuple[bytes, zipfile.ZipInfo | None]] = {}

            # Existing notes: patch only the body placeholder text in the
            # original notesSlide XML. All other notes-page content survives.
            for number in sorted(set(desired) & existing_note_slides):
                slide_part = original_slide_parts[number - 1]
                slide_rels = self._rels_name_for_part(slide_part)
                rel_bytes = original_zip.read(slide_rels)
                note_rel = self._find_relationship(rel_bytes, "notesSlide")
                if note_rel is None:
                    raise RuntimeError(
                        f"Slide {number} reports notes but has no notesSlide relationship."
                    )
                note_part = self._resolve_target(slide_part, note_rel[1])
                original_note_xml = original_zip.read(note_part)
                replacements[note_part] = self._replace_notes_body(
                    original_note_xml, desired[number]
                )

            if new_note_slides:
                if template_path is None:
                    raise RuntimeError("Missing notes template package for new notes slides.")

                with zipfile.ZipFile(template_path, "r") as template_zip:
                    template_names = set(template_zip.namelist())
                    template_slide_parts = self._ordered_slide_parts(template_zip)

                    # Add a notes master only if the original package did not
                    # have one. The original notes master is preserved when it exists.
                    original_pres_rels = original_zip.read("ppt/_rels/presentation.xml.rels")
                    original_notes_master = self._find_relationship(
                        original_pres_rels, "notesMaster"
                    )
                    template_pres_rels = template_zip.read("ppt/_rels/presentation.xml.rels")
                    template_notes_master = self._find_relationship(
                        template_pres_rels, "notesMaster"
                    )

                    template_parts_by_output: dict[str, str] = {}
                    notes_master = original_notes_master or template_notes_master
                    if notes_master is None:
                        raise RuntimeError("Generated package did not contain a notes master.")
                    notes_master_part = self._resolve_target("ppt/presentation.xml", notes_master[1])

                    if original_notes_master is None:
                        if template_notes_master is None:
                            raise RuntimeError("Generated package did not contain a notes master.")

                        replacements["ppt/_rels/presentation.xml.rels"] = (
                            self._merge_relationship_type(
                                original_pres_rels,
                                template_pres_rels,
                                relationship_suffix="notesMaster",
                            )
                        )

                        self._copy_part_from_template(
                            template_zip,
                            template_names,
                            notes_master_part,
                            original_names,
                            additions,
                        )
                        template_parts_by_output[notes_master_part] = notes_master_part

                        notes_master_rels = self._rels_name_for_part(notes_master_part)
                        if notes_master_rels in template_names:
                            self._copy_part_from_template(
                                template_zip,
                                template_names,
                                notes_master_rels,
                                original_names,
                                additions,
                            )

                            # Copy any new direct resources required by the new
                            # notes master (normally its dedicated theme).
                            for _rtype, target, target_mode in self._relationships(
                                template_zip.read(notes_master_rels)
                            ):
                                if target_mode == "External":
                                    continue
                                target_part = self._resolve_target(notes_master_part, target)
                                if target_part not in original_names:
                                    self._copy_part_from_template(
                                        template_zip,
                                        template_names,
                                        target_part,
                                        original_names,
                                        additions,
                                    )
                                    template_parts_by_output[target_part] = target_part

                    # For every slide that did not previously have notes, copy
                    # the generated notesSlide and merge only its relationship
                    # into the original slide rels.
                    note_index = 1
                    for number in sorted(new_note_slides):
                        slide_part = original_slide_parts[number - 1]
                        slide_rels = self._rels_name_for_part(slide_part)
                        template_slide_part = template_slide_parts[number - 1]
                        template_slide_rels = template_zip.read(self._rels_name_for_part(template_slide_part))
                        note_rel = self._find_relationship(template_slide_rels, "notesSlide")
                        if note_rel is None:
                            raise RuntimeError(
                                f"Generated package is missing notesSlide relationship for slide {number}."
                            )

                        template_note = self._resolve_target(template_slide_part, note_rel[1])
                        note_dir = posixpath.dirname(template_note)
                        while True:
                            note_part = posixpath.join(note_dir, f"notesSlide{note_index}.xml")
                            note_index += 1
                            note_rels = self._rels_name_for_part(note_part)
                            if note_part not in original_names and note_rels not in original_names:
                                break

                        slide_has_rels = slide_rels in original_names
                        slide_rel_xml = self._merge_relationship_type(
                            original_zip.read(slide_rels) if slide_has_rels else
                            ET.tostring(ET.Element(f"{{{_REL_NS_URI}}}Relationships")),
                            template_slide_rels,
                            relationship_suffix="notesSlide",
                            target_override=posixpath.relpath(note_part, posixpath.dirname(slide_part)),
                        )
                        if slide_has_rels:
                            replacements[slide_rels] = slide_rel_xml
                        else:
                            additions[slide_rels] = (slide_rel_xml, None)

                        repaired_note = self._replace_notes_body(template_zip.read(template_note), desired[number])
                        additions[note_part] = (repaired_note, None)
                        template_parts_by_output[note_part] = template_note

                        note_rel_root = _parse_xml(template_zip.read(self._rels_name_for_part(template_note)))
                        relationship_targets = {"slide": slide_part, "notesMaster": notes_master_part}
                        for item in note_rel_root.findall("r:Relationship", _REL_NS):
                            target = relationship_targets.get(item.get("Type", "").rsplit("/", 1)[-1])
                            if target is not None:
                                item.set("Target", posixpath.relpath(target, note_dir))
                        additions[note_rels] = (ET.tostring(note_rel_root, encoding="utf-8", xml_declaration=True), None)

                    # Merge only content-type declarations required by parts
                    # that are genuinely new in the final package.
                    if template_parts_by_output:
                        replacements["[Content_Types].xml"] = self._merge_content_types(
                            original_zip.read("[Content_Types].xml"),
                            template_zip.read("[Content_Types].xml"),
                            template_parts_by_output,
                        )

            # Write original parts first, replacing only the surgical set.
            with zipfile.ZipFile(working, "w") as output_zip:
                for info in original_zip.infolist():
                    if info.filename in replacements:
                        self._write_entry(output_zip, info, replacements[info.filename])
                    else:
                        with original_zip.open(info) as source, output_zip.open(self._clone_info(info), "w") as destination:
                            shutil.copyfileobj(source, destination, length=256 * 1024)

                for name, (data, info) in additions.items():
                    if name in original_names:
                        continue
                    if info is None:
                        output_zip.writestr(name, data, compress_type=zipfile.ZIP_DEFLATED)
                    else:
                        self._write_entry(output_zip, info, data)

        working.replace(output_path)

    @classmethod
    def _ordered_slide_parts(cls, package: zipfile.ZipFile) -> list[str]:
        presentation = "ppt/presentation.xml"
        root = _parse_xml(package.read(presentation))
        rels = _parse_xml(package.read(cls._rels_name_for_part(presentation)))
        parts = {
            item.attrib["Id"]: cls._resolve_target(presentation, item.attrib["Target"])
            for item in rels.findall("r:Relationship", _REL_NS)
            if item.attrib.get("Type", "").rsplit("/", 1)[-1] == "slide"
            and item.attrib.get("TargetMode") != "External"
        }
        return [parts[item.attrib[f"{{{_DOC_REL_NS_URI}}}id"]]
                for item in root.findall("p:sldIdLst/p:sldId", _P_NS)]

    @staticmethod
    def _rels_name_for_part(part_name: str) -> str:
        directory = posixpath.dirname(part_name)
        basename = posixpath.basename(part_name)
        return posixpath.join(directory, "_rels", f"{basename}.rels")

    @staticmethod
    def _resolve_target(source_part: str, target: str) -> str:
        if target.startswith("/"):
            return target.lstrip("/")
        return posixpath.normpath(posixpath.join(posixpath.dirname(source_part), target))

    @staticmethod
    def _relationships(payload: bytes) -> list[tuple[str, str, str | None]]:
        root = _parse_xml(payload)
        result: list[tuple[str, str, str | None]] = []
        for item in root.findall("r:Relationship", _REL_NS):
            result.append(
                (
                    item.attrib.get("Type", ""),
                    item.attrib.get("Target", ""),
                    item.attrib.get("TargetMode"),
                )
            )
        return result

    @classmethod
    def _find_relationship(cls, payload: bytes, suffix: str) -> tuple[str, str, str | None] | None:
        for rel_type, target, target_mode in cls._relationships(payload):
            if rel_type.rsplit("/", 1)[-1] == suffix:
                return rel_type, target, target_mode
        return None

    @classmethod
    def _merge_relationship_type(
        cls,
        original: bytes,
        template: bytes,
        *,
        relationship_suffix: str,
        target_override: str | None = None,
    ) -> bytes:
        original_root = _parse_xml(original)
        template_root = _parse_xml(template)

        template_rel = None
        for item in template_root.findall("r:Relationship", _REL_NS):
            if item.attrib.get("Type", "").rsplit("/", 1)[-1] == relationship_suffix:
                template_rel = item
                break
        if template_rel is None:
            raise RuntimeError(
                f"Template relationship '{relationship_suffix}' was not found."
            )

        # Remove only the same notes-specific relationship type if present.
        for item in list(original_root.findall("r:Relationship", _REL_NS)):
            if item.attrib.get("Type", "").rsplit("/", 1)[-1] == relationship_suffix:
                original_root.remove(item)

        used_ids = {
            item.attrib.get("Id", "")
            for item in original_root.findall("r:Relationship", _REL_NS)
        }
        preferred = template_rel.attrib.get("Id", "")
        rel_id = preferred if preferred and preferred not in used_ids else cls._next_rel_id(used_ids)

        attrib = dict(template_rel.attrib)
        attrib["Id"] = rel_id
        if target_override is not None:
            attrib["Target"] = target_override
        ET.SubElement(original_root, f"{{{_REL_NS_URI}}}Relationship", attrib)
        return ET.tostring(original_root, encoding="utf-8", xml_declaration=True)

    @staticmethod
    def _next_rel_id(used_ids: Iterable[str]) -> str:
        used = set(used_ids)
        number = 1
        while f"rId{number}" in used:
            number += 1
        return f"rId{number}"

    @staticmethod
    def _replace_notes_body(payload: bytes, text: str) -> bytes:
        root = _parse_xml(payload)
        body_tx = None

        for shape in root.findall(".//p:sp", _P_NS):
            placeholder = shape.find("./p:nvSpPr/p:nvPr/p:ph", _P_NS)
            if placeholder is None or placeholder.attrib.get("type") != "body":
                continue
            body_tx = shape.find("./p:txBody", _P_NS)
            if body_tx is not None:
                break

        if body_tx is None:
            # Some PowerPoint generators create a notes master/slide without the
            # standard body placeholder. PowerPoint itself can repair this, but
            # python-pptx exposes notes_text_frame=None. Add a minimal canonical
            # notes body shape directly so the job can complete.
            sp_tree = root.find("./p:cSld/p:spTree", _P_NS)
            if sp_tree is None:
                raise RuntimeError("Notes slide has no shape tree and cannot be repaired.")

            used_ids: set[int] = set()
            for item in sp_tree.findall(".//p:cNvPr", _P_NS):
                try:
                    used_ids.add(int(item.attrib.get("id", "0")))
                except ValueError:
                    continue
            shape_id = max(used_ids, default=1) + 1

            shape = ET.SubElement(sp_tree, f"{{{_P_NS_URI}}}sp")
            nv_sp_pr = ET.SubElement(shape, f"{{{_P_NS_URI}}}nvSpPr")
            ET.SubElement(
                nv_sp_pr,
                f"{{{_P_NS_URI}}}cNvPr",
                {"id": str(shape_id), "name": f"Notes Placeholder {shape_id}"},
            )
            c_nv_sp_pr = ET.SubElement(nv_sp_pr, f"{{{_P_NS_URI}}}cNvSpPr")
            ET.SubElement(c_nv_sp_pr, f"{{{_A_NS_URI}}}spLocks", {"noGrp": "1"})
            nv_pr = ET.SubElement(nv_sp_pr, f"{{{_P_NS_URI}}}nvPr")
            ET.SubElement(
                nv_pr,
                f"{{{_P_NS_URI}}}ph",
                {"type": "body", "idx": "3", "sz": "quarter"},
            )
            ET.SubElement(shape, f"{{{_P_NS_URI}}}spPr")
            body_tx = ET.SubElement(shape, f"{{{_P_NS_URI}}}txBody")
            ET.SubElement(body_tx, f"{{{_A_NS_URI}}}bodyPr")
            ET.SubElement(body_tx, f"{{{_A_NS_URI}}}lstStyle")

        for paragraph in list(body_tx.findall("a:p", _P_NS)):
            body_tx.remove(paragraph)

        lines = text.split("\n")
        if not lines:
            lines = [""]

        for line in lines:
            paragraph = ET.SubElement(body_tx, f"{{{_A_NS_URI}}}p")
            # python-pptx represents a DrawingML soft line break as U+000B.
            # Serializing it as literal XML makes otherwise valid decks unreadable,
            # especially in append mode. Preserve it with its actual OOXML element.
            for index, segment in enumerate(line.split("\v")):
                if index:
                    ET.SubElement(paragraph, f"{{{_A_NS_URI}}}br")
                if not segment:
                    continue
                segment = "".join(
                    c if (c in "\t\r" or 0x20 <= ord(c) <= 0xD7FF
                          or 0xE000 <= ord(c) <= 0xFFFD or 0x10000 <= ord(c) <= 0x10FFFF)
                    else "\uFFFD" for c in segment
                )
                run = ET.SubElement(paragraph, f"{{{_A_NS_URI}}}r")
                text_node = ET.SubElement(run, f"{{{_A_NS_URI}}}t")
                if segment[:1].isspace() or segment[-1:].isspace():
                    text_node.set(f"{{{_XML_NS_URI}}}space", "preserve")
                text_node.text = segment

        return ET.tostring(root, encoding="utf-8", xml_declaration=True)

    @staticmethod
    def _merge_content_types(
        original: bytes,
        template: bytes,
        template_parts_by_output: dict[str, str],
    ) -> bytes:
        original_root = _parse_xml(original)
        template_root = _parse_xml(template)

        existing_overrides = {
            item.attrib.get("PartName", "")
            for item in original_root.findall("ct:Override", _CT_NS)
        }
        template_overrides = {
            item.get("PartName"): item for item in template_root.findall("ct:Override", _CT_NS)
        }
        for output_part, template_part in template_parts_by_output.items():
            part_name = f"/{output_part}"
            item = template_overrides.get(f"/{template_part}")
            if item is None or part_name in existing_overrides:
                continue
            ET.SubElement(original_root, f"{{{_CT_NS_URI}}}Override", {**item.attrib, "PartName": part_name})

        return ET.tostring(original_root, encoding="utf-8", xml_declaration=True)

    @staticmethod
    def _copy_part_from_template(
        template_zip: zipfile.ZipFile,
        template_names: set[str],
        part_name: str,
        original_names: set[str],
        additions: dict[str, tuple[bytes, zipfile.ZipInfo | None]],
    ) -> None:
        if part_name in original_names or part_name in additions:
            return
        if part_name not in template_names:
            raise RuntimeError(f"Generated package is missing required part: {part_name}")
        additions[part_name] = (template_zip.read(part_name), template_zip.getinfo(part_name))

    @staticmethod
    def _clone_info(info: zipfile.ZipInfo) -> zipfile.ZipInfo:
        # Clone ZipInfo so writing does not mutate the source archive metadata.
        cloned = zipfile.ZipInfo(filename=info.filename, date_time=info.date_time)
        cloned.compress_type = info.compress_type
        cloned.comment = info.comment
        cloned.extra = info.extra
        cloned.create_system = info.create_system
        cloned.create_version = info.create_version
        cloned.extract_version = info.extract_version
        cloned.flag_bits = info.flag_bits
        cloned.volume = info.volume
        cloned.internal_attr = info.internal_attr
        cloned.external_attr = info.external_attr
        return cloned

    @classmethod
    def _write_entry(cls, output_zip: zipfile.ZipFile, info: zipfile.ZipInfo, data: bytes) -> None:
        output_zip.writestr(cls._clone_info(info), data)
