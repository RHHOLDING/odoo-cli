"""
Odoo JSON-RPC client for high-performance API interactions.

This client provides a simple interface to interact with Odoo via JSON-RPC protocol,
offering 75% higher throughput and 43% faster response times compared to XML-RPC.

Features:
- Persistent HTTP session with connection pooling
- No automatic retry: every call is sent once. A failure that provably never left the machine is
  RequestNotSent (exit 1); any other failure after the send is RequestMayHaveRun (exit 4)
- Refuses known heavy scans on production unless overridden
- Response caching for frequently accessed data
- Configurable timeout and SSL verification
"""

import json
import threading
import os
import re
import logging
import urllib.parse
from typing import Optional, Dict, Any, List, Tuple, Union

import requests

logger = logging.getLogger(__name__)


class ServerStillRunningTimeout(TimeoutError):
    """No answer within the client timeout. The server is still running the call."""


class RequestNotSent(ValueError):
    """The request could not be built (a value JSON cannot carry, an unusable url): nothing was sent."""


class RequestMayHaveRun(requests.exceptions.ConnectionError):
    """The connection broke after the request may have been sent: it may have run on the server, and it was not sent again."""


MAY_HAVE_RUN_ERRORS = (RequestMayHaveRun, ServerStillRunningTimeout)  # a failure after the send: exit 4, error_type may_have_run


class HeavyQueryRefused(PermissionError):
    """A search known to scan a whole large table on production, refused before it is sent."""


# Set to 1 to run a refused heavy query on purpose (same as --allow-heavy-query).
ALLOW_HEAVY_ENV = 'ODOO_CLI_ALLOW_HEAVY_QUERY'
# Model methods that take a search domain: positional index of the domain, and its keyword names.
DOMAIN_METHODS = {
    'search': (0, ('domain', 'args')), 'search_read': (0, ('domain',)), 'search_count': (0, ('domain', 'args')),
    'search_fetch': (0, ('domain',)), 'read_group': (0, ('domain',)), 'web_search_read': (0, ('domain',)),
    'web_read_group': (0, ('domain',)), 'name_search': (1, ('args', 'domain')),
}
LIKE_OPERATORS = frozenset({'like', 'ilike', '=like', '=ilike', 'not like', 'not ilike'})
NESTED_OPERATORS = frozenset({'any', 'not any'})
# A queue.job func_string search is narrow enough with a date window of at most this many days.
QUEUE_JOB_MAX_WINDOW_DAYS = 31
MAX_CLAUSES = 256


def _is_leaf(item: Any) -> bool:
    return isinstance(item, (list, tuple)) and len(item) == 3 and isinstance(item[0], str)


def _parse_domain(domain: List) -> Any:
    """A domain in prefix notation as a tree: ('&'|'|', a, b), ('!', a) or ('leaf', field, op, value)."""
    items = list(domain or [])
    pos = 0

    def node():
        nonlocal pos
        if pos >= len(items):
            return ('true',)
        item = items[pos]
        pos += 1
        if item in ('&', '|'):
            return (item, node(), node())
        if item == '!':
            return ('!', node())
        if _is_leaf(item):
            return ('leaf', item[0], str(item[1]).lower(), item[2])
        return ('true',)  # TRUE_LEAF / FALSE_LEAF and unknown terms restrict nothing we rely on

    terms = []
    while pos < len(items):
        terms.append(node())
    tree = terms[0] if terms else ('true',)
    for term in terms[1:]:
        tree = ('&', tree, term)  # implicit AND between top-level terms
    return tree


def _clauses(tree: Any, negated: bool = False) -> Optional[List[List[tuple]]]:
    """The domain as a disjunction of conjunctions of (field, operator, value, negated) leaves.

    None when it grows beyond MAX_CLAUSES (the caller then treats it as unrestricted).
    """
    kind = tree[0]
    if kind == 'true':
        return [[]]
    if kind == 'leaf':
        field, op, value = tree[1], tree[2], tree[3]
        if negated and op in ('!=', 'not in'):
            # '!' ('res_id', '!=', 7) is res_id = 7: a positive restriction
            op, negated = ('=' if op == '!=' else 'in'), False
        return [[(field, op, value, negated)]]
    if kind == '!':
        return _clauses(tree[1], not negated)
    left, right = _clauses(tree[1], negated), _clauses(tree[2], negated)
    if left is None or right is None:
        return None
    # De Morgan: under a negation an AND turns into an OR and the other way round
    conjunction = (kind == '&') != negated
    if not conjunction:
        out = left + right
    else:
        out = [a + b for a in left for b in right]
    return out if len(out) <= MAX_CLAUSES else None


def _recent(value: Any, days: int) -> bool:
    """A date or datetime string not older than ``days`` days."""
    import datetime as _dt
    try:
        day = _dt.date.fromisoformat(str(value)[:10])
    except ValueError:
        return False
    return (_dt.date.today() - day).days <= days


def _pins_records(clause: List[tuple]) -> bool:
    """The conjunction is limited to given record ids (id = / in a non-empty list)."""
    return any(not neg and field == 'id' and op in ('=', 'in') and value not in (False, None, [], ())
               for field, op, value, neg in clause)


