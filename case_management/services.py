"""Case management services.

Business rules live here, not in the GraphQL layer: mobile queries the same schema and would
otherwise bypass them.
"""
import json
import contextvars
import logging
import uuid
from contextlib import contextmanager
from datetime import date, timedelta

from django.db import transaction
from django.utils import timezone

from core.services.utils import check_authentication, output_exception, output_result_success
from core.signals import register_service_signal

from case_management.apps import (
    MATERIAL_PAYMENT_FIELDS, NON_MATERIAL_PAYMENT_FIELDS, SYSTEM_HOUSEHOLD_DEACTIVATION_REASONS,
    CaseManagementConfig,
)
from case_management.models import (
    Channel, ChangeType, DeactivationMode, FollowUpCategory, FollowUpRemark, FollowUpStatus,
    HouseholdDeactivation, MemberDeactivation, PaymentChangeAudit, PendingDataUpdate,
    PendingStatus, PendingUpdateNote, ReviewStage, Severity, UpdateType,
)
from case_management import validation as v

logger = logging.getLogger(__name__)

TRACKED_PAYMENT_FIELDS = MATERIAL_PAYMENT_FIELDS | NON_MATERIAL_PAYMENT_FIELDS

_SINGLE_FIELD_CHANGE_TYPE = {
    'account_number': ChangeType.ACCOUNT_NUMBER,
    'fsp_type': ChangeType.PROVIDER,
    'fsp_name': ChangeType.PROVIDER,
    'account_name': ChangeType.ACCOUNT_NAME,
    'contact_phone': ChangeType.CONTACT_PHONE,
    'is_primary': ChangeType.PRIMARY_FLAG,
}

CLIENT_MUTATION_ID = 'client_mutation_id'
_IN_CASE_MANAGEMENT = contextvars.ContextVar('case_management_active', default=False)


def in_case_management():
    return _IN_CASE_MANAGEMENT.get()


def _fixing_unapplied(account):
    """An unapplied payment was approved in its payroll: its account fix is verified again, not pre-audited."""
    try:
        from tasaf_payment.returned import in_unapplied_flow
    except ImportError:
        return False
    return in_unapplied_flow(account)


@contextmanager
def _owning_the_change():
    """Marks writes this module performs so the signal consumer does not double-audit them."""
    token = _IN_CASE_MANAGEMENT.set(True)
    try:
        yield
    finally:
        _IN_CASE_MANAGEMENT.reset(token)


def classify(before, after):
    """Diff two payment field dicts. Returns (change_type, is_material, changed_fields)."""
    changed = {}
    for field in TRACKED_PAYMENT_FIELDS:
        if field not in after:
            continue
        old, new = before.get(field), after.get(field)
        if old != new:
            changed[field] = {'before': old, 'after': new}
    if not changed:
        return None, False, {}
    is_material = bool(set(changed) & MATERIAL_PAYMENT_FIELDS)
    if len(changed) > 1:
        change_type = ChangeType.MULTIPLE
    else:
        change_type = _SINGLE_FIELD_CHANGE_TYPE[next(iter(changed))]
    return change_type, is_material, changed


def resolve_channel(explicit=None, request=None):
    """Explicit argument, then the mutation's `mutationExtensions.channel`, then user agent."""
    if explicit:
        return explicit
    from case_management.mutation_context import current_channel
    declared = current_channel()
    if declared:
        return declared
    if request is not None:
        agent = (request.META.get('HTTP_USER_AGENT') or '').lower()
        if 'okhttp' in agent or 'dart' in agent or 'coremis-mobile' in agent:
            return Channel.MOBILE
    return Channel.WEB


def _service_result(fn):
    """Turn CaseValidationError into the openIMIS {'success': False, ...} envelope."""
    def wrapper(self, *args, **kwargs):
        try:
            return fn(self, *args, **kwargs)
        except v.CaseValidationError as exc:
            out = output_exception(model_name=fn.__qualname__, method=fn.__name__, exception=exc)
            out['code'] = exc.code
            out['payload'] = exc.payload
            return out
        except Exception as exc:
            logger.exception("case_management.%s failed", fn.__name__)
            return output_exception(model_name=fn.__qualname__, method=fn.__name__, exception=exc)
    wrapper.__name__ = fn.__name__
    wrapper.__qualname__ = fn.__qualname__
    return wrapper


def fsp_type_of(fsp_name):
    from tasaf_payment.charges import resolve_fsp_code
    from tasaf_payment.models import FspProfile, PaymentAccount
    from tasaf_payment.reports import fsp_names_for_code

    code = resolve_fsp_code(fsp_name)
    profile = FspProfile.objects.filter(is_deleted=False, fsp_code=code).exclude(fsp_type='').first()
    if profile:
        return profile.fsp_type
    types = set(PaymentAccount.objects.filter(is_deleted=False, fsp_name__in=fsp_names_for_code(code))
                .exclude(fsp_type='').values_list('fsp_type', flat=True).distinct()[:2])
    return types.pop() if len(types) == 1 else None


def normalise_payment_fields(account, fields):
    from tasaf_payment import msisdn
    from tasaf_payment.charges import resolve_fsp_code
    from tasaf_payment.masking import contains_mask, mask

    out = dict(fields)
    if contains_mask(out.get('account_number')):
        v.require(out['account_number'] == mask(account.account_number), v.CM_MASKED_NUMBER,
                  'Type the full new account number; the masked number cannot be saved')
        out.pop('account_number')
    if out.get('fsp_name') and account.fsp_name and \
            resolve_fsp_code(out['fsp_name']) == resolve_fsp_code(account.fsp_name):
        out.pop('fsp_name')
    if out.get('fsp_name') and not out.get('fsp_type'):
        inferred = fsp_type_of(out['fsp_name'])
        if inferred and inferred != account.fsp_type:
            out['fsp_type'] = inferred
    if out.get('account_number') and out.get('fsp_type', account.fsp_type) == 'MOBILE':
        out['account_number'] = msisdn.normalise(out['account_number'])
    return out


MOBILE_PROPOSAL = 'mobile_proposal'


def require_in_scope(user, group=None, pending=None):
    from individual.models import Group
    from case_management.models import _scope_to_user

    if pending is not None:
        allowed = PendingDataUpdate.get_queryset(PendingDataUpdate.objects.filter(pk=pending.pk), user).exists()
    elif group is not None:
        allowed = _scope_to_user(Group.objects.filter(pk=group.pk), user, 'location').exists()
    else:
        return
    v.require(allowed, v.CM_OUT_OF_SCOPE, 'This household is outside your districts')


def from_mobile(channel):
    return str(channel or '') == Channel.MOBILE


class MobileProposalService:

    def __init__(self, user):
        self.user = user

    @register_service_signal('case_mobile_proposal_service.propose')
    def propose(self, action, target, group, payload, update_type, severity, summary,
                channel=Channel.MOBILE, is_addition=False):
        record = PendingUpdateService(self.user).open(
            target=target, update_type=update_type, group=group, severity=severity,
            is_proposal=True, channel=channel, is_addition=is_addition,
            summary={'source': 'mobile', 'action': action, **summary},
            json_ext={MOBILE_PROPOSAL: {'action': action, 'payload': payload}})
        return output_result_success({'queued': True, 'pending_id': str(record.id)})


