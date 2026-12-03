from __future__ import annotations

import os
import shutil
import struct
import subprocess
import tempfile
import zipfile
import zlib
from pathlib import Path

from pptx import Presentation
from pptx.util import Pt


def write_recovery_report(source: Path, output: Path) -> bool:
    """Make a diagnostic copy only when the source contains recognizable PPTX parts."""
    if source.suffix.lower() != ".pptx":
        return False
    try:
        with zipfile.ZipFile(source) as archive:
            parts = set(archive.namelist())
    except zipfile.BadZipFile:
        with source.open("rb") as incoming:
            raw = incoming.read(30 * 1024**2 + 1)
        if len(raw) > 30 * 1024**2 or b"PK\x03\x04" not in raw:
            return False
        recognized = ("[Content_Types].xml", "_rels/.rels", "ppt/presentation.xml", "ppt/slides/slide")
        parts = {name for name in recognized if name.encode() in raw}
    if "ppt/presentation.xml" not in parts or not any(name.startswith("ppt/slides/slide") for name in parts):
        return False

    report = Presentation()
    slide = report.slides.add_slide(report.slide_layouts[1])
    slide.shapes.title.text = "PowerPoint recovery report"
    frame = slide.placeholders[1].text_frame
    lines = [
        "PowerPoint presentation and slide records were detected in the source.",
        "Fixer could not build a readable presentation from those records.",
        "This inspection copy contains no recovered slides.",
        "To restore the original content, use a backup, version history, or a fresh export.",
    ]
    for index, line in enumerate(lines):
        paragraph = frame.paragraphs[0] if index == 0 else frame.add_paragraph()
        paragraph.text = line
        paragraph.font.size = Pt(20)
        paragraph.space_after = Pt(10)
    report.save(output)
    return True


SUPPORTED_POWERPOINT_EXTENSIONS = {
    ".ppt",
    ".pptx",
    ".pptm",
    ".pps",
    ".ppsx",
    ".ppsm",
    ".pot",
    ".potx",
    ".potm",
}


class PowerPointNormalizationError(RuntimeError):
    pass


