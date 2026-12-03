"""Command-line interface for SaaS Sentry."""

from __future__ import annotations

import argparse
import csv
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import json
from io import StringIO
import math
import os
from pathlib import Path
import sys
import time

from .actions import ActionError, list_actions, propose_action, transition_action
from .access_reviews import (
    create_campaign,
    decide_campaign_item,
    format_campaign_items,
    generate_reminders,
    list_campaign_items,
)
from .review_notifications import deliver_review_reminders
from .contract_model import format_contract_model, model_contract_period
from .connectors import (
    ConnectorError,
    change_provider_license_tier,
    GitHubCopilotConnector,
    GoogleWorkspaceConnector,
    Microsoft365Connector,
    SlackConnector,
    ZoomConnector,
    transfer_provider_license,
)
from .provider_imports import list_import_snapshots, run_staged_import
from .usage_imports import import_atlassian_usage, import_microsoft365_usage
from .tier_drift import FIELDS as TIER_DRIFT_FIELDS, verify_tier_import
from .prioritization import rank_recommendations
from .savings_attribution import (
    attribute_savings, attribute_tier_savings, format_attributions, format_tier_attributions,
)
from .attribution_reviews import record_attribution_review
from .savings_outcomes import build_savings_outcomes, format_savings_outcomes
from .alerts import deliver_alerts, list_delivery_records, retry_manual_alert
from .entitlements import analyze_entitlements, format_entitlements
from .import_health import build_import_health, format_import_health
from .realization import build_realization_report, format_realization_report
from .verification import format_invoice_verification, verify_invoice_savings
from .reclaim_verification import format_verifications, verify_provider_reclaims
from .identity import format_identity_matches, import_entra_identities, import_scim_identities, reconcile_identities
from .tier_optimization import (
    format_recommendations, list_tier_actions, recommend_downgrades, stage_recommendations,
    transition_tier_action,
)
from .contracts import (
    approve_contract_version,
    format_contract_invoice_checks,
    format_contract_versions,
    list_contract_versions,
    record_contract_version,
    reconcile_contract_invoices,
)
from .procurement import format_procurement, normalize_procurement_csv
from .reassignment import format_reassignments, plan_reassignments
from .reassignment_workflow import list_states, stage_plan, transition as transition_reassignment
from .transfers import build_transfer_plan, execute_transfer, verify_transfer_snapshot
from .renewals import (
    build_renewal_reminders,
    create_renewal_campaign,
    format_renewals,
    format_renewal_alerts,
    format_renewal_reminders,
    list_renewals,
    record_budget_approval,
    record_owner_decision,
)
from .policy import (
    active_exception_keys,
    approve_exception,
    format_exceptions,
    list_exceptions,
    request_exception,
    revoke_exception,
)
from .dashboard import create_server, load_dashboard_users
from .storage import backup_database, migrate_csv_ledger, preview_restore, restore_database, verify_database
from .postgres_store import append_tenant_event, list_tenant_events, migrate_postgres
from .scheduling import next_run, run_with_retry, write_health
from .engine import (
    InputError,
    analyze,
    format_findings_csv,
    format_quality_csv,
    format_report,
    load_config,
    load_inputs,
    load_reviews,
    format_renewals_csv,
    format_showback_csv,
    update_review,
)
from .reports import compare_snapshots, list_snapshots, read_snapshot, render_html, report_payload, write_snapshot
from .focus import format_focus_spend, load_focus_spend
from .execution import build_execution_plan, ensure_plan_available, execute_plan, resolve_execution
from .execution_controls import list_recovery_queue, validate_execution_batch
from .monitoring import detect_anomalies, format_anomalies
from .portfolio import (
    discover_portfolio,
    format_discovery,
    format_forecast,
    format_reconciliation,
    forecast_renewals,
    reconcile_focus,
)


def _money(value: str) -> Decimal:
    try:
        amount = Decimal(value)
    except InvalidOperation as exc:
        raise argparse.ArgumentTypeError("must be a number") from exc
    if not amount.is_finite() or amount < 0:
        raise argparse.ArgumentTypeError("must be a finite, non-negative number")
    return amount


def _nonnegative(value: str) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a whole number") from exc
    if number < 0:
        raise argparse.ArgumentTypeError("must be non-negative")
    return number


def _ratio(value: str) -> Decimal:
    try:
        ratio = Decimal(value)
    except InvalidOperation as exc:
        raise argparse.ArgumentTypeError("must be a decimal ratio from 0 to 1") from exc
    if not ratio.is_finite() or not Decimal("0") <= ratio <= Decimal("1"):
        raise argparse.ArgumentTypeError("must be a decimal ratio from 0 to 1")
    return ratio


