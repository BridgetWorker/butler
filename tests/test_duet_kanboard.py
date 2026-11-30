import base64
import json

import pytest

from butler.duet import config as C
from butler.duet.sources import SourceError
from butler.duet.sources.kanboard import KanboardClient
from tests.duet_helpers import FakeHttp, http_error, timeout_error

URL = 'http://kb.example/jsonrpc.php'


def rpc(result):
    return {'jsonrpc': '2.0', 'id': 1, 'result': result}


def client(http):
    return KanboardClient(URL, 'tok', opener=http)


def test_call_sends_basic_auth_and_curl_user_agent():
    http = FakeHttp().on('jsonrpc.php', rpc([{'id': '1'}]))
    assert client(http).open_tasks(34) == [{'id': '1'}]
    (req,) = http.requests
    assert req.headers['user-agent'] == 'curl/8.5.0'
    assert req.headers['authorization'] == 'Basic ' + base64.b64encode(b'jsonrpc:tok').decode()
    body = json.loads(req.body)
    assert body['method'] == 'getAllTasks' and body['params'] == {'project_id': 34, 'status_id': 1}
    assert req.method == 'POST' and req.timeout == 15


def test_project_name_cached_and_false_result_is_empty():
    http = FakeHttp().on('jsonrpc.php', rpc({'name': 'Personal'}))
    c = client(http)
    assert c.project_name(34) == 'Personal' and c.project_name(34) == 'Personal'
    assert len(http.requests) == 1
    assert client(FakeHttp().on('jsonrpc.php', rpc(False))).open_tasks(1) == []


@pytest.mark.parametrize('failure, category', [
    (http_error(522), 'http_522'), (http_error(403), 'auth'), (http_error(401), 'auth'), (http_error(500), 'http_500'),
    (timeout_error(), 'timeout'), (TimeoutError(), 'timeout'),
])
def test_timeout_and_403_same(failure, category):
    c = client(FakeHttp().on('jsonrpc.php', failure))
    with pytest.raises(SourceError) as exc:
        c.open_tasks(34)
    assert exc.value.category == category and c.down


def test_bad_json_and_rpc_error_are_bad_output():
    for response in ('not json', {'jsonrpc': '2.0', 'error': {'code': -1, 'message': 'x'}}, {'jsonrpc': '2.0'}, [1]):
        c = client(FakeHttp().on('jsonrpc.php', response))
        with pytest.raises(SourceError) as exc:
            c.open_tasks(1)
        assert exc.value.category == 'bad_output' and c.down


def test_breaker_skips_remaining_calls():
    http = FakeHttp().on('jsonrpc.php', http_error(522))
    c = client(http)
    for _ in range(3):
        with pytest.raises(SourceError) as exc:
            c.open_tasks(34)
        assert exc.value.category == 'http_522'
    assert len(http.requests) == 1  # only the first call touched the network
    assert c.project_name(34) == ''


def test_from_config_reads_token_lazily(tmp_path):
    token = tmp_path / 'tok'
    cfg = C.parse({'duet': {'kanboard': {'url': URL, 'token_file': str(token), 'read_project_ids': [34]}}}).kanboard
    with pytest.raises(SourceError) as exc:
        KanboardClient.from_config(cfg)
    assert exc.value.category == 'auth'
    token.write_text('secret\n')
    assert KanboardClient.from_config(cfg).token == 'secret'
    with pytest.raises(SourceError) as exc:
        KanboardClient.from_config(None)
    assert exc.value.category == 'not_configured'
