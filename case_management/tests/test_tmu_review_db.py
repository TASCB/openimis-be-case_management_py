from unittest import mock

from django.core.cache import cache
from django.test import TestCase

from case_management import services
from case_management import validation as v
from case_management.models import PendingDataUpdate, PendingStatus, ReviewStage, Severity, UpdateType

TMU_ROLE = 'TMU Reviewer (test)'


def _user(login):
    from core.models import User
    return User.objects.filter(username=login).select_related('i_user').first()


def _give_rights(user, role_name, rights):
    from core.models import Role, RoleRight, UserRole
    role = Role.objects.filter(name=role_name, validity_to__isnull=True).first()
    if role is None:
        role = Role(name=role_name, is_system=0, is_blocked=False, audit_user_id=1)
        role.save()
    for right in rights:
        RoleRight.objects.get_or_create(role=role, right_id=right, validity_to=None, defaults={'audit_user_id': 1})
    UserRole.objects.get_or_create(user=user.i_user, role=role, validity_to=None, defaults={'audit_user_id': 1})


class TmuReviewDbTest(TestCase):

    def setUp(self):
        from individual.models import Group
        cache.clear()
        self.addCleanup(cache.clear)
        self.maker, self.tmo, self.tmu = _user('tz_paaf'), _user('tz_tmo'), _user('tz_auditor')
        self.group = (Group.objects.filter(is_deleted=False, location__parent__parent__name='Monduli')
                      .select_related('location').first())
        if not all((self.maker, self.tmo, self.tmu, self.group)):
            self.skipTest('needs tz_paaf, tz_tmo, tz_auditor and a Monduli household')
        _give_rights(self.tmo, 'TMO', [290501, 290502, 290504])
        _give_rights(self.tmu, TMU_ROLE, [290501, 290503])
        from location.models import UserDistrict
        district = self.group.location.parent.parent
        UserDistrict.objects.get_or_create(user=self.tmu.i_user, location=district, validity_to=None,
                                           defaults={'audit_user_id': 1})
        PendingDataUpdate.objects.filter(group=self.group, status=PendingStatus.PENDING).update(
            status=PendingStatus.CANCELLED)
        cache.clear()

    def propose(self, update_type=UpdateType.REPRESENTATIVE_CHANGE):
        result = services.MobileProposalService(self.maker).propose(
            action='update_representative', target=self.group, group=self.group,
            payload={'group_individual_id': 'x'}, update_type=update_type, severity=Severity.INFO,
            summary={'fields': ['role']})
        return PendingDataUpdate.objects.get(id=result['data']['pending_id'])

    def decide(self, user, record, approve=True, note=None):
        with mock.patch.object(services, 'apply_mobile_proposal', return_value={'success': True}) as apply:
            result = services.PendingUpdateService(user).decide(record.id, approve, note=note)
        record.refresh_from_db()
        return result, apply

    def test_registry_edit_starts_at_tmo(self):
        self.assertEqual(self.propose().review_stage, ReviewStage.TMO)

    def test_payment_change_also_needs_tmo_then_tmu(self):
        record = self.propose(update_type=UpdateType.PAYMENT_CHANGE)
        self.assertEqual(record.review_stage, ReviewStage.TMO)

    def test_change_of_account_is_applied_only_after_tmu(self):
        from tasaf_payment.models import PaymentAccount
        from tasaf_payment.services import account_payment_in_flight
        account = next((a for a in PaymentAccount.objects.filter(
            is_deleted=False, fsp_type='BANK', group_beneficiary__group__location__parent__parent__name='Monduli')
            if not account_payment_in_flight(a.id)), None)
        if account is None:
            self.skipTest('needs a Monduli bank account with no payment in flight')
        _give_rights(self.maker, 'PAA Facilitator', [290203])
        _give_rights(self.tmu, 'E-Payment Officer (test)', [290505])
        cache.clear()
        before = account.account_number
        result = services.PaymentChangeService(self.maker).update_details(
            account.id, {'account_number': '99887766554433'}, reason_code='BENEFICIARY_REQUEST',
            reason_text='Beneficiary opened a new account')
        self.assertTrue(result['success'], result)
        record = PendingDataUpdate.objects.get(group=account.group_beneficiary.group,
                                               update_type=UpdateType.PAYMENT_CHANGE, status=PendingStatus.PENDING)
        self.assertEqual(record.review_stage, ReviewStage.TMO)
        services.PendingUpdateService(self.tmo).decide(record.id, True, note='seen the letter')
        account.refresh_from_db()
        record.refresh_from_db()
        self.assertEqual((record.review_stage, account.account_number), (ReviewStage.TMU, before))
        result = services.PendingUpdateService(self.tmu).decide(record.id, True)
        self.assertTrue(result['success'], result)
        account.refresh_from_db()
        self.assertEqual(account.account_number, '99887766554433')

    def test_tmo_approval_waits_for_tmu_and_changes_nothing(self):
        record = self.propose()
        result, apply = self.decide(self.tmo, record, note='checked in the field')
        self.assertTrue(result['success'], result)
        self.assertEqual((record.status, record.review_stage), (PendingStatus.PENDING, ReviewStage.TMU))
        self.assertEqual(record.summary[services.TMO_DECISION]['note'], 'checked in the field')
        apply.assert_not_called()

    def test_tmu_approval_applies(self):
        record = self.propose()
        self.decide(self.tmo, record)
        result, apply = self.decide(self.tmu, record)
        self.assertTrue(result['success'], result)
        self.assertEqual(record.status, PendingStatus.APPROVED)
        apply.assert_called_once()

    def test_each_stage_takes_only_its_own_reviewer(self):
        record = self.propose()
        result, _ = self.decide(self.tmu, record)
        self.assertEqual(result.get('code'), v.CM_WRONG_REVIEW_STAGE)
        self.decide(self.tmo, record)
        result, apply = self.decide(self.tmo, record)
        self.assertEqual(result.get('code'), v.CM_WRONG_REVIEW_STAGE)
        apply.assert_not_called()
        self.assertEqual(record.status, PendingStatus.PENDING)

    def test_tmo_cannot_give_the_tmu_approval_too(self):
        _give_rights(self.tmo, TMU_ROLE, [290503])
        cache.clear()
        record = self.propose()
        self.decide(self.tmo, record)
        result, apply = self.decide(self.tmo, record)
        self.assertEqual(result.get('code'), v.CM_SELF_APPROVAL)
        apply.assert_not_called()

    def test_hq_approval_goes_to_the_e_payment_officer_for_account_changes_only(self):
        record = self.propose(update_type=UpdateType.PAYMENT_CHANGE)
        self.decide(self.tmo, record)
        self.assertEqual(services.waiting_for(record), services.E_PAYMENT_OFFICER)
        result, apply = self.decide(self.tmu, record)
        self.assertEqual(result.get('code'), v.CM_WRONG_REVIEW_STAGE)
        apply.assert_not_called()
        _give_rights(self.tmu, 'E-Payment Officer (test)', [290505])
        cache.clear()
        result, apply = self.decide(self.tmu, record)
        self.assertTrue(result['success'], result)
        self.assertEqual(record.status, PendingStatus.APPROVED)

    def test_the_e_payment_officer_cannot_give_the_hq_approval_of_household_changes(self):
        epo = _user('tz_maker')
        if not epo:
            self.skipTest('needs tz_maker')
        _give_rights(epo, 'E-Payment Officer (test)', [290501, 290505])
        from location.models import UserDistrict
        UserDistrict.objects.get_or_create(user=epo.i_user, location=self.group.location.parent.parent,
                                           validity_to=None, defaults={'audit_user_id': 1})
        cache.clear()
        record = self.propose()
        self.decide(self.tmo, record)
        self.assertEqual(services.waiting_for(record), services.PCT_OFFICER)
        result, apply = self.decide(epo, record)
        self.assertEqual(result.get('code'), v.CM_WRONG_REVIEW_STAGE)
        apply.assert_not_called()

    def test_a_tmo_note_on_an_update_at_hq_reaches_the_hq_approver(self):
        from notifications.models import Notification
        record = self.propose()
        self.decide(self.tmo, record)
        with self.captureOnCommitCallbacks(execute=True):
            result = services.PendingUpdateService(self.tmo).add_note(record.id, 'Visited the household')
        self.assertTrue(result['success'], result)
        notice = Notification.objects.filter(recipient=self.tmu, type__code='case.update.hq_note').first()
        self.assertIsNotNone(notice)
        self.assertEqual(notice.body, 'Visited the household')

    def test_tmo_rejection_ends_it(self):
        record = self.propose()
        result, apply = self.decide(self.tmo, record, approve=False, note='wrong person')
        self.assertTrue(result['success'], result)
        self.assertEqual(record.status, PendingStatus.REJECTED)
        apply.assert_not_called()

    def test_tasks_inbox_cannot_apply_before_tmu(self):
        from tasks_management.models import Task
        from tasks_management.services import TaskService
        task = Task(source='test', business_event='GroupService.update', status=Task.Status.RECEIVED, data={})
        task.save(username=self.maker.username)
        record = self.propose()
        PendingDataUpdate.objects.filter(id=record.id).update(task=task)
        with self.assertRaises(v.CaseValidationError):
            TaskService(self.tmo).complete_task({'id': task.id})
        task.refresh_from_db()
        self.assertEqual(task.status, Task.Status.RECEIVED)
        services.guard_task_completion(task.id, failed=True)

    def test_note_is_kept_and_reaches_council_staff(self):
        from notifications.audience import resolve
        from notifications.apps import CASE_FIELD_STAFF_AUDIENCE
        record = self.propose()
        result = services.PendingUpdateService(self.tmo).add_note(record.id, '  Household head absent  ')
        self.assertTrue(result['success'], result)
        notes = services.pending_notes(record)
        self.assertEqual([n['note'] for n in notes], ['Household head absent'])
        self.assertEqual(record.status, PendingStatus.PENDING)
        blank = services.PendingUpdateService(self.tmo).add_note(record.id, '   ')
        self.assertEqual(blank.get('code'), v.CM_NOTE_REQUIRED)
        location_ids, location = [], self.group.location
        while location is not None:
            location_ids.append(location.id)
            location = location.parent
        audience = {u.username for u in resolve(CASE_FIELD_STAFF_AUDIENCE,
                                                {'actor': self.tmo, 'location_ids': location_ids})}
        self.assertIn('tz_paaf', audience)
        self.assertNotIn('tz_tmo', audience)
