"""GraphQL object types. Names are prefixed ``Case*`` — graphene type names are global."""
import graphene
from graphene_django import DjangoObjectType

from core import ExtendedConnection

from social_protection.models import GroupBeneficiary
from tasaf_payment.models import PaymentAccount
from case_management.models import (
    FollowUpRemark, HouseholdDeactivation, MemberDeactivation, PaymentChangeAudit,
    PendingDataUpdate,
)


class CasePaymentChangeAuditGQLType(DjangoObjectType):
    uuid = graphene.String(source='uuid')

    class Meta:
        model = PaymentChangeAudit
        interfaces = (graphene.relay.Node,)
        filter_fields = {
            "id": ["exact"],
            "payment_account_id": ["exact"],
            "group_beneficiary_id": ["exact"],
            "group_beneficiary__group__id": ["exact"],
            "change_type": ["exact", "in"],
            "is_material": ["exact"],
            "channel": ["exact", "in"],
            "reason_code": ["exact", "in"],
            "date_created": ["exact", "gt", "gte", "lt", "lte"],
            "is_deleted": ["exact"],
        }
        connection_class = ExtendedConnection

    @classmethod
    def get_queryset(cls, queryset, info):
        return PaymentChangeAudit.get_queryset(queryset, info.context.user)


class CaseHouseholdDeactivationGQLType(DjangoObjectType):
    uuid = graphene.String(source='uuid')
    is_open = graphene.Boolean()

    class Meta:
        model = HouseholdDeactivation
        interfaces = (graphene.relay.Node,)
        filter_fields = {
            "id": ["exact"],
            "group_id": ["exact"],
            "group__id": ["exact"],
            "mode": ["exact", "in"],
            "reason_code": ["exact", "in"],
            "effective_date": ["exact", "gt", "gte", "lt", "lte"],
            "reactivated_at": ["isnull"],
            "is_deleted": ["exact"],
        }
        connection_class = ExtendedConnection

    def resolve_is_open(self, info):
        return self.reactivated_at is None

    @classmethod
    def get_queryset(cls, queryset, info):
        return HouseholdDeactivation.get_queryset(queryset, info.context.user)


class CaseMemberDeactivationGQLType(DjangoObjectType):
    uuid = graphene.String(source='uuid')
    is_open = graphene.Boolean()

    class Meta:
        model = MemberDeactivation
        interfaces = (graphene.relay.Node,)
        filter_fields = {
            "id": ["exact"],
            "group_id": ["exact"],
            "group__id": ["exact"],
            "individual_id": ["exact"],
            "group_individual_id": ["exact"],
            "reason_code": ["exact", "in"],
            "was_representative": ["exact"],
            "is_person_level": ["exact"],
            "propagation_id": ["exact", "isnull"],
            "effective_date": ["exact", "gt", "gte", "lt", "lte"],
            "reactivated_at": ["isnull"],
            "is_deleted": ["exact"],
        }
        connection_class = ExtendedConnection

    def resolve_is_open(self, info):
        return self.reactivated_at is None

    @classmethod
    def get_queryset(cls, queryset, info):
        return MemberDeactivation.get_queryset(queryset, info.context.user)


class CaseFollowUpRemarkGQLType(DjangoObjectType):
    uuid = graphene.String(source='uuid')
    is_overdue = graphene.Boolean()

    class Meta:
        model = FollowUpRemark
        interfaces = (graphene.relay.Node,)
        filter_fields = {
            "id": ["exact"],
            "group_id": ["exact"],
            "group__id": ["exact"],
            "group__code": ["exact", "icontains"],
            "category": ["exact", "in"],
            "status": ["exact", "in"],
            "priority": ["exact", "in"],
            "assigned_to_id": ["exact"],
            "assigned_role_id": ["exact"],
            "due_date": ["exact", "gt", "gte", "lt", "lte", "isnull"],
            "resolved_at": ["isnull"],
            "parent_remark_id": ["exact", "isnull"],
            "is_deleted": ["exact"],
        }
        connection_class = ExtendedConnection

    def resolve_is_overdue(self, info):
        from datetime import date
        return bool(self.due_date and not self.resolved_at and self.due_date < date.today())

    @classmethod
    def get_queryset(cls, queryset, info):
        return FollowUpRemark.get_queryset(queryset, info.context.user)


