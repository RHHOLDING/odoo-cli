"""
A request is sent again only when it provably never reached the server: the connection could not be
opened. A connection that broke after the request went out may have run on the server (a write
would run twice), so it is raised at once.
"""

import http.client
import io
import json
import ssl
from types import SimpleNamespace

import pytest
import requests
from urllib3.exceptions import ConnectTimeoutError, MaxRetryError, NewConnectionError, ProtocolError

import odoo_cli.client as client_module
from odoo_cli.client import OdooClient, RequestMayHaveRun


def _decode(body):
    """The request body the client sends, as the dict it was built from."""
    import json as _json
    return _json.loads(body)


class FakeResponse:
    status_code = 200
    content = b""
    is_redirect = False
    headers: dict = {}

    def json(self, **kwargs):
        return {"jsonrpc": "2.0", "id": 1, "result": [7]}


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
    errors = list(raises)

    def post(prepared, **kwargs):
        json = _decode(prepared.body)
        calls.append(json)
        if errors:
            error = errors.pop(0)
            if isinstance(error, FakeResponse):
                return error
            raise error
        return FakeResponse()

    client.session.send = post
    return client, calls


def refused():
    return requests.exceptions.ConnectionError(MaxRetryError(None, "/jsonrpc", NewConnectionError(None, "Connection refused")))


def remote_disconnect():
    return requests.exceptions.ConnectionError(ProtocolError("Connection aborted.", http.client.RemoteDisconnected("Remote end closed connection without response")))


def reset():
    return requests.exceptions.ConnectionError(ProtocolError("Connection aborted.", ConnectionResetError(54, "Connection reset by peer")))


def connect_timeout():
    return requests.exceptions.ConnectTimeout(MaxRetryError(None, "/jsonrpc", ConnectTimeoutError(None, "connect timed out")))


def test_a_refused_connection_is_sent_once_and_exits_1(monkeypatch):
    client, calls = make_client([refused(), refused()], monkeypatch)
    with pytest.raises(client_module.RequestNotSent, match="not sent"):
        client.search("res.partner", [])
    assert len(calls) == 1


def test_a_connect_timeout_is_sent_once_and_exits_1(monkeypatch):
    client, calls = make_client([connect_timeout(), connect_timeout()], monkeypatch)
    with pytest.raises(client_module.RequestNotSent, match="not sent"):
        client.search("res.partner", [])
    assert len(calls) == 1


def test_a_remote_disconnect_after_sending_is_not_retried_and_says_it_may_have_run(monkeypatch):
    client, calls = make_client([remote_disconnect()], monkeypatch)
    with pytest.raises(RequestMayHaveRun, match="may have run on the server.*sent once and not again"):
        client.execute("res.partner", "write", [[1], {"name": "x"}])
    assert len(calls) == 1


def test_a_connection_reset_is_not_retried(monkeypatch):
    client, calls = make_client([reset()], monkeypatch)
    with pytest.raises(RequestMayHaveRun):
        client.execute("res.partner", "write", [[1], {"name": "x"}])
    assert len(calls) == 1


def test_a_connection_error_without_a_reason_is_not_retried(monkeypatch):
    # Not provably unsent: left as it is, never sent twice.
    client, calls = make_client([requests.exceptions.ConnectionError("?")], monkeypatch)
    with pytest.raises(RequestMayHaveRun):
        client.execute("res.partner", "write", [[1], {"name": "x"}])
    assert len(calls) == 1


def test_a_refusal_wrapped_with_a_broken_read_is_not_retried(monkeypatch):
    mixed = requests.exceptions.ConnectionError(MaxRetryError(None, "/jsonrpc", NewConnectionError(None, "refused")), remote_disconnect())
    client, calls = make_client([mixed], monkeypatch)
    with pytest.raises(RequestMayHaveRun):
        client.execute("res.partner", "write", [[1], {"name": "x"}])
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


def test_a_refused_connection_chained_as_urllib3_does_is_sent_once_and_exits_1(monkeypatch):
    client, calls = make_client([urllib3_refused(), urllib3_refused()], monkeypatch)
    with pytest.raises(client_module.RequestNotSent):
        client.search("res.partner", [])
    assert len(calls) == 1


def test_a_307_answer_is_not_followed_and_the_post_is_sent_once(monkeypatch):
    client, calls = make_client([Redirect(307, "https://elsewhere.example/jsonrpc")], monkeypatch)
    with pytest.raises(RequestMayHaveRun, match="307.*https://elsewhere.example/jsonrpc.*not followed"):
        client.execute("res.partner", "write", [[1], {"name": "x"}])
    assert len(calls) == 1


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


class ScriptedAdapter(requests.adapters.HTTPAdapter):
    """A transport that answers from a list and records every request, so requests' own redirect logic runs."""

    def __init__(self, answers):
        super().__init__()
        self.answers = list(answers)
        self.sent = []

    def send(self, request, **kwargs):
        self.sent.append(request)
        status, headers, body = self.answers.pop(0) if self.answers else (200, {}, b'{"jsonrpc": "2.0", "id": 1, "result": 7}')
        response = requests.Response()
        response.status_code = status
        response.headers.update(headers)
        response._content = body
        response.url = request.url
        response.request = request
        response.raw = io.BytesIO(body)
        return response


def adapter_client(answers, monkeypatch, url="https://example.com"):
    client = OdooClient(url=url, db="demo", username="u", password="secret", timeout=5)
    client.session.trust_env = False  # a local proxy or netrc setting must not touch the scripted transport
    adapter = ScriptedAdapter(answers)
    client.session.mount("https://", adapter)
    client.session.mount("http://", adapter)
    return client, adapter


