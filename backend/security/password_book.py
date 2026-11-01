"""Strict editable user-book schema shared by runtime and offline administration."""
from pydantic import BaseModel, ConfigDict, Field

from .accounts import AccountID, ACCOUNT_ID_RULE


class PasswordBookUser(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, hide_input_in_errors=True)
    id: AccountID
    password: str = Field(strict=True, min_length=1, max_length=4096, repr=False)


class PasswordBook(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, hide_input_in_errors=True)
    users: tuple[PasswordBookUser, ...] = Field(max_length=65536)


def parse_password_book(document) -> PasswordBook:
    """Validate exact IDs and reject duplicates before building any credential dictionary."""
    try:
        book = PasswordBook.model_validate(document)
        ids = [row.id for row in book.users]
        if len(set(ids)) != len(ids):
            raise ValueError('duplicate ID')
        return book
    except ValueError:
        raise ValueError(f'Invalid private password book: IDs must be unique; {ACCOUNT_ID_RULE}; contents suppressed') from None