class PaymentChangeService:
    """Sole writer of PaymentChangeAudit."""

    def __init__(self, user):
        self.user = user

    def _queue_for_approval(self, entity, payload, summary):
        """Propose-then-apply: park the change as a tasks_management Task, change nothing yet.

        This is the shape the mobile app already uses (DATA_UPDATE_REQUESTS carries
        previousPayload/proposedPayload and is applied on review), and it is the safer order for
        a change that redirects money.
        """
        from django.contrib.contenttypes.models import ContentType
        from tasks_management.services import TaskService

        result = TaskService(self.user).create({
            'source': 'case_management',
            'entity_id': str(entity.pk),
            'entity_type': ContentType.objects.get_for_model(entity.__class__),
            'business_event': PAYMENT_CHANGE_EVENT,
            'business_status': {},
            'data': payload,
        })
        if not result.get('success'):
            raise v.CaseValidationError('CM_TASK_CREATE_FAILED', result.get('detail'))
        task_id = (result.get('data') or {}).get('id')
        self._list_for_decision(entity, task_id, payload)
        return output_result_success({'queued': True, 'task_id': task_id, **summary})

    def _list_for_decision(self, account, task_id, payload):
        """Put the queued change on Pending updates, where a checker with the decide right
        approves or rejects it; without this row the task reaches no one."""
        from tasks_management.models import Task

        task = Task.objects.filter(id=task_id).first()
        if task is None:
            return
        PendingUpdateService(self.user).open(
            target=account, update_type=UpdateType.PAYMENT_CHANGE, group=self._group_of(account),
            severity=Severity.CRITICAL, task=task, is_proposal=True,
            channel=payload.get('channel'),
            summary={'fields': sorted(payload.get('fields') or {}), 'reason_code': payload.get('reason_code'),
                     'source': 'payment_change'})

    @check_authentication
    @register_service_signal('case_payment_service.update_details')
    @_service_result
    def update_details(self, payment_account_id, fields, reason_code=None, reason_text=None,
                       version=None, channel=None, request=None, _approved=False):
        from tasaf_payment.models import PaymentAccount, PreAuditStatus, VerificationStatus

        account = PaymentAccount.objects.filter(id=payment_account_id, is_deleted=False).first()
        v.require(account, v.CM_NOT_FOUND, 'Payment account not found')
        require_in_scope(self.user, self._group_of(account))
        v.validate_version(account, version)
        v.require('contact_phone' not in fields, v.CM_USE_PHONE_MUTATION,
                  'Use the phone update to change contact_phone')

        channel = resolve_channel(channel, request)
        fields = normalise_payment_fields(account, fields)
        before = {f: getattr(account, f) for f in TRACKED_PAYMENT_FIELDS}
        change_type, is_material, changed = classify(before, fields)
        v.require(changed, v.CM_NO_CHANGE, 'Nothing was changed')
        if 'account_number' in fields or 'fsp_type' in fields:
            v.validate_mobile_account(fields.get('fsp_type', account.fsp_type),
                                      fields.get('account_number', account.account_number))
        if {'account_number', 'fsp_type', 'fsp_name'} & set(fields):
            v.validate_mobile_provider(fields.get('fsp_type', account.fsp_type),
                                       fields.get('fsp_name', account.fsp_name),
                                       fields.get('account_number', account.account_number))

        v.validate_reason(
            reason_code, reason_text,
            CaseManagementConfig.payment_change_reasons,
            required=is_material and CaseManagementConfig.enforce_payment_change_reason,
            min_text_length=CaseManagementConfig.reason_text_min_length)

        if is_material:
            from tasaf_payment.services import account_payment_in_flight
            v.require(not account_payment_in_flight(account.id), v.CM_PAYMENT_IN_FLIGHT,
                      'A payment to this account is still in progress; change it once that payment has finished')

        if not _approved and (from_mobile(channel) or (
                is_material and CaseManagementConfig.payment_change_requires_approval)):
            return self._queue_for_approval(
                account,
                {'payment_account_id': str(payment_account_id),
                 'fields': {k: d['after'] for k, d in changed.items()},
                 'previous': {k: d['before'] for k, d in changed.items()},
                 'reason_code': reason_code, 'reason_text': reason_text,
                 'channel': str(channel)},
                {'change_type': str(change_type), 'is_material': True})

        with _owning_the_change(), transaction.atomic():
            previous_verification = account.verification_status
            previous_pre_audit = account.pre_audit_status
            for field, delta in changed.items():
                setattr(account, field, delta['after'])
            if is_material:
                account.verification_status = VerificationStatus.PENDING
                if not _fixing_unapplied(account):
                    account.pre_audit_status = PreAuditStatus.PENDING
            if (changed.get('is_primary') or {}).get('after'):
                self._clear_other_primaries(account, reason_code, channel)
            account.save(user=self.user)

            audit = PaymentChangeAudit(
                payment_account=account,
                group_beneficiary_id=account.group_beneficiary_id,
                change_type=change_type,
                is_material=is_material,
                changed_fields=changed,
                reason_code=reason_code,
                reason_text=reason_text,
                channel=channel,
                previous_verification_status=previous_verification,
                previous_pre_audit_status=previous_pre_audit,
            )
            audit.save(user=self.user)
            if is_material:
                self._resolve_payment_failures(account, audit)

            approval_request = None
            if is_material and CaseManagementConfig.enable_payment_change_approval:
                approval_request = self._open_approval(account, audit)
                if approval_request:
                    audit.approval_request = approval_request
                    audit.save(user=self.user)
            if is_material and not _approved:
                PendingUpdateService(self.user).open(
                    target=account, update_type=UpdateType.PAYMENT_CHANGE,
                    severity=Severity.CRITICAL,
                    group=self._group_of(account),
                    approval_request=approval_request, channel=channel,
                    summary={'change_type': str(change_type),
                             'fields': sorted(changed),
                             'reason_code': reason_code})
        return output_result_success({'id': str(audit.id), 'is_material': is_material,
                                      'change_type': str(change_type)})

    @check_authentication
    @register_service_signal('case_payment_service.add_account')
    @_service_result
    def add_account(self, group_id, account_number, fsp_name, fsp_type=None, account_name=None,
                    contact_phone=None, reason_text=None, channel=None, request=None, _approved=False):
        from individual.models import Group
        from social_protection.models import BeneficiaryStatus, GroupBeneficiary
        from tasaf_payment.models import PaymentAccount

        group = Group.objects.filter(id=group_id, is_deleted=False).first()
        v.require(group, v.CM_NOT_FOUND, 'Household not found')
        require_in_scope(self.user, group)
        beneficiary = (GroupBeneficiary.objects
                       .filter(group=group, is_deleted=False, status=BeneficiaryStatus.ACTIVE)
                       .order_by('-date_created').first())
        v.require(beneficiary, v.CM_HOUSEHOLD_INACTIVE, 'The household is not an active beneficiary')
        existing = PaymentAccount.objects.filter(
            is_deleted=False, group_beneficiary__group=group).order_by('-is_primary').first()
        v.require(existing is None, v.CM_ACCOUNT_EXISTS,
                  'The household already has a payment account; change it instead',
                  {'payment_account_id': str(existing.id) if existing else None})

        fsp_type = fsp_type or fsp_type_of(fsp_name)
        v.require(fsp_name and fsp_type in ('MOBILE', 'BANK'), v.CM_UNKNOWN_PROVIDER,
                  'Choose a provider from the provider list', {'fsp_name': fsp_name})
        fields = normalise_payment_fields(PaymentAccount(fsp_type=fsp_type),
                                          {'account_number': (account_number or '').strip(),
                                           'fsp_type': fsp_type})
        account_number = fields['account_number']
        if fsp_type == 'MOBILE':
            v.validate_mobile_account(fsp_type, account_number)
            v.validate_mobile_provider(fsp_type, fsp_name, account_number)
        else:
            account_number = account_number.replace(' ', '').replace('-', '')
            v.require(account_number.isdigit() and len(account_number) >= 5, v.CM_INVALID_BANK_ACCOUNT,
                      'Enter the bank account number: digits only, at least 5')
        phone = v.validate_phone(contact_phone) if contact_phone else None

        channel = resolve_channel(channel, request)
        if from_mobile(channel) and not _approved:
            return MobileProposalService(self.user).propose(
                'add_account', group, group,
                {'group_id': str(group.id), 'account_number': account_number, 'fsp_name': fsp_name,
                 'fsp_type': fsp_type, 'account_name': account_name, 'contact_phone': phone,
                 'reason_text': reason_text, 'channel': str(channel)},
                UpdateType.PAYMENT_CHANGE, Severity.CRITICAL,
                {'change_type': str(ChangeType.ACCOUNT_ADDED), 'fields': ['account_number', 'fsp_name', 'fsp_type']},
                is_addition=True)
        with _owning_the_change(), transaction.atomic():
            account = PaymentAccount(
                group_beneficiary=beneficiary, account_number=account_number,
                account_name=(account_name or '').strip() or None, fsp_type=fsp_type,
                fsp_name=fsp_name.strip(), is_primary=True, contact_phone=phone)
            account.save(user=self.user)
            changed = {f: {'before': None, 'after': getattr(account, f)}
                       for f in ('account_number', 'fsp_type', 'fsp_name', 'account_name', 'contact_phone')
                       if getattr(account, f)}
            audit = PaymentChangeAudit(
                payment_account=account, group_beneficiary_id=beneficiary.id,
                change_type=ChangeType.ACCOUNT_ADDED, is_material=True, changed_fields=changed,
                reason_text=reason_text, channel=channel)
            audit.save(user=self.user)
            if not _approved:
                PendingUpdateService(self.user).open(
                    target=account, update_type=UpdateType.PAYMENT_CHANGE, group=group,
                    severity=Severity.WARNING, channel=channel,
                    summary={'change_type': str(ChangeType.ACCOUNT_ADDED), 'fields': sorted(changed)})
        return output_result_success({'id': str(account.id), 'audit_id': str(audit.id)})

    def _clear_other_primaries(self, account, reason_code, channel):
        """One primary per household: making this account primary clears the other one, with its own audit row."""
        from tasaf_payment.models import PaymentAccount
        others = PaymentAccount.objects.filter(group_id=account.household_id(), is_primary=True,
                                               is_deleted=False).exclude(id=account.id)
        for other in others:
            other.is_primary = False
            other.save(user=self.user)
            PaymentChangeAudit(
                payment_account=other, group_beneficiary_id=other.group_beneficiary_id,
                change_type=ChangeType.PRIMARY_FLAG, is_material=False,
                changed_fields={'is_primary': {'before': True, 'after': False}},
                reason_code=reason_code, reason_text='Another account of the household was made primary',
                channel=channel,
            ).save(user=self.user)

    def _resolve_payment_failures(self, account, audit):
        from case_management.models import OPEN_FOLLOW_UP_STATUSES
        open_failures = FollowUpRemark.objects.filter(
            category=FollowUpCategory.PAYMENT_FAILURE, paylist_item__payment_account=account,
            status__in=OPEN_FOLLOW_UP_STATUSES, is_deleted=False)
        for record in open_failures:
            record.status = FollowUpStatus.RESOLVED
            record.resolved_at = timezone.now()
            record.resolution_note = (f'Payment details corrected (change {audit.id}); the account '
                                      f'is verified again before it is paid.')
            record.save(user=self.user)
        try:
            from tasaf_payment.unapplied import apply_provider_change
        except ImportError:
            return
        apply_provider_change(account, self.user)

    @check_authentication
    @register_service_signal('case_payment_service.update_phone')
    @_service_result
    def update_phone(self, payment_account_id, contact_phone, version=None,
                     channel=None, request=None, _approved=False):
        from tasaf_payment.models import PaymentAccount

        account = PaymentAccount.objects.filter(id=payment_account_id, is_deleted=False).first()
        v.require(account, v.CM_NOT_FOUND, 'Payment account not found')
        require_in_scope(self.user, self._group_of(account))
        v.validate_version(account, version)
        phone = v.validate_phone(contact_phone)

        channel = resolve_channel(channel, request)
        v.require(phone != (account.contact_phone or ''), v.CM_NO_CHANGE, 'Nothing was changed')
        if from_mobile(channel) and not _approved:
            return MobileProposalService(self.user).propose(
                'update_phone', account, self._group_of(account),
                {'payment_account_id': str(account.id), 'contact_phone': phone, 'channel': str(channel)},
                UpdateType.PAYMENT_CHANGE, Severity.INFO,
                {'change_type': str(ChangeType.CONTACT_PHONE), 'fields': ['contact_phone']})

        with _owning_the_change(), transaction.atomic():
            changed = {'contact_phone': {'before': account.contact_phone, 'after': phone}}
            account.contact_phone = phone
            account.save(user=self.user)

            audit = PaymentChangeAudit(
                payment_account=account,
                group_beneficiary_id=account.group_beneficiary_id,
                change_type=ChangeType.CONTACT_PHONE,
                is_material=False,
                changed_fields=changed,
                channel=channel,
            )
            audit.save(user=self.user)

            if not _approved:
                PendingUpdateService(self.user).open(
                    target=account, update_type=UpdateType.PAYMENT_CHANGE,
                    severity=Severity.INFO, group=self._group_of(account), channel=channel,
                    summary={'change_type': str(ChangeType.CONTACT_PHONE)})
        return output_result_success({'id': str(audit.id), 'is_material': False})

    def _open_approval(self, account, audit):
        from approval.services import ApprovalService

        result = ApprovalService(self.user).request_approval(
            entity=account,
            flow_code=CaseManagementConfig.payment_change_approval_flow,
            summary={'change_type': str(audit.change_type),
                     'fields': sorted(audit.changed_fields or {}),
                     'reason_code': audit.reason_code,
                     'audit_id': str(audit.id)})
        if not result.get('success'):
            logger.warning("case_management: could not open approval (%s)", result.get('detail'))
            return None
        from approval.models import ApprovalRequest
        return ApprovalRequest.objects.filter(id=(result.get('data') or {}).get('id')).first()

    @staticmethod
    def _group_of(account):
        gb = account.group_beneficiary
        return gb.group if gb else None


