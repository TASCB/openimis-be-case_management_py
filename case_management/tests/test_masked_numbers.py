from types import SimpleNamespace

from django.test import SimpleTestCase

from case_management.services import normalise_payment_fields
from case_management.validation import CM_MASKED_NUMBER, CaseValidationError

ACCOUNT = SimpleNamespace(account_number='255712345678', fsp_name='M-PESA', fsp_type='MOBILE')


class MaskedNumberGuardTest(SimpleTestCase):
    def test_an_untouched_masked_number_is_not_a_change(self):
        out = normalise_payment_fields(ACCOUNT, {'account_number': '*********678', 'account_name': 'Asha'})
        self.assertEqual(out, {'account_name': 'Asha'})

    def test_an_edited_masked_number_is_refused(self):
        with self.assertRaises(CaseValidationError) as raised:
            normalise_payment_fields(ACCOUNT, {'account_number': '*********679'})
        self.assertEqual(raised.exception.code, CM_MASKED_NUMBER)

    def test_a_full_new_number_goes_through(self):
        out = normalise_payment_fields(ACCOUNT, {'account_number': '0754000111'})
        self.assertEqual(out['account_number'], '255754000111')
