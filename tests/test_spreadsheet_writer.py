import zipfile

import openpyxl
import pandas as pd
import pytest

from actions import code_helper, file_controller, file_processor
from core import spreadsheet_writer
from core.spreadsheet_writer import (
    SpreadsheetGenerationError,
    write_xlsx,
    write_xlsx_content,
)


def test_xlsx_writer_creates_valid_openpyxl_workbook(tmp_path):
    output = write_xlsx(
        pd.DataFrame(
            [
                {"name": "Ada", "score": 98},
                {"name": "Lin", "score": 95},
            ]
        ),
        tmp_path / "report.xlsx",
    )

    assert output.is_file()
    assert zipfile.is_zipfile(output)
    workbook = openpyxl.load_workbook(output, read_only=True, data_only=True)
    try:
        sheet = workbook.active
        assert list(sheet.values) == [
            ("name", "score"),
            ("Ada", 98),
            ("Lin", 95),
        ]
    finally:
        workbook.close()


def test_generic_file_write_creates_the_named_attendance_workbook(tmp_path):
    filename = "Daily_Attendance_Sheet_Dec_01.xlsx"

    result = file_controller.file_controller(
        {
            "action": "write",
            "path": str(tmp_path),
            "name": filename,
            "content": "Employee,Status\nAda,Present\nLin,Absent\n",
        }
    )

    assert result == f"Workbook written: {filename}"
    workbook = openpyxl.load_workbook(tmp_path / filename, read_only=True, data_only=True)
    try:
        assert list(workbook.active.values) == [
            ("Employee", "Status"),
            ("Ada", "Present"),
            ("Lin", "Absent"),
        ]
    finally:
        workbook.close()


def test_generic_file_create_creates_a_valid_workbook(tmp_path):
    result = file_controller.file_controller(
        {
            "action": "create_file",
            "path": str(tmp_path),
            "name": "new_attendance.xlsx",
            "content": '{"headers":["Employee","Status"],"rows":[["Ada","Present"]]}',
        }
    )

    assert result == "Workbook created: new_attendance.xlsx"
    workbook = openpyxl.load_workbook(
        tmp_path / "new_attendance.xlsx",
        read_only=True,
        data_only=True,
    )
    try:
        assert list(workbook.active.values) == [
            ("Employee", "Status"),
            ("Ada", "Present"),
        ]
    finally:
        workbook.close()


def test_code_helper_xlsx_output_uses_tabular_writer(monkeypatch, tmp_path):
    class FakeResponse:
        text = "Employee,Status\nAda,Present\nLin,Absent\n"

    class FakeModel:
        def generate_content(self, prompt):
            assert "only CSV rows or a JSON array" in prompt
            return FakeResponse()

    monkeypatch.setattr(code_helper, "_get_gemini", lambda: FakeModel())
    output = tmp_path / "Daily_Attendance_Sheet_Dec_01.xlsx"

    result = code_helper.code_helper(
        {
            "action": "write",
            "description": "Create a daily attendance sheet",
            "output_path": str(output),
        }
    )

    assert "Workbook created and validated" in result
    workbook = openpyxl.load_workbook(output, read_only=True, data_only=True)
    try:
        assert list(workbook.active.values) == [
            ("Employee", "Status"),
            ("Ada", "Present"),
            ("Lin", "Absent"),
        ]
    finally:
        workbook.close()


def test_text_file_cannot_be_renamed_or_copied_as_xlsx(tmp_path):
    source = tmp_path / "notes.txt"
    source.write_text("not a workbook", encoding="utf-8")

    rename_result = file_controller.rename_file(
        str(tmp_path), name="notes.txt", new_name="renamed.xlsx"
    )
    copy_result = file_controller.copy_file(
        str(tmp_path), name="notes.txt", destination=str(tmp_path / "copy.xlsx")
    )

    assert "extension" in rename_result
    assert "extension" in copy_result
    assert source.read_text(encoding="utf-8") == "not a workbook"
    assert not (tmp_path / "renamed.xlsx").exists()
    assert not (tmp_path / "copy.xlsx").exists()


