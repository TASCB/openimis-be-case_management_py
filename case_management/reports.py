"""Case management reports: read-only, server-paged, scoped to the user's districts, masked, CSV."""
import datetime
import uuid

from django.db.models import (
    BooleanField, CharField, Count, DateField, DateTimeField, Exists, F, OuterRef, Q, Subquery, Value,
)
from django.db.models.functions import Cast, Concat

from case_management.models import (
    ChangeType, Channel, DeactivationMode, HouseholdDeactivation, MemberDeactivation, PaymentChangeAudit,
    PendingDataUpdate, PendingStatus, ReviewStage, UpdateType, _scope_to_user,
)

MAX_LIST = 20
MAX_DAYS = 90
MATERIAL_UPDATES = (UpdateType.PAYMENT_CHANGE, UpdateType.DEACTIVATION, UpdateType.REPRESENTATIVE_CHANGE)
PENDING_TOO_LONG_DAYS = 14
EXPORT_CHUNK = 2000


class CaseReportError(ValueError):
    pass


# ─── Filters ───────────────────────────────────────────────────────────────

COMMON = {'dateFrom', 'dateTo', 'search', 'district'}


def _choices(*enums):
    return {value for enum in enums for value in enum.values}


def _date(value):
    if not value:
        return None
    try:
        return datetime.date.fromisoformat(str(value)[:10])
    except ValueError:
        raise CaseReportError('case_management.report.bad_filter')


def _list(value, allowed):
    if value in (None, ''):
        return []
    if not isinstance(value, list) or len(value) > MAX_LIST or not set(value) <= allowed:
        raise CaseReportError('case_management.report.bad_filter')
    return value


def _uuid(value):
    if not value:
        return None
    try:
        return str(uuid.UUID(str(value)))
    except ValueError:
        raise CaseReportError('case_management.report.bad_filter')


def _days(value):
    from case_management.apps import CaseManagementConfig
    if value in (None, ''):
        return int(CaseManagementConfig.report_before_payment_days)
    try:
        days = int(value)
    except (TypeError, ValueError):
        raise CaseReportError('case_management.report.bad_filter')
    if not 1 <= days <= MAX_DAYS:
        raise CaseReportError('case_management.report.bad_filter')
    return days


def _filters(kind, raw):
    raw = raw or {}
    if not isinstance(raw, dict) or set(raw) - (COMMON | REPORTS[kind][2]):
        raise CaseReportError('case_management.report.bad_filter')
    f = {'date_from': _date(raw.get('dateFrom')), 'date_to': _date(raw.get('dateTo')),
         'search': str(raw.get('search') or '').strip()[:100], 'district': _uuid(raw.get('district'))}
    f['types'] = _list(raw.get('types'), _choices(UpdateType))
    f['statuses'] = _list(raw.get('statuses'), _choices(PendingStatus))
    f['channels'] = _list(raw.get('channels'), _choices(Channel))
    f['stages'] = _list(raw.get('stages'), _choices(ReviewStage))
    f['change_types'] = _list(raw.get('changeTypes'), _choices(ChangeType))
    f['modes'] = _list(raw.get('modes'), _choices(DeactivationMode))
    f['levels'] = _list(raw.get('levels'), {'HOUSEHOLD', 'MEMBER'})
    f['material'] = bool(raw.get('material'))
    f['still_inactive'] = bool(raw.get('stillInactive'))
    f['payment_cycle'] = _uuid(raw.get('paymentCycle'))
    f['days'] = _days(raw.get('days'))
    return f


def _dates(qs, field, f, is_date=False):
    lookup = field if is_date else f'{field}__date'
    if f['date_from']:
        qs = qs.filter(**{f'{lookup}__gte': f['date_from']})
    if f['date_to']:
        qs = qs.filter(**{f'{lookup}__lte': f['date_to']})
    return qs


def _iso(value):
    return value.isoformat() if value else None


def _district(qs, village_path, f):
    return qs.filter(**{f'{village_path}__parent__parent__uuid__iexact': f['district']}) if f['district'] else qs