def test_a_307_on_login_is_not_followed_and_the_credentials_are_sent_once(monkeypatch):
    client, adapter = adapter_client([(307, {"Location": "https://elsewhere.example/jsonrpc"}, b"")], monkeypatch)
    with pytest.raises(RequestMayHaveRun, match="HTTP 307"):
        client.connect()
    assert len(adapter.sent) == 1
    assert adapter.sent[0].url.startswith("https://example.com/")


def test_a_307_with_a_malformed_location_exits_4(monkeypatch):
    from click.testing import CliRunner
    from odoo_cli.commands.exec_code import exec_code

    client, adapter = adapter_client([(307, {"Location": "http://[::1"}, b"")], monkeypatch)
    client.uid = 2
    with pytest.raises(RequestMayHaveRun):
        client.execute("res.partner", "write", [[1], {"name": "x"}])
    assert len(adapter.sent) == 1
    client, adapter = adapter_client([(307, {"Location": "http://[::1"}, b"")], monkeypatch)
    client.uid = 2
    result = CliRunner().invoke(exec_code, ["--json", "-c", "client.execute('res.partner', 'write', [[1], {'name': 'x'}])"], obj=SimpleNamespace(client=client, json_mode=True))
    assert result.exit_code == 4, result.output
    assert json.loads(result.output)["data"]["error_type"] == "may_have_run"


@pytest.mark.parametrize("body", [
    b"not json at all",
    b"<html><body>502 Bad Gateway</body></html>",
    b'{"jsonrpc": "2.0", "id": 1, "res',
    b'{"status": "queued"}',
    b"[1, 2, 3]",
], ids=["not-json", "html", "short-body", "no-result-no-error", "not-an-object"])
def test_an_answer_that_is_not_a_json_rpc_answer_may_have_run(body, monkeypatch):
    client, adapter = adapter_client([(200, {}, body)], monkeypatch)
    client.uid = 2
    with pytest.raises(RequestMayHaveRun, match="not a JSON-RPC answer"):
        client.execute("res.partner", "write", [[1], {"name": "x"}])
    assert len(adapter.sent) == 1


def test_a_json_rpc_answer_with_a_null_result_is_an_answer(monkeypatch):
    client, _ = adapter_client([(200, {}, b'{"jsonrpc": "2.0", "id": 1, "result": null}')], monkeypatch)
    client.uid = 2
    assert client.execute("res.partner", "write", [[1], {"name": "x"}]) is None


def test_a_connect_timeout_chained_from_a_protocol_error_is_not_retried(monkeypatch):
    try:
        try:
            raise ProtocolError("Connection aborted.", http.client.RemoteDisconnected("closed"))
        except ProtocolError as sent:
            raise requests.exceptions.ConnectTimeout(MaxRetryError(None, "/jsonrpc", ConnectTimeoutError(None, "connect timed out"))) from sent
    except requests.exceptions.ConnectTimeout as error:
        wrapped = error
    client, calls = make_client([wrapped], monkeypatch)
    with pytest.raises(RequestMayHaveRun):
        client.execute("res.partner", "write", [[1], {"name": "x"}])
    assert len(calls) == 1


def test_a_refusal_inside_the_handler_of_an_earlier_read_timeout_is_sent_once_and_exits_1(monkeypatch):
    try:
        try:
            raise requests.exceptions.ReadTimeout("read timed out")
        except requests.exceptions.ReadTimeout:
            raise urllib3_refused()
    except requests.exceptions.ConnectionError as error:
        refusal = error
    assert isinstance(refusal.__context__, requests.exceptions.ReadTimeout)
    client, calls = make_client([refusal, refusal], monkeypatch)
    with pytest.raises(client_module.RequestNotSent):
        client.search("res.partner", [])
    assert len(calls) == 1


def test_a_read_timeout_in_exec_json_exits_4_like_a_request_that_may_have_run():
    from click.testing import CliRunner
    from odoo_cli.commands.exec_code import exec_code

    result = CliRunner().invoke(exec_code, ["--json", "-c", "from odoo_cli.client import ServerStillRunningTimeout\nraise ServerStillRunningTimeout('no answer')"],
                                obj=SimpleNamespace(client=object(), json_mode=True))
    assert result.exit_code == 4, result.output
    assert json.loads(result.output)["data"]["error_type"] == "may_have_run"


def test_version_prints_the_running_package_version_without_a_profile(tmp_path, monkeypatch):
    """odoo-cli --version prints the running package version without a profile"""
    import odoo_cli
    from click.testing import CliRunner
    from odoo_cli.cli import cli
    monkeypatch.setenv('HOME', str(tmp_path))
    result = CliRunner().invoke(cli, ['--version'])
    assert result.exit_code == 0
    assert result.output == f'odoo-cli {odoo_cli.__version__}\n'


