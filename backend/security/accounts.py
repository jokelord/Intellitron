"""Exact custom account identity contract for books, snapshots and login requests."""
from typing import Annotated
from unicodedata import category

from pydantic import AfterValidator, Field


ACCOUNT_ID_RULE = 'account ID must contain 1..128 Unicode characters, include nonwhitespace, and exclude control, surrogate, line and paragraph separators'


def normalize_account_id(value: str) -> str:
    """Validate without changing case, whitespace, spelling or Unicode form."""
    if (not isinstance(value, str) or not 1 <= len(value) <= 128
            or not any(not character.isspace() for character in value)
            or any(category(character) in {'Cc', 'Cs', 'Zl', 'Zp'} for character in value)):
        raise ValueError(ACCOUNT_ID_RULE)
    return value


AccountID = Annotated[str, Field(strict=True, min_length=1, max_length=128), AfterValidator(normalize_account_id)]
