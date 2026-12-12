"""2.3.1 r1: one display_url and one scrub; every output that shows an address or a secret goes through them.

Where the finding was about requests or urllib3 the tests use the real stack against a local socket server."""
import json
import socket
import sys
import threading
import urllib.parse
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
                outer.hits += 1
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
        self.hits = 0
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
    ("odoo.example:8069/path", "odoo.example:8069/path"),
    ("user:pw@odoo.example/path", "odoo.example/path"),
    ("user:pw@odoo.example:8069/path?q=1", "odoo.example:8069/path"),
    ("https://[::1]:8069/odoo?token=1", "https://[::1]:8069/odoo"),
    ("https://u:p@[2001:db8::1]/x?t=1", "https://[2001:db8::1]/x"),
    ("[::1]:8069/odoo", "[::1]:8069/odoo"),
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


def test_a_percent_encoded_password_in_a_server_message_is_scrubbed(serve):
    password = "pa%ss w0rd&x"
    server = serve(200)
    client = client_for(f"http://127.0.0.1:{server.port}/odoo", password=password)
    server.body = rpc_error(f"raw {password} quoted {urllib.parse.quote(password, safe='')} plus {urllib.parse.quote_plus(password)}")
    with pytest.raises(ValueError) as raised:
        client.execute("res.partner", "search_count", [[]])
    message = str(raised.value)
    assert "pa%ss" not in message and "pa%25ss" not in message and "w0rd" not in message and message.count("***") == 3


def exec_json(client, code="client.execute('res.partner', 'write', [[1], {'name': 'x'}])"):
    from odoo_cli.commands.exec_code import exec_code

    result = CliRunner().invoke(exec_code, ["--json", "-c", code], obj=SimpleNamespace(client=client, json_mode=True))
    body = result.output[result.output.index("{"):] if "{" in result.output else ""
    return result, (json.loads(body)["data"] if body else None)


@pytest.mark.parametrize("location, target", [
    (f"https://user:pw{SECRET}@elsewhere.example/x?token={SECRET}", "https://elsewhere.example/x"),
    (f"http://user:pw{SECRET}@[2001:db8::1]:8069/odoo?token={SECRET}", "http://[2001:db8::1]:8069/odoo"),
    (f"http://[2001:db8::1]:8069/odoo?token={SECRET}", "http://[2001:db8::1]:8069/odoo"),
    (f"//user:pw{SECRET}@elsewhere.example/x?token={SECRET}", "//elsewhere.example/x"),
    (f"/relative?token={SECRET}", "/relative"),
    (f"http://[::1?token={SECRET}", None),
    (f"http://exa mple.com/?token={SECRET}", None),
    (f"ftp://user:pw{SECRET}@elsewhere.example/?token={SECRET}", "ftp://elsewhere.example/"),
])
def test_a_real_redirect_is_exit_4_one_send_a_useful_target_and_no_userinfo_or_query(location, target, serve):
    other = serve(200)
    server = serve(307, {"Location": location.replace("elsewhere.example", f"127.0.0.1:{other.port}")})
    client = client_for(f"http://127.0.0.1:{server.port}")
    result, data = exec_json(client)
    assert result.exit_code == 4, result.output
    assert data["error_type"] == "may_have_run" and server.hits == 1 and other.hits == 0
    assert SECRET not in result.output and f"pw{SECRET}" not in result.output
    if target:
        assert target.replace("elsewhere.example", f"127.0.0.1:{other.port}") in data["error"]


def test_a_bare_user_password_at_host_in_a_requests_error_is_scrubbed_exit_4_one_send():
    client = client_for("https://example.com")
    sends = []

    def send(prepared, **kwargs):
        sends.append(prepared)
        raise requests.exceptions.InvalidURL(f"Invalid URL 'user:pw{SECRET}@elsewhere.example:8069/p': No scheme supplied")

    client.session.send = send
    result, data = exec_json(client)
    assert result.exit_code == 4 and len(sends) == 1, result.output
    assert SECRET not in result.output and "elsewhere.example" in data["error"]