class CasePendingDataUpdateGQLType(DjangoObjectType):
    uuid = graphene.String(source='uuid')
    changes = graphene.JSONString(
        description="Before/after of the changed fields, from the task (proposed) or history (applied).")
    notes = graphene.JSONString(description="Reviewers' notes, oldest first: [{id, note, by, at}].")
    tmo_decision = graphene.JSONString(description="The TMO approval a TMU-stage edit carries: {by_name, at, note}.")
    waiting_for = graphene.String(description="Who decides next: TMO, PCT_OFFICER or E_PAYMENT_OFFICER.")
    needs_hq_approval = graphene.Boolean()
    account_check = graphene.JSONString()

    class Meta:
        model = PendingDataUpdate
        interfaces = (graphene.relay.Node,)
        filter_fields = {
            "id": ["exact"],
            "group_id": ["exact"],
            "group__id": ["exact"],
            "group__code": ["icontains"],
            "location_id": ["exact"],
            "object_id": ["exact"],
            "update_type": ["exact", "in"],
            "status": ["exact", "in"],
            "severity": ["exact", "in"],
            "channel": ["exact", "in", "isnull"],
            "is_proposal": ["exact"],
            "is_addition": ["exact"],
            "review_stage": ["exact", "in", "isnull"],
            "submitted_by_id": ["exact"],
            "date_created": ["exact", "gt", "gte", "lt", "lte"],
            "is_deleted": ["exact"],
        }
        connection_class = ExtendedConnection

    @classmethod
    def get_queryset(cls, queryset, info):
        return PendingDataUpdate.get_queryset(queryset, info.context.user)

    def resolve_changes(root, info):
        from case_management.services import pending_changes
        return pending_changes(root)

    def resolve_waiting_for(root, info):
        from case_management.services import waiting_for
        return waiting_for(root)

    def resolve_needs_hq_approval(root, info):
        from case_management.services import needs_hq_approval
        return needs_hq_approval(root)

    def resolve_notes(root, info):
        from case_management.services import pending_notes
        return pending_notes(root)

    def resolve_tmo_decision(root, info):
        from case_management.services import TMO_DECISION
        decision = (root.summary or {}).get(TMO_DECISION)
        return {k: decision.get(k) for k in ('by_name', 'at', 'note')} if decision else None

    def resolve_account_check(root, info):
        # Name check of the proposed account, started by the TMO's approval (tasaf_payment).
        check = (root.summary or {}).get('account_check')
        return {k: check.get(k) for k in ('result', 'reason', 'provider_name', 'applied')} if check else None


class VerificationAttemptGQLType(graphene.ObjectType):
    """One MUSE verification round-trip, for the correction drill-in's history panel."""
    muse_reference = graphene.String()
    verification_type = graphene.String()
    result = graphene.String()
    failure_reason = graphene.String()
    received_at = graphene.DateTime()
    expected_name = graphene.String()
    returned_name = graphene.String()
    match_score = graphene.Int()
    match_reason = graphene.String()
    match_member = graphene.String()

    def resolve_match_reason(root, info):
        return (root.match_details or {}).get('reason')

    def resolve_match_member(root, info):
        return (root.match_details or {}).get('member')


class CaseSchoolDisabilityGQLType(graphene.ObjectType):
    group_id = graphene.String()
    school = graphene.String()
    disabilities = graphene.List(graphene.String)
    survey_disability = graphene.Boolean(description="The survey's answer for the household still counts")
    confirmed_at = graphene.String()
    confirmed_by = graphene.String()
    waiting = graphene.Boolean()


class CasePendingChangeGQLType(graphene.ObjectType):
    id = graphene.String()
    submitted_by = graphene.String()
    submitted_at = graphene.DateTime()
    fields = graphene.JSONString()
    previous = graphene.JSONString()


def pending_payment_change(account):
    from django.contrib.contenttypes.models import ContentType
    from case_management.models import PendingStatus, UpdateType

    record = (PendingDataUpdate.objects
              .filter(content_type=ContentType.objects.get_for_model(PaymentAccount), object_id=str(account.pk),
                      update_type=UpdateType.PAYMENT_CHANGE, status=PendingStatus.PENDING, is_deleted=False)
              .select_related('task', 'submitted_by').order_by('-date_created').first())
    if record is None:
        return None
    data = (record.task.data if record.task_id else None) or {}
    return CasePendingChangeGQLType(
        id=str(record.id), submitted_by=getattr(record.submitted_by, 'username', ''),
        submitted_at=record.date_created, fields=data.get('fields') or {}, previous=data.get('previous') or {})


