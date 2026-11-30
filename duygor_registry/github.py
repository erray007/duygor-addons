"""Minimal GitHub REST client (urllib, standard library only) used by the registry.

Tests use an in-memory fake with the same methods; nothing here runs without a real network call.
"""

import http.client
import json
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

API = "https://api.github.com"
API_VERSION = "2022-11-28"
TIMEOUT = 30
CHUNK = 64 * 1024
# API answers are small JSON documents; this only bounds a misbehaving server.
MAX_API_BYTES = 8 * 1024 * 1024
# The releases list is read page by page; past this many pages the oldest releases are not counted.
RELEASES_PER_PAGE = 100
MAX_RELEASE_PAGES = 20
# Waits before the retries of a transient failure. After one call gave up, later calls of the same
# client try once only, so an outage costs at most one round of waits and the job timeout stays far.
RETRY_DELAYS = (2, 5, 10)
# A longer wait GitHub asks for (Retry-After, rate limit reset) is not waited out: the call gives up.
MAX_RETRY_WAIT = 30
# Methods whose repetition has no visible effect; others are retried only when GitHub never got them.
_IDEMPOTENT = frozenset(("GET", "HEAD", "PUT", "PATCH", "DELETE"))
DEFAULT_REPO = "erray007/duygor-addons"
USER_AGENT = "duygor-registry"

_OWNER = r"[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}"
_NAME = r"[A-Za-z0-9._-]{1,100}"
_REPO = re.compile("(" + _OWNER + ")/(" + _NAME + ")")
_RELEASE_PATH = re.compile("/(" + _OWNER + ")/(" + _NAME + ")/releases/tag/(.+)")
# Every failure of a connection or a read: URLError and timeouts are OSError, IncompleteRead,
# BadStatusLine and LineTooLong are HTTPException, a malformed URL is ValueError.
_NETWORK_ERRORS = (OSError, http.client.HTTPException, ValueError)
# What a JSON answer of an unexpected shape raises while it is mapped.
_SHAPE_ERRORS = (KeyError, TypeError, ValueError, AttributeError, IndexError)


class GitHubError(Exception):
    """status 0 is a failure without an HTTP answer.

    transient: GitHub's own momentary trouble (5xx, 429, a rate-limited 403, a failed connection or read),
    worth retrying; anything else is an answer that a retry would not change. unsent: the request
    certainly never reached GitHub (refused connection, unknown host). retry_after: seconds GitHub asked
    to wait, when it said so.
    """

    def __init__(self, status, message, transient=False, unsent=False, retry_after=None):
        super().__init__("GitHub %s: %s" % (status, message))
        self.status = status
        self.transient = transient
        self.unsent = unsent
        self.retry_after = retry_after


class DownloadTooLarge(GitHubError):
    def __init__(self, url):
        super().__init__(413, "download exceeds the size limit: " + url)


@dataclass(frozen=True)
class Asset:
    id: int
    name: str
    size: int
    updated_at: str
    url: str
    download_count: int = 0


@dataclass(frozen=True)
class Release:
    repo: str
    tag: str
    draft: bool
    prerelease: bool
    body: str
    assets: list = field(default_factory=list)
    published_at: str = ""


@dataclass(frozen=True)
class Repo:
    owner_id: int
    owner_login: str
    owner_type: str
    full_name: str = ""


def check_repo(repo):
    """Validates an owner/name pair; returns it unchanged or raises ValueError."""
    if not isinstance(repo, str):
        raise ValueError("Invalid repository")
    m = _REPO.fullmatch(repo)
    if m is None or m.group(2) in (".", ".."):
        raise ValueError("Invalid repository: " + repo)
    return repo


def parse_release_url(url):
    """https://github.com/<owner>/<repo>/releases/tag/<tag> -> ("owner/repo", tag); ValueError otherwise."""
    if not isinstance(url, str):
        raise ValueError("Invalid release URL")
    parts = urllib.parse.urlsplit(url.strip())
    if parts.scheme.lower() != "https" or parts.netloc.lower() != "github.com" or parts.query or parts.fragment:
        raise ValueError("Not a GitHub release URL: " + url)
    m = _RELEASE_PATH.fullmatch(parts.path)
    if m is None or m.group(2) in (".", ".."):
        raise ValueError("Not a GitHub release URL: " + url)
    # Git ref names never end with "/", so a trailing slash is only URL noise.
    tag = urllib.parse.unquote(m.group(3)).rstrip("/")
    if not tag or any(ord(c) < 32 or ord(c) == 127 for c in tag) or any(part in ("", ".", "..") for part in tag.split("/")):
        raise ValueError("Invalid release tag: " + url)
    return m.group(1) + "/" + m.group(2), tag


