"""Explicitly approved legacy transfer references; isolated transaction fixtures only."""
import json
from datetime import date
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import transaction
from django.test import TestCase

from crm.models import (
    AccountingEntry, AccountingEntryAudit, FinancialAccount, FinancialAuditEvent,
    FinancialDisplayReference, FinancialReferenceSequence, JournalEntry, JournalLine,
    MoneyTransfer,
)
from crm.services.financial_references import (
    annotate_financial_reference, assign_approved_legacy_transfer_pair,
    ensure_financial_reference,
)


class ApprovedLegacyPairTests(TestCase):
    def setUp(self):
        self.creator = get_user_model().objects.create_user(username="approved-pair-fixture")
        self.day = date(2026, 1, 3)
        self.ca, self.bd = self.make_pair("original-transfer-A")
        self.excluded_ca, self.excluded_bd = self.make_pair("pending-transfer-B")
        self.approved = {self.ca.pk, self.bd.pk}

    def make_pair(self, reference):
        common = dict(date=self.day, main_type="TRANSFER", transfer_ref=reference,
                      created_by=self.creator, description="Preserved historical description",
                      internal_note="Preserved historical instruction")
        ca = AccountingEntry.objects.create(**common, side="CA", direction="OUT", currency="CAD",
            amount_original=Decimal("100.00"), rate_to_cad=Decimal("1"), rate_to_bdt=Decimal("88"))
        bd = AccountingEntry.objects.create(**common, side="BD", direction="IN", currency="BDT",
            amount_original=Decimal("8800.00"), rate_to_cad=Decimal("88"), rate_to_bdt=Decimal("1"))
        # Legacy pairs store the matching source CAD amount; preserve it verbatim.
        AccountingEntry.objects.filter(pk=bd.pk).update(amount_cad=Decimal("100.00"))
        bd.refresh_from_db()
        for entry in (ca, bd):
            snapshot = AccountingEntry.objects.filter(pk=entry.pk).values().get()
            AccountingEntryAudit.objects.create(entry=entry, action="CREATE", changed_by=self.creator,
                after_data=json.loads(json.dumps(snapshot, default=str)), note="Historical CREATE evidence")
        return ca, bd

    def assign(self, **changes):
        params = dict(approved_source_ids=self.approved, expected_reference=self.ca.transfer_ref,
                      expected_date=self.day)
        params.update(changes)
        return assign_approved_legacy_transfer_pair(self.ca.pk, self.bd.pk, **params)

    def snapshot(self):
        models = (AccountingEntry, AccountingEntryAudit, JournalEntry, JournalLine,
                  FinancialAuditEvent, get_user_model())
        return {model._meta.label_lower: list(model.objects.order_by("pk").values()) for model in models}

    def metadata(self):
        return (list(FinancialDisplayReference.objects.order_by("pk").values()),
                list(FinancialReferenceSequence.objects.order_by("pk").values()))

    def assert_rejected_without_metadata(self, **changes):
        before = self.metadata()
        with self.assertRaises(ValidationError):
            self.assign(**changes)
        self.assertEqual(self.metadata(), before)

    def test_pair_gets_one_reference_and_preserves_records_audits_and_posted_journal(self):
        account = FinancialAccount.objects.create(code="TEST-PAIR-ASSET", name="Isolated asset",
            account_type="ASSET", normal_balance="DEBIT")
        journal = JournalEntry.objects.create(journal_date=self.day, reference="TEST-ORIGINAL-JOURNAL",
            description="Isolated balanced journal", side="CA", currency="CAD", rate_to_cad=1,
            rate_to_bdt=88, source_key="TEST-PAIR-JOURNAL")
        for number, side in ((1, "debit"), (2, "credit")):
            JournalLine.objects.create(journal=journal, line_number=number, account=account,
                **{"native_" + side: Decimal("100"), "cad_" + side: Decimal("100"),
                   "bdt_" + side: Decimal("8800")})
        JournalEntry.objects.filter(pk=journal.pk).update(state="POSTED")
        before = self.snapshot()
        root = self.assign()
        self.assertEqual(root.reference, "TRF-2026-00001")
        self.assertEqual(root.reference_date, self.day)
        self.assertEqual(root.source_object_id, self.ca.pk)
        self.assertEqual(root.source_model, "crm.accountingentry")
        alias = FinancialDisplayReference.objects.get(source_model="crm.accountingentry",
                                                       source_object_id=self.bd.pk)
        self.assertEqual(alias.canonical_reference_id, root.pk)
        self.assertIsNone(alias.reference)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(FinancialDisplayReference.objects.filter(
            source_object_id__in=(self.excluded_ca.pk, self.excluded_bd.pk)).exists())

    def test_repeat_application_is_idempotent_and_does_not_consume_number(self):
        first = self.assign()
        before = self.metadata()
        self.assertEqual(self.assign().pk, first.pk)
        self.assertEqual(self.metadata(), before)
        self.assertEqual(FinancialReferenceSequence.objects.get(prefix="TRF", year=2026).last_value, 1)

    def test_legacy_own_currency_zero_columns_are_preserved_not_repaired(self):
        AccountingEntry.objects.filter(pk=self.ca.pk).update(amount_cad=Decimal("0"))
        AccountingEntry.objects.filter(pk=self.bd.pk).update(amount_bdt=Decimal("0"))
        before = self.snapshot()
        self.assign()
        self.assertEqual(self.snapshot(), before)

    def test_explicit_allowlist_requires_both_legs(self):
        for allowed in (set(), {self.ca.pk}, {self.bd.pk}, {self.excluded_ca.pk, self.excluded_bd.pk}):
            with self.subTest(approved_source_ids=allowed):
                self.assert_rejected_without_metadata(approved_source_ids=allowed)

    def test_standard_backfill_does_not_infer_unapproved_legacy_mapping(self):
        self.assertIsNone(ensure_financial_reference(self.ca))
        self.assertIsNone(ensure_financial_reference(self.bd))
        self.assertFalse(FinancialDisplayReference.objects.exists())
        self.assertFalse(FinancialReferenceSequence.objects.exists())

    def test_reference_and_date_must_match_reviewed_values(self):
        self.assert_rejected_without_metadata(expected_reference="different-reviewed-reference")
        self.assert_rejected_without_metadata(expected_date=date(2026, 1, 10))

    def test_date_conflict_pair_is_rejected_without_changing_dates(self):
        AccountingEntry.objects.filter(pk=self.ca.pk).update(date=date(2026, 1, 10))
        before = self.snapshot()
        self.assert_rejected_without_metadata()
        self.assertEqual(self.snapshot(), before)

    def test_third_leg_with_same_original_reference_is_rejected(self):
        AccountingEntry.objects.create(date=self.day, side="CA", direction="OUT", main_type="TRANSFER",
            currency="CAD", amount_original=100, rate_to_cad=1, rate_to_bdt=88,
            transfer_ref=self.ca.transfer_ref, created_by=self.creator)
        self.assert_rejected_without_metadata()

    def test_missing_create_evidence_is_rejected(self):
        AccountingEntryAudit.objects.filter(entry=self.bd, action="CREATE").delete()
        self.assert_rejected_without_metadata()

    def test_conflicting_create_reference_is_rejected(self):
        audit = AccountingEntryAudit.objects.get(entry=self.bd, action="CREATE")
        snapshot = {**audit.after_data, "transfer_ref": "unrelated-historical-reference"}
        AccountingEntryAudit.objects.filter(pk=audit.pk).update(after_data=snapshot)
        self.assert_rejected_without_metadata()

    def test_direction_currency_and_type_constraints(self):
        for field, bad in (("direction", "OUT"), ("currency", "USD"), ("main_type", "INCOME"),
                           ("side", "CA"), ("transfer_ref", "")):
            before = AccountingEntry.objects.filter(pk=self.bd.pk).values().get()
            with self.subTest(field=field):
                AccountingEntry.objects.filter(pk=self.bd.pk).update(**{field: bad})
                self.assert_rejected_without_metadata()
                AccountingEntry.objects.filter(pk=self.bd.pk).update(**{field: before[field]})

    def test_native_amount_and_rate_must_reconcile(self):
        AccountingEntry.objects.filter(pk=self.bd.pk).update(amount_original=Decimal("8801.00"))
        self.assert_rejected_without_metadata()

    def test_different_creator_is_rejected(self):
        other = get_user_model().objects.create_user(username="other-pair-fixture")
        AccountingEntry.objects.filter(pk=self.bd.pk).update(created_by=other)
        self.assert_rejected_without_metadata()

    def test_existing_typed_transfer_parent_requires_separate_review(self):
        MoneyTransfer.objects.create(amount_cad=100, amount_bdt=8800, receiver_name="Isolated factory",
                                     sent_method="bank", bd_entry=self.bd)
        self.assert_rejected_without_metadata()

    def test_partial_preexisting_mapping_is_not_automatically_completed(self):
        FinancialDisplayReference.objects.create(source_model="crm.accountingentry",
            source_object_id=self.ca.pk, reference="TRF-2026-00001", reference_date=self.day,
            date_basis="reviewed_legacy_pair")
        self.assert_rejected_without_metadata()

    def test_conflicting_preexisting_references_are_never_reassigned(self):
        for index, entry in enumerate((self.ca, self.bd), 1):
            FinancialDisplayReference.objects.create(source_model="crm.accountingentry",
                source_object_id=entry.pk, reference=f"TRF-2026-{index:05d}", reference_date=self.day,
                date_basis="reviewed_legacy_pair")
        self.assert_rejected_without_metadata()

    def test_alias_failure_rolls_back_canonical_and_counter(self):
        original_save = FinancialDisplayReference.save

        def reject_alias(record, *args, **kwargs):
            if record.canonical_reference_id:
                raise ValidationError("Isolated alias failure")
            return original_save(record, *args, **kwargs)

        with patch.object(FinancialDisplayReference, "save", new=reject_alias):
            self.assert_rejected_without_metadata()

    def test_outer_batch_failure_rolls_back_preceding_pairs_and_sequences(self):
        before = self.metadata()
        with self.assertRaises(ValidationError):
            with transaction.atomic():
                self.assign()
                assign_approved_legacy_transfer_pair(self.excluded_ca.pk, self.excluded_bd.pk,
                    approved_source_ids={self.excluded_ca.pk, self.excluded_bd.pk},
                    expected_reference=self.excluded_ca.transfer_ref, expected_date=date(2026, 1, 10))
        self.assertEqual(self.metadata(), before)

    def test_new_approved_pair_uses_next_sequence_not_a_preview_number(self):
        first = self.assign()
        second = assign_approved_legacy_transfer_pair(self.excluded_ca.pk, self.excluded_bd.pk,
            approved_source_ids={self.excluded_ca.pk, self.excluded_bd.pk},
            expected_reference=self.excluded_ca.transfer_ref, expected_date=self.day)
        self.assertEqual((first.reference, second.reference), ("TRF-2026-00001", "TRF-2026-00002"))

    def test_annotation_has_no_query_growth_and_both_legs_resolve(self):
        root = self.assign()
        with self.assertNumQueries(1):
            small = list(annotate_financial_reference(AccountingEntry.objects.all()).values_list(
                "pk", "display_reference"))
        for index in range(20):
            self.make_pair(f"unapproved-growth-{index}")
        with self.assertNumQueries(1):
            large = list(annotate_financial_reference(AccountingEntry.objects.all()).values_list(
                "pk", "display_reference"))
        self.assertEqual(len(large), len(small) + 40)
        displayed = dict(large)
        self.assertEqual(displayed[self.ca.pk], root.reference)
        self.assertEqual(displayed[self.bd.pk], root.reference)
        self.assertEqual(sum(bool(value) for value in displayed.values()), 2)
