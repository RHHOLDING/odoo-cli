"""A profile without its own credentials must never borrow those of another profile or of a .env file.

Before 2.3.1 a profile without a password made ``get_odoo_client`` load the configuration a second time,
which resolved the default profile, and sent that profile's password to the first profile's server.
These tests run the real CLI against a local HTTP sink and check that the default profile's password
never reaches it.
"""

import http.server
import os
import subprocess
import sys
import threading

import pytest

SENTINEL = 'sentinel-default-profile-password'


class _Sink(http.server.BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802 (http.server API)
        self.server.bodies.append(self.rfile.read(int(self.headers.get('Content-Length', 0))))
        self.send_response(500)
        self.end_headers()

    def log_message(self, *args):
        pass


@pytest.fixture
def sink():
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), _Sink)
    server.bodies = []
    thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
    thread.start()
    yield f'http://127.0.0.1:{server.server_port}', server.bodies
    server.shutdown()


@pytest.fixture
def home(tmp_path, sink):
    """A HOME whose default profile and .env carry the sentinel password; profile ``other`` has none."""
    url = sink[0]
    config = tmp_path / '.config' / 'odoo-cli'
    config.mkdir(parents=True)
    (config / 'config.yaml').write_text(
        'default_profile: main\n'
        'profiles:\n'
        '  main:\n'
        f'    url: {url}\n'
        '    db: main_db\n'
        '    username: main-user\n'
        f'    password: {SENTINEL}\n'
        '  other:\n'
        f'    url: {url}\n'
        '    db: other_db\n'
        '    username: other-user\n')
    (tmp_path / '.odoo-cli.env').write_text(
        f'ODOO_URL={url}\nODOO_DB=main_db\nODOO_USERNAME=main-user\nODOO_PASSWORD={SENTINEL}\n')
    return tmp_path


def _run(home, *args):
    env = {'PATH': os.environ.get('PATH', ''), 'HOME': str(home), 'XDG_CONFIG_HOME': str(home / '.config')}
    return subprocess.run([sys.executable, '-m', 'odoo_cli.cli', *args], capture_output=True, text=True,
                          env=env, cwd=str(home), timeout=60)


@pytest.mark.parametrize('extra', [[], ['--url', 'http://127.0.0.1:9', '--db', 'x']])
def test_a_profile_without_password_never_sends_the_default_profile_password(home, sink, extra):
    _url, bodies = sink
    result = _run(home, '--json', '-p', 'other', *extra, 'exec', '-c', 'result = 1')
    assert result.returncode != 0
    assert 'password' in result.stdout
    assert not any(SENTINEL.encode() in body for body in bodies)


def test_a_library_call_for_another_server_takes_no_configured_credentials(home, monkeypatch):
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setenv('XDG_CONFIG_HOME', str(home / '.config'))
    monkeypatch.chdir(home)
    for name in ('ODOO_URL', 'ODOO_DB', 'ODOO_USERNAME', 'ODOO_PASSWORD', 'ODOO_PROFILE', 'ODOO_CONFIG'):
        monkeypatch.delenv(name, raising=False)
    import odoo_cli.config as config_module
    from odoo_cli.client import get_odoo_client
    monkeypatch.setattr(config_module, '_profile_manager', None)
    with pytest.raises(ValueError, match='password'):
        get_odoo_client(url='http://127.0.0.1:9', db='x', username='someone')


def test_the_default_profile_still_connects_with_its_own_password(home, sink):
    _url, bodies = sink
    _run(home, '--json', 'exec', '-c', 'result = 1')
    assert any(SENTINEL.encode() in body for body in bodies)  # its own server: the sink