def read_limited(stream, max_bytes):
    """Reads a stream fully, raising DownloadTooLarge as soon as more than max_bytes arrive."""
    chunks = []
    total = 0
    while True:
        chunk = stream.read(CHUNK)
        if not chunk:
            return b"".join(chunks)
        total += len(chunk)
        if total > max_bytes:
            raise DownloadTooLarge(getattr(stream, "url", "") or "")
        chunks.append(chunk)


class _HttpsRedirect(urllib.request.HTTPRedirectHandler):
    """Follows redirects only to https and never carries the token to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlsplit(newurl).scheme.lower() != "https":
            raise urllib.error.HTTPError(newurl, code, "redirect to a non-https URL", headers, fp)
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and urllib.parse.urlsplit(newurl).hostname != urllib.parse.urlsplit(req.full_url).hostname:
            new.remove_header("Authorization")
        return new


def _shape_error(what):
    return GitHubError(0, "unexpected API answer for " + what)


def is_transient_status(status, headers=None, text=""):
    """5xx, 429 and a rate-limited 403 are GitHub's own momentary trouble; every other status is a real answer."""
    if status == 429 or 500 <= status <= 599:
        return True
    if status != 403:
        return False
    headers = headers or {}
    return headers.get("Retry-After") is not None or headers.get("X-RateLimit-Remaining") == "0" or "rate limit" in text.lower()


def _retry_after(headers):
    """Seconds GitHub asked to wait (Retry-After, or the reset of an exhausted rate limit); None when it did not say."""
    headers = headers or {}
    value = str(headers.get("Retry-After") or "")
    if value.isdigit():
        return int(value)
    reset = str(headers.get("X-RateLimit-Reset") or "")
    if headers.get("X-RateLimit-Remaining") == "0" and reset.isdigit():
        return max(int(reset) - int(time.time()), 0)
    return None


def _http_error(e):
    # Only a 403 needs its body: a secondary rate limit says so there and nowhere else.
    text = ""
    if e.code == 403:
        try:
            text = e.read(4096).decode("utf-8", "replace")
        except _NETWORK_ERRORS:
            pass
    transient = is_transient_status(e.code, e.headers, "%s %s" % (e.reason, text))
    return GitHubError(e.code, e.reason, transient, False, _retry_after(e.headers) if transient else None)


def _network_error(e):
    """A failed connection or read is transient; a malformed URL (ValueError) is not."""
    reason = e.reason if isinstance(e, urllib.error.URLError) else e
    unsent = isinstance(reason, (ConnectionRefusedError, socket.gaierror))
    return GitHubError(0, "%s: %s" % (type(e).__name__, e), not isinstance(e, ValueError), unsent)


