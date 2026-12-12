"""One place that decides what of an address or a secret may reach output.

``display_url`` is the only way a configured or received address is printed: scheme, host, port and path, never
userinfo, query or fragment. ``scrub`` is the single filter every message that leaves the client passes through
(error text, ``--json`` details, server error messages): it replaces the configured address in every spelling requests
or urllib3 may print, its secret parts (userinfo, query, fragment) and the password.
"""

import functools
import re
import urllib.parse

import requests
import requests.utils
from typing import Any, List, Optional, Set, Tuple

INVALID_URL = "<invalid url>"
_URL_IN_TEXT = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s'\"<>)\]]+")
# (configured address, password) pairs of this process: registered when a client or a config is built, so that the
# top-level handler can scrub an error raised before any client exists.
_registered: Set[Tuple[str, str]] = set()


def display_url(url: Any) -> str:
    """The address without userinfo, query and fragment. Never raises: ``<invalid url>`` when nothing can be shown."""
    try:
        parts = urllib.parse.urlsplit(str(url).strip())
        if parts.netloc:
            shown = f"{parts.scheme + ':' if parts.scheme else ''}//{parts.netloc.rpartition('@')[2]}{parts.path}"
        else:
            shown = parts.path
        return shown or INVALID_URL
    except Exception:
        return INVALID_URL


@functools.lru_cache(maxsize=None)
def _spellings(value: str) -> frozenset:
    """A value as configured, percent-decoded, and re-encoded the ways requests and urllib3 print it."""
    out = {value, urllib.parse.unquote(value), urllib.parse.unquote_plus(value), urllib.parse.quote(value, safe=""),
           urllib.parse.quote(value, safe="/:@=&")}
    try:
        out.add(requests.utils.requote_uri(value))
    except Exception:
        pass
    return frozenset(s for s in out if s)


def _secret_parts(url: str) -> Tuple[str, str, str]:
    """(userinfo, query, fragment) of a url by plain string work, so a url urlsplit rejects is covered too."""
    rest, _, fragment = url.partition("#")
    rest, _, query = rest.partition("?")
    authority = rest.split("://", 1)[1].split("/", 1)[0] if "://" in rest else ""
    userinfo = authority.rpartition("@")[0] if "@" in authority else ""
    return userinfo, query, fragment


def register(url: Optional[str], password: Optional[str]) -> None:
    """Remember a configured address and password for ``scrub``."""
    url = url.strip() if isinstance(url, str) else ""
    password = password if isinstance(password, str) else ""
    if url or password:
        _registered.add((url, password))


@functools.lru_cache(maxsize=None)
def _variants(url: str) -> Tuple[str, ...]:
    url = url.strip()
    found: Set[str] = set()
    for base in {url, url.rstrip("/")}:
        found |= _spellings(base)
        for suffix in ("", "/jsonrpc"):
            try:
                found.add(requests.Request("POST", base + suffix).prepare().url)
            except Exception:
                pass
    userinfo, query, fragment = _secret_parts(url)
    secrets: Set[str] = set()
    for part in (userinfo, query, fragment):
        if part:
            secrets |= _spellings(part)
    # single parts too (one parameter, one value, user or password alone): only when long enough not to cut words
    pieces = [*userinfo.split(":")] + [piece for pair in query.split("&") for piece in (pair, *pair.partition("=")[::2])]
    for piece in pieces:
        if len(piece) >= 4:
            secrets |= _spellings(piece)
    try:
        prepared = urllib.parse.urlsplit(requests.Request("POST", url.rstrip("/") + "/jsonrpc").prepare().url)
        secrets |= {s for s in (prepared.query, prepared.fragment) if s}
    except Exception:
        pass
    return tuple(sorted(found | secrets, key=len, reverse=True))


def _hide_password(text: str, password: str) -> str:
    for form in sorted(_spellings(password), key=len, reverse=True):
        if len(form) >= 4:
            text = text.replace(form, "***")
        else:  # a short password only where it stands alone, so ordinary words keep their letters
            text = re.sub(rf"(?<![A-Za-z0-9]){re.escape(form)}(?![A-Za-z0-9])", "***", text)
    return text


def scrub(text: Any, url: Optional[str] = None, password: Optional[str] = None) -> str:
    """A message without the configured address's secret parts, the password, or any other URL's userinfo/query.

    Applies to the pairs registered by this process plus an explicit ``url``/``password``."""
    text = str(text)
    if not text:
        return text
    pairs = set(_registered)
    if url or password:
        pairs.add((url or "", password or ""))
    # longest first across every registered pair, so a short secret never cuts a longer one in pieces
    forms = {}
    for configured, _ in pairs:
        if configured:
            shown = display_url(configured)
            forms.update({form: (shown if "://" in form else "<redacted>") for form in _variants(configured)})
    for form in sorted(forms, key=len, reverse=True):
        text = text.replace(form, forms[form])
    for password_ in sorted({p for _, p in pairs if p}, key=len, reverse=True):
        text = _hide_password(text, password_)
    # any other address in the text (a Location, a server message) loses its userinfo and query the same way
    return _URL_IN_TEXT.sub(lambda m: _scrub_found(m.group(0)), text)


def _scrub_found(found: str) -> str:
    core = found.rstrip(".,;:")
    return display_url(core) + found[len(core):]