PAYMENT_CHANGE_EVENT = 'case_management.payment_change'
DEACTIVATE_MEMBER_EVENT = 'case_management.deactivate_member'
DEACTIVATE_HOUSEHOLD_EVENT = 'case_management.deactivate_household'


class HouseholdCaseService:
    """Deactivation, reactivation and representative changes. Delegates state to owning services."""

    DECEASED = 'DECEASED'

    def __init__(self, user):
        self.user = user

    def _queue_for_approval(self, business_event, entity, payload, summary):
        """Maker-checker: park the change as a tasks_management Task instead of applying it.

        The task carries the whole payload; `on_deactivation_task_complete` replays it against the
        service with approval bypassed once a checker completes the task. Nothing is written to the
        household or member until then.
        """
        from django.contrib.contenttypes.models import ContentType
        from tasks_management.services import TaskService

        result = TaskService(self.user).create({
            'source': 'case_management',
            'entity_id': str(entity.pk),
            'entity_type': ContentType.objects.get_for_model(entity.__class__),
            'business_event': business_event,
            'business_status': {},
            'data': {k: (v.isoformat() if hasattr(v, 'isoformat') else v)
                     for k, v in payload.items()},
        })
        if not result.get('success'):
            raise v.CaseValidationError('CM_TASK_CREATE_FAILED', result.get('detail'))
        task_id = (result.get('data') or {}).get('id')
        self._list_for_decision(business_event, entity, task_id, payload)
        return output_result_success({
            'queued': True,
            'task_id': task_id,
            **summary,
        })

    def _list_for_decision(self, business_event, entity, task_id, payload):
        from tasks_management.models import Task

        task = Task.objects.filter(id=task_id).first()
        if task is None:
            return
        group = getattr(entity, 'group', None) or entity
        PendingUpdateService(self.user).open(
            target=entity, update_type=UpdateType.DEACTIVATION, group=group,
            severity=Severity.CRITICAL, task=task, is_proposal=True,
            summary={'source': 'deactivation', 'event': business_event,
                     'mode': payload.get('mode'), 'reason_code': payload.get('reason_code')})

    @check_authentication
    @register_service_signal('case_household_service.deactivate_household')
    @_service_result
    def deactivate_household(self, group_id, mode, reason_code, effective_date,
                             reason_text=None, version=None, _approved=False):
        from individual.models import Group, GroupIndividual
        from social_protection.models import GroupBeneficiary

        group = Group.objects.filter(id=group_id, is_deleted=False).first()
        v.require(group, v.CM_NOT_FOUND, 'Household not found')
        require_in_scope(self.user, group)
        v.validate_version(group, version)
        v.validate_reason(reason_code, reason_text,
                          list(CaseManagementConfig.household_deactivation_reasons)
                          + (SYSTEM_HOUSEHOLD_DEACTIVATION_REASONS if _approved else []),
                          required=True,
                          min_text_length=CaseManagementConfig.reason_text_min_length)
        v.validate_effective_date(effective_date)

        beneficiary = GroupBeneficiary.objects.filter(
            group=group, is_deleted=False).exclude(status='SUSPENDED').first()
        v.require(beneficiary, v.CM_ALREADY_DEACTIVATED, 'Household is not active')

        if (reason_code == 'DECEASED'
                and CaseManagementConfig.household_deceased_requires_single_member):
            member_count = GroupIndividual.objects.filter(
                group=group, is_deleted=False, is_active=True).count()
            v.require(member_count <= 1, v.CM_DECEASED_NOT_SINGLE_MEMBER,
                      'DECEASED applies only to a household with a single member; '
                      'deactivate the individual members instead',
                      {'member_count': member_count})

        if mode == DeactivationMode.PERMANENT:
            active = list(GroupIndividual.objects
                          .filter(group=group, is_deleted=False, is_active=True)
                          .select_related('individual'))
            v.validate_no_active_members(active)
            self._require_no_payment_in_flight(group)

        if not _approved and (CaseManagementConfig.deactivation_requires_approval
                              or from_mobile(resolve_channel())):
            return self._queue_for_approval(
                DEACTIVATE_HOUSEHOLD_EVENT, group,
                {'group_id': str(group_id), 'mode': mode, 'reason_code': reason_code,
                 'reason_text': reason_text, 'effective_date': effective_date},
                {'group_code': group.code, 'mode': str(mode)})

        with transaction.atomic():
            previous_status = beneficiary.status
            self._set_beneficiary_status(beneficiary, 'SUSPENDED')
            record = HouseholdDeactivation(
                group=group, group_beneficiary=beneficiary, mode=mode,
                reason_code=reason_code, reason_text=reason_text,
                effective_date=effective_date, previous_status=previous_status)
            record.save(user=self.user)
        return output_result_success({'id': str(record.id), 'mode': str(mode)})

    @check_authentication
    @register_service_signal('case_household_service.reactivate_household')
    @_service_result
    def reactivate_household(self, group_id, reason_text=None, _approved=False):
        from individual.models import Group

        group = Group.objects.filter(id=group_id, is_deleted=False).first()
        v.require(group, v.CM_NOT_FOUND, 'Household not found')
        record = (HouseholdDeactivation.objects
                  .filter(group=group, reactivated_at__isnull=True, is_deleted=False)
                  .order_by('-date_created').first())
        v.require(record, v.CM_NOT_DEACTIVATED, 'Household is not deactivated')
        require_in_scope(self.user, group)
        if from_mobile(resolve_channel()) and not _approved:
            return MobileProposalService(self.user).propose(
                'reactivate_household', group, group,
                {'group_id': str(group.id), 'reason_text': reason_text},
                UpdateType.DEACTIVATION, Severity.CRITICAL,
                {'reactivation': True, 'restores_status': record.previous_status, 'reason': reason_text})

        with transaction.atomic():
            if record.group_beneficiary_id:
                self._set_beneficiary_status(record.group_beneficiary, record.previous_status)
            record.reactivated_at = timezone.now()
            record.reactivated_by = self.user
            record.reactivation_reason = reason_text
            record.save(user=self.user)
        return output_result_success({'id': str(record.id),
                                      'restored_status': record.previous_status})

    @check_authentication
    @register_service_signal('case_household_service.reactivate_member')
    @_service_result
    def reactivate_member(self, group_individual_id, reason_text=None, _approved=False):
        record = (MemberDeactivation.objects
                  .filter(group_individual_id=group_individual_id,
                          reactivated_at__isnull=True, is_deleted=False)
                  .order_by('-date_created').first())
        v.require(record, v.CM_NOT_DEACTIVATED, 'Member is not deactivated')
        require_in_scope(self.user, record.group)
        if from_mobile(resolve_channel()) and not _approved:
            return MobileProposalService(self.user).propose(
                'reactivate_member', record.group_individual, record.group,
                {'group_individual_id': str(group_individual_id), 'reason_text': reason_text},
                UpdateType.DEACTIVATION, Severity.CRITICAL,
                {'reactivation': True, 'reason': reason_text})

        with transaction.atomic():
            if record.propagation_id:
                # a DECEASED cascade is reversed as one unit, never member by member
                return self._reverse(record.propagation_id, reason_text)
            record.reactivation_reason = reason_text
            self._restore_membership(record)
        return output_result_success({'id': str(record.id), 'restored': 1})

    def _reverse(self, propagation_id, reason_text):
        records = list(MemberDeactivation.objects.filter(
            propagation_id=propagation_id, reactivated_at__isnull=True, is_deleted=False))
        individual = records[0].individual if records else None
        for record in records:
            record.reactivation_reason = reason_text
            self._restore_membership(record)
        if individual:
            json_ext = dict(individual.json_ext or {})
            json_ext.pop('deceased', None)
            individual.json_ext = json_ext
            individual.save(user=self.user)
        return output_result_success({'restored': len(records),
                                      'propagation_id': str(propagation_id)})

    @check_authentication
    @register_service_signal('case_household_service.deactivate_member')
    @_service_result
    def deactivate_member(self, group_individual_id, reason_code, effective_date,
                          reason_text=None, date_of_death=None, successors=None, version=None,
                          person_level=False, _approved=False):
        from individual.models import GroupIndividual

        membership = GroupIndividual.objects.filter(
            id=group_individual_id, is_deleted=False).select_related('individual').first()
        v.require(membership, v.CM_NOT_FOUND, 'Member not found')
        require_in_scope(self.user, membership.group)
        v.validate_version(membership, version)
        v.validate_reason(reason_code, reason_text,
                          CaseManagementConfig.member_deactivation_reasons,
                          required=True,
                          min_text_length=CaseManagementConfig.reason_text_min_length)
        v.validate_effective_date(effective_date)
        successors = successors or {}
        if not (reason_code == self.DECEASED or person_level) and self._is_representative(membership) \
                and self._has_successor_candidate(membership):
            v.validate_successors([membership.group_id], successors)

        if not _approved and (CaseManagementConfig.deactivation_requires_approval
                              or from_mobile(resolve_channel())):
            return self._queue_for_approval(
                DEACTIVATE_MEMBER_EVENT, membership,
                {'group_individual_id': str(group_individual_id), 'reason_code': reason_code,
                 'reason_text': reason_text, 'effective_date': effective_date,
                 'date_of_death': date_of_death, 'successors': successors,
                 'person_level': person_level},
                {'member': f'{membership.individual.first_name} '
                           f'{membership.individual.last_name}'.strip()})


        if reason_code == self.DECEASED or person_level:
            return self._deactivate_person(
                membership.individual, reason_code, reason_text, effective_date,
                date_of_death, successors)

        with transaction.atomic():
            record = self._end_membership(
                membership, reason_code, reason_text, effective_date,
                successor_id=successors.get(str(membership.group_id)),
                propagation_id=None, is_person_level=False)
        return output_result_success({'id': str(record.id), 'memberships_ended': 1})

    def _deactivate_person(self, individual, reason_code, reason_text, effective_date,
                           date_of_death, successors):
        """Death is a fact about the person: end every membership under one propagation_id."""
        from individual.models import GroupIndividual
        from social_protection.models import Beneficiary

        memberships = list(GroupIndividual.objects
                           .filter(individual=individual, is_deleted=False, is_active=True)
                           .select_related('group'))
        v.require(memberships, v.CM_NOT_FOUND, 'No active membership for this person')

        represented = [m.group_id for m in memberships
                       if self._is_representative(m) and self._has_successor_candidate(m)]
        v.validate_successors(represented, successors)

        propagation_id = uuid.uuid4()
        with transaction.atomic():
            records = [
                self._end_membership(
                    m, reason_code, reason_text, effective_date,
                    successor_id=successors.get(str(m.group_id)),
                    propagation_id=propagation_id, is_person_level=True,
                    date_of_death=date_of_death)
                for m in memberships
            ]
            individual.json_ext = {**(individual.json_ext or {}), 'deceased': {
                'date_of_death': date_of_death.isoformat() if date_of_death else None,
                'recorded_at': timezone.now().isoformat(),
                'propagation_id': str(propagation_id),
                'blocks_reenrolment': True,
            }}
            individual.save(user=self.user)

            suspended = 0
            for b in Beneficiary.objects.filter(individual=individual, is_deleted=False).exclude(
                    status='SUSPENDED'):
                self._set_beneficiary_status(b, 'SUSPENDED')
                suspended += 1

        return output_result_success({
            'propagation_id': str(propagation_id),
            'memberships_ended': len(records),
            'beneficiaries_suspended': suspended,
        })

    @check_authentication
    @_service_result
    def reverse_propagation(self, propagation_id, reason_text=None):
        """Undo a DECEASED cascade recorded in error, as one unit."""
        records = list(MemberDeactivation.objects.filter(
            propagation_id=propagation_id, reactivated_at__isnull=True, is_deleted=False))
        v.require(records, v.CM_NOT_DEACTIVATED, 'No open cascade with that id')

        with transaction.atomic():
            individual = records[0].individual
            for record in records:
                self._restore_membership(record)
            json_ext = dict(individual.json_ext or {})
            json_ext.pop('deceased', None)
            individual.json_ext = json_ext
            individual.save(user=self.user)
        return output_result_success({'restored': len(records)})

    @check_authentication
    @register_service_signal('case_household_service.add_member')
    @_service_result
    def add_member(self, group_id, first_name, last_name, dob, role=None, recipient_type=None,
                   json_ext=None, reason_text=None, channel=None, school=None, disabilities=None,
                   submitted_by=None, _approved=False):
        from case_management import school_disability as answers
        from individual.models import Group, GroupIndividual
        from individual.services import GroupIndividualService, IndividualService

        group = Group.objects.filter(id=group_id, is_deleted=False).first()
        v.require(group, v.CM_NOT_FOUND, 'Household not found')
        require_in_scope(self.user, group)
        first_name, last_name = (first_name or '').strip(), (last_name or '').strip()
        v.require(first_name and last_name, v.CM_INVALID_MEMBER, 'First and last name are required')
        if isinstance(dob, str):
            try:
                dob = date.fromisoformat(dob)
            except ValueError:
                dob = None
        v.require(isinstance(dob, date) and dob <= date.today(), v.CM_INVALID_MEMBER,
                  'A date of birth, not in the future, is required')
        if role in GroupIndividual.Role.names:
            role = GroupIndividual.Role[role].value
        if recipient_type in GroupIndividual.RecipientType.names:
            recipient_type = GroupIndividual.RecipientType[recipient_type].value
        v.require(not role or role in GroupIndividual.Role.values, v.CM_INVALID_MEMBER,
                  f'Unknown role {role}', {'allowed': list(GroupIndividual.Role.values)})
        v.require(not recipient_type or recipient_type in GroupIndividual.RecipientType.values,
                  v.CM_INVALID_MEMBER, f'Unknown recipient type {recipient_type}')
        if isinstance(json_ext, str):
            json_ext = json.loads(json_ext or '{}')
        v.require(json_ext is None or isinstance(json_ext, dict), v.CM_INVALID_MEMBER,
                  'jsonExt must be an object')
        existing = GroupIndividual.objects.filter(
            group=group, is_deleted=False, individual__first_name__iexact=first_name,
            individual__last_name__iexact=last_name, individual__dob=dob).first()
        v.require(existing is None, v.CM_MEMBER_EXISTS, 'This person is already in the household',
                  {'group_individual_id': str(existing.id) if existing else None})
        if school:
            disabilities = answers.clean_answers(school, disabilities)

        if not _approved:
            payload = {'group_id': str(group.id), 'first_name': first_name, 'last_name': last_name,
                       'dob': dob.isoformat(), 'role': role, 'recipient_type': recipient_type,
                       'json_ext': json_ext or {}, 'reason_text': reason_text}
            fields = ['first_name', 'last_name', 'dob', 'role', 'recipient_type']
            summary = {'fields': fields, 'name': f'{first_name} {last_name}', 'reason': reason_text}
            if school:
                shown = {**{f: payload[f] for f in fields}, **answers.shown(school, disabilities)}
                summary['changes'] = {f: {'before': None, 'after': value} for f, value in shown.items()}
                payload.update(school=school, disabilities=disabilities, submitted_by=self.user.username)
            return MobileProposalService(self.user).propose(
                'add_member', group, group, payload,
                UpdateType.MEMBER_UPDATE,
                Severity.CRITICAL if recipient_type == 'PRIMARY' else Severity.WARNING,
                summary, channel=resolve_channel(channel), is_addition=True)

        json_ext = {k: value for k, value in (json_ext or {}).items() if k != answers.CONFIRMED}
        if school:
            json_ext.update(answers.answer_values(school, disabilities, submitted_by))
        with transaction.atomic():
            person = IndividualService(self.user).create({
                'first_name': first_name, 'last_name': last_name, 'dob': dob,
                'json_ext': json_ext, 'location_id': group.location_id})
            v.require(person.get('success'), v.CM_INVALID_MEMBER, person.get('detail'))
            membership = GroupIndividualService(self.user).create({
                'group_id': group.id, 'individual_id': person['data']['id'],
                'role': role, 'recipient_type': recipient_type})
            v.require(membership.get('success'), v.CM_INVALID_MEMBER, membership.get('detail'))
            answers.settle_household(group, self.user)
        return output_result_success({'individual_id': person['data']['id'],
                                      'group_individual_id': membership['data']['id']})

    @check_authentication
    @_service_result
    def update_representative(self, group_individual_id, role=None, recipient_type=None,
                              reason_text=None, version=None, _approved=False):
        """Wraps the individual module's alignment service to add reason and audit."""
        from individual.models import GroupIndividual

        membership = GroupIndividual.objects.filter(
            id=group_individual_id, is_deleted=False).first()
        v.require(membership, v.CM_NOT_FOUND, 'Member not found')
        require_in_scope(self.user, membership.group)
        v.validate_version(membership, version)
        if from_mobile(resolve_channel()) and not _approved:
            return MobileProposalService(self.user).propose(
                'update_representative', membership, membership.group,
                {'group_individual_id': str(membership.id), 'role': role,
                 'recipient_type': recipient_type, 'reason_text': reason_text},
                UpdateType.REPRESENTATIVE_CHANGE, Severity.CRITICAL,
                {'fields': [f for f, value in (('role', role), ('recipient_type', recipient_type)) if value],
                 'role': role, 'recipient_type': recipient_type, 'reason': reason_text})

        with transaction.atomic():
            self._take_over(membership, role=role, recipient_type=recipient_type)
            if not _approved:
                PendingUpdateService(self.user).open(
                    target=membership, update_type=UpdateType.REPRESENTATIVE_CHANGE,
                    severity=Severity.WARNING, group=membership.group,
                    summary={'role': role, 'recipient_type': recipient_type,
                             'reason': reason_text})
        return output_result_success({'id': str(membership.id)})

    def _end_membership(self, membership, reason_code, reason_text, effective_date,
                        successor_id, propagation_id, is_person_level, date_of_death=None):
        from individual.models import GroupIndividual
        from individual.services import GroupIndividualService

        was_representative = self._is_representative(membership)
        record = MemberDeactivation(
            group_individual=membership,
            individual=membership.individual,
            group=membership.group,
            reason_code=reason_code, reason_text=reason_text,
            effective_date=effective_date, date_of_death=date_of_death,
            was_representative=was_representative,
            successor_group_individual_id=successor_id,
            propagation_id=propagation_id,
            is_person_level=is_person_level)
        record.save(user=self.user)

        if successor_id:
            self._promote_successor(successor_id, membership)
        GroupIndividual.objects.filter(pk=membership.pk).update(is_active=False)
        from case_management.school_disability import settle_household
        settle_household(membership.group, self.user)
        return record

    def _restore_membership(self, record):
        from individual.models import GroupIndividual

        membership = GroupIndividual.objects.filter(id=record.group_individual_id).first()
        if membership:
            GroupIndividual.objects.filter(pk=membership.pk).update(
                is_active=True, is_deleted=False)
        record.reactivated_at = timezone.now()
        record.reactivated_by = self.user
        record.save(user=self.user)
        if membership:
            from case_management.school_disability import settle_household
            settle_household(membership.group, self.user)

    @staticmethod
    def _has_successor_candidate(membership):
        from individual.models import GroupIndividual
        from case_management.models import MemberDeactivation

        return GroupIndividual.objects.filter(
            group_id=membership.group_id, is_deleted=False, is_active=True,
        ).exclude(id=membership.id).exists()

    def _promote_successor(self, successor_id, outgoing):
        from individual.models import GroupIndividual

        successor = GroupIndividual.objects.filter(id=successor_id, is_deleted=False).first()
        v.require(successor, v.CM_NOT_FOUND, 'Successor not found')
        v.require(successor.group_id == outgoing.group_id, v.CM_SUCCESSOR_REQUIRED,
                  'The successor must belong to the same household')
        self._take_over(
            successor,
            role=GroupIndividual.Role.HEAD if outgoing.role == GroupIndividual.Role.HEAD else None,
            recipient_type=(GroupIndividual.RecipientType.PRIMARY
                            if outgoing.recipient_type == GroupIndividual.RecipientType.PRIMARY else None))

    def _take_over(self, member, role=None, recipient_type=None):
        from individual.models import GroupIndividual

        others = GroupIndividual.objects.filter(
            group_id=member.group_id, is_deleted=False).exclude(pk=member.pk)
        if role == GroupIndividual.Role.HEAD:
            others.filter(role=GroupIndividual.Role.HEAD).update(role=None)
        if recipient_type == GroupIndividual.RecipientType.PRIMARY:
            others.filter(recipient_type=GroupIndividual.RecipientType.PRIMARY).update(recipient_type=None)
        if role:
            member.role = role
        if recipient_type:
            member.recipient_type = recipient_type
        member.save(user=self.user)

    @staticmethod
    def _is_representative(membership):
        from individual.models import GroupIndividual
        return (membership.role == GroupIndividual.Role.HEAD
                or membership.recipient_type == GroupIndividual.RecipientType.PRIMARY)

    def _set_beneficiary_status(self, beneficiary, status):
        """Status is owned by social_protection; go through its service so its signal fires.

        benefit_plan_id must be sent even when only status changes: upstream's
        would_exceed_max_active_beneficiaries() calls BenefitPlan.objects.get(id=...) before
        testing the status, so omitting it raises DoesNotExist.
        """
        from social_protection.services import BeneficiaryService, GroupBeneficiaryService
        from social_protection.models import GroupBeneficiary

        service_cls = (GroupBeneficiaryService if isinstance(beneficiary, GroupBeneficiary)
                       else BeneficiaryService)
        result = service_cls(self.user).update({
            'id': str(beneficiary.id),
            'status': status,
            'benefit_plan_id': str(beneficiary.benefit_plan_id),
        })
        if not result.get('success'):
            raise v.CaseValidationError('CM_STATUS_UPDATE_FAILED', result.get('detail'))

    @staticmethod
    def _require_no_payment_in_flight(group):
        from tasaf_payment.models import PaylistItem, PaylistItemStatus, PaylistStatus

        in_flight = PaylistItem.objects.filter(
            payment_account__group_beneficiary__group=group, is_deleted=False,
            status__in=[PaylistItemStatus.PENDING, PaylistItemStatus.PROCESSED],
        ).exclude(paylist__status=PaylistStatus.REJECTED_AT_APPROVAL).exists()
        v.require(not in_flight, v.CM_PAYMENT_IN_FLIGHT,
                  'A payment is in flight for this household')