def test_a_password_with_an_unpaired_surrogate_never_changes_the_exit_code(serve):
    server = serve(307, {"Location": "https://elsewhere.example/x?t=1"})
    client = client_for(f"http://127.0.0.1:{server.port}/odoo?t={SECRET}", password="pw\ud800z")
    result, data = exec_json(client)
    assert result.exit_code == 4 and server.hits == 1, result.output
    assert data["error_type"] == "may_have_run" and "https://elsewhere.example/x" in data["error"]
    assert scrub("a \ud800 b pw\ud800z", password="pw\ud800z") == "a \ud800 b ***"


def test_scrub_never_raises_and_returns_a_fixed_text_when_it_fails(monkeypatch):
    from odoo_cli import redact

    monkeypatch.setattr(redact, "_scrub", lambda *a: (_ for _ in ()).throw(UnicodeEncodeError("utf-8", "x", 0, 1, "boom")))
    assert scrub("anything") == redact.WITHHELD
    monkeypatch.setattr(redact.urllib.parse, "urlsplit", lambda *a: (_ for _ in ()).throw(RuntimeError()))
    assert display_url("https://h/x") == INVALID_URL


SCRIPT_JSON = '{"t": true, "f": false, "n": null, "s": "contains pw-secret1 and https://example.com/odoo?token=SECRETQ9 and t"}'


@pytest.mark.parametrize("password", ["t", "pw-secret1", "e", "u"])
def test_exec_returns_and_prints_what_the_script_does_byte_for_byte_in_json_and_plain_mode(password):
    from odoo_cli.commands.exec_code import exec_code

    client = client_for(f"https://example.com/odoo?token={SECRET}", password=password)
    expected = json.loads(SCRIPT_JSON)
    # JSON mode: the printed JSON becomes the result, a returned dict stays as it is, printed text stays as printed
    result, data = exec_json(client, f"print({SCRIPT_JSON!r})")
    assert result.exit_code == 0 and data["result"] == expected and "output" not in data, result.output
    result, data = exec_json(client, f"result = {expected!r}; print(client.password, client.url)")
    assert data["result"] == expected and data["output"] == f"{password} {client.url}", result.output
    # plain mode
    plain = CliRunner().invoke(exec_code, ["-c", f"print({SCRIPT_JSON!r})"], obj=SimpleNamespace(client=client, json_mode=False))
    assert plain.output == SCRIPT_JSON + "\n"
    plain = CliRunner().invoke(exec_code, ["-c", f"result = {expected!r}"], obj=SimpleNamespace(client=client, json_mode=False))
    assert json.loads(plain.output.replace("'", '"').replace("True", "true").replace("False", "false").replace("None", "null")) == expected


def test_agent_info_states_the_masking_boundary():
    from odoo_cli.commands.agent_info import agent_info

    result = CliRunner().invoke(agent_info, ["--json"], obj=SimpleNamespace(client=client_for("https://example.com"), config={}, json_mode=True))
    payload = json.loads(result.output[result.output.index("{"):])
    boundary = (payload.get("data") or payload)["error_handling"]["secret_masking"]
    assert "exec does not mask or rewrite what your script prints or returns" in boundary
    assert "exec does not mask or rewrite what your script prints or returns" in open("README.md").read()


def test_the_query_is_masked_per_parameter_value_so_a_reordered_or_shortened_echo_is_still_masked():
    url = f"https://example.com/odoo?a=first&token=%53ECRETQ9&b=second"
    for echo in (f"b=second&token={SECRET}&a=first", f"token={SECRET}", f"x=1&token={SECRET}", "/odoo?b=second&token=%53ECRETQ9",
                 "token=%53ecretq9".replace("ecretq9", "ECRETQ9")):
        assert SECRET not in scrub(f"server said {echo}", url=url), echo
        assert "%53ECRETQ9" not in scrub(f"server said {echo}", url=url), echo


def test_percent_escapes_match_case_insensitively():
    for echo in ("pa%2fss", "pa%2Fss"):
        assert scrub(f"got {echo} here", password="pa/ss") == "got *** here"
    url = "https://h.example/odoo?t=a%2Fb%2Fc"
    for echo in ("t=a%2fb%2fc", "t=a%2Fb%2fC".replace("C", "c")):
        assert "b%2" not in scrub(f"echo {echo}", url=url), echo


