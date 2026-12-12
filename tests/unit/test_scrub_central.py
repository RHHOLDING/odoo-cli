"""2.3.1 r1: one display_url and one scrub; every output that shows an address or a secret goes through them.

Where the finding was about requests or urllib3 the tests use the real stack against a local socket server."""
import json
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
import requests
from click.testing import CliRunner

import odoo_cli.client as client_module
from odoo_cli.client import OdooClient, RequestMayHaveRun, RequestNotSent
from odoo_cli.redact import INVALID_URL, display_url, scrub

SECRET = "SECRETQ9"
PASSWORD = "hunter2pw"


class Server:
    """A local HTTP server that answers every POST with one fixed status, headers and body."""

    def __init__(self, status=200, headers=None, body=b""):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                self.send_response(outer.status)
                for key, value in outer.headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(outer.body)))
                self.end_headers()
                self.wfile.write(outer.body)

            def log_message(self, *args):
                pass

        self.status, self.headers, self.body = status, headers or {}, body
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def serve():
    servers = []

    def start(*args, **kwargs):
        servers.append(Server(*args, **kwargs))
        return servers[-1]

    yield start
    for server in servers:
        server.close()


def closed_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def client_for(url, password=PASSWORD):
    client = OdooClient(url=url, db="demo", username="u", password=password, timeout=5)
    client.uid = 2
    return client


def rpc_error(message):
    return json.dumps({"jsonrpc": "2.0", "id": 1, "error": {"code": 200, "message": message}}).encode()


# --- display_url ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize("raw, shown", [
    ("https://u:p@h.example:8069/odoo?t=1#f", "https://h.example:8069/odoo"),
    ("  https://u:p@h.example/x?t=1  ", "https://h.example/x"),
    ("//u:p@h.example/p", "//h.example/p"),
    ("/relative?t=1", "/relative"),
    ("https://h.example/a@b", "https://h.example/a@b"),
    ("https://", INVALID_URL),
    ("", INVALID_URL),
    ("http://[::1", INVALID_URL),
    (None, "None"),
])
def test_display_url(raw, shown):
    assert display_url(raw) == shown


def test_display_url_never_raises_on_what_urlsplit_rejects():
    for raw in ("http://[::1?token=" + SECRET, "https://h:99999999999/x?t=" + SECRET, "\x00\x01", b"https://x/?t=" + SECRET.encode()):
        assert SECRET not in display_url(raw)


# --- requests / urllib3 stack ---------------------------------------------------------------------------------

def test_a_real_connection_refusal_does_not_print_a_query_requests_normalised():
    # %53 is 'S': requests prints the query as SECRETQ9, not as it was configured
    client = client_for(f"http://127.0.0.1:{closed_port()}/odoo?k=%53ECRETQ9&x=1")
    with pytest.raises(RequestNotSent) as raised:
        client.execute("res.partner", "search_count", [[]])
    message = str(raised.value)
    assert SECRET not in message and "%53ECRETQ9" not in message and "k=" not in message


def test_a_real_refusal_does_not_print_userinfo_less_percent_encoded_password():
    client = client_for(f"http://127.0.0.1:{closed_port()}/odoo", password="pa%ss w0rd")
    with pytest.raises(RequestNotSent) as raised:
        client.execute("res.partner", "search_count", [[]])
    assert "pa%ss" not in str(raised.value)


@pytest.mark.parametrize("location", [
    f"https://user:pw{SECRET}@elsewhere.example/x?token={SECRET}",
    f"http://[::1?token={SECRET}",
    f"//user:pw{SECRET}@elsewhere.example/x?token={SECRET}",
    f"/relative?token={SECRET}",
    f"http://exa mple.com/?token={SECRET}",
    f"ftp://user:pw{SECRET}@elsewhere.example/?token={SECRET}",
])
def test_a_real_redirect_is_exit_4_and_never_prints_the_location_userinfo_or_query(location, serve):
    server = serve(307, {"Location": location})
    client = client_for(f"http://127.0.0.1:{server.port}")
    with pytest.raises(RequestMayHaveRun) as raised:
        client.execute("res.partner", "search_count", [[]])
    assert SECRET not in str(raised.value)