def test_version_reads_no_config(tmp_path, monkeypatch):
    """odoo-cli --version reads no config"""
    from click.testing import CliRunner
    import odoo_cli.cli as cli_mod
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.chdir(tmp_path)

    def boom(*a, **k):
        raise AssertionError('config read')
    monkeypatch.setattr(cli_mod, 'load_config', boom)
    result = CliRunner().invoke(cli_mod.cli, ['--version'])
    assert result.exit_code == 0
    assert result.output.startswith('odoo-cli ')
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("status,body", [
    (502, b'{"jsonrpc": "2.0", "id": 1, "result": 7}'),
    (200, b'{"jsonrpc": "2.0", "id": 2, "result": 7}'),
    (200, b'{"jsonrpc": "2.0", "id": 1, "error": null}'),
    (200, b'{"jsonrpc": "2.0", "id": 1, "result": 7, "error": {"code": 200, "message": "x"}}'),
    (200, b'{"jsonrpc": "2.0", "id": 1, "result": 7, "error": null}'),
    (200, b'{"id": 1, "result": 7}'),
    (200, b'{"jsonrpc": "2.0", "id": 1, "error": "boom"}'),
    (200, b'{"jsonrpc": "2.0", "id": 1, "error": {}}'),
    (200, b'{"jsonrpc": "2.0", "id": 1, "error": {"message": "no code"}}'),
    (200, b'{"jsonrpc": "2.0", "id": 1, "error": {"code": "200", "message": "code is a string"}}'),
    (200, b'{"jsonrpc": "2.0", "id": 1, "error": {"code": 200, "message": 5}}'),
    (200, b'{"jsonrpc": "2.0", "id": 1, "result": NaN}'),
    (200, b'{"jsonrpc": "2.0", "id": 1, "result": [1, Infinity]}'),
    (200, b'{"jsonrpc": "2.0", "id": 1, "result": -Infinity}'),
], ids=["502-with-result", "wrong-id", "error-null", "result-and-error", "result-and-null-error", "no-jsonrpc", "error-not-an-object", "error-empty-object", "error-without-code", "error-code-is-a-string", "error-message-not-a-string", "result-nan", "result-infinity-in-list", "result-minus-infinity"])
def test_an_answer_that_is_not_valid_for_this_request_may_have_run(status, body, monkeypatch):
    client, adapter = adapter_client([(status, {}, body)], monkeypatch)
    client.uid = 2
    with pytest.raises(RequestMayHaveRun, match="not a JSON-RPC answer"):
        client.execute("res.partner", "write", [[1], {"name": "x"}])
    assert len(adapter.sent) == 1


def test_an_odoo_error_answer_is_still_an_error_not_may_have_run(monkeypatch):
    body = b'{"jsonrpc": "2.0", "id": 1, "error": {"code": 200, "message": "Odoo Server Error", "data": {"message": "no"}}}'
    client, adapter = adapter_client([(200, {}, body)], monkeypatch)
    client.uid = 2
    with pytest.raises(ValueError, match="Odoo error"):
        client.execute("res.partner", "write", [[1], {"name": "x"}])


def test_a_deeply_nested_answer_may_have_run(monkeypatch):
    body = b"[" * 100000 + b"]" * 100000
    client, adapter = adapter_client([(200, {}, body)], monkeypatch)
    client.uid = 2
    with pytest.raises(RequestMayHaveRun):
        client.execute("res.partner", "write", [[1], {"name": "x"}])
    assert len(adapter.sent) == 1


def test_a_login_read_timeout_exits_4(monkeypatch):
    from click.testing import CliRunner
    from odoo_cli.commands.exec_code import exec_code

    client, _ = adapter_client([], monkeypatch)
    def timeout(*a, **k):
        raise requests.exceptions.ReadTimeout("read timed out")
    client.session.get_adapter = lambda url: SimpleNamespace(send=timeout)
    with pytest.raises(client_module.ServerStillRunningTimeout):
        client.connect()

    class Ctx:
        json_mode = True

        @property
        def client(self):
            client.connect()

    result = CliRunner().invoke(exec_code, ["--json", "-c", "print(1)"], obj=Ctx())
    assert result.exit_code == 4, result.output
    assert json.loads(result.output)["data"]["error_type"] == "may_have_run"


def test_a_nan_in_the_params_is_refused_before_sending(monkeypatch):
    from click.testing import CliRunner
    from odoo_cli.commands.exec_code import exec_code

    client, adapter = adapter_client([], monkeypatch)
    client.uid = 2
    with pytest.raises(client_module.RequestNotSent, match="not sent"):
        client.execute("res.partner", "write", [[1], {"x": float("nan")}])
    assert adapter.sent == []
    result = CliRunner().invoke(exec_code, ["--json", "-c", "client.execute('res.partner', 'write', [[1], {'x': float('nan')}])"],
                                obj=SimpleNamespace(client=client, json_mode=True))
    assert result.exit_code == 1, result.output
    data = json.loads(result.output)["data"]
    assert data["error_type"] == "execution" and "not sent" in data["error"]
    assert adapter.sent == []


def test_a_request_that_cannot_be_prepared_is_not_may_have_run(monkeypatch):
    client, adapter = adapter_client([], monkeypatch)
    client.uid = 2
    client.url = "not-a-url"
    with pytest.raises(client_module.RequestNotSent):
        client.execute("res.partner", "write", [[1], {"name": "x"}])
    assert adapter.sent == []


def test_a_write_with_a_post_send_reset_chained_under_a_connect_timeout_marker_is_sent_exactly_once_and_exits_4(monkeypatch):
    from click.testing import CliRunner
    from odoo_cli.commands.exec_code import exec_code

    def chained():
        try:
            try:
                raise ConnectionResetError(54, "Connection reset by peer")
            except ConnectionResetError as reset_error:
                raise ProtocolError("Connection aborted.", reset_error)
        except ProtocolError as sent:
            return requests.exceptions.ConnectTimeout(MaxRetryError(None, "/jsonrpc", ConnectTimeoutError(None, "connect timed out")), sent)

    client, calls = make_client([chained(), chained(), chained()], monkeypatch)
    with pytest.raises(RequestMayHaveRun):
        client.execute("res.partner", "write", [[1], {"name": "x"}])
    assert len(calls) == 1
    client, calls = make_client([chained(), chained(), chained()], monkeypatch)
    result = CliRunner().invoke(exec_code, ["--json", "-c", "client.execute('res.partner', 'write', [[1], {'name': 'x'}])"],
                                obj=SimpleNamespace(client=client, json_mode=True))
    assert result.exit_code == 4, result.output
    assert json.loads(result.output)["data"]["error_type"] == "may_have_run"
    assert len(calls) == 1