def _names(user_ids):
    from core.models import User
    ids = {i for i in user_ids if i}
    return {str(k): v for k, v in User.objects.filter(id__in=ids).values_list('id', 'username')} if ids else {}


# ─── Data updates ──────────────────────────────────────────────────────────

def _versions(records):
    """History rows the page's applied edits point at, one query per target model."""
    wanted = {}
    for r in records:
        history_id = (r.summary or {}).get('history_id')
        if history_id and not r.is_proposal and r.target is not None:
            wanted.setdefault(type(r.target), set()).add(int(history_id))
    versions = {}
    for model, ids in wanted.items():
        versions.update({str(v.history_id): v for v in model.history.filter(history_id__in=ids)})
    return versions


HIDDEN_FIELDS = {'json_ext.location_str', 'json_ext.location_name', 'json_ext.location_code'}


def _changes(user, record, versions):
    from case_management.services import pending_changes
    from tasaf_payment.masking import json_for
    changes = json_for(user, pending_changes(record, versions) or {})
    if not changes:
        return [{'field': name, 'before': None, 'after': None} for name in (record.summary or {}).get('fields') or []]
    return [{'field': k, 'before': (v or {}).get('before'), 'after': (v or {}).get('after')}
            for k, v in changes.items() if k not in HIDDEN_FIELDS]


def _place_names(changes_lists):
    """Village names for location ids in the changes, one query for the page."""
    from location.models import Location
    ids = {c[side] for changes in changes_lists for c in changes if c['field'].endswith('location_id')
           for side in ('before', 'after') if isinstance(c[side], int) or str(c[side] or '').isdigit()}
    names = dict(Location.objects.filter(id__in={int(i) for i in ids}).values_list('id', 'name')) if ids else {}
    for changes in changes_lists:
        for c in changes:
            if c['field'].endswith('location_id'):
                for side in ('before', 'after'):
                    if str(c[side] or '').isdigit():
                        c[side] = names.get(int(c[side]), c[side])
    return changes_lists


def _value_text(value):
    if value is None:
        return ''
    if isinstance(value, (list, tuple)):
        return ', '.join(_value_text(v) for v in value)
    for prefix in ('SCHOOL_', 'DISABILITY_'):
        if isinstance(value, str) and value.startswith(prefix):
            return value[len(prefix):].replace('_', ' ').lower()
    return str(value)


def _changes_text(changes):
    return '; '.join(f"{c['field'].replace('|', ' of ', 1)}: {_value_text(c['before'])} → {_value_text(c['after'])}"
                     for c in changes)


def _updates(user, f):
    qs = _scope_to_user(PendingDataUpdate.objects.filter(is_deleted=False), user, 'location')
    qs = _district(_dates(qs, 'date_created', f), 'location', f)
    if f['types']:
        qs = qs.filter(update_type__in=f['types'])
    if f['statuses']:
        qs = qs.filter(status__in=f['statuses'])
    if f['channels']:
        qs = qs.filter(channel__in=f['channels'])
    if f['stages']:
        qs = qs.filter(review_stage__in=f['stages'])
    if f['material']:
        qs = qs.filter(update_type__in=MATERIAL_UPDATES)
    if f['search']:
        qs = qs.filter(Q(group__code__icontains=f['search']) | Q(submitted_by__username__icontains=f['search']))
    return qs


