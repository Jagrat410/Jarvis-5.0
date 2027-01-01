"""Validated creation of simple, standards-compliant DOCX and PDF documents."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import zipfile
from xml.etree import ElementTree

from core.output_paths import resolve_safe_output_path


class DocumentGenerationError(ValueError):
    """Raised when a document request cannot be safely rendered."""


_TOP_LEVEL_FIELDS = {"title", "subtitle", "sections"}
_SECTION_FIELDS = {"heading", "paragraph", "paragraphs", "bullets"}


def _validate_content(
    title: object,
    subtitle: object,
    sections: object,
) -> tuple[str, str | None, list[dict[str, object]]]:
    if not isinstance(title, str) or not title.strip():
        raise DocumentGenerationError("title must be a non-empty string.")
    if subtitle is not None and not isinstance(subtitle, str):
        raise DocumentGenerationError("subtitle must be a string when provided.")
    if not isinstance(sections, list):
        raise DocumentGenerationError("sections must be a list.")

    normalized_sections = []
    for index, section in enumerate(sections):
        if not isinstance(section, dict):
            raise DocumentGenerationError(f"section {index + 1} must be an object.")
        unsupported = set(section) - _SECTION_FIELDS
        if unsupported:
            names = ", ".join(sorted(unsupported))
            raise DocumentGenerationError(
                f"section {index + 1} uses unsupported structure: {names}."
            )
        normalized: dict[str, object] = {}
        for field in ("heading",):
            value = section.get(field)
            if value is not None and not isinstance(value, str):
                raise DocumentGenerationError(
                    f"section {index + 1} {field} must be a string."
                )
            if value and value.strip():
                normalized[field] = value.strip()
        paragraph = section.get("paragraph")
        if paragraph is not None and (
            not isinstance(paragraph, str) or not paragraph.strip()
        ):
            raise DocumentGenerationError(
                f"section {index + 1} paragraph must be a non-empty string."
            )
        for field in ("paragraphs", "bullets"):
            values = section.get(field, [])
            if not isinstance(values, list) or any(
                not isinstance(item, str) or not item.strip() for item in values
            ):
                raise DocumentGenerationError(
                    f"section {index + 1} {field} must be a list of non-empty strings."
                )
            normalized[field] = [item.strip() for item in values]
        if paragraph:
            normalized["paragraphs"].insert(0, paragraph.strip())
        normalized_sections.append(normalized)
    return title.strip(), subtitle.strip() if subtitle and subtitle.strip() else None, normalized_sections


def _validate_request(specification: object) -> tuple[str, str | None, list[dict[str, object]]]:
    if not isinstance(specification, dict):
        raise DocumentGenerationError("document specification must be an object.")
    unsupported = set(specification) - _TOP_LEVEL_FIELDS
    if unsupported:
        names = ", ".join(sorted(unsupported))
        raise DocumentGenerationError(f"unsupported document structure: {names}.")
    return _validate_content(
        specification.get("title"),
        specification.get("subtitle"),
        specification.get("sections", []),
    )


def _validate_docx(path: Path) -> None:
    required_parts = {"[Content_Types].xml", "word/document.xml"}
    try:
        with zipfile.ZipFile(path, "r") as package:
            missing = required_parts - set(package.namelist())
            if missing:
                raise DocumentGenerationError(
                    f"generated DOCX is missing OpenXML parts: {', '.join(sorted(missing))}."
                )
            damaged = package.testzip()
            if damaged:
                raise DocumentGenerationError(
                    f"generated DOCX contains a damaged ZIP member: {damaged}."
                )
            for name in ("[Content_Types].xml", "word/document.xml"):
                ElementTree.fromstring(package.read(name))
        from docx import Document

        Document(path)
    except DocumentGenerationError:
        raise
    except Exception as exc:
        raise DocumentGenerationError(
            f"generated DOCX failed validation ({type(exc).__name__}): {exc}"
        ) from exc


def _validate_pdf(path: Path) -> None:
    try:
        with path.open("rb") as pdf_file:
            header = pdf_file.read(5)
        if header != b"%PDF-":
            raise DocumentGenerationError("generated PDF has no valid PDF header.")
        from PyPDF2 import PdfReader

        reader = PdfReader(str(path), strict=True)
        if reader.is_encrypted or not reader.pages:
            raise DocumentGenerationError("generated PDF has no readable pages.")
    except DocumentGenerationError:
        raise
    except Exception as exc:
        raise DocumentGenerationError(
            f"generated PDF failed validation ({type(exc).__name__}): {exc}"
        ) from exc


def _render_docx(
    path: Path,
    title: str,
    subtitle: str | None,
    sections: list[dict[str, object]],
) -> None:
    try:
        from docx import Document
    except ImportError as exc:
        raise DocumentGenerationError(
            "DOCX generation requires python-docx; install it with "
            "`python -m pip install python-docx`."
        ) from exc

    document = Document()
    document.add_heading(title, level=0)
    if subtitle:
        document.add_paragraph(subtitle, style="Subtitle")
    for section in sections:
        heading = section.get("heading")
        if heading:
            document.add_heading(str(heading), level=1)
        for paragraph in section["paragraphs"]:
            document.add_paragraph(paragraph)
        for bullet in section["bullets"]:
            document.add_paragraph(bullet, style="List Bullet")
    document.save(path)


def _render_pdf(
    path: Path,
    title: str,
    subtitle: str | None,
    sections: list[dict[str, object]],
) -> None:
    try:
        from reportlab.lib import colors
        from reportlab.lib.enums import TA_CENTER
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
        from reportlab.lib.units import mm
        from reportlab.platypus import (
            ListFlowable,
            ListItem,
            Paragraph,
            SimpleDocTemplate,
            Spacer,
        )
        from xml.sax.saxutils import escape
    except ImportError as exc:
        raise DocumentGenerationError(
            "PDF generation requires ReportLab; install it with "
            "`python -m pip install reportlab`."
        ) from exc

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "JarvisDocumentTitle",
        parent=styles["Title"],
        alignment=TA_CENTER,
        spaceAfter=12 * mm,
    )
    subtitle_style = ParagraphStyle(
        "JarvisDocumentSubtitle",
        parent=styles["Normal"],
        alignment=TA_CENTER,
        textColor=colors.darkslategray,
        spaceAfter=12 * mm,
    )
    story = [Paragraph(escape(title), title_style)]
    if subtitle:
        story.append(Paragraph(escape(subtitle), subtitle_style))
    for section in sections:
        heading = section.get("heading")
        if heading:
            story.extend([
                Spacer(1, 4 * mm),
                Paragraph(escape(str(heading)), styles["Heading2"]),
            ])
        for paragraph in section["paragraphs"]:
            story.append(Paragraph(escape(paragraph).replace("\n", "<br/>"), styles["BodyText"]))
        bullets = section["bullets"]
        if bullets:
            story.append(ListFlowable(
                [ListItem(Paragraph(escape(bullet), styles["BodyText"])) for bullet in bullets],
                bulletType="bullet",
                leftIndent=16,
            ))
    document = SimpleDocTemplate(
        str(path),
        pagesize=A4,
        title=title,
        author="JARVIS",
        leftMargin=25 * mm,
        rightMargin=25 * mm,
        topMargin=22 * mm,
        bottomMargin=22 * mm,
    )
    document.build(story)


def generate_document(
    output_path: str | Path,
    output_format: str,
    specification: object,
) -> Path:
    """Create and parse-validate a DOCX or PDF before publishing it atomically."""
    title, subtitle, sections = _validate_request(specification)
    normalized_format = output_format.casefold() if isinstance(output_format, str) else ""
    if normalized_format not in {"docx", "pdf"}:
        raise DocumentGenerationError("format must be either 'docx' or 'pdf'.")

    target = Path(output_path).expanduser()
    if not target.suffix:
        target = target.with_suffix(f".{normalized_format}")
    elif target.suffix.casefold() != f".{normalized_format}":
        raise DocumentGenerationError(
            f"output path extension must match the requested {normalized_format.upper()} format."
        )
    output = resolve_safe_output_path(target)
    output.parent.mkdir(parents=True, exist_ok=True)

    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            prefix=f".{output.stem}.",
            suffix=output.suffix,
            dir=output.parent,
            delete=False,
        ) as temporary:
            temporary_path = Path(temporary.name)

        if normalized_format == "docx":
            _render_docx(temporary_path, title, subtitle, sections)
            _validate_docx(temporary_path)
        else:
            _render_pdf(temporary_path, title, subtitle, sections)
            _validate_pdf(temporary_path)
        os.replace(temporary_path, output)
        return output
    except DocumentGenerationError:
        raise
    except Exception as exc:
        raise DocumentGenerationError(
            f"{normalized_format.upper()} generation failed "
            f"({type(exc).__name__}): {exc}"
        ) from exc
    finally:
        if temporary_path is not None:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                pass


__all__ = ["DocumentGenerationError", "generate_document"]
