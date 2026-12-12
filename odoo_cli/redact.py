"""One place that decides what of an address or a secret may reach output.

``display_url`` is the only way a configured or received address is printed: scheme, host, port and path, never
userinfo, query or fragment. ``scrub`` is the single filter every message that leaves the client passes through. It is
a literal replacement of the secret pieces this process knows (the password, the userinfo and the query string of the
configured address, in raw, percent-encoded and percent-decoded spelling), plus one generic rule for a bare
``user:password@`` in front of a host. It never parses URL grammar out of free text. Neither function raises: a
redaction that fails yields a fixed safe text and never changes an exit code or an error class.
"""

import functools
import re
import urllib.parse
from typing import Any, Dict, FrozenSet, Optional, Set, Tuple

import requests

INVALID_URL = "<invalid url>"
WITHHELD = "<message withheld: it could not be scrubbed>"
_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
# RFC 3986 userinfo: unreserved, pct-encoded and sub-delims (apostrophe included); the value may hold ':' too.
_USERINFO_CHAR = r"(?:[A-Za-z0-9\-._~!$&'()*+,;=]|%[0-9A-Fa-f]{2})"
# Only where an authority starts: after '//', or standing alone (start of text, after whitespace, a quote or a
# bracket), never inside a path.
_BARE_USERINFO = re.compile(
    rf"(?:(?<![^\s'\"(<\[])(?P<slashes>//)?|(?<=://))(?!'){_USERINFO_CHAR}+:(?:{_USERINFO_CHAR}|:)*@(?=[A-Za-z0-9\[])")
_PCT = re.compile(r"(%[0-9A-Fa-f]{2})")
# (configured address, password) pairs of this process: registered when a client or a config is built, so that the
# top-level handler can scrub an error raised before any client exists.
_registered: Set[Tuple[str, str]] = set()


def display_url(url: Any, host_first: bool = True) -> str:
    """The address without userinfo, query and fragment. Never raises: ``<invalid url>`` when nothing can be shown.

    A configured address (``host_first``) without ``//`` is read as a host (``odoo.example:8069/path``) and stays
    one. A received address (a redirect's Location) is a URL reference: a relative target stays relative."""
    try:
        text = str(url).strip()
        prefix = ""
        match = _SCHEME.match(text)
        if match:
            prefix = match.group(0)
        elif text.startswith("//"):
            prefix = "//"
        elif host_first and not text.startswith("/"):
            text = "//" + text
        parts = urllib.parse.urlsplit(text)
        if parts.netloc:
            shown = f"{prefix}{parts.netloc.rpartition('@')[2]}{parts.path}"
        else:
            shown = (f"{parts.scheme}:{parts.path}" if parts.scheme else parts.path) if parts.path else ""
        return shown if shown and shown != prefix else INVALID_URL
    except Exception:
        return INVALID_URL


def shown_url(url: Any, password: Optional[str] = None) -> str:
    """A configured address as it may be displayed: ``display_url`` through the full scrubber (the password and every
    configured query value are masked wherever they appear in it, the path included)."""
    return scrub(display_url(url), url if isinstance(url, str) else None, password)


@functools.lru_cache(maxsize=256)
def _spellings(value: str) -> FrozenSet[str]:
    """A value as given, percent-decoded and percent-encoded. A spelling that cannot be built is skipped."""
    out = {value}
    for make in (urllib.parse.unquote, urllib.parse.unquote_plus,
                 lambda v: urllib.parse.quote(v, safe="", errors="surrogatepass"),
                 lambda v: urllib.parse.quote(v, safe="/:@=&", errors="surrogatepass"),
                 lambda v: urllib.parse.quote_plus(v, safe="", errors="surrogatepass"),
                 requests.utils.requote_uri):
        try:
            out.add(make(value))
        except Exception:
            pass
    return frozenset(s for s in out if s)