def _data_updates(user, f):
    qs = (_updates(user, f)
          .select_related('task', 'group', 'location__parent__parent', 'submitted_by')
          .prefetch_related('target')
          .order_by('-date_created', '-id'))

    def finish(records):
        from individual.models import Individual
        members = {i: f'{first or ""} {last or ""}'.strip() for i, first, last in Individual.objects.filter(
            id__in=[r.object_id for r in records if r.update_type == UpdateType.MEMBER_UPDATE])
            .values_list('id', 'first_name', 'last_name')}
        deciders = _names((r.summary or {}).get('decided_by') for r in records)
        versions = _versions(records)
        changes = _place_names([_changes(user, r, versions) for r in records])
        rows = []
        for r, change in zip(records, changes):
            s = r.summary or {}
            tmo = s.get('tmo_decision') or {}
            member_id = uuid.UUID(r.object_id) if r.update_type == UpdateType.MEMBER_UPDATE else None
            rows.append({
                'submitted': _iso(r.date_created),
                'district': r.location.parent.parent.name if r.location and r.location.parent
                and r.location.parent.parent else None,
                'village': r.location.name if r.location else None,
                'hhid': r.group.code if r.group else None,
                'member': members.get(member_id) or None,
                'type': r.update_type,
                'changes': change,
                'changes_text': _changes_text(change),
                'reason': s.get('reason_code'),
                'channel': r.channel,
                'submitted_by': r.submitted_by.username if r.submitted_by else None,
                'tmo_decision': ' · '.join(
                    x for x in (tmo.get('by_name'), _iso_text(tmo.get('at')), tmo.get('note')) if x) or None,
                'decided_by': deciders.get(s.get('decided_by')),
                'decision_note': s.get('decision_note'),
                'status': r.status,
                'stage': r.review_stage,
                'resolved': _iso(r.resolved_at),
                'decision': r.status,
                'tmo_by': tmo.get('by_name'),
                'tmo_at': tmo.get('at'),
                '_id': str(r.id),
                '_group': str(r.group_id) if r.group_id else None,
            })
        return rows
    return qs, finish


def _iso_text(value):
    return str(value)[:16].replace('T', ' ') if value else None


# ─── Account changes ───────────────────────────────────────────────────────

def _account_changes(user, f):
    from tasaf_payment.masking import json_for
    qs = PaymentChangeAudit.get_queryset(PaymentChangeAudit.objects.filter(is_deleted=False), user)
    qs = _district(_dates(qs, 'date_created', f), 'group_beneficiary__group__location', f)
    if f['change_types']:
        qs = qs.filter(change_type__in=f['change_types'])
    if f['material']:
        qs = qs.filter(is_material=True)
    if f['channels']:
        qs = qs.filter(channel__in=f['channels'])
    if f['search']:
        qs = qs.filter(Q(group_beneficiary__group__code__icontains=f['search'])
                       | Q(reason_text__icontains=f['search'])
                       | Q(user_created__username__icontains=f['search']))
    qs = qs.order_by('-date_created', '-id').values(
        'date_created', 'group_beneficiary__group__code', 'group_beneficiary__group__location__parent__parent__name',
        'change_type', 'is_material', 'reason_code', 'reason_text', 'channel', 'changed_fields',
        'user_created__username', 'group_beneficiary__group_id')

    def row(r):
        fields = json_for(user, r['changed_fields'] or {})
        changes = [{'field': k, 'before': (v or {}).get('before') if isinstance(v, dict) else None,
                    'after': (v or {}).get('after') if isinstance(v, dict) else None}
                   for k, v in (fields.items() if isinstance(fields, dict) else [])]
        return {'at': _iso(r['date_created']),
                'district': r['group_beneficiary__group__location__parent__parent__name'],
                'hhid': r['group_beneficiary__group__code'], 'change': r['change_type'], 'material': r['is_material'],
                'reason': r['reason_code'], 'reason_text': r['reason_text'],
                'channel': r['channel'], 'fields': changes, 'fields_text': _changes_text(changes),
                'user': r['user_created__username'],
                '_group': str(r['group_beneficiary__group_id']) if r['group_beneficiary__group_id'] else None}
    return qs, lambda records: [row(r) for r in records]


# ─── Exits ─────────────────────────────────────────────────────────────────

