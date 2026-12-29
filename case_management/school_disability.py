from django.db import transaction
from django.utils import timezone

from core.services.utils import check_authentication, output_result_success

from case_management import validation as v
from case_management.models import PendingDataUpdate, PendingStatus, Severity, UpdateType
from case_management.services import (
    MOBILE_PROPOSAL, MobileProposalService, _service_result, require_in_scope, resolve_channel,
)

ACTION = 'school_disability'
NOT_IN_SCHOOL, PRIMARY, SECONDARY = 'NOT_IN_SCHOOL', 'PRIMARY', 'SECONDARY'
SCHOOL_CHOICES = (NOT_IN_SCHOOL, PRIMARY, SECONDARY)
DISABILITIES = {'visual': 'wg_visual', 'hearing': 'wg_hearing', 'mobility': 'wg_mobility', 'memory': 'wg_memory',
                'selfcare': 'wg_selfcare', 'mute': 'wg_communication', 'albinism': None}
CONFIRMED, SURVEY_FLAG = 'pct_answers_confirmed', 'household_has_disability'
ANSWER_KEYS = ({'in_primary', 'in_secondary', CONFIRMED, SURVEY_FLAG}
               | {f'disability_{name}' for name in DISABILITIES} | {wg for wg in DISABILITIES.values() if wg})


def _rule():
    from calcrule_pct_payment.calculation_rule import PctPaymentCalculationRule
    return PctPaymentCalculationRule


def answers_of(individual):
    rule = _rule()

    def yes(key):
        return bool(key) and rule._is_truthy(rule.member_value(individual, key))

    school = None
    if rule.member_value(individual, 'in_primary') is not None:
        school = SECONDARY if yes('in_secondary') else PRIMARY if yes('in_primary') else NOT_IN_SCHOOL
    found = [name for name, wg in DISABILITIES.items() if yes(f'disability_{name}') or yes(wg)]
    confirmed = (individual.json_ext or {}).get(CONFIRMED)
    return {'school': school, 'disabilities': found if found or confirmed else None, 'confirmed': confirmed,
            'survey_disability': yes(SURVEY_FLAG)}


def _members(group):
    from individual.models import GroupIndividual
    return GroupIndividual.objects.filter(
        group=group, is_deleted=False, individual__is_deleted=False).select_related('individual')


def settle_household(group, user):
    """Once every active member is confirmed, the survey's household disability answer no longer counts."""
    members = list(_members(group))
    active = [m.individual for m in members if m.is_active]
    if not active or not all((person.json_ext or {}).get(CONFIRMED) for person in active):
        return
    for person in (m.individual for m in members):
        if _rule().member_value(person, SURVEY_FLAG):
            person.json_ext = {**(person.json_ext or {}), SURVEY_FLAG: 0}
            person.save(user=user)


def waiting_members(group):
    rows = PendingDataUpdate.objects.filter(
        group=group, status=PendingStatus.PENDING, is_deleted=False,
        json_ext__contains={MOBILE_PROPOSAL: {'action': ACTION}}).values_list('json_ext', flat=True)
    return {m['individual_id'] for ext in rows for m in ext[MOBILE_PROPOSAL]['payload']['members']}


def clean_answers(school, disabilities):
    disabilities = disabilities or []
    v.require(school in SCHOOL_CHOICES, v.CM_INVALID_MEMBER, f'Unknown school answer {school}')
    v.require(set(disabilities) <= set(DISABILITIES), v.CM_INVALID_MEMBER, 'Unknown disability')
    return [name for name in DISABILITIES if name in disabilities]


def answer_values(school, disabilities, confirmed_by):
    return {'in_primary': int(school == PRIMARY), 'in_secondary': int(school == SECONDARY),
            **{f'disability_{name}': int(name in disabilities) for name in DISABILITIES},
            CONFIRMED: {'at': timezone.now().isoformat(), 'by': confirmed_by}}


def shown(school, disabilities):
    return {'school': school and f'SCHOOL_{school}',
            'disability': None if disabilities is None
            else [f'DISABILITY_{name.upper()}' for name in disabilities] or ['DISABILITY_NONE']}


class SchoolDisabilityService:

    def __init__(self, user):
        self.user = user

    @check_authentication
    @_service_result
    def update(self, group_id, members, reason_text=None, channel=None, submitted_by=None, _approved=False):
        from individual.models import Group

        group = Group.objects.filter(id=group_id, is_deleted=False).first()
        v.require(group, v.CM_NOT_FOUND, 'Household not found')
        require_in_scope(self.user, group)
        people = {str(m.individual_id): m.individual for m in _members(group).filter(is_active=True)}
        if _approved:
            members = [row for row in members if row['individual_id'] in people]
        members = self._clean(members, people)
        if not _approved:
            return self._propose(group, members, people, reason_text, channel)

        with transaction.atomic():
            for row in members:
                self._write(people[row['individual_id']], row, submitted_by)
            settle_household(group, self.user)
        return output_result_success({'group_id': str(group.id), 'members': len(members)})

    @staticmethod
    def _clean(members, people):
        v.require(members, v.CM_INVALID_MEMBER, 'Choose at least one member')
        out = {}
        for row in members:
            key = str(row.get('individual_id'))
            v.require(key in people, v.CM_NOT_FOUND, 'The person is not an active member of this household')
            out[key] = {'individual_id': key, 'school': row.get('school'),
                        'disabilities': clean_answers(row.get('school'), row.get('disabilities'))}
        return list(out.values())

    def _propose(self, group, members, people, reason_text, channel):
        waiting = waiting_members(group)
        changes = {}
        for row in members:
            person = people[row['individual_id']]
            name = f'{person.first_name} {person.last_name}'.strip()
            v.require(row['individual_id'] not in waiting, v.CM_ALREADY_WAITING,
                      f'A school and disability change for {name} is already waiting for approval')
            now = answers_of(person)
            if (now['confirmed'] and now['school'] == row['school']
                    and now['disabilities'] == row['disabilities']):
                continue
            before, after = shown(now['school'], now['disabilities']), shown(row['school'], row['disabilities'])
            for field in ('school', 'disability'):
                label = f'{field}|{name} ({person.dob.year})'
                while label in changes:
                    label += '*'
                changes[label] = {'before': before[field], 'after': after[field]}
        v.require(changes, v.CM_NO_CHANGE, 'Nothing changed')
        # is_addition: a school change must not replace another update waiting for the same household
        return MobileProposalService(self.user).propose(
            ACTION, group, group,
            {'group_id': str(group.id), 'members': members, 'reason_text': reason_text,
             'submitted_by': self.user.username},
            UpdateType.MEMBER_UPDATE, Severity.WARNING,
            {'fields': ['school', 'disability'], 'changes': changes, 'reason': reason_text},
            channel=resolve_channel(channel), is_addition=True)

    def _write(self, person, row, confirmed_by):
        answers = answer_values(row['school'], row['disabilities'], confirmed_by)
        for name, wg in DISABILITIES.items():
            if wg and _rule().member_value(person, wg) is not None:
                answers[wg] = answers[f'disability_{name}']
        person.json_ext = {**(person.json_ext or {}), **answers}
        person.save(user=self.user)
