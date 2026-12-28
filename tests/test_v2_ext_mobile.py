"""Mobile monitor: real local HTTP requests, synthetic journal, no model calls."""
import base64
import json
import threading
from http.client import HTTPConnection

import pytest
from test_v2_ext_ecc_catalog import export  # noqa: F401
from test_v2_ext_runner_resume import KEY, create, setup, witness  # noqa: F401

from scripts import v2_ext_ecc_native as native
from scripts import v2_ext_mobile as mobile
from scripts import v2_ext_runner_resume as resume

TOKEN = 'a' * 64
AUTH = 'Basic ' + base64.b64encode(('operator:' + TOKEN).encode()).decode()


@pytest.fixture
def monitor(setup):  # noqa: F811
    journal = create(setup)
    server = mobile.server(journal.path.parent, KEY, TOKEN, 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]

    def request(method, path, body=None, *, auth=AUTH, headers=None):
        conn = HTTPConnection('127.0.0.1', port, timeout=3)
        fields = {'Authorization': auth, **(headers or {})}
        try:
            conn.request(method, path, body, fields)
            response = conn.getresponse()
            return response.status, response.read(), dict(response.getheaders())
        finally:
            conn.close()

    try:
        yield journal, request, f'http://127.0.0.1:{port}'
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def post(request, origin, digest, **extra):
    return request('POST', '/api/pause', json.dumps({'checkpoint_sha256': digest}),
                   headers={'Content-Type': 'application/json', 'Origin': origin,
                            'X-V2-Action': 'pause', **extra})


def test_auth_and_host(monitor):
    _, request, _ = monitor
    assert request('GET', '/api/status', auth='')[0] == 401
    assert request('GET', '/api/status', auth='Basic bad')[0] == 401
    assert request('GET', '/api/status', headers={'Host': 'evil.invalid'})[0] == 403
    assert request('GET', '/api/status')[0] == 200
    assert request('GET', '/checkpoint.json')[0] == 404
    assert request('GET', '/api/status?path=/etc/passwd')[0] == 404


def test_mobile_status_is_minimal(monitor, setup):  # noqa: F811
    journal, request, _ = monitor
    plan = setup[0][0]
    journal.begin(plan['case'])
    journal.finish(plan['case'], witness(plan), 'e' * 64)
    status, raw, headers = request('GET', '/api/status')
    assert status == 200
    result = json.loads(raw)
    assert result['passed_launches'] == 1 and result['total_launches'] == 52
    assert result['production_ready'] is False and result['publication_authorized'] is False
    assert result['checkpoint_sha256'] == journal.digest()
    assert b'proof' not in raw and TOKEN.encode() not in raw and KEY.hex().encode() not in raw
    assert headers['Cache-Control'] == 'no-store'
    assert headers['X-Frame-Options'] == 'DENY'
    page = request('GET', '/')[1]
    assert b'viewport' in page and b'/app.js' in page
    assert b'/api/pause' in request('GET', '/app.js')[1]
    assert TOKEN.encode() not in page


def test_pause_requires_origin_and_current_snapshot(monitor, setup):  # noqa: F811
    journal, request, origin = monitor
    old = journal.digest()
    assert post(request, 'https://evil.invalid', old)[0] == 403
    assert post(request, origin, old, **{'X-V2-Action': 'other'})[0] == 403
    journal.begin(setup[0][0]['case'])
    assert post(request, origin, old)[0] == 409
    assert not mobile.pause_requested(journal)
    assert post(request, origin, journal.digest())[0] == 200
    assert mobile.pause_requested(journal)
    assert post(request, origin, journal.digest())[0] == 200
    assert json.loads(request('GET', '/api/status')[1])['pause_requested'] is True


def test_pause_stops_before_next_case(monitor, setup, monkeypatch):  # noqa: F811
    journal, request, origin = monitor
    plans = setup[0]
    calls = []

    def launch(_image, out, plan):
        calls.append(plan['case'])
        row = witness(plan)
        path = out / (plan['case'].replace(':', '-') + '.log')
        path.write_text('V2_RESULT ' + json.dumps(row) + '\n')
        path.chmod(0o600)
        assert post(request, origin, journal.digest())[0] == 200
        return row

    monkeypatch.setattr(native, 'run_case', launch)
    report, ok = native.run_matrix(setup[1]['image'], journal.path.parent, plans,
                                   {p['case'] for p in plans[:2]}, journal)
    assert not ok and report['paused_at_boundary'] is True
    assert calls == [plans[0]['case']] and len(journal.results()) == 1
    assert journal.pending() is None
    assert not report['production_ready']


