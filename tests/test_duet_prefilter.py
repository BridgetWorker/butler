import pytest

from butler.duet.prefilter import classify_sender, is_automated, sender_matches


def test_ignore_senders_subdomain_case_insensitive():
    assert sender_matches('Boss@Mail.Example.COM', ['example.com'])
    assert sender_matches('a@example.com', ['@example.com'])
    assert sender_matches('a@news.example.com', ['*.example.com'])
    assert sender_matches('Jane <jane@x.org>', ['JANE@x.org'])
    assert not sender_matches('a@notexample.com', ['example.com'])
    assert not sender_matches('a@example.com.evil.io', ['example.com'])
    assert not sender_matches('b@x.org', ['jane@x.org'])
    assert not sender_matches('not-an-address', ['x.org'])
    assert not sender_matches('a@x.org', [])


@pytest.mark.parametrize('addr', ['no-reply@x.com', 'noreply@x.com', 'NoReply+abc@x.com', 'mailer-daemon@x.com',
                                  'notifications@github.com', 'notifications-noreply@github.com', 'donotreply@x.com',
                                  'do-not-reply@x.com', 'no_reply@x.com'])
def test_automated_detected(addr):
    assert is_automated(addr)


@pytest.mark.parametrize('addr', ['jane@x.com', 'support@x.com', 'reply@x.com', 'noah@x.com', 'bad'])
def test_humans_not_automated(addr):
    assert not is_automated(addr)


def test_automated_senders_dropped_unless_vip():
    assert classify_sender('noreply@bank.com', [], []) == 'automated'
    assert classify_sender('noreply@bank.com', ['bank.com'], []) == 'vip'
    assert classify_sender('noreply@bank.com', ['noreply@bank.com'], []) == 'vip'
    assert classify_sender('jane@x.com', [], []) == 'normal'


def test_ignore_wins_over_vip_and_automated():
    assert classify_sender('a@spam.io', ['spam.io'], ['spam.io']) == 'ignore'
    assert classify_sender('noreply@spam.io', [], ['spam.io']) == 'ignore'