def _nested_like(domain: Any, fields: set, inside: bool = False) -> bool:
    """A like/ilike on one of ``fields`` anywhere inside an any/not any sub-domain."""
    for item in domain or []:
        if _is_leaf(item):
            op = str(item[1]).lower()
            if op in NESTED_OPERATORS and isinstance(item[2], (list, tuple)):
                if _nested_like(item[2], fields, inside=True):
                    return True
            elif inside and op in LIKE_OPERATORS and item[0].split('.')[-1] in fields:
                return True
    return False


def _call_domain(method: str, args: tuple, kwargs: Dict[str, Any]) -> Any:
    index, names = DOMAIN_METHODS[method]
    for name in names:
        if kwargs.get(name) is not None:
            return kwargs[name]
    if len(args) > index and isinstance(args[index], (list, tuple)):
        return args[index]
    return []


def heavy_query_reason(model: str, method: str, args: tuple, kwargs: Dict[str, Any]) -> Optional[str]:
    """Why this call would scan a whole large table on production, or None.

    Two patterns took 30-180 s each on production (pg_slow_queries, November 2026) and, with the
    old retry on timeout, ran the same search up to three times:

    - ``queue.job`` searched by ``func_string`` (like/ilike) without a ``date_created`` window of at
      most QUEUE_JOB_MAX_WINDOW_DAYS days and a ``model_name`` or ``method_name`` filter;
    - ``mail.message`` searched by ``body`` (like/ilike) without ``res_id`` (``=`` or ``in``).

    Every branch of the domain (``|``, ``!`` resolved) must carry the restriction; a branch pinned
    to record ids (``id`` = / in) is narrow enough.
    """
    if method not in DOMAIN_METHODS or model not in ('queue.job', 'mail.message'):
        return None
    domain = _call_domain(method, args, kwargs)
    text_field = 'func_string' if model == 'queue.job' else 'body'
    if _nested_like(domain, {'body', 'func_string'}):
        return f"{model} searched by a text field inside an any/not any sub-domain"
    def text_search(field: str, op: str) -> bool:
        # also through a relation: parent_id.body joins the same large table again
        return op in LIKE_OPERATORS and field.split('.')[-1] == text_field

    try:
        clauses = _clauses(_parse_domain(domain))
    except RecursionError:  # a very long domain: handled like one too large to expand
        clauses = None
    if clauses is None:  # too complex to prove narrow: refused only if it searches the text at all
        if any(_is_leaf(item) and text_search(item[0], str(item[1]).lower()) for item in domain or []):
            return f"{model} searched by {text_field} with a domain too complex to check"
        return None
    for clause in clauses:
        if not any(text_search(field, op) for field, op, _v, _n in clause):
            continue
        if _pins_records(clause):
            continue
        positive = [(field, op, value) for field, op, value, neg in clause if not neg]
        if model == 'queue.job':
            dated = any(field == 'date_created' and op in ('>', '>=', '=')
                        and _recent(value, QUEUE_JOB_MAX_WINDOW_DAYS) for field, op, value in positive)
            narrowed = any(field in ('model_name', 'method_name') and op in ('=', 'in')
                           and value not in (False, None, [], ()) for field, op, value in positive)
            if not (dated and narrowed):
                return ("queue.job searched by func_string (like/ilike) without a date_created window "
                        f"(>= a date in the last {QUEUE_JOB_MAX_WINDOW_DAYS} days) and a model_name or "
                        "method_name filter (= or in), in every branch of the domain")
        else:
            if not any(field == 'res_id' and op in ('=', 'in') and value not in (False, None, [], ())
                       for field, op, value in positive):
                return ("mail.message searched by body (like/ilike) without res_id (= or in), in every "
                        "branch of the domain")
    return None


def _explicit_chain(exc: BaseException):
    """
    Every exception reachable along the links requests and urllib3 set on purpose: `args`, `reason` and the explicit
    `__cause__` (`raise ... from`) -- never the implicit `__context__`, which only says another error was being
    handled when this one was raised. Yields (exception, beneath_a_never_sent_marker).
    """
    from urllib3.exceptions import ConnectTimeoutError, NewConnectionError
    try:
        from urllib3.exceptions import NameResolutionError
    except ImportError:  # urllib3 1.x
        NameResolutionError = NewConnectionError
    unsent = (NewConnectionError, NameResolutionError, ConnectTimeoutError, requests.exceptions.ConnectTimeout)
    seen, stack = set(), [(exc, False)]
    while stack:
        current, beneath = stack.pop()
        # By path, not by node: the same error reached once below a never-sent marker and once not is two findings.
        if not isinstance(current, BaseException) or (id(current), beneath) in seen:
            continue
        seen.add((id(current), beneath))
        yield current, beneath
        below = beneath or isinstance(current, unsent)
        stack.extend((x, below) for x in current.args)
        stack.extend((x, below) for x in (getattr(current, 'reason', None), current.__cause__) if x is not None)


def _is_read_timeout(exc: BaseException) -> bool:
    """A read timeout that requests wraps in a ConnectionError (raised while reading the body)."""
    from urllib3.exceptions import ReadTimeoutError
    return any(isinstance(e, (ReadTimeoutError, requests.exceptions.ReadTimeout)) for e, _ in _explicit_chain(exc))