def test_content_writer_converts_json_rows_and_rejects_empty_content(tmp_path):
    output = write_xlsx_content(
        '[{"name": "Ada", "score": 98}, {"name": "Lin", "score": 95}]',
        tmp_path / "json_rows.xlsx",
    )
    workbook = openpyxl.load_workbook(output, read_only=True, data_only=True)
    try:
        assert list(workbook.active.values) == [
            ("name", "score"),
            ("Ada", 98),
            ("Lin", 95),
        ]
    finally:
        workbook.close()

    with pytest.raises(SpreadsheetGenerationError, match="must not be empty"):
        write_xlsx_content("", tmp_path / "empty.xlsx")
    assert not (tmp_path / "empty.xlsx").exists()


def test_xlsx_generation_converts_csv_using_valid_openpyxl_output(tmp_path):
    source = tmp_path / "records.csv"
    source.write_text("name,score\nAda,98\nLin,95\n", encoding="utf-8")

    result = file_processor._process_data(
        source,
        "csv",
        "to_excel",
        {},
    )
    output = tmp_path / "records_converted.xlsx"

    assert "Converted to XLSX" in result
    assert output.is_file()
    workbook = openpyxl.load_workbook(output, read_only=True, data_only=True)
    try:
        assert list(workbook.active.values) == [
            ("name", "score"),
            ("Ada", 98),
            ("Lin", 95),
        ]
    finally:
        workbook.close()


def test_sorting_excel_writes_workbook_instead_of_csv_with_xlsx_suffix(tmp_path):
    source = tmp_path / "records.xlsx"
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.append(["name", "score"])
    sheet.append(["Lin", 95])
    sheet.append(["Ada", 98])
    workbook.save(source)

    result = file_processor._process_data(
        source,
        "excel",
        "sort",
        {"column": "score", "ascending": True},
    )
    output = tmp_path / "records_sorted.xlsx"

    assert "Sorted by 'score'" in result
    assert zipfile.is_zipfile(output)
    sorted_workbook = openpyxl.load_workbook(output, read_only=True, data_only=True)
    try:
        assert list(sorted_workbook.active.values) == [
            ("name", "score"),
            ("Lin", 95),
            ("Ada", 98),
        ]
    finally:
        sorted_workbook.close()


def test_invalid_workbook_is_not_published_and_temporary_file_is_removed(
    monkeypatch,
    tmp_path,
):
    output = tmp_path / "existing.xlsx"
    output.write_bytes(b"previous valid output")

    def write_invalid_workbook(path, _dataframe):
        path.write_text("not an OOXML workbook", encoding="utf-8")

    monkeypatch.setattr(spreadsheet_writer, "_render_xlsx", write_invalid_workbook)

    with pytest.raises(SpreadsheetGenerationError, match="failed validation"):
        write_xlsx(pd.DataFrame({"value": [1]}), output)

    assert output.read_bytes() == b"previous valid output"
    assert list(tmp_path.glob(".existing.*.xlsx")) == []


def test_writer_cleans_up_temporary_file_when_rendering_fails(monkeypatch, tmp_path):
    def fail_render(path, _dataframe):
        path.write_bytes(b"partial output")
        raise OSError("disk write failed")

    monkeypatch.setattr(spreadsheet_writer, "_render_xlsx", fail_render)

    with pytest.raises(SpreadsheetGenerationError, match="disk write failed"):
        write_xlsx(pd.DataFrame({"value": [1]}), tmp_path / "failure.xlsx")

    assert not (tmp_path / "failure.xlsx").exists()
    assert list(tmp_path.glob(".failure.*.xlsx")) == []


def test_writer_rejects_non_xlsx_extension(tmp_path):
    with pytest.raises(SpreadsheetGenerationError, match="extension"):
        write_xlsx(pd.DataFrame({"value": [1]}), tmp_path / "not-a-workbook.csv")
