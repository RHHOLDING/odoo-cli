"""
A request is sent again only when it provably never reached the server: the connection could not be
opened. A connection that broke after the request went out may have run on the server (a write
would run twice), so it is raised at once.
"""

import http.client
import json
import ssl
from types import SimpleNamespace

import pytest
import requests
from urllib3.exceptions import ConnectTimeoutError, MaxRetryError, NewConnectionError, ProtocolError

import odoo_cli.client as client_module
from odoo_cli.client import OdooClient, RequestMayHaveRun


class FakeResponse:
    status_code = 200
    is_redirect = False
    headers: dict = {}

    def json(self):
        return {"result": [7]}


class Redirect(FakeResponse):
    def __init__(self, status, location):
        self.status_code = status
        self.is_redirect = True
        self.headers = {"Location": location}


def make_client(raises, monkeypatch):
    """A connected client whose session records every request and raises the given errors in turn."""
    client = OdooClient(url="https://example.com", db="demo", username="u", password="x", timeout=5)
    client.uid = 2
    calls = []
    posted = []
    errors = list(raises)
    client.posted = posted

    def post(url, json=None, **kwargs):
        calls.append(json)
        posted.append(kwargs)
        if errors:
            error = errors.pop(0)
            if isinstance(error, FakeResponse):
                return error
            raise error
        return FakeResponse()

    client.session.post = post
    monkeypatch.setattr(client_module.time, "sleep", lambda _s: None)
    return client, calls


def refused():
    return requests.exceptions.ConnectionError(MaxRetryError(None, "/jsonrpc", NewConnectionError(None, "Connection refused")))


def remote_disconnect():
    return requests.exceptions.ConnectionError(ProtocolError("Connection aborted.", http.client.RemoteDisconnected("Remote end closed connection without response")))


def reset():
    return requests.exceptions.ConnectionError(ProtocolError("Connection aborted.", ConnectionResetError(54, "Connection reset by peer")))


def connect_timeout():
    return requests.exceptions.ConnectTimeout(MaxRetryError(None, "/jsonrpc", ConnectTimeoutError(None, "connect timed out")))


def test_a_refused_connection_is_retried(monkeypatch):
    client, calls = make_client([refused(), refused()], monkeypatch)
    assert client.search("res.partner", []) == [7]
    assert len(calls) == 3


def test_a_connect_timeout_is_retried(monkeypatch):
    client, calls = make_client([connect_timeout()], monkeypatch)
    assert client.search("res.partner", []) == [7]
    assert len(calls) == 2


def test_a_remote_disconnect_after_sending_is_not_retried_and_says_it_may_have_run(monkeypatch):
    client, calls = make_client([remote_disconnect()], monkeypatch)
    with pytest.raises(RequestMayHaveRun, match="may have run on the server.*not sent again"):
        client.search("res.partner", [])
    assert len(calls) == 1


def test_a_connection_reset_is_not_retried(monkeypatch):
    client, calls = make_client([reset()], monkeypatch)
    with pytest.raises(RequestMayHaveRun):
        client.search("res.partner", [])
    assert len(calls) == 1


def test_a_connection_error_without_a_reason_is_not_retried(monkeypatch):
    # Not provably unsent: left as it is, never sent twice.
    client, calls = make_client([requests.exceptions.ConnectionError("?")], monkeypatch)
    with pytest.raises(RequestMayHaveRun):
        client.search("res.partner", [])
    assert len(calls) == 1


def test_a_refusal_wrapped_with_a_broken_read_is_not_retried(monkeypatch):
    mixed = requests.exceptions.ConnectionError(MaxRetryError(None, "/jsonrpc", NewConnectionError(None, "refused")), remote_disconnect())
    client, calls = make_client([mixed], monkeypatch)
    with pytest.raises(RequestMayHaveRun):
        client.search("res.partner", [])
    assert len(calls) == 1


def urllib3_refused():
    """What urllib3 1.x and 2.x raise for a refused connection, and what requests makes of it: no network."""
    try:
        try:
            try:
                raise ConnectionRefusedError(61, "Connection refused")
            except ConnectionRefusedError as socket_error:
                raise NewConnectionError(None, "Failed to establish a new connection") from socket_error
        except NewConnectionError as reason:
            try:
                raise MaxRetryError(None, "/jsonrpc", reason)
            except MaxRetryError as retries:
                raise requests.exceptions.ConnectionError(retries)
    except requests.exceptions.ConnectionError as error:
        return error


def test_a_refused_connection_chained_as_urllib3_does_is_retried(monkeypatch):
    client, calls = make_client([urllib3_refused(), urllib3_refused()], monkeypatch)
    assert client.search("res.partner", []) == [7]
    assert len(calls) == 3


def test_a_307_answer_is_not_followed_and_the_post_is_sent_once(monkeypatch):
    client, calls = make_client([Redirect(307, "https://elsewhere.example/jsonrpc")], monkeypatch)
    with pytest.raises(RequestMayHaveRun, match="307.*https://elsewhere.example/jsonrpc.*not followed"):
        client.search("res.partner", [])
    assert len(calls) == 1
    assert all(kwargs.get("allow_redirects") is False for kwargs in client.posted)


def test_a_write_failing_inside_the_handler_of_an_earlier_connect_timeout_is_not_retried(monkeypatch):
    def tls_failure_after_send_inside_a_handler():
        try:
            raise connect_timeout()
        except requests.exceptions.ConnectTimeout:
            try:
                raise requests.exceptions.SSLError(MaxRetryError(None, "/jsonrpc", ssl.SSLError("bad record mac")))
            except requests.exceptions.SSLError as error:
                return error

    error = tls_failure_after_send_inside_a_handler()
    assert isinstance(error.__context__, requests.exceptions.ConnectTimeout)  # the implicit link exists
    client, calls = make_client([error], monkeypatch)
    with pytest.raises(RequestMayHaveRun):
        client.execute("res.partner", "write", [[1], {"name": "x"}])
    assert len(calls) == 1


@pytest.mark.parametrize("error", [requests.exceptions.ChunkedEncodingError("incomplete read"), requests.exceptions.ContentDecodingError("bad gzip")])
def test_a_body_that_broke_after_sending_may_have_run(error, monkeypatch):
    client, calls = make_client([error], monkeypatch)
    with pytest.raises(RequestMayHaveRun, match="may have run"):
        client.execute("res.partner", "write", [[1], {"name": "x"}])
    assert len(calls) == 1


def test_exec_json_gives_a_request_that_may_have_run_its_own_error_type_and_exit_code():
    from click.testing import CliRunner
    from odoo_cli.commands.exec_code import exec_code

    result = CliRunner().invoke(exec_code, ["--json", "-c", "from odoo_cli.client import RequestMayHaveRun\nraise RequestMayHaveRun('broke')"],
                                obj=SimpleNamespace(client=object(), json_mode=True))
    assert result.exit_code == 4, result.output
    answer = json.loads(result.output)["data"]  # output_json wraps every answer in {"success": true, "data": ...}
    assert answer["success"] is False and answer["error_type"] == "may_have_run"
    # an ordinary script failure keeps the old type and exit code
    other = CliRunner().invoke(exec_code, ["--json", "-c", "raise ValueError('x')"], obj=SimpleNamespace(client=object(), json_mode=True))
    assert other.exit_code == 1 and json.loads(other.output)["data"]["error_type"] == "execution"