def _never_sent(exc: BaseException) -> bool:
    """
    True only when the connection to Odoo could not be opened (refused, name not resolved, connect timeout) and
    nothing in the explicit chain says the request was on the wire. Any sent-side marker anywhere in the chain
    (protocol error, read timeout, bad response, http.client error, a broken or undecodable body) means it may
    have run -- also one a never-sent marker was chained from. A builtin socket error beneath a never-sent
    marker is ignored: urllib3 chains `NewConnectionError` from `ConnectionRefusedError`, the same refusal.
    """
    import http.client
    from urllib3.exceptions import ConnectTimeoutError, NewConnectionError, ProtocolError, ReadTimeoutError, ResponseError
    try:
        from urllib3.exceptions import NameResolutionError
    except ImportError:  # urllib3 1.x
        NameResolutionError = NewConnectionError
    unsent = (NewConnectionError, NameResolutionError, ConnectTimeoutError, requests.exceptions.ConnectTimeout)
    sent = (ProtocolError, ReadTimeoutError, ResponseError, http.client.HTTPException, EOFError,
            requests.exceptions.ReadTimeout, requests.exceptions.ChunkedEncodingError, requests.exceptions.ContentDecodingError)
    if any(getattr(e, 'response', None) is not None for e, _ in _explicit_chain(exc)):
        return False  # an answer exists somewhere in the explicit chain: the request reached the server
    found_unsent = found_sent = False
    for current, beneath in _explicit_chain(exc):
        if isinstance(current, unsent):
            found_unsent = True
        elif isinstance(current, sent) or (isinstance(current, ConnectionError) and not beneath):
            found_sent = True
    return found_unsent and not found_sent


def _is_answer(data: Any, request_id: Any) -> bool:
    """A JSON-RPC 2.0 answer to this request: jsonrpc "2.0", the same id, and exactly one of `result` (any value, null
    included) or `error` as an object."""
    if not isinstance(data, dict) or data.get("jsonrpc") != "2.0":
        return False
    answered = data.get("id")
    if type(answered) is not type(request_id) or answered != request_id:  # true is not 1
        return False
    if "error" in data:
        error = data["error"]
        return (isinstance(error, dict) and "result" not in data
                and type(error.get("code")) is int and isinstance(error.get("message"), str))
    return "result" in data


def _reject_constant(name: str) -> None:
    """`NaN`, `Infinity` and `-Infinity` are not JSON (RFC 8259): a body that holds one is not an answer."""
    raise ValueError(f"{name} is not a JSON number")


def _valid_timeout(timeout: Any) -> bool:
    """What requests and the socket layer accept before a socket opens: None, a finite number above 0 and not above
    the largest timeout a socket takes, or exactly a (connect, read) pair of those."""
    items = timeout if isinstance(timeout, tuple) else (timeout,)
    return (len(items) == 2 or not isinstance(timeout, tuple)) and all(
        i is None or (isinstance(i, (int, float)) and not isinstance(i, bool) and 0 < i <= threading.TIMEOUT_MAX) for i in items)


def redact_url(url: Any) -> str:
    """A URL for display: no userinfo, query or fragment. Plain string work, so it never fails and never echoes the
    input, whatever the url looks like (a bad port, no scheme, a relative Location)."""
    text = str(url)
    text = re.split(r"[?#]", text, maxsplit=1)[0]
    match = re.match(r"^([A-Za-z][A-Za-z0-9+.-]*://|//)?([^/]*)(.*)$", text, re.DOTALL)
    if not match:
        return "<unreadable url>"
    scheme, authority, path = match.groups()
    if scheme:
        authority = authority.rpartition("@")[2]
    return f"{scheme or ''}{authority}{path}"


def _redacted_text(error: BaseException, url: Optional[str]) -> str:
    """The text of an error with the url's userinfo, query and fragment taken out (requests repeats the whole url)."""
    message = str(error)
    if url:
        message = message.replace(url, redact_url(url))
        for part in re.split(r"[?#]", url)[1:]:
            if part:
                message = message.replace(part, "<redacted>")
    return message


def _not_built(error: BaseException, url: Optional[str] = None) -> 'RequestNotSent':
    return RequestNotSent(f"Request not sent: it could not be built ({type(error).__name__}: {_redacted_text(error, url)})")


# Set once the first request of this process is handed to the transport, never cleared: after that point a
# Ctrl-C may have interrupted a request that reached the server (see request_was_sent).
_request_handed_to_transport = False


def request_was_sent() -> bool:
    """True once any request of this process (the login included) was handed to the transport."""
    return _request_handed_to_transport


def _sent_request(body: Any) -> Any:
    """The request as it goes on the wire: the serialized body parsed back, never the live Python object. A JSON object, or None."""
    try:
        request = json.loads(body)
    except (ValueError, TypeError, RecursionError):
        return None
    return request if isinstance(request, dict) else None


