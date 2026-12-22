import csv
import io
import tempfile
from datetime import timedelta
from unittest import mock

from django.test import TestCase, override_settings
from django.utils import timezone

from case_management.account_corrections import EXPORT_COLUMNS, corrections, export


@override_settings(MEDIA_ROOT=tempfile.mkdtemp(prefix='dormant-test-'))
class DormantAccountsTest(TestCase):
    def setUp(self):
        from core.models import User
        from tasaf_payment.models import PaymentAccount, VerificationStatus
        self.user = User.objects.filter(username='Admin').first()
        self.accounts = list(PaymentAccount.objects.filter(is_deleted=False, group_beneficiary__isnull=False)
                             .order_by('id')[:3])
        if self.user is None or len(self.accounts) < 3:
            self.skipTest('needs the Admin user and three payment accounts')
        PaymentAccount.objects.filter(id__in=[a.id for a in self.accounts]).update(
            verification_status=VerificationStatus.FAILED, json_ext={})
        scope = mock.patch('case_management.account_corrections._scope_to_user', side_effect=lambda qs, *a: qs)
        scope.start()
        self.addCleanup(scope.stop)

    def _fail(self, account, reason, minutes_ago):
        from tasaf_payment.models import MuseVerificationRecord
        record = MuseVerificationRecord(payment_account=account, result='FAILED', failure_reason=reason)
        record.save(username=self.user.username)
        MuseVerificationRecord.objects.filter(id=record.id).update(
            received_at=timezone.now() - timedelta(minutes=minutes_ago))

    def _ids(self, qs):
        mine = {a.id for a in self.accounts}
        return [a.id for a in qs if a.id in mine]

    def test_only_accounts_whose_last_failure_is_dormant_are_listed(self):
        dormant, reactivated_then_closed, closed = self.accounts
        self._fail(dormant, 'Account dormant for more than 12 months', 5)
        self._fail(reactivated_then_closed, 'Dormant account', 60)
        self._fail(reactivated_then_closed, 'Account closed', 1)
        self._fail(closed, 'Account closed', 5)
        self.assertEqual(self._ids(corrections(self.user, reason='DORMANT')), [dormant.id])
        self.assertEqual(len(self._ids(corrections(self.user))), 3)

    def _download(self, qs, full_numbers=True):
        from core.models import ExportableQueryModel
        with mock.patch('tasaf_payment.masking.sees_full_numbers', return_value=full_numbers):
            name = export(self.user, qs)
        record = ExportableQueryModel.objects.get(name=name)
        return list(csv.DictReader(io.StringIO(record.content.read().decode('utf-8'))))

    def test_the_download_has_what_the_fsp_needs_and_masks_numbers_for_others(self):
        dormant = self.accounts[0]
        self._fail(dormant, 'Account dormant for more than 12 months', 5)
        qs = corrections(self.user, reason='DORMANT').filter(id=dormant.id)
        rows = self._download(qs)
        self.assertEqual(list(rows[0].keys()), EXPORT_COLUMNS)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['Account number'], dormant.account_number)
        self.assertEqual(rows[0]["FSP's reason"], 'Account dormant for more than 12 months')
        self.assertEqual(rows[0]['HHID'], dormant.group_beneficiary.group.code)
        self.assertNotEqual(self._download(qs, full_numbers=False)[0]['Account number'], dormant.account_number)

    def test_the_download_follows_the_fsp_filter(self):
        from tasaf_payment.models import PaymentAccount
        first, second, _ = self.accounts
        PaymentAccount.objects.filter(id=first.id).update(fsp_name='NMB Bank')
        PaymentAccount.objects.filter(id=second.id).update(fsp_name='CRDB Bank')
        for account in (first, second):
            self._fail(account, 'Dormant account', 5)
        with mock.patch('tasaf_payment.reports.fsp_names_for_code', return_value=['NMB Bank']):
            qs = corrections(self.user, reason='DORMANT', fsp_code='NMB')
        hhids = {r['HHID'] for r in self._download(qs.filter(id__in=[first.id, second.id]))}
        self.assertEqual(hhids, {first.group_beneficiary.group.code})

    def test_the_excel_download_keeps_account_numbers_as_text(self):
        from openpyxl import load_workbook
        from core.models import ExportableQueryModel
        from tasaf_payment.models import PaymentAccount
        dormant = self.accounts[0]
        PaymentAccount.objects.filter(id=dormant.id).update(account_number='0150123456789')
        self._fail(dormant, 'Dormant account', 5)
        qs = corrections(self.user, reason='DORMANT').filter(id=dormant.id)
        with mock.patch('tasaf_payment.masking.sees_full_numbers', return_value=True):
            name = export(self.user, qs, 'xlsx')
        record = ExportableQueryModel.objects.get(name=name)
        self.assertEqual(record.file_format, 'xlsx')
        rows = list(load_workbook(record.content.path).active.values)
        self.assertEqual(list(rows[0]), EXPORT_COLUMNS)
        self.assertEqual(rows[1][EXPORT_COLUMNS.index('Account number')], '0150123456789')

    def test_an_excel_cell_starting_with_equals_stays_text(self):
        from openpyxl import load_workbook
        from case_management.account_corrections import _xlsx
        from io import BytesIO
        row = dict.fromkeys(EXPORT_COLUMNS, '')
        row['Recipient'] = '=HYPERLINK("http://x","y")'
        cell = load_workbook(BytesIO(_xlsx([row]))).active['B2']
        self.assertEqual(cell.data_type, 's')
        self.assertEqual(cell.value, '=HYPERLINK("http://x","y")')