class FollowUpService:

    def __init__(self, user):
        self.user = user

    @check_authentication
    @register_service_signal('case_followup_service.add')
    @_service_result
    def add(self, group_id, category, remark, priority=None, assigned_to_id=None,
            assigned_role_id=None, due_date=None, payment_change_audit_id=None,
            paylist_item_id=None, ticket_id=None, parent_remark_id=None):
        from individual.models import Group

        group = Group.objects.filter(id=group_id, is_deleted=False).first()
        v.require(group, v.CM_NOT_FOUND, 'Household not found')
        require_in_scope(self.user, group)
        v.require(remark and len(remark.strip()) >= 5, v.CM_REASON_TEXT_REQUIRED,
                  'Write at least a few words')
        links = [payment_change_audit_id, paylist_item_id, ticket_id]
        v.require(len([x for x in links if x]) <= 1, v.CM_NO_CHANGE,
                  'Link the remark to at most one source')

        if due_date is None:
            due_date = date.today() + timedelta(days=CaseManagementConfig.followup_default_sla_days)

        record = FollowUpRemark(
            group=group, category=category, remark=remark.strip(),
            priority=priority or 'NORMAL', assigned_to_id=assigned_to_id,
            assigned_role_id=assigned_role_id, due_date=due_date,
            payment_change_audit_id=payment_change_audit_id,
            paylist_item_id=paylist_item_id, ticket_id=ticket_id,
            parent_remark_id=parent_remark_id)
        record.save(user=self.user)
        return output_result_success({'id': str(record.id)})

    @check_authentication
    @register_service_signal('case_followup_service.update_status')
    @_service_result
    def update_status(self, remark_id, status, resolution_note=None, version=None):
        record = FollowUpRemark.objects.filter(id=remark_id, is_deleted=False).first()
        v.require(record, v.CM_NOT_FOUND, 'Remark not found')
        require_in_scope(self.user, record.group)
        v.validate_version(record, version)
        v.require(status != record.status, v.CM_NO_CHANGE, 'Nothing was changed')

        if status == FollowUpStatus.RESOLVED:
            v.require(resolution_note and resolution_note.strip(), v.CM_REASON_TEXT_REQUIRED,
                      'Describe how it was resolved')
            record.resolved_at = timezone.now()
            record.resolution_note = resolution_note.strip()
        if status == FollowUpStatus.ESCALATED:
            record.escalated_at = timezone.now()
        record.status = status
        record.save(user=self.user)
        return output_result_success({'id': str(record.id), 'status': status})

    @check_authentication
    @_service_result
    def assign(self, remark_id, assigned_to_id=None, assigned_role_id=None, version=None):
        record = FollowUpRemark.objects.filter(id=remark_id, is_deleted=False).first()
        v.require(record, v.CM_NOT_FOUND, 'Remark not found')
        require_in_scope(self.user, record.group)
        v.validate_version(record, version)
        record.assigned_to_id = assigned_to_id
        record.assigned_role_id = assigned_role_id
        record.save(user=self.user)
        return output_result_success({'id': str(record.id)})

    @staticmethod
    def overdue_queryset():
        from case_management.models import OPEN_FOLLOW_UP_STATUSES
        return FollowUpRemark.objects.filter(
            status__in=OPEN_FOLLOW_UP_STATUSES, resolved_at__isnull=True,
            is_deleted=False, due_date__lt=date.today())