@pytest.mark.parametrize("make_error", [refused, connect_timeout, urllib3_refused], ids=["refused", "connect-timeout", "urllib3-chain"])
def test_a_write_with_a_proven_connect_refusal_exits_1_without_a_resend(make_error, monkeypatch):
    from click.testing import CliRunner
    from odoo_cli.commands.exec_code import exec_code

    client, calls = make_client([make_error(), make_error(), make_error()], monkeypatch)
    with pytest.raises(client_module.RequestNotSent, match="not sent"):
        client.execute("res.partner", "write", [[1], {"name": "x"}])
    assert len(calls) == 1
    client, calls = make_client([make_error()], monkeypatch)
    result = CliRunner().invoke(exec_code, ["--json", "-c", "client.execute('res.partner', 'write', [[1], {'name': 'x'}])"],
                                obj=SimpleNamespace(client=client, json_mode=True))
    assert result.exit_code == 1, result.output
    assert json.loads(result.output)["data"]["error_type"] == "execution"
    assert len(calls) == 1


@pytest.mark.parametrize("make_error", [remote_disconnect, reset, lambda: requests.exceptions.ConnectionError("?")],
                         ids=["remote-disconnect", "reset", "no-reason"])
def test_a_read_that_hits_a_connection_error_after_the_send_exits_4_and_is_sent_once(make_error, monkeypatch):
    from click.testing import CliRunner
    from odoo_cli.commands.exec_code import exec_code

    client, calls = make_client([make_error(), make_error(), make_error()], monkeypatch)
    with pytest.raises(RequestMayHaveRun, match="sent once and not again"):
        client.search("res.partner", [])
    assert len(calls) == 1
    client, calls = make_client([make_error(), make_error()], monkeypatch)
    result = CliRunner().invoke(exec_code, ["--json", "-c", "client.search('res.partner', [])"],
                                obj=SimpleNamespace(client=client, json_mode=True))
    assert result.exit_code == 4, result.output
    assert json.loads(result.output)["data"]["error_type"] == "may_have_run"
    assert len(calls) == 1


def test_a_read_timeout_is_not_retried_even_for_a_read(monkeypatch):
    client, calls = make_client([requests.exceptions.ReadTimeout("read timed out")], monkeypatch)
    with pytest.raises(client_module.ServerStillRunningTimeout):
        client.search("res.partner", [])
    assert len(calls) == 1


def test_login_is_sent_once_after_an_ambiguous_failure(monkeypatch):
    client, adapter = adapter_client([], monkeypatch)

    def send(request, **kwargs):
        adapter.sent.append(request)
        raise reset()

    adapter.send = send
    with pytest.raises(RequestMayHaveRun, match="sent once and not again"):
        client.connect()
    assert len(adapter.sent) == 1
    assert not client.uid


def test_a_walker_node_reached_below_and_beside_a_never_sent_marker_is_judged_per_path():
    shared = ConnectionResetError(54, "reset")
    marker = NewConnectionError(None, "refused")
    marker.__cause__ = shared  # below the never-sent marker: the same refusal, ignored
    error = requests.exceptions.ConnectionError(shared, MaxRetryError(None, "/jsonrpc", marker))  # and beside it: sent
    assert client_module._never_sent(error) is False
    assert any(node is shared and not beneath for node, beneath in client_module._explicit_chain(error))


class BrokenBody(requests.Response):
    """A response whose body breaks while it is read: the response exists, so nothing is sent again."""
    @property
    def content(self):
        raise requests.exceptions.ChunkedEncodingError("incomplete")


def test_login_is_not_retried_after_a_truncated_answer_and_does_not_claim_a_resend(monkeypatch):
    client, adapter = adapter_client([], monkeypatch)

    def send(request, **kwargs):
        adapter.sent.append(request)
        response = BrokenBody()
        response.status_code = 200
        return response

    adapter.send = send
    with pytest.raises(RequestMayHaveRun, match="sent once and not again"):
        client.connect()
    assert len(adapter.sent) == 1


@pytest.mark.parametrize("status,body", [
    (502, b'{"jsonrpc": "2.0", "id": 99, "result": 7}'),
    (200, b'{"jsonrpc": "2.0", "id": 2, "result": 7}'),
    (200, b'{"jsonrpc": "2.0", "id": true, "result": 7}'),
    (200, b'{"id": 1, "result": 7}'),
], ids=["502-wrong-id", "wrong-id", "true-is-not-1", "no-jsonrpc"])
def test_a_login_answer_must_be_a_valid_json_rpc_answer(status, body, monkeypatch):
    client, adapter = adapter_client([(status, {}, body)], monkeypatch)
    with pytest.raises(RequestMayHaveRun, match="not a JSON-RPC answer"):
        client.connect()
    assert not client.uid
    assert len(adapter.sent) == 1