def test_invalid_checkpoint_is_not_exposed(monitor):
    journal, request, _ = monitor
    journal.path.write_text('{}')
    status, raw, _ = request('GET', '/api/status')
    assert status == 409 and str(journal.path).encode() not in raw


def test_forged_pause_fails_closed(monitor):
    journal, _, _ = monitor
    path = journal.path.parent / mobile.PAUSE
    path.write_text('{}')
    path.chmod(0o600)
    with pytest.raises(ValueError):
        mobile.pause_requested(journal)


def test_pause_is_not_transferred_to_new_runner(monitor, setup, tmp_path):  # noqa: F811
    journal, request, origin = monitor
    assert post(request, origin, journal.digest())[0] == 200
    target = tmp_path / 'other'
    target.mkdir(mode=0o700)
    next_run = resume.Journal(target / 'checkpoint.json', KEY, setup[1], setup[0], native.valid_result,
                              source=journal.path, expected_sha=journal.digest())
    assert not mobile.pause_requested(next_run)
    # Copying an old pause to another path is not an authorization.
    path = target / mobile.PAUSE
    path.write_bytes((journal.path.parent / mobile.PAUSE).read_bytes())
    path.chmod(0o600)
    with pytest.raises(ValueError):
        mobile.pause_requested(next_run)


def test_no_unapproved_operations(monitor):
    journal, request, origin = monitor
    assert request('POST', '/api/pause', '{}', auth='')[0] == 401
    assert request('POST', '/api/pause', '{}')[0] == 403
    fields = {'Origin': origin, 'Content-Type': 'application/json', 'X-V2-Action': 'pause'}
    assert request('POST', '/api/pause', 'x' * 257, headers=fields)[0] == 400
    assert request('POST', '/api/pause', '{"command":"run"}', headers=fields)[0] == 409
    assert request('POST', '/api/publish', '{}', headers=fields)[0] == 404
    assert request('POST', '/api/resume', '{}', headers=fields)[0] == 404
    assert request('OPTIONS', '/api/status')[0] == 501
    assert not mobile.pause_requested(journal)


def test_pause_before_first_case(monitor, setup, monkeypatch):  # noqa: F811
    journal, request, origin = monitor
    assert post(request, origin, journal.digest())[0] == 200

    def launch(*args):
        pytest.fail('No launch permitted while paused')

    monkeypatch.setattr(native, 'run_case', launch)
    report, ok = native.run_matrix(setup[1]['image'], journal.path.parent, setup[0],
                                   {setup[0][0]['case']}, journal)
    assert not ok and report['paused_at_boundary'] and not journal.state['attempts']


def test_private_configuration(setup, tmp_path):  # noqa: F811
    journal = create(setup)
    with pytest.raises(ValueError):
        mobile.server(journal.path.parent, KEY, KEY.hex(), 0)
    with mobile.server(journal.path.parent, KEY, TOKEN, 0) as server:
        assert server.server_address[0] == '127.0.0.1'
    directory = tmp_path / 'public'
    directory.mkdir(mode=0o755)
    with pytest.raises(ValueError):
        mobile.server(directory, KEY, TOKEN, 0)
    link = tmp_path / 'link'
    link.symlink_to(journal.path.parent, target_is_directory=True)
    with pytest.raises(ValueError):
        mobile.server(link, KEY, TOKEN, 0)


def test_invalid_pause_prevents_launch(monitor, setup, monkeypatch):  # noqa: F811
    journal, _, _ = monitor
    path = journal.path.parent / mobile.PAUSE
    path.write_text('invalid')
    path.chmod(0o600)

    def launch(*args):
        pytest.fail('No launch permitted with invalid pause receipt')

    monkeypatch.setattr(native, 'run_case', launch)
    with pytest.raises(ValueError):
        native.run_matrix(setup[1]['image'], journal.path.parent, setup[0],
                          {setup[0][0]['case']}, journal)
    assert not journal.state['attempts']
