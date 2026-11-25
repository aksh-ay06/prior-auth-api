"""Format checks for medical codes.

These check *shape*, not existence: validating against the actual CPT (AMA-licensed),
HCPCS and ICD-10-CM code sets needs licensed/periodically refreshed data, which is out
of scope. The functions are the single place to plug a real code-set lookup in later.
"""

import re

from app.models import CodeSystem

# CPT Category I: 5 digits (e.g. 27447). Category II/III and PLA: 4 digits + F/T/U.
_CPT = re.compile(r"^\d{4}[0-9FTU]$")
# HCPCS Level II: a letter A-V followed by 4 digits (e.g. E0601, J1745).
_HCPCS = re.compile(r"^[A-V]\d{4}$")
# ICD-10-CM: letter, digit, alphanumeric, then optionally a dot and up to 4 more characters.
_ICD10 = re.compile(r"^[A-TV-Z]\d[0-9A-Z](?:\.?[0-9A-Z]{1,4})?$")


def normalize_procedure_code(raw: str) -> str:
    return raw.strip().upper()


def procedure_code_system(code: str) -> CodeSystem | None:
    """Infer the code system from a normalized code; None if it matches neither."""
    if _CPT.match(code):
        return CodeSystem.CPT
    if _HCPCS.match(code):
        return CodeSystem.HCPCS
    return None


def normalize_icd10(raw: str) -> str | None:
    """Return the code in canonical dotted form (M17.11), or None if it isn't ICD-10-CM shaped."""
    code = raw.strip().upper()
    if not _ICD10.match(code):
        return None
    undotted = code.replace(".", "")
    return undotted if len(undotted) == 3 else f"{undotted[:3]}.{undotted[3:]}"
