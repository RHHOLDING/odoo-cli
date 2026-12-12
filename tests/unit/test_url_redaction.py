"""2.3.1: no URL query, userinfo or password reaches a message (R59: S1, S2, S3, M1, M2)."""
import json
from types import SimpleNamespace

import pytest
import requests
from click.testing import CliRunner

import odoo_cli.client as client_module
from odoo_cli.redact import display_url
from odoo_cli.client import OdooClient, RequestMayHaveRun, RequestNotSent

SECRET = "SECRETQ123"


def _no_send(monkeypatch):
    sent = []
    monkeypatch.setattr(requests.Session, "send", lambda self, *a, **k: sent.append(a))
    return sent


@pytest.mark.parametrize("url", [
    f"https://example.com:99999/odoo?token={SECRET}",
    f"https://example.com:abc?token={SECRET}",
    f"https://example.com:99999#{SECRET}",
])
def test_a_bad_port_is_refused_without_printing_the_url(url, monkeypatch):
    sent = _no_send(monkeypatch)
    with pytest.raises(RequestNotSent) as raised:
        client = OdooClient(url=url, db="demo", username="u", password="x", profile="prod-a")
        client.uid = 2
        client.execute("res.partner", "search_count", [[]])
    assert "prod-a" in str(raised.value) and SECRET not in str(raised.value)
    assert sent == []


def test_a_build_error_that_repeats_the_url_is_redacted(monkeypatch):
    client = OdooClient(url=f"https://example.com/odoo?token={SECRET}", db="demo", username="u", password="pw-secret1")
    client.uid = 2
    full = f"{client.url}/jsonrpc"
    monkeypatch.setattr(client.session, "get_adapter", lambda url: (_ for _ in ()).throw(requests.exceptions.InvalidURL(f"Invalid URL {full!r}")))
    with pytest.raises(RequestNotSent) as raised:
        client.execute("res.partner", "search_count", [[]])
    assert SECRET not in str(raised.value) and "example.com/odoo" in str(raised.value)


def test_a_transport_error_that_repeats_the_url_is_redacted(monkeypatch):
    client = OdooClient(url=f"https://example.com/odoo?token={SECRET}", db="demo", username="u", password="x")
    client.uid = 2

    def boom(prepared, **kwargs):
        raise requests.exceptions.ConnectionError(f"Connection aborted. {prepared.url}")

    client.session.send = boom
    with pytest.raises(RequestMayHaveRun) as raised:
        client.execute("res.partner", "search_count", [[]])
    assert SECRET not in str(raised.value)


@pytest.mark.parametrize("location", [
    f"https://user:pw{SECRET}@elsewhere.example/x?token={SECRET}#{SECRET}",
    f"/path?token={SECRET}",
    f"//user:pw{SECRET}@elsewhere.example/p",
])
def test_a_redirect_error_does_not_print_userinfo_or_query_of_the_location(location):
    client = OdooClient(url="https://example.com", db="demo", username="u", password="x")
    response = SimpleNamespace(status_code=307, headers={"Location": location})
    with pytest.raises(RequestMayHaveRun) as raised:
        client._read_answer(response, 1)
    assert SECRET not in str(raised.value)
    assert "elsewhere.example" in str(raised.value) or "/path" in str(raised.value)


def test_redact_url():
    assert display_url(f"https://u:p@h.example:99999/a?b={SECRET}#c") == "https://h.example:99999/a"
    assert display_url("https://h.example/a@b") == "https://h.example/a@b"


def test_agent_info_shows_the_configured_url_without_query_or_fragment():
    from odoo_cli.commands.agent_info import agent_info

    client = OdooClient(url=f"https://example.com/odoo?token={SECRET}#{SECRET}", db="demo", username="u", password="pw-secret1")
    result = CliRunner().invoke(agent_info, ["--json"], obj=SimpleNamespace(client=client, config={}, json_mode=True))
    assert result.exit_code == 0, result.output
    assert SECRET not in result.output and "https://example.com/odoo" in result.output


def test_a_literal_at_sign_in_the_path_is_not_userinfo(monkeypatch):
    client = OdooClient(url="https://example.com/odoo@v2", db="demo", username="u", password="x")
    assert client.url == "https://example.com/odoo@v2"
    for url in ("https://u:p@example.com/odoo@v2", "https://tok@example.com"):
        with pytest.raises(RequestNotSent):
            OdooClient(url=url, db="demo", username="u", password="x")


def test_a_login_error_that_echoes_the_password_is_redacted(monkeypatch):
    client = OdooClient(url="https://example.com", db="demo", username="u", password="hunter2pw")
    monkeypatch.setattr(client, "_transport", lambda body: None)
    monkeypatch.setattr(client, "_read_answer", lambda r, i: {"error": {"message": "bad login u/hunter2pw"}})
    with pytest.raises(ValueError) as raised:
        client.connect()
    assert "hunter2pw" not in str(raised.value) and "Authentication failed" in str(raised.value)


def test_ctrl_c_in_the_buffer_allocation_after_the_login_is_may_have_run_exit_4(monkeypatch):
    from odoo_cli.commands import exec_code as module

    class Ctx:
        json_mode = True

        @property
        def client(self):  # the login: a request is handed to the transport
            monkeypatch.setattr(client_module, "_request_handed_to_transport", True)
            return SimpleNamespace(uid=2)

    def interrupted():
        raise KeyboardInterrupt()

    monkeypatch.setattr(client_module, "_request_handed_to_transport", False)
    monkeypatch.setattr(module.io, "StringIO", interrupted)
    result = CliRunner().invoke(module.exec_code, ["--json", "-c", "print(1)"], obj=Ctx())
    assert result.exit_code == 4, result.output
    assert json.loads(result.output)["data"]["error_type"] == "may_have_run"