@functools.lru_cache(maxsize=32)
def _url_pieces(url: str) -> Tuple[Tuple[str, str], ...]:
    """{literal: replacement} for one configured address, by plain string work (no parser to disagree or raise)."""
    url = url.strip()
    rest, _, fragment = url.partition("#")
    rest, _, query = rest.partition("?")
    authority = rest.partition("://")[2].partition("/")[0] if "://" in rest else ""
    userinfo = authority.rpartition("@")[0] if "@" in authority else ""
    pieces: Dict[str, str] = {}
    shown = display_url(url)
    for base in {url, url.rstrip("/")}:
        for form in _spellings(base):
            pieces[form] = shown
        try:  # how requests and urllib3 print it (percent-escapes normalised)
            for suffix in ("", "/jsonrpc"):
                prepared_url = requests.Request("POST", base + suffix).prepare().url
                pieces[prepared_url] = shown
                prepared = urllib.parse.urlsplit(prepared_url)
                for part in (prepared.query, prepared.fragment):
                    if part:
                        pieces[part] = "<redacted>"
        except Exception:
            pass
    # the query whole and each parameter VALUE alone (a server echo may reorder or drop parameters); a value shorter
    # than 4 characters is not masked on its own, it would cut ordinary words
    values = [pair.partition("=")[2] for pair in query.split("&")]
    for value, replacement in ((userinfo, "***"), (userinfo.partition(":")[2], "***"), (query, "<redacted>"),
                               (fragment, "<redacted>"), *((v, "<redacted>") for v in values if len(v) >= 4)):
        for form in _spellings(value):
            pieces[form] = replacement
    return tuple(pieces.items())


_SPACE_FORMS = r"(?:\+|%20|%2[Bb]| )"


def _value_pattern(value: str) -> str:
    """A regex for one query value in every spelling: '+', '%20', '%2B' and a space stand for each other, percent
    escapes match in either case."""
    alternatives = []
    for form in sorted(_spellings(value), key=len, reverse=True):
        tokens = re.split(r"(\+|%20|%2[Bb]| )", form)
        alternatives.append("".join(_SPACE_FORMS if i % 2 else _pct_insensitive(t).pattern for i, t in enumerate(tokens) if t))
    return "(?:" + "|".join(alternatives) + ")"


@functools.lru_cache(maxsize=32)
def _query_patterns(url: str) -> Tuple["re.Pattern[str]", ...]:
    """One pattern per ``name=value`` of the configured query: the value is masked after its name, whatever its length
    and spelling, whichever other parameters are present."""
    query = url.strip().partition("#")[0].partition("?")[2]
    patterns = []
    for pair in query.split("&"):
        name, eq, value = pair.partition("=")
        if eq and name and value:
            names = "|".join(_pct_insensitive(n).pattern for n in sorted(_spellings(name), key=len, reverse=True))
            patterns.append(re.compile(rf"(?P<name>{names})=(?:{_value_pattern(value)})"))
    return tuple(patterns)


@functools.lru_cache(maxsize=256)
def _pct_insensitive(literal: str) -> "re.Pattern[str]":
    """The literal as a pattern in which the hex digits of every percent escape match in either case."""
    parts = _PCT.split(literal)
    return re.compile("".join(
        "%" + "".join(f"[{c.lower()}{c.upper()}]" if c.isalpha() else c for c in part[1:]) if i % 2 else re.escape(part)
        for i, part in enumerate(parts)))


def register(url: Optional[str], password: Optional[str]) -> None:
    """Remember a configured address and password for ``scrub``."""
    try:
        url = url.strip() if isinstance(url, str) else ""
        password = password if isinstance(password, str) else ""
        if url or password:
            _registered.add((url, password))
    except Exception:
        pass


def scrub(text: Any, url: Optional[str] = None, password: Optional[str] = None) -> str:
    """A message without the known secret pieces. Never raises: a failure yields a fixed safe text.

    Applies to the pairs registered by this process plus an explicit ``url``/``password``."""
    try:
        return _scrub(str(text), url, password)
    except Exception:
        return WITHHELD


def _scrub(text: str, url: Optional[str], password: Optional[str]) -> str:
    if not text:
        return text
    pairs = set(_registered)
    if url or password:
        pairs.add((url or "", password or ""))
    pieces: Dict[str, str] = {}
    for configured, secret in pairs:
        if configured:
            try:
                pieces.update(_url_pieces(configured))
            except Exception:
                pass
        if secret:
            for form in _spellings(secret):
                pieces[form] = "***"
    # longest first across every pair, so a short secret never cuts a longer one in pieces
    for literal in sorted(pieces, key=len, reverse=True):
        if _PCT.search(literal):  # percent escapes are case-insensitive: %2f is %2F
            text = _pct_insensitive(literal).sub(lambda _: pieces[literal], text)
        else:
            text = text.replace(literal, pieces[literal])
    for configured, _ in pairs:
        for pattern in _query_patterns(configured) if configured else ():
            text = pattern.sub(lambda m: f"{m.group('name')}=<redacted>", text)
    return _BARE_USERINFO.sub(lambda m: (m.group("slashes") or "") + "***@", text)
