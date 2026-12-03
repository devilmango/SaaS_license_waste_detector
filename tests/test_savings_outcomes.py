from __future__ import annotations

import csv
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest

from saas_sentry.actions import propose_action, transition_action
from saas_sentry.contracts import approve_contract_version, record_contract_version
from saas_sentry.renewals import create_renewal_campaign, record_owner_decision
from saas_sentry.savings_outcomes import build_savings_outcomes, format_savings_outcomes
from saas_sentry.savings_attribution import attribute_savings, format_attributions
from saas_sentry.savings_attribution import attribute_tier_savings, format_tier_attributions
from saas_sentry.attribution_reviews import record_attribution_review
from saas_sentry.tier_optimization import recommend_downgrades, stage_recommendations, transition_tier_action


class SavingsOutcomeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.findings = self.root / "findings.csv"
        with self.findings.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=[
                "finding_id", "review_status", "contract_adjusted_annual_opportunity_inr",
                "application", "contract_id", "cost_center", "review_owner",
                "email", "employee_id",
            ])
            writer.writeheader()
            writer.writerow({"finding_id": "f-1", "review_status": "confirmed",
                             "contract_adjusted_annual_opportunity_inr": "12000", "application": "Chat",
                             "contract_id": "chat-contract", "cost_center": "ENG", "review_owner": "Owner"})
        self.actions = self.root / "actions.csv"
        self.baseline = self.root / "baseline.csv"
        self.current = self.root / "current.csv"
        self.write_invoice(self.baseline, "2026-08-01", "2026-09-01", "30000")
        self.write_invoice(self.current, "2026-09-01", "2026-10-01", "20000")

    def tearDown(self) -> None:
        self.temp.cleanup()

    @staticmethod
    def write_invoice(path: Path, start: str, end: str, amount: str) -> None:
        with path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=[
                "application", "cost_center", "billing_period_start", "billing_period_end", "actual_billed_cost_inr",
            ])
            writer.writeheader()
            writer.writerow({"application": "Chat", "cost_center": "ENG", "billing_period_start": start,
                             "billing_period_end": end, "actual_billed_cost_inr": amount})

    def completed_action(self) -> str:
        action = propose_action(self.findings, self.actions, "f-1", owner="Owner", proposed_by="analyst",
                                proposed_on=date(2026, 8, 1))
        transition_action(self.actions, action, "approved", actor="manager")
        transition_action(self.actions, action, "reclaimed", actor="operator",
                          actual_annual_savings_inr=Decimal("11000"), occurred_on=date(2026, 9, 5))
        return action

    def test_reconciles_invoice_savings_by_application_owner_and_period(self) -> None:
        self.completed_action()
        row, = build_savings_outcomes(self.actions, self.findings, self.baseline, self.current)
        self.assertEqual((row.application, row.owner, row.period), ("Chat", "Owner", "2026-09-01/2026-10-01"))
        self.assertEqual(row.estimated_annual_savings_inr, Decimal("12000.00"))
        self.assertEqual(row.realized_annual_savings_inr, Decimal("109892.47"))
        self.assertEqual(row.renewal_status, "not_provided")
        self.assertIn("realized_annual_savings_inr", format_savings_outcomes([row]))

    def test_matches_approved_renewal_change_and_owner_decision(self) -> None:
        self.completed_action()
        contracts = self.root / "contracts.csv"
        renewal = self.root / "renewals.csv"
        for effective, renewal_date, amount in ((date(2026, 1, 1), date(2026, 9, 1), "30000"),
                                                 (date(2026, 9, 1), date(2026, 9, 15), "24000")):
            version = record_contract_version(
                contracts, contract_id="chat-contract", vendor="Chat Inc", owner="Owner",
                applications=["Chat"], effective_date=effective, renewal_date=renewal_date,
                notice_days=30, annual_commitment_inr=Decimal(amount), currency="INR",
                evidence_type="order_form", evidence_ref=f"evidence/{effective}.pdf",
                recorded_by="procurement", recorded_on=effective,
            )
            approve_contract_version(contracts, "chat-contract", approved_by="finance", version=version,
                                     approved_on=effective + timedelta(days=1))
        create_renewal_campaign(contracts, renewal, as_of=date(2026, 8, 1), horizon_days=60,
                                created_by="finops")
        record_owner_decision(renewal, "chat-contract", 2, decision="renegotiate", decided_by="Owner",
                              evidence_ref="approval/renewal", on=date(2026, 8, 10))
        row, = build_savings_outcomes(self.actions, self.findings, self.baseline, self.current,
                                      contracts_path=contracts, renewals_path=renewal)
        self.assertEqual(row.renewal_decision, "renegotiate")
        self.assertEqual(row.renewal_status, "pending_budget_approval")
        self.assertEqual(row.renewal_commitment_change_inr, Decimal("6000.00"))

    def test_action_attribution_matches_identity_and_separates_quantity_from_price(self) -> None:
        self.completed_action()
        with self.findings.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=[
                "finding_id", "review_status", "contract_adjusted_annual_opportunity_inr", "application",
                "contract_id", "cost_center", "review_owner", "email", "employee_id",
            ])
            writer.writeheader()
            writer.writerow({"finding_id": "f-1", "review_status": "confirmed",
                             "contract_adjusted_annual_opportunity_inr": "12000", "application": "Chat",
                             "contract_id": "chat-contract", "cost_center": "ENG", "review_owner": "Owner",
                             "email": "person@example.com", "employee_id": "E1"})
        self.write_detailed_invoice(self.baseline, "2026-08-01", "2026-09-01", "30000", "3", "10000", "inv-before")
        self.write_detailed_invoice(self.current, "2026-09-01", "2026-10-02", "20000", "2", "10000", "inv-after")
        row, = attribute_savings(self.actions, self.findings, self.baseline, self.current)
        self.assertEqual(row.confidence, "high")
        self.assertEqual(row.baseline_invoice_id, "inv-before")
        self.assertEqual(row.quantity_savings_inr, Decimal("117741.94"))
        self.assertEqual(row.price_change_inr, Decimal("0.00"))
        self.assertTrue(row.invoice_reduction_observed)
        self.assertTrue(row.savings_verified)
        self.assertIn("confidence_reason", format_attributions([row]))

    def test_price_decrease_is_observed_but_does_not_verify_a_seat_reclaim(self) -> None:
        self.completed_action()
        with self.findings.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=[
                "finding_id", "review_status", "contract_adjusted_annual_opportunity_inr", "application",
                "contract_id", "cost_center", "review_owner", "email", "employee_id",
            ])
            writer.writeheader()
            writer.writerow({"finding_id": "f-1", "review_status": "confirmed",
                             "contract_adjusted_annual_opportunity_inr": "12000", "application": "Chat",
                             "contract_id": "chat-contract", "cost_center": "ENG", "review_owner": "Owner",
                             "email": "person@example.com", "employee_id": "E1"})
        self.write_detailed_invoice(self.baseline, "2026-08-01", "2026-09-01", "30000", "3", "10000", "inv-before")
        self.write_detailed_invoice(self.current, "2026-09-01", "2026-10-02", "27000", "3", "9000", "inv-after")
        row, = attribute_savings(self.actions, self.findings, self.baseline, self.current)
        self.assertGreater(row.observed_annualized_reduction_inr, Decimal("0"))
        self.assertEqual(row.quantity_savings_inr, Decimal("0.00"))
        self.assertGreater(row.price_change_inr, Decimal("0"))
        self.assertTrue(row.invoice_reduction_observed)
        self.assertFalse(row.savings_verified)

    def test_split_prorated_invoice_lines_and_credits_can_be_corrected_with_audit_evidence(self) -> None:
        action_id = self.completed_action()
        with self.findings.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=[
                "finding_id", "review_status", "contract_adjusted_annual_opportunity_inr", "application",
                "contract_id", "cost_center", "review_owner", "email", "employee_id",
            ])
            writer.writeheader()
            writer.writerow({"finding_id": "f-1", "review_status": "confirmed",
                             "contract_adjusted_annual_opportunity_inr": "12000", "application": "Chat",
                             "contract_id": "chat-contract", "cost_center": "ENG", "review_owner": "Owner",
                             "email": "person@example.com", "employee_id": "E1"})
        fields = ["application", "cost_center", "billing_period_start", "billing_period_end",
                  "actual_billed_cost_inr", "email", "employee_id", "invoice_id", "line_item_id",
                  "quantity", "unit_price_inr", "service_period_start", "service_period_end"]
        for path, period_start, period_end, invoice_id, lines in (
            (self.baseline, "2026-08-01", "2026-09-01", "before", [
                {"actual_billed_cost_inr": "100", "line_item_id": "seat-a", "quantity": "2",
                 "unit_price_inr": "50", "service_period_start": "2026-08-01", "service_period_end": "2026-08-16"},
                {"actual_billed_cost_inr": "50", "line_item_id": "seat-b", "quantity": "1",
                 "unit_price_inr": "50", "service_period_start": "2026-08-01", "service_period_end": "2026-09-01"},
            ]),
            (self.current, "2026-09-01", "2026-10-01", "after", [
                {"actual_billed_cost_inr": "50", "line_item_id": "seat-a", "quantity": "1",
                 "unit_price_inr": "50", "service_period_start": "2026-09-01", "service_period_end": "2026-10-01"},
                {"actual_billed_cost_inr": "45", "line_item_id": "seat-b", "quantity": "1",
                 "unit_price_inr": "45", "service_period_start": "2026-09-01", "service_period_end": "2026-10-01"},
                {"actual_billed_cost_inr": "-5", "line_item_id": "credit-1", "quantity": "",
                 "unit_price_inr": "", "service_period_start": "2026-09-01", "service_period_end": "2026-10-01"},
            ]),
        ):
            with path.open("w", encoding="utf-8", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=fields)
                writer.writeheader()
                for line in lines:
                    writer.writerow({"application": "Chat", "cost_center": "ENG",
                                     "billing_period_start": period_start, "billing_period_end": period_end,
                                     "email": "person@example.com", "employee_id": "E1",
                                     "invoice_id": invoice_id, **line})
        rows = attribute_savings(self.actions, self.findings, self.baseline, self.current)
        row, = rows
        self.assertEqual(row.current_amount_inr, Decimal("90.00"))
        self.assertEqual(row.current_invoice_id, "after")
        self.assertGreater(row.quantity_savings_inr, Decimal("0"))

        period = "2026-09-01/2026-10-01"
        ledger = self.root / "attribution-reviews.csv"
        record_attribution_review(ledger, action_id=action_id, period=period, decision="corrected",
                                  reviewed_by="finance@example.com", corrected_observed_annual_inr="1234.56",
                                  invoice_refs="after:seat-a;credit-1", note="Credit belongs to another seat")
        corrected, = attribute_savings(self.actions, self.findings, self.baseline, self.current,
                                       reviews_path=ledger)
        self.assertEqual(corrected.observed_annualized_reduction_inr, Decimal("1234.56"))
        self.assertEqual(corrected.review_decision, "corrected")
        self.assertEqual(corrected.reviewed_by, "finance@example.com")
        self.assertEqual(corrected.review_invoice_refs, "after:seat-a;credit-1")
        self.assertFalse(corrected.savings_verified)

    def test_tier_downgrade_savings_link_to_later_invoice_and_renewal_decision(self) -> None:
        usage = self.root / "tier-usage.csv"
        usage.write_text(
            "employee,email,application,features_used\nAlice,alice@example.com,Zoom,2\n", encoding="utf-8",
        )
        billing = self.root / "tier-billing.csv"
        billing.write_text(
            "email,application,license_status,annual_cost,license_tier,provider,provider_user_id,contract_id\n"
            "alice@example.com,Zoom,active,12000,2,zoom,user-1,zoom-contract\n", encoding="utf-8",
        )
        catalog = self.root / "tier-catalog.csv"
        catalog.write_text(
            "application,tier,feature_capacity,annual_cost_inr,provider_tier_id\n"
            "Zoom,1,5,6000,1\nZoom,2,20,12000,2\n", encoding="utf-8",
        )
        actions = self.root / "tier-actions.csv"
        recommendation, = recommend_downgrades(usage, billing, catalog)
        stage_recommendations([recommendation], actions, actor="analyst")
        transition_tier_action(actions, recommendation.action_id, "approved", actor="manager")
        transition_tier_action(actions, recommendation.action_id, "execute", actor="operator",
                               operation=lambda _state: "license_changed_to_basic")

        fields = ["application", "cost_center", "billing_period_start", "billing_period_end",
                  "actual_billed_cost_inr", "email", "invoice_id", "line_item_id", "sku_id", "contract_id"]
        for path, period_start, period_end, amount, sku, invoice_id in (
            (self.baseline, "2026-12-01", "2027-01-01", "1000", "2", "inv-before"),
            (self.current, "2027-01-01", "2027-02-01", "500", "1", "inv-after"),
        ):
            with path.open("w", encoding="utf-8", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=fields)
                writer.writeheader()
                writer.writerow({"application": "Zoom", "cost_center": "ENG",
                                 "billing_period_start": period_start, "billing_period_end": period_end,
                                 "actual_billed_cost_inr": amount, "email": "alice@example.com",
                                 "invoice_id": invoice_id, "line_item_id": "zoom-seat", "sku_id": sku,
                                 "contract_id": "zoom-contract"})

        contracts = self.root / "tier-contracts.csv"
        renewals = self.root / "tier-renewals.csv"
        for effective, amount in ((date(2026, 1, 1), "12000"), (date(2027, 1, 1), "6000")):
            version = record_contract_version(
                contracts, contract_id="zoom-contract", vendor="Zoom", owner="FinOps",
                applications=["Zoom"], effective_date=effective, renewal_date=date(2027, 1, 31),
                notice_days=30, annual_commitment_inr=Decimal(amount), currency="INR",
                evidence_type="order_form", evidence_ref=f"evidence/{effective}.pdf",
                recorded_by="procurement", recorded_on=effective,
            )
            approve_contract_version(contracts, "zoom-contract", approved_by="finance", version=version,
                                     approved_on=effective + timedelta(days=1))
        create_renewal_campaign(contracts, renewals, as_of=date(2026, 11, 10), horizon_days=90,
                                created_by="finops")
        record_owner_decision(renewals, "zoom-contract", 2, decision="renegotiate", decided_by="FinOps",
                              evidence_ref="renewal/approved", on=date(2026, 11, 12))

        row, = attribute_tier_savings(actions, self.baseline, self.current,
                                      contracts_path=contracts, renewals_path=renewals)
        self.assertEqual(row.status, "invoice_reconciled")
        self.assertEqual(row.confidence, "high")
        self.assertTrue(row.invoice_reduction_observed)
        self.assertTrue(row.savings_verified)
        self.assertEqual(row.baseline_invoice_ids, "inv-before")
        self.assertEqual(row.current_invoice_ids, "inv-after")
        self.assertEqual(row.renewal_decision, "renegotiate")
        self.assertEqual(row.renewal_commitment_change_inr, Decimal("6000.00"))
        self.assertIn("confidence_reason", format_tier_attributions([row]))

    @staticmethod
    def write_detailed_invoice(path: Path, start: str, end: str, amount: str,
                               quantity: str, price: str, invoice_id: str) -> None:
        fields = ["application", "cost_center", "billing_period_start", "billing_period_end",
                  "actual_billed_cost_inr", "email", "employee_id", "invoice_id", "line_item_id",
                  "quantity", "unit_price_inr"]
        with path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fields)
            writer.writeheader()
            writer.writerow({"application": "Chat", "cost_center": "ENG", "billing_period_start": start,
                             "billing_period_end": end, "actual_billed_cost_inr": amount,
                             "email": "person@example.com", "employee_id": "E1", "invoice_id": invoice_id,
                             "line_item_id": "seat-plan", "quantity": quantity, "unit_price_inr": price})


if __name__ == "__main__":
    unittest.main()