def test_a_redirect_location_with_leading_whitespace_is_displayed_without_userinfo():
    client = client_for("https://example.com")
    response = SimpleNamespace(status_code=307, headers={"Location": f"  https://user:pw{SECRET}@elsewhere.example/x?t={SECRET}"})
    with pytest.raises(RequestMayHaveRun) as raised:
        client._read_answer(response, 1)
    assert SECRET not in str(raised.value) and "https://elsewhere.example/x" in str(raised.value)


def test_a_login_error_that_echoes_the_url_and_the_password_is_scrubbed(serve):
    server = serve(200, body=rpc_error(f"no access http://127.0.0.1:PORT/odoo?t={SECRET} with {PASSWORD}"))
    client = OdooClient(url=f"http://127.0.0.1:{server.port}/odoo?t={SECRET}", db="demo", username="u", password=PASSWORD, timeout=5)
    server.body = rpc_error(f"no access {client.url}/jsonrpc and {client.url} with {PASSWORD}")
    with pytest.raises(ValueError) as raised:
        client.connect()
    assert SECRET not in str(raised.value) and PASSWORD not in str(raised.value)


def test_a_model_error_that_echoes_the_url_is_scrubbed(serve):
    server = serve(200)
    client = client_for(f"http://127.0.0.1:{server.port}/odoo?t={SECRET}")
    server.body = rpc_error(f"bad request to {client.url}/jsonrpc ({PASSWORD})")
    with pytest.raises(ValueError) as raised:
        client.execute("res.partner", "search_count", [[]])
    assert SECRET not in str(raised.value) and PASSWORD not in str(raised.value)


def test_scrub_covers_the_spellings_of_the_configured_address():
    url = f"https://u%41:p@example.com/odoo?k=%53ECRETQ9&n=a%20b#frag{SECRET}"
    text = scrub(f"a {url} b https://example.com/odoo?k=SECRETQ9&n=a%20b c k=SECRETQ9 d n=a b", url=url, password="pw")
    assert SECRET not in text and "a%20b" not in text and "%53" not in text


def test_a_short_password_does_not_cut_ordinary_words():
    assert scrub("Index of x and 'x'", password="x") == "Index of *** and '***'"


# --- the output boundaries ------------------------------------------------------------------------------------

def run_main(monkeypatch, capsys, argv):
    from odoo_cli import cli as cli_module

    monkeypatch.setattr(sys, "argv", ["odoo-cli", *argv])
    with pytest.raises(SystemExit) as raised:
        cli_module.main()
    captured = capsys.readouterr()
    return raised.value.code, captured.out + captured.err


def test_agent_info_json_with_a_failing_sign_in_prints_no_query_no_password_no_traceback(monkeypatch, capsys):
    port = closed_port()
    code, output = run_main(monkeypatch, capsys, [
        "--json", "--url", f"http://127.0.0.1:{port}/odoo?k=%53ECRETQ9", "--db", "d", "--username", "u",
        "--password", PASSWORD, "agent-info"])
    assert code != 0, output
    assert SECRET not in output and "%53ECRETQ9" not in output and PASSWORD not in output
    assert "Traceback" not in output


def test_agent_info_shows_the_configured_url_without_query_in_json():
    from odoo_cli.commands.agent_info import agent_info

    client = client_for(f"https://example.com/odoo?token={SECRET}#{SECRET}")
    result = CliRunner().invoke(agent_info, ["--json"], obj=SimpleNamespace(client=client, config={}, json_mode=True))
    assert result.exit_code == 0 and SECRET not in result.output and "https://example.com/odoo" in result.output


@pytest.fixture
def profile_file(tmp_path, monkeypatch):
    from odoo_cli.commands import profiles as profiles_module
    from odoo_cli.models.profile import ProfileManager

    path = tmp_path / "config.yaml"
    path.write_text(
        "profiles:\n  prod:\n    url: \"https://svc:pw%s@host.example/odoo?token=%s#f%s\"\n    db: d\n    username: u\n    password: %s\n    default: true\n"
        % (SECRET, SECRET, SECRET, PASSWORD))
    monkeypatch.setattr(profiles_module, "ProfileManager", lambda *a, **k: ProfileManager(config_path=path))
    return profiles_module


