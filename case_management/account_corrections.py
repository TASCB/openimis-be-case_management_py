import logging
import uuid

from django.db.models import Q

from case_management.models import _scope_to_user

logger = logging.getLogger(__name__)

ACCOUNT_LOCATION = 'group_beneficiary__group__location'
DORMANT = 'DORMANT'
EXPORT_COLUMNS = ['HHID', 'Recipient', 'Account number', 'FSP', 'Account type', "FSP's reason", 'Found on',
                  'Region', 'District', 'Ward', 'Village']


def provider_mismatch_q():
    from tasaf_payment import prefixes
    from tasaf_payment.reports import fsp_names_for_code

    table = prefixes.table()
    match = Q(pk__in=[])
    for code, own in table.items():
        others = sorted({p for c, owned in table.items() if c != code for p in owned})
        if not others:
            continue
        on_other = Q(account_number__regex=r'^255(%s)' % '|'.join(p[1:] for p in others))
        if own:
            on_other &= ~Q(account_number__regex=r'^255(%s)' % '|'.join(p[1:] for p in own))
        match |= Q(fsp_name__in=fsp_names_for_code(code)) & on_other
    return match


def _failures():
    from django.db.models import OuterRef
    from tasaf_payment.models import MuseVerificationRecord, MuseVerificationResult
    return (MuseVerificationRecord.objects
            .filter(payment_account=OuterRef('pk'), result=MuseVerificationResult.FAILED, is_deleted=False)
            .order_by('-received_at'))


def corrections(user, **kwargs):
    from django.contrib.contenttypes.models import ContentType
    from django.db.models import CharField, Exists, F, OuterRef, Subquery
    from django.db.models.functions import Cast
    from case_management.models import PendingDataUpdate, PendingStatus, UpdateType
    from tasaf_payment.masking import sees_full_numbers
    from tasaf_payment.models import PaymentAccount, VerificationStatus
    from tasaf_payment.msisdn import MSISDN_DB_PATTERN

    reason = kwargs.get('reason')
    accounts = PaymentAccount.objects.filter(is_deleted=False)
    if reason == 'ANY':
        qs = accounts
    elif reason == 'INVALID_MOBILE':
        qs = accounts.filter(fsp_type='MOBILE').exclude(account_number__regex=MSISDN_DB_PATTERN)
    elif reason == 'PROVIDER_MISMATCH':
        qs = accounts.filter(provider_mismatch_q(), fsp_type='MOBILE')
    elif reason == 'WITHDRAWN':
        qs = accounts.filter(verification_status=VerificationStatus.FAILED, json_ext__has_key='verification_withdrawn')
    elif reason == DORMANT:
        qs = (accounts.filter(verification_status=VerificationStatus.FAILED)
              .annotate(_last_reason=Subquery(_failures().values('failure_reason')[:1]))
              .filter(_last_reason__icontains='dormant'))
    else:
        qs = accounts.filter(verification_status=VerificationStatus.FAILED)
    qs = _scope_to_user(qs.select_related('group_beneficiary__group'), user, ACCOUNT_LOCATION)
    if kwargs.get('account_number__icontains') and not sees_full_numbers(user):
        qs = qs.filter(account_number=kwargs['account_number__icontains'].strip())
    elif kwargs.get('account_number__icontains'):
        qs = qs.filter(account_number__icontains=kwargs['account_number__icontains'].strip())
    if kwargs.get('fsp_type'):
        qs = qs.filter(fsp_type=kwargs['fsp_type'])
    if kwargs.get('location_id'):
        qs = qs.filter(group_beneficiary__group__location_id=kwargs['location_id'])
    if kwargs.get('fsp_code'):
        from tasaf_payment.reports import fsp_names_for_code
        qs = qs.filter(fsp_name__in=fsp_names_for_code(kwargs['fsp_code']))
    if kwargs.get('hhid'):
        qs = qs.filter(group_beneficiary__group__code__icontains=kwargs['hhid'])
    if kwargs.get('recipient_name'):
        term = kwargs['recipient_name']
        qs = qs.filter(
            group_beneficiary__group__groupindividuals__is_deleted=False,
            group_beneficiary__group__groupindividuals__recipient_type='PRIMARY',
        ).filter(
            Q(group_beneficiary__group__groupindividuals__individual__first_name__icontains=term)
            | Q(group_beneficiary__group__groupindividuals__individual__last_name__icontains=term)
        ).distinct()

    waiting = PendingDataUpdate.objects.filter(
        content_type=ContentType.objects.get_for_model(PaymentAccount),
        object_id=Cast(OuterRef('pk'), CharField()), update_type=UpdateType.PAYMENT_CHANGE,
        status=PendingStatus.PENDING, is_deleted=False)
    qs = qs.annotate(failed_on=Subquery(_failures().values('received_at')[:1]), waiting_for_approval=Exists(waiting))
    if reason == 'ANY':
        return qs.order_by('group_beneficiary__group__code', 'id')
    return qs.order_by(F('failed_on').desc(nulls_last=True), '-date_updated')