class PendingUpdateService:

    def __init__(self, user):
        self.user = user

    def open(self, target, update_type, group=None, severity=Severity.INFO,
             summary=None, task=None, approval_request=None, channel=None,
             is_proposal=False, location=None, is_addition=False, json_ext=None):
        from django.contrib.contenttypes.models import ContentType

        content_type = ContentType.objects.get_for_model(target.__class__)
        object_id = str(target.pk)
        existing = not is_addition and PendingDataUpdate.objects.filter(
            content_type=content_type, object_id=object_id, is_addition=False,
            status=PendingStatus.PENDING, is_deleted=False).first()
        if existing:
            existing.status = PendingStatus.SUPERSEDED
            existing.resolved_at = timezone.now()
            existing.save(user=self.user)

        from case_management.mutation_context import current_client_mutation_id
        json_ext = dict(json_ext or {})
        client_mutation_id = current_client_mutation_id()
        if client_mutation_id:
            json_ext.setdefault(CLIENT_MUTATION_ID, client_mutation_id)
        record = PendingDataUpdate(
            content_type=content_type, object_id=object_id,
            group=group, location=location or (group.location if group else None),
            update_type=update_type, status=PendingStatus.PENDING,
            severity=severity, task=task, approval_request=approval_request,
            summary=summary or {}, channel=resolve_channel(channel),
            is_proposal=is_proposal, is_addition=is_addition, submitted_by=self.user,
            review_stage=ReviewStage.TMO if needs_tmu_review(is_proposal, update_type) else None,
            json_ext=json_ext)
        record.save(user=self.user)
        return record

    @check_authentication
    @register_service_signal('case_pending_service.decide')
    @_service_result
    def decide(self, pending_id, approve, note=None):
        with transaction.atomic():
            return self._decide(pending_id, approve, note)

    def _decide(self, pending_id, approve, note):
        record = PendingDataUpdate.objects.select_for_update().filter(
            id=pending_id, status=PendingStatus.PENDING, is_deleted=False).first()
        v.require(record, v.CM_NOT_FOUND, 'No pending update with that id')
        require_in_scope(self.user, pending=record)
        v.require(record.submitted_by_id != getattr(self.user, 'id', None), v.CM_SELF_APPROVAL,
                  'An update cannot be approved by the person who submitted it')

        stage = review_stage(record)
        if stage == ReviewStage.TMU:
            v.require(self.user.has_perms(hq_decide_perms(record.update_type)), v.CM_WRONG_REVIEW_STAGE,
                      f'This update is waiting for the {HQ_NAMES[hq_approver(record.update_type)]}')
            v.require((record.summary or {}).get(TMO_DECISION, {}).get('by') != str(self.user.id),
                      v.CM_SELF_APPROVAL, 'The TMO who approved this update cannot also give the HQ approval')
            if approve:
                record.json_ext = {**(record.json_ext or {}), TMU_CLEARED: True}
                record.save(user=self.user)
                return self._apply_decision(record, approve, note)
        else:
            v.require(self.user.has_perms(CaseManagementConfig.gql_pending_update_decide_perms),
                      v.CM_WRONG_REVIEW_STAGE, 'This update is waiting for TMO review')
            if stage == ReviewStage.TMO and approve and needs_hq_approval(record):
                return self._send_to_tmu(record, note)
        return self._apply_decision(record, approve, note)

    def _apply_decision(self, record, approve, note):
        if record.is_proposal and record.task_id:
            return self._decide_proposal(record, approve, note)
        if record.is_proposal and (record.json_ext or {}).get(MOBILE_PROPOSAL):
            return self._decide_mobile_proposal(record, approve, note)

        with transaction.atomic():
            record.status = PendingStatus.APPROVED if approve else PendingStatus.REJECTED
            record.resolved_at = timezone.now()
            record.summary = {**(record.summary or {}), 'decision_note': note}
            record.save(user=self.user)
            if not approve:
                self._restore_rejected(record)
                if (record.summary or {}).get('source') == DATA_UPDATE_SOURCE and record.group_id:
                    _open_data_quality_follow_up(
                        self.user, record,
                        f'Flagged on review: {", ".join(record.summary.get("fields") or [])}. {note or ""}')
        return output_result_success({'id': str(record.id), 'status': record.status})

    def _send_to_tmu(self, record, note):
        record.review_stage = ReviewStage.TMU
        record.summary = {**(record.summary or {}), TMO_DECISION: {
            'by': str(self.user.id), 'by_name': _person_name(self.user),
            'at': timezone.now().isoformat(), 'note': note}}
        record.save(user=self.user)
        return output_result_success({'id': str(record.id), 'status': record.status,
                                      'review_stage': record.review_stage})

    @check_authentication
    @register_service_signal('case_pending_service.add_note')
    @_service_result
    def add_note(self, pending_id, note):
        record = PendingDataUpdate.objects.filter(id=pending_id, is_deleted=False).first()
        v.require(record, v.CM_NOT_FOUND, 'No pending update with that id')
        require_in_scope(self.user, pending=record)
        text = (note or '').strip()
        v.require(text, v.CM_NOTE_REQUIRED, 'Write the note first')
        row = PendingUpdateNote(pending_update=record, note=text)
        row.save(user=self.user)
        return output_result_success({'id': str(row.id), 'pending_id': str(record.id)})

    def _decide_mobile_proposal(self, record, approve, note):
        proposal = record.json_ext[MOBILE_PROPOSAL]
        summary = {**(record.summary or {}), 'decision_note': note, 'decided_by': str(self.user.id)}
        outcome = None
        if approve:
            outcome = apply_mobile_proposal(self.user, proposal.get('action'), proposal.get('payload'))
            if not outcome.get('success'):
                summary.update(apply_failed=True, apply_error=str(outcome.get('detail') or outcome.get('message')))
                record.severity = Severity.CRITICAL
        record.status = PendingStatus.APPROVED if approve else PendingStatus.REJECTED
        record.resolved_at = timezone.now()
        record.summary = summary
        record.save(user=self.user)
        if summary.get('apply_failed') and record.group_id:
            _open_data_quality_follow_up(self.user, record, f"Approved but not applied: {summary['apply_error']}")
        return output_result_success({'id': str(record.id), 'status': record.status,
                                      'applied': bool(outcome and outcome.get('success'))})

    def _decide_proposal(self, record, approve, note):
        """Drive the task; `on_data_update_task_complete` closes the row, whoever decided."""
        from tasks_management.models import Task
        from tasks_management.services import TaskService

        v.require(record.task.status in (Task.Status.RECEIVED, Task.Status.ACCEPTED),
                  v.CM_ALREADY_DECIDED, 'This update was already decided in the Tasks inbox')
        with transaction.atomic():
            record.summary = {**(record.summary or {}), 'decision_note': note,
                              'decided_by': str(self.user.id)}
            record.save(user=self.user)
            result = TaskService(self.user).complete_task({'id': record.task_id, 'failed': not approve})
            if not result.get('success'):
                raise v.CaseValidationError(v.CM_TASK_CREATE_FAILED, result.get('detail'))
        record.refresh_from_db()
        return output_result_success({'id': str(record.id), 'status': record.status})

    def _restore_rejected(self, record):
        """A rejected payment change puts the account's verification statuses back."""
        from tasaf_payment.models import PaymentAccount

        if record.update_type != UpdateType.PAYMENT_CHANGE:
            return
        audit = (PaymentChangeAudit.objects
                 .filter(payment_account_id=record.object_id, is_material=True)
                 .order_by('-date_created').first())
        if not audit or audit.previous_verification_status is None:
            return
        account = PaymentAccount.objects.filter(id=record.object_id).first()
        if not account:
            return
        for field, delta in (audit.changed_fields or {}).items():
            setattr(account, field, delta.get('before'))
        account.verification_status = audit.previous_verification_status
        if audit.previous_pre_audit_status:
            account.pre_audit_status = audit.previous_pre_audit_status
        account.save(user=self.user)

    def close_for_target(self, target, status=PendingStatus.APPROVED):
        from django.contrib.contenttypes.models import ContentType

        content_type = ContentType.objects.get_for_model(target.__class__)
        for record in PendingDataUpdate.objects.filter(
                content_type=content_type, object_id=str(target.pk),
                status=PendingStatus.PENDING, is_deleted=False):
            record.status = status
            record.resolved_at = timezone.now()
            record.save(user=self.user)