class PowerPointNormalizer:
    """Normalize accepted PowerPoint-family uploads into an internal .pptx copy.

    The uploaded original is never executed. Legacy/binary and macro-enabled variants
    are converted with LibreOffice into a working OOXML copy. Active content is not
    needed for speaker-note generation and is not executed by the application.
    """

    def __init__(self, *, libreoffice_bin: str = "auto", timeout_seconds: int = 120) -> None:
        self.libreoffice_bin = libreoffice_bin
        self.timeout_seconds = timeout_seconds

    def executable(self) -> str | None:
        configured = (self.libreoffice_bin or "auto").strip()
        if configured and configured.lower() != "auto":
            return configured if Path(configured).exists() or shutil.which(configured) else None
        return shutil.which("libreoffice") or shutil.which("soffice")

    def normalize(self, source: Path, output: Path, *, reexport: bool = False) -> None:
        suffix = self._detect_powerpoint_suffix(source)

        output.parent.mkdir(parents=True, exist_ok=True)
        output.unlink(missing_ok=True)

        if suffix == ".pptx" and not reexport:
            shutil.copy2(source, output)
            try:
                self._verify_openable(output)
                return
            except PowerPointNormalizationError:
                # A nominal .pptx can still contain repairable package damage.
                # Retry through LibreOffice to obtain a clean working copy.
                output.unlink(missing_ok=True)

        executable = self.executable()
        if not executable:
            raise PowerPointNormalizationError(
                "This PowerPoint variant requires LibreOffice conversion, but LibreOffice is unavailable."
            )

        with tempfile.TemporaryDirectory(prefix="notepreso-normalize-") as temp_root:
            temp_dir = Path(temp_root)
            out_dir = temp_dir / "out"
            profile_dir = temp_dir / "profile"
            home_dir = temp_dir / "home"
            out_dir.mkdir()
            profile_dir.mkdir()
            home_dir.mkdir()

            # Give LibreOffice the minimum environment it needs. This prevents the
            # converter from inheriting application API keys/secrets from the web worker.
            env = {
                "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
                "HOME": str(home_dir),
                "TMPDIR": str(temp_dir),
                "LANG": os.environ.get("LANG", "C.UTF-8"),
                "LC_ALL": os.environ.get("LC_ALL", os.environ.get("LANG", "C.UTF-8")),
                "SAL_USE_VCLPLUGIN": "svp",
            }
            conversion_source = source
            if source.suffix.lower() != suffix:
                conversion_source = temp_dir / f"upload{suffix}"
                shutil.copy2(source, conversion_source)

            cmd = [
                executable,
                "--headless",
                "--nologo",
                "--nodefault",
                "--nolockcheck",
                "--norestore",
                "--nofirststartwizard",
                f"-env:UserInstallation={profile_dir.resolve().as_uri()}",
                "--convert-to",
                "pptx:Impress MS PowerPoint 2007 XML",
                "--outdir",
                str(out_dir),
                str(conversion_source.resolve()),
            ]
            try:
                completed = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=self.timeout_seconds,
                    check=False,
                    env=env,
                )
            except subprocess.TimeoutExpired as exc:
                raise PowerPointNormalizationError(
                    "PowerPoint conversion timed out before a working copy could be created."
                ) from exc

            candidates = sorted(out_dir.glob("*.pptx"))
            if completed.returncode != 0 or not candidates:
                details = (completed.stderr or completed.stdout or "").strip()
                if len(details) > 500:
                    details = details[-500:]
                raise PowerPointNormalizationError(
                    "PowerPoint conversion could not create a readable working copy."
                    + (f" Converter message: {details}" if details else "")
                )

            shutil.copy2(candidates[0], output)

        self._verify_openable(output)

    def recover(self, source: Path, output: Path, *, validate_package=None) -> None:
        if source.suffix.lower() == ".pptx" and not zipfile.is_zipfile(source):
            with tempfile.TemporaryDirectory(prefix="notepreso-rebuild-") as directory:
                rebuilt = Path(directory) / "rebuilt.pptx"
                try:
                    self._rebuild_zip_directory(source, rebuilt)
                    if validate_package:
                        validate_package(rebuilt)
                    self._verify_openable(rebuilt)
                except (ValueError, OSError, RuntimeError, zlib.error) as exc:
                    raise PowerPointNormalizationError(
                        "The PPTX archive is damaged and its readable parts do not form a presentation. "
                        "Try an earlier version or export a fresh copy."
                    ) from exc
                shutil.copyfile(rebuilt, output)
                return
        if source.suffix.lower() == ".pptx" and zipfile.is_zipfile(source):
            try:
                with zipfile.ZipFile(source) as original:
                    if "_rels/.rels" not in original.namelist():
                        # Restore the package entry point without rewriting any slide parts.
                        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as repaired:
                            for member in original.infolist():
                                with original.open(member) as incoming, repaired.open(member, "w") as outgoing:
                                    shutil.copyfileobj(incoming, outgoing, length=256 * 1024)
                            repaired.writestr("_rels/.rels", (
                                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                                '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/'
                                'relationships/officeDocument" Target="ppt/presentation.xml"/></Relationships>'
                            ))
                        self._verify_openable(output)
                        return
            except (OSError, RuntimeError, zipfile.BadZipFile):
                output.unlink(missing_ok=True)
        self.normalize(source, output, reexport=True)

    @staticmethod
    def _rebuild_zip_directory(source: Path, output: Path) -> None:
        # Recover contiguous ZIP entries with complete local headers and verified checksums.
        # Stream no filenames onto disk. Rebuild the ZIP as a single bounded package.
        total = 0
        names = set()
        with source.open("rb") as incoming, zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as repaired:
            while incoming.read(4) == b"PK\x03\x04":
                header = incoming.read(26)
                if len(header) != 26:
                    raise ValueError("Incomplete local ZIP header")
                _, flags, method, _, _, crc, size, length, name_size, extra = struct.unpack("<5H3I2H", header)
                if flags & ~0x806 or method not in (0, 8) or size > 30 * 1024**2:
                    raise ValueError("Unsupported ZIP entry")
                total += length
                if total > 150 * 1024**2 or len(names) >= 5000:
                    raise ValueError("ZIP recovery limit exceeded")
                name = incoming.read(name_size).decode("utf-8" if flags & 0x800 else "cp437")
                if not name or name in names or "\\" in name or name.startswith("/") or ".." in name.split("/") or "\x00" in name:
                    raise ValueError("Invalid ZIP member")
                names.add(name)
                incoming.seek(extra, os.SEEK_CUR)
                payload = incoming.read(size)
                if len(payload) != size:
                    raise ValueError("Incomplete ZIP member")
                if method == 8:
                    decoder = zlib.decompressobj(-15)
                    payload = decoder.decompress(payload, length + 1)
                    if not decoder.eof or decoder.unused_data:
                        raise ValueError("Invalid compressed ZIP member")
                if len(payload) != length or zlib.crc32(payload) != crc:
                    raise ValueError("Invalid ZIP member checksum")
                repaired.writestr(name, payload)
        if not {"[Content_Types].xml", "_rels/.rels", "ppt/presentation.xml"} <= names:
            raise ValueError("Missing required PowerPoint parts")

    @staticmethod
    def _detect_powerpoint_suffix(source: Path) -> str:
        suffix = source.suffix.lower()
        if suffix in SUPPORTED_POWERPOINT_EXTENSIONS:
            return suffix

        # Filename extensions are only hints. Accept a recognizable PowerPoint
        # package even when a user/browser renamed it strangely.
        try:
            if zipfile.is_zipfile(source):
                with zipfile.ZipFile(source) as archive:
                    names = set(archive.namelist())
                if "ppt/presentation.xml" in names and "[Content_Types].xml" in names:
                    return ".pptx"
        except (OSError, zipfile.BadZipFile):
            pass

        try:
            header = source.read_bytes()[:8]
        except OSError as exc:
            raise PowerPointNormalizationError("The uploaded file could not be read.") from exc
        if header == bytes.fromhex("D0CF11E0A1B11AE1"):
            return ".ppt"

        raise PowerPointNormalizationError(
            "The upload is not a recognizable PowerPoint presentation. "
            "PowerPoint-family files are accepted even when their filename extension is unusual."
        )

    @staticmethod
    def _verify_openable(path: Path) -> None:
        try:
            presentation = Presentation(path)
            # Force slide collection traversal so package-level failures surface now.
            _ = len(presentation.slides)
        except Exception as exc:
            raise PowerPointNormalizationError(
                "The presentation could not be normalized into a readable PowerPoint working copy."
            ) from exc
