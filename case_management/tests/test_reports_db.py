import csv
import datetime
import io
from types import SimpleNamespace
from unittest import mock

from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.test import TestCase

from case_management.models import PendingDataUpdate, PendingStatus
from case_management.reports import REPORTS, CaseReportError, _changes_text, report_csv, report_page
from case_management.tests.test_tmu_review_db import _user


def _all_districts():
    return [mock.patch(f'case_management.{module}._scope_to_user', side_effect=lambda qs, *a: qs)
            for module in ('models', 'reports')]


class CaseReportsDbTest(TestCase):

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user = _user('tz_auditor')
        if not self.user:
            self.skipTest('needs the tz_auditor user')
        for scope in _all_districts():
            scope.start()
            self.addCleanup(scope.stop)

    def _window(self):
        from tasaf_payment.models import PaylistItem
        item = (PaylistItem.objects.filter(is_deleted=False, paylist__is_deleted=False,
                                           paylist__generated_at__isnull=False, paylist__payment_cycle__isnull=False,
                                           payment_account__group_beneficiary__group__isnull=False)
                .select_related('paylist', 'payment_account__group_beneficiary').first())
        if not item:
            self.skipTest('needs a generated paylist in a payment window')
        return item

    def test_changes_read_as_words_in_the_csv(self):
        text = _changes_text([
            {'field': 'school|Asha Juma (2015)', 'before': None, 'after': 'SCHOOL_NOT_IN_SCHOOL'},
            {'field': 'disability|Asha Juma (2015)', 'before': ['DISABILITY_VISUAL', 'DISABILITY_MUTE'],
             'after': ['DISABILITY_NONE']},
            {'field': 'last_name', 'before': 'Juma', 'after': 'Musa'}])
        self.assertEqual(text, 'school of Asha Juma (2015):  → not in school; '
                               'disability of Asha Juma (2015): visual, mute → none; last_name: Juma → Musa')

    def test_every_report_pages_with_its_columns(self):
        item = self._window()
        for kind, (_, columns, _keys, _export) in REPORTS.items():
            filters = {'paymentCycle': str(item.paylist.payment_cycle_id)} if kind == 'beforePayment' else {}
            page = report_page(self.user, kind, filters, page_size=3)
            self.assertEqual(page['columns'], columns, kind)
            self.assertLessEqual(len(page['rows']), 3, kind)
            self.assertTrue(all(set(columns) <= set(r) for r in page['rows']), kind)
            self.assertGreaterEqual(page['total'], len(page['rows']), kind)

    def test_unknown_reports_and_filters_are_refused(self):
        for kind, filters in (('everything', {}), ('dataUpdates', {'owner': 'x'}),
                              ('dataUpdates', {'dateFrom': 'yesterday'}), ('dataUpdates', {'types': ['NOPE']}),
                              ('dataUpdates', {'types': 'PAYMENT_CHANGE'}), ('beforePayment', {}),
                              ('beforePayment', {'paymentCycle': 'x'}),
                              ('beforePayment', {'paymentCycle': '7f1c2a3e-0000-4000-8000-000000000000',
                                                 'days': 500})):
            with self.assertRaises(CaseReportError, msg=(kind, filters)):
                report_page(self.user, kind, filters)

    def test_the_query_refuses_a_user_without_the_report_right(self):
        from case_management.schema import Query
        user = mock.Mock(is_anonymous=False, id=1, has_perms=mock.Mock(return_value=False))
        with self.assertRaises(PermissionDenied):
            Query.resolve_case_report(None, SimpleNamespace(context=SimpleNamespace(user=user)), kind='dataUpdates')

    def test_account_numbers_are_masked_in_the_changes(self):
        from tasaf_payment.masking import contains_mask
        with mock.patch('tasaf_payment.masking.sees_full_numbers', return_value=False):
            rows = report_page(self.user, 'dataUpdates', {'types': ['PAYMENT_CHANGE']}, page_size=100)['rows']
            text = report_csv(self.user, 'accountChanges', {'changeTypes': ['ACCOUNT_NUMBER']})
        numbers = [c[side] for r in rows for c in r['changes'] if c['field'] == 'account_number'
                   for side in ('before', 'after') if c[side]]
        if not numbers:
            self.skipTest('no account-number update on this database')
        self.assertTrue(all(contains_mask(str(n)) for n in numbers), numbers)
        for row in list(csv.DictReader(io.StringIO(text))):
            part = row['fields_text'].split('account_number:')[1].split(';')[0] \
                if 'account_number:' in row['fields_text'] else ''
            self.assertTrue(all(contains_mask(v.strip()) for v in part.split('→') if v.strip()), row['fields_text'])

    def test_district_counts_match_the_updates_list(self):
        filters = {'dateFrom': '2020-01-01', 'dateTo': datetime.date.today().isoformat()}
        districts = report_page(self.user, 'byDistrict', filters, page_size=100)['rows']
        total = report_page(self.user, 'dataUpdates', filters)['total']
        located = PendingDataUpdate.objects.filter(is_deleted=False, location__isnull=True,
                                                   date_created__date__gte='2020-01-01').count()
        self.assertEqual(sum(r['updates'] for r in districts) + located, total)
        for row in districts[:3]:
            one = report_page(self.user, 'dataUpdates', {**filters, 'district': row['_district']})
            self.assertEqual(one['total'], row['updates'], row['district'])

    def test_an_update_approved_inside_the_window_is_listed_and_one_outside_is_not(self):
        item = self._window()
        record = PendingDataUpdate.objects.filter(is_deleted=False).first()
        if not record:
            self.skipTest('needs a pending data update')
        group = item.payment_account.group_beneficiary.group_id
        generated = item.paylist.generated_at
        filters = {'paymentCycle': str(item.paylist.payment_cycle_id), 'days': 14}

        def listed(days_before):
            PendingDataUpdate.objects.filter(id=record.id).update(
                group_id=group, status=PendingStatus.APPROVED, date_created=generated - datetime.timedelta(days=30),
                resolved_at=generated - datetime.timedelta(days=days_before))
            return any(r['_id'] == str(record.id) for r in report_page(
                self.user, 'beforePayment', filters, page_size=100)['rows'])
        self.assertTrue(listed(13))
        self.assertFalse(listed(15))

    def test_an_update_still_pending_when_the_list_was_made_is_listed(self):
        item = self._window()
        record = PendingDataUpdate.objects.filter(is_deleted=False, status=PendingStatus.PENDING).first()
        if not record:
            self.skipTest('needs a pending data update')
        generated = item.paylist.generated_at
        PendingDataUpdate.objects.filter(id=record.id).update(
            group_id=item.payment_account.group_beneficiary.group_id,
            date_created=generated - datetime.timedelta(days=60))
        rows = report_page(self.user, 'beforePayment', {'paymentCycle': str(item.paylist.payment_cycle_id)},
                           page_size=100)['rows']
        mine = [r for r in rows if r['_id'] == str(record.id)]
        self.assertEqual([r['flag'] for r in mine], ['PENDING_AT_LIST'])
        self.assertIsNotNone(mine[0]['amount'])
        self.assertIsNotNone(mine[0]['item_status'])

    def test_csv_export_has_the_header_and_respects_the_limit(self):
        from tasaf_payment.apps import TasafPaymentConfig
        with mock.patch.object(TasafPaymentConfig, 'audit_report_export_limit', 2):
            text = report_csv(self.user, 'dataUpdates')
        rows = list(csv.reader(io.StringIO(text)))
        self.assertEqual(rows[0], REPORTS['dataUpdates'][3])
        self.assertLessEqual(len(rows) - 1, 2)


    def test_applied_edits_show_the_same_changes_with_one_history_query(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from case_management.reports import _versions
        from case_management.services import pending_changes
        records = list(PendingDataUpdate.objects.filter(is_deleted=False, is_proposal=False,
                                                        summary__has_key='history_id').prefetch_related('target'))
        if not records:
            self.skipTest('needs an applied edit with a history row')
        with CaptureQueriesContext(connection) as queries:
            versions = _versions(records)
        self.assertLessEqual(len(queries), len({type(r.target) for r in records}))
        self.assertTrue(all(str(r.summary['history_id']) in versions for r in records if r.target is not None))
        for record in records:
            self.assertEqual(pending_changes(record, versions), pending_changes(record), record.id)

    def test_the_csv_is_built_in_chunks_without_losing_rows(self):
        whole = report_csv(self.user, 'accountChanges')
        with mock.patch('case_management.reports.EXPORT_CHUNK', 7):
            self.assertEqual(report_csv(self.user, 'accountChanges'), whole)


    def test_location_changes_show_village_names_not_ids(self):
        from case_management.reports import _place_names
        from location.models import Location
        village = Location.objects.filter(type='V', validity_to__isnull=True).first()
        changes = _place_names([[{'field': 'location_id', 'before': village.id, 'after': str(village.id)}]])
        self.assertEqual(changes[0][0], {'field': 'location_id', 'before': village.name, 'after': village.name})


class CaseReportScopeDbTest(TestCase):

    def test_a_district_user_sees_only_their_districts(self):
        from case_management.models import _scope_to_user
        user = _user('tz_paaf')
        if not user:
            self.skipTest('needs the tz_paaf user')
        visible = set(_scope_to_user(PendingDataUpdate.objects.filter(is_deleted=False), user, 'location')
                      .values_list('location__parent__parent__name', flat=True))
        rows = report_page(user, 'dataUpdates', {}, page_size=100)['rows']
        self.assertTrue({r['district'] for r in rows} <= visible)
        self.assertEqual(report_page(user, 'dataUpdates', {})['total'],
                         _scope_to_user(PendingDataUpdate.objects.filter(is_deleted=False), user, 'location').count())
