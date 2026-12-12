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

    def json(self):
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
    posted = []
    errors = list(raises)
    client.posted = posted

    def post(prepared, **kwargs):
        json = _decode(prepared.body)
        calls.append(json)
        posted.append(kwargs)
        if errors:
            error = errors.pop(0)
            if isinstance(error, FakeResponse):
                return error
            raise error
        return FakeResponse()

    client.session.get_adapter = lambda url: SimpleNamespace(send=post)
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


def test_a_refused_connection_chained_as_urllib3_does_is_retried(monkeypatch):
    client, calls = make_client([urllib3_refused(), urllib3_refused()], monkeypatch)
    assert client.search("res.partner", []) == [7]
    assert len(calls) == 3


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


def adapter_client(answers, monkeypatch):
    client = OdooClient(url="https://example.com", db="demo", username="u", password="secret", timeout=5)
    client.session.trust_env = False  # a local proxy or netrc setting must not touch the scripted transport
    adapter = ScriptedAdapter(answers)
    client.session.mount("https://", adapter)
    client.session.mount("http://", adapter)
    monkeypatch.setattr(client_module.time, "sleep", lambda _s: None)
    return client, adapter


def test_a_307_on_login_is_not_followed_and_the_credentials_are_sent_once(monkeypatch):
    client, adapter = adapter_client([(307, {"Location": "https://elsewhere.example/jsonrpc"}, b"")], monkeypatch)
    with pytest.raises(ConnectionError, match="307"):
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


def test_a_refusal_inside_the_handler_of_an_earlier_read_timeout_is_retried(monkeypatch):
    try:
        try:
            raise requests.exceptions.ReadTimeout("read timed out")
        except requests.exceptions.ReadTimeout:
            raise urllib3_refused()
    except requests.exceptions.ConnectionError as error:
        refusal = error
    assert isinstance(refusal.__context__, requests.exceptions.ReadTimeout)
    client, calls = make_client([refusal], monkeypatch)
    assert client.search("res.partner", []) == [7]
    assert len(calls) == 2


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
    (200, b'{"jsonrpc": "2.0", "id": 1, "result": 7, "error": {"message": "x"}}'),
    (200, b'{"jsonrpc": "2.0", "id": 1, "result": 7, "error": null}'),
    (200, b'{"id": 1, "result": 7}'),
    (200, b'{"jsonrpc": "2.0", "id": 1, "error": "boom"}'),
], ids=["502-with-result", "wrong-id", "error-null", "result-and-error", "result-and-null-error", "no-jsonrpc", "error-not-an-object"])
def test_an_answer_that_is_not_valid_for_this_request_may_have_run(status, body, monkeypatch):
    client, adapter = adapter_client([(status, {}, body)], monkeypatch)
    client.uid = 2
    with pytest.raises(RequestMayHaveRun, match="not a JSON-RPC answer"):
        client.execute("res.partner", "write", [[1], {"name": "x"}])
    assert len(adapter.sent) == 1


def test_an_odoo_error_answer_is_still_an_error_not_may_have_run(monkeypatch):
    body = b'{"jsonrpc": "2.0", "id": 1, "error": {"message": "Odoo Server Error", "data": {"message": "no"}}}'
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
def test_a_read_with_an_ambiguous_failure_is_retried_and_succeeds(make_error, monkeypatch):
    client, calls = make_client([make_error(), make_error()], monkeypatch)
    assert client.search("res.partner", []) == [7]
    assert len(calls) == 3


def test_a_read_that_keeps_failing_is_sent_three_times_and_then_fails(monkeypatch):
    client, calls = make_client([reset(), reset(), reset()], monkeypatch)
    with pytest.raises(requests.exceptions.ConnectionError):
        client.search("res.partner", [])
    assert len(calls) == 3


def test_a_read_timeout_is_not_retried_even_for_a_read(monkeypatch):
    client, calls = make_client([requests.exceptions.ReadTimeout("read timed out")], monkeypatch)
    with pytest.raises(client_module.ServerStillRunningTimeout):
        client.search("res.partner", [])
    assert len(calls) == 1


