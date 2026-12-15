"""A profile's credentials must never reach another server.

Before 2.3.1 a profile without a password made ``get_odoo_client`` load the configuration a second time,
which resolved the default profile, and sent that profile's password to the first profile's server.
These tests run the real CLI against local HTTP sinks and check that no configured secret reaches a
server it was not configured for.
"""

import http.server
import os
import subprocess
import sys
import threading

import pytest

PROFILE_SECRET = 'sentinel-default-profile-password'
ENV_SECRET = 'sentinel-dotenv-password'


class _Sink(http.server.BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802 (http.server API)
        self.server.bodies.append(self.rfile.read(int(self.headers.get('Content-Length', 0))))
        self.send_response(500)
        self.end_headers()

    def log_message(self, *args):
        pass


def _start_sink():
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), _Sink)
    server.bodies = []
    threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True).start()
    return server


@pytest.fixture
def sinks():
    """Two servers: ``main`` (where the profiles point) and ``other`` (only ever named by an override)."""
    servers = {'main': _start_sink(), 'other': _start_sink()}
    yield {name: (f'http://127.0.0.1:{s.server_port}', s.bodies) for name, s in servers.items()}
    for server in servers.values():
        server.shutdown()


def _leaked(sinks, *secrets):
    return [(name, secret) for name, (_url, bodies) in sinks.items() for secret in secrets
            for body in bodies if secret.encode() in body]


@pytest.fixture
def home(tmp_path, sinks):
    """A HOME with default profile ``main`` (password), ``other`` (none), ``nourl`` (none, readonly: null)."""
    url = sinks['main'][0]
    config = tmp_path / '.config' / 'odoo-cli'
    config.mkdir(parents=True)
    (config / 'config.yaml').write_text(
        'default_profile: main\n'
        'profiles:\n'
        '  main:\n'
        f'    url: {url}\n'
        '    db: main_db\n'
        '    username: main-user\n'
        f'    password: {PROFILE_SECRET}\n'
        '    verify_ssl: false\n'
        '  other:\n'
        f'    url: {url}\n'
        '    db: other_db\n'
        '    username: other-user\n'
        '  nourl:\n'
        '    db: nourl_db\n'
        '    username: nourl-user\n'
        '    readonly: null\n')
    (tmp_path / '.odoo-cli.env').write_text(
        f'ODOO_URL={url}\nODOO_DB=main_db\nODOO_USERNAME=main-user\nODOO_PASSWORD={ENV_SECRET}\n')
    return tmp_path


@pytest.fixture
def config_file(home):
    return home / '.config' / 'odoo-cli' / 'config.yaml'


def _run(home, *args):
    env = {'PATH': os.environ.get('PATH', ''), 'HOME': str(home), 'XDG_CONFIG_HOME': str(home / '.config')}
    return subprocess.run([sys.executable, '-m', 'odoo_cli.cli', *args], capture_output=True, text=True,
                          env=env, cwd=str(home), timeout=60)


@pytest.mark.parametrize('profile, override', [
    ('other', False),   # no password: must not borrow the default profile's
    ('other', True),    # same, with --url/--db naming another server
    ('nourl', False),   # no url and readonly: null: must not fall back to the default profile's server
])
def test_a_profile_without_credentials_sends_no_other_secret(home, sinks, profile, override):
    extra = ['--url', sinks['other'][0], '--db', 'x'] if override else []
    result = _run(home, '--json', '-p', profile, *extra, 'exec', '-c', 'result = 1')
    assert result.returncode != 0
    assert 'Missing required configuration' in result.stdout
    assert _leaked(sinks, PROFILE_SECRET, ENV_SECRET) == []


@pytest.mark.parametrize('content', ['profiles: [unclosed\n', 'profiles:\n  main: null\n', 'false\n'])
def test_an_unreadable_profile_file_does_not_fall_back_to_dotenv(home, config_file, sinks, content):
    config_file.write_text(content)
    result = _run(home, '--json', 'exec', '-c', 'result = 1')
    assert result.returncode == 2
    assert 'Profile configuration could not be read' in result.stdout
    assert '"error_type": "profile_not_found"' in result.stdout
    assert _leaked(sinks, PROFILE_SECRET, ENV_SECRET) == []
    for offline in (['config', 'list'], ['profiles', 'list']):  # offline commands still run
        assert _run(home, '--json', *offline).returncode == 0, offline