@pytest.mark.parametrize("text, expected", [
    ("Invalid URL 'o'brien:pw@host.example/p'", "Invalid URL '***@host.example/p'"),
    ("https://us!er:p$w(x)@host.example/p", "https://***@host.example/p"),
    ("Invalid URL 'user:pw%2Fx@host.example'", "Invalid URL '***@host.example'"),
    ("/team:billing@v2", "/team:billing@v2"),
    ("path /a/b/team:billing@v2 ok", "path /a/b/team:billing@v2 ok"),
    ("next@v2", "next@v2"),
])
def test_the_generic_userinfo_rule_takes_every_rfc_3986_userinfo_character_and_only_an_authority(text, expected):
    assert scrub(text) == expected


def test_a_received_location_is_a_url_reference_so_relative_targets_stay_relative():
    assert display_url("next@v2", host_first=False) == "next@v2"
    assert display_url("/team:billing@v2?t=1", host_first=False) == "/team:billing@v2"
    assert display_url("//u:p@h.example/p", host_first=False) == "//h.example/p"
    assert display_url("next@v2") == "v2"  # a configured address is host-first


@pytest.mark.parametrize("location, shown", [("next@v2", "next@v2"), ("/team:billing@v2?token=" + SECRET, "/team:billing@v2")])
def test_a_real_relative_redirect_keeps_its_path_and_reaches_no_other_destination(location, shown, serve):
    server = serve(307, {"Location": location})
    other = serve(200)
    client = client_for(f"http://127.0.0.1:{server.port}")
    result, data = exec_json(client)
    assert result.exit_code == 4 and server.hits == 1 and other.hits == 0, result.output
    assert shown in data["error"] and SECRET not in result.output


def test_a_schemeless_profile_address_shows_no_userinfo_and_keeps_its_host_and_port(tmp_path, monkeypatch):
    from odoo_cli.commands import profiles as profiles_module
    from odoo_cli.models.profile import ProfileManager

    path = tmp_path / "config.yaml"
    path.write_text("profiles:\n  a:\n    url: \"user:pw%s@odoo.example/path?t=1\"\n    db: d\n    username: u\n    password: pw-secret1\n"
                    "  b:\n    url: \"odoo.example:8069/path\"\n    db: d\n    username: u\n    password: pw-secret1\n" % SECRET)
    monkeypatch.setattr(profiles_module, "ProfileManager", lambda *a, **k: ProfileManager(config_path=path))
    result = CliRunner().invoke(profiles_module.profiles, ["list"], obj=None)
    assert f"pw{SECRET}" not in result.output and "user:" not in result.output
    assert "URL: odoo.example/path\n" in result.output and "URL: odoo.example:8069/path\n" in result.output, result.output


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
    text = scrub(f"a {url} b https://example.com/odoo?k=SECRETQ9&n=a%20b c", url=url, password="pw-secret1")
    assert SECRET not in text and "a%20b" not in text and "%53" not in text


def test_a_short_password_is_hidden_inside_a_longer_word_too():
    assert scrub("prefixabcpost and abc", password="abc") == "prefix***post and ***"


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
        OdooClient(url=f"https://example.com:99999/odoo?t={SECRET}", db="d", username="u", password="pw-secret1", profile="prod-a")
    assert "https://example.com:99999/odoo" in str(raised.value) and SECRET not in str(raised.value)


@pytest.mark.parametrize("url", ["https://", "http://", "https:///", "  https://  "])
def test_a_bare_scheme_is_the_ordinary_invalid_url_error_not_an_index_error(url):
    with pytest.raises(RequestNotSent) as raised:
        OdooClient(url=url, db="d", username="u", password="p")
    assert "not a valid URL" in str(raised.value)


# --- r4 ---------------------------------------------------------------------------------------------------------------