TMO_DECISION = 'tmo_decision'
TMU_CLEARED = 'tmu_cleared'


def needs_tmu_review(is_proposal, update_type):
    return bool(is_proposal and CaseManagementConfig.pending_update_tmu_review
                and update_type in (CaseManagementConfig.pending_update_tmu_review_types or ()))


PCT_OFFICER, E_PAYMENT_OFFICER = 'PCT_OFFICER', 'E_PAYMENT_OFFICER'
HQ_NAMES = {PCT_OFFICER: 'PCT Officer (HQ)', E_PAYMENT_OFFICER: 'E-Payment Officer (HQ)'}


def hq_approver(update_type):
    if update_type in (CaseManagementConfig.pending_update_payment_hq_types or ()):
        return E_PAYMENT_OFFICER
    return PCT_OFFICER


def hq_decide_perms(update_type):
    if hq_approver(update_type) == E_PAYMENT_OFFICER:
        return CaseManagementConfig.gql_pending_update_payment_decide_perms
    return CaseManagementConfig.gql_pending_update_tmu_decide_perms


def waiting_for(record):
    """Who decides next: TMO, PCT_OFFICER, E_PAYMENT_OFFICER, or None when nothing waits."""
    if record.status != PendingStatus.PENDING:
        return None
    stage = review_stage(record)
    return hq_approver(record.update_type) if stage == ReviewStage.TMU else 'TMO'