def test_an_id_of_true_is_not_the_request_id_1(monkeypatch):
    client, adapter = adapter_client([(200, {}, b'{"jsonrpc": "2.0", "id": true, "result": 7}')], monkeypatch)
    client.uid = 2
    with pytest.raises(RequestMayHaveRun, match="not a JSON-RPC answer"):
        client.execute("res.partner", "write", [[1], {"name": "x"}])


def test_an_unsupported_scheme_is_refused_before_sending(monkeypatch):
    from click.testing import CliRunner
    from odoo_cli.commands.exec_code import exec_code

    client, adapter = adapter_client([], monkeypatch)
    client.uid = 2
    client.url = "ftp://example.com"
    with pytest.raises(client_module.RequestNotSent, match="not sent"):
        client.execute("res.partner", "write", [[1], {"name": "x"}])
    result = CliRunner().invoke(exec_code, ["--json", "-c", "client.execute('res.partner', 'write', [[1], {'name': 'x'}])"],
                                obj=SimpleNamespace(client=client, json_mode=True))
    assert result.exit_code == 1, result.output
    assert "not sent" in json.loads(result.output)["data"]["error"]
    assert adapter.sent == []


def test_a_read_whose_answer_body_breaks_is_not_retried(monkeypatch):
    client, adapter = adapter_client([], monkeypatch)
    client.uid = 2

    def send(request, **kwargs):
        adapter.sent.append(request)
        response = BrokenBody()
        response.status_code = 200
        return response

    adapter.send = send
    with pytest.raises(RequestMayHaveRun, match="sent once and not again"):
        client.search("res.partner", [])
    assert len(adapter.sent) == 1


@pytest.mark.parametrize("location", ["http://[::1", "https://elsewhere.example/jsonrpc"], ids=["malformed", "well-formed"])
def test_a_307_on_a_read_or_a_login_is_sent_once_whatever_its_location(location, monkeypatch):
    client, adapter = adapter_client([(307, {"Location": location}, b"")] * 3, monkeypatch)
    client.uid = 2
    with pytest.raises(RequestMayHaveRun):
        client.search("res.partner", [])
    assert len(adapter.sent) == 1
    client, adapter = adapter_client([(307, {"Location": location}, b"")] * 3, monkeypatch)
    with pytest.raises(RequestMayHaveRun):
        client.connect()
    assert len(adapter.sent) == 1


def test_a_list_valued_params_on_a_read_timeout_is_a_timeout_not_an_attribute_error(monkeypatch):
    client, calls = make_client([requests.exceptions.ReadTimeout("read timed out")], monkeypatch)
    with pytest.raises(client_module.ServerStillRunningTimeout):
        client._jsonrpc_call({"jsonrpc": "2.0", "method": "call", "id": 1, "params": ["common", "login"]})
    assert len(calls) == 1


def test_a_top_level_list_is_refused_before_sending(monkeypatch):
    client, adapter = adapter_client([], monkeypatch)
    client.uid = 2
    with pytest.raises(client_module.RequestNotSent, match="not sent"):
        client._jsonrpc_call([1, 2, 3])
    assert adapter.sent == []


def test_a_connect_timeout_diagnostic_says_the_request_was_not_sent_and_never_claims_a_send_count(monkeypatch):
    client, calls = make_client([connect_timeout(), connect_timeout(), connect_timeout()], monkeypatch)
    with pytest.raises(client_module.RequestNotSent) as raised:
        client.search("res.partner", [])
    assert "not sent" in str(raised.value) and "times" not in str(raised.value)
    assert len(calls) == 1




def test_a_cookie_set_by_answer_1_is_sent_on_call_2(monkeypatch):
    client, adapter = adapter_client([], monkeypatch)
    client.uid = 2
    send = adapter.send

    def with_cookie(request, **kwargs):
        response = send(request, **kwargs)
        message = http.client.HTTPMessage()
        message["Set-Cookie"] = "gw=abc; Path=/"
        response.raw._original_response = SimpleNamespace(msg=message)
        return response

    adapter.send = with_cookie
    assert client.search("res.partner", []) == 7
    adapter.send = send
    assert client.search("res.partner", []) == 7
    assert "Cookie" not in adapter.sent[0].headers
    assert adapter.sent[1].headers.get("Cookie") == "gw=abc"


def test_the_session_has_no_hook_no_auth_and_does_not_read_the_environment():
    client = OdooClient(url="https://example.com", db="demo", username="u", password="x", timeout=5)
    assert client.session.hooks["response"] == []
    assert client.session.auth is None
    assert client.session.trust_env is False


@pytest.mark.parametrize("how", ["digest-auth", "response-hook"])
def test_a_digest_style_resend_hook_in_the_session_is_refused_before_sending(how, monkeypatch):
    from click.testing import CliRunner
    from requests.auth import HTTPDigestAuth
    from odoo_cli.commands.exec_code import exec_code

    challenge = (401, {"WWW-Authenticate": 'Digest realm="odoo", nonce="n1", qop="auth"'}, b"")
    client, adapter = adapter_client([challenge, challenge, (200, {}, b'{"jsonrpc": "2.0", "id": 1, "result": 7}')], monkeypatch)
    client.uid = 2
    if how == "digest-auth":
        client.session.auth = HTTPDigestAuth("u", "p")
    else:
        client.session.hooks["response"].append(HTTPDigestAuth("u", "p").handle_401)
    with pytest.raises(client_module.RequestNotSent, match="resend|again"):
        client.execute("res.partner", "write", [[1], {"name": "x"}])
    assert adapter.sent == []
    result = CliRunner().invoke(exec_code, ["--json", "-c", "client.execute('res.partner', 'write', [[1], {'name': 'x'}])"],
                                obj=SimpleNamespace(client=client, json_mode=True))
    assert result.exit_code == 1, result.output
    assert adapter.sent == []