def _exit_part(model, level, user, f, member, mode, death, representative):
    qs = model.get_queryset(model.objects.filter(is_deleted=False), user)
    qs = _district(_dates(qs, 'effective_date', f, is_date=True), 'group__location', f)
    if f['still_inactive']:
        qs = qs.filter(reactivated_at__isnull=True)
    if f['search']:
        qs = qs.filter(Q(group__code__icontains=f['search']) | Q(reason_code__icontains=f['search']))
    return qs.annotate(
        effective=F('effective_date'), district=F('group__location__parent__parent__name'), hhid=F('group__code'),
        member=member, level=Value(level, output_field=CharField()), mode_=mode, reason=F('reason_code'),
        death=death, representative=representative, recorded_by=F('user_created__username'),
        reactivated=F('reactivated_at'), reactivated_name=F('reactivated_by__username'),
        group_ref=Cast('group_id', CharField()),
    ).values('effective', 'district', 'hhid', 'member', 'level', 'mode_', 'reason', 'death',
             'representative', 'recorded_by', 'reactivated', 'reactivated_name', 'group_ref')


def _exits(user, f):
    parts = []
    if not f['levels'] or 'HOUSEHOLD' in f['levels']:
        part = _exit_part(HouseholdDeactivation, 'HOUSEHOLD', user, f, Value(None, output_field=CharField()),
                          F('mode'), Value(None, output_field=DateField()), Value(False, output_field=BooleanField()))
        if f['modes']:
            part = part.filter(mode__in=f['modes'])
        parts.append(part)
    if (not f['levels'] or 'MEMBER' in f['levels']) and (not f['modes'] or DeactivationMode.PERMANENT in f['modes']):
        name = Concat('individual__first_name', Value(' '), 'individual__last_name', output_field=CharField())
        parts.append(_exit_part(MemberDeactivation, 'MEMBER', user, f, name,
                                Value(DeactivationMode.PERMANENT, output_field=CharField()),
                                F('date_of_death'), F('was_representative')))
    if not parts:
        return [], lambda records: []
    qs = parts[0].union(*parts[1:], all=True).order_by('-effective') if len(parts) > 1 else \
        parts[0].order_by('-effective')

    def row(r):
        return {'effective': _iso(r['effective']), 'district': r['district'], 'hhid': r['hhid'],
                'member': r['member'], 'level': r['level'], 'mode': r['mode_'], 'reason': r['reason'],
                'date_of_death': _iso(r['death']), 'was_representative': r['representative'],
                'recorded_by': r['recorded_by'], 'reactivated_at': _iso(r['reactivated']),
                'reactivated_by': r['reactivated_name'], 'exit': r['level'], 'reactivated': _iso(r['reactivated']),
                '_group': r['group_ref']}
    return qs, lambda records: [row(r) for r in records]


# ─── Changed before payment ────────────────────────────────────────────────