def review_stage(record):
    if not needs_tmu_review(record.is_proposal, record.update_type):
        return None
    return record.review_stage or ReviewStage.TMO


def needs_hq_approval(record):
    action = (record.json_ext or {}).get(MOBILE_PROPOSAL, {}).get('action')
    return bool(review_stage(record)) and action not in (CaseManagementConfig.pending_update_tmo_final_actions or ())


def _person_name(user):
    i_user = getattr(user, 'i_user', None)
    name = f"{getattr(i_user, 'other_names', '') or ''} {getattr(i_user, 'last_name', '') or ''}".strip()
    return name or getattr(user, 'username', '')


def pending_notes(record):
    rows = (PendingUpdateNote.objects.filter(pending_update=record, is_deleted=False)
            .select_related('user_created__i_user').order_by('date_created'))
    return [{'id': str(n.id), 'note': n.note, 'by': _person_name(n.user_created) if n.user_created else '',
             'at': n.date_created.isoformat()} for n in rows]


def guard_task_completion(task_id, failed):
    if failed:
        return
    for record in PendingDataUpdate.objects.filter(task_id=task_id, status=PendingStatus.PENDING,
                                                   is_proposal=True, is_deleted=False):
        if review_stage(record) and not (record.json_ext or {}).get(TMU_CLEARED):
            raise v.CaseValidationError(
                v.CM_WRONG_REVIEW_STAGE,
                'Approve this update in Case management > Pending updates: it needs TMO and then HQ approval')


# --- Household and member edits made through the individual module -----------------------------

DATA_UPDATE_SOURCE = 'individual'
WATCHED_TASK_EVENTS = {
    'IndividualService.update': UpdateType.MEMBER_UPDATE,
    'GroupIndividualService.update': UpdateType.MEMBER_UPDATE,
    'GroupService.update': UpdateType.HOUSEHOLD_UPDATE,
}
DIRECT_UPDATE_MUTATIONS = {
    'individual_service.update': 'UpdateIndividualMutation',
    'groupindividual_service.update': 'UpdateGroupIndividualMutation',
    'group_service.update': 'UpdateGroupMutation',
}
_REPRESENTATIVE_FIELDS = {'role', 'recipient_type'}
_NOT_COMPARED = {'id', 'version', 'date_created', 'date_updated',
                 'user_created_id', 'user_updated_id', 'is_deleted'}
_SEVERITY_ORDER = (Severity.CRITICAL, Severity.WARNING)


def _norm(value):
    return None if value in (None, '') else str(value)


def _member_ids(value):
    return {str(m.get('individual_id')) for m in (value or []) if isinstance(m, dict)}


def _as_dict(value):
    """json_ext as a dict; task data carries it as a JSON string when it came through GraphQL."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def changed_field_names(before, after):
    """Names of the fields `after` changes; json_ext keys as `json_ext.<key>`."""
    names = set()
    for key, new in (after or {}).items():
        if key in _NOT_COMPARED:
            continue
        old = (before or {}).get(key)
        if key == 'json_ext':
            old, new = _as_dict(old), _as_dict(new)
            names |= {f'json_ext.{k}' for k, val in new.items() if _norm(old.get(k)) != _norm(val)}
        elif key == 'individuals_data':
            if _member_ids(old) != _member_ids(new):
                names.add(key)
        elif _norm(old) != _norm(new):
            names.add(key)
    # A top-level field mirrored into json_ext is one change, not two.
    return sorted(n for n in names if not (n.startswith('json_ext.') and n[9:] in names))


def data_update_severity(names):
    levels = CaseManagementConfig.data_update_severity or {}
    bare = {n.split('.')[-1] for n in names}
    for level in _SEVERITY_ORDER:
        if bare & set(levels.get(str(level), [])):
            return level
    return Severity.INFO


def household_of(target):
    """The household an edit belongs to: the group itself, the membership's group, or the
    person's single active household (head/primary recipient first when there are several)."""
    from individual.models import Group, GroupIndividual

    if isinstance(target, Group):
        return target
    if isinstance(target, GroupIndividual):
        return target.group
    memberships = list(GroupIndividual.objects.filter(
        individual=target, is_deleted=False, is_active=True,
    ).select_related('group').order_by('-date_created'))
    if not memberships:
        return None
    for m in memberships:
        if m.role == GroupIndividual.Role.HEAD or m.recipient_type == GroupIndividual.RecipientType.PRIMARY:
            return m.group
    return memberships[0].group


def snapshot(obj):
    return {f.attname: getattr(obj, f.attname)
            for f in obj._meta.concrete_fields if f.attname not in _NOT_COMPARED}


def _value_at(values, name):
    top, _, sub = name.partition('.')
    value = (values or {}).get(top)
    if sub:
        return _as_dict(value).get(sub)
    return value


def _task_target(task):
    try:
        return task.entity_type.get_object_for_this_type(id=task.entity_id)
    except Exception:
        return None