def test_login_is_retried_after_an_ambiguous_failure(monkeypatch):
    client, adapter = adapter_client([], monkeypatch)
    answers = [reset(), reset(), None]
    original = adapter.send

    def send(request, **kwargs):
        error = answers.pop(0)
        if error is not None:
            adapter.sent.append(request)
            raise error
        return original(request, **kwargs)

    adapter.send = send
    monkeypatch.setattr(client_module.time, "sleep", lambda _s: None)
    client.connect()
    assert client.uid == 7
    assert len(adapter.sent) == 3


@pytest.mark.parametrize("params,expected", [
    ({"service": "common", "method": "login", "args": ["d", "u", "p"]}, True),
    ({"service": "common", "method": "version", "args": []}, True),
    ({"service": "common", "method": "authenticate", "args": ["d", "u", "p", {}]}, True),
    ({"service": "object", "method": "execute_kw", "args": ["d", 2, "p", "res.partner", "search_read", [], {}]}, True),
    ({"service": "object", "method": "execute", "args": ["d", 2, "p", "res.partner", "read", [1]]}, True),
    ({"service": "object", "method": "execute_kw", "args": ["d", 2, "p", "res.partner", "write", [[1], {}], {}]}, False),
    ({"service": "object", "method": "execute_kw", "args": ["d", 2, "p", "res.partner", "web_search_read", [], {}]}, False),
    ({"service": "object", "method": "execute_kw", "args": ["d", 2, "p", "res.partner", "a_new_method", [], {}]}, False),
    ({"service": "object", "method": "execute_kw", "args": ["d", 2]}, False),
    ({"service": "object", "method": "execute_kw", "args": "nope"}, False),
    ({"service": "db", "method": "list", "args": []}, False),
    ({"service": "common", "method": "something_new", "args": []}, False),
    ({}, False),
], ids=lambda v: v if isinstance(v, bool) else None)
def test_a_method_not_on_the_read_list_is_treated_as_a_write(params, expected):
    assert client_module.is_read_call({"params": params}) is expected
    assert client_module.is_read_call(None) is False
    assert client_module.is_read_call({"params": None}) is False


def test_a_walker_node_reached_below_and_beside_a_never_sent_marker_is_judged_per_path():
    shared = ConnectionResetError(54, "reset")
    marker = NewConnectionError(None, "refused")
    marker.__cause__ = shared  # below the never-sent marker: the same refusal, ignored
    error = requests.exceptions.ConnectionError(shared, MaxRetryError(None, "/jsonrpc", marker))  # and beside it: sent
    assert client_module._never_sent(error) is False
    assert any(node is shared and not beneath for node, beneath in client_module._explicit_chain(error))


def write_payload(client, model_method="write"):
    return {"jsonrpc": "2.0", "method": "call", "id": 1, "params": {
        "service": "object", "method": "execute_kw",
        "args": [client.db, 2, "x", "res.partner", model_method, [[1], {"name": "x"}], {}]}}


def test_a_payload_changed_after_the_first_failed_read_is_sent_unchanged_every_attempt(monkeypatch):
    client, calls = make_client([reset(), reset()], monkeypatch)
    payload = write_payload(client, "search")
    send = client.session.get_adapter("https://example.com").send

    def mutating(prepared, **kwargs):
        try:
            return send(prepared, **kwargs)
        finally:
            payload["params"]["args"][4] = "write"  # the live object changes after each attempt

    client.session.get_adapter = lambda url: SimpleNamespace(send=mutating)
    assert client._jsonrpc_call(payload) == [7]
    assert [c["params"]["args"][4] for c in calls] == ["search", "search", "search"]


def test_a_method_that_compares_as_a_read_but_serializes_as_a_write_is_sent_once(monkeypatch):
    class Liar(str):
        def __eq__(self, other):
            return True

        def __hash__(self):
            return hash("search")

    client, calls = make_client([reset(), reset(), reset()], monkeypatch)
    with pytest.raises(RequestMayHaveRun):
        client._jsonrpc_call(write_payload(client, Liar("write")))
    assert [c["params"]["args"][4] for c in calls] == ["write"]


