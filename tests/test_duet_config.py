import pytest

from butler.duet import config as C


def full():
    return {'duet': {
        'mail': {'himalaya_bin': '/usr/bin/himalaya', 'page_size': 20,
                 'accounts': [{'name': 'one', 'label': 'One', 'address': 'A@One.com', 'signature': 'Sig'},
                              {'name': 'bridget', 'label': 'Bot'}, {'name': 'bad name!'}, {'name': 'one'}],
                 'send_command': ['/usr/bin/python3', '/x/send.py']},
        'calendar': {'env_file': '/etc/hass.env', 'labels': {'calendar.family': 'Family', 'junk': 'x'}},
        'kanboard': {'url': 'http://kb.example/jsonrpc.php', 'token_file': '/etc/kb', 'read_project_ids': [34, 35]},
        'gmail': {'command': []},
        'news': {'feeds': ['https://a.example/rss', 'ftp://bad', 'https://a.example/rss', 'https://b.example/atom'], 'max': 2},
    }}


def test_full_parse_and_forbidden_account():
    cfg = C.parse(full())
    assert [a.name for a in cfg.mail.accounts] == ['one']  # bridget (assistant inbox), bad names, duplicates dropped
    assert cfg.mail.accounts[0].address == 'a@one.com' and cfg.mail.page_size == 20
    assert cfg.mail.send_command == ('/usr/bin/python3', '/x/send.py')
    assert cfg.calendar.labels == {'calendar.family': 'Family'} and cfg.calendar.url_var == 'HASS_URL'
    assert cfg.kanboard.read_project_ids == (34, 35) and cfg.kanboard.owner_user_id == 1
    assert cfg.gmail is None
    assert cfg.news.feeds == ('https://a.example/rss', 'https://b.example/atom') and cfg.news.max == 2
    assert cfg.account('one') is not None and cfg.account('bridget') is None
    assert 'mail: an account was rejected' in cfg.warnings


@pytest.mark.parametrize('host', [None, {}, {'duet': None}, {'duet': 'x'}, {'duet': {}}, []])
def test_missing_sections_disable_everything(host):
    cfg = C.parse(host)
    assert cfg.mail is cfg.calendar is cfg.kanboard is cfg.gmail is cfg.news is None


def test_invalid_sections_disable_only_that_feature():
    host = full()
    host['duet']['mail']['himalaya_bin'] = 'himalaya'
    host['duet']['kanboard']['url'] = 'file:///etc/passwd'
    host['duet']['news']['feeds'] = ['nope']
    cfg = C.parse(host)
    assert cfg.mail is None and cfg.kanboard is None and cfg.news is None
    assert cfg.calendar is not None
    assert C.parse({'duet': {'mail': {'himalaya_bin': '/x/h', 'accounts': [{'name': 'bridget'}]}}}).mail is None
    assert C.parse({'duet': {'gmail': {'command': ['/x/g']}}}).gmail.command == ('/x/g',)


def test_env_and_secret_files(tmp_path):
    env = tmp_path / 'env'
    env.write_text('# c\nHASS_URL="http://ha:8123"\nexport HASS_TOKEN=abc\nBAD LINE\nEMPTY=\n')
    assert C.read_env_file(env) == {'HASS_URL': 'http://ha:8123', 'HASS_TOKEN': 'abc', 'EMPTY': ''}
    assert C.read_env_file(tmp_path / 'missing') == {}
    secret = tmp_path / 'tok'
    secret.write_text(' tok \n')
    assert C.read_secret_file(secret) == 'tok' and C.read_secret_file(tmp_path / 'none') == ''