def _xlsx(rows):
    # text cells: Excel keeps leading zeros, and '=...' stays text, not a formula
    from io import BytesIO
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Font

    book = Workbook(write_only=True)
    sheet = book.create_sheet('Accounts')
    for letter, width in zip('ABCDEFGHIJK', (24, 28, 18, 18, 12, 36, 12, 14, 16, 18, 18)):
        sheet.column_dimensions[letter].width = width
    bold = Font(bold=True)

    def cell(value, header=False):
        c = WriteOnlyCell(sheet, value=value)
        c.data_type, c.number_format = 's', '@'
        if header:
            c.font = bold
        return c

    sheet.append([cell(c, True) for c in EXPORT_COLUMNS])
    for row in rows:
        sheet.append([cell(row[c]) for c in EXPORT_COLUMNS])
    out = BytesIO()
    book.save(out)
    return out.getvalue()


def export(user, qs, file_format='csv'):
    from django.core.files.base import ContentFile
    from django.db.models import OuterRef, Subquery
    from core.models import ExportableQueryModel
    from individual.models import GroupIndividual
    from tasaf_payment.audit_reports import csv_text, export_limit
    from tasaf_payment.masking import number_for

    primary = (GroupIndividual.objects
               .filter(group_id=OuterRef('group_beneficiary__group_id'), is_deleted=False, recipient_type='PRIMARY')
               .order_by('date_created'))
    village = 'group_beneficiary__group__location__'
    rows = (qs.annotate(_first=Subquery(primary.values('individual__first_name')[:1]),
                        _last=Subquery(primary.values('individual__last_name')[:1]),
                        _reason=Subquery(_failures().exclude(failure_reason__isnull=True)
                                         .exclude(failure_reason='').values('failure_reason')[:1]))
            .values_list('group_beneficiary__group__code', '_first', '_last',
                         'group_beneficiary__group__json_ext__primary_recipient', 'account_number', 'fsp_name',
                         'fsp_type', '_reason', 'failed_on',
                         *[village + 'parent__' * up + 'name' for up in (3, 2, 1, 0)])[:export_limit()])
    out = []
    for hhid, first, last, fallback, number, fsp, fsp_type, reason, found, *places in rows.iterator(chunk_size=2000):
        name = f"{first or ''} {last or ''}".strip() or str(fallback or '').strip()
        out.append(dict(zip(EXPORT_COLUMNS, [
            hhid or '', name, number_for(user, number or ''), fsp or '', fsp_type or '', reason or '',
            found.strftime('%Y-%m-%d') if found else '', *[p or '' for p in places]])))
    excel = file_format == ExportableQueryModel.FileFormat.XLSX
    filename = f"{uuid.uuid4()}.{'xlsx' if excel else 'csv'}"
    record = ExportableQueryModel(
        name=filename, model='PaymentAccount', user=user,
        content=ContentFile(_xlsx(out) if excel else csv_text(out, EXPORT_COLUMNS).encode('utf-8'), filename),
        sql_query='case_management.account_corrections.export',
        file_format=ExportableQueryModel.FileFormat.XLSX if excel else ExportableQueryModel.FileFormat.CSV)
    record.save()
    logger.info('account corrections export by %s: %d row(s)', user.username, len(out))
    return record.name