def _before_payment(user, f):
    from tasaf_payment.models import PaylistItem
    if not f['payment_cycle']:
        raise CaseReportError('case_management.report.window_required')
    window_items = PaylistItem.objects.filter(
        is_deleted=False, paylist__is_deleted=False, paylist__payment_cycle_id=f['payment_cycle'],
        paylist__generated_at__isnull=False)
    items = window_items.filter(payment_account__group=OuterRef('group'))
    window = datetime.timedelta(days=f['days'])
    approved_shortly_before = Q(status=PendingStatus.APPROVED) & Exists(items.filter(
        paylist__generated_at__gte=OuterRef('resolved_at'),
        paylist__generated_at__lte=OuterRef('resolved_at') + window))
    still_pending = Q(status=PendingStatus.PENDING) & Exists(items.filter(
        paylist__generated_at__gte=OuterRef('date_created')))
    pending_then = Q(resolved_at__isnull=False, status=PendingStatus.APPROVED) & Exists(items.filter(
        paylist__generated_at__gte=OuterRef('date_created'), paylist__generated_at__lt=OuterRef('resolved_at')))
    first = items.order_by('paylist__generated_at')
    qs = (_updates(user, {**f, 'date_from': None, 'date_to': None})
          .filter(group_id__in=window_items.values('payment_account__group_id'))
          .filter(approved_shortly_before | still_pending | pending_then)
          .annotate(generated=Subquery(first.values('paylist__generated_at')[:1], output_field=DateTimeField()))
          .select_related('task', 'group', 'location__parent__parent', 'submitted_by')
          .prefetch_related('target')
          .order_by('generated', '-resolved_at', '-id'))

    def finish(records):
        deciders = _names((r.summary or {}).get('decided_by') for r in records)
        versions = _versions(records)
        changes = _place_names([_changes(user, r, versions) for r in records])
        paid = {}
        for item in (window_items.filter(payment_account__group_id__in={r.group_id for r in records})
                     .order_by('-paylist__generated_at')
                     .values('payment_account__group_id', 'amount', 'status', 'payment_account__verification_status',
                             'payment_account__pre_audit_status')):
            paid[item['payment_account__group_id']] = item
        rows = []
        for r, change in zip(records, changes):
            s = r.summary or {}
            item = paid.get(r.group_id, {})
            before_list = r.status == PendingStatus.APPROVED and r.resolved_at and r.generated \
                and r.resolved_at <= r.generated
            rows.append({
                'hhid': r.group.code if r.group else None,
                'district': r.location.parent.parent.name if r.location and r.location.parent
                and r.location.parent.parent else None,
                'type': r.update_type,
                'changes': change,
                'changes_text': _changes_text(change),
                'submitted_by': r.submitted_by.username if r.submitted_by else None,
                'decided_by': deciders.get(s.get('decided_by')),
                'status': r.status,
                'resolved': _iso(r.resolved_at),
                'flag': 'APPROVED_BEFORE_LIST' if before_list else 'PENDING_AT_LIST',
                'days_before': (r.generated - r.resolved_at).days if before_list else None,
                'generated': _iso(r.generated),
                'amount': float(item['amount']) if item.get('amount') is not None else None,
                'item_status': item.get('status'),
                'verification': item.get('payment_account__verification_status'),
                'pre_audit': item.get('payment_account__pre_audit_status'),
                'decision': r.status,
                'account': item.get('payment_account__verification_status'),
                '_id': str(r.id),
                '_group': str(r.group_id) if r.group_id else None,
            })
        return rows
    return qs, finish


# ─── By district ───────────────────────────────────────────────────────────

def _by_district(user, f):
    today = datetime.date.today()
    date_to = f['date_to'] or today
    date_from = f['date_from'] or date_to - datetime.timedelta(days=30)
    length = (date_to - date_from).days + 1
    previous = {**f, 'date_from': date_from - datetime.timedelta(days=length),
                'date_to': date_from - datetime.timedelta(days=1)}
    current = {**f, 'date_from': date_from, 'date_to': date_to}
    district = 'location__parent__parent'
    stale = datetime.datetime.now() - datetime.timedelta(days=PENDING_TOO_LONG_DAYS)

    def counts(qs, path, **aggregates):
        grouped = qs.values(key=F(f'{path}__uuid'), name=F(f'{path}__name'), code=F(f'{path}__code'))
        return {r['key']: r for r in grouped.annotate(**aggregates).order_by()}

    now = Q(date_created__date__gte=date_from)
    updates = counts(_updates(user, {**f, 'date_from': previous['date_from'], 'date_to': date_to}), district,
                     submitted=Count('id', filter=now), was=Count('id', filter=~now),
                     approved=Count('id', filter=now & Q(status=PendingStatus.APPROVED)),
                     rejected=Count('id', filter=now & Q(status=PendingStatus.REJECTED)),
                     pending=Count('id', filter=now & Q(status=PendingStatus.PENDING)),
                     pending_long=Count('id', filter=now & Q(status=PendingStatus.PENDING, date_created__lt=stale)))
    accounts = PaymentChangeAudit.get_queryset(PaymentChangeAudit.objects.filter(is_deleted=False), user)
    accounts = counts(_district(_dates(accounts, 'date_created', current), 'group_beneficiary__group__location', f),
                      'group_beneficiary__group__location__parent__parent', n=Count('id'))
    exits = {}
    for model in (HouseholdDeactivation, MemberDeactivation):
        qs = model.get_queryset(model.objects.filter(is_deleted=False), user)
        for key, r in counts(_district(_dates(qs, 'effective_date', current, is_date=True), 'group__location', f),
                             'group__location__parent__parent', n=Count('id')).items():
            exits.setdefault(key, {'name': r['name'], 'code': r['code'], 'n': 0})['n'] += r['n']
    rows = []
    for key in set(updates) | set(accounts) | set(exits):
        if key is None:
            continue
        u = updates.get(key, {})
        source = u or accounts.get(key) or exits.get(key)
        was = u.get('was', 0)
        submitted = u.get('submitted', 0)
        if not (submitted or accounts.get(key) or exits.get(key)):
            continue
        rows.append({'district': source['name'], 'updates': submitted, 'approved': u.get('approved', 0),
                     'rejected': u.get('rejected', 0), 'pending': u.get('pending', 0),
                     'pending_over_14_days': u.get('pending_long', 0),
                     'account_changes': accounts.get(key, {}).get('n', 0), 'exits': exits.get(key, {}).get('n', 0),
                     'change_vs_previous': round((submitted - was) * 100 / was) if was else None,
                     '_district': str(key), '_code': source.get('code'),
                     '_from': date_from.isoformat(), '_to': date_to.isoformat()})
    rows.sort(key=lambda r: (-r['updates'], r['district'] or ''))
    return rows, list


