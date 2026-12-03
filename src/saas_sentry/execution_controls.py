"""Application change windows and batch guardrails for provider operations."""

from __future__ import annotations

import csv
from datetime import datetime, time, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .actions import ActionError, list_actions
from .engine import InputError
from .execution import ExecutionPlan


FIELDS = ("application", "max_batch_size", "window_start", "window_end", "timezone",
          "require_executor_separation")


def _policies(path: Path | None) -> dict[str, dict[str, str]]:
    if path is None:
        return {"*": {"application": "*", "max_batch_size": "1", "window_start": "",
                       "window_end": "", "timezone": "UTC", "require_executor_separation": "false"}}
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            if not set(FIELDS).issubset(reader.fieldnames or []):
                raise InputError(f"{path}: execution policy is missing required columns")
            rows = list(reader)
    except OSError as exc:
        raise InputError(f"Cannot read execution policy {path}: {exc}") from exc
    result = {}
    for line, row in enumerate(rows, start=2):
        app = (row.get("application") or "").strip().casefold()
        if not app or app in result:
            raise InputError(f"{path}:{line}: application policy key must be unique and non-empty")
        try:
            batch = int(row.get("max_batch_size", ""))
            ZoneInfo(row.get("timezone", "UTC") or "UTC")
            start = time.fromisoformat(row["window_start"]) if row.get("window_start") else None
            end = time.fromisoformat(row["window_end"]) if row.get("window_end") else None
        except (ValueError, TypeError, ZoneInfoNotFoundError) as exc:
            raise InputError(f"{path}:{line}: invalid batch limit, time window, or IANA timezone") from exc
        if batch < 1 or bool(start) != bool(end):
            raise InputError(f"{path}:{line}: batch limit must be positive and both window times must be set together")
        separate = (row.get("require_executor_separation") or "false").strip().casefold()
        if separate not in {"true", "false"}:
            raise InputError(f"{path}:{line}: require_executor_separation must be true or false")
        result[app] = {field: (row.get(field) or "").strip() for field in FIELDS}
    return result


def validate_execution_batch(
    plans: list[ExecutionPlan], action_ledger: Path, *, actor: str,
    policy_path: Path | None = None, now: datetime | None = None,
) -> None:
    if not plans:
        raise ActionError("at least one approved action is required")
    policies = _policies(policy_path)
    state = {action.action_id: action for action in list_actions(action_ledger)}
    counts: dict[str, int] = {}
    current = now or datetime.now(timezone.utc)
    for plan in plans:
        app_key = plan.application.casefold()
        policy = policies.get(app_key, policies.get("*", {
            "max_batch_size": "1", "window_start": "", "window_end": "", "timezone": "UTC",
            "require_executor_separation": "false",
        }))
        counts[app_key] = counts.get(app_key, 0) + 1
        if counts[app_key] > int(policy["max_batch_size"]):
            raise ActionError(f"execution batch exceeds {policy['max_batch_size']} action(s) for {plan.application}")
        if policy["window_start"]:
            zone = ZoneInfo(policy["timezone"] or "UTC")
            local_time = current.astimezone(zone).time().replace(tzinfo=None)
            start, end = time.fromisoformat(policy["window_start"]), time.fromisoformat(policy["window_end"])
            allowed = start <= local_time < end if start <= end else local_time >= start or local_time < end
            if not allowed:
                raise ActionError(f"{plan.application} changes are outside the configured window "
                                  f"{policy['window_start']}-{policy['window_end']} {zone.key}")
        action = state.get(plan.action_id)
        if policy["require_executor_separation"] == "true" and action and \
                action.approver.casefold() == actor.strip().casefold():
            raise ActionError(f"{plan.application} policy requires execution by someone other than its approver")


def list_recovery_queue(ledger_path: Path) -> tuple[dict[str, str], ...]:
    """Expose provider calls that remain ambiguous and require operator reconciliation."""
    from .execution import _execution_states
    pending = []
    for event in _execution_states(ledger_path).values():
        if event.get("status") in {"started", "failed"}:
            pending.append({key: event.get(key, "") for key in (
                "idempotency_key", "action_id", "provider", "status", "actor", "occurred_at",
                "email", "application", "provider_user_id", "provider_license_id", "result",
            )})
    return tuple(sorted(pending, key=lambda item: (item["occurred_at"], item["action_id"])))
