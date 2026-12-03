"""Compare executed tier changes with each subsequent complete provider export."""

from __future__ import annotations

import csv
import json
from datetime import datetime, timezone
from pathlib import Path

from .engine import InputError, _rows
from .tier_optimization import list_tier_actions


FIELDS = ("checked_at", "import_id", "action_id", "application", "email", "expected_tier",
          "observed_tier", "status", "follow_up")


def verify_tier_import(actions_path: Path, billing_path: Path, ledger_path: Path) -> tuple[dict[str, str], ...]:
    """Record tier verification or drift against a validated staged provider snapshot."""
    metadata_path = billing_path.parent / "import.json"
    try:
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        import_id = str(metadata["import_id"])
        declared_count = int(metadata["license_assignment_count"])
        provider = str(metadata["provider"])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise InputError(f"{metadata_path}: complete provider snapshot metadata is required") from exc
    billing = _rows(billing_path, {"email", "application", "license_status"})
    provider_rows = [row for row in billing if row.get("provider", "").casefold() == provider.casefold()]
    if declared_count != len(provider_rows) or len(provider_rows) != len(billing):
        raise InputError(f"{billing_path}: tier drift check requires a complete, metadata-matching provider export")
    records = []
    for action in list_tier_actions(actions_path):
        if action.get("status") != "verified":
            continue
        if provider not in {action.get("provider"), action.get("provider", "").replace("_", "-")}:
            continue
        matches = [row for row in billing if row.get("email", "").casefold() == action.get("email", "").casefold()
                   and row.get("application", "").casefold() == action.get("application", "").casefold()
                   and row.get("license_status", "").casefold() == "active"]
        old_id = action.get("current_provider_tier_id", "").casefold()
        new_id = action.get("recommended_provider_tier_id", "").casefold()
        observed = [row.get("provider_license_id", "") or row.get("license_tier", "")
                    or row.get("sku_id", "") or row.get("sku", "") for row in matches]
        if len(matches) > 1:
            status, note = "ambiguous_assignments", "Multiple active assignments matched; review provider identity and contract data."
        elif not matches:
            status, note = "assignment_missing", "No active assignment matched the completed downgrade."
        elif observed[0].casefold() == new_id and new_id:
            status, note = "tier_verified", "The fresh import contains the expected lower-tier assignment."
        elif observed[0].casefold() == old_id and old_id:
            status, note = "downgrade_not_reflected", "The fresh import still reports the previous tier."
        else:
            status, note = "assignment_changed", "The fresh import reports a different tier; reconcile before closing the action."
        records.append({"checked_at": datetime.now(timezone.utc).isoformat(), "import_id": import_id,
                        "action_id": action["action_id"], "application": action.get("application", ""),
                        "email": action.get("email", ""), "expected_tier": action.get("recommended_tier", ""),
                        "observed_tier": observed[0] if len(observed) == 1 else ";".join(observed),
                        "status": status, "follow_up": note})
    if records:
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = ledger_path.with_name(ledger_path.name + ".lock")
        try:
            lock = lock_path.open("x", encoding="utf-8")
        except FileExistsError as exc:
            raise InputError(f"tier drift ledger is locked at {lock_path}") from exc
        try:
            exists = ledger_path.exists() and ledger_path.stat().st_size > 0
            with ledger_path.open("a", encoding="utf-8", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=FIELDS)
                if not exists:
                    writer.writeheader()
                writer.writerows(records)
        finally:
            lock.close()
            lock_path.unlink(missing_ok=True)
    return tuple(records)
