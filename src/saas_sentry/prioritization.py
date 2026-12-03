"""Deterministic savings recommendation ranking with evidence and renewal urgency."""

from __future__ import annotations

import csv
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any

from .engine import InputError, _rows


def _read_optional(path: Path | None) -> list[dict[str, str]]:
    if path is None:
        return []
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            return [{(key or "").strip(): (value or "").strip() for key, value in row.items() if key}
                    for row in csv.DictReader(handle)]
    except OSError as exc:
        raise InputError(f"Cannot read prioritization input {path}: {exc}") from exc


def rank_recommendation_rows(
    findings: list[dict[str, Any]], *, as_of: date,
    effort_rows: list[dict[str, str]] | None = None,
    outcome_rows: list[dict[str, str]] | None = None,
) -> tuple[dict[str, Any], ...]:
    efforts = {row.get("application", "").casefold(): row for row in effort_rows or []}
    outcomes: dict[str, Decimal] = {}
    periods: dict[str, str] = {}
    for row in outcome_rows or []:
        key = row.get("application", "").casefold()
        period = row.get("period", "")
        # The priority view compares estimates with the latest observed outcome,
        # rather than summing the same action across every historical period.
        if key in periods and period and periods[key] and period < periods[key]:
            continue
        try:
            outcomes[key] = Decimal(row.get("realized_annual_savings_inr", "0") or "0")
        except InvalidOperation as exc:
            raise InputError("savings outcome realized amounts must be numeric") from exc
        periods[key] = period
    parsed = []
    max_savings = Decimal("0")
    for row in findings:
        raw = row.get("contract_adjusted_annual_opportunity_inr") or row.get("estimated_annual_savings_inr") or "0"
        try:
            amount = Decimal(str(raw))
        except InvalidOperation as exc:
            raise InputError(f"finding {row.get('finding_id', '')}: savings estimate must be numeric") from exc
        if not amount.is_finite() or amount < 0:
            raise InputError(f"finding {row.get('finding_id', '')}: savings estimate must be non-negative")
        max_savings = max(max_savings, amount)
        parsed.append((row, amount))
    result = []
    for row, savings in parsed:
        app = str(row.get("application", ""))
        key = app.casefold()
        raw_confidence = str(row.get("match_confidence", row.get("confidence", ""))).casefold()
        evidence = str(row.get("evidence_status", "")).casefold()
        if raw_confidence in {"high", "medium", "low"}:
            confidence = raw_confidence
        elif evidence in {"complete", "high"} and row.get("email"):
            confidence = "high"
        elif row.get("email") or row.get("employee_id"):
            confidence = "medium"
        else:
            confidence = "low"
        confidence_points = {"high": 25, "medium": 15, "low": 5}[confidence]
        renewal_raw = str(row.get("renewal_date", "") or row.get("commitment_end_date", "")).strip()
        if renewal_raw.casefold() in {"none", "null", "nan", "n/a", "na", "—", "-"}:
            renewal_raw = ""
        try:
            renewal = date.fromisoformat(renewal_raw[:10]) if renewal_raw else None
        except ValueError as exc:
            raise InputError(f"finding {row.get('finding_id', '')}: renewal date is invalid") from exc
        days = (renewal - as_of).days if renewal else None
        renewal_points = (25 if days is not None and days <= 0 else
                          22 if days is not None and days <= 30 else
                          18 if days is not None and days <= 60 else
                          12 if days is not None and days <= 90 else
                          7 if days is not None and days <= 180 else 0)
        effort_row = efforts.get(key, {})
        try:
            effort_hours = Decimal(effort_row.get("effort_hours", "4") or "4")
            if not effort_hours.is_finite() or effort_hours < 0:
                raise InvalidOperation
        except InvalidOperation as exc:
            raise InputError(f"effort for {app} must be a finite, non-negative number") from exc
        effort_points = max(Decimal("0"), Decimal("10") - min(effort_hours, Decimal("10")))
        savings_points = Decimal("0") if max_savings == 0 else savings / max_savings * Decimal("40")
        total = (savings_points + Decimal(confidence_points + renewal_points) + effort_points)
        realized = outcomes.get(key, Decimal("0"))
        result.append({
            "finding_id": str(row.get("finding_id", "")), "application": app,
            "employee": str(row.get("employee", "")), "email": str(row.get("email", "")),
            "owner": str(row.get("review_owner", row.get("owner", ""))),
            "estimated_annual_savings_inr": savings.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
            "realized_annual_savings_inr": realized.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
            "outcome_period": periods.get(key, ""), "confidence": confidence,
            "renewal_date": renewal.isoformat() if renewal else "", "days_to_renewal": days if days is not None else "",
            "effort_hours": effort_hours.quantize(Decimal("0.1")),
            "savings_points": savings_points.quantize(Decimal("0.01")),
            "confidence_points": confidence_points, "renewal_points": renewal_points,
            "effort_points": effort_points.quantize(Decimal("0.01")),
            "priority_score": total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
            "ranking_reason": f"{confidence} evidence; {renewal_points} renewal urgency points; "
                              f"{effort_hours}h estimated effort",
        })
    result.sort(key=lambda item: (-item["priority_score"], -item["estimated_annual_savings_inr"], item["finding_id"]))
    for rank, item in enumerate(result, start=1):
        item["rank"] = rank
        for field in ("estimated_annual_savings_inr", "realized_annual_savings_inr", "effort_hours",
                      "savings_points", "effort_points", "priority_score"):
            item[field] = str(item[field])
    return tuple(result)


def rank_recommendations(
    findings_path: Path, *, as_of: date | None = None, effort_path: Path | None = None,
    outcomes_path: Path | None = None,
) -> tuple[dict[str, Any], ...]:
    findings = _rows(findings_path, {"finding_id", "application"})
    return rank_recommendation_rows(findings, as_of=as_of or date.today(),
                                    effort_rows=_read_optional(effort_path),
                                    outcome_rows=_read_optional(outcomes_path))
