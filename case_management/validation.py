from datetime import date

CM_REASON_REQUIRED = 'CM_REASON_REQUIRED'
CM_REASON_TEXT_REQUIRED = 'CM_REASON_TEXT_REQUIRED'
CM_REASON_UNKNOWN = 'CM_REASON_UNKNOWN'
CM_NO_CHANGE = 'CM_NO_CHANGE'
CM_USE_PHONE_MUTATION = 'CM_USE_PHONE_MUTATION'
CM_USE_PAYMENT_MUTATION = 'CM_USE_PAYMENT_MUTATION'
CM_INVALID_PHONE = 'CM_INVALID_PHONE'
CM_INVALID_MOBILE_ACCOUNT = 'CM_INVALID_MOBILE_ACCOUNT'
CM_PROVIDER_MISMATCH = 'CM_PROVIDER_MISMATCH'
CM_ACTIVE_MEMBERS_EXIST = 'CM_ACTIVE_MEMBERS_EXIST'
CM_SUCCESSOR_REQUIRED = 'CM_SUCCESSOR_REQUIRED'
CM_PAYMENT_IN_FLIGHT = 'CM_PAYMENT_IN_FLIGHT'
CM_CONFLICT_STALE_VERSION = 'CM_CONFLICT_STALE_VERSION'
CM_ALREADY_DEACTIVATED = 'CM_ALREADY_DEACTIVATED'
CM_NOT_DEACTIVATED = 'CM_NOT_DEACTIVATED'
CM_DECEASED_NOT_SINGLE_MEMBER = 'CM_DECEASED_NOT_SINGLE_MEMBER'
CM_HOUSEHOLD_INACTIVE = 'CM_HOUSEHOLD_INACTIVE'
CM_INVALID_EFFECTIVE_DATE = 'CM_INVALID_EFFECTIVE_DATE'
CM_SELF_APPROVAL = 'CM_SELF_APPROVAL'
CM_NOT_FOUND = 'CM_NOT_FOUND'
CM_TASK_CREATE_FAILED = 'CM_TASK_CREATE_FAILED'
CM_ALREADY_DECIDED = 'CM_ALREADY_DECIDED'
CM_ALREADY_WAITING = 'CM_ALREADY_WAITING'
CM_ACCOUNT_EXISTS = 'CM_ACCOUNT_EXISTS'
CM_UNKNOWN_PROVIDER = 'CM_UNKNOWN_PROVIDER'
CM_INVALID_BANK_ACCOUNT = 'CM_INVALID_BANK_ACCOUNT'
CM_MEMBER_EXISTS = 'CM_MEMBER_EXISTS'
CM_INVALID_MEMBER = 'CM_INVALID_MEMBER'
CM_OUT_OF_SCOPE = 'CM_OUT_OF_SCOPE'
CM_WRONG_REVIEW_STAGE = 'CM_WRONG_REVIEW_STAGE'
CM_NOTE_REQUIRED = 'CM_NOTE_REQUIRED'
CM_MASKED_NUMBER = 'CM_MASKED_NUMBER'

OTHER = 'OTHER'


class CaseValidationError(Exception):
    """Carries a stable machine code plus optional payload for the client to render."""

    def __init__(self, code, message=None, payload=None):
        self.code = code
        self.payload = payload or {}
        super().__init__(message or code)


def require(condition, code, message=None, payload=None):
    if not condition:
        raise CaseValidationError(code, message, payload)


def validate_version(instance, version):
    """Optimistic lock. HistoryModel.save() also checks, but this returns a typed error first."""
    if version is None:
        return
    require(int(version) == int(instance.version), CM_CONFLICT_STALE_VERSION,
            'Record changed since it was read',
            {'expected': int(version), 'current': int(instance.version),
             'id': str(instance.id)})


def validate_reason(reason_code, reason_text, vocabulary, required, min_text_length):
    if not required:
        return
    require(reason_code, CM_REASON_REQUIRED, 'A reason is required for this change')
    require(reason_code in vocabulary, CM_REASON_UNKNOWN,
            f'Unknown reason code {reason_code}', {'allowed': list(vocabulary)})
    if reason_code == OTHER:
        require(reason_text and len(reason_text.strip()) >= min_text_length,
                CM_REASON_TEXT_REQUIRED,
                f'Describe the reason in at least {min_text_length} characters')


def validate_phone(value):
    """Returns the number in the stored 255XXXXXXXXX form; accepts +255…, 255…, 07… and 7…."""
    from tasaf_payment import msisdn
    phone = msisdn.normalise(value)
    require(msisdn.is_valid(phone), CM_INVALID_PHONE,
            'Enter a Tanzanian mobile number: 255 followed by 9 digits starting with 6 or 7, '
            'e.g. 255712345678 or 0712345678')
    return phone


def validate_mobile_account(fsp_type, account_number):
    from tasaf_payment import msisdn
    if fsp_type == 'MOBILE':
        require(msisdn.is_valid(msisdn.normalise(account_number)), CM_INVALID_MOBILE_ACCOUNT,
                'Enter a Tanzanian mobile number: 255 followed by 9 digits starting with 6 or 7')


def validate_mobile_provider(fsp_type, fsp_name, account_number):
    from tasaf_payment import msisdn, prefixes
    from tasaf_payment.models import PaymentAccount
    if fsp_type != 'MOBILE':
        return
    problem = prefixes.problem(PaymentAccount(fsp_type=fsp_type, fsp_name=fsp_name,
                                              account_number=msisdn.normalise(account_number)))
    if problem and problem['code'] == prefixes.PROVIDER_MISMATCH:
        require(False, CM_PROVIDER_MISMATCH,
                f"{problem['prefix']} is a {problem['belongs_to']} number; choose {problem['belongs_to']} "
                f"as the provider or check the number",
                {'prefix': problem['prefix'], 'belongs_to': problem['belongs_to'], 'saved': problem['saved']})


def validate_effective_date(effective_date, not_before=None):
    require(isinstance(effective_date, date), CM_INVALID_EFFECTIVE_DATE,
            'An effective date is required')
    require(effective_date <= date.today(), CM_INVALID_EFFECTIVE_DATE,
            'The effective date cannot be in the future')
    if not_before:
        require(effective_date >= not_before, CM_INVALID_EFFECTIVE_DATE,
                'The effective date precedes enrolment',
                {'not_before': not_before.isoformat()})


def validate_no_active_members(active_members):
    require(not active_members, CM_ACTIVE_MEMBERS_EXIST,
            'Deactivate the remaining members first',
            {'members': [
                {'group_individual_id': str(m.id),
                 'individual_id': str(m.individual_id),
                 'name': f'{m.individual.first_name} {m.individual.last_name}'.strip(),
                 'role': m.role}
                for m in active_members]})


def validate_successors(required_groups, successors_by_group):
    missing = [str(g) for g in required_groups if not successors_by_group.get(str(g))]
    require(not missing, CM_SUCCESSOR_REQUIRED,
            'Nominate a successor for each household this member represents',
            {'groups': missing})