def _write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _csv_text(fields, rows) -> str:
    output = StringIO()
    writer = csv.DictWriter(output, fieldnames=fields)
    writer.writeheader()
    writer.writerows(rows)
    return output.getvalue()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="saas-sentry",
        description="Detect unused SaaS licenses from HR, usage, and billing CSV exports.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    report = subparsers.add_parser("analyze", help="analyze CSV exports and report candidates")
    report.add_argument("--hr", type=Path, required=True, help="HR roster CSV")
    report.add_argument("--usage", type=Path, required=True, help="SaaS usage CSV")
    report.add_argument("--billing", type=Path, required=True, help="license billing CSV")
    report.add_argument("--contract-pricing", type=Path, help="optional per-contract seat pricing tiers CSV")
    report.add_argument("--config", type=Path, help="TOML rules, policy, and dated currency rates")
    report.add_argument("--exceptions", type=Path, help="append-only approved exception ledger")
    report.add_argument("--stale-days", type=_nonnegative, help="override configured stale-login days")
    report.add_argument("--cost-threshold", type=_money, help="override annual INR cost threshold")
    report.add_argument("--low-usage-threshold", type=_nonnegative, help="override usage-count threshold")
    report.add_argument("--low-active-day-ratio", type=_ratio, help="override minimum active-day share of the usage window")
    report.add_argument("--low-features-used-threshold", type=_nonnegative, help="override low feature-count threshold")
    report.add_argument("--usage-window-days", type=_nonnegative, help="default window for rows without usage_window_days")
    report.add_argument("--as-of", type=date.fromisoformat, help="analysis date (YYYY-MM-DD); defaults to today")
    report.add_argument("--output-csv", type=Path, help="write detailed candidate findings to this CSV")
    report.add_argument("--quality-csv", type=Path, help="write unmatched/conflicting/contract issues to this CSV")
    report.add_argument("--output-json", type=Path, help="write a machine-readable report JSON")
    report.add_argument("--output-html", type=Path, help="write a standalone HTML report")
    report.add_argument("--showback-csv", type=Path, help="write annual license spend and opportunity by cost center")
    report.add_argument("--renewals-csv", type=Path, help="write contract renewal and notice planning calendar")
    report.add_argument("--snapshot-dir", type=Path, help="save an analysis snapshot in this directory")
    report.add_argument("--review-file", type=Path, help="include decisions from a review ledger CSV")

    review = subparsers.add_parser("review", help="record and inspect analyst decisions")
    review_actions = review.add_subparsers(dest="review_command", required=True)
    list_reviews = review_actions.add_parser("list", help="list saved review decisions")
    list_reviews.add_argument("--file", type=Path, default=Path("reviews.csv"), help="review ledger (default: reviews.csv)")
    set_review = review_actions.add_parser("set", help="create or update a finding decision")
    set_review.add_argument("--file", type=Path, default=Path("reviews.csv"), help="review ledger (default: reviews.csv)")
    set_review.add_argument("--finding-id", required=True, help="finding_id from the findings CSV")
    set_review.add_argument("--status", required=True, choices=("confirmed", "dismissed", "deferred"))
    set_review.add_argument("--owner", default="", help="person responsible for follow-up")
    set_review.add_argument("--note", default="", help="decision rationale or follow-up note")
    set_review.add_argument("--reviewed-on", type=date.fromisoformat, help="review date (YYYY-MM-DD); defaults to today")

    connect = subparsers.add_parser("connect", help="import provider data using read-only access")
    connectors = connect.add_subparsers(dest="provider", required=True)
    microsoft = connectors.add_parser("microsoft365", help="import M365 users, SKUs, and sign-in dates")
    microsoft.add_argument("--pricing", type=Path, required=True, help="CSV mapping sku_part_number to annual_cost and contract terms")
    microsoft.add_argument("--output-dir", type=Path, required=True, help="directory for canonical usage.csv and billing.csv")

    google = connectors.add_parser("google-workspace", help="import Workspace users, last logins, and assigned SKUs")
    google.add_argument("--pricing", type=Path, required=True, help="CSV mapping product_id/sku_id to application and annual_cost")
    google.add_argument("--output-dir", type=Path, required=True)
    google.add_argument("--customer", default="my_customer", help="Google Workspace customer ID (default: my_customer)")
    slack = connectors.add_parser("slack", help="import Slack billable seats and daily member analytics")
    slack.add_argument("--pricing", type=Path, required=True, help="single-row workspace annual seat pricing CSV")
    slack.add_argument("--output-dir", type=Path, required=True)
    slack.add_argument("--lookback-days", type=_nonnegative, default=90)
    slack.add_argument("--as-of", type=date.fromisoformat, help="latest analytics date (YYYY-MM-DD); defaults to today")
    slack.add_argument("--team-id", default="", help="workspace ID when using an organization token")
    github = connectors.add_parser("github-copilot", help="import Copilot seats and recent activity for an organization")
    github.add_argument("--organization", required=True)
    github.add_argument("--pricing", type=Path, required=True, help="single-row annual Copilot seat pricing CSV")
    github.add_argument("--identity-map", type=Path, required=True, help="map GitHub login to HR email and/or employee ID")
    github.add_argument("--output-dir", type=Path, required=True)
    zoom = connectors.add_parser("zoom", help="import active licensed Zoom users and last login times")
    zoom.add_argument("--pricing", type=Path, required=True, help="CSV mapping Zoom user_type to application and annual_cost")
    zoom.add_argument("--output-dir", type=Path, required=True)

    import_history = subparsers.add_parser("import-history", help="inspect provider import results, failures, and rate-limit retries")
    import_history.add_argument("--output-dir", type=Path, required=True, help="provider export directory containing import-history.csv")
    import_history.add_argument("--output", type=Path, help="optional CSV export path")

    import_snapshots = subparsers.add_parser("import-snapshots", help="list validated provider snapshots and assignment changes")
    import_snapshots.add_argument("--output-dir", type=Path, required=True)
    import_snapshots.add_argument("--provider", required=True)
    import_snapshots.add_argument("--output", type=Path)
    import_diff = subparsers.add_parser("import-diff", help="show assignment changes for one provider snapshot")
    import_diff.add_argument("--output-dir", type=Path, required=True)
    import_diff.add_argument("--provider", required=True)
    import_diff.add_argument("--version", type=_nonnegative, required=True)
    import_diff.add_argument("--output", type=Path)

    focus = subparsers.add_parser("focus", help="normalize FOCUS billing exports")
    focus_actions = focus.add_subparsers(dest="focus_command", required=True)
    focus_import = focus_actions.add_parser("import", help="aggregate a FOCUS CSV into cost-center spend")
    focus_import.add_argument("--input", type=Path, required=True, help="FOCUS cost and usage CSV")
    focus_import.add_argument("--output", type=Path, required=True, help="normalized spend CSV destination")
    focus_import.add_argument("--config", type=Path, help="currency conversion rates and effective date")
    focus_import.add_argument("--cost-center-tag", default="cost_center", help="FOCUS Tags key for cost center")
    focus_import.add_argument("--contract-id-tag", default="contract_id", help="FOCUS Tags key for contract ID")

    reconciliation = subparsers.add_parser("reconcile", help="compare FOCUS actual spend to assigned-license cost")
    reconciliation.add_argument("--hr", type=Path, required=True)
    reconciliation.add_argument("--usage", type=Path, required=True)
    reconciliation.add_argument("--billing", type=Path, required=True)
    reconciliation.add_argument("--focus", type=Path, required=True, help="normalized CSV from focus import")
    reconciliation.add_argument("--contract-pricing", type=Path)
    reconciliation.add_argument("--config", type=Path)
    reconciliation.add_argument("--tolerance-percent", type=_money, default=Decimal("5"))
    reconciliation.add_argument("--output", type=Path, required=True)

    discovery = subparsers.add_parser("discover", help="identify unmanaged apps and overlapping app categories")
    discovery.add_argument("--hr", type=Path, required=True)
    discovery.add_argument("--usage", type=Path, required=True)
    discovery.add_argument("--billing", type=Path, required=True)
    discovery.add_argument("--inventory", type=Path, required=True, help="app inventory CSV from SSO/procurement/expense exports")
    discovery.add_argument("--contract-pricing", type=Path)
    discovery.add_argument("--config", type=Path)
    discovery.add_argument("--output", type=Path, required=True)

    forecast = subparsers.add_parser("forecast", help="model renewal spend with seat and price scenarios")
    forecast.add_argument("--hr", type=Path, required=True)
    forecast.add_argument("--usage", type=Path, required=True)
    forecast.add_argument("--billing", type=Path, required=True)
    forecast.add_argument("--contract-pricing", type=Path)
    forecast.add_argument("--config", type=Path)
    forecast.add_argument("--price-increase-percent", type=_money, default=Decimal("0"))
    forecast.add_argument("--seat-growth-percent", type=_money, default=Decimal("0"))
    forecast.add_argument("--seat-reduction-percent", type=_money, default=Decimal("0"), help="planned seat reduction before the renewal")
    forecast.add_argument("--output", type=Path, required=True)

    prioritize = subparsers.add_parser("prioritize", help="rank savings recommendations by evidence, urgency, effort, and value")
    prioritize.add_argument("--findings", type=Path, required=True)
    prioritize.add_argument("--effort", type=Path, help="optional application,effort_hours CSV")
    prioritize.add_argument("--outcomes", type=Path, help="optional savings outcomes CSV for realized-savings context")
    prioritize.add_argument("--as-of", type=date.fromisoformat)
    prioritize.add_argument("--output", type=Path, required=True)

    actions = subparsers.add_parser("actions", help="propose, approve, and record completed license reclaims")
    action_commands = actions.add_subparsers(dest="action_command", required=True)
    action_list = action_commands.add_parser("list", help="show latest action states from the append-only ledger")
    action_list.add_argument("--file", type=Path, default=Path("actions.csv"))
    action_propose = action_commands.add_parser("propose", help="propose a reclaim for a confirmed finding")
    action_propose.add_argument("--findings", type=Path, required=True)
    action_propose.add_argument("--file", type=Path, default=Path("actions.csv"))
    action_propose.add_argument("--finding-id", required=True)
    action_propose.add_argument("--owner", required=True)
    action_propose.add_argument("--proposed-by", required=True)
    action_propose.add_argument("--note", default="")
    action_propose.add_argument("--proposed-on", type=date.fromisoformat)
    for event_name, actor_flag in (("approve", "--approved-by"), ("reject", "--rejected-by")):
        action = action_commands.add_parser(event_name, help=f"{event_name} a proposed reclaim")
        action.add_argument("--file", type=Path, default=Path("actions.csv"))
        action.add_argument("--action-id", required=True)
        action.add_argument(actor_flag, dest="actor", required=True)
        action.add_argument("--note", default="")
        action.add_argument("--on", dest="occurred_on", type=date.fromisoformat)
    action_reclaimed = action_commands.add_parser("reclaimed", help="record an approved reclaim and actual savings")
    action_reclaimed.add_argument("--file", type=Path, default=Path("actions.csv"))
    action_reclaimed.add_argument("--action-id", required=True)
    action_reclaimed.add_argument("--reclaimed-by", dest="actor", required=True)
    action_reclaimed.add_argument("--actual-annual-savings", type=_money, required=True)
    action_reclaimed.add_argument("--note", default="")
    action_reclaimed.add_argument("--on", dest="occurred_on", type=date.fromisoformat)
    action_execute = action_commands.add_parser(
        "execute", help="preview or explicitly execute an approved provider license reclaim",
    )
    action_execute.add_argument("--findings", type=Path, required=True)
    action_execute.add_argument("--billing", type=Path, required=True, help="latest provider billing export")
    action_execute.add_argument("--file", type=Path, default=Path("actions.csv"), help="approval action ledger")
    action_execute.add_argument("--execution-ledger", type=Path, default=Path("execution-events.csv"))
    action_execute.add_argument("--action-id", required=True)
    action_execute.add_argument(
        "--provider", choices=("microsoft365", "google_workspace", "github_copilot", "slack", "zoom"),
        default="microsoft365",
    )
    action_execute.add_argument("--executed-by", required=True)
    action_execute.add_argument("--policy", type=Path, help="optional per-application execution policy CSV")
    action_execute.add_argument("--execute", action="store_true", help="perform the provider change; default is preview only")
    action_execute_batch = action_commands.add_parser(
        "execute-batch", help="preview or execute a policy-limited batch of approved provider reclaims",
    )
    action_execute_batch.add_argument("--findings", type=Path, required=True)
    action_execute_batch.add_argument("--billing", type=Path, required=True)
    action_execute_batch.add_argument("--file", type=Path, default=Path("actions.csv"))
    action_execute_batch.add_argument("--execution-ledger", type=Path, default=Path("execution-events.csv"))
    action_execute_batch.add_argument("--action-id", action="append", required=True)
    action_execute_batch.add_argument("--provider", choices=("microsoft365", "google_workspace", "github_copilot", "slack", "zoom"), required=True)
    action_execute_batch.add_argument("--executed-by", required=True)
    action_execute_batch.add_argument("--policy", type=Path, required=True, help="per-app limits, windows, and separation rules")
    action_execute_batch.add_argument("--execute", action="store_true", help="perform provider changes; default is preview")
    action_resolve = action_commands.add_parser(
        "resolve-execution", help="record an independent human reconciliation of an ambiguous provider result",
    )
    action_resolve.add_argument("--file", type=Path, default=Path("actions.csv"))
    action_resolve.add_argument("--execution-ledger", type=Path, default=Path("execution-events.csv"))
    action_resolve.add_argument("--action-id", required=True)
    action_resolve.add_argument(
        "--provider", choices=("microsoft365", "google_workspace", "github_copilot", "slack", "zoom"),
        default="microsoft365",
    )
    action_resolve.add_argument("--resolved-as", choices=("completed", "not-applied"), required=True)
    action_resolve.add_argument("--resolved-by", required=True)
    action_resolve.add_argument("--note", required=True)
    action_verify_provider = action_commands.add_parser(
        "verify-provider", help="verify completed reclaims against a fresh provider import",
    )
    action_verify_provider.add_argument("--file", type=Path, default=Path("actions.csv"), help="approval action ledger")
    action_verify_provider.add_argument("--execution-ledger", type=Path, default=Path("execution-events.csv"))
    action_verify_provider.add_argument("--findings", type=Path, required=True)
    action_verify_provider.add_argument("--billing", type=Path, required=True, help="billing.csv from the latest complete provider import")
    action_verify_provider.add_argument("--provider", choices=("microsoft365", "google_workspace", "github_copilot", "slack", "zoom"), required=True)
    action_verify_provider.add_argument("--verification-ledger", type=Path, default=Path("reclaim-verification-events.csv"))
    action_verify_provider.add_argument("--output", type=Path, required=True, help="CSV report for this verification run")
    recovery = subparsers.add_parser("execution-recovery", help="list ambiguous provider operations needing manual reconciliation")
    recovery.add_argument("--ledger", type=Path, default=Path("execution-events.csv"))
    recovery.add_argument("--output", type=Path)
    history = subparsers.add_parser("history", help="list or compare saved analysis snapshots")
    history_actions = history.add_subparsers(dest="history_command", required=True)
    history_list = history_actions.add_parser("list", help="list snapshots in a directory")
    history_list.add_argument("--dir", type=Path, default=Path("snapshots"))
    history_compare = history_actions.add_parser("compare", help="compare two snapshots or use latest")
    history_compare.add_argument("--dir", type=Path, default=Path("snapshots"))
    history_compare.add_argument("--baseline", required=True, help="snapshot filename, run prefix, or latest")
    history_compare.add_argument("--current", required=True, help="snapshot filename, run prefix, or latest")
    history_compare.add_argument("--output-json", type=Path, help="optional path for comparison JSON")

    monitor = subparsers.add_parser("monitor", help="detect spend, seat, renewal, contract, and invoice anomalies")
    monitor.add_argument("--current", type=Path, required=True, help="current analysis JSON report or snapshot")
    monitor.add_argument("--baseline", type=Path, help="optional prior analysis report or snapshot")
    monitor.add_argument("--reconciliation", type=Path, help="optional reconciliation CSV from the reconcile command")
    monitor.add_argument("--spend-change-threshold-percent", type=_money, default=Decimal("20"))
    monitor.add_argument("--seat-change-threshold", type=_nonnegative, default=2)
    monitor.add_argument("--renewal-window-days", type=_nonnegative, default=60)
    monitor.add_argument("--output", type=Path, required=True)

    notify = subparsers.add_parser("notify", help="preview or deliver new monitor alerts to an HTTPS JSON webhook")
    notify.add_argument("--alerts", type=Path, required=True, help="anomaly CSV generated by monitor")
    notify.add_argument("--ledger", type=Path, default=Path("alert-deliveries.csv"))
    notify.add_argument("--webhook-url", default=os.environ.get("SAAS_SENTRY_WEBHOOK_URL", ""))
    notify.add_argument("--send", action="store_true", help="deliver alerts; default is preview only")
    notify.add_argument("--retries", type=_nonnegative, default=2, help="retry attempts after the first delivery attempt")
    notify.add_argument("--max-attempts", type=_nonnegative, default=5, help="maximum cumulative attempts per alert")
    notify.add_argument("--retry-delay", type=float, default=1.0, help="initial exponential retry delay in seconds")

    alert_status = subparsers.add_parser("alert-status", help="show delivery state and manual follow-up alerts")
    alert_status.add_argument("--ledger", type=Path, default=Path("alert-deliveries.csv"))
    alert_status.add_argument("--retry-alert-id", action="append", default=[], help="reset an exhausted alert for operator-requested retry")
    alert_status.add_argument("--output", type=Path, help="optional CSV export path")

    entitlements = subparsers.add_parser(
        "entitlements", help="compare committed contract seats with active assigned licenses",
    )
    entitlements.add_argument("--billing", type=Path, required=True)
    entitlements.add_argument("--contracts", type=Path, required=True, help="contract entitlements CSV")
    entitlements.add_argument("--output", type=Path, required=True)

    import_health = subparsers.add_parser(
        "import-health", help="report source freshness, identity coverage, and import metadata consistency",
    )
    import_health.add_argument("--hr", type=Path, required=True)
    import_health.add_argument("--usage", type=Path, required=True)
    import_health.add_argument("--billing", type=Path, required=True)
    import_health.add_argument("--metadata", type=Path, help="optional provider import.json metadata")
    import_health.add_argument("--stale-after-days", type=_nonnegative, default=7)
    import_health.add_argument("--as-of", type=date.fromisoformat, help="report date (YYYY-MM-DD)")
    import_health.add_argument("--output", type=Path, required=True)

    identity = subparsers.add_parser("identity", help="import identity directories and reconcile them with HR")
    identity_commands = identity.add_subparsers(dest="identity_command", required=True)
    identity_entra = identity_commands.add_parser("import-entra", help="import Entra ID users and assigned SKU access")
    identity_entra.add_argument("--output", type=Path, required=True, help="canonical identity CSV destination")
    identity_scim = identity_commands.add_parser("import-scim", help="import SCIM 2.0 users and group memberships")
    identity_scim.add_argument(
        "--base-url", default=os.environ.get("SAAS_SENTRY_SCIM_BASE_URL", ""),
        help="SCIM service root; defaults to SAAS_SENTRY_SCIM_BASE_URL",
    )
    identity_scim.add_argument("--output", type=Path, required=True, help="canonical identity CSV destination")
    identity_reconcile = identity_commands.add_parser("reconcile", help="compare HR status with provider access and provisioning")
    identity_reconcile.add_argument("--hr", type=Path, required=True)
    identity_reconcile.add_argument("--identities", type=Path, required=True)
    identity_reconcile.add_argument("--mapping-rules", type=Path, help="reviewed reusable provider-to-HR correction ledger")
    identity_reconcile.add_argument("--output", type=Path, required=True)

    usage_import = subparsers.add_parser("usage-import", help="import provider usage telemetry for licensed accounts")
    usage_importers = usage_import.add_subparsers(dest="usage_provider", required=True)
    usage_m365 = usage_importers.add_parser("microsoft365", help="import per-service Microsoft 365 activity")
    usage_m365.add_argument("--period", choices=("D7", "D30", "D90", "D180"), default="D90")
    usage_m365.add_argument("--output", type=Path, required=True)
    usage_atlassian = usage_importers.add_parser("atlassian", help="import Atlassian product activity by user")
    usage_atlassian.add_argument("--identity-map", type=Path, help="optional account_id,email,employee_id,employee CSV")
    usage_atlassian.add_argument("--output", type=Path, required=True)

    tier_optimize = subparsers.add_parser("tier-optimize", help="recommend lower license tiers from observed feature usage")
    tier_optimize.add_argument("--usage", type=Path, required=True)
    tier_optimize.add_argument("--billing", type=Path, required=True)
    tier_optimize.add_argument("--tiers", type=Path, required=True, help="application,tier,feature_capacity,annual_cost_inr,provider_tier_id CSV")
    tier_optimize.add_argument("--output", type=Path, required=True)
    tier_optimize.add_argument("--ledger", type=Path, help="optionally stage recommendations in an approval ledger")
    tier_optimize.add_argument("--actor", default="analyst", help="actor recorded when staging actions")
    tier_optimize.add_argument("--as-of", type=date.fromisoformat, help="contract eligibility date (YYYY-MM-DD)")

    tier_actions = subparsers.add_parser("tier-actions", help="list, approve, reject, or execute tier downgrade actions")
    tier_action_commands = tier_actions.add_subparsers(dest="tier_action_command", required=True)
    tier_action_list = tier_action_commands.add_parser("list", help="show tier action state")
    tier_action_list.add_argument("--ledger", type=Path, required=True)
    for command in ("approve", "reject", "execute"):
        action_parser = tier_action_commands.add_parser(command, help=f"{command} a proposed tier downgrade")
        action_parser.add_argument("--ledger", type=Path, required=True)
        action_parser.add_argument("--action-id", required=True)
        action_parser.add_argument("--actor", required=True)

    contracts = subparsers.add_parser("contracts", help="version contract evidence, approve terms, and reconcile invoices")
    contract_commands = contracts.add_subparsers(dest="contracts_command", required=True)
    contract_record = contract_commands.add_parser("record", help="append a versioned contract terms and evidence record")
    contract_record.add_argument("--ledger", type=Path, default=Path("contract-events.csv"))
    contract_record.add_argument("--contract-id", required=True)
    contract_record.add_argument("--vendor", required=True)
    contract_record.add_argument("--owner", required=True)
    contract_record.add_argument("--application", action="append", required=True, help="repeat for each covered application")
    contract_record.add_argument("--effective-date", type=date.fromisoformat, required=True)
    contract_record.add_argument("--renewal-date", type=date.fromisoformat, required=True)
    contract_record.add_argument("--notice-days", type=_nonnegative, required=True)
    contract_record.add_argument("--annual-commitment-inr", type=_money, required=True)
    contract_record.add_argument("--currency", default="INR", help="source document currency; commitment amount is entered in INR")
    contract_record.add_argument("--evidence-type", choices=("agreement", "order_form", "quote", "invoice", "amendment"), required=True)
    contract_record.add_argument("--evidence-ref", required=True, help="path or URL identifying the source document")
    contract_record.add_argument("--recorded-by", required=True)
    contract_record.add_argument("--note", default="")
    contract_record.add_argument("--on", type=date.fromisoformat)
    contract_approve = contract_commands.add_parser("approve", help="approve the latest pending contract version")
    contract_approve.add_argument("--ledger", type=Path, default=Path("contract-events.csv"))
    contract_approve.add_argument("--contract-id", required=True)
    contract_approve.add_argument("--version", type=_nonnegative)
    contract_approve.add_argument("--approved-by", required=True)
    contract_approve.add_argument("--note", default="")
    contract_approve.add_argument("--on", type=date.fromisoformat)
    contract_list = contract_commands.add_parser("list", help="list versioned terms, evidence, and approvals")
    contract_list.add_argument("--ledger", type=Path, default=Path("contract-events.csv"))
    contract_reconcile = contract_commands.add_parser("reconcile", help="compare approved contract terms with a normalized FOCUS invoice")
    contract_reconcile.add_argument("--ledger", type=Path, default=Path("contract-events.csv"))
    contract_reconcile.add_argument("--invoice", type=Path, required=True, help="normalized FOCUS CSV")
    contract_reconcile.add_argument("--tolerance-percent", type=_money, default=Decimal("5"))
    contract_reconcile.add_argument("--as-of", type=date.fromisoformat)
    contract_reconcile.add_argument("--output", type=Path, required=True)

    ledger = subparsers.add_parser("ledger", help="migrate supported CSV event ledgers into SQLite")
    ledger_commands = ledger.add_subparsers(dest="ledger_command", required=True)
    ledger_migrate = ledger_commands.add_parser("migrate", help="copy and validate a CSV event log into SQLite")
    ledger_migrate.add_argument("--kind", choices=("actions", "access-review", "reviews", "exceptions", "reassignments"), required=True)
    ledger_migrate.add_argument("--source", type=Path, required=True)
    ledger_migrate.add_argument("--database", type=Path, required=True, help="shared .db, .sqlite, or .sqlite3 destination")
    ledger_backup = ledger_commands.add_parser("backup", help="create a consistent online SQLite backup")
    ledger_backup.add_argument("--database", type=Path, required=True)
    ledger_backup.add_argument("--output", type=Path, required=True)
    ledger_restore = ledger_commands.add_parser("restore", help="restore a SQLite backup to a database path")
    ledger_restore.add_argument("--backup", type=Path, required=True)
    ledger_restore.add_argument("--database", type=Path, required=True)
    ledger_restore.add_argument("--preview", action="store_true", help="verify and describe the restore without changing the destination")
    ledger_verify = ledger_commands.add_parser("verify", help="verify SQLite integrity and current schema")
    ledger_verify.add_argument("--database", type=Path, required=True)
    tenant_db = subparsers.add_parser("tenant-db", help="migrate and inspect tenant-scoped PostgreSQL event storage")
    tenant_db_commands = tenant_db.add_subparsers(dest="tenant_db_command", required=True)
    tenant_db_migrate = tenant_db_commands.add_parser("migrate", help="apply PostgreSQL schema migrations")
    tenant_db_migrate.add_argument("--database-url", default=os.environ.get("SAAS_SENTRY_DATABASE_URL", ""))
    tenant_db_append = tenant_db_commands.add_parser("append", help="append a JSON audit event for one tenant")
    tenant_db_append.add_argument("--database-url", default=os.environ.get("SAAS_SENTRY_DATABASE_URL", ""))
    tenant_db_append.add_argument("--tenant-id", required=True)
    tenant_db_append.add_argument("--event-type", required=True)
    tenant_db_append.add_argument("--subject-id", required=True)
    tenant_db_append.add_argument("--payload", type=Path, required=True, help="JSON object payload file")
    tenant_db_list = tenant_db_commands.add_parser("list", help="list audit events within one tenant")
    tenant_db_list.add_argument("--database-url", default=os.environ.get("SAAS_SENTRY_DATABASE_URL", ""))
    tenant_db_list.add_argument("--tenant-id", required=True)
    tenant_db_list.add_argument("--event-type", default="")
    tenant_db_list.add_argument("--limit", type=_nonnegative, default=100)

    reassign = subparsers.add_parser(
        "reassign", help="match confirmed reclaim candidates to active license requests",
    )
    reassign.add_argument("--hr", type=Path, required=True)
    reassign.add_argument("--usage", type=Path, required=True)
    reassign.add_argument("--billing", type=Path, required=True)
    reassign.add_argument("--config", type=Path, help="dated currency rates for billing conversion")
    reassign.add_argument("--findings", type=Path, required=True)
    reassign.add_argument("--demand", type=Path, required=True, help="CSV of active employees requesting a license")
    reassign.add_argument("--output", type=Path, required=True)

    reassignment = subparsers.add_parser("reassignment", help="stage, approve, and record seat transfer execution")
    reassignment_commands = reassignment.add_subparsers(dest="reassignment_command", required=True)
    reassignment_stage = reassignment_commands.add_parser("stage", help="stage proposed transfers from a plan")
    reassignment_stage.add_argument("--plan", type=Path, required=True)
    reassignment_stage.add_argument("--ledger", type=Path, default=Path("reassignment-events.csv"))
    reassignment_stage.add_argument("--staged-by", required=True)
    reassignment_stage.add_argument("--on", type=date.fromisoformat)
    for transition_name in ("approve", "reject", "complete"):
        reassignment_event = reassignment_commands.add_parser(transition_name, help=f"{transition_name} a staged seat transfer")
        reassignment_event.add_argument("--ledger", type=Path, default=Path("reassignment-events.csv"))
        reassignment_event.add_argument("--finding-id", required=True)
        reassignment_event.add_argument("--actor", required=True)
        reassignment_event.add_argument("--evidence-ref", required=True)
        reassignment_event.add_argument("--note", default="")
        reassignment_event.add_argument("--on", type=date.fromisoformat)
    reassignment_list = reassignment_commands.add_parser("list", help="show current transfer states")
    reassignment_list.add_argument("--ledger", type=Path, default=Path("reassignment-events.csv"))
    reassignment_execute = reassignment_commands.add_parser("execute", help="preview or execute an approved provider-backed seat transfer")
    reassignment_execute.add_argument("--ledger", type=Path, default=Path("reassignment-events.csv"))
    reassignment_execute.add_argument("--billing", type=Path, required=True)
    reassignment_execute.add_argument("--transfer-ledger", type=Path, default=Path("transfer-events.csv"))
    reassignment_execute.add_argument("--finding-id", required=True)
    reassignment_execute.add_argument("--provider", choices=("microsoft365", "google_workspace", "github_copilot", "slack", "zoom"), required=True)
    reassignment_execute.add_argument("--actor", required=True, help="executor; must differ from the approver")
    reassignment_execute.add_argument("--identity-map", type=Path, help="CSV mapping email,login for GitHub Copilot target resolution")
    reassignment_execute.add_argument("--execute", action="store_true", help="perform the provider API transfer; otherwise preview only")
    reassignment_verify = reassignment_commands.add_parser("verify", help="verify completed operations against a fresh complete provider import")
    reassignment_verify.add_argument("--transfer-ledger", type=Path, default=Path("transfer-events.csv"))
    reassignment_verify.add_argument("--billing", type=Path, required=True)
    reassignment_verify.add_argument("--provider", choices=("microsoft365", "google_workspace", "github_copilot", "slack", "zoom"), required=True)

    procurement = subparsers.add_parser(
        "procurement", help="normalize invoice exports from procurement and AP tools",
    )
    procurement_import = procurement.add_subparsers(dest="procurement_command", required=True).add_parser(
        "import", help="normalize a Coupa, NetSuite, Ariba, or canonical CSV export",
    )
    procurement_import.add_argument("--system", choices=("canonical", "coupa", "netsuite", "ariba"), default="canonical")
    procurement_import.add_argument("--input", type=Path, required=True)
    procurement_import.add_argument("--config", type=Path, help="dated currency rates for conversion to INR")
    procurement_import.add_argument("--output", type=Path, required=True)

    renewals = subparsers.add_parser("renewals", help="run owner and budget approval workflows for renewals")
    renewal_commands = renewals.add_subparsers(dest="renewals_command", required=True)
    renewal_create = renewal_commands.add_parser("create", help="create campaigns from upcoming contract notice dates")
    renewal_create.add_argument("--contracts", type=Path, default=Path("contract-events.csv"))
    renewal_create.add_argument("--ledger", type=Path, default=Path("renewal-events.csv"))
    renewal_create.add_argument("--as-of", type=date.fromisoformat, default=date.today())
    renewal_create.add_argument("--horizon-days", type=_nonnegative, default=90)
    renewal_create.add_argument("--created-by", required=True)
    renewal_list = renewal_commands.add_parser("list", help="export the renewal audit trail and overdue statuses")
    renewal_list.add_argument("--ledger", type=Path, default=Path("renewal-events.csv"))
    renewal_list.add_argument("--as-of", type=date.fromisoformat)
    renewal_list.add_argument("--output", type=Path)
    renewal_decide = renewal_commands.add_parser("decide", help="record the assigned owner's renewal recommendation")
    renewal_decide.add_argument("--ledger", type=Path, default=Path("renewal-events.csv"))
    renewal_decide.add_argument("--contract-id", required=True)
    renewal_decide.add_argument("--version", type=_nonnegative, required=True)
    renewal_decide.add_argument("--decision", choices=("renew", "renegotiate", "cancel"), required=True)
    renewal_decide.add_argument("--decided-by", required=True)
    renewal_decide.add_argument("--evidence-ref", required=True)
    renewal_decide.add_argument("--note", default="")
    renewal_decide.add_argument("--on", type=date.fromisoformat)
    renewal_approve = renewal_commands.add_parser("approve", help="record a separate budget approval or rejection")
    renewal_approve.add_argument("--ledger", type=Path, default=Path("renewal-events.csv"))
    renewal_approve.add_argument("--contract-id", required=True)
    renewal_approve.add_argument("--version", type=_nonnegative, required=True)
    renewal_approve.add_argument("--status", choices=("approved", "rejected"), required=True)
    renewal_approve.add_argument("--approved-by", required=True)
    renewal_approve.add_argument("--evidence-ref", required=True)
    renewal_approve.add_argument("--note", default="")
    renewal_approve.add_argument("--on", type=date.fromisoformat)
    renewal_remind = renewal_commands.add_parser("remind", help="generate owner alerts for reached contract notice windows")
    renewal_remind.add_argument("--contracts", type=Path, required=True)
    renewal_remind.add_argument("--ledger", type=Path, default=Path("renewal-events.csv"))
    renewal_remind.add_argument("--as-of", type=date.fromisoformat, default=date.today())
    renewal_remind.add_argument("--windows", default="90,30,7", help="comma-separated notice windows in days")
    renewal_remind.add_argument("--outcomes", type=Path, help="optional savings-outcomes CSV for contract opportunity")
    renewal_remind.add_argument("--output", type=Path, required=True, help="owner-assigned reminder CSV")
    renewal_remind.add_argument("--alerts-output", type=Path, help="optional alert CSV accepted by the webhook delivery command")
    renewal_remind.add_argument("--webhook-url", help="HTTPS webhook destination for deadline alerts")
    renewal_remind.add_argument("--delivery-ledger", type=Path, default=Path("renewal-alert-deliveries.sqlite"))
    renewal_remind.add_argument("--send", action="store_true", help="send alerts; otherwise webhook delivery is previewed")

    exceptions = subparsers.add_parser("exceptions", help="request, approve, and audit time-limited policy exceptions")
    exception_commands = exceptions.add_subparsers(dest="exceptions_command", required=True)
    exception_request = exception_commands.add_parser("request", help="request a temporary exclusion for one user and app")
    exception_request.add_argument("--ledger", type=Path, default=Path("exception-events.csv"))
    exception_request.add_argument("--employee-id", default="")
    exception_request.add_argument("--email", default="")
    exception_request.add_argument("--application", required=True)
    exception_request.add_argument("--reason", required=True)
    exception_request.add_argument("--requested-by", required=True)
    exception_request.add_argument("--expires-on", type=date.fromisoformat, required=True)
    exception_request.add_argument("--evidence-ref", required=True)
    exception_request.add_argument("--note", default="")
    exception_request.add_argument("--on", type=date.fromisoformat)
    exception_approve = exception_commands.add_parser("approve", help="approve a pending exception with separate evidence")
    exception_approve.add_argument("--ledger", type=Path, default=Path("exception-events.csv"))
    exception_approve.add_argument("--exception-id", required=True)
    exception_approve.add_argument("--approved-by", required=True)
    exception_approve.add_argument("--evidence-ref", required=True)
    exception_approve.add_argument("--note", default="")
    exception_approve.add_argument("--on", type=date.fromisoformat)
    exception_revoke = exception_commands.add_parser("revoke", help="revoke an approved exception")
    exception_revoke.add_argument("--ledger", type=Path, default=Path("exception-events.csv"))
    exception_revoke.add_argument("--exception-id", required=True)
    exception_revoke.add_argument("--revoked-by", required=True)
    exception_revoke.add_argument("--note", default="")
    exception_revoke.add_argument("--on", type=date.fromisoformat)
    exception_list = exception_commands.add_parser("list", help="export exception status and expiry")
    exception_list.add_argument("--ledger", type=Path, default=Path("exception-events.csv"))
    exception_list.add_argument("--as-of", type=date.fromisoformat)
    exception_list.add_argument("--output", type=Path)

    dashboard = subparsers.add_parser("dashboard", help="serve the authenticated portfolio dashboard and review API")
    dashboard.add_argument("--hr", type=Path, required=True)
    dashboard.add_argument("--usage", type=Path, required=True)
    dashboard.add_argument("--billing", type=Path, required=True)
    dashboard.add_argument("--contract-pricing", type=Path)
    dashboard.add_argument("--config", type=Path)
    dashboard.add_argument("--review-file", type=Path)
    dashboard.add_argument("--campaign-ledger", type=Path, help="append-only access review campaign ledger for dashboard campaigns")
    dashboard.add_argument("--schedule-db", type=Path, default=Path("state/saas-sentry.sqlite"), help="persistent schedule and history database")
    dashboard.add_argument("--schedule-output-dir", type=Path, default=Path("state/scheduled-reports"), help="directory for scheduled dashboard report JSON files")
    dashboard.add_argument("--outcomes-actions", type=Path, help="reclaim action ledger for the savings outcomes dashboard panel")
    dashboard.add_argument("--outcomes-findings", type=Path, help="findings CSV referenced by the reclaim action ledger")
    dashboard.add_argument("--invoice-baseline", type=Path, help="normalized invoice CSV for the prior comparison period")
    dashboard.add_argument("--invoice-current", type=Path, help="normalized invoice CSV for the later comparison period")
    dashboard.add_argument("--contracts-ledger", type=Path, help="versioned contract evidence ledger for renewal savings")
    dashboard.add_argument("--renewals-ledger", type=Path, help="renewal decision ledger for renewal context")
    dashboard.add_argument("--hr-identities", type=Path, help="HR roster used by the identity match review queue")
    dashboard.add_argument("--directory-identities", type=Path, help="canonical Entra/SCIM identities CSV for identity review")
    dashboard.add_argument("--identity-corrections", type=Path, help="append-only corrections and reusable provider identity mapping rules")
    dashboard.add_argument("--tier-actions", type=Path, help="append-only tier approval, execution, and verification ledger")
    dashboard.add_argument("--attribution-reviews", type=Path, help="append-only human invoice attribution review ledger")
    dashboard.add_argument("--exceptions", type=Path)
    dashboard.add_argument("--as-of", type=date.fromisoformat)
    dashboard.add_argument("--host", default="127.0.0.1", help="bind address; defaults to localhost")
    dashboard.add_argument("--port", type=int, default=8765)
    dashboard.add_argument("--users-env", default="SAAS_SENTRY_DASHBOARD_USERS", help="environment variable containing JSON actor/role/token entries")

    realization = subparsers.add_parser(
        "realization", help="compare modeled and actual annual savings from reclaim actions",
    )
    realization.add_argument("--actions", type=Path, required=True, help="append-only actions CSV ledger")
    realization.add_argument("--findings", type=Path, required=True, help="findings CSV used to propose actions")
    realization.add_argument("--output", type=Path, required=True)

    verify_savings = subparsers.add_parser(
        "verify-savings", help="compare post-reclaim actual invoice spend with the prior period",
    )
    verify_savings.add_argument("--actions", type=Path, required=True)
    verify_savings.add_argument("--findings", type=Path, required=True)
    verify_savings.add_argument("--baseline-invoice", type=Path, required=True, help="normalized FOCUS CSV for prior period")
    verify_savings.add_argument("--current-invoice", type=Path, required=True, help="normalized FOCUS CSV for later period")
    verify_savings.add_argument("--minimum-realization-percent", type=_money, default=Decimal("80"))
    verify_savings.add_argument("--output", type=Path, required=True)

    outcomes = subparsers.add_parser(
        "savings-outcomes", help="reconcile reclaim estimates with invoice periods and approved renewals",
    )
    outcomes.add_argument("--actions", type=Path, required=True)
    outcomes.add_argument("--findings", type=Path, required=True)
    outcomes.add_argument("--baseline-invoice", type=Path, required=True)
    outcomes.add_argument("--current-invoice", type=Path, required=True)
    outcomes.add_argument("--contracts-ledger", type=Path, help="optional versioned contract evidence ledger")
    outcomes.add_argument("--renewals-ledger", type=Path, help="optional renewal decision ledger; requires contracts ledger")
    outcomes.add_argument("--output", type=Path, required=True)

    attribution = subparsers.add_parser(
        "savings-attribution", help="match invoice line items to reclaimed actions with confidence and price analysis",
    )
    attribution.add_argument("--actions", type=Path, required=True)
    attribution.add_argument("--findings", type=Path, required=True)
    attribution.add_argument("--baseline-invoice", type=Path, required=True)
    attribution.add_argument("--current-invoice", type=Path, required=True)
    attribution.add_argument("--reviews-ledger", type=Path, help="append-only human attribution review ledger")
    attribution.add_argument("--output", type=Path, required=True)

    savings_review = subparsers.add_parser("savings-review", help="confirm or correct an invoice attribution")
    savings_review.add_argument("--ledger", type=Path, default=Path("attribution-reviews.csv"))
    savings_review.add_argument("--action-id", required=True)
    savings_review.add_argument("--period", required=True, help="invoice period YYYY-MM-DD/YYYY-MM-DD")
    savings_review.add_argument("--decision", choices=("confirmed", "corrected", "rejected"), required=True)
    savings_review.add_argument("--reviewed-by", required=True)
    savings_review.add_argument("--corrected-observed-annual", default="")
    savings_review.add_argument("--invoice-refs", default="", help="invoice or line-item IDs supporting the decision")
    savings_review.add_argument("--note", default="")

    tier_savings = subparsers.add_parser(
        "tier-savings", help="reconcile approved tier downgrades with later invoices and renewals",
    )
    tier_savings.add_argument("--actions", type=Path, required=True, help="tier action event ledger")
    tier_savings.add_argument("--baseline-invoice", type=Path, required=True)
    tier_savings.add_argument("--current-invoice", type=Path, required=True)
    tier_savings.add_argument("--contracts-ledger", type=Path, help="optional versioned contract ledger")
    tier_savings.add_argument("--renewals-ledger", type=Path, help="optional renewal decision ledger")
    tier_savings.add_argument("--output", type=Path, required=True)

    access_review = subparsers.add_parser(
        "access-review", help="assign finding reviews to owners and track due dates and decisions",
    )
    review_commands = access_review.add_subparsers(dest="access_review_command", required=True)
    campaign_create = review_commands.add_parser("create", help="create a campaign from unreviewed findings")
    campaign_create.add_argument("--findings", type=Path, required=True)
    campaign_create.add_argument("--ledger", type=Path, default=Path("access-review-events.csv"))
    campaign_create.add_argument("--due-on", type=date.fromisoformat, required=True)
    campaign_create.add_argument("--created-by", required=True)
    campaign_create.add_argument("--default-owner", default="")
    campaign_create.add_argument("--owner-map", type=Path, help="optional application,owner CSV")
    campaign_create.add_argument("--campaign-id")
    campaign_list = review_commands.add_parser("list", help="list campaign assignments and decisions")
    campaign_list.add_argument("--ledger", type=Path, default=Path("access-review-events.csv"))
    campaign_list.add_argument("--campaign-id", default="")
    campaign_list.add_argument("--as-of", type=date.fromisoformat)
    campaign_reminders = review_commands.add_parser("reminders", help="write and record a local due-item reminder queue")
    campaign_reminders.add_argument("--ledger", type=Path, default=Path("access-review-events.csv"))
    campaign_reminders.add_argument("--as-of", type=date.fromisoformat)
    campaign_reminders.add_argument("--within-days", type=_nonnegative, default=7)
    campaign_reminders.add_argument("--minimum-gap-days", type=_nonnegative, default=7)
    campaign_reminders.add_argument("--output", type=Path, required=True)
    campaign_deliver = review_commands.add_parser(
        "deliver-reminders", help="preview or send owner-grouped reminders to an HTTPS JSON webhook",
    )
    campaign_deliver.add_argument("--reminders", type=Path, required=True, help="CSV produced by access-review reminders")
    campaign_deliver.add_argument("--ledger", type=Path, default=Path("access-review-deliveries.csv"))
    campaign_deliver.add_argument(
        "--webhook-url", default=os.environ.get("SAAS_SENTRY_REVIEW_WEBHOOK_URL", ""),
    )
    campaign_deliver.add_argument("--send", action="store_true", help="deliver reminders; default is preview only")
    campaign_decide = review_commands.add_parser("decide", help="record an owner's decision in campaign and review ledgers")
    campaign_decide.add_argument("--ledger", type=Path, default=Path("access-review-events.csv"))
    campaign_decide.add_argument("--reviews", type=Path, default=Path("reviews.csv"))
    campaign_decide.add_argument("--campaign-id", required=True)
    campaign_decide.add_argument("--finding-id", required=True)
    campaign_decide.add_argument("--decision", choices=("confirmed", "dismissed", "deferred"), required=True)
    campaign_decide.add_argument("--reviewed-by", required=True)
    campaign_decide.add_argument("--note", default="")
    campaign_decide.add_argument("--on", type=date.fromisoformat)

    contract_model = subparsers.add_parser(
        "contract-model", help="project pooled seat, entitlement, and prorated contract changes",
    )
    contract_model.add_argument("--billing", type=Path, required=True)
    contract_model.add_argument("--contracts", type=Path, required=True, help="entitlements CSV; optional pool_id groups applications")
    contract_model.add_argument("--contract-pricing", type=Path, required=True)
    contract_model.add_argument("--changes", type=Path, required=True, help="effective-dated contract changes CSV")
    contract_model.add_argument("--period-start", type=date.fromisoformat, required=True)
    contract_model.add_argument("--period-end", type=date.fromisoformat, required=True, help="exclusive period end")
    contract_model.add_argument("--config", type=Path)
    contract_model.add_argument("--output", type=Path, required=True)

    watch = subparsers.add_parser("watch", help="run recurring reports in the foreground")
    watch.add_argument("--hr", type=Path, required=True)
    watch.add_argument("--usage", type=Path, required=True)
    watch.add_argument("--billing", type=Path, required=True)
    watch.add_argument("--contract-pricing", type=Path)
    watch.add_argument("--config", type=Path)
    watch.add_argument("--stale-days", type=_nonnegative)
    watch.add_argument("--cost-threshold", type=_money)
    watch.add_argument("--low-usage-threshold", type=_nonnegative)
    watch.add_argument("--low-active-day-ratio", type=_ratio)
    watch.add_argument("--low-features-used-threshold", type=_nonnegative)
    watch.add_argument("--usage-window-days", type=_nonnegative)
    watch.add_argument("--review-file", type=Path)
    watch.add_argument("--exceptions", type=Path)
    watch.add_argument("--output-dir", type=Path, required=True)
    watch.add_argument("--every-hours", type=float, default=24.0)
    watch.add_argument("--schedule-time", help="daily local run time in HH:MM; overrides --every-hours")
    watch.add_argument("--timezone", default="UTC", help="IANA timezone for --schedule-time (default: UTC)")
    watch.add_argument("--retries", type=_nonnegative, default=2, help="retries per run with exponential backoff")
    watch.add_argument("--retry-delay", type=float, default=5.0, help="initial retry delay in seconds")
    watch.add_argument("--alerts-webhook-url", default=os.environ.get("SAAS_SENTRY_WEBHOOK_URL", ""), help="optional HTTPS webhook for detected report changes")
    watch.add_argument("--send-alerts", action="store_true", help="deliver alerts; default is preview only")
    watch.add_argument("--health-file", type=Path, help="durable latest-run health JSON; defaults inside output-dir")
    watch.add_argument("--once", action="store_true", help="write one scheduled report and exit")

    sync = subparsers.add_parser("sync", help="import a provider on a schedule and analyze each refreshed export")
    sync.add_argument("--provider", choices=("microsoft365", "google-workspace", "slack", "github-copilot", "zoom"), required=True)
    sync.add_argument("--hr", type=Path, required=True)
    sync.add_argument("--pricing", type=Path, required=True)
    sync.add_argument("--output-dir", type=Path, required=True, help="provider exports and scheduled reports directory")
    sync.add_argument("--contract-pricing", type=Path)
    sync.add_argument("--config", type=Path)
    sync.add_argument("--review-file", type=Path)
    sync.add_argument("--exceptions", type=Path)
    sync.add_argument("--action-ledger", type=Path, help="optionally verify completed reclaim actions after every provider import")
    sync.add_argument("--execution-ledger", type=Path, help="execution ledger paired with --action-ledger")
    sync.add_argument("--verification-ledger", type=Path, help="append-only reclaim verification ledger; defaults inside --output-dir")
    sync.add_argument("--tier-action-ledger", type=Path, help="also verify completed tier downgrades after each import")
    sync.add_argument("--tier-verification-ledger", type=Path, help="append-only tier drift verification history")
    sync.add_argument("--organization", help="GitHub organization for github-copilot")
    sync.add_argument("--identity-map", type=Path, help="GitHub login-to-HR map for github-copilot")
    sync.add_argument("--customer", default="my_customer", help="Google Workspace customer ID")
    sync.add_argument("--lookback-days", type=_nonnegative, default=90)
    sync.add_argument("--team-id", default="", help="Slack workspace ID when using an organization token")
    sync.add_argument("--every-hours", type=float, default=24.0)
    sync.add_argument("--schedule-time", help="daily local sync time in HH:MM; overrides --every-hours")
    sync.add_argument("--timezone", default="UTC", help="IANA timezone for --schedule-time (default: UTC)")
    sync.add_argument("--retries", type=_nonnegative, default=2, help="retries per run with exponential backoff")
    sync.add_argument("--retry-delay", type=float, default=5.0, help="initial retry delay in seconds")
    sync.add_argument("--alerts-webhook-url", default=os.environ.get("SAAS_SENTRY_WEBHOOK_URL", ""), help="optional HTTPS webhook for failed scheduled runs")
    sync.add_argument("--send-alerts", action="store_true", help="deliver failure alerts; default is preview only")
    sync.add_argument("--health-file", type=Path, help="durable latest-run health JSON; defaults inside output-dir")
    sync.add_argument("--once", action="store_true", help="sync, analyze once, and exit")
    return parser