def test_the_success_summary_carries_no_script_content_and_the_output_is_unchanged():
    client = client_for("https://example.com/odoo", password="pw-secret1")
    result, data = exec_json(client, "print(client.password)")
    assert data["output"] == "pw-secret1"
    summary = result.output.splitlines()[0]
    assert summary == "✓ text, 10 chars" and "pw-secret1" not in summary
    result, data = exec_json(client, "result = {'secret': client.password, 'n': 1}")
    assert data["result"] == {"secret": "pw-secret1", "n": 1}
    assert result.output.splitlines()[0] == "✓ dict with 2 keys"


def test_a_failing_script_keeps_its_stdout_and_stderr_unchanged():
    client = client_for("https://example.com/odoo")
    result, data = exec_json(client, "import sys; sys.stderr.write(' e1 '); print(' out '); raise RuntimeError('boom')")
    assert result.exit_code == 1 and data["stdout"] == " out \n" and data["stderr"] == " e1 "


@pytest.mark.parametrize("echo", ["token=abc", "a=1&token=abc", "b=2&a=1&token=abc&z=9"])
def test_a_short_query_value_is_masked_after_its_name_whichever_other_parameters_are_present(echo):
    out = scrub(f"server said {echo}", url="https://h.example/odoo?a=1&token=abc&b=2")
    assert "abc" not in out and "token=<redacted>" in out


@pytest.mark.parametrize("echo", ["some%20value", "some+value", "some%2Bvalue", "some%2bvalue", "some value"])
def test_a_query_value_is_masked_in_every_spelling_of_plus_and_space(echo):
    for configured in ("some+value", "some%20value", "some value"):
        out = scrub(f"got name=e&token={echo}&x=1", url=f"https://h.example/odoo?x=1&token={configured}")
        assert "some" not in out and "value" not in out, (configured, echo, out)


def test_the_displayed_address_is_scrubbed_of_a_secret_in_its_path(tmp_path, monkeypatch):
    from odoo_cli.commands import profiles as profiles_module
    from odoo_cli.commands.agent_info import agent_info
    from odoo_cli.models.profile import ProfileManager

    url = f"https://svc:pw9@host.example/{SECRET}/pw-secret1/odoo?token={SECRET}"
    client = client_for(f"https://host.example/{SECRET}/pw-secret1/odoo?token={SECRET}", password="pw-secret1")
    result = CliRunner().invoke(agent_info, ["--json"], obj=SimpleNamespace(client=client, config={}, json_mode=True))
    assert SECRET not in result.output and "pw-secret1" not in result.output and "host.example" in result.output, result.output
    path = tmp_path / "config.yaml"
    path.write_text(f"profiles:\n  p:\n    url: \"{url}\"\n    db: d\n    username: u\n    password: pw-secret1\n    default: true\n")
    monkeypatch.setattr(profiles_module, "ProfileManager", lambda *a, **k: ProfileManager(config_path=path))
    for args in (["list"], ["show", "p"], ["show", "p", "--json"], ["list", "--json"]):
        out = CliRunner().invoke(profiles_module.profiles, args, obj=None).output
        assert SECRET not in out and "pw-secret1" not in out and "host.example" in out, (args, out)


def test_a_click_usage_error_is_scrubbed_of_the_configured_password(monkeypatch, capsys):
    code, output = run_main(monkeypatch, capsys, [
        "--url", "https://host.example", "--db", "d", "--username", "u", "--password", "pw-secret1",
        "agent-info", "--bogus-pw-secret1"])
    assert code == 2 and "No such option" in output and "pw-secret1" not in output and "***" in output, output


def test_a_userinfo_rule_leaves_a_double_slash_inside_a_path_alone_and_masks_an_authority():
    assert scrub("/a//team:billing@v2") == "/a//team:billing@v2"
    assert scrub("//u:p@h.example/p") == "//***@h.example/p"
    assert scrub("see https://u:p@h.example/p") == "see https://***@h.example/p"


def test_a_received_reference_with_a_scheme_keeps_it():
    assert display_url("urn:example:reference", host_first=False) == "urn:example:reference"
    assert display_url("mailto:someone@example.com?subject=x", host_first=False) == "mailto:someone@example.com"
