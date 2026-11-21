"""Create the same lexical terms for memory chunks and queries."""
from hashlib import blake2s
from itertools import groupby
import re
import unicodedata


LEXICAL_INDEX_VERSION = 1
_WORDS = re.compile(r'\d+|[^\W\d_]+')


def _is_cased(character: str) -> bool:
    return character.lower() != character.upper()


def _term(*words: str) -> str:
    # Native FTS takes a query expression, so emit only opaque alphanumeric
    # terms. The separator keeps multi-word features distinct from single words.
    return 'k' + blake2s('\0'.join(words).encode(), digest_size=12).hexdigest()


def _feature_tokens(text: str) -> list[str]:
    words = []
    terms = []
    for match in _WORDS.finditer(text):
        word = match.group()
        if word.isdecimal():
            digits = ''.join(str(unicodedata.decimal(character)) for character in word)
            word = digits.lstrip('0') or '0'
            words.append(word)
            terms.append(_term(word))
            # Exact padding can distinguish IDs that normalize to the same value.
            terms.append(_term('\x01' + digits))
            continue
        for is_cased, characters in groupby(word, key=_is_cased):
            part = ''.join(characters)
            words.append(part)
            if is_cased or len(part) == 1:
                terms.append(_term(part))
            else:
                # Character pairs allow subword matching in unsegmented scripts
                # without counting every individual character as separate evidence.
                terms.extend(_term(first + second) for first, second in zip(part, part[1:]))
    for offset in (1, 2):
        terms.extend(_term(first, second) for first, second in zip(words, words[offset:]))
    return terms


def _numeric_aliases(text: str) -> str:
    if text.isascii():
        return text
    parts = []
    last = 0
    for index, character in enumerate(text):
        if character.isascii() or character.isdecimal() or _is_cased(character):
            continue
        value = unicodedata.numeric(character, None)
        if value is None or value < 0 or not value.is_integer():
            continue
        # Consecutive numeric signs can form an expression with a different value.
        if ((index > 0 and text[index - 1].isnumeric())
                or (index + 1 < len(text) and text[index + 1].isnumeric())):
            continue
        parts.extend((text[last:index], f' {int(value)} '))
        last = index + 1
    parts.append(text[last:])
    return ''.join(parts)


def lexical_terms(text: str) -> str:
    normalized = unicodedata.normalize('NFKC', text).casefold()
    return ' '.join(_feature_tokens(_numeric_aliases(normalized)))