@pytest.mark.parametrize("args, stdin", [
    (["list"], None), (["list", "--json"], None), (["show", "prod"], None), (["show", "prod", "--json"], None),
    (["current"], None), (["current", "--json"], None), (["delete", "prod"], "n\n"),
])
def test_profile_commands_show_a_configured_address_without_userinfo_query_fragment(profile_file, monkeypatch, args, stdin):
    monkeypatch.setenv("ODOO_PROFILE", "prod")
    result = CliRunner().invoke(profile_file.profiles, args, input=stdin, obj=None)
    assert SECRET not in result.output and "svc" not in result.output and PASSWORD not in result.output, result.output
    assert "https://host.example/odoo" in result.output, result.output


def test_profile_test_with_a_failing_connection_scrubs_the_error(profile_file, monkeypatch):
    def refuse(**kwargs):
        raise RuntimeError(f"cannot reach {kwargs['url']} with {kwargs['password']}")

    monkeypatch.setattr(client_module, "get_odoo_client", refuse)
    result = CliRunner().invoke(profile_file.profiles, ["test", "prod", "--json"], obj=None)
    assert SECRET not in result.output and PASSWORD not in result.output, result.output


# --- exec: an interrupt at every step after the sign-in ----------------------------------------------------------

@pytest.mark.parametrize("step", ["sign-in", "stdout buffer", "stderr buffer", "env check", "script"])
def test_ctrl_c_at_every_step_after_the_sign_in_is_may_have_run_exit_4(step, monkeypatch):
    from odoo_cli.commands import exec_code as module

    monkeypatch.setattr(client_module, "_request_handed_to_transport", False)
    state = {"buffers": 0}

    def sent():
        monkeypatch.setattr(client_module, "_request_handed_to_transport", True)

    class Ctx:
        json_mode = True

        @property
        def client(self):
            sent()
            if step == "sign-in":
                raise KeyboardInterrupt()
            return SimpleNamespace(uid=2)

    real_stringio = module.io.StringIO

    def stringio():
        state["buffers"] += 1
        if (step, state["buffers"]) in (("stdout buffer", 1), ("stderr buffer", 2)):
            raise KeyboardInterrupt()
        return real_stringio()

    monkeypatch.setattr(module.io, "StringIO", stringio)
    if step == "env check":
        monkeypatch.setattr(module, "_detect_env_usage", lambda code: (_ for _ in ()).throw(KeyboardInterrupt()))
    code = "raise KeyboardInterrupt()" if step == "script" else "print(1)"
    result = CliRunner().invoke(module.exec_code, ["--json", "-c", code], obj=Ctx())
    assert result.exit_code == 4, (step, result.output)
    assert json.loads(result.output)["data"]["error_type"] == "may_have_run"


def test_ctrl_c_before_any_send_in_the_sign_in_is_the_ordinary_interrupt(monkeypatch):
    from odoo_cli.commands import exec_code as module

    monkeypatch.setattr(client_module, "_request_handed_to_transport", False)

    class Ctx:
        json_mode = True

        @property
        def client(self):
            raise KeyboardInterrupt()

    result = CliRunner().invoke(module.exec_code, ["--json", "-c", "print(1)"], obj=Ctx())
    assert result.exit_code != 4


# --- minors ---------------------------------------------------------------------------------------------------------

def test_the_bad_port_message_names_the_address_without_its_query():
    with pytest.raises(RequestNotSent) as raised:
        OdooClient(url=f"https://example.com:99999/odoo?t={SECRET}", db="d", username="u", password="p", profile="prod-a")
    assert "https://example.com:99999/odoo" in str(raised.value) and SECRET not in str(raised.value)


@pytest.mark.parametrize("url", ["https://", "http://", "https:///", "  https://  "])
def test_a_bare_scheme_is_the_ordinary_invalid_url_error_not_an_index_error(url):
    with pytest.raises(RequestNotSent) as raised:
        OdooClient(url=url, db="d", username="u", password="p")
    assert "not a valid URL" in str(raised.value)