@pytest.mark.parametrize("nest", ["args", "cause"])
def test_a_connect_timeout_wrapping_an_exception_with_a_response_is_may_have_run(nest, monkeypatch):
    answered = requests.exceptions.HTTPError("401", response=requests.Response())
    marker = MaxRetryError(None, "/jsonrpc", ConnectTimeoutError(None, "connect timed out"))
    if nest == "args":
        error = requests.exceptions.ConnectTimeout(marker, answered)
    else:
        error = requests.exceptions.ConnectTimeout(marker)
        error.__cause__ = answered
    assert client_module._never_sent(error) is False
    client, calls = make_client([error], monkeypatch)
    with pytest.raises(RequestMayHaveRun):
        client.execute("res.partner", "write", [[1], {"name": "x"}])
    assert len(calls) == 1


@pytest.mark.parametrize("timeout", [-1, 0, float("nan"), (3, -1), "5", (1, 2, 3), (5,), (), float("inf"), (3, float("inf")), (float("inf"), 3), 1e12, (3, 1e30)], ids=["negative", "zero", "nan", "pair-negative", "string", "triple", "one-element-tuple", "empty-tuple", "inf", "pair-read-inf", "pair-connect-inf", "too-large", "pair-too-large"])
def test_an_invalid_timeout_is_refused_before_sending(timeout, monkeypatch):
    from click.testing import CliRunner
    from odoo_cli.commands.exec_code import exec_code

    client, adapter = adapter_client([], monkeypatch)
    client.uid = 2
    client.timeout = timeout
    with pytest.raises(client_module.RequestNotSent, match="not sent.*timeout"):
        client.execute("res.partner", "write", [[1], {"name": "x"}])
    result = CliRunner().invoke(exec_code, ["--json", "-c", "client.execute('res.partner', 'write', [[1], {'name': 'x'}])"],
                                obj=SimpleNamespace(client=client, json_mode=True))
    assert result.exit_code == 1, result.output
    assert adapter.sent == []


@pytest.mark.parametrize("timeout", [5, 0.5, None, (3, 5), (3, None)])
def test_a_valid_timeout_is_accepted(timeout):
    assert client_module._valid_timeout(timeout) is True


def test_an_earlier_unrelated_response_in_the_implicit_context_does_not_make_a_fresh_refusal_may_have_run(monkeypatch):
    from click.testing import CliRunner
    from odoo_cli.commands.exec_code import exec_code

    def refusal_while_handling_an_earlier_answer():
        try:
            raise requests.exceptions.HTTPError("401", response=requests.Response())
        except requests.exceptions.HTTPError:
            return urllib3_refused()  # raised later, in the handler: __context__ is the earlier answer

    error = refusal_while_handling_an_earlier_answer()
    try:
        try:
            raise requests.exceptions.HTTPError("401", response=requests.Response())
        except requests.exceptions.HTTPError:
            raise error
    except requests.exceptions.ConnectionError as caught:
        error = caught
    assert isinstance(error.__context__, requests.exceptions.HTTPError)
    assert error.__context__.response is not None
    assert client_module._never_sent(error) is True
    client, calls = make_client([error], monkeypatch)
    result = CliRunner().invoke(exec_code, ["--json", "-c", "client.execute('res.partner', 'write', [[1], {'name': 'x'}])"],
                                obj=SimpleNamespace(client=client, json_mode=True))
    assert result.exit_code == 1, result.output
    assert json.loads(result.output)["data"]["error_type"] == "execution"
    assert len(calls) == 1


def test_the_socket_layer_takes_what_the_validator_takes_and_refuses_what_it_refuses():
    import socket
    import threading

    assert client_module._valid_timeout(threading.TIMEOUT_MAX) is True
    assert client_module._valid_timeout(1e12) is False
    with socket.socket() as sock:
        sock.settimeout(threading.TIMEOUT_MAX)
        with pytest.raises((OverflowError, ValueError)):
            sock.settimeout(1e30)


@pytest.mark.parametrize("url", ["https://api_user:s3cretpw@example.com", "https://tok@example.com/", "api_user:s3cretpw@example.com"])
def test_a_url_with_userinfo_is_refused_before_any_send_and_the_message_never_prints_it(url, monkeypatch):
    sent = []
    monkeypatch.setattr(requests.Session, "send", lambda self, *a, **k: sent.append(a))
    with pytest.raises(client_module.RequestNotSent) as raised:
        OdooClient(url=url, db="demo", username="u", password="x", profile="prod-a")
    message = str(raised.value)
    assert "prod-a" in message and "s3cretpw" not in message and "api_user" not in message and "tok@" not in message
    assert sent == []


def test_exec_refuses_a_profile_url_with_userinfo_exit_1_zero_sends(monkeypatch):
    from click.testing import CliRunner
    from odoo_cli.commands.exec_code import exec_code
    from odoo_cli.models.context import CliContext
    from rich.console import Console

    sent = []
    monkeypatch.setattr(requests.Session, "send", lambda self, *a, **k: sent.append(a))
    ctx = CliContext(config={"url": "https://api_user:s3cretpw@example.com", "db": "d", "username": "u", "password": "pw-secret1",
                             "_profile": "prod-a"}, json_mode=True, console=Console())
    result = CliRunner().invoke(exec_code, ["--json", "-c", "print(1)"], obj=ctx)
    assert result.exit_code == 1, result.output
    assert json.loads(result.output)["data"]["error_type"] == "connection"
    assert "prod-a" in result.output and "s3cretpw" not in result.output and "api_user" not in result.output
    assert sent == []