class PaymentAccountCorrectionGQLType(DjangoObjectType):
    """A failed account, with the context a field team needs to act on it.

    The name is the household representative's, resolved the same way the verification
    batch does -- never the head (they differ in ~37% of households) and never
    account_name, which historically holds the HHID because the questionnaire did not
    collect account details.
    """
    uuid = graphene.String(source='uuid')
    hhid = graphene.String()
    recipient_name = graphene.String()
    failure_reason = graphene.String()
    location_name = graphene.String()
    verification_attempts = graphene.List(VerificationAttemptGQLType)
    paid_at = graphene.DateTime()
    payment_in_flight = graphene.Boolean()
    failed_on = graphene.DateTime()
    withdrawn = graphene.Boolean()
    waiting_for_approval = graphene.Boolean()
    pending_change = graphene.Field(CasePendingChangeGQLType)

    class Meta:
        model = PaymentAccount
        interfaces = (graphene.relay.Node,)
        filter_fields = {
            'id': ['exact'],
            'account_number': ['exact', 'icontains'],
            'fsp_name': ['exact', 'icontains'],
            'fsp_type': ['exact'],
        }
        connection_class = ExtendedConnection

    def resolve_hhid(root, info):
        group = getattr(getattr(root, 'group_beneficiary', None), 'group', None)
        return getattr(group, 'code', None)

    def resolve_recipient_name(root, info):
        from tasaf_payment.services import recipient_name
        return recipient_name(root)

    def resolve_failure_reason(root, info):
        record = (root.muse_verification_records
                  .exclude(failure_reason__isnull=True).exclude(failure_reason='')
                  .order_by('-date_created').first())
        return record.failure_reason if record else None

    def resolve_failed_on(root, info):
        return getattr(root, 'failed_on', None)

    def resolve_withdrawn(root, info):
        return 'verification_withdrawn' in (root.json_ext or {})

    def resolve_waiting_for_approval(root, info):
        waiting = getattr(root, 'waiting_for_approval', None)
        return waiting if waiting is not None else pending_payment_change(root) is not None

    def resolve_pending_change(root, info):
        return pending_payment_change(root)

    def resolve_verification_attempts(root, info):
        return list(root.muse_verification_records.filter(is_deleted=False)
                    .order_by('-received_at')[:10])

    def resolve_paid_at(root, info):
        from tasaf_payment.services import account_paid_at
        return account_paid_at(root.id)

    def resolve_payment_in_flight(root, info):
        from tasaf_payment.services import account_payment_in_flight
        return account_payment_in_flight(root.id)

    def resolve_location_name(root, info):
        group = getattr(getattr(root, 'group_beneficiary', None), 'group', None)
        location = getattr(group, 'location', None)
        return getattr(location, 'name', None)


class CaseStatusCountGQLType(graphene.ObjectType):
    status = graphene.String()
    count = graphene.Int()


class CaseChannelCountGQLType(graphene.ObjectType):
    channel = graphene.String()
    count = graphene.Int()


class CaseManagementSummaryGQLType(graphene.ObjectType):
    open_corrections = graphene.Int()
    open_follow_ups = graphene.Int()
    overdue_follow_ups = graphene.Int()
    pending_updates = graphene.Int()
    households_deactivated = graphene.Int()
    members_deactivated = graphene.Int()
    payment_changes = graphene.Int()
    follow_ups_by_status = graphene.List(CaseStatusCountGQLType)
    pending_by_status = graphene.List(CaseStatusCountGQLType)
    pending_by_channel = graphene.List(CaseChannelCountGQLType)


class CaseChangeOutcomeGQLType(graphene.ObjectType):
    client_mutation_id = graphene.String()
    mutation_status = graphene.Int()
    mutation_error = graphene.String()
    pending_id = graphene.String()
    status = graphene.String()
    decision_note = graphene.String()
    resolved_at = graphene.DateTime()
    applied = graphene.Boolean()


class CasePaymentProviderGQLType(graphene.ObjectType):
    name = graphene.String()
    fsp_code = graphene.String()
    fsp_type = graphene.String()
    names = graphene.List(graphene.String)
    prefixes = graphene.List(graphene.String)


class CaseHouseholdWithoutAccountGQLType(DjangoObjectType):
    group_id = graphene.String()
    hhid = graphene.String()
    recipient_name = graphene.String()
    location_name = graphene.String()
    benefit_plan_name = graphene.String()
    waiting_for_approval = graphene.Boolean()

    class Meta:
        model = GroupBeneficiary
        skip_registry = True
        interfaces = (graphene.relay.Node,)
        fields = ('id', 'status', 'date_created')
        filter_fields = {'id': ['exact']}
        connection_class = ExtendedConnection

    def resolve_group_id(root, info):
        return str(root.group_id)

    def resolve_hhid(root, info):
        return root.group.code

    def resolve_recipient_name(root, info):
        members = root.group.groupindividuals.filter(is_deleted=False).select_related('individual')
        member = members.filter(recipient_type='PRIMARY').first() or members.filter(role='HEAD').first()
        if member is None:
            return None
        return ' '.join(p for p in (member.individual.first_name, member.individual.last_name) if p)

    def resolve_location_name(root, info):
        return getattr(root.group.location, 'name', None)

    def resolve_benefit_plan_name(root, info):
        return getattr(root.benefit_plan, 'name', None)

    def resolve_waiting_for_approval(root, info):
        return getattr(root, 'waiting_for_approval', False)
