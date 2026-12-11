from django.core.cache import cache
from django.test import TestCase


class MakePrimaryDbTest(TestCase):

    def setUp(self):
        from core.models import User
        from tasaf_payment.models import PaymentAccount
        cache.clear()
        self.addCleanup(cache.clear)
        self.user = User.objects.filter(username='Admin').first()
        self.primary = PaymentAccount.objects.filter(is_primary=True, is_deleted=False,
                                                     group_beneficiary__isnull=False).first()
        if not self.user or not self.primary:
            self.skipTest('needs the Admin user and a primary account')
        self.other = PaymentAccount(group_beneficiary_id=self.primary.group_beneficiary_id,
                                    account_number='255712345678', fsp_type='MOBILE', fsp_name='M-Pesa',
                                    is_primary=False)
        self.other.save(user=self.user)

    def test_making_an_account_primary_moves_the_primary_with_an_audit_row(self):
        from case_management.models import ChangeType, PaymentChangeAudit
        from case_management.services import PaymentChangeService
        result = PaymentChangeService(self.user).update_details(
            payment_account_id=self.other.id, fields={'is_primary': True}, reason_text='household asked')
        self.assertTrue(result.get('success'), result)
        self.primary.refresh_from_db()
        self.other.refresh_from_db()
        self.assertTrue(self.other.is_primary)
        self.assertFalse(self.primary.is_primary)
        self.assertTrue(PaymentChangeAudit.objects.filter(
            payment_account=self.primary, change_type=ChangeType.PRIMARY_FLAG).exists())