REPORTS = {
    'dataUpdates': (
        _data_updates,
        ['submitted', 'district', 'hhid', 'type', 'changes', 'reason', 'submitted_by', 'decision', 'channel'],
        {'types', 'statuses', 'channels', 'stages', 'material'},
        ['submitted', 'district', 'village', 'hhid', 'member', 'type', 'changes_text', 'reason', 'channel',
         'submitted_by', 'tmo_decision', 'decided_by', 'decision_note', 'status', 'stage', 'resolved']),
    'accountChanges': (
        _account_changes,
        ['at', 'district', 'hhid', 'change', 'material', 'reason', 'channel', 'fields', 'user'],
        {'changeTypes', 'channels', 'material'},
        ['at', 'district', 'hhid', 'change', 'material', 'reason', 'reason_text', 'channel', 'fields_text', 'user']),
    'exits': (
        _exits,
        ['effective', 'district', 'hhid', 'member', 'exit', 'reason', 'date_of_death', 'recorded_by', 'reactivated'],
        {'levels', 'modes', 'stillInactive'},
        ['effective', 'district', 'hhid', 'member', 'level', 'mode', 'reason', 'date_of_death', 'was_representative',
         'recorded_by', 'reactivated_at', 'reactivated_by']),
    'beforePayment': (
        _before_payment,
        ['hhid', 'district', 'type', 'changes', 'decision', 'flag', 'generated', 'amount', 'account'],
        {'paymentCycle', 'days', 'types'},
        ['hhid', 'district', 'type', 'changes_text', 'submitted_by', 'decided_by', 'status', 'resolved', 'flag',
         'days_before', 'generated', 'amount', 'item_status', 'verification', 'pre_audit']),
    'byDistrict': (
        _by_district,
        ['district', 'updates', 'approved', 'rejected', 'pending', 'pending_over_14_days', 'account_changes', 'exits',
         'change_vs_previous'],
        set(),
        None),
}


def _query(user, kind, filters, export=False):
    if kind not in REPORTS:
        raise CaseReportError('case_management.report.unknown')
    build, columns, _keys, export_columns = REPORTS[kind]
    rows, finish = build(user, _filters(kind, filters))
    return rows, finish, (export_columns or columns) if export else columns


def report_page(user, kind, filters=None, page=0, page_size=25):
    from tasaf_payment.audit_reports import page_of
    rows, finish, columns = _query(user, kind, filters)
    return page_of(rows, columns, page, page_size, finish)


def report_csv(user, kind, filters=None):
    from tasaf_payment.audit_reports import csv_text, export_limit
    rows, finish, columns = _query(user, kind, filters, export=True)
    limit, out = export_limit(), []
    for start in range(0, limit, EXPORT_CHUNK):
        chunk = list(rows[start:min(start + EXPORT_CHUNK, limit)])
        out.extend(finish(chunk))
        if len(chunk) < EXPORT_CHUNK:
            break
    return csv_text(out, columns)
