"""Password encodings are canonical, cost-bounded and preserve raw input."""
import base64
import hashlib
import pytest
from backend.security.passwords import hash_password, parse_password_hash, verify_password


def test_same_password_has_independent_salts_and_verifies_without_trimming():
    first=hash_password('  example password  ',iterations=600000)
    second=hash_password('  example password  ',iterations=600000)
    assert first != second
    parsed=parse_password_hash(first)
    assert parsed.iterations == 600000 and len(parsed.salt) >= 16 and len(parsed.digest) == 32
    assert verify_password('  example password  ',first)
    assert not verify_password('example password',first)
    assert not verify_password('wrong',first)


def known_hash():
    # Independent PBKDF2 reference; no helper under test computes this fixture.
    salt=b'0123456789abcdef'
    digest=hashlib.pbkdf2_hmac('sha256',b'fixture-password',salt,600000,dklen=32)
    encode=lambda value:base64.urlsafe_b64encode(value).decode().rstrip('=')
    return 'pbkdf2_sha256$v1$600000$'+encode(salt)+'$'+encode(digest)


def test_independent_pbkdf2_reference_is_accepted():
    assert verify_password('fixture-password',known_hash())


@pytest.mark.parametrize('change',[
    lambda text:text.replace('v1','v2'), lambda text:text.replace('sha256','sha512'),
    lambda text:text.replace('$600000$','$599999$'),lambda text:text.replace('$600000$','$2000001$'),
    lambda text:text.replace('$600000$','$0600000$'),lambda text:text+'=',
    lambda text:text.replace('MDEyMzQ1Njc4OWFiY2RlZg','AA'),
    lambda text:text.replace('MDEyMzQ1Njc4OWFiY2RlZg','MDEyMzQ1Njc4OWFiY2RlZh'),
    lambda text:text.replace('MDEyMzQ1Njc4OWFiY2RlZg','A'*88),
    lambda text:text.rsplit('$',1)[0]+'$AA',
])
def test_malformed_encoding_rejected_before_kdf(change,monkeypatch):
    encoded=change(known_hash())
    monkeypatch.setattr(hashlib,'pbkdf2_hmac',lambda *a,**k:pytest.fail('malformed hash must not run KDF'))
    with pytest.raises(ValueError):verify_password('fixture-password',encoded)


@pytest.mark.parametrize('iterations',[True,599999,2000001,600000.0,'600000'])
def test_hash_creation_rejects_unbounded_or_ambiguous_cost(iterations):
    with pytest.raises(ValueError):hash_password('fixture-password',iterations=iterations)