@pytest.mark.parametrize("timeout", [10**400, -(10**400), (3, 10**400)])
def test_a_huge_int_timeout_is_request_not_sent_not_an_overflow_error(timeout, monkeypatch):
    client, calls = make_client([], monkeypatch)
    client.timeout = timeout
    with pytest.raises(client_module.RequestNotSent):
        client.execute("res.partner", "search_count", [[]])
    assert calls == []


def test_connect_keeps_request_not_sent_and_exec_json_shows_its_error_type_and_exit_1(monkeypatch):
    from click.testing import CliRunner
    from odoo_cli.commands.exec_code import exec_code

    client, calls = make_client([refused()], monkeypatch)
    client.uid = None
    with pytest.raises(client_module.RequestNotSent, match="not sent"):
        client.connect()
    assert len(calls) == 1
    client, calls = make_client([refused()], monkeypatch)
    client.uid = None

    class Ctx:
        json_mode = True

        @property
        def client(self):
            client.connect()

    result = CliRunner().invoke(exec_code, ["--json", "-c", "print(1)"], obj=Ctx())
    assert result.exit_code == 1, result.output
    assert json.loads(result.output)["data"]["error_type"] == "connection"
    assert "not sent" in json.loads(result.output)["data"]["error"]


def test_agent_info_lists_exit_code_4_and_the_partial_script_warning():
    from click.testing import CliRunner
    from odoo_cli.commands.agent_info import agent_info

    result = CliRunner().invoke(agent_info, ["--json"], obj=SimpleNamespace(client=SimpleNamespace(uid=None), config={}, json_mode=True))
    codes = json.loads(result.output)["error_handling"]["exit_codes"]
    assert "may_have_run" in codes["4"] and "NOT sent again" in codes["4"]
    assert "writes the script made before it stand" in codes["1"]
    assert "answered Odoo error" in codes["1"] and "rejected login" in codes["1"]
    assert "answered" not in codes["2"] and "Unknown profile" in codes["2"]


def test_ctrl_c_while_a_request_is_in_flight_is_reported_as_may_have_run_exit_4(monkeypatch):
    from click.testing import CliRunner
    from odoo_cli.commands.exec_code import exec_code

    client, calls = make_client([KeyboardInterrupt()], monkeypatch)
    with pytest.raises(KeyboardInterrupt):
        client.execute("res.partner", "write", [[1], {"name": "x"}])
    assert client_module.request_was_sent() is True
    client, calls = make_client([KeyboardInterrupt()], monkeypatch)
    result = CliRunner().invoke(exec_code, ["--json", "-c", "client.execute('res.partner', 'write', [[1], {'name': 'x'}])"],
                                obj=SimpleNamespace(client=client, json_mode=True))
    assert result.exit_code == 4, result.output
    assert json.loads(result.output)["data"]["error_type"] == "may_have_run"
    assert len(calls) == 1


def test_ctrl_c_with_no_request_in_flight_is_the_ordinary_interrupt(monkeypatch):
    from click.testing import CliRunner
    from odoo_cli.commands.exec_code import exec_code

    client, calls = make_client([], monkeypatch)
    result = CliRunner().invoke(exec_code, ["--json", "-c", "raise KeyboardInterrupt()"],
                                obj=SimpleNamespace(client=client, json_mode=True))
    assert result.exit_code != 4
    assert calls == []


def test_a_body_that_ends_before_its_declared_length_is_not_an_answer(monkeypatch):
    client, adapter = adapter_client([], monkeypatch)
    client.uid = 2
    send = adapter.send

    class ShortRaw(io.BytesIO):
        length_remaining = 40  # urllib3 1.26 leaves this above 0 when the connection closed early and nothing enforced it

    def short(request, **kwargs):
        response = send(request, **kwargs)
        response.raw = ShortRaw(response._content)
        return response

    adapter.send = short
    with pytest.raises(RequestMayHaveRun, match="ended 40 bytes before"):
        client.execute("res.partner", "write", [[1], {"name": "x"}])
    assert len(adapter.sent) == 1


@pytest.fixture(autouse=True)
def _no_send_yet(monkeypatch):
    """Each test starts as a fresh process: nothing was sent yet."""
    monkeypatch.setattr(client_module, "_request_handed_to_transport", False)


class LoginCtx:
    """A context whose client login is interrupted by Ctrl-C while the POST is on its way."""
    json_mode = True

    def __init__(self, client):
        self._client = client

    @property
    def client(self):
        self._client.connect()
        return self._client


def test_ctrl_c_during_the_login_post_is_may_have_run_exit_4(monkeypatch):
    from click.testing import CliRunner
    from odoo_cli.commands.exec_code import exec_code

    client, calls = make_client([KeyboardInterrupt()], monkeypatch)
    client.uid = None
    result = CliRunner().invoke(exec_code, ["--json", "-c", "print(1)"], obj=LoginCtx(client))
    assert result.exit_code == 4, result.output
    assert json.loads(result.output)["data"]["error_type"] == "may_have_run"
    assert len(calls) == 1


