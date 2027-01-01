"""Invoice extraction, purchase-order audit, and approved ledger posting."""

from __future__ import annotations

import json
import os
import re
import tempfile
from contextlib import contextmanager
from datetime import date, datetime, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from io import BytesIO
from pathlib import Path
from typing import Any

_CENT = Decimal("0.01")
_FIELD_NAMES = {
    "vendor": ("vendor", "vendor_name", "supplier", "supplier_name"),
    "tax_id": ("tax_id", "tax_identifier", "vat_number"),
    "invoice_number": ("invoice_number", "invoice_id", "number"),
    "invoice_date": ("invoice_date", "date"),
    "line_items": ("line_items", "line_item", "items"),
    "subtotal": ("subtotal", "sub_total", "net_amount"),
    "tax_amount": ("tax_amount", "tax", "vat_amount"),
    "tax_rate": ("tax_rate", "vat_rate"),
    "total_amount": ("total_amount", "total", "amount_due"),
}
_LABEL_TO_FIELD = {
    alias.casefold().replace(" ", "_"): field
    for field, aliases in _FIELD_NAMES.items()
    for alias in aliases
}


def extract_invoice(inputs: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    """Extract and normalize an invoice supplied as data, text, or a file path."""
    del context
    invoice = inputs.get("invoice_data", inputs.get("invoice"))
    if isinstance(invoice, dict):
        source = invoice
    else:
        raw = inputs.get("text", inputs.get("content"))
        path_value = inputs.get("invoice_path", inputs.get("file_path"))
        if path_value is not None:
            path = Path(str(path_value)).expanduser()
            try:
                file_bytes = path.read_bytes()
            except OSError as exc:
                raise ValueError(f"Could not read invoice file {str(path)!r}: {exc}") from exc
            if path.suffix.casefold() == ".pdf":
                raw = _extract_pdf_text(file_bytes, path)
            else:
                try:
                    raw = file_bytes.decode("utf-8-sig")
                except UnicodeDecodeError as exc:
                    raise ValueError(
                        f"Invoice file {str(path)!r} is not valid UTF-8 text or JSON."
                    ) from exc
        if isinstance(raw, bytes):
            try:
                raw = raw.decode("utf-8-sig")
            except UnicodeDecodeError as exc:
                raise ValueError("Invoice content bytes must be valid UTF-8.") from exc
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError(
                "Provide invoice_data/invoice as an object, invoice_path/file_path, "
                "or non-empty text/content."
            )
        source = _parse_invoice_text(raw)
    if not isinstance(source, dict):
        raise TypeError("Invoice data must be a JSON object or labeled invoice text.")
    return _normalize_invoice(source)


def verify_invoice(inputs: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    """Check invoice arithmetic, tax, PO limits, and previously processed IDs."""
    invoice = inputs.get("invoice")
    purchase_order = inputs.get("purchase_order")
    if not isinstance(invoice, dict):
        raise TypeError(
            "verify_invoice requires 'invoice' to be the extracted invoice object."
        )
    if not isinstance(purchase_order, dict):
        raise TypeError("verify_invoice requires 'purchase_order' to be an object.")
    normalized_invoice = _normalize_invoice(invoice)
    discrepancies: list[str] = []

    prior_ids = inputs.get("prior_invoice_ids", [])
    if not isinstance(prior_ids, list) or any(not isinstance(item, str) for item in prior_ids):
        raise ValueError("'prior_invoice_ids' must be an array of invoice-number strings.")
    invoice_number = normalized_invoice["invoice_number"]
    if invoice_number.casefold() in {item.strip().casefold() for item in prior_ids}:
        discrepancies.append(
            f"Invoice number {invoice_number!r} already appears in prior_invoice_ids."
        )
    existing_numbers = _read_ledger_invoice_numbers(context)
    if invoice_number.casefold() in existing_numbers:
        discrepancies.append(
            f"Invoice number {invoice_number!r} already exists in the approved ledger."
        )

    _check_invoice_arithmetic(normalized_invoice, discrepancies)
    _check_purchase_order(normalized_invoice, purchase_order, discrepancies)

    status = "FLAGGED" if discrepancies else "PASS"
    po_number = str(purchase_order.get("po_number", purchase_order.get("purchase_order_number", "")))
    audit_summary = (
        f"{status}: invoice {invoice_number} from {normalized_invoice['vendor']} "
        f"against PO {po_number or '(unspecified)'}; "
        f"{len(discrepancies)} discrepancy(ies)."
    )
    return {
        "status": status,
        "discrepancies": discrepancies,
        "audit_summary": audit_summary,
        "invoice": normalized_invoice,
        "purchase_order_number": po_number,
    }


def post_ledger_entry(inputs: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    """Append a passing, HUD-approved audit record once per invoice number."""
    audit_record = inputs.get("audit_record")
    if not isinstance(audit_record, dict):
        raise TypeError("post_ledger_entry requires 'audit_record' to be an object.")
    if audit_record.get("status") != "PASS":
        raise ValueError(
            "Refusing ledger posting: audit_record.status must be 'PASS'; "
            f"received {audit_record.get('status')!r}."
        )
    invoice = audit_record.get("invoice")
    if not isinstance(invoice, dict) or not isinstance(invoice.get("invoice_number"), str):
        raise TypeError(
            "Refusing ledger posting: audit_record.invoice.invoice_number is required."
        )
    invoice_number = invoice["invoice_number"].strip()
    if not invoice_number:
        raise ValueError("Refusing ledger posting: invoice_number must not be empty.")

    runtime_root = context.get("runtime_root")
    root = Path(runtime_root).resolve() if runtime_root else Path(__file__).resolve().parents[1]
    ledger_path = root / "data" / "approved_ledger.json"
    ledger_path.parent.mkdir(parents=True, exist_ok=True)

    with _ledger_lock(ledger_path):
        entries = _read_ledger(ledger_path)
        existing = next(
            (
                entry
                for entry in entries
                if str(entry.get("invoice_number", "")).casefold()
                == invoice_number.casefold()
            ),
            None,
        )
        if existing is not None:
            return {
                "status": "already_posted",
                "invoice_number": invoice_number,
                "ledger_entry": existing,
            }

        entry = {
            "invoice_number": invoice_number,
            "approved_at": datetime.now(timezone.utc).isoformat(),
            "audit_record": audit_record,
        }
        entries.append(entry)
        _write_ledger(ledger_path, entries)
    return {
        "status": "posted",
        "invoice_number": invoice_number,
        "ledger_entry": entry,
    }


def _extract_pdf_text(file_bytes: bytes, path: Path) -> str:
    try:
        from pypdf import PdfReader
    except ImportError:
        try:
            import pdfplumber
        except ImportError as exc:
            raise RuntimeError(
                "PDF invoice parsing requires optional dependency 'pypdf' or "
                "'pdfplumber'; install one in the Agentic_Workflows environment."
            ) from exc
        try:
            with pdfplumber.open(BytesIO(file_bytes)) as pdf:
                return "\n".join(page.extract_text() or "" for page in pdf.pages)
        except Exception as exc:
            raise ValueError(f"Could not extract text from PDF {str(path)!r}: {exc}") from exc
    try:
        return "\n".join(page.extract_text() or "" for page in PdfReader(BytesIO(file_bytes)).pages)
    except Exception as exc:
        raise ValueError(f"Could not extract text from PDF {str(path)!r}: {exc}") from exc


def _parse_invoice_text(raw: str) -> dict[str, Any]:
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        payload = None
    if isinstance(payload, dict):
        return payload
    if payload is not None:
        raise ValueError("Structured invoice JSON must be an object.")

    parsed: dict[str, Any] = {}
    line_items: list[dict[str, Any]] = []
    for line_number, line in enumerate(raw.splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        label, separator, value = stripped.partition(":")
        if not separator:
            label, separator, value = stripped.partition("=")
        if separator:
            normalized_label = label.casefold().strip().replace(" ", "_")
            field = _LABEL_TO_FIELD.get(normalized_label)
            if field == "line_items":
                try:
                    decoded = json.loads(value)
                except json.JSONDecodeError:
                    decoded = None
                if isinstance(decoded, list):
                    line_items.extend(decoded)
                elif value.strip():
                    line_items.append(_parse_text_line_item(value, line_number))
            elif field:
                parsed[field] = value.strip()
            continue
        if stripped.casefold().startswith(("item ", "line item ")):
            _, _, item_text = stripped.partition(" ")
            if item_text.casefold().startswith("item "):
                item_text = item_text[5:]
            line_items.append(_parse_text_line_item(item_text, line_number))
    if line_items:
        parsed["line_items"] = line_items
    if not parsed:
        raise ValueError(
            "Invoice text must be JSON or contain labeled fields such as "
            "'vendor: Example Co' and 'invoice_number: INV-001'."
        )
    return parsed


def _parse_text_line_item(value: str, line_number: int) -> dict[str, Any]:
    parts = [part.strip() for part in re.split(r"\s*\|\s*|\s*,\s*", value)]
    if len(parts) < 3:
        raise ValueError(
            f"Invoice text line {line_number} has an invalid line item; expected "
            "'description | quantity | unit_price [| line_total]'."
        )
    item = {
        "description": parts[0],
        "quantity": parts[1],
        "unit_price": parts[2],
    }
    if len(parts) > 3:
        item["line_total"] = parts[3]
    return item


def _normalize_invoice(source: dict[str, Any]) -> dict[str, Any]:
    values = {
        field: _first_value(source, aliases)
        for field, aliases in _FIELD_NAMES.items()
    }
    vendor = _required_text(values["vendor"], "vendor")
    invoice_number = _required_text(values["invoice_number"], "invoice_number")
    invoice_date = _normalize_date(values["invoice_date"])
    raw_items = values["line_items"]
    if not isinstance(raw_items, list) or not raw_items:
        raise ValueError("Invoice field 'line_items' must be a non-empty array.")

    line_items = []
    for index, raw_item in enumerate(raw_items):
        if not isinstance(raw_item, dict):
            raise TypeError(f"Invoice line_items[{index}] must be an object.")
        description = str(raw_item.get("description", raw_item.get("name", ""))).strip()
        sku = str(raw_item.get("sku", raw_item.get("item_code", ""))).strip()
        if not description and not sku:
            raise ValueError(
                f"Invoice line_items[{index}] requires a non-empty description or sku."
            )
        quantity = _decimal(raw_item.get("quantity"), f"line_items[{index}].quantity")
        unit_price = _money(raw_item.get("unit_price"), f"line_items[{index}].unit_price")
        calculated = _round_money(quantity * unit_price)
        raw_total = raw_item.get("line_total", raw_item.get("amount"))
        line_total = calculated if raw_total is None else _money(
            raw_total, f"line_items[{index}].line_total"
        )
        item = {
            "description": description or sku,
            "quantity": _json_number(quantity),
            "unit_price": _json_number(unit_price),
            "line_total": _json_number(line_total),
        }
        if sku:
            item["sku"] = sku
        line_items.append(item)

    calculated_subtotal = _round_money(
        sum((_decimal(item["line_total"], "line_total") for item in line_items), Decimal(0))
    )
    subtotal = (
        calculated_subtotal
        if values["subtotal"] is None
        else _money(values["subtotal"], "subtotal")
    )
    tax_amount = (
        Decimal("0.00")
        if values["tax_amount"] is None
        else _money(values["tax_amount"], "tax_amount")
    )
    total = (
        _round_money(subtotal + tax_amount)
        if values["total_amount"] is None
        else _money(values["total_amount"], "total_amount")
    )
    tax_rate = None if values["tax_rate"] is None else _rate(values["tax_rate"], "tax_rate")
    tax_id = values["tax_id"]
    return {
        "vendor": vendor,
        "tax_id": None if tax_id is None else str(tax_id).strip(),
        "invoice_number": invoice_number,
        "invoice_date": invoice_date,
        "line_items": line_items,
        "subtotal": _json_number(subtotal),
        "tax_amount": _json_number(tax_amount),
        "tax_rate": None if tax_rate is None else _json_number(tax_rate),
        "total_amount": _json_number(total),
    }


def _check_invoice_arithmetic(
    invoice: dict[str, Any],
    discrepancies: list[str],
) -> None:
    calculated_subtotal = _round_money(
        sum(
            (_decimal(item["quantity"], "quantity") * _decimal(item["unit_price"], "unit_price")
             for item in invoice["line_items"]),
            Decimal(0),
        )
    )
    subtotal = _decimal(invoice["subtotal"], "subtotal")
    if calculated_subtotal != subtotal:
        discrepancies.append(
            f"Invoice subtotal is {subtotal:.2f}, but line-item extensions sum to "
            f"{calculated_subtotal:.2f}."
        )
    for index, item in enumerate(invoice["line_items"], start=1):
        expected_line_total = _round_money(
            _decimal(item["quantity"], "quantity")
            * _decimal(item["unit_price"], "unit_price")
        )
        actual_line_total = _decimal(item["line_total"], "line_total")
        if expected_line_total != actual_line_total:
            discrepancies.append(
                f"Invoice line item {index} ({item['description']!r}) extends to "
                f"{actual_line_total:.2f}; quantity × unit_price is "
                f"{expected_line_total:.2f}."
            )
    tax_amount = _decimal(invoice["tax_amount"], "tax_amount")
    total = _decimal(invoice["total_amount"], "total_amount")
    expected_total = _round_money(subtotal + tax_amount)
    if total != expected_total:
        discrepancies.append(
            f"Invoice total is {total:.2f}, but subtotal plus tax is {expected_total:.2f}."
        )


def _check_purchase_order(
    invoice: dict[str, Any],
    purchase_order: dict[str, Any],
    discrepancies: list[str],
) -> None:
    po_number = str(purchase_order.get("po_number", purchase_order.get("purchase_order_number", "")))
    po_vendor = purchase_order.get("vendor", purchase_order.get("vendor_name"))
    if po_vendor and str(po_vendor).strip().casefold() != invoice["vendor"].casefold():
        discrepancies.append(
            f"Invoice vendor {invoice['vendor']!r} does not match PO "
            f"{po_number or '(unspecified)'} vendor {str(po_vendor).strip()!r}."
        )
    po_tax_id = purchase_order.get("tax_id")
    if (
        po_tax_id
        and invoice["tax_id"]
        and str(po_tax_id).strip().casefold() != invoice["tax_id"].casefold()
    ):
        discrepancies.append(
            f"Invoice tax_id {invoice['tax_id']!r} does not match PO "
            f"{po_number or '(unspecified)'} tax_id {str(po_tax_id).strip()!r}."
        )

    raw_po_items = purchase_order.get("line_items", purchase_order.get("items"))
    if not isinstance(raw_po_items, list) or not raw_po_items:
        raise ValueError("purchase_order.line_items must be a non-empty array.")
    po_items: dict[str, dict[str, Any]] = {}
    for index, item in enumerate(raw_po_items):
        if not isinstance(item, dict):
            raise TypeError(f"purchase_order.line_items[{index}] must be an object.")
        key = _item_key(item)
        if not key:
            raise ValueError(
                f"purchase_order.line_items[{index}] requires a description or sku."
            )
        po_items[key] = item

    totals: dict[str, Decimal] = {}
    for item in invoice["line_items"]:
        key = _item_key(item)
        po_item = po_items.get(key)
        if po_item is None:
            discrepancies.append(
                f"Invoice line item {item['description']!r} is not present on "
                f"PO {po_number or '(unspecified)'}."
            )
            continue
        ordered_quantity = _decimal(
            po_item.get("quantity"), f"purchase_order.line_items[{key}].quantity"
        )
        allowed_unit_price = _money(
            po_item.get("unit_price"), f"purchase_order.line_items[{key}].unit_price"
        )
        invoiced_quantity = _decimal(item["quantity"], "invoice quantity")
        invoiced_price = _money(item["unit_price"], "invoice unit_price")
        totals[key] = totals.get(key, Decimal(0)) + invoiced_quantity
        if invoiced_price > allowed_unit_price:
            discrepancies.append(
                f"Invoice unit price {invoiced_price:.2f} for {item['description']!r} "
                f"exceeds PO limit {allowed_unit_price:.2f}."
            )
        if totals[key] > ordered_quantity:
            discrepancies.append(
                f"Invoice quantity {totals[key]:g} for {item['description']!r} "
                f"exceeds PO quantity limit {ordered_quantity:g}."
            )

    po_rate_raw = purchase_order.get("tax_rate")
    invoice_rate = invoice["tax_rate"]
    if po_rate_raw is None and invoice_rate is None:
        discrepancies.append(
            f"PO {po_number or '(unspecified)'} has no tax_rate and the invoice "
            "does not state one; tax-rate consistency cannot be verified."
        )
        return
    po_rate = None if po_rate_raw is None else _rate(po_rate_raw, "purchase_order.tax_rate")
    if po_rate is not None and invoice_rate is not None:
        invoice_rate_decimal = _decimal(invoice_rate, "invoice.tax_rate")
        if invoice_rate_decimal != po_rate:
            discrepancies.append(
                f"Invoice tax rate {_format_rate(invoice_rate_decimal)}% does not match "
                f"PO tax rate {_format_rate(po_rate)}%."
            )
    effective_rate = po_rate if po_rate is not None else _decimal(invoice_rate, "invoice.tax_rate")
    subtotal = _decimal(invoice["subtotal"], "subtotal")
    expected_tax = _round_money(subtotal * effective_rate)
    actual_tax = _decimal(invoice["tax_amount"], "tax_amount")
    if actual_tax != expected_tax:
        discrepancies.append(
            f"Invoice tax is {actual_tax:.2f}; subtotal {subtotal:.2f} at "
            f"{_format_rate(effective_rate)}% requires {expected_tax:.2f}."
        )


def _item_key(item: dict[str, Any]) -> str:
    sku = item.get("sku", item.get("item_code"))
    value = sku if sku else item.get("description", item.get("name", ""))
    return str(value).strip().casefold()


def _first_value(source: dict[str, Any], aliases: tuple[str, ...]) -> Any:
    for alias in aliases:
        if alias in source:
            return source[alias]
    return None


def _required_text(value: Any, field: str) -> str:
    if not isinstance(value, (str, int)) or not str(value).strip():
        raise ValueError(f"Invoice field {field!r} is required and must be non-empty text.")
    return str(value).strip()


def _normalize_date(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Invoice field 'invoice_date' is required.")
    text = value.strip()
    try:
        return date.fromisoformat(text[:10]).isoformat()
    except ValueError:
        for pattern in ("%m/%d/%Y", "%d/%m/%Y", "%Y/%m/%d"):
            try:
                return datetime.strptime(text, pattern).date().isoformat()
            except ValueError:
                continue
    raise ValueError(
        f"Invoice field 'invoice_date' has value {text!r}; expected ISO date "
        "YYYY-MM-DD or a common slash-separated date."
    )


def _decimal(value: Any, field: str) -> Decimal:
    try:
        result = Decimal(str(value).replace(",", "").replace("$", "").strip())
    except (InvalidOperation, AttributeError) as exc:
        raise ValueError(f"Invoice field {field!r} has invalid numeric value {value!r}.") from exc
    if not result.is_finite():
        raise ValueError(f"Invoice field {field!r} must be a finite number.")
    return result


def _money(value: Any, field: str) -> Decimal:
    return _round_money(_decimal(value, field))


def _rate(value: Any, field: str) -> Decimal:
    text = str(value).strip()
    is_percent = text.endswith("%")
    result = _decimal(text[:-1] if is_percent else text, field)
    if is_percent or result > 1:
        result /= Decimal(100)
    if result < 0:
        raise ValueError(f"{field} must be a non-negative tax rate.")
    return result


def _format_rate(value: Decimal) -> str:
    return format((value * Decimal(100)).normalize(), "f")


def _round_money(value: Decimal) -> Decimal:
    return value.quantize(_CENT, rounding=ROUND_HALF_UP)


def _json_number(value: Decimal) -> int | float:
    normalized = value.normalize()
    if normalized == normalized.to_integral_value():
        return int(normalized)
    return float(value)


def _ledger_path(context: dict[str, Any]) -> Path:
    runtime_root = context.get("runtime_root")
    root = Path(runtime_root).resolve() if runtime_root else Path(__file__).resolve().parents[1]
    return root / "data" / "approved_ledger.json"


def _read_ledger_invoice_numbers(context: dict[str, Any]) -> set[str]:
    path = _ledger_path(context)
    if not path.exists():
        return set()
    entries = _read_ledger(path)
    return {
        str(entry.get("invoice_number", "")).casefold()
        for entry in entries
        if isinstance(entry, dict)
    }


def _read_ledger(path: Path) -> list[dict[str, Any]]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Could not read approved ledger {str(path)!r}: {exc}") from exc
    if not isinstance(payload, list) or any(not isinstance(item, dict) for item in payload):
        raise ValueError(
            f"Approved ledger {str(path)!r} must contain a JSON array of records."
        )
    return payload


def _write_ledger(path: Path, entries: list[dict[str, Any]]) -> None:
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=".approved-ledger-",
        suffix=".tmp",
        dir=path.parent,
        text=True,
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(entries, handle, indent=2, ensure_ascii=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_name, path)
    finally:
        if os.path.exists(temporary_name):
            os.unlink(temporary_name)


@contextmanager
def _ledger_lock(path: Path):
    lock_path = path.with_suffix(path.suffix + ".lock")
    with lock_path.open("a+b") as handle:
        if os.name == "nt":
            import msvcrt

            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