def _analyze(args: argparse.Namespace) -> int:
    rules, currency = load_config(args.config)
    overrides = {
        "stale_days": args.stale_days,
        "cost_threshold_inr": args.cost_threshold,
        "low_usage_threshold": args.low_usage_threshold,
        "low_active_day_ratio": args.low_active_day_ratio,
        "low_features_used_threshold": args.low_features_used_threshold,
    }
    rules = replace(rules, **{key: value for key, value in overrides.items() if value is not None})
    window = args.usage_window_days if args.usage_window_days is not None else rules.default_usage_window_days
    data = load_inputs(
        args.hr, args.usage, args.billing, currency=currency,
        default_usage_window_days=window, contract_pricing_path=args.contract_pricing,
    )
    as_of = args.as_of or date.today()
    exceptions_path = getattr(args, "exceptions", None)
    active_exceptions = active_exception_keys(exceptions_path, as_of=as_of)
    result = analyze(data, as_of=as_of, rules=rules, currency=currency, active_exceptions=active_exceptions)
    reviews = load_reviews(args.review_file)
    print(format_report(result, reviews))
    inputs = {path.resolve() for path in (
        args.hr, args.usage, args.billing, args.contract_pricing, args.config, exceptions_path,
    ) if path}
    output_paths = [path for path in (
        args.output_csv, args.quality_csv, args.output_json, args.output_html,
        args.showback_csv, args.renewals_csv,
    ) if path]
    resolved_outputs = [path.resolve() for path in output_paths]
    if len(set(resolved_outputs)) != len(resolved_outputs):
        raise InputError("report output paths must be different")
    if inputs.intersection(resolved_outputs):
        raise InputError("report outputs cannot overwrite input CSV or configuration files")
    payload = report_payload(
        result, as_of=as_of,
        source_paths=[
            path for path in (args.hr, args.usage, args.billing, args.contract_pricing, args.review_file, exceptions_path)
            if path and path.exists()
        ],
        config_path=args.config,
        reviews=reviews,
    )
    if args.output_csv:
        _write_text(args.output_csv, format_findings_csv(result, reviews))
    if args.quality_csv:
        _write_text(args.quality_csv, format_quality_csv(result))
    if args.output_json:
        _write_text(args.output_json, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    if args.output_html:
        _write_text(args.output_html, render_html(payload))
    if args.showback_csv:
        _write_text(args.showback_csv, format_showback_csv(result))
    if args.renewals_csv:
        _write_text(args.renewals_csv, format_renewals_csv(result))
    if args.snapshot_dir:
        print(f"Saved analysis snapshot to {write_snapshot(args.snapshot_dir, payload)}")
    return 0


def _review(args: argparse.Namespace) -> int:
    if args.review_command == "set":
        update_review(
            args.file, args.finding_id, args.status, owner=args.owner, note=args.note,
            reviewed_on=args.reviewed_on,
        )
        print(f"Saved {args.status} decision for {args.finding_id} in {args.file}.")
        return 0
    records = load_reviews(args.file)
    if not records:
        print(f"No review decisions found in {args.file}.")
        return 0
    writer = csv.writer(sys.stdout)
    writer.writerow(["finding_id", "status", "owner", "reviewed_on", "note"])
    for key, record in sorted(records.items()):
        writer.writerow([key, record["status"], record["owner"], record["reviewed_on"], record["note"]])
    return 0


def _connect(args: argparse.Namespace) -> int:
    if args.provider == "microsoft365":
        operation = lambda stage: Microsoft365Connector.from_environment().import_exports(args.pricing, stage)
        provider_name = "microsoft365"
    elif args.provider == "google-workspace":
        operation = lambda stage: GoogleWorkspaceConnector.from_environment().import_exports(
            args.pricing, stage, customer=args.customer,
        )
        provider_name = "google_workspace"
    elif args.provider == "slack":
        operation = lambda stage: SlackConnector.from_environment().import_exports(
            args.pricing, stage, lookback_days=args.lookback_days,
            as_of=args.as_of, team_id=args.team_id,
        )
        provider_name = "slack"
    elif args.provider == "github-copilot":
        operation = lambda stage: GitHubCopilotConnector.from_environment().import_exports(
            args.organization, args.pricing, args.identity_map, stage,
        )
        provider_name = "github_copilot"
    elif args.provider == "zoom":
        operation = lambda stage: ZoomConnector.from_environment().import_exports(args.pricing, stage)
        provider_name = "zoom"
    else:
        return 2
    users, licenses = run_staged_import(provider_name, args.output_dir, operation)
    print(f"Imported {users} provider users and {licenses} license assignments into {args.output_dir}.")
    print("Provider import requests are read-only; analyze the generated usage.csv and billing.csv with your HR roster.")
    print(f"Import attempt recorded in {args.output_dir / 'import-history.csv'}.")
    return 0


def _import_history(args: argparse.Namespace) -> int:
    path = args.output_dir / "import-history.csv"
    if not path.exists():
        raise InputError(f"no provider import history exists at {path}")
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            required = {"import_id", "provider", "started_at", "finished_at", "status", "rate_limit_retries", "error"}
            missing = required - set(reader.fieldnames or [])
            if missing:
                raise InputError(f"{path}: import history is missing columns: {', '.join(sorted(missing))}")
            rows = list(reader)
    except OSError as exc:
        raise InputError(f"Cannot read provider import history {path}: {exc}") from exc
    # Build output after the file handle closes so an export cannot truncate its source.
    buffer = StringIO()
    writer = csv.DictWriter(buffer, fieldnames=reader.fieldnames)
    writer.writeheader()
    writer.writerows(rows)
    if args.output:
        if args.output.resolve() == path.resolve():
            raise InputError("import history output cannot overwrite the source history")
        _write_text(args.output, buffer.getvalue())
        print(f"Exported {len(rows)} provider import records to {args.output}.")
    else:
        sys.stdout.write(buffer.getvalue())
    return 0


def _import_snapshots(args: argparse.Namespace) -> int:
    rows = list_import_snapshots(args.output_dir, args.provider)
    output = StringIO()
    fields = ("provider", "snapshot_version", "import_id", "source_timestamp", "valid", "published",
              "validation_errors", "added_assignments", "removed_assignments", "changed_assignments")
    writer = csv.DictWriter(output, fieldnames=fields)
    writer.writeheader()
    writer.writerows(rows)
    if args.output:
        _write_text(args.output, output.getvalue())
    else:
        sys.stdout.write(output.getvalue())
    return 0


def _import_diff(args: argparse.Namespace) -> int:
    path = args.output_dir / "snapshots" / args.provider / f"{args.version:06d}" / "changes.csv"
    if not path.is_file():
        raise InputError(f"provider snapshot version {args.version} was not found for {args.provider}")
    if args.output and args.output.resolve() == path.resolve():
        raise InputError("import diff output cannot overwrite the snapshot source")
    content = path.read_text(encoding="utf-8-sig")
    if args.output:
        _write_text(args.output, content)
    else:
        sys.stdout.write(content)
    return 0


def _actions(args: argparse.Namespace) -> int:
    if args.action_command == "list":
        writer = csv.writer(sys.stdout)
        writer.writerow([
            "action_id", "finding_id", "status", "owner", "proposed_by", "approver",
            "proposed_on", "updated_on", "estimated_annual_savings_inr",
            "actual_annual_savings_inr", "variance_inr", "note",
        ])
        for action in list_actions(args.file):
            writer.writerow([
                action.action_id, action.finding_id, action.status, action.owner,
                action.proposed_by, action.approver, action.proposed_on, action.updated_on,
                f"{action.estimated_annual_savings_inr:.2f}",
                f"{action.actual_annual_savings_inr:.2f}" if action.actual_annual_savings_inr is not None else "",
                f"{action.variance_inr:.2f}" if action.variance_inr is not None else "", action.note,
            ])
        return 0
    if args.action_command == "propose":
        action_id = propose_action(
            args.findings, args.file, args.finding_id, owner=args.owner,
            proposed_by=args.proposed_by, note=args.note, proposed_on=args.proposed_on,
        )
        print(f"Proposed reclaim action {action_id}; approval is required before completion.")
        return 0
    if args.action_command in {"execute", "execute-batch"}:
        inputs = (args.findings, args.billing, args.file, args.execution_ledger)
        if args.execution_ledger.resolve() in {path.resolve() for path in inputs[:-1]}:
            raise ActionError("execution ledger cannot overwrite an action or input file")
        action_ids = args.action_id if args.action_command == "execute-batch" else [args.action_id]
        if len(set(action_ids)) != len(action_ids):
            raise ActionError("execution batch contains duplicate action IDs")
        plans = [build_execution_plan(args.file, args.findings, args.billing, action_id,
                                      provider=args.provider) for action_id in action_ids]
        validate_execution_batch(plans, args.file, actor=args.executed_by, policy_path=args.policy)
        for plan in plans:
            ensure_plan_available(plan, args.execution_ledger)
        operation_label = {
            "microsoft365": "remove",
            "google_workspace": "revoke",
            "github_copilot": "request cancellation of",
            "slack": "remove",
            "zoom": "convert to Basic",
        }[plan.provider]
        for plan in plans:
            print(f"Action {plan.action_id}: {plan.provider} would {operation_label} application "
                  f"{plan.application!r} from {plan.email}. Idempotency key: {plan.idempotency_key}.")
        if not args.execute:
            print("Preview only; no provider request was sent. Pass --execute to perform approved changes.")
            return 0
        connectors = {
            "microsoft365": Microsoft365Connector.from_environment,
            "google_workspace": GoogleWorkspaceConnector.from_environment,
            "github_copilot": GitHubCopilotConnector.from_environment,
            "slack": SlackConnector.from_environment,
            "zoom": ZoomConnector.from_environment,
        }
        connector = connectors[plans[0].provider]()
        for plan in plans:
            result = execute_plan(
                plan, args.execution_ledger, actor=args.executed_by,
                operation=lambda target: connector.remove_user_license(
                    target.provider_user_id, target.provider_license_id,
                ),
            )
            print(f"Provider execution recorded as {result} for {plan.action_id} in {args.execution_ledger}.")
        print("Verify refreshed billing data before recording actual savings with actions reclaimed.")
        return 0
    if args.action_command == "resolve-execution":
        resolve_execution(
            args.file, args.execution_ledger, args.action_id, provider=args.provider,
            resolved_as=args.resolved_as.replace("-", "_"), actor=args.resolved_by, note=args.note,
        )
        print(f"Recorded independent {args.resolved_as} reconciliation for action {args.action_id}.")
        return 0
    if args.action_command == "verify-provider":
        protected_outputs = {
            args.file.resolve(), args.execution_ledger.resolve(), args.findings.resolve(),
            args.billing.resolve(), args.verification_ledger.resolve(),
            (args.billing.parent / "import.json").resolve(),
        }
        if args.output.resolve() in protected_outputs:
            raise InputError("provider verification report cannot overwrite an input or verification ledger")
        records = verify_provider_reclaims(
            args.file, args.execution_ledger, args.findings, args.billing,
            args.verification_ledger, provider=args.provider,
        )
        _write_text(args.output, format_verifications(records))
        verified = sum(row.status == "verified_reclaimed" for row in records)
        follow_up = sum(row.status != "verified_reclaimed" for row in records)
        print(f"Verified {verified} reclaims from the {args.provider} snapshot; {follow_up} need follow-up. Report: {args.output}")
        return 0
    event = {"approve": "approved", "reject": "rejected", "reclaimed": "reclaimed"}[args.action_command]
    transition_action(
        args.file, args.action_id, event, actor=args.actor, note=args.note,
        actual_annual_savings_inr=getattr(args, "actual_annual_savings", None),
        occurred_on=args.occurred_on,
    )
    print(f"Recorded {event} for action {args.action_id}.")
    return 0


def _execution_recovery(args: argparse.Namespace) -> int:
    rows = list_recovery_queue(args.ledger)
    fields = ("idempotency_key", "action_id", "provider", "status", "actor", "occurred_at",
              "email", "application", "provider_user_id", "provider_license_id", "result")
    content = _csv_text(fields, rows)
    if args.output:
        if args.output.resolve() == args.ledger.resolve():
            raise InputError("execution recovery report cannot overwrite its ledger")
        _write_text(args.output, content)
    else:
        sys.stdout.write(content)
    print(f"{len(rows)} provider operation(s) need recovery reconciliation.", file=sys.stderr)
    return 0


def _focus_import(args: argparse.Namespace) -> int:
    if args.output.resolve() == args.input.resolve():
        raise InputError("FOCUS import output cannot overwrite its input")
    if args.config and args.output.resolve() == args.config.resolve():
        raise InputError("FOCUS import output cannot overwrite its configuration")
    _, currency = load_config(args.config)
    rows = load_focus_spend(
        args.input, currency=currency, cost_center_tag=args.cost_center_tag,
        contract_id_tag=args.contract_id_tag,
    )
    _write_text(args.output, format_focus_spend(rows, currency.rate_date))
    print(f"Normalized {len(rows)} FOCUS spend groups into {args.output}.")
    return 0


def _portfolio_inputs(args: argparse.Namespace):
    _, currency = load_config(args.config)
    return load_inputs(
        args.hr, args.usage, args.billing, currency=currency,
        contract_pricing_path=args.contract_pricing,
    )


def _portfolio_output(output: Path, inputs: tuple[Path | None, ...], content: str) -> None:
    resolved = output.resolve()
    if resolved in {path.resolve() for path in inputs if path is not None}:
        raise InputError("report output cannot overwrite an input file")
    _write_text(output, content)


def _reconcile(args: argparse.Namespace) -> int:
    inputs = _portfolio_inputs(args)
    rows = reconcile_focus(args.focus, inputs, tolerance_percent=args.tolerance_percent)
    source_paths = (args.hr, args.usage, args.billing, args.focus, args.contract_pricing, args.config)
    _portfolio_output(args.output, source_paths, format_reconciliation(rows))
    print(f"Reconciled {len(rows)} application/cost-center billing groups into {args.output}.")
    return 0


def _discover(args: argparse.Namespace) -> int:
    inputs = _portfolio_inputs(args)
    rows = discover_portfolio(args.inventory, inputs)
    source_paths = (args.hr, args.usage, args.billing, args.inventory, args.contract_pricing, args.config)
    _portfolio_output(args.output, source_paths, format_discovery(rows))
    unmanaged = sum("shadow_saas" in row.portfolio_status for row in rows)
    overlaps = sum("overlap_candidate" in row.portfolio_status for row in rows)
    print(f"Discovered {len(rows)} apps ({unmanaged} unmanaged, {overlaps} overlap candidates) in {args.output}.")
    return 0


def _forecast(args: argparse.Namespace) -> int:
    inputs = _portfolio_inputs(args)
    rows = forecast_renewals(
        inputs, price_increase_percent=args.price_increase_percent,
        seat_growth_percent=args.seat_growth_percent,
        seat_reduction_percent=args.seat_reduction_percent,
    )
    source_paths = (args.hr, args.usage, args.billing, args.contract_pricing, args.config)
    _portfolio_output(args.output, source_paths, format_forecast(rows))
    print(f"Forecast {len(rows)} active contracts into {args.output}.")
    return 0


def _prioritize(args: argparse.Namespace) -> int:
    protected = {args.findings.resolve()}
    protected.update(path.resolve() for path in (args.effort, args.outcomes) if path)
    if args.output.resolve() in protected:
        raise InputError("prioritization report cannot overwrite an input file")
    rows = rank_recommendations(args.findings, as_of=args.as_of, effort_path=args.effort,
                                outcomes_path=args.outcomes)
    fields = tuple(rows[0].keys()) if rows else (
        "rank", "finding_id", "application", "employee", "email", "owner", "estimated_annual_savings_inr",
        "realized_annual_savings_inr", "outcome_period", "confidence", "renewal_date", "days_to_renewal",
        "effort_hours", "savings_points", "confidence_points", "renewal_points", "effort_points",
        "priority_score", "ranking_reason",
    )
    _write_text(args.output, _csv_text(fields, rows))
    print(f"Ranked {len(rows)} recommendations in {args.output}.")
    return 0


def _history(args: argparse.Namespace) -> int:
    snapshots = list_snapshots(args.dir)
    if args.history_command == "list":
        if not snapshots:
            print(f"No analysis snapshots found in {args.dir}.")
            return 0
        for path, payload in snapshots:
            totals = payload["totals_inr"]
            print(
                f"{path.name}  as of {payload['as_of']}  findings={len(payload['findings'])}  "
                f"annual opportunity=₹{Decimal(totals['contract_adjusted_annual_opportunity']):,.2f}"
            )
        return 0

    def resolve(selector: str) -> dict:
        if selector == "latest":
            if not snapshots:
                raise InputError(f"No analysis snapshots found in {args.dir}")
            return snapshots[-1][1]
        path = Path(selector)
        if not path.is_absolute() and not path.exists():
            matches = [(p, payload) for p, payload in snapshots if p.name == selector or p.stem.startswith(selector)]
            if len(matches) != 1:
                raise InputError(f"Snapshot selector {selector!r} matched {len(matches)} files")
            return matches[0][1]
        return read_snapshot(path)

    comparison = compare_snapshots(resolve(args.baseline), resolve(args.current))
    if args.output_json:
        _write_text(args.output_json, json.dumps(comparison, indent=2) + "\n")
    print(f"Snapshot comparison: {comparison['baseline_as_of']} → {comparison['current_as_of']}")
    print(f"New findings: {len(comparison['added_finding_ids'])}")
    print(f"Resolved findings: {len(comparison['resolved_finding_ids'])}")
    print(f"Changed findings: {len(comparison['changed_findings'])}")
    print(f"Annual opportunity change: ₹{Decimal(comparison['contract_adjusted_annual_opportunity_delta_inr']):,.2f}")
    return 0


def _monitor(args: argparse.Namespace) -> int:
    current = read_snapshot(args.current)
    baseline = read_snapshot(args.baseline) if args.baseline else None
    anomalies = detect_anomalies(
        current, baseline=baseline, reconciliation_path=args.reconciliation,
        spend_change_threshold_percent=args.spend_change_threshold_percent,
        seat_change_threshold=args.seat_change_threshold,
        renewal_window_days=args.renewal_window_days,
    )
    inputs = {args.current.resolve()}
    if args.baseline:
        inputs.add(args.baseline.resolve())
    if args.reconciliation:
        inputs.add(args.reconciliation.resolve())
    if args.output.resolve() in inputs:
        raise InputError("monitor output cannot overwrite an input file")
    _write_text(args.output, format_anomalies(anomalies))
    counts = {severity: sum(row.severity == severity for row in anomalies) for severity in ("high", "medium", "low")}
    print(
        f"Detected {len(anomalies)} anomalies ({counts['high']} high, {counts['medium']} medium, "
        f"{counts['low']} low) in {args.output}."
    )
    return 0


def _notify(args: argparse.Namespace) -> int:
    if not args.webhook_url:
        raise InputError("provide --webhook-url or set SAAS_SENTRY_WEBHOOK_URL")
    if args.ledger.resolve() == args.alerts.resolve():
        raise InputError("alert delivery ledger cannot overwrite the alerts CSV")
    pending, delivered = deliver_alerts(
        args.alerts, args.ledger, webhook_url=args.webhook_url, send=args.send,
        retries=args.retries, max_attempts=args.max_attempts, base_delay=args.retry_delay,
    )
    if args.send:
        print(f"Delivered {delivered} new alerts; {pending - delivered} duplicate alerts skipped.")
    else:
        print(f"Preview: {pending} new alerts would be sent. Pass --send to deliver them.")
    return 0


def _alert_status(args: argparse.Namespace) -> int:
    for alert_id in args.retry_alert_id:
        retry_manual_alert(args.ledger, alert_id)
        print(f"Reset {alert_id} for an operator-requested retry.")
    records = list_delivery_records(args.ledger)
    content = StringIO()
    fields = ("alert_id", "status", "attempts", "last_attempt_at", "delivered_at", "destination", "last_error", "manual_follow_up")
    writer = csv.DictWriter(content, fieldnames=fields)
    writer.writeheader()
    for record in records:
        writer.writerow({field: record.get(field, "") for field in fields})
    manual = sum(bool(record.get("manual_follow_up")) for record in records)
    if args.output:
        _write_text(args.output, content.getvalue())
        print(f"Exported {len(records)} alert delivery records ({manual} need manual follow-up) to {args.output}.")
    else:
        sys.stdout.write(content.getvalue())
        print(f"Manual follow-up required: {manual}", file=sys.stderr)
    return 0


def _entitlements(args: argparse.Namespace) -> int:
    if args.output.resolve() in {args.billing.resolve(), args.contracts.resolve()}:
        raise InputError("entitlement report cannot overwrite an input file")
    rows = analyze_entitlements(args.contracts, args.billing)
    _write_text(args.output, format_entitlements(rows))
    overages = sum(row.overage_seats for row in rows)
    exposure = sum((row.estimated_annual_overage_inr for row in rows), Decimal("0"))
    print(f"Wrote {len(rows)} contract entitlement rows ({overages} overage seats; ₹{exposure:.2f}/year estimated).")
    return 0


def _import_health(args: argparse.Namespace) -> int:
    inputs = {args.hr.resolve(), args.usage.resolve(), args.billing.resolve()}
    if args.metadata:
        inputs.add(args.metadata.resolve())
    if args.output.resolve() in inputs:
        raise InputError("import health output cannot overwrite an input file")
    rows = build_import_health(
        args.hr, args.usage, args.billing, metadata_path=args.metadata,
        as_of=args.as_of, stale_after_days=args.stale_after_days,
    )
    _write_text(args.output, format_import_health(rows))
    statuses = {status: sum(row.status == status for row in rows) for status in ("healthy", "issues", "stale", "empty", "future_dated")}
    print(
        f"Wrote import health for {len(rows)} sources "
        f"({statuses['healthy']} healthy, {statuses['issues']} with issues, {statuses['stale']} stale)."
    )
    return 0


def _identity(args: argparse.Namespace) -> int:
    if args.identity_command == "import-entra":
        count = import_entra_identities(args.output)
        print(f"Imported {count} Entra ID identities into {args.output}.")
        return 0
    if args.identity_command == "import-scim":
        if not args.base_url:
            raise InputError("provide --base-url or set SAAS_SENTRY_SCIM_BASE_URL")
        count = import_scim_identities(args.base_url, args.output)
        print(f"Imported {count} SCIM identities into {args.output}.")
        return 0
    if args.output.resolve() in {args.hr.resolve(), args.identities.resolve()}:
        raise InputError("identity reconciliation output cannot overwrite an input")
    rows = reconcile_identities(args.hr, args.identities, mapping_rules_path=args.mapping_rules)
    _write_text(args.output, format_identity_matches(rows))
    findings = sum(row.match_status in {
        "terminated_with_access", "terminated_active_account", "active_hr_deprovisioned",
        "identity_conflict", "identity_without_hr",
    } for row in rows)
    print(f"Reconciled {len(rows)} identities; {findings} require review. Report: {args.output}")
    return 0


def _usage_import(args: argparse.Namespace) -> int:
    count = (import_microsoft365_usage(args.output, period=args.period)
             if args.usage_provider == "microsoft365" else
             import_atlassian_usage(args.output, args.identity_map))
    print(f"Imported usage telemetry for {count} provider user/application rows into {args.output}.")
    return 0


def _contracts(args: argparse.Namespace) -> int:
    if args.contracts_command == "record":
        version = record_contract_version(
            args.ledger, contract_id=args.contract_id, vendor=args.vendor, owner=args.owner,
            applications=args.application, effective_date=args.effective_date,
            renewal_date=args.renewal_date, notice_days=args.notice_days,
            annual_commitment_inr=args.annual_commitment_inr, currency=args.currency,
            evidence_type=args.evidence_type, evidence_ref=args.evidence_ref,
            recorded_by=args.recorded_by, note=args.note, recorded_on=args.on,
        )
        print(f"Recorded contract {args.contract_id} version {version}; a separate approval is required.")
        return 0
    if args.contracts_command == "approve":
        approve_contract_version(
            args.ledger, args.contract_id, approved_by=args.approved_by,
            note=args.note, approved_on=args.on, version=args.version,
        )
        version = args.version or max(
            row.version for row in list_contract_versions(args.ledger)
            if row.contract_id.casefold() == args.contract_id.casefold() and row.event == "approved"
        )
        print(f"Approved contract {args.contract_id} version {version}.")
        return 0
    if args.contracts_command == "list":
        sys.stdout.write(format_contract_versions(list_contract_versions(args.ledger)))
        return 0
    if args.output.resolve() in {args.ledger.resolve(), args.invoice.resolve()}:
        raise InputError("contract invoice report cannot overwrite an input")
    rows = reconcile_contract_invoices(
        args.ledger, args.invoice, as_of=args.as_of, tolerance_percent=args.tolerance_percent,
    )
    _write_text(args.output, format_contract_invoice_checks(rows))
    review = sum(row.invoice_status != "within_tolerance" or row.renewal_status == "notice_due" for row in rows)
    print(f"Reconciled {len(rows)} contract versions; {review} need invoice or renewal review. Report: {args.output}")
    return 0


def _ledger(args: argparse.Namespace) -> int:
    if args.ledger_command == "verify":
        result = verify_database(args.database)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["valid"] else 1
    if args.ledger_command == "backup":
        backup_database(args.database, args.output)
        print(f"Created consistent SQLite backup at {args.output}.")
        return 0
    if args.ledger_command == "restore":
        if args.preview:
            print(json.dumps(preview_restore(args.backup, args.database), ensure_ascii=False, indent=2))
            return 0
        restore_database(args.backup, args.database)
        print(f"Restored SQLite backup to {args.database}.")
        return 0
    count = migrate_csv_ledger(args.source, args.database, args.kind)
    print(f"Migrated {count} {args.kind} events from {args.source} to {args.database}.")
    return 0


def _tenant_db(args: argparse.Namespace) -> int:
    if args.tenant_db_command == "migrate":
        version = migrate_postgres(args.database_url)
        print(f"PostgreSQL tenant event schema is current at version {version}.")
        return 0
    if args.tenant_db_command == "append":
        try:
            payload = json.loads(args.payload.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise InputError(f"cannot read valid JSON payload from {args.payload}") from exc
        event_id = append_tenant_event(args.tenant_id, args.event_type, args.subject_id,
                                       payload, database_url=args.database_url)
        print(f"Appended tenant event {event_id} for {args.tenant_id}.")
        return 0
    rows = list_tenant_events(args.tenant_id, event_type=args.event_type,
                              limit=args.limit, database_url=args.database_url)
    sys.stdout.write(json.dumps(rows, ensure_ascii=False, indent=2) + "\n")
    return 0


def _reassign(args: argparse.Namespace) -> int:
    inputs = (args.hr, args.usage, args.billing, args.findings, args.demand, args.config)
    if args.output.resolve() in {path.resolve() for path in inputs if path is not None}:
        raise InputError("reassignment report cannot overwrite an input")
    _, currency = load_config(args.config)
    rows = plan_reassignments(
        hr_path=args.hr, usage_path=args.usage, billing_path=args.billing,
        findings_path=args.findings, demand_path=args.demand, currency=currency,
    )
    _write_text(args.output, format_reassignments(rows))
    matched = sum(row.status == "proposed" for row in rows)
    print(f"Proposed {matched} seat reassignments; no provider changes were made. Report: {args.output}")
    return 0


def _reassignment_workflow(args: argparse.Namespace) -> int:
    if args.reassignment_command == "stage":
        count = stage_plan(args.plan, args.ledger, actor=args.staged_by, on=args.on)
        print(f"Staged {count} proposed transfers in {args.ledger}; no provider accounts were changed.")
        return 0
    if args.reassignment_command == "list":
        writer = csv.DictWriter(sys.stdout, fieldnames=["finding_id", "application", "contract_id", "from_email", "to_email", "status", "actor", "on", "evidence_ref", "note"])
        writer.writeheader()
        writer.writerows(list_states(args.ledger))
        return 0
    if args.reassignment_command == "execute":
        plan = build_transfer_plan(args.ledger, args.billing, args.finding_id, provider=args.provider)
        target_user_id = ""
        if args.provider == "github_copilot":
            if args.identity_map is None:
                raise InputError("GitHub Copilot transfer requires --identity-map with email,login columns")
            with args.identity_map.open("r", encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
            matches = [row for row in rows if row.get("email", "").casefold() == plan.target_email.casefold()]
            if len(matches) != 1 or not matches[0].get("login", "").strip():
                raise InputError("Identity map must resolve the target email to exactly one GitHub login")
            target_user_id = matches[0]["login"].strip()
        print(json.dumps({
            "mode": "execute" if args.execute else "preview", "finding_id": plan.finding_id,
            "provider": plan.provider, "application": plan.application, "contract_id": plan.contract_id,
            "source_email": plan.source_email, "target_email": plan.target_email,
            "target_provider_user_id": target_user_id,
            "license_id": plan.license_id, "idempotency_key": plan.idempotency_key,
        }, indent=2))
        if not args.execute:
            print("Preview only. Re-run with --execute to call the provider API.")
            return 0
        state = next(item for item in list_states(args.ledger) if item["finding_id"] == args.finding_id)
        if state.get("actor", "").casefold() == args.actor.casefold():
            raise InputError("Transfer executor must differ from the approver")
        result = execute_transfer(
            plan, args.transfer_ledger, actor=args.actor,
            operation=lambda item: transfer_provider_license(
                item.provider, item.source_user_id, item.target_email, item.license_id,
                target_user_id=target_user_id,
            ),
        )
        transition_reassignment(args.ledger, args.finding_id, "completed", actor=args.actor,
                                evidence_ref=f"provider-transfer:{plan.idempotency_key}")
        print(f"Provider transfer requested and recorded: {result}. Import a fresh provider snapshot, then run reassignment verify.")
        return 0
    if args.reassignment_command == "verify":
        records = verify_transfer_snapshot(args.transfer_ledger, args.billing, provider=args.provider)
        for item in records:
            print(json.dumps(item.__dict__ | {"imported_at": item.imported_at}, default=str))
        print(f"Verified {len(records)} transfer record(s) against {args.billing}.")
        return 0
    target_state = {"approve": "approved", "reject": "rejected", "complete": "completed"}[args.reassignment_command]
    transition_reassignment(
        args.ledger, args.finding_id, target_state,
        actor=args.actor, evidence_ref=args.evidence_ref, note=args.note, on=args.on,
    )
    print(f"Recorded {target_state} transfer state for {args.finding_id}.")
    return 0


def _procurement(args: argparse.Namespace) -> int:
    if args.output.resolve() in {args.input.resolve(), args.config.resolve() if args.config else None}:
        raise InputError("normalized procurement output cannot overwrite an input")
    _, currency = load_config(args.config)
    rows = normalize_procurement_csv(args.input, system=args.system, currency=currency)
    _write_text(args.output, format_procurement(rows))
    print(f"Normalized {len(rows)} invoice lines from {args.system} into {args.output}.")
    return 0


def _renewals(args: argparse.Namespace) -> int:
    if args.renewals_command == "create":
        if args.contracts.resolve() == args.ledger.resolve():
            raise InputError("renewal workflow ledger must be separate from the contract evidence ledger")
        count = create_renewal_campaign(
            args.contracts, args.ledger, as_of=args.as_of,
            horizon_days=args.horizon_days, created_by=args.created_by,
        )
        print(f"Created {count} renewal campaigns in {args.ledger}.")
        return 0
    if args.renewals_command == "decide":
        record_owner_decision(
            args.ledger, args.contract_id, args.version, decision=args.decision,
            decided_by=args.decided_by, evidence_ref=args.evidence_ref,
            note=args.note, on=args.on,
        )
        print(f"Recorded {args.decision} recommendation for {args.contract_id} version {args.version}.")
        return 0
    if args.renewals_command == "approve":
        record_budget_approval(
            args.ledger, args.contract_id, args.version, status=args.status,
            approved_by=args.approved_by, evidence_ref=args.evidence_ref,
            note=args.note, on=args.on,
        )
        print(f"Recorded budget {args.status} for {args.contract_id} version {args.version}.")
        return 0
    if args.renewals_command == "remind":
        if args.send and not args.webhook_url:
            raise InputError("--send requires --webhook-url")
        try:
            windows = tuple(int(value.strip()) for value in args.windows.split(",") if value.strip())
        except ValueError as exc:
            raise InputError("--windows must be comma-separated positive day counts") from exc
        if not windows or any(window < 1 for window in windows):
            raise InputError("--windows must be comma-separated positive day counts")
        if args.contracts.resolve() == args.ledger.resolve():
            raise InputError("renewal workflow ledger must be separate from the contract evidence ledger")
        potential: dict[str, str] = {}
        if args.outcomes:
            with args.outcomes.open("r", encoding="utf-8-sig", newline="") as handle:
                reader = csv.DictReader(handle)
                if not {"contract_id", "renewal_commitment_change_inr"}.issubset(reader.fieldnames or []):
                    raise InputError("outcomes CSV must include contract_id and renewal_commitment_change_inr")
                for row in reader:
                    key = " ".join((row.get("contract_id") or "").casefold().split())
                    try:
                        amount = Decimal(row.get("renewal_commitment_change_inr") or "0")
                    except InvalidOperation as exc:
                        raise InputError("outcomes renewal commitment changes must be numeric") from exc
                    if not amount.is_finite():
                        raise InputError("outcomes renewal commitment changes must be finite")
                    potential[key] = str(Decimal(potential.get(key, "0")) + amount)
        potential = {contract_id: str(max(Decimal("0"), Decimal(amount)))
                     for contract_id, amount in potential.items()}
        outputs = {args.output.resolve(), args.contracts.resolve(), args.ledger.resolve()}
        if args.outcomes:
            outputs.add(args.outcomes.resolve())
        if len(outputs) != 3 + int(args.outcomes is not None):
            raise InputError("renewal reminder output cannot overwrite an input file")
        alerts_path = args.alerts_output or args.output.with_name(args.output.stem + "-alerts.csv")
        if alerts_path.resolve() in outputs:
            raise InputError("renewal alerts output cannot overwrite an input file")
        if alerts_path.resolve() == args.output.resolve():
            raise InputError("renewal reminders and alert CSVs must use different output files")
        create_renewal_campaign(args.contracts, args.ledger, as_of=args.as_of,
                                horizon_days=max(windows), created_by="saas-sentry-reminder")
        rows = build_renewal_reminders(args.ledger, as_of=args.as_of, windows=windows,
                                       potential_savings=potential)
        _write_text(args.output, format_renewal_reminders(rows))
        _write_text(alerts_path, format_renewal_alerts(rows))
        print(f"Generated {len(rows)} owner renewal reminders in {args.output} and alerts in {alerts_path}.")
        if args.webhook_url:
            pending, delivered = deliver_alerts(
                alerts_path, args.delivery_ledger, webhook_url=args.webhook_url, send=args.send,
            )
            print(f"Renewal webhook alerts: {pending} pending, {delivered} delivered.")
        return 0
    rows = list_renewals(args.ledger, as_of=args.as_of)
    content = format_renewals(rows)
    if args.output:
        if args.output.resolve() == args.ledger.resolve():
            raise InputError("renewal export cannot overwrite its event ledger")
        _write_text(args.output, content)
        print(f"Exported {len(rows)} renewal campaigns to {args.output}.")
    else:
        sys.stdout.write(content)
    overdue = sum(row.status == "overdue_owner_decision" for row in rows)
    if overdue:
        print(f"{overdue} renewal owner decisions are overdue.", file=sys.stderr)
    return 0


def _exceptions(args: argparse.Namespace) -> int:
    if args.exceptions_command == "request":
        exception_id = request_exception(
            args.ledger, employee_id=args.employee_id, email=args.email,
            application=args.application, reason=args.reason, requested_by=args.requested_by,
            expires_on=args.expires_on, evidence_ref=args.evidence_ref,
            note=args.note, on=args.on,
        )
        print(f"Requested exception {exception_id}; a different approver must approve it before it affects analysis.")
        return 0
    if args.exceptions_command == "approve":
        approve_exception(
            args.ledger, args.exception_id, approved_by=args.approved_by,
            evidence_ref=args.evidence_ref, note=args.note, on=args.on,
        )
        print(f"Approved exception {args.exception_id} through its configured expiration date.")
        return 0
    if args.exceptions_command == "revoke":
        revoke_exception(args.ledger, args.exception_id, revoked_by=args.revoked_by, note=args.note, on=args.on)
        print(f"Revoked exception {args.exception_id}.")
        return 0
    content = format_exceptions(list_exceptions(args.ledger, as_of=args.as_of))
    if args.output:
        if args.output.resolve() == args.ledger.resolve():
            raise InputError("exception export cannot overwrite its event ledger")
        _write_text(args.output, content)
        print(f"Exported exception status to {args.output}.")
    else:
        sys.stdout.write(content)
    return 0


def _dashboard(args: argparse.Namespace) -> int:
    if not 1 <= args.port <= 65535:
        raise InputError("dashboard port must be between 1 and 65535")
    options = {
        "hr": args.hr, "usage": args.usage, "billing": args.billing,
        "contract_pricing": args.contract_pricing, "config": args.config,
        "review_file": args.review_file, "exceptions": args.exceptions, "as_of": args.as_of,
        "campaign_ledger": args.campaign_ledger,
        "schedule_db": args.schedule_db, "schedule_output_dir": args.schedule_output_dir,
        "outcomes_actions": args.outcomes_actions, "outcomes_findings": args.outcomes_findings,
        "invoice_baseline": args.invoice_baseline, "invoice_current": args.invoice_current,
        "contracts_ledger": args.contracts_ledger, "renewals_ledger": args.renewals_ledger,
        "hr_identities": args.hr_identities, "directory_identities": args.directory_identities,
        "identity_corrections": args.identity_corrections,
        "tier_actions": args.tier_actions,
        "attribution_reviews": args.attribution_reviews,
    }
    users = load_dashboard_users(args.users_env)
    server = create_server(args.host, args.port, options, users=users)
    access_mode = "authenticated" if users or os.environ.get("SAAS_SENTRY_SSO_MODE") else "loopback read-only"
    print(f"SaaS Sentry {access_mode} dashboard: http://{args.host}:{server.server_port}/ (Ctrl-C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Dashboard stopped.")
    finally:
        server.server_close()
    return 0


def _tier_optimize(args: argparse.Namespace) -> int:
    inputs = {args.usage.resolve(), args.billing.resolve(), args.tiers.resolve()}
    if args.output.resolve() in inputs:
        raise InputError("tier recommendation output cannot overwrite an input")
    rows = recommend_downgrades(args.usage, args.billing, args.tiers, as_of=args.as_of)
    _write_text(args.output, format_recommendations(rows))
    staged = stage_recommendations(rows, args.ledger, actor=args.actor) if args.ledger else 0
    savings = sum((row.annual_savings_inr for row in rows), Decimal("0"))
    print(f"Wrote {len(rows)} tier downgrade recommendations (₹{savings:.2f}/year); staged {staged} new actions.")
    return 0


def _tier_actions(args: argparse.Namespace) -> int:
    if args.tier_action_command == "list":
        rows = list_tier_actions(args.ledger)
        output = StringIO()
        fields = list(rows[0]) if rows else ["action_id", "status"]
        writer = csv.DictWriter(output, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
        sys.stdout.write(output.getvalue())
        return 0
    command = args.tier_action_command
    if command == "reject":
        command = "rejected"
    if command == "execute":
        result = transition_tier_action(
            args.ledger, args.action_id, command, actor=args.actor,
            operation=lambda state: change_provider_license_tier(
                state["provider"], state["provider_user_id"], state.get("provider_license_id", ""),
                state["current_provider_tier_id"], state["recommended_provider_tier_id"],
            ),
        )
    else:
        result = transition_tier_action(args.ledger, args.action_id, command, actor=args.actor)
    print(f"Tier action {args.action_id}: {result['status']} ({result.get('result', '')})")
    return 0


def _realization(args: argparse.Namespace) -> int:
    if args.output.resolve() in {args.actions.resolve(), args.findings.resolve()}:
        raise InputError("savings realization output cannot overwrite an input file")
    rows = build_realization_report(args.actions, args.findings)
    _write_text(args.output, format_realization_report(rows))
    overall = next((row for row in rows if row.scope_type == "overall"), None)
    if not overall:
        print(f"Wrote an empty savings realization report to {args.output}.")
    else:
        rate = f"{overall.realization_percent:.2f}%" if overall.realization_percent is not None else "n/a"
        print(
            f"Wrote savings realization: {overall.reclaimed_count} reclaimed actions, "
            f"₹{overall.actual_annual_inr:.2f}/year actual vs ₹{overall.estimated_reclaimed_annual_inr:.2f}/year "
            f"estimated ({rate} realization)."
        )
    return 0


def _verify_savings(args: argparse.Namespace) -> int:
    inputs = {
        args.actions.resolve(), args.findings.resolve(),
        args.baseline_invoice.resolve(), args.current_invoice.resolve(),
    }
    if args.output.resolve() in inputs:
        raise InputError("invoice verification output cannot overwrite an input file")
    rows = verify_invoice_savings(
        args.actions, args.findings, args.baseline_invoice, args.current_invoice,
        minimum_realization_percent=args.minimum_realization_percent,
    )
    _write_text(args.output, format_invoice_verification(rows))
    verified = sum(row.status == "verified" for row in rows)
    print(f"Wrote invoice verification for {len(rows)} reclaimed application/cost-center groups ({verified} verified).")
    return 0


def _savings_outcomes(args: argparse.Namespace) -> int:
    inputs = {args.actions.resolve(), args.findings.resolve(), args.baseline_invoice.resolve(),
              args.current_invoice.resolve()}
    inputs.update(path.resolve() for path in (args.contracts_ledger, args.renewals_ledger) if path is not None)
    if args.output.resolve() in inputs:
        raise InputError("savings outcomes output cannot overwrite an input file")
    rows = build_savings_outcomes(
        args.actions, args.findings, args.baseline_invoice, args.current_invoice,
        contracts_path=args.contracts_ledger, renewals_path=args.renewals_ledger,
    )
    _write_text(args.output, format_savings_outcomes(rows))
    print(f"Wrote {len(rows)} savings outcomes for the invoice period to {args.output}.")
    return 0


def _savings_attribution(args: argparse.Namespace) -> int:
    inputs = {args.actions.resolve(), args.findings.resolve(), args.baseline_invoice.resolve(),
              args.current_invoice.resolve()}
    if getattr(args, "reviews_ledger", None):
        inputs.add(args.reviews_ledger.resolve())
    if args.output.resolve() in inputs:
        raise InputError("savings attribution output cannot overwrite an input file")
    rows = attribute_savings(args.actions, args.findings, args.baseline_invoice, args.current_invoice,
                             reviews_path=getattr(args, "reviews_ledger", None))
    _write_text(args.output, format_attributions(rows))
    verified = sum(row.savings_verified for row in rows)
    print(f"Wrote {len(rows)} action-level attributions ({verified} verified) to {args.output}.")
    return 0


def _savings_review(args: argparse.Namespace) -> int:
    event = record_attribution_review(
        args.ledger, action_id=args.action_id, period=args.period, decision=args.decision,
        reviewed_by=args.reviewed_by, note=args.note,
        corrected_observed_annual_inr=args.corrected_observed_annual,
        invoice_refs=args.invoice_refs,
    )
    print(f"Recorded {event['decision']} attribution review for {event['action_id']} in {event['period']}.")
    return 0


def _tier_savings(args: argparse.Namespace) -> int:
    inputs = {args.actions.resolve(), args.baseline_invoice.resolve(), args.current_invoice.resolve()}
    inputs.update(path.resolve() for path in (args.contracts_ledger, args.renewals_ledger) if path is not None)
    if args.output.resolve() in inputs:
        raise InputError("tier savings output cannot overwrite an input file")
    rows = attribute_tier_savings(
        args.actions, args.baseline_invoice, args.current_invoice,
        contracts_path=args.contracts_ledger, renewals_path=args.renewals_ledger,
    )
    _write_text(args.output, format_tier_attributions(rows))
    verified = sum(row.savings_verified for row in rows)
    print(f"Wrote {len(rows)} tier savings attributions ({verified} verified) to {args.output}.")
    return 0


def _access_review(args: argparse.Namespace) -> int:
    if args.access_review_command == "create":
        if args.findings.resolve() == args.ledger.resolve():
            raise InputError("access-review ledger cannot overwrite findings")
        campaign_id, count = create_campaign(
            args.findings, args.ledger, due_on=args.due_on, created_by=args.created_by,
            default_owner=args.default_owner, owner_map_path=args.owner_map,
            campaign_id=args.campaign_id,
        )
        print(f"Created access review campaign {campaign_id} with {count} assignments due {args.due_on}.")
        return 0
    if args.access_review_command == "list":
        sys.stdout.write(format_campaign_items(
            list_campaign_items(args.ledger, campaign_id=args.campaign_id, as_of=args.as_of),
        ))
        return 0
    if args.access_review_command == "reminders":
        rows = generate_reminders(
            args.ledger, args.output, as_of=args.as_of, within_days=args.within_days,
            minimum_gap_days=args.minimum_gap_days,
        )
        print(f"Wrote {len(rows)} owner reminders to {args.output}.")
        return 0
    if args.access_review_command == "deliver-reminders":
        if not args.webhook_url:
            raise InputError("provide --webhook-url or set SAAS_SENTRY_REVIEW_WEBHOOK_URL")
        if args.ledger.resolve() == args.reminders.resolve():
            raise InputError("reminder delivery ledger cannot overwrite the reminders CSV")
        pending, delivered, failed = deliver_review_reminders(
            args.reminders, args.ledger, webhook_url=args.webhook_url, send=args.send,
        )
        if args.send:
            print(f"Delivered {delivered} reminders; {failed} failed and can be retried.")
            return 1 if failed else 0
        print(f"Preview: {pending} reminders for owners would be sent. Pass --send to deliver them.")
        return 0
    if args.reviews.resolve() == args.ledger.resolve():
        raise InputError("review decisions and campaign events require separate ledger files")
    decide_campaign_item(
        args.ledger, args.reviews, args.campaign_id, args.finding_id, args.decision,
        reviewed_by=args.reviewed_by, note=args.note, decided_on=args.on,
    )
    print(f"Recorded {args.decision} for {args.finding_id} in campaign {args.campaign_id}.")
    return 0


def _contract_model(args: argparse.Namespace) -> int:
    inputs = {args.billing.resolve(), args.contracts.resolve(), args.contract_pricing.resolve(), args.changes.resolve()}
    if args.config:
        inputs.add(args.config.resolve())
    if args.output.resolve() in inputs:
        raise InputError("contract model output cannot overwrite an input file")
    _, currency = load_config(args.config)
    rows = model_contract_period(
        args.billing, args.contracts, args.contract_pricing, args.changes,
        args.period_start, args.period_end, currency=currency,
    )
    _write_text(args.output, format_contract_model(rows))
    print(f"Modeled {len(rows)} contracts for {args.period_start} through {args.period_end} (exclusive).")
    return 0


def _next_scheduled_at(args: argparse.Namespace) -> datetime | None:
    schedule_time = getattr(args, "schedule_time", None)
    zone = getattr(args, "timezone", "UTC")
    if schedule_time:
        try:
            return next_run(datetime.now(timezone.utc), schedule_time, zone)
        except ValueError as exc:
            raise InputError(str(exc)) from exc
    every_hours = getattr(args, "every_hours", 24.0)
    if not math.isfinite(every_hours) or every_hours <= 0:
        raise InputError("--every-hours must be greater than zero")
    return datetime.now(timezone.utc) + timedelta(hours=every_hours)


def _failure_alert(args: argparse.Namespace, output_dir: Path, *, job: str, error: Exception) -> None:
    failure_log = output_dir / "schedule-failures.csv"
    exists = failure_log.exists() and failure_log.stat().st_size > 0
    output_dir.mkdir(parents=True, exist_ok=True)
    with failure_log.open("a", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=("occurred_at", "job", "error_type", "message"))
        if not exists:
            writer.writeheader()
        writer.writerow({
            "occurred_at": datetime.now(timezone.utc).isoformat(),
            "job": job,
            "error_type": type(error).__name__,
            "message": str(error).replace("\r", " ").replace("\n", " ")[:500],
        })
    webhook = getattr(args, "alerts_webhook_url", "")
    if not webhook:
        return
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    alert_path = output_dir / f"schedule-failure-{stamp}.csv"
    _write_text(alert_path, format_anomalies(({
        "severity": "critical", "kind": "scheduled_run_failed", "scope": job,
        "baseline_value": "", "current_value": "failed", "change": "",
        "summary": f"Scheduled {job} failed after retries: {type(error).__name__}: {str(error)[:240]}",
    },)))
    try:
        pending, delivered = deliver_alerts(
            alert_path, output_dir / "schedule-alert-deliveries.csv",
            webhook_url=webhook, send=bool(getattr(args, "send_alerts", False)),
        )
        print(f"Schedule failure alert: {delivered} sent; {pending - delivered} pending.")
    except InputError as delivery_error:
        print(f"Schedule failure alert delivery error: {delivery_error}", file=sys.stderr)


def _run_scheduled(args: argparse.Namespace, operation, *, job: str, output_dir: Path) -> None:
    retries = getattr(args, "retries", 2)
    delay = getattr(args, "retry_delay", 5.0)
    if delay < 0 or not math.isfinite(delay):
        raise InputError("--retry-delay must be finite and non-negative")
    started = datetime.now(timezone.utc)
    attempts = 0

    def counted_operation():
        nonlocal attempts
        attempts += 1
        return operation()

    try:
        run_with_retry(counted_operation, retries=retries, base_delay=delay)
    except Exception as exc:
        next_at = None if getattr(args, "once", False) else _next_scheduled_at(args)
        health_path = getattr(args, "health_file", None) or output_dir / "schedule-health.json"
        write_health(
            health_path, status="failed", attempts=attempts,
            timezone_name=getattr(args, "timezone", "UTC"), last_started_at=started,
            next_scheduled_at=next_at, error=f"{type(exc).__name__}: {exc}",
        )
        _failure_alert(args, output_dir, job=job, error=exc)
        if getattr(args, "once", False):
            raise InputError(f"Scheduled {job} failed after {attempts} attempt(s): {exc}") from exc
        print(f"Scheduled {job} failed after {attempts} attempt(s): {exc}", file=sys.stderr)
    else:
        next_at = None if getattr(args, "once", False) else _next_scheduled_at(args)
        health_path = getattr(args, "health_file", None) or output_dir / "schedule-health.json"
        write_health(
            health_path, status="healthy", attempts=attempts,
            timezone_name=getattr(args, "timezone", "UTC"), last_started_at=started,
            next_scheduled_at=next_at,
        )


def _sleep_until(args: argparse.Namespace) -> None:
    target = _next_scheduled_at(args)
    if target is None:
        return
    schedule_time = getattr(args, "schedule_time", None)
    if schedule_time:
        print(f"Next run at {target.isoformat()} ({args.timezone}). Stop with Ctrl-C.")
    else:
        print(f"Next scheduled run in {args.every_hours:g} hours. Stop with Ctrl-C.")
    time.sleep(max(0.0, (target - datetime.now(timezone.utc)).total_seconds()))


def _watch(args: argparse.Namespace) -> int:
    _next_scheduled_at(args)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    while True:
        def cycle():
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            args.output_csv = args.output_dir / f"findings-{stamp}.csv"
            args.quality_csv = args.output_dir / f"quality-{stamp}.csv"
            args.output_json = args.output_dir / f"report-{stamp}.json"
            args.output_html = args.output_dir / f"report-{stamp}.html"
            args.showback_csv = args.output_dir / f"showback-{stamp}.csv"
            args.renewals_csv = args.output_dir / f"renewals-{stamp}.csv"
            args.snapshot_dir = args.output_dir / "snapshots"
            args.as_of = None
            _analyze(args)
            if args.alerts_webhook_url:
                snapshots = list_snapshots(args.snapshot_dir)
                current = snapshots[-1][1] if snapshots else None
                baseline = snapshots[-2][1] if len(snapshots) > 1 else None
                anomalies = detect_anomalies(current, baseline=baseline) if current else ()
                alerts_path = args.output_dir / f"alerts-{stamp}.csv"
                _write_text(alerts_path, format_anomalies(anomalies))
                pending, delivered = deliver_alerts(
                    alerts_path, args.output_dir / "alert-deliveries.csv",
                    webhook_url=args.alerts_webhook_url, send=args.send_alerts,
                )
                print(f"Scheduled alert delivery: {delivered} sent; {pending - delivered} pending or already delivered.")
        _run_scheduled(args, cycle, job="report", output_dir=args.output_dir)
        if args.once:
            return 0
        _sleep_until(args)


def _sync_once(args: argparse.Namespace) -> tuple[int, int]:
    args.output_dir.mkdir(parents=True, exist_ok=True)
    if args.provider == "microsoft365":
        provider_name = "microsoft365"
        operation = lambda stage: Microsoft365Connector.from_environment().import_exports(args.pricing, stage)
    elif args.provider == "google-workspace":
        provider_name = "google_workspace"
        operation = lambda stage: GoogleWorkspaceConnector.from_environment().import_exports(
            args.pricing, stage, customer=args.customer,
        )
    elif args.provider == "slack":
        provider_name = "slack"
        operation = lambda stage: SlackConnector.from_environment().import_exports(
            args.pricing, stage, lookback_days=args.lookback_days, team_id=args.team_id,
        )
    elif args.provider == "github-copilot":
        if not args.organization or not args.identity_map:
            raise InputError("github-copilot sync requires --organization and --identity-map")
        provider_name = "github_copilot"
        operation = lambda stage: GitHubCopilotConnector.from_environment().import_exports(
            args.organization, args.pricing, args.identity_map, stage,
        )
    elif args.provider == "zoom":
        provider_name = "zoom"
        operation = lambda stage: ZoomConnector.from_environment().import_exports(args.pricing, stage)
    else:
        raise InputError(f"unsupported sync provider {args.provider!r}")
    imported = run_staged_import(provider_name, args.output_dir, operation)

    tier_actions = getattr(args, "tier_action_ledger", None)
    if tier_actions:
        tier_verifications = getattr(args, "tier_verification_ledger", None) or (
            args.output_dir / "tier-verification-events.csv"
        )
        records = verify_tier_import(tier_actions, args.output_dir / "billing.csv", tier_verifications)
        report_path = args.output_dir / "reports" / "latest-tier-verification.csv"
        _write_text(report_path, _csv_text(TIER_DRIFT_FIELDS, records))
        follow_up = sum(record["status"] != "tier_verified" for record in records)
        print(f"Tier import verification: {len(records) - follow_up} verified, {follow_up} need follow-up. Report: {report_path}")

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    report_dir = args.output_dir / "reports" / stamp
    report_args = argparse.Namespace(
        hr=args.hr, usage=args.output_dir / "usage.csv", billing=args.output_dir / "billing.csv",
        contract_pricing=args.contract_pricing, config=args.config, stale_days=None,
        cost_threshold=None, low_usage_threshold=None, low_active_day_ratio=None,
        low_features_used_threshold=None, usage_window_days=None, as_of=None,
        review_file=args.review_file, exceptions=getattr(args, "exceptions", None), output_csv=report_dir / "findings.csv",
        quality_csv=report_dir / "quality.csv", output_json=report_dir / "report.json",
        output_html=report_dir / "report.html", showback_csv=report_dir / "showback.csv",
        renewals_csv=report_dir / "renewals.csv", snapshot_dir=args.output_dir / "snapshots",
    )
    _analyze(report_args)
    action_ledger = getattr(args, "action_ledger", None)
    execution_ledger = getattr(args, "execution_ledger", None)
    if action_ledger and execution_ledger:
        provider_names = {
            "microsoft365": "microsoft365", "google-workspace": "google_workspace",
            "github-copilot": "github_copilot", "slack": "slack", "zoom": "zoom",
        }
        verification_ledger = getattr(args, "verification_ledger", None) or (
            args.output_dir / "reclaim-verification-events.csv"
        )
        verification_output = report_dir / "reclaim-verification.csv"
        records = verify_provider_reclaims(
            action_ledger, execution_ledger, None,
            args.output_dir / "billing.csv", verification_ledger,
            provider=provider_names[args.provider],
        )
        _write_text(verification_output, format_verifications(records))
        verified = sum(row.status == "verified_reclaimed" for row in records)
        follow_up = sum(row.status != "verified_reclaimed" for row in records)
        print(
            f"Provider reclaim verification: {verified} verified, {follow_up} need follow-up. "
            f"Report: {verification_output}"
        )
    return imported


def _sync(args: argparse.Namespace) -> int:
    _next_scheduled_at(args)
    protected = {args.hr.resolve(), args.pricing.resolve()}
    for path in (args.contract_pricing, args.config, args.review_file, args.exceptions, args.identity_map):
        if path:
            protected.add(path.resolve())
    if args.output_dir.resolve() in protected:
        raise InputError("sync output directory cannot be an input file path")
    action_ledger = getattr(args, "action_ledger", None)
    execution_ledger = getattr(args, "execution_ledger", None)
    if bool(action_ledger) != bool(execution_ledger):
        raise InputError("--action-ledger and --execution-ledger must be provided together")
    if getattr(args, "verification_ledger", None) and not action_ledger:
        raise InputError("--verification-ledger requires --action-ledger and --execution-ledger")
    tier_action_ledger = getattr(args, "tier_action_ledger", None)
    tier_verification_ledger = getattr(args, "tier_verification_ledger", None)
    if tier_verification_ledger and not tier_action_ledger:
        raise InputError("--tier-verification-ledger requires --tier-action-ledger")
    while True:
        def cycle():
            users, assignments = _sync_once(args)
            print(f"Synced {args.provider}: {users} users and {assignments} license assignments.")
        _run_scheduled(args, cycle, job=f"{args.provider} import and report", output_dir=args.output_dir)
        if args.once:
            return 0
        _sleep_until(args)


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        if args.command == "analyze":
            return _analyze(args)
        if args.command == "review":
            return _review(args)
        if args.command == "connect":
            return _connect(args)
        if args.command == "import-history":
            return _import_history(args)
        if args.command == "import-snapshots":
            return _import_snapshots(args)
        if args.command == "import-diff":
            return _import_diff(args)
        if args.command == "focus":
            return _focus_import(args)
        if args.command == "reconcile":
            return _reconcile(args)
        if args.command == "discover":
            return _discover(args)
        if args.command == "forecast":
            return _forecast(args)
        if args.command == "prioritize":
            return _prioritize(args)
        if args.command == "actions":
            return _actions(args)
        if args.command == "execution-recovery":
            return _execution_recovery(args)
        if args.command == "history":
            return _history(args)
        if args.command == "monitor":
            return _monitor(args)
        if args.command == "notify":
            return _notify(args)
        if args.command == "alert-status":
            return _alert_status(args)
        if args.command == "entitlements":
            return _entitlements(args)
        if args.command == "import-health":
            return _import_health(args)
        if args.command == "identity":
            return _identity(args)
        if args.command == "usage-import":
            return _usage_import(args)
        if args.command == "tier-optimize":
            return _tier_optimize(args)
        if args.command == "tier-actions":
            return _tier_actions(args)
        if args.command == "contracts":
            return _contracts(args)
        if args.command == "ledger":
            return _ledger(args)
        if args.command == "tenant-db":
            return _tenant_db(args)
        if args.command == "reassign":
            return _reassign(args)
        if args.command == "reassignment":
            return _reassignment_workflow(args)
        if args.command == "procurement":
            return _procurement(args)
        if args.command == "renewals":
            return _renewals(args)
        if args.command == "exceptions":
            return _exceptions(args)
        if args.command == "dashboard":
            return _dashboard(args)
        if args.command == "realization":
            return _realization(args)
        if args.command == "verify-savings":
            return _verify_savings(args)
        if args.command == "savings-outcomes":
            return _savings_outcomes(args)
        if args.command == "savings-attribution":
            return _savings_attribution(args)
        if args.command == "savings-review":
            return _savings_review(args)
        if args.command == "tier-savings":
            return _tier_savings(args)
        if args.command == "access-review":
            return _access_review(args)
        if args.command == "contract-model":
            return _contract_model(args)
        if args.command == "sync":
            return _sync(args)
        return _watch(args)
    except (InputError, ConnectorError, ActionError, OSError, ValueError) as exc:
        print(f"saas-sentry: error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("Stopped scheduled analysis.")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
