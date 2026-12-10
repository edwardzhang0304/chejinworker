"""RDV wire contract. Allocation is server-owned; legacy deployments omit it."""
import re
import uuid

MIN_RDV = 0x10000000
MAX_RDV = 0x7fffffff
MAX_CANDIDATES = 16


def valid_rdv(value):
    return (isinstance(value, str) and re.fullmatch(r"[1-7][0-9a-f]{7}", value) is not None)


def valid_application_id(value):
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value
    except (ValueError, TypeError, AttributeError):
        return False


def validate_pair(rdv, application_id):
    if rdv is None and application_id is None:
        return
    if not valid_rdv(rdv) or not valid_application_id(application_id):
        raise ValueError("HOOK_RDV_CONFIGURATION_INVALID")