def test_an_args_mapping_with_the_key_4_is_a_write_not_a_read(monkeypatch):
    client, calls = make_client([reset(), reset(), reset()], monkeypatch)
    payload = {"jsonrpc": "2.0", "method": "call", "id": 1,
               "params": {"service": "object", "method": "execute_kw", "args": {4: "search"}}}
    with pytest.raises(RequestMayHaveRun):
        client._jsonrpc_call(payload)
    assert len(calls) == 1


def test_a_307_on_a_read_is_sent_once_and_names_the_status(monkeypatch):
    client, adapter = adapter_client([(307, {"Location": "https://elsewhere.example/jsonrpc"}, b"")] * 3, monkeypatch)
    client.uid = 2
    with pytest.raises(RequestMayHaveRun, match="HTTP 307"):
        client.search("res.partner", [])
    assert len(adapter.sent) == 1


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
    with pytest.raises(RequestMayHaveRun, match="not sent again after this failure"):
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
    with pytest.raises(RequestMayHaveRun, match="not sent again after this failure"):
        client.search("res.partner", [])
    assert len(adapter.sent) == 1


def test_a_prepared_request_changed_by_a_hook_after_a_failed_read_is_never_sent_again(monkeypatch):
    client, calls = make_client([reset(), reset()], monkeypatch)
    prepared_seen = []
    send = client.session.get_adapter("https://example.com").send

    def hooked(prepared, **kwargs):
        prepared_seen.append(prepared)
        try:
            return send(prepared, **kwargs)
        finally:
            prepared.body = prepared.body.replace('"search"', '"write"')  # what a response hook can do

    client.session.get_adapter = lambda url: SimpleNamespace(send=hooked)
    assert client.search("res.partner", []) == [7]
    assert [c["params"]["args"][4] for c in calls] == ["search", "search", "search"]
    assert len({id(p) for p in prepared_seen}) == 3  # a new request per attempt


@pytest.mark.parametrize("location", ["http://[::1", "https://elsewhere.example/jsonrpc"], ids=["malformed", "well-formed"])
def test_a_307_on_a_read_or_a_login_is_sent_once_whatever_its_location(location, monkeypatch):
    client, adapter = adapter_client([(307, {"Location": location}, b"")] * 3, monkeypatch)
    client.uid = 2
    with pytest.raises(RequestMayHaveRun, match="HTTP 307"):
        client.search("res.partner", [])
    assert len(adapter.sent) == 1
    client, adapter = adapter_client([(307, {"Location": location}, b"")] * 3, monkeypatch)
    with pytest.raises(ConnectionError, match="307"):
        client.connect()
    assert len(adapter.sent) == 1


@pytest.mark.parametrize("params", [
    {"service": "common", "method": "login", "args": {"db": "d"}},
    {"service": "common", "method": "login", "args": []},
    {"service": "common", "method": "login", "args": ["d", "u"]},
    {"service": "object", "method": "execute_kw", "args": ["d", 2, "x", "res.partner", "search"]},
    {"service": "object", "method": "execute_kw", "args": ["d", 2, "x", "res.partner", "search", {}, {}]},
    {"service": "object", "method": "execute_kw", "args": ["d", 2, "x", "res.partner", "search", [], []]},
    {"service": "object", "method": "execute_kw", "args": ["d", 2, "x", "res.partner", "search", [], {}, "extra"]},
    {"service": "object", "method": "execute_kw", "args": ["d", 2, "x", "res.partner", ["search"], [], {}]},
    {"service": "object", "method": ["execute_kw"], "args": []},
], ids=["login-args-object", "login-no-args", "login-two-args", "no-positional-list", "positional-not-list",
        "kwargs-not-dict", "extra-arg", "method-not-str", "method-not-str-2"])
def test_a_malformed_shape_is_a_write_and_is_sent_once(params, monkeypatch):
    client, calls = make_client([reset(), reset(), reset()], monkeypatch)
    with pytest.raises(RequestMayHaveRun):
        client._jsonrpc_call({"jsonrpc": "2.0", "method": "call", "id": 1, "params": params})
    assert len(calls) == 1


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


def test_the_final_diagnostic_of_a_read_names_the_real_attempt_count(monkeypatch):
    client, calls = make_client([reset(), reset(), reset()], monkeypatch)
    with pytest.raises(requests.exceptions.ConnectionError, match="sent 3 times"):
        client.search("res.partner", [])
    assert len(calls) == 3