def test_ctrl_c_while_a_write_answer_is_decoded_is_may_have_run_exit_4(monkeypatch):
    from click.testing import CliRunner
    from odoo_cli.commands.exec_code import exec_code

    class Interrupting(FakeResponse):
        def json(self, **kwargs):
            raise KeyboardInterrupt()

    client, calls = make_client([Interrupting()], monkeypatch)
    result = CliRunner().invoke(exec_code, ["--json", "-c", "client.execute('res.partner', 'write', [[1], {'name': 'x'}])"],
                                obj=SimpleNamespace(client=client, json_mode=True))
    assert result.exit_code == 4, result.output
    assert json.loads(result.output)["data"]["error_type"] == "may_have_run"
    assert len(calls) == 1


def test_a_caught_ctrl_c_then_a_later_one_in_the_script_is_still_may_have_run(monkeypatch):
    from click.testing import CliRunner
    from odoo_cli.commands.exec_code import exec_code

    client, calls = make_client([KeyboardInterrupt()], monkeypatch)
    code = ("try:\n    client.execute('res.partner', 'write', [[1], {'name': 'x'}])\nexcept KeyboardInterrupt:\n    pass\n"
            "raise KeyboardInterrupt()")
    result = CliRunner().invoke(exec_code, ["--json", "-c", code], obj=SimpleNamespace(client=client, json_mode=True))
    assert result.exit_code == 4, result.output
    assert len(calls) == 1


def test_ctrl_c_before_any_send_is_the_ordinary_interrupt(monkeypatch):
    from click.testing import CliRunner
    from odoo_cli.commands.exec_code import exec_code

    client, calls = make_client([], monkeypatch)
    result = CliRunner().invoke(exec_code, ["--json", "-c", "raise KeyboardInterrupt()"],
                                obj=SimpleNamespace(client=client, json_mode=True))
    # click may turn the interrupt into Abort (exit 1) or let it through; either way it is not exit 4
    assert result.exit_code != 4 and "may_have_run" not in result.output, result.output
    assert calls == []


@pytest.mark.parametrize("url", ["HTTPS://api_user:s3cretpw@example.com", "Http://api_user:s3cretpw@example.com", "hTtPs://tok@example.com/"])
def test_a_url_with_userinfo_is_refused_whatever_the_case_of_its_scheme(url, monkeypatch):
    sent = []
    monkeypatch.setattr(requests.Session, "send", lambda self, *a, **k: sent.append(a))
    with pytest.raises(client_module.RequestNotSent) as raised:
        OdooClient(url=url, db="demo", username="u", password="x", profile="prod-a")
    assert "s3cretpw" not in str(raised.value) and "api_user" not in str(raised.value) and "tok" not in str(raised.value)
    assert sent == []


@pytest.mark.parametrize("url", ["https://api_user:s3cretpw@[::1", "https://api_user:s3cretpw@exa mple.com:badport", "https://api_user:s3cretpw@℀.example", "https://api_user:s3cretpw@host\\@evil.example", "https://[::1:s3cretpw"])
@pytest.mark.parametrize("flags", [["--json"], []])
def test_a_malformed_url_with_a_password_leaves_no_part_of_it_in_any_output(url, flags, monkeypatch):
    from click.testing import CliRunner
    from odoo_cli.commands.exec_code import exec_code
    from odoo_cli.models.context import CliContext
    from rich.console import Console

    sent = []
    monkeypatch.setattr(requests.Session, "send", lambda self, *a, **k: sent.append(a))
    ctx = CliContext(config={"url": url, "db": "d", "username": "u", "password": "pw-secret1", "_profile": "prod-a"},
                     json_mode=bool(flags), console=Console())
    result = CliRunner().invoke(exec_code, [*flags, "-c", "print(1)"], obj=ctx)
    everything = result.output + result.stderr + repr(result.exception)
    assert result.exit_code == 1, everything
    assert "s3cretpw" not in everything and "api_user" not in everything
    assert sent == []


def test_ctrl_c_after_the_login_while_the_script_is_validated_is_may_have_run_exit_4(monkeypatch):
    from click.testing import CliRunner
    from odoo_cli.commands import exec_code as exec_module

    client, calls = make_client([], monkeypatch)
    monkeypatch.setattr(client_module, "_request_handed_to_transport", True)  # the login was sent

    def interrupted(code):
        raise KeyboardInterrupt()

    monkeypatch.setattr(exec_module, "_detect_env_usage", interrupted)
    result = CliRunner().invoke(exec_module.exec_code, ["--json", "-c", "print(1)"], obj=SimpleNamespace(client=client, json_mode=True))
    assert result.exit_code == 4, result.output
    assert json.loads(result.output)["data"]["error_type"] == "may_have_run"


def test_ctrl_c_while_the_script_is_validated_before_any_send_is_the_ordinary_interrupt(monkeypatch):
    from click.testing import CliRunner
    from odoo_cli.commands import exec_code as exec_module

    client, calls = make_client([], monkeypatch)
    monkeypatch.setattr(exec_module, "_detect_env_usage", lambda code: (_ for _ in ()).throw(KeyboardInterrupt()))
    result = CliRunner().invoke(exec_module.exec_code, ["--json", "-c", "print(1)"], obj=SimpleNamespace(client=client, json_mode=True))
    assert result.exit_code != 4 and "may_have_run" not in result.output, result.output


def test_agent_info_exit_3_does_not_claim_answered_odoo_errors():
    from click.testing import CliRunner
    from odoo_cli.commands.agent_info import agent_info

    result = CliRunner().invoke(agent_info, ["--json"], obj=SimpleNamespace(client=SimpleNamespace(uid=None), config={}, json_mode=True))
    assert "Odoo error" not in json.loads(result.output)["error_handling"]["exit_codes"]["3"]
