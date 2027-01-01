from pathlib import Path
import zipfile

from docx import Document
from PyPDF2 import PdfReader
import pytest

from actions import document_creator
from core.action_loader import discover_actions
from core import output_paths
from core.document_writer import DocumentGenerationError, generate_document


@pytest.fixture(autouse=True)
def isolate_document_output(tmp_path, monkeypatch):
    monkeypatch.setattr(output_paths, "EXTERNAL_WORKSPACE_ROOT", tmp_path)
    monkeypatch.setattr(output_paths, "JARVIS_SOURCE_ROOT", tmp_path / "source")


@pytest.mark.parametrize("output_format", ["docx", "pdf"])
def test_generated_documents_parse_cleanly(tmp_path, output_format):
    output = generate_document(
        tmp_path / f"sample.{output_format}",
        output_format,
        {
            "title": "Assignment Cover Page",
            "subtitle": "Full-Stack Web Development",
            "sections": [
                {
                    "heading": "Student",
                    "paragraphs": ["Submitted by: Jagrat Brahmbhatt"],
                    "bullets": ["MCA Semester II", "Student ID: 25FOMCA0023"],
                }
            ],
        },
    )

    assert output.is_file()
    assert output.stat().st_size > 0
    if output_format == "docx":
        with zipfile.ZipFile(output) as package:
            assert package.testzip() is None
            assert "[Content_Types].xml" in package.namelist()
            assert "word/document.xml" in package.namelist()
        parsed = Document(output)
        assert parsed.paragraphs[0].text == "Assignment Cover Page"
        assert any(p.text == "Submitted by: Jagrat Brahmbhatt" for p in parsed.paragraphs)
    else:
        assert output.read_bytes().startswith(b"%PDF-")
        parsed = PdfReader(str(output), strict=True)
        assert len(parsed.pages) == 1
        assert "Assignment Cover Page" in parsed.pages[0].extract_text()


def test_unsupported_document_structure_is_rejected_without_output(tmp_path):
    output = tmp_path / "unsupported.docx"

    with pytest.raises(DocumentGenerationError, match="unsupported document structure: tables"):
        generate_document(
            output,
            "docx",
            {"title": "Unsupported", "tables": [{"rows": [["x"]]}]},
        )

    assert not output.exists()


def test_output_extension_must_match_document_format(tmp_path):
    with pytest.raises(DocumentGenerationError, match="extension must match"):
        generate_document(tmp_path / "mismatch.pdf", "docx", {"title": "Mismatch"})


@pytest.mark.parametrize("output_format", ["docx", "pdf"])
def test_document_creator_dispatches_and_writes_valid_files_from_other_cwd(
    monkeypatch, tmp_path, output_format,
):
    monkeypatch.setattr(document_creator, "EXTERNAL_WORKSPACE_ROOT", tmp_path)
    outside_project = tmp_path / "outside-project"
    outside_project.mkdir()
    monkeypatch.chdir(outside_project)
    registry = discover_actions(
        Path(document_creator.__file__).resolve().parent,
        logger=lambda _message: None,
    )
    declarations = {
        declaration["name"]: declaration
        for declaration in registry.get_tool_declarations()
    }
    assert "create_document" in declarations
    section_properties = (
        declarations["create_document"]["parameters"]["properties"]["sections"]
        ["items"]["properties"]
    )
    assert {"heading", "paragraph", "paragraphs", "bullets"} <= set(section_properties)

    extension = "docx" if output_format == "docx" else "pdf"
    relative_output_path = Path("generated_documents") / f"Cover_Page.{extension}"
    output_path = tmp_path / relative_output_path
    result = registry.run("create_document", {
        "title": "Cover Page",
        "subtitle": "Full-Stack Web Development",
        "format": output_format,
        "output_path": str(relative_output_path),
        "sections": [{
            "heading": "Student details",
            "paragraph": "Submitted by: Jagrat Brahmbhatt",
            "bullets": ["MCA Semester II", "Student ID: 25FOMCA0023"],
        }],
    })

    assert str(output_path) in result
    assert output_path.is_file()
    if output_format == "docx":
        assert Document(output_path).paragraphs[0].text == "Cover Page"
    else:
        assert "Cover Page" in PdfReader(str(output_path), strict=True).pages[0].extract_text()


def test_document_creator_fails_clearly_for_unsupported_format():
    result = document_creator.create_document({"title": "Unsupported", "format": "rtf"})

    assert "format must be DOCX or PDF" in result