class OdooClient:
    """
    JSON-RPC client for interacting with Odoo via high-performance protocol.

    Uses persistent HTTP session with connection pooling for optimal performance.
    Every call is sent once: there is no automatic retry. A failure that provably never left the machine
    raises RequestNotSent; any other failure after the send raises RequestMayHaveRun (or
    ServerStillRunningTimeout): the call may have run, check before repeating it. Caches frequently
    accessed data.
    """

    def __init__(
        self,
        url: str,
        db: str,
        username: str,
        password: str,
        timeout: Union[float, Tuple[float, float]] = 30,
        verify_ssl: bool = True,
        readonly: bool = False,
        profile: Optional[str] = None,
    ):
        """
        Initialize the Odoo JSON-RPC client.

        Args:
            url: Odoo server URL (with or without protocol)
            db: Database name
            username: Login username
            password: Login password
            timeout: Timeout in seconds: one number, or a (connect, read) pair (default: 30)
            verify_ssl: Whether to verify SSL certificates (default: True)
            readonly: If True, block all write operations (default: False)
            profile: Name of the profile the settings came from, for error messages only
        """
        # Ensure URL has a protocol
        if not re.match(r"^https?://", url, re.IGNORECASE):
            url = f"https://{url}"

        # Remove trailing slash from URL if present
        url = url.rstrip("/")

        # A url with user:password@ would put a credential into every message that repeats the url: refused before
        # anything is sent, on the plain string (no parser that could disagree with requests about where the
        # authority ends, or echo the url in its own error), and the message never prints the url. No base url
        # has userinfo, so an '@' in the authority is refused (a literal '@' in the path or query is not userinfo).
        where = profile or 'this connection'
        if '@' in re.split(r"[/?#]", url.split("://", 1)[1], maxsplit=1)[0]:
            raise RequestNotSent(
                f"Request not sent: the Odoo URL of {where} carries credentials "
                f"(user:password@host). Remove them from the URL and set the profile's username and password instead."
            )
        try:
            parsed_url = urllib.parse.urlparse(url)
        except ValueError:  # the parser's message may repeat the url
            raise RequestNotSent(f"Request not sent: the Odoo URL of {where} is not a valid URL.") from None
        # Anything requests cannot prepare (a bad port, no host) is refused here with a fixed message: its own
        # error repeats the whole url, query included.
        try:
            parsed_url.port  # raises ValueError for a bad port
            if not parsed_url.hostname:
                raise ValueError("no host")
            requests.Request('POST', f"{url}/jsonrpc").prepare()
        except Exception:
            raise RequestNotSent(f"Request not sent: the Odoo URL of {where} is not a valid URL.") from None

        self.url = url
        self.db = db
        self.username = username
        self.password = password
        self.uid: Optional[int] = None
        self.timeout = timeout
        self.verify_ssl = verify_ssl
        self.readonly = readonly
        self._force_write = False  # Temporary override for --force flag
        # Run a heavy query refused on production anyway (--allow-heavy-query or the environment)
        self.allow_heavy_query = os.environ.get(ALLOW_HEAVY_ENV, '').lower() in ('1', 'true', 'yes')

        # Create persistent session with connection pooling
        self.session = requests.Session()
        # Once by construction: nothing in requests may send a request again behind our back. No environment
        # (proxies, CA bundles, ~/.netrc), no auth handler (Digest resends after a 401), no response hook.
        self.session.trust_env = False
        self.session.auth = None
        self.session.hooks = {'response': []}

        # Configure connection pooling (single persistent connection)
        from requests.adapters import HTTPAdapter
        adapter = HTTPAdapter(pool_connections=1, pool_maxsize=1)
        self.session.mount('http://', adapter)
        self.session.mount('https://', adapter)

        self.hostname = parsed_url.netloc

    def _serialize(self, payload: Dict[str, Any]) -> str:
        """The request body, serialized once. A failure means nothing left the machine (RequestNotSent): a value JSON cannot carry (NaN)."""
        try:
            return json.dumps(payload, allow_nan=False)
        except (ValueError, TypeError, RecursionError) as e:
            raise _not_built(e) from e

    def _build(self, body: str) -> 'requests.PreparedRequest':
        """
        The prepared POST of the body. An unusable url, a scheme without an adapter, an invalid timeout, or anything
        that could make requests send it again (an auth handler, a response hook) fails here: RequestNotSent.
        """
        try:
            if self.session.auth is not None or self.session.hooks.get('response'):
                raise ValueError("the session has an auth handler or a response hook, which can send the request again (a Digest 401 does)")
            if not _valid_timeout(self.timeout):
                raise ValueError(f"invalid timeout {self.timeout!r}")
            prepared = self.session.prepare_request(requests.Request(
                'POST', f"{self.url}/jsonrpc", data=body, headers={'Content-Type': 'application/json'},
                auth=None, hooks=None))
            if prepared.hooks.get('response'):
                raise ValueError("the request carries a response hook, which can send it again")
            self.session.get_adapter(prepared.url)
            return prepared
        except (ValueError, TypeError, UnicodeError, requests.exceptions.RequestException) as e:
            raise _not_built(e, self.url) from e

    def _still_running(self, body: str) -> 'ServerStillRunningTimeout':
        request = _sent_request(body)
        params = request.get("params") if request else None
        if isinstance(params, dict) and params.get("service") == "common":
            return ServerStillRunningTimeout(
                f"No answer from {self.hostname} to the login within {self.timeout}s. The login was sent and may have "
                f"been processed; it was not sent again. Check the server before you retry."
            )
        return ServerStillRunningTimeout(
            f"No answer from {self.hostname} within {self.timeout}s. The server keeps running this "
            f"call until it finishes and holds a worker meanwhile; it was not sent again. Do not "
            f"resend it at once: narrow the query (date window, ids) or raise --timeout."
        )

    def _redact(self, error: BaseException) -> str:
        """An error text without this client's url: userinfo, query and fragment never reach a message."""
        return _redacted_text(error, self.url)

    def _transport(self, body: str) -> 'requests.Response':
        """
        Send the request once, never again. One prepared request through the session (cookies are kept), no redirect
        followed. Exit 1 (RequestNotSent) only when the exception chain proves that the connection could not be
        opened; every other failure is RequestMayHaveRun (exit 4): it may have run. A Ctrl-C stays a
        KeyboardInterrupt; `request_was_sent()` tells `exec` whether it may have interrupted a request.
        """
        prepared = self._build(body)
        settings = self.session.merge_environment_settings(prepared.url, {}, False, self.verify_ssl, None)
        global _request_handed_to_transport
        _request_handed_to_transport = True
        try:
            response = self.session.send(prepared, timeout=self.timeout, allow_redirects=False, **settings)
        except requests.exceptions.ReadTimeout as e:
            raise self._still_running(body) from e
        except requests.exceptions.ConnectionError as e:
            if _is_read_timeout(e):
                raise self._still_running(body) from e
            if _never_sent(e):
                raise RequestNotSent(f"Request not sent: the connection to Odoo could not be opened ({self._redact(e)})") from e
            raise RequestMayHaveRun(
                f"The connection broke after the request may have been sent: it may have run on the server. It "
                f"was sent once and not again. Check the result before you repeat it. ({self._redact(e)})"
            ) from e
        except Exception as e:
            raise RequestMayHaveRun(
                f"The request failed in a way that does not show whether it reached the server ({type(e).__name__}: "
                f"{self._redact(e)}): it may have run. It was sent once and not again. Check the result before you repeat it."
            ) from e
        # urllib3 1.26 does not enforce the declared Content-Length unless asked to: a body that ended early is
        # not an answer, even when what arrived parses as JSON.
        remaining = getattr(getattr(response, 'raw', None), 'length_remaining', None)
        if isinstance(remaining, int) and remaining > 0:
            raise RequestMayHaveRun(
                f"The answer ended {remaining} bytes before the length it declared: it may have run on the server. It "
                f"was sent once and not again. Check the result before you repeat it."
            )
        return response

    def _read_answer(self, response: 'requests.Response', request_id: Any) -> Dict[str, Any]:
        """The JSON-RPC answer in a response, or RequestMayHaveRun: the request was sent, so it may have run."""
        status = getattr(response, 'status_code', None)
        if isinstance(status, int) and 300 <= status < 400:
            # JSON-RPC never needs a redirect, and following one would send the POST again to another address.
            location = redact_url(response.headers.get('Location'))
            raise RequestMayHaveRun(
                f"{self.hostname} answered HTTP {status} with Location "
                f"{location!r}. The redirect was not followed and the request was not "
                f"sent again after this answer; it may have run on the server. Check the result before you repeat it, and fix "
                f"the url (https, no trailing path, no redirecting proxy)."
            )
        try:
            data = response.json(parse_constant=_reject_constant)
        except (ValueError, RecursionError):  # not JSON, NaN/Infinity, or nested deeper than the decoder reads
            data = None
        if status != 200 or not _is_answer(data, request_id):
            # An HTML gateway page, a short body, a non-200 status, JSON that is not an answer to this request.
            raise RequestMayHaveRun(
                f"HTTP {status}: not a JSON-RPC answer from {self.hostname} (a valid answer is HTTP 200 with "
                f"jsonrpc 2.0, this request's id, and exactly one of `result` or an `error` object). The request "
                f"was sent and may have run on the server; it was not sent again after this answer. Check the result before you repeat it."
            )
        return data

    def connect(self) -> None:
        """
        Authenticate with the Odoo server via JSON-RPC.

        Raises:
            ValueError: If authentication fails (invalid credentials)
            RequestNotSent: If the connection could not be opened (nothing was sent)
            RequestMayHaveRun, ServerStillRunningTimeout: If the login was sent and its outcome is unknown
            ConnectionError: Any other connection failure
        """
        payload = {
            "jsonrpc": "2.0",
            "method": "call",
            "params": {
                "service": "common",
                "method": "login",
                "args": [self.db, self.username, self.password]
            },
            "id": 1
        }
        body = self._serialize(payload)
        try:
            response = self._transport(body)
            data = self._read_answer(response, payload["id"])

            if "error" in data:
                error_info = data.get("error", {})
                raise ValueError(
                    f"Authentication failed: {self._without_password(error_info.get('message', 'Unknown error'))}"
                )

            self.uid = data.get("result")

            if not self.uid:
                raise ValueError("Authentication failed: Invalid username or password")

            logger.info(f"Successfully authenticated with {self.hostname} (uid: {self.uid})")

        except (RequestMayHaveRun, RequestNotSent):
            raise
        except requests.exceptions.RequestException as e:
            raise ConnectionError(f"Failed to connect to Odoo server: {self._redact(e)}")

    def _without_password(self, text: Any) -> str:
        """A raw login error without the password, should the server echo it."""
        text = str(text)
        return text.replace(self.password, "***") if self.password else text

    def _ensure_connected(self) -> None:
        """Ensure client is connected before operations."""
        if not self.uid:
            self.connect()

    def _check_readonly(self, payload: Dict[str, Any]) -> None:
        """Refuse a model call outside :attr:`READ_METHODS` on a readonly profile (unless --force).

        Checked on the one request path every model call takes, so a payload built by hand is held
        to the same rule. ``common`` (login, version) always passes; of the ``db`` service only the
        listing methods do; any other service or call shape is refused.
        """
        if not self.readonly or self._force_write:
            return
        params = payload.get("params") or {}
        service, rpc = params.get("service"), params.get("method")
        if service == "common":
            return  # login, version
        if service == "db":
            # The database service creates, drops, duplicates and restores databases.
            if rpc in self.READ_DB_METHODS:
                return
            method = f"db.{rpc}"
        else:
            args = params.get("args") or []
            method = args[4] if service == "object" and rpc in ("execute", "execute_kw") and len(args) > 4 else rpc
        if method not in self.READ_METHODS:
            raise PermissionError(
                f"Method '{method}' blocked: profile is configured as readonly and only read methods "
                f"({', '.join(sorted(self.READ_METHODS))}) run without --force. If '{method}' only reads, "
                f"pass --force deliberately; otherwise use a non-readonly profile."
            )

    def _is_production(self) -> bool:
        """Production for the heavy-query guard: a readonly profile or a production database."""
        return bool(self.readonly) or 'production' in (self.db or '').lower()

    def _check_heavy_query(self, payload: Dict[str, Any]) -> None:
        """Refuse a known whole-table scan on production unless allowed (see heavy_query_reason)."""
        if self.allow_heavy_query or not self._is_production():
            return
        params = payload.get("params") or {}
        args = params.get("args") or []
        if params.get("service") != "object" or len(args) < 5:
            return
        if params.get("method") == "execute_kw":
            call_args = args[5] if len(args) > 5 and isinstance(args[5], (list, tuple)) else []
            call_kwargs = args[6] if len(args) > 6 and isinstance(args[6], dict) else {}
        elif params.get("method") == "execute":
            call_args, call_kwargs = args[5:], {}
        else:
            return
        reason = heavy_query_reason(args[3], args[4], tuple(call_args), call_kwargs)
        if reason:
            raise HeavyQueryRefused(
                f"Refused on production: {reason}. Such a search scans the whole table (30-180 s) and "
                f"holds a server worker meanwhile. Narrow it, or run it deliberately outside 05-10 UTC "
                f"with --allow-heavy-query (or {ALLOW_HEAVY_ENV}=1)."
            )

    def _jsonrpc_call(self, payload: Dict[str, Any]) -> Any:
        """
        Execute a JSON-RPC call, sent once (no automatic retry).

        Args:
            payload: JSON-RPC request payload

        Returns:
            The result field from JSON-RPC response

        Raises:
            ValueError: If Odoo returns an error
            RequestNotSent: If the request could not be built or the connection could not be opened (nothing was sent)
            RequestMayHaveRun, ServerStillRunningTimeout: If the request was sent and its outcome is unknown; it is
                never sent again, check the result before repeating it
        """
        body = self._serialize(payload)
        request = _sent_request(body)  # what goes on the wire is what is checked, classified and answered
        if request is None:
            raise RequestNotSent("Request not sent: a JSON-RPC request is a JSON object")
        self._check_readonly(request)
        self._check_heavy_query(request)
        response = self._transport(body)
        data = self._read_answer(response, request.get("id"))

        # Check for JSON-RPC errors
        if "error" in data:
            error_info = data.get("error", {})
            error_msg = error_info.get("message", "Unknown error")
            error_data = error_info.get("data", {})

            # Extract Odoo-specific error details if available
            if isinstance(error_data, dict):
                odoo_error = error_data.get("message", "")
                if odoo_error:
                    error_msg = f"{error_msg}: {odoo_error}"

            raise ValueError(f"Odoo error: {error_msg}")

        return data.get("result")

    # Methods a readonly profile may call without --force. Everything else is refused: a module's own
    # method (``action_*``, ``button_*``, ``*_apply`` ...) writes as easily as ``write`` does, and a
    # blocklist of the standard write methods let such a call through. ``default_get`` is left out on
    # purpose: a default may draw from a sequence, which writes.
    READ_METHODS = frozenset({
        'read', 'search', 'search_read', 'search_count', 'search_fetch',
        'fields_get', 'name_get', 'name_search', 'read_group',
        'web_read', 'web_search_read', 'web_read_group',
        'exists', 'get_metadata',
        'check_access_rights', 'check_access_rule', 'has_access',
        'get_views', 'fields_view_get', 'load_views',
        'xmlid_to_res_id', '_xmlid_to_res_id', 'check_object_reference', 'context_get',
    })
    READ_DB_METHODS = frozenset({'list', 'db_exist', 'server_version', 'list_lang', 'list_countries'})

    def _execute(self, model: str, method: str, *args, context: Optional[Dict] = None, **kwargs) -> Any:
        """
        Execute a method on an Odoo model via execute_kw.

        Args:
            model: The model name (e.g., 'res.partner')
            method: Method name to execute
            *args: Positional arguments to pass to the method
            context: Optional context dictionary for Odoo operations
            **kwargs: Keyword arguments to pass to the method

        Returns:
            Result of the method execution

        Raises:
            PermissionError: If readonly mode is enabled and method is not a read method
        """
        self._ensure_connected()

        # Merge context with existing context (command context overrides)
        if context:
            existing_context = kwargs.get('context', {})
            kwargs['context'] = {**existing_context, **context}

        # Prepare JSON-RPC request for execute_kw
        # Note: args is converted to list for JSON serialization (JSON-RPC doesn't support tuples)
        payload = {
            "jsonrpc": "2.0",
            "method": "call",
            "params": {
                "service": "object",
                "method": "execute_kw",
                "args": [self.db, self.uid, self.password, model, method, list(args), kwargs]
            },
            "id": 1
        }

        return self._jsonrpc_call(payload)

    def execute(self, model: str, method: str, *args, **kwargs) -> Any:
        """
        Execute an arbitrary method on a model.

        Args:
            model: The model name (e.g., 'res.partner')
            method: Method name to execute
            *args: Positional arguments to pass to the method
            **kwargs: Keyword arguments to pass to the method

        Returns:
            Result of the method execution
        """
        return self._execute(model, method, *args, **kwargs)

    def search(
        self,
        model: str,
        domain: List = None,
        offset: int = 0,
        limit: Optional[int] = None,
        order: Optional[str] = None,
        context: Optional[Dict] = None
    ) -> List[int]:
        """
        Search for record IDs matching a domain.

        Args:
            model: Model name (e.g., 'res.partner')
            domain: Search domain (default: [])
            offset: Number of records to skip
            limit: Maximum number of records
            order: Sort order (e.g., 'name ASC')
            context: Optional context dictionary

        Returns:
            List of matching record IDs
        """
        domain = domain or []
        kwargs = {'offset': offset}
        if limit is not None:
            kwargs['limit'] = limit
        if order is not None:
            kwargs['order'] = order

        return self._execute(model, 'search', domain, context=context, **kwargs)

    def read(
        self,
        model: str,
        ids: List[int],
        fields: Optional[List[str]] = None,
        context: Optional[Dict] = None
    ) -> List[Dict[str, Any]]:
        """
        Read records by IDs.

        Args:
            model: Model name
            ids: List of record IDs
            fields: Fields to read (None for all)
            context: Optional context dictionary

        Returns:
            List of record dictionaries
        """
        kwargs = {}
        if fields is not None:
            kwargs['fields'] = fields

        return self._execute(model, 'read', ids, context=context, **kwargs)

    def search_read(
        self,
        model: str,
        domain: List = None,
        fields: Optional[List[str]] = None,
        offset: int = 0,
        limit: Optional[int] = None,
        order: Optional[str] = None,
        context: Optional[Dict] = None
    ) -> List[Dict[str, Any]]:
        """
        Search and read records in a single call.

        Args:
            model: Model name (e.g., 'res.partner')
            domain: Search domain (default: [])
            fields: Fields to return (None for all)
            offset: Number of records to skip
            limit: Maximum number of records
            order: Sort order
            context: Optional context dictionary

        Returns:
            List of record dictionaries
        """
        domain = domain or []
        kwargs = {}

        if offset:
            kwargs['offset'] = offset
        if fields is not None:
            kwargs['fields'] = fields
        if limit is not None:
            kwargs['limit'] = limit
        if order is not None:
            kwargs['order'] = order

        return self._execute(model, 'search_read', domain, context=context, **kwargs)

    def search_count(self, model: str, domain: List = None, context: Optional[Dict] = None) -> int:
        """
        Count records matching a domain.

        Args:
            model: Model name
            domain: Search domain (default: [])
            context: Optional context dictionary

        Returns:
            Number of matching records
        """
        domain = domain or []
        return self._execute(model, 'search_count', domain, context=context)

    def fields_get(
        self,
        model: str,
        allfields: Optional[List[str]] = None,
        attributes: Optional[List[str]] = None
    ) -> Dict[str, Dict[str, Any]]:
        """
        Get field definitions for a model.

        Args:
            model: Model name
            allfields: Specific fields to get (None for all)
            attributes: Specific field attributes to include (None for all)
                       Common attributes: 'type', 'string', 'required', 'readonly',
                       'help', 'relation', 'selection', 'domain', 'default'

        Returns:
            Dictionary of field definitions
        """
        kwargs = {}
        if allfields is not None:
            kwargs['allfields'] = allfields
        if attributes is not None:
            kwargs['attributes'] = attributes

        return self._execute(model, 'fields_get', **kwargs)

    def name_get(
        self,
        model: str,
        ids: List[int],
        context: Optional[Dict] = None
    ) -> List[tuple]:
        """
        Get display names for record IDs.

        Returns the text representation for the records with the given IDs.
        This is more efficient than reading records when you only need names.

        Args:
            model: Model name
            ids: List of record IDs
            context: Optional context dictionary

        Returns:
            List of tuples [(id, name), ...] with display names
        """
        return self._execute(model, 'name_get', ids, context=context)

    def name_search(
        self,
        model: str,
        name: str = '',
        domain: List = None,
        operator: str = 'ilike',
        limit: int = 100,
        context: Optional[Dict] = None
    ) -> List[tuple]:
        """
        Search for records by name.

        Performs a fuzzy search on the name field (or _rec_name) of a model.
        Returns results as (id, display_name) tuples, suitable for selection lists.

        Args:
            model: Model name
            name: Name pattern to search for (default: '')
            domain: Additional domain filter (default: [])
            operator: Comparison operator (default: 'ilike' for fuzzy match)
            limit: Maximum number of results (default: 100)
            context: Optional context dictionary

        Returns:
            List of tuples [(id, name), ...] matching the search
        """
        domain = domain or []
        # name_search signature: name_search(name='', args=None, operator='ilike', limit=100)
        # where args is the domain filter
        return self._execute(
            model,
            'name_search',
            name,
            domain,
            operator,
            limit,
            context=context
        )

    def get_models(self) -> List[str]:
        """
        Get list of all available models.

        Results are cached for 24 hours to improve performance.
        Cache is stored in ~/.odoo-cli/cache/

        Returns:
            Sorted list of model names
        """
        from odoo_cli.cache import get_cached, set_cached, get_cache_key_for_models

        # Try to get from cache first
        cache_key = get_cache_key_for_models(self.url, self.db)
        cached_models = get_cached(cache_key, ttl_seconds=86400)  # 24 hours

        if cached_models is not None:
            return cached_models

        # Cache miss - fetch from server (using helper methods for consistency)
        model_ids = self.search('ir.model', domain=[])
        if not model_ids:
            return []

        records = self.read('ir.model', ids=model_ids, fields=['model'])
        models = sorted([r['model'] for r in records])

        # Store in cache
        set_cached(cache_key, models, ttl_seconds=86400)

        return models

    def search_employees(self, name_pattern: str, limit: int = 20, context: Optional[Dict] = None) -> List[Dict[str, Any]]:
        """
        Search for employees by name pattern.

        Args:
            name_pattern: Name to search for
            limit: Maximum results
            context: Optional context dictionary

        Returns:
            List of employee records
        """
        domain = [('name', 'ilike', name_pattern)]
        fields = ['name', 'work_email', 'department_id', 'job_id', 'user_id']

        return self.search_read('hr.employee', domain, fields, limit=limit, context=context)

    def search_holidays(
        self,
        employee_name: Optional[str] = None,
        state: Optional[str] = None,
        limit: int = 20,
        context: Optional[Dict] = None
    ) -> List[Dict[str, Any]]:
        """
        Search for time-off/holiday records.

        Args:
            employee_name: Filter by employee name
            state: Filter by state (draft, confirm, validate, refuse)
            limit: Maximum results
            context: Optional context dictionary

        Returns:
            List of holiday records
        """
        domain = []

        if employee_name:
            # First find employee IDs
            emp_domain = [('name', 'ilike', employee_name)]
            emp_ids = self.search('hr.employee', emp_domain, context=context)
            if emp_ids:
                domain.append(('employee_id', 'in', emp_ids))
            else:
                return []  # No matching employees

        if state:
            domain.append(('state', '=', state))

        fields = [
            'employee_id', 'holiday_status_id', 'date_from',
            'date_to', 'state', 'number_of_days'
        ]

        return self.search_read('hr.leave', domain, fields, limit=limit, context=context)


