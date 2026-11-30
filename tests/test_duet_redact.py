import pytest

from butler.duet.redact import REDACTED, find_sensitive, luhn_ok, redact_text


@pytest.mark.parametrize('text, secret', [
    ('Your verification code is 483920, do not share it', '483920'),
    ('Your code: 4839', '4839'),
    ('OTP 12345678 expires soon', '12345678'),
    ('Use passcode 998877 to sign in', '998877'),
    ('483920 is your verification code', '483920'),
    ('Security code 123-456 for login', '123-456'),
])
def test_codes_redacted(text, secret):
    out = redact_text(text)
    assert REDACTED in out and secret not in out


@pytest.mark.parametrize('text', ['password: hunter2', 'Your password is Tr0ub4dor', 'PWD=abc123x', 'passphrase = blue horse'])
def test_passwords_redacted(text):
    out = redact_text(text)
    assert REDACTED in out
    assert 'hunter2' not in out and 'Tr0ub4dor' not in out and 'abc123x' not in out


def test_otp_password_card_luhn_ssn_redacted():
    out = redact_text('Card 4111 1111 1111 1111 and 4111-1111-1111-1111, SSN 123-45-6789, code 654321, password: x9y8z7')
    assert out.count(REDACTED) == 5
    for secret in ('4111', '123-45-6789', '654321', 'x9y8z7'):
        assert secret not in out


def test_non_luhn_digits_kept():
    assert not luhn_ok('1234 5678 9012 3456')
    text = 'Order 1234 5678 9012 3456 shipped, tracking 9400111899223197428490, call 5551234567, 2026 budget'
    assert redact_text(text) == text
    assert redact_text('Meet at 1500 Main Street room 4821') == 'Meet at 1500 Main Street room 4821'


def test_plain_words_and_reset_text_untouched():
    for text in ('Password reset requested', 'Postal code for Baton Rouge', 'Your code was sent', 'The pin is on the map 3'):
        assert redact_text(text) == text


def test_find_sensitive_categories():
    assert find_sensitive('4111 1111 1111 1111') == ['card']
    assert find_sensitive('ssn 123-45-6789') == ['ssn']
    assert find_sensitive('password: abc') == ['password']
    assert find_sensitive('your code is 123456') == ['code']
    assert find_sensitive('lunch at noon') == []
    assert find_sensitive(None) == []
