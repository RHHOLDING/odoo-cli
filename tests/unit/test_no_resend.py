"""
A request is sent again only when it provably never reached the server: the connection could not be
opened. A connection that broke after the request went out may have run on the server (a write
would run twice), so it is raised at once.
"""

import http.client

import pytest
import requests
from urllib3.exceptions import ConnectTimeoutError, MaxRetryError, NewConnectionError, ProtocolError

import odoo_cli.client as client_module
from odoo_cli.client import OdooClient, RequestMayHaveRun


class FakeResponse:
    def json(self):
        return {"result": [7]}


def make_client(raises, monkeypatch):
    """A connected client whose session records every request and raises the given errors in turn."""
    client = OdooClient(url="https://example.com", db="demo", username="u", password="x", timeout=5)
    client.uid = 2
    calls = []
    errors = list(raises)

    def post(url, json=None, **kwargs):
        calls.append(json)
        if errors:
            raise errors.pop(0)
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