def get_odoo_client(
    url: Optional[str] = None,
    db: Optional[str] = None,
    username: Optional[str] = None,
    password: Optional[str] = None,
    timeout: Optional[Union[float, Tuple[float, float]]] = None,
    verify_ssl: Optional[bool] = None,
    readonly: Optional[bool] = None,
    profile: Optional[str] = None,
) -> OdooClient:
    """
    Get configured Odoo JSON-RPC client instance.

    Args:
        url: Override URL from config
        db: Override database from config
        username: Override username from config
        password: Override password from config
        timeout: Timeout in seconds: one number, or a (connect, read) pair
        verify_ssl: Whether to verify SSL certificates
        readonly: If True, block all write operations
        profile: Name of the profile the settings came from, for error messages only

    Returns:
        Configured OdooClient instance

    Raises:
        ValueError: If required configuration is missing
    """
    # Import here to avoid circular dependency
    from odoo_cli.config import load_config

    # Read the configuration only for what the caller left out: the CLI passes everything, readonly
    # included, from the profile it resolved, and a second load would resolve ODOO_PROFILE again,
    # ignoring --profile. Without an explicit readonly the configuration decides it.
    config = {} if all([url, db, username, password]) and readonly is not None else load_config()

    # Override with provided arguments
    url = url or config.get('url')
    db = db or config.get('db')
    username = username or config.get('username')
    password = password or config.get('password')
    timeout = timeout or config.get('timeout', 30)
    verify_ssl = verify_ssl if verify_ssl is not None else config.get('verify_ssl', True)
    readonly = readonly if readonly is not None else config.get('readonly', False)

    if not all([url, db, username, password]):
        raise ValueError(
            "Missing required configuration. Please provide URL, database, username, and password."
        )

    client = OdooClient(
        url=url,
        db=db,
        username=username,
        password=password,
        timeout=timeout,
        verify_ssl=verify_ssl,
        readonly=readonly,
        profile=profile,
    )

    # Connect immediately
    client.connect()

    return client