def _open_data_quality_follow_up(user, record, remark):
    result = FollowUpService(user).add(
        group_id=record.group_id, category='DATA_QUALITY', remark=remark, priority='HIGH')
    if not result.get('success'):
        logger.warning('case_management: follow-up for pending update %s not opened: %s',
                       record.id, result.get('detail'))


class DataUpdateService:
    """Indexes household/member edits in Pending updates. Never applies one: the individual
    module's task executor does, when the task is completed."""

    def __init__(self, user):
        self.user = user

    def propose(self, task):
        update_type = WATCHED_TASK_EVENTS.get(task.business_event or '')
        target = _task_target(task) if update_type else None
        if target is None:
            return None
        data = task.data or {}
        names = changed_field_names(data.get('current_data'), data.get('incoming_data'))
        if not names:
            return None
        if task.business_event == 'GroupIndividualService.update' and _REPRESENTATIVE_FIELDS & set(names):
            update_type = UpdateType.REPRESENTATIVE_CHANGE
        group = household_of(target)
        return PendingUpdateService(self.user).open(
            target=target, update_type=update_type, group=group,
            location=None if group else getattr(target, 'location', None),
            severity=data_update_severity(names), task=task, is_proposal=True,
            summary={'fields': names, 'source': DATA_UPDATE_SOURCE})

    def record_applied(self, target, before):
        """`before` is the snapshot taken just before the save: bulk-imported records have no
        history row for their state before the first edit, so history alone cannot supply it."""
        after = snapshot(target)
        names = changed_field_names(before, after)
        if not names:
            return None
        latest = target.history.order_by('-history_date').first()
        update_type = UpdateType.HOUSEHOLD_UPDATE if target._meta.model_name == 'group' else (
            UpdateType.REPRESENTATIVE_CHANGE if _REPRESENTATIVE_FIELDS & set(names)
            else UpdateType.MEMBER_UPDATE)
        group = household_of(target)
        return PendingUpdateService(self.user).open(
            target=target, update_type=update_type, group=group,
            location=None if group else getattr(target, 'location', None),
            severity=data_update_severity(names),
            summary={'fields': names, 'source': DATA_UPDATE_SOURCE,
                     'before': {n: _plain(_value_at(before, n)) for n in names},
                     'history_id': str(latest.history_id) if latest else None})

    def close_for_task(self, task):
        from tasks_management.models import Task

        record = PendingDataUpdate.objects.filter(
            task_id=task.id, status=PendingStatus.PENDING, is_deleted=False).first()
        if not record:
            return None
        summary = dict(record.summary or {})
        summary.setdefault('decided_by', str(self.user.id))
        if task.status == Task.Status.COMPLETED:
            record.status = PendingStatus.APPROVED
            unapplied = self.unapplied_fields(task)
            if unapplied:
                summary.update(apply_failed=True, unapplied_fields=unapplied)
                record.severity = Severity.CRITICAL
        else:
            record.status = PendingStatus.REJECTED
        record.summary = summary
        record.resolved_at = timezone.now()
        record.save(user=self.user)
        if summary.get('apply_failed') and record.group_id:
            _open_data_quality_follow_up(
                self.user, record,
                f'Approved but not applied: {", ".join(summary["unapplied_fields"])}. '
                f'Re-enter the change or correct it by hand.')
        return record

    @staticmethod
    def unapplied_fields(task):
        """Fields of an approved task that the record does not hold. The task executor discards
        the update's result, so this is the only way a failed apply becomes visible."""
        from individual.models import GroupIndividual
        from case_management.school_disability import ANSWER_KEYS

        target = _task_target(task)
        incoming = (task.data or {}).get('incoming_data') or {}
        if target is None:
            return ['<record not found>']
        missing = []
        for key, wanted in incoming.items():
            if key in _NOT_COMPARED:
                continue
            if key == 'json_ext':
                current = _as_dict(target.json_ext)
                missing += [f'json_ext.{k}' for k, val in _as_dict(wanted).items()
                            if k not in ANSWER_KEYS and _norm(current.get(k)) != _norm(val)]
            elif key == 'individuals_data':
                members = {str(i) for i in GroupIndividual.objects.filter(
                    group=target, is_deleted=False).values_list('individual_id', flat=True)}
                if members != _member_ids(wanted):
                    missing.append(key)
            elif hasattr(target, key) and _norm(getattr(target, key)) != _norm(wanted):
                missing.append(key)
        return sorted(missing)


def pending_changes(record, versions=None):
    """Before/after of the fields a pending row names. A proposal reads both from its task; an
    applied edit reads `after` from the model's history and `before` from the row's snapshot."""
    summary = record.summary or {}
    names = summary.get('fields') or []
    if not names:
        return None
    if 'changes' in summary:
        return summary['changes']
    proposal = (record.json_ext or {}).get(MOBILE_PROPOSAL)
    if record.is_proposal and proposal:
        payload = proposal.get('payload') or {}
        target = None if record.is_addition else record.target
        return {n: {'before': _plain(getattr(target, n, None)) if target is not None else None,
                    'after': _plain(payload.get(n))} for n in names}
    if record.is_proposal and record.task_id:
        data = record.task.data or {}
        before = data.get('current_data') or data.get('previous') or {}
        after = data.get('incoming_data') or data.get('fields') or {}
        return {n: {'before': _plain(_value_at(before, n)), 'after': _plain(_value_at(after, n))}
                for n in names}
    if 'before' not in summary:
        return None
    target = record.target
    version = None
    if target is not None and summary.get('history_id'):
        version = (versions.get(str(summary['history_id'])) if versions is not None
                   else target.history.filter(history_id=summary['history_id']).first())
    after = snapshot(version.instance if version else target) if target is not None else {}
    return {n: {'before': summary['before'].get(n), 'after': _plain(_value_at(after, n))}
            for n in names}


def _plain(value):
    return value if value is None or isinstance(value, (str, int, bool, list, dict)) else str(value)


def apply_mobile_proposal(user, action, payload):
    payload = dict(payload or {})
    if action == 'update_phone':
        return PaymentChangeService(user).update_phone(_approved=True, **payload)
    if action == 'add_account':
        return PaymentChangeService(user).add_account(_approved=True, **payload)
    if action == 'update_representative':
        return HouseholdCaseService(user).update_representative(_approved=True, **payload)
    if action == 'add_member':
        return HouseholdCaseService(user).add_member(_approved=True, **payload)
    if action == 'school_disability':
        from case_management.school_disability import SchoolDisabilityService
        return SchoolDisabilityService(user).update(_approved=True, **payload)
    if action == 'reactivate_household':
        return HouseholdCaseService(user).reactivate_household(_approved=True, **payload)
    if action == 'reactivate_member':
        return HouseholdCaseService(user).reactivate_member(_approved=True, **payload)
    return {'success': False, 'detail': f'Unknown mobile proposal action {action}'}


def accounts_awaiting_reverification():
    from django.db.models import Exists, OuterRef, Q, Subquery
    from tasaf_payment.models import MuseVerificationRecord, PaymentAccount, VerificationStatus

    last_reply = (MuseVerificationRecord.objects.filter(payment_account=OuterRef('pk'), is_deleted=False)
                  .order_by('-received_at').values('received_at')[:1])
    changes = PaymentChangeAudit.objects.filter(payment_account=OuterRef('pk'), is_material=True, is_deleted=False)
    return (PaymentAccount.objects.filter(is_deleted=False, verification_status=VerificationStatus.PENDING)
            .annotate(last_reply=Subquery(last_reply))
            .annotate(has_change=Exists(changes),
                      changed_since=Exists(changes.filter(date_created__gt=OuterRef('last_reply'))))
            .filter(Q(last_reply__isnull=True, has_change=True) | Q(changed_since=True)))


def send_changed_accounts_for_verification(user, apply=False):
    from tasaf_payment.apps import TasafPaymentConfig
    from tasaf_payment.services import verification_dispatcher

    accounts = list(accounts_awaiting_reverification().values_list('id', 'fsp_name'))
    by_provider = {}
    for _, fsp_name in accounts:
        by_provider[fsp_name] = by_provider.get(fsp_name, 0) + 1
    result = {'count': len(accounts), 'by_provider': by_provider, 'sent': 0, 'batches': 0, 'errors': []}
    if not apply or not accounts:
        return result
    size = TasafPaymentConfig.verification_batch_max_rows or 50000
    ids = [account_id for account_id, _ in accounts]
    service = verification_dispatcher(user)
    for start in range(0, len(ids), size):
        outcome = service.dispatch(ids[start:start + size], after_change=True)
        if outcome.get('success'):
            result['sent'] += outcome.get('count', 0)
            result['batches'] += outcome.get('batches', 0)
        else:
            result['errors'].append(outcome.get('error') or outcome.get('detail') or outcome.get('message') or 'dispatch failed')
    return result
