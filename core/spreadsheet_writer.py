"""Validated, atomic creation of standards-compliant XLSX workbooks."""

from __future__ import annotations

import csv
import json
import os
import tempfile
import zipfile
from pathlib import Path
from xml.etree import ElementTree

from core.security_guard import validate_not_private


class SpreadsheetGenerationError(ValueError):
    """Raised when an XLSX workbook cannot be safely rendered or validated."""


def _validate_xlsx(path: Path) -> None:
    required_parts = {
        "[Content_Types].xml",
        "xl/workbook.xml",
        "xl/worksheets/sheet1.xml",
    }
    try:
        with zipfile.ZipFile(path, "r") as package:
            missing = required_parts - set(package.namelist())
            if missing:
                raise SpreadsheetGenerationError(
                    "generated XLSX is missing OpenXML parts: "
                    f"{', '.join(sorted(missing))}."
                )
            damaged = package.testzip()
            if damaged:
                raise SpreadsheetGenerationError(
                    f"generated XLSX contains a damaged ZIP member: {damaged}."
                )
            for name in (
                "[Content_Types].xml",
                "xl/workbook.xml",
                "xl/worksheets/sheet1.xml",
            ):
                ElementTree.fromstring(package.read(name))

        from openpyxl import load_workbook

        workbook = load_workbook(path, read_only=True, data_only=False)
        try:
            if not workbook.sheetnames:
                raise SpreadsheetGenerationError(
                    "generated XLSX contains no readable worksheets."
                )
            workbook.worksheets[0].iter_rows(values_only=True).__next__()
        except StopIteration:
            pass
        finally:
            workbook.close()
    except SpreadsheetGenerationError:
        raise
    except Exception as exc:
        raise SpreadsheetGenerationError(
            f"generated XLSX failed validation ({type(exc).__name__}): {exc}"
        ) from exc


def validate_xlsx_file(path: str | Path) -> Path:
    """Verify that an existing path is a readable OOXML workbook."""
    workbook_path = Path(path).expanduser()
    if workbook_path.suffix.casefold() != ".xlsx":
        raise SpreadsheetGenerationError("workbook path must have a '.xlsx' extension.")
    if not workbook_path.is_file():
        raise SpreadsheetGenerationError(f"XLSX workbook does not exist: {workbook_path}")
    _validate_xlsx(workbook_path)
    return workbook_path


def _render_xlsx(path: Path, dataframe) -> None:
    try:
        import pandas as pd
    except ImportError as exc:
        raise SpreadsheetGenerationError(
            "XLSX generation requires pandas and openpyxl; install them with "
            "`python -m pip install pandas openpyxl`."
        ) from exc
    try:
        with pd.ExcelWriter(path, engine="openpyxl") as writer:
            dataframe.to_excel(writer, index=False)
    except ImportError as exc:
        raise SpreadsheetGenerationError(
            "XLSX generation requires openpyxl; install it with "
            "`python -m pip install openpyxl`."
        ) from exc


def _rows_from_content(content: str) -> list[list[object]]:
    if not isinstance(content, str):
        raise SpreadsheetGenerationError("XLSX content must be text, CSV, or JSON.")
    text = content.lstrip("\ufeff")
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        payload = None
    if isinstance(payload, dict):
        headers = payload.get("headers")
        rows = payload.get("rows")
        if isinstance(headers, list) and isinstance(rows, list):
            return [headers, *_normalize_rows(rows)]
        if isinstance(payload.get("data"), list):
            payload = payload["data"]
        else:
            return [["Field", "Value"], *[[key, value] for key, value in payload.items()]]
    if isinstance(payload, list):
        if not payload:
            return [["Value"]]
        if all(isinstance(row, dict) for row in payload):
            headers = list(dict.fromkeys(key for row in payload for key in row))
            return [headers, *[[row.get(key) for key in headers] for row in payload]]
        if all(isinstance(row, (list, tuple)) for row in payload):
            return _normalize_rows(payload)
        return [["Value"], *[[value] for value in payload]]

    lines = [line for line in text.splitlines() if line.strip()]
    if not lines:
        raise SpreadsheetGenerationError("XLSX content must not be empty.")
    sample = "\n".join(lines[:20])
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",\t;|")
    except csv.Error:
        dialect = None
    if dialect is not None:
        rows = list(csv.reader(lines, dialect))
        widths = {len(row) for row in rows if row}
        if len(widths) == 1 and next(iter(widths)) > 1:
            normalized = [[cell.strip() for cell in row] for row in rows if row]
            if dialect.delimiter == "|":
                normalized = [
                    [cell.strip().strip("|").strip() for cell in row]
                    for row in normalized
                ]
                normalized = [
                    row
                    for row in normalized
                    if not all(
                        cell and set(cell) <= {"-", ":"}
                        for cell in row
                    )
                ]
            return normalized
    return [["Content"], *[[line] for line in lines]]


def _normalize_rows(rows) -> list[list[object]]:
    normalized = []
    for index, row in enumerate(rows):
        if not isinstance(row, (list, tuple)):
            raise SpreadsheetGenerationError(
                f"XLSX row {index + 1} must be an array."
            )
        normalized.append(list(row))
    width = max((len(row) for row in normalized), default=0)
    return [row + [None] * (width - len(row)) for row in normalized]


def _render_content_xlsx(path: Path, content: str) -> None:
    try:
        from openpyxl import Workbook
    except ImportError as exc:
        raise SpreadsheetGenerationError(
            "XLSX generation requires openpyxl; install it with "
            "`python -m pip install openpyxl`."
        ) from exc
    workbook = Workbook()
    try:
        sheet = workbook.active
        sheet.title = "Sheet1"
        for row in _rows_from_content(content):
            sheet.append(row)
        workbook.save(path)
    finally:
        workbook.close()


def _atomic_xlsx_write(output: Path, render) -> Path:
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            prefix=f".{output.stem}.",
            suffix=".xlsx",
            dir=output.parent,
            delete=False,
        ) as temporary:
            temporary_path = Path(temporary.name)

        render(temporary_path)
        _validate_xlsx(temporary_path)
        os.replace(temporary_path, output)
        return output
    except SpreadsheetGenerationError:
        raise
    except Exception as exc:
        raise SpreadsheetGenerationError(
            f"XLSX generation failed ({type(exc).__name__}): {exc}"
        ) from exc
    finally:
        if temporary_path is not None:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                pass


def write_xlsx(dataframe, output_path: str | Path) -> Path:
    """Write, parse-validate, and atomically publish a DataFrame as an XLSX file."""
    target = Path(output_path).expanduser()
    if target.suffix.casefold() != ".xlsx":
        raise SpreadsheetGenerationError(
            "output path extension must be '.xlsx' for an XLSX workbook."
        )
    output = validate_not_private(target)
    return _atomic_xlsx_write(output, lambda path: _render_xlsx(path, dataframe))


def write_xlsx_content(content: str, output_path: str | Path) -> Path:
    """Create a validated workbook from JSON, delimited text, or plain text."""
    target = Path(output_path).expanduser()
    if target.suffix.casefold() != ".xlsx":
        raise SpreadsheetGenerationError(
            "output path extension must be '.xlsx' for an XLSX workbook."
        )
    output = validate_not_private(target)
    return _atomic_xlsx_write(
        output,
        lambda path: _render_content_xlsx(path, content),
    )


__all__ = [
    "SpreadsheetGenerationError",
    "validate_xlsx_file",
    "write_xlsx",
    "write_xlsx_content",
]