def test_the_default_profile_still_connects_with_its_own_password(home, sinks):
    _run(home, '--json', 'exec', '-c', 'result = 1')
    assert _leaked(sinks, PROFILE_SECRET) == [('main', PROFILE_SECRET)]


@pytest.fixture
def library(home, monkeypatch):
    """``get_odoo_client`` reading the HOME above, as a library caller would."""
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setenv('XDG_CONFIG_HOME', str(home / '.config'))
    monkeypatch.chdir(home)
    for name in ('ODOO_URL', 'ODOO_DB', 'ODOO_USERNAME', 'ODOO_PASSWORD', 'ODOO_PROFILE', 'ODOO_CONFIG',
                 'ODOO_NO_VERIFY_SSL'):
        monkeypatch.delenv(name, raising=False)
    import odoo_cli.config as config_module
    from odoo_cli.client import get_odoo_client
    monkeypatch.setattr(config_module, '_profile_manager', None)
    return get_odoo_client


@pytest.mark.parametrize('target', [
    {'server': 'other', 'db': 'main_db'},
    {'server': 'main', 'db': 'another_db'},
    {'db': 'another_db'},                      # no url: the configured server, but another database
    {'server': 'main', 'suffix': '/proxy', 'db': 'main_db'},
    {'server': 'main', 'suffix': '/?route=b', 'db': 'main_db'},
    {'server': 'main', 'suffix': '/', 'db': 'main_db'},
    {'server': 'main', 'suffix': '#b', 'db': 'main_db'},
])
def test_a_library_call_for_another_server_or_database_takes_no_configured_credentials(library, sinks, target):
    kwargs = {'db': target['db'], 'username': 'someone'}
    if 'server' in target:
        kwargs['url'] = sinks[target['server']][0] + target.get('suffix', '')
    with pytest.raises(ValueError, match='password'):
        library(**kwargs)
    assert _leaked(sinks, PROFILE_SECRET, ENV_SECRET) == []


def test_an_explicitly_empty_url_does_not_select_the_configured_server(library, sinks):
    with pytest.raises(ValueError, match='url'):
        library(url='', db='main_db', username='someone', password='caller-secret')
    assert _leaked(sinks, 'caller-secret') == []


def test_tls_settings_of_the_configuration_stay_with_its_server(library, sinks, monkeypatch):
    from odoo_cli.client import OdooClient
    monkeypatch.setattr(OdooClient, 'connect', lambda self: None)
    assert library(url=sinks['other'][0], db='main_db', username='u', password='p').verify_ssl is True


def test_a_repaired_profile_file_is_read_again_in_the_same_process(library, config_file):
    good = config_file.read_text()
    config_file.write_text('false\n')
    import odoo_cli.config as config_module
    with pytest.raises(config_module.ProfileConfigUnreadable):
        config_module.load_config()
    config_file.write_text(good)
    repaired = config_module.load_config()
    assert (repaired['_profile'], repaired['password']) == ('main', PROFILE_SECRET)


def test_an_unreadable_profile_file_is_never_overwritten(home, config_file):
    config_file.write_text(config_file.read_text() + '  broken: null\n')
    before = config_file.read_text()
    result = _run(home, '--json', 'config', 'add', 'new', '--url', 'https://x.example', '--db', 'x',
                  '--username', 'u', '--password', 'p')
    assert result.returncode != 0
    assert config_file.read_text() == before


@pytest.mark.parametrize('name_server', [False, True])  # nothing named, or exactly the configured url and db
def test_a_library_call_for_the_configured_server_still_uses_its_credentials(library, sinks, name_server):
    kwargs = {'url': sinks['main'][0], 'db': 'main_db'} if name_server else {'readonly': True}
    with pytest.raises(Exception):  # the sink answers HTTP 500: what matters is what was sent
        library(**kwargs)
    assert _leaked(sinks, PROFILE_SECRET) == [('main', PROFILE_SECRET)]