def _count(value):
    """A download count; anything but a non-negative integer counts as 0, so it never fails a release."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _asset(obj):
    try:
        return Asset(int(obj["id"]), str(obj["name"]), int(obj["size"]), str(obj.get("updated_at") or ""), str(obj.get("browser_download_url") or ""), _count(obj.get("download_count")))
    except _SHAPE_ERRORS:
        raise _shape_error("an asset") from None


def _release(repo, obj):
    try:
        assets = obj.get("assets") or []
        if not isinstance(assets, list):
            raise TypeError("assets")
        return Release(repo, str(obj.get("tag_name") or ""), bool(obj.get("draft")), bool(obj.get("prerelease")), str(obj.get("body") or ""), [_asset(a) for a in assets], str(obj.get("published_at") or ""))
    except _SHAPE_ERRORS:
        raise _shape_error("a release of " + repo) from None


def _repo(repo, obj):
    try:
        owner = obj["owner"]
        return Repo(int(owner["id"]), str(owner["login"]), str(owner["type"]), str(obj.get("full_name") or repo))
    except _SHAPE_ERRORS:
        raise _shape_error("the repository " + repo) from None


class GitHub:
    def __init__(self, token=None, repo=None):
        self.token = token if token is not None else os.environ.get("GITHUB_TOKEN", "")
        self.repo = check_repo(repo or os.environ.get("GITHUB_REPOSITORY") or DEFAULT_REPO)
        self._opener = urllib.request.build_opener(_HttpsRedirect())
        # Set once a call gave up on a transient failure: later calls then try only once.
        self.gave_up = False

    def _attempt(self, method, call):
        """call(), retried with RETRY_DELAYS while it fails transiently and repeating it is safe.

        GET-like methods are always safe to repeat. Any other method (POST: an issue, a comment) is repeated
        only when GitHub certainly did not act on it: the connection never opened, or GitHub refused it for
        a rate limit. A 5xx or a failed read after sending may have been carried out, so it is not repeated.
        """
        delays = () if self.gave_up else RETRY_DELAYS
        for delay in (*delays, None):
            try:
                return call()
            except GitHubError as e:
                if not e.transient:
                    raise
                safe = method in _IDEMPOTENT or e.unsent or e.status in (403, 429)
                wait = None if delay is None or not safe else max(delay, e.retry_after or 0)
                if wait is None or wait > MAX_RETRY_WAIT:
                    self.gave_up = True
                    raise
            time.sleep(wait)

    def headers(self):
        h = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": API_VERSION, "User-Agent": USER_AGENT}
        if self.token:
            h["Authorization"] = "Bearer " + self.token
        return h

    def _open(self, request):
        try:
            return self._opener.open(request, timeout=TIMEOUT)
        except urllib.error.HTTPError as e:
            error = _http_error(e)
            e.close()
            raise error from None
        except _NETWORK_ERRORS as e:
            raise _network_error(e) from None

    def _json(self, method, path, payload=None):
        """The decoded JSON answer (None when it is not JSON); every transport failure is a GitHubError.

        Transient failures are retried (_attempt).
        """
        return self._attempt(method, lambda: self._json_once(method, path, payload))

    def _json_once(self, method, path, payload):
        data = None
        headers = self.headers()
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(API + path, data=data, headers=headers, method=method)
        with self._open(request) as response:
            try:
                raw = read_limited(response, MAX_API_BYTES)
            except DownloadTooLarge:
                raise GitHubError(0, "API answer too large: " + path) from None
            except _NETWORK_ERRORS as e:
                raise _network_error(e) from None
        try:
            return json.loads(raw)
        except (ValueError, RecursionError):
            return None

    def _api(self, method, path, payload=None):
        """A JSON object answer; every failure, including an empty or non-object body, is a GitHubError."""
        obj = self._json(method, path, payload)
        if not isinstance(obj, dict):
            raise GitHubError(0, "API answer is not a JSON object: " + path)
        return obj

    def _api_list(self, path):
        """A JSON array answer of a GET; every failure, including a non-array body, is a GitHubError."""
        obj = self._json("GET", path)
        if not isinstance(obj, list):
            raise GitHubError(0, "API answer is not a JSON array: " + path)
        return obj

    def _optional(self, path):
        try:
            return self._api("GET", path)
        except GitHubError as e:
            if e.status == 404:
                return None
            raise

    def get_release_by_url(self, url):
        repo, tag = parse_release_url(url)
        return _release(repo, self._api("GET", "/repos/%s/releases/tags/%s" % (repo, urllib.parse.quote(tag, safe=""))))

    def latest_release(self, repo):
        obj = self._optional("/repos/%s/releases/latest" % check_repo(repo))
        return None if obj is None else _release(repo, obj)

    def list_releases(self, repo):
        """Every release of the repository, newest first, drafts included when the token may see them.

        Reads at most MAX_RELEASE_PAGES pages; a 404 (the repository is gone) is a GitHubError.
        """
        check_repo(repo)
        found = []
        for page in range(1, MAX_RELEASE_PAGES + 1):
            objs = self._api_list("/repos/%s/releases?per_page=%d&page=%d" % (repo, RELEASES_PER_PAGE, page))
            found += [_release(repo, obj) for obj in objs]
            if len(objs) < RELEASES_PER_PAGE:
                break
        return found

    def get_repo(self, repo):
        return _repo(repo, self._api("GET", "/repos/" + check_repo(repo)))

    def get_asset(self, repo, asset_id):
        obj = self._optional("/repos/%s/releases/assets/%d" % (check_repo(repo), int(asset_id)))
        return None if obj is None else _asset(obj)

    def download(self, url, max_bytes):
        """Public asset download (no token, like the app); follows https redirects, stops past max_bytes."""
        if not isinstance(url, str) or urllib.parse.urlsplit(url).scheme.lower() != "https":
            raise GitHubError(0, "refusing a non-https download: %r" % (url,))
        return self._attempt("GET", lambda: self._download_once(url, max_bytes))

    def _download_once(self, url, max_bytes):
        request = urllib.request.Request(url, headers={"Accept": "application/octet-stream", "User-Agent": USER_AGENT})
        with self._open(request) as response:
            length = response.headers.get("Content-Length")
            if length is not None and length.isdigit() and int(length) > max_bytes:
                raise DownloadTooLarge(url)
            try:
                return read_limited(response, max_bytes)
            except DownloadTooLarge:
                raise DownloadTooLarge(url) from None
            except _NETWORK_ERRORS as e:
                raise _network_error(e) from None

    def comment(self, issue, body):
        self._api("POST", "/repos/%s/issues/%d/comments" % (self.repo, int(issue)), {"body": body})

    def close(self, issue):
        self._api("PATCH", "/repos/%s/issues/%d" % (self.repo, int(issue)), {"state": "closed"})

    def open_issue(self, title, body):
        obj = self._api("POST", "/repos/%s/issues" % self.repo, {"title": title, "body": body})
        try:
            return int(obj["number"])
        except _SHAPE_ERRORS:
            raise _shape_error("a new issue") from None
