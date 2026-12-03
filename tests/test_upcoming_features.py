from __future__ import annotations

import csv
from datetime import date, datetime, timezone
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from saas_sentry.actions import ActionError
from saas_sentry.execution import ExecutionPlan
from saas_sentry.execution_controls import list_recovery_queue, validate_execution_batch
from saas_sentry.postgres_store import append_tenant_event, list_tenant_events, migrate_postgres
from saas_sentry.prioritization import rank_recommendation_rows
from saas_sentry.tier_drift import verify_tier_import
from saas_sentry.tier_optimization import recommend_downgrades, stage_recommendations, transition_tier_action
from saas_sentry.usage_imports import import_atlassian_usage, import_microsoft365_usage


class FakeConnection:
    def __init__(self):
        self.queries = []
        self.fetchone_value = 42

    def transaction(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def execute(self, query, params=None):
        self.queries.append((query, params))
        return self

    def fetchone(self):
        return (self.fetchone_value,)

    def fetchall(self):
        return [(42, "usage", "finding-1", {"amount": "10"}, datetime(2026, 12, 1, tzinfo=timezone.utc))]

    def close(self):
        return None


class UpcomingFeatureTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_postgres_tenant_events_pin_tenant_context_and_filter_every_read(self):
        connection = FakeConnection()
        fake_driver = SimpleNamespace(connect=lambda *_args, **_kwargs: connection)
        with patch.dict("sys.modules", {"psycopg": fake_driver}):
            event_id = append_tenant_event("org-a", "usage", "finding-1", {"amount": "10"}, database_url="postgres://unit")
            rows = list_tenant_events("org-a", event_type="usage", database_url="postgres://unit")
        self.assertEqual(event_id, 42)
        self.assertEqual(rows[0]["payload"], {"amount": "10"})
        scope_queries = [query for query, _params in connection.queries if "set_config('saas_sentry.tenant_id'" in query]
        self.assertEqual(len(scope_queries), 2)
        read_query = next(query for query, _params in connection.queries if query.startswith("SELECT event_id"))
        self.assertIn("WHERE tenant_id=%s AND event_type=%s", read_query)

    def test_postgres_migration_is_versioned_and_enforces_row_level_security(self):
        connection = FakeConnection()
        connection.fetchone_value = 0
        fake_driver = SimpleNamespace(connect=lambda *_args, **_kwargs: connection)
        with patch.dict("sys.modules", {"psycopg": fake_driver}):
            self.assertEqual(migrate_postgres("postgres://unit"), 1)
        sql = "\n".join(query for query, _params in connection.queries)
        self.assertIn("FORCE ROW LEVEL SECURITY", sql)
        self.assertIn("current_setting('saas_sentry.tenant_id', true)", sql)
        self.assertIn("saas_sentry_schema_migrations", sql)

    def test_execution_policy_limits_batches_windows_and_executor_approver_overlap(self):
        policy = self.root / "execution-policy.csv"
        policy.write_text(
            "application,max_batch_size,window_start,window_end,timezone,require_executor_separation\n"
            "Slack,2,09:00,17:00,Asia/Kolkata,true\n", encoding="utf-8",
        )
        plans = [ExecutionPlan(f"a{i}", f"f{i}", "slack", f"u{i}@example.com", "Slack", f"u{i}", "seat", f"key{i}")
                 for i in range(3)]
        with self.assertRaisesRegex(ActionError, "exceeds 2"):
            validate_execution_batch(plans, self.root / "actions.csv", actor="operator", policy_path=policy,
                                     now=datetime(2026, 12, 3, 6, 0, tzinfo=timezone.utc))
        with self.assertRaisesRegex(ActionError, "outside the configured window"):
            validate_execution_batch(plans[:1], self.root / "actions.csv", actor="operator", policy_path=policy,
                                     now=datetime(2026, 12, 3, 22, 0, tzinfo=timezone.utc))

    def test_recovery_queue_lists_unresolved_started_and_failed_operations(self):
        ledger = self.root / "execution.csv"
        fields = ["idempotency_key", "action_id", "provider", "status", "actor", "occurred_at",
                  "email", "application", "provider_user_id", "provider_license_id", "result"]
        with ledger.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fields)
            writer.writeheader()
            writer.writerow(dict(zip(fields, ["k1", "a1", "slack", "started", "operator", "2026-12-03T10:00:00Z",
                                              "a@example.com", "Slack", "u1", "seat", "pending"])))
        self.assertEqual([item["status"] for item in list_recovery_queue(ledger)], ["started"])

    def test_recommendation_score_uses_renewal_confidence_effort_and_outcome_context(self):
        rows = rank_recommendation_rows([
            {"finding_id": "f1", "application": "Slack", "email": "a@example.com",
             "contract_adjusted_annual_opportunity_inr": "10000", "renewal_date": "2026-12-20",
             "evidence_status": "complete"},
            {"finding_id": "f2", "application": "Notion", "contract_adjusted_annual_opportunity_inr": "20000"},
        ], as_of=date(2026, 12, 3), effort_rows=[{"application": "Slack", "effort_hours": "1"}],
           outcome_rows=[{"application": "Slack", "period": "2026-Q3", "realized_annual_savings_inr": "7000"},
                         {"application": "Slack", "period": "2026-Q4", "realized_annual_savings_inr": "8000"}])
        self.assertEqual(rows[0]["finding_id"], "f1")
        self.assertEqual(rows[0]["realized_annual_savings_inr"], "8000.00")
        self.assertEqual(rows[0]["confidence"], "high")
        self.assertEqual(rows[0]["rank"], 1)

    def test_atlassian_usage_import_maps_each_user_product_activity_row(self):
        output = self.root / "atlassian-usage.csv"
        pages = [
            {"data": [{"accountId": "acct-1", "name": "Alice", "email": "alice@example.com"}],
             "links": {"next": None}},
            {"data": {"product_access": [{"key": "jira-software", "last_active": "2026-12-01"}]},
             "links": {"next": None}},
        ]
        with patch.dict("os.environ", {"ATLASSIAN_ORG_ID": "org-1", "ATLASSIAN_API_KEY": "secret"}), \
             patch("saas_sentry.usage_imports._atlassian_get_json", side_effect=pages):
            self.assertEqual(import_atlassian_usage(output), 1)
        with output.open(encoding="utf-8", newline="") as handle:
            row, = csv.DictReader(handle)
        self.assertEqual((row["email"], row["application"], row["last_login"]),
                         ("alice@example.com", "jira-software", "2026-12-01"))

    def test_microsoft365_usage_import_fetches_csv_without_forwarding_graph_token(self):
        class FakeResponse:
            def __init__(self, data):
                self.data = data
            def __enter__(self):
                return self
            def __exit__(self, *_args):
                return None
            def read(self):
                return self.data

        class RedirectOpener:
            def open(self, _request, timeout):
                raise __import__("urllib.error", fromlist=["HTTPError"]).HTTPError(
                    "https://graph.example/report", 302, "redirect", {"Location": "https://reports.example/signed"}, None,
                )

        content = ("Report Refresh Date,User Principal Name,Display Name,Has Teams License,Teams Last Activity Date,Assigned Products\n"
                   "2026-12-01,alice@example.com,Alice,True,2026-11-30,Microsoft Teams\n").encode()
        with patch("saas_sentry.usage_imports.Microsoft365Connector.from_environment",
                   return_value=SimpleNamespace(_token=lambda: "graph-secret")), \
             patch("saas_sentry.usage_imports.build_opener", return_value=RedirectOpener()), \
             patch("saas_sentry.usage_imports.urlopen", return_value=FakeResponse(content)) as download:
            output = self.root / "m365-usage.csv"
            self.assertEqual(import_microsoft365_usage(output), 1)
            request = download.call_args.args[0]
            self.assertFalse(request.has_header("Authorization"))
        with output.open(encoding="utf-8", newline="") as handle:
            row, = csv.DictReader(handle)
        self.assertEqual((row["application"], row["last_login"], row["usage_window_days"]),
                         ("Microsoft Teams", "2026-11-30", "90"))

    def test_tier_import_verification_flags_stale_expected_tier(self):
        usage = self.root / "usage.csv"
        usage.write_text("employee,email,application,features_used\nAlice,alice@example.com,Zoom,2\n", encoding="utf-8")
        billing_input = self.root / "input-billing.csv"
        billing_input.write_text(
            "email,application,license_status,annual_cost,license_tier,provider,provider_user_id\n"
            "alice@example.com,Zoom,active,12000,2,zoom,user-1\n", encoding="utf-8",
        )
        tiers = self.root / "tiers.csv"
        tiers.write_text("application,tier,feature_capacity,annual_cost_inr,provider_tier_id\n"
                         "Zoom,1,5,6000,1\nZoom,2,20,12000,2\n", encoding="utf-8")
        actions = self.root / "tier-actions.csv"
        recommendation, = recommend_downgrades(usage, billing_input, tiers)
        stage_recommendations([recommendation], actions, actor="analyst")
        transition_tier_action(actions, recommendation.action_id, "approved", actor="manager")
        transition_tier_action(actions, recommendation.action_id, "execute", actor="operator",
                               operation=lambda _state: "license_changed_to_basic")
        provider_dir = self.root / "provider"
        provider_dir.mkdir()
        (provider_dir / "import.json").write_text(json.dumps({"provider": "zoom", "import_id": "imp-1",
                                                                "license_assignment_count": 1}), encoding="utf-8")
        (provider_dir / "billing.csv").write_text(
            "email,application,license_status,provider,provider_user_id,provider_license_id\n"
            "alice@example.com,Zoom,active,zoom,user-1,2\n", encoding="utf-8",
        )
        result, = verify_tier_import(actions, provider_dir / "billing.csv", self.root / "tier-verification.csv")
        self.assertEqual(result["status"], "downgrade_not_reflected")
        self.assertEqual(result["import_id"], "imp-1")


if __name__ == "__main__":
    unittest.main()
