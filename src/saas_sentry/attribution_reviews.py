"""Append-only review evidence for invoice-to-action attribution."""

from __future__ import annotations

import csv
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .engine import InputError


FIELDS = ("action_id", "period", "decision", "reviewed_by", "reviewed_at",
          "corrected_observed_annual_inr", "invoice_refs", "note")
DECISIONS = {"confirmed", "corrected", "rejected"}


def list_attribution_reviews(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            if not set(FIELDS).issubset(reader.fieldnames or []):
                raise InputError(f"{path}: attribution review ledger is missing required columns")
            rows = [{field: row.get(field, "") or "" for field in FIELDS} for row in reader]
    except OSError as exc:
        raise InputError(f"Cannot read attribution review ledger {path}: {exc}") from exc
    for line, row in enumerate(rows, start=2):
        if not row["action_id"] or not row["period"] or row["decision"] not in DECISIONS or not row["reviewed_by"]:
            raise InputError(f"{path}:{line}: action, period, decision, and reviewer are required")
        try:
            datetime.fromisoformat(row["reviewed_at"])
            if row["corrected_observed_annual_inr"]:
                amount = Decimal(row["corrected_observed_annual_inr"])
                if not amount.is_finite():
                    raise InvalidOperation
        except (ValueError, InvalidOperation) as exc:
            raise InputError(f"{path}:{line}: invalid review timestamp or corrected amount") from exc
    return rows


def record_attribution_review(
    path: Path, *, action_id: str, period: str, decision: str, reviewed_by: str,
    note: str = "", corrected_observed_annual_inr: str = "", invoice_refs: str = "",
) -> dict[str, str]:
    action_id, period, reviewed_by = action_id.strip(), period.strip(), reviewed_by.strip()
    if not action_id or not period or not reviewed_by or decision not in DECISIONS:
        raise InputError("action, period, reviewer, and a valid attribution decision are required")
    if len(note) > 2000 or len(invoice_refs) > 2000:
        raise InputError("attribution review note and invoice references must be at most 2000 characters")
    amount = corrected_observed_annual_inr.strip()
    if decision == "corrected":
        try:
            parsed = Decimal(amount)
            if not parsed.is_finite():
                raise InvalidOperation
        except InvalidOperation as exc:
            raise InputError("a corrected decision requires a finite annualized observed amount") from exc
    elif amount:
        raise InputError("only corrected decisions may set a corrected observed amount")
    event = {"action_id": action_id, "period": period, "decision": decision,
             "reviewed_by": reviewed_by, "reviewed_at": datetime.now(timezone.utc).isoformat(),
             "corrected_observed_annual_inr": amount, "invoice_refs": invoice_refs.strip(),
             "note": note.strip()}
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(path.name + ".lock")
    try:
        lock = lock_path.open("x", encoding="utf-8")
    except FileExistsError as exc:
        raise InputError(f"attribution review ledger is locked at {lock_path}") from exc
    try:
        list_attribution_reviews(path)
        exists = path.exists() and path.stat().st_size > 0
        with path.open("a", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=FIELDS)
            if not exists:
                writer.writeheader()
            writer.writerow(event)
    except OSError as exc:
        raise InputError(f"Cannot append attribution review {path}: {exc}") from exc
    finally:
        lock.close()
        lock_path.unlink(missing_ok=True)
    return event
