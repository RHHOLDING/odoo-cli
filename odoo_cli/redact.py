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
_BARE_USERINFO = re.compile(r"[^\s@/'\"<>]+:[^\s@/'\"<>]*@(?=[A-Za-z0-9\[])")
# (configured address, password) pairs of this process: registered when a client or a config is built, so that the
# top-level handler can scrub an error raised before any client exists.
_registered: Set[Tuple[str, str]] = set()


def display_url(url: Any) -> str:
    """The address without userinfo, query and fragment. Never raises: ``<invalid url>`` when nothing can be shown.

    A value without ``//`` is read as a host (``odoo.example:8069/path``) and stays one."""
    try:
        text = str(url).strip()
        prefix = ""
        match = _SCHEME.match(text)
        if match:
            prefix = match.group(0)
        elif text.startswith("//"):
            prefix = "//"
        elif not text.startswith("/"):
            text = "//" + text
        parts = urllib.parse.urlsplit(text)
        if parts.netloc:
            shown = f"{prefix}{parts.netloc.rpartition('@')[2]}{parts.path}"
        else:
            shown = parts.path
        return shown if shown and shown != prefix else INVALID_URL
    except Exception:
        return INVALID_URL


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
    for value, replacement in ((userinfo, "***"), (userinfo.partition(":")[2], "***"), (query, "<redacted>"),
                               (fragment, "<redacted>")):
        for form in _spellings(value):
            pieces[form] = replacement
    return tuple(pieces.items())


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
        text = text.replace(literal, pieces[literal])
    return _BARE_USERINFO.sub("***@", text)
