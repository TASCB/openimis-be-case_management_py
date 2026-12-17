from unittest import mock

from django.core.exceptions import PermissionDenied
from django.test import SimpleTestCase

from case_management.gql_mutations import (AddPaymentAccountMutation, ProposeMemberAddMutation,
                                           UpdateHouseholdRepresentativeMutation, UpdatePaymentDetailsMutation)

ACCOUNT_FIX, MEMBER_ADD = '290203', '290206'


def holding(*rights):
    user = mock.Mock(is_anonymous=False, id=1)
    user.has_perms.side_effect = lambda perms: all(p in rights for p in perms)
    return user


class MemberAddRightTest(SimpleTestCase):
    """Account corrections (290203) no longer let a user add a member or change the representative."""

    def test_account_fix_alone_cannot_add_members_or_change_the_representative(self):
        for mutation in (ProposeMemberAddMutation, UpdateHouseholdRepresentativeMutation):
            with self.subTest(mutation.__name__), self.assertRaises(PermissionDenied):
                mutation._validate_mutation(holding(ACCOUNT_FIX))

    def test_the_member_right_allows_both(self):
        for mutation in (ProposeMemberAddMutation, UpdateHouseholdRepresentativeMutation):
            mutation._validate_mutation(holding(MEMBER_ADD))

    def test_account_fix_still_corrects_accounts(self):
        for mutation in (UpdatePaymentDetailsMutation, AddPaymentAccountMutation):
            mutation._validate_mutation(holding(ACCOUNT_FIX))
