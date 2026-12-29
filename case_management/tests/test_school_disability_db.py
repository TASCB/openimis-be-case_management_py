from datetime import date
from types import SimpleNamespace
from unittest import mock

from django.core.cache import cache
from django.test import TestCase

from case_management import services
from case_management import validation as v
from case_management.models import PendingDataUpdate, PendingStatus, UpdateType
from case_management.school_disability import (
    CONFIRMED, NOT_IN_SCHOOL, PRIMARY, SECONDARY, SURVEY_FLAG, SchoolDisabilityService, answers_of,
)


class SchoolDisabilityDbTest(TestCase):

    def setUp(self):
        from core.models import User
        from individual.models import Group, GroupIndividual, Individual
        cache.clear()
        self.addCleanup(cache.clear)
        self.user = User.objects.filter(username='Admin').first()
        location = Group.objects.filter(is_deleted=False, location__isnull=False).values_list(
            'location_id', flat=True).first()
        self.group = Group(code='P3-TEST-SCHOOL', location_id=location, json_ext={})
        self.group.save(user=self.user)
        self.people = []
        for name in ('Asha', 'Juma', 'Neema'):
            person = Individual(first_name=name, last_name='Test', dob=date(2014, 1, 1), location_id=location,
                                json_ext={'in_primary': 1, 'in_secondary': 0, SURVEY_FLAG: 1})
            person.save(user=self.user)
            GroupIndividual(group=self.group, individual=person).save(user=self.user)
            self.people.append(person)

    def rows(self, *answers):
        return [{'individual_id': str(p.id), 'school': school, 'disabilities': disabilities}
                for p, (school, disabilities) in zip(self.people, answers)]

    def update(self, members, approved=True, **extra):
        return SchoolDisabilityService(self.user).update(self.group.id, members, _approved=approved, **extra)

    def paid(self):
        from calcrule_pct_payment.calculation_rule import PctPaymentCalculationRule as Rule
        from individual.models import Group
        params = Rule.rule_params(SimpleNamespace(json_ext={}))
        found = Rule.household_breakdown(SimpleNamespace(group=Group.objects.get(id=self.group.id)), params,
                                         reference_date=date(2026, 12, 31))
        return found['primary_count_raw'], found['secondary_count_raw'], found['has_disability']

    def answers(self, person):
        person.refresh_from_db()
        return answers_of(person)

    def test_one_proposal_for_the_household_and_nothing_applied_yet(self):
        result = self.update(self.rows((SECONDARY, []), (PRIMARY, ['memory'])), approved=False)
        self.assertTrue(result['success'], result)
        record = PendingDataUpdate.objects.get(id=result['data']['pending_id'])
        self.assertEqual((record.update_type, record.status), (UpdateType.MEMBER_UPDATE, PendingStatus.PENDING))
        changes = services.pending_changes(record)
        self.assertEqual(changes['school|Asha Test (2014)'], {'before': 'SCHOOL_PRIMARY', 'after': 'SCHOOL_SECONDARY'})
        self.assertEqual(changes['disability|Juma Test (2014)'],
                         {'before': None, 'after': ['DISABILITY_MEMORY']})
        self.assertEqual(self.paid(), (3, 0, True))
        again = self.update(self.rows((NOT_IN_SCHOOL, [])), approved=False)
        self.assertEqual(again['code'], v.CM_ALREADY_WAITING)

    def test_an_approved_proposal_is_applied(self):
        result = self.update(self.rows((SECONDARY, ['visual'])), approved=False)
        proposal = PendingDataUpdate.objects.get(id=result['data']['pending_id']).json_ext[services.MOBILE_PROPOSAL]
        applied = services.apply_mobile_proposal(self.user, proposal['action'], proposal['payload'])
        self.assertTrue(applied['success'], applied)
        now = self.answers(self.people[0])
        self.assertEqual((now['school'], now['disabilities'], now['confirmed']['by']), (SECONDARY, ['visual'], 'Admin'))
        self.assertEqual(self.paid(), (2, 1, True))

    def test_the_tmo_decides_alone_and_the_pct_officer_is_told(self):
        from core.models import User
        from core.models import Role, RoleRight, UserRole
        from notifications.models import Notification
        people = {}
        for login, right in (('tz_tmo', 290502), ('tz_auditor', 290503)):
            user = User.objects.filter(username=login).select_related('i_user').first()
            if user is None:
                self.skipTest('needs tz_tmo and tz_auditor')
            role = Role(name=f'School test {right}', is_system=0, is_blocked=False, audit_user_id=1)
            role.save()
            RoleRight.objects.create(role=role, right_id=right, audit_user_id=1)
            UserRole.objects.create(user=user.i_user, role=role, audit_user_id=1)
            people[login] = user
        cache.clear()
        result = self.update(self.rows((SECONDARY, []), (PRIMARY, [])), approved=False)
        record = PendingDataUpdate.objects.get(id=result['data']['pending_id'])
        self.assertFalse(services.needs_hq_approval(record))
        with mock.patch.object(services, 'require_in_scope'), \
                mock.patch('case_management.school_disability.require_in_scope'), \
                self.captureOnCommitCallbacks(execute=True):
            decided = services.PendingUpdateService(people['tz_tmo']).decide(record.id, True)
        self.assertTrue(decided['success'], decided)
        record.refresh_from_db()
        self.assertEqual((record.status, record.summary.get('apply_error')), (PendingStatus.APPROVED, None))
        self.assertEqual(self.answers(self.people[0])['school'], SECONDARY)
        notice = Notification.objects.filter(recipient=people['tz_auditor'], source_ref=str(record.id),
                                             type__code='case.update.school_disability_changed').first()
        self.assertIsNotNone(notice)
        self.assertIn('Asha Test (2014), school: Primary -> Secondary', notice.body)
        self.assertNotIn('Juma Test (2014), school', notice.body)

    def test_a_member_who_left_meanwhile_does_not_block_the_others(self):
        from individual.models import GroupIndividual
        rows = self.rows((SECONDARY, []), (SECONDARY, []))
        GroupIndividual.objects.filter(individual=self.people[0]).update(is_active=False)
        self.assertTrue(self.update(rows)['success'])
        self.assertEqual(self.answers(self.people[1])['school'], SECONDARY)
        self.assertEqual(self.answers(self.people[0])['school'], PRIMARY)

    def test_the_survey_answer_counts_until_everyone_is_confirmed(self):
        self.update(self.rows((PRIMARY, []), (PRIMARY, [])))
        self.assertTrue(self.paid()[2])
        self.update(self.rows((PRIMARY, []), (PRIMARY, []), (NOT_IN_SCHOOL, [])))
        self.assertEqual(self.paid(), (2, 0, False))

    def test_the_top_up_ends_when_the_member_with_the_disability_leaves(self):
        from individual.models import GroupIndividual
        self.update(self.rows((PRIMARY, []), (PRIMARY, ['mobility']), (PRIMARY, [])))
        self.assertTrue(self.paid()[2])
        member = GroupIndividual.objects.get(individual=self.people[1])
        result = services.HouseholdCaseService(self.user).deactivate_member(
            str(member.id), 'SHIFTED', date(2026, 12, 1), reason_text='moved to another village', _approved=True)
        self.assertTrue(result['success'], result)
        self.assertEqual(self.paid(), (2, 0, False))

    def test_the_last_unconfirmed_member_leaving_settles_the_household(self):
        from individual.models import GroupIndividual
        self.update(self.rows((PRIMARY, []), (PRIMARY, [])))
        member = GroupIndividual.objects.get(individual=self.people[2])
        services.HouseholdCaseService(self.user).deactivate_member(
            str(member.id), 'SHIFTED', date(2026, 12, 1), reason_text='moved to another village', _approved=True)
        self.assertFalse(self.paid()[2])

    def test_a_new_member_is_added_with_their_answers(self):
        from individual.models import Individual
        self.update(self.rows((PRIMARY, []), (PRIMARY, []), (PRIMARY, [])))
        service = services.HouseholdCaseService(self.user)
        result = service.add_member(self.group.id, 'Zawadi', 'Test', '2015-02-01', role='DAUGHTER', school=SECONDARY,
                                    disabilities=['hearing'], json_ext={CONFIRMED: {'by': 'someone else'}})
        self.assertTrue(result['success'], result)
        record = PendingDataUpdate.objects.get(id=result['data']['pending_id'])
        self.assertTrue(services.needs_hq_approval(record))
        changes = services.pending_changes(record)
        self.assertEqual((changes['first_name']['after'], changes['school']['after'], changes['disability']['after']),
                         ('Zawadi', 'SCHOOL_SECONDARY', ['DISABILITY_HEARING']))
        proposal = record.json_ext[services.MOBILE_PROPOSAL]
        applied = services.apply_mobile_proposal(self.user, proposal['action'], proposal['payload'])
        self.assertTrue(applied['success'], applied)
        now = answers_of(Individual.objects.get(id=applied['data']['individual_id']))
        self.assertEqual((now['school'], now['disabilities'], now['confirmed']['by']),
                         (SECONDARY, ['hearing'], 'Admin'))
        self.assertEqual(self.paid(), (3, 1, True))

    def test_a_new_member_without_answers_is_added_as_before(self):
        result = services.HouseholdCaseService(self.user).add_member(
            self.group.id, 'Zawadi', 'Test', '2015-02-01', json_ext={'gender': 'female'}, _approved=True)
        self.assertTrue(result['success'], result)
        from individual.models import Individual
        self.assertIsNone(answers_of(Individual.objects.get(id=result['data']['individual_id']))['school'])

    def test_an_older_name_change_does_not_undo_it(self):
        from individual.services import IndividualService
        person = self.people[0]
        old_copy = dict(person.json_ext)
        self.update(self.rows((SECONDARY, ['mute'])))
        result = IndividualService(self.user).update(
            {'id': str(person.id), 'first_name': 'Aisha', 'last_name': 'Test', 'dob': person.dob, 'json_ext': old_copy})
        self.assertTrue(result['success'], result)
        now = self.answers(person)
        self.assertEqual((person.first_name, now['school'], now['disabilities']), ('Aisha', SECONDARY, ['mute']))
        self.assertIn(CONFIRMED, person.json_ext)

    def test_refusals(self):
        self.assertEqual(self.update([])['code'], v.CM_INVALID_MEMBER)
        self.assertEqual(self.update(self.rows(('UNIVERSITY', [])))['code'], v.CM_INVALID_MEMBER)
        self.assertEqual(self.update(self.rows((PRIMARY, ['other'])))['code'], v.CM_INVALID_MEMBER)
        stranger = {**self.rows((PRIMARY, []))[0], 'individual_id': str(self.group.id)}
        self.assertEqual(self.update([stranger], approved=False)['code'], v.CM_NOT_FOUND)
        self.update(self.rows((PRIMARY, [])))
        self.assertEqual(self.update(self.rows((PRIMARY, [])), approved=False)['code'], v.CM_NO_CHANGE)
