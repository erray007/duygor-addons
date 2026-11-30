"""Transient GitHub failures: classification, retries, no duplicated issues or comments, and how a step ends."""

import email.message
import io
import json
import socket
import subprocess
import urllib.error

import pytest

import ghcli
import open_issues
import process_issue
import sweep_issues
from duygor_registry import github
from duygor_registry.github import GitHubError


def _headers(**values):
    msg = email.message.Message()
    for name, value in values.items():
        msg[name.replace("_", "-")] = value
    return msg


def _http(code, body=b"", **headers):
    return urllib.error.HTTPError("https://api.github.com/x", code, "reason %d" % code, _headers(**headers), io.BytesIO(body))


class _Body:
    def __init__(self, data):
        self.data = data
        self.headers = {}

    def read(self, n=-1):
        data, self.data = self.data, b""
        return data

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _Seq:
    """An opener answering each request with the next item: an exception to raise or bytes to return."""

    def __init__(self, *items):
        self.items = list(items)
        self.requests = []

    def open(self, request, timeout=None):
        self.requests.append(request.get_method())
        item = self.items.pop(0)
        if isinstance(item, BaseException):
            raise item
        return _Body(item)


def _client(*items):
    client = github.GitHub(token="t", repo="erray007/duygor-addons")
    client._opener = _Seq(*items)
    return client


# Classification of API answers

@pytest.mark.parametrize("status,headers,text", [(500, {}, ""), (502, {}, ""), (503, {}, ""), (504, {}, ""), (429, {}, ""), (403, {"Retry-After": "5"}, ""), (403, {"X-RateLimit-Remaining": "0"}, ""), (403, {}, "You have exceeded a secondary rate limit")])
def test_transient_statuses(status, headers, text):
    assert github.is_transient_status(status, headers, text)


@pytest.mark.parametrize("status,headers,text", [(400, {}, ""), (401, {}, ""), (403, {}, "Resource not accessible by integration"), (403, {"X-RateLimit-Remaining": "12"}, ""), (404, {}, ""), (410, {}, ""), (422, {}, "Validation Failed")])
def test_permanent_statuses(status, headers, text):
    assert not github.is_transient_status(status, headers, text)


def test_client_errors_are_classified():
    for item, transient, unsent in [(_http(502), True, False), (_http(404), False, False), (_http(403, b'{"message": "You have exceeded a secondary rate limit"}'), True, False), (_http(403, b'{"message": "Must have admin rights"}'), False, False), (ConnectionResetError("reset"), True, False), (TimeoutError("slow"), True, False), (urllib.error.URLError(ConnectionRefusedError("refused")), True, True), (urllib.error.URLError(socket.gaierror("no host")), True, True), (ValueError("unknown url type"), False, False)]:
        client = _client(item)
        client.gave_up = True
        with pytest.raises(GitHubError) as caught:
            client.get_repo("a/b")
        assert (caught.value.transient, caught.value.unsent) == (transient, unsent), item
    # Answers that arrived but make no sense are not GitHub's momentary trouble.
    for body in [b"[1]", b"{bad", b""]:
        with pytest.raises(GitHubError) as caught:
            _client(body).get_repo("a/b")
        assert not caught.value.transient


# Retries of the API client

def test_get_is_retried_with_backoff(sleeps):
    client = _client(_http(502), ConnectionResetError("reset"), b'{"owner": {"id": 1, "login": "a", "type": "User"}}')
    assert client.get_repo("a/b").owner_id == 1
    assert sleeps == [2, 5] and not client.gave_up


def test_give_up_then_single_attempts(sleeps):
    client = _client(*[_http(503)] * 4)
    with pytest.raises(GitHubError) as caught:
        client.get_repo("a/b")
    assert caught.value.transient and sleeps == [2, 5, 10] and len(client._opener.requests) == 4 and client.gave_up
    client._opener = _Seq(_http(503))
    with pytest.raises(GitHubError):
        client.get_repo("a/b")
    assert sleeps == [2, 5, 10] and len(client._opener.requests) == 1


def test_permanent_errors_are_not_retried(sleeps):
    for item in [_http(404), _http(422), _http(403, b"forbidden")]:
        client = _client(item)
        with pytest.raises(GitHubError):
            client._api("GET", "/x")
        assert len(client._opener.requests) == 1
    assert sleeps == []


def test_rate_limit_waits_as_asked_but_not_too_long(sleeps):
    client = _client(_http(429, Retry_After="7"), b"{}")
    assert client._api("GET", "/x") == {}
    assert sleeps == [7]
    client = _client(_http(403, Retry_After="3600"))
    with pytest.raises(GitHubError):
        client._api("GET", "/x")
    assert sleeps == [7] and len(client._opener.requests) == 1


def test_post_is_never_repeated_when_github_may_have_acted(sleeps):
    for item in [_http(502), ConnectionResetError("reset"), TimeoutError("slow")]:
        client = _client(item, b'{"number": 5}')
        with pytest.raises(GitHubError):
            client.open_issue("t", "b")
        assert client._opener.requests == ["POST"]
    assert sleeps == []


def test_post_is_repeated_when_github_certainly_did_not_act(sleeps):
    for item in [urllib.error.URLError(ConnectionRefusedError("refused")), _http(429), _http(403, b"API rate limit exceeded")]:
        client = _client(item, b'{"number": 5}')
        assert client.open_issue("t", "b") == 5
        assert client._opener.requests == ["POST", "POST"]
    assert sleeps == [2, 2, 2]


def test_download_is_retried(sleeps):
    client = _client(_http(502), b"data")
    assert client.download("https://github.com/a/b/releases/download/v1/x.dgp", 10) == b"data"
    assert sleeps == [2]
    client = _client(b"x" * 11)
    with pytest.raises(github.DownloadTooLarge):
        client.download("https://github.com/a/b/releases/download/v1/x.dgp", 10)
    assert len(client._opener.requests) == 1


# The gh CLI

class FakeGh:
    """Stands in for subprocess.run of `gh`: handler(args) -> (returncode, stdout, stderr); records every call."""

    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def __call__(self, args, capture_output=True, text=True, timeout=None, **kw):
        self.calls.append(list(args))
        code, out, err = self.handler(list(args))
        return subprocess.CompletedProcess(args, code, out, err)


@pytest.fixture
def fake_gh(monkeypatch):
    def install(handler):
        fake = FakeGh(handler)
        monkeypatch.setattr(subprocess, "run", fake)
        return fake
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    return install


@pytest.mark.parametrize("stderr", ["HTTP 502: Bad Gateway (https://api.github.com/repos/o/r/labels)", "HTTP 503: Service Unavailable", "HTTP 429: Too Many Requests", "HTTP 403: API rate limit exceeded for installation ID 1", "You have exceeded a secondary rate limit", "was submitted too quickly", "error connecting to api.github.com", "Post \"https://api.github.com/graphql\": dial tcp 140.82.112.6:443: i/o timeout", "read: connection reset by peer", "net/http: TLS handshake timeout", "GraphQL: Something went wrong while executing your query. This may be the result of a timeout"])
def test_gh_transient_errors(stderr):
    assert ghcli.is_transient(stderr)


@pytest.mark.parametrize("stderr", ["HTTP 404: Not Found (https://api.github.com/repos/o/r/issues/9)", "HTTP 422: Validation Failed", "HTTP 403: Resource not accessible by integration", "HTTP 401: Bad credentials", "unknown flag: --bogus", "", None])
def test_gh_permanent_errors(stderr):
    assert not ghcli.is_transient(stderr)


def test_gh_retries_then_succeeds(fake_gh, sleeps):
    answers = [(1, "", "HTTP 502: Bad Gateway"), (1, "", "error connecting to api.github.com"), (0, "ok", "")]
    fake = fake_gh(lambda args: answers.pop(0))
    assert ghcli.run(["gh", "label", "create", "x"]).stdout == "ok"
    assert len(fake.calls) == 3 and sleeps == [2, 5]


def test_gh_gives_up_then_tries_once(fake_gh, sleeps):
    fake = fake_gh(lambda args: (1, "", "HTTP 503: Service Unavailable"))
    with pytest.raises(ghcli.Transient):
        ghcli.run(["gh", "label", "create", "x"])
    assert len(fake.calls) == 4 and sleeps == [2, 5, 10]
    result = ghcli.run(["gh", "api", "x"], check=False)
    assert result.returncode == 1 and len(fake.calls) == 5 and sleeps == [2, 5, 10]


def test_gh_permanent_failure_is_not_retried(fake_gh, sleeps):
    fake = fake_gh(lambda args: (1, "", "HTTP 422: Validation Failed"))
    with pytest.raises(subprocess.CalledProcessError) as caught:
        ghcli.run(["gh", "label", "create", "x"])
    assert not isinstance(caught.value, ghcli.Transient) and len(fake.calls) == 1 and sleeps == []


def test_gh_timeout_is_transient(monkeypatch, sleeps):
    def hang(args, **kw):
        raise subprocess.TimeoutExpired(args, kw.get("timeout"))
    monkeypatch.setattr(subprocess, "run", hang)
    with pytest.raises(ghcli.Transient):
        ghcli.run(["gh", "api", "x"])


def test_gh_label_removal_error_keeps_its_kind(fake_gh):
    fake_gh(lambda args: (1, "", "HTTP 502: Bad Gateway"))
    with pytest.raises(ghcli.Transient):
        process_issue.remove_label(5, "onaylandi")
    ghcli.reset()
    fake_gh(lambda args: (1, "", "HTTP 403: Resource not accessible by integration"))
    with pytest.raises(RuntimeError):
        process_issue.remove_label(5, "onaylandi")


class Issues:
    """A GitHub whose issue creation and comments fail with a 502 after (or before) taking effect."""

    def __init__(self, acts):
        self.acts = acts
        self.created = []
        self.comments = []

    def __call__(self, args):
        if args[1:3] == ["issue", "create"]:
            title = next(a for a in args if a.startswith("--title="))[len("--title="):]
            if self.acts:
                self.created.append(title)
            return 1, "", "HTTP 502: Bad Gateway"
        if args[1:3] == ["issue", "comment"]:
            with open(args[args.index("--body-file") + 1], encoding="utf-8") as f:
                body = f.read()
            if self.acts:
                self.comments.append(body)
            return 1, "", "HTTP 502: Bad Gateway"
        if args[1] == "api" and "/issues?state=all" in args[3]:
            return 0, "".join(json.dumps(t) + "\n" for t in self.created), ""
        if args[1] == "api" and args[3].startswith("repos/o/r/issues/5/comments"):
            return 0, "".join(json.dumps(b.replace("\n", "\r\n")) + "\n" for b in self.comments), ""
        raise AssertionError(args)


def _scan_file(tmp_path, titles):
    path = tmp_path / "scan.json"
    path.write_text(json.dumps([{"title": t, "body": "b"} for t in titles]), encoding="utf-8")
    return str(path)


def test_issue_created_despite_an_error_is_not_created_again(fake_gh, tmp_path, monkeypatch, capsys):
    output = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    issues = Issues(acts=True)
    fake = fake_gh(issues)
    assert open_issues.main(_scan_file(tmp_path, ["demo 2.0 rejected"])) == 0
    assert issues.created == ["demo 2.0 rejected"]
    assert sum(c[1:3] == ["issue", "create"] for c in fake.calls) == 1
    assert not output.exists()


def test_issue_not_created_is_retried_then_drops_the_state(fake_gh, tmp_path, monkeypatch, capsys):
    output = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    issues = Issues(acts=False)
    fake = fake_gh(issues)
    # Not a scheduled run: the give-up stays red, and the scan state is dropped either way.
    assert open_issues.main(_scan_file(tmp_path, ["demo 2.0 rejected"])) == 1
    assert sum(c[1:3] == ["issue", "create"] for c in fake.calls) == 4
    assert output.read_text(encoding="utf-8") == "incomplete=true\n"
    assert "::error::" in capsys.readouterr().out


def test_comment_posted_despite_an_error_is_not_posted_again(fake_gh):
    issues = Issues(acts=True)
    fake = fake_gh(issues)
    process_issue.comment_from_file(5, "line one\nline two")
    assert len(issues.comments) == 1 and sum(c[1:3] == ["issue", "comment"] for c in fake.calls) == 1
    # A comment that did not appear is posted again.
    issues = Issues(acts=False)
    fake = fake_gh(issues)
    with pytest.raises(ghcli.Transient):
        process_issue.comment_from_file(5, "text")
    assert sum(c[1:3] == ["issue", "comment"] for c in fake.calls) == 4


def test_unverifiable_call_is_not_repeated(fake_gh):
    fake = fake_gh(lambda args: (1, "", "HTTP 502: Bad Gateway"))

    def broken():
        raise RuntimeError("cannot tell")

    with pytest.raises(ghcli.Transient):
        ghcli.run(["gh", "issue", "create"], done=broken)
    assert len(fake.calls) == 1


# How a step ends

class History:
    """`gh run list` and the annotations of earlier runs; anything else fails transiently."""

    def __init__(self, runs, annotated=(), broken=False):
        self.runs = runs
        self.annotated = set(annotated)
        self.broken = broken

    def __call__(self, args):
        if self.broken:
            return 1, "", "HTTP 502: Bad Gateway"
        if args[1:3] == ["run", "list"]:
            assert args[args.index("--event") + 1] == "schedule" and args[args.index("--branch") + 1] == "main"
            return 0, json.dumps(self.runs), ""
        if args[1] == "api" and "/jobs" in args[3]:
            run_id = int(args[3].split("/")[5])
            return 0, "%d\n" % (run_id * 10), ""
        if args[1] == "api" and "/annotations" in args[3]:
            check_run = int(args[3].split("/")[4])
            return 0, ghcli.GIVE_UP_TITLE + "\n" if check_run // 10 in self.annotated else "other\n", ""
        return 1, "", "HTTP 503: Service Unavailable"


def _run(run_id, conclusion, status="completed"):
    return {"databaseId": run_id, "status": status, "conclusion": conclusion}


@pytest.fixture
def scheduled(monkeypatch):
    monkeypatch.setenv("GITHUB_EVENT_NAME", "schedule")
    monkeypatch.setenv("GITHUB_RUN_ID", "9")
    monkeypatch.setenv("GITHUB_WORKFLOW_REF", "o/r/.github/workflows/scan.yml@refs/heads/main")


def _give_up():
    ghcli.note(ghcli.Transient(1, ["gh"], "", "HTTP 502: Bad Gateway"))


@pytest.mark.parametrize("runs,annotated,code", [
    ([_run(9, "", "in_progress"), _run(8, "success"), _run(7, "success")], (), 0),
    ([_run(8, "failure"), _run(7, "success")], (), 0),
    ([_run(8, "success"), _run(7, "failure")], (), 0),
    ([_run(8, "failure")], (), 0),
    ([_run(9, "", "in_progress"), _run(8, "failure"), _run(7, "failure")], (), 1),
    ([_run(8, "success"), _run(7, "failure")], (8,), 1),
    ([_run(8, "success"), _run(7, "success")], (8, 7), 1),
    ([_run(8, "success"), _run(7, "success")], (8,), 0),
    ([_run(8, "failure"), _run(6, "cancelled"), _run(5, "skipped"), _run(4, "failure")], (), 1),
    ([_run(8, "failure"), _run(6, "cancelled"), _run(4, "success")], (), 0),
])
def test_third_bad_scheduled_run_in_a_row_fails(fake_gh, scheduled, capsys, runs, annotated, code):
    fake_gh(History(runs, annotated))
    _give_up()
    assert ghcli.exit_code(1) == code
    out = capsys.readouterr().out
    if code:
        assert "::error::" in out and "third scheduled run in a row" in out
    else:
        assert out.startswith("::warning title=%s::" % ghcli.GIVE_UP_TITLE) and "HTTP 502" in out


def test_exit_codes_without_a_give_up(fake_gh, scheduled, capsys):
    fake = fake_gh(History([]))
    assert ghcli.exit_code(0) == 0
    # Failures the script did not classify, and any permanent one, stay red without asking anything.
    assert ghcli.exit_code(1) == 1
    _give_up()
    ghcli.note(RuntimeError("a bug"))
    assert ghcli.exit_code(2) == 1
    assert fake.calls == [] and capsys.readouterr().out == ""


def test_give_up_outside_a_scheduled_run_is_red(fake_gh, monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_EVENT_NAME", "issues")
    fake = fake_gh(History([_run(8, "success"), _run(7, "success")]))
    _give_up()
    assert ghcli.exit_code(1) == 1 and fake.calls == []
    assert capsys.readouterr().out.startswith("::error::")


def test_give_up_with_unreadable_history_is_red(fake_gh, scheduled, capsys):
    fake_gh(History([], broken=True))
    _give_up()
    assert ghcli.exit_code(1) == 1
    assert "could not be checked" in capsys.readouterr().out


def test_annotation_text_is_escaped(fake_gh, scheduled, capsys):
    fake_gh(History([]))
    ghcli.note(ghcli.Transient(1, ["gh"], "", "HTTP 502: 100%\nBad Gateway"))
    assert ghcli.exit_code(1) == 0
    out = capsys.readouterr().out
    assert out.count("\n") == 1 and "100%25%0ABad Gateway" in out


def test_sweep_label_glitch_ends_green_in_a_scheduled_run(fake_gh, scheduled, capsys, sleeps):
    history = History([_run(8, "success"), _run(7, "success")])

    def handler(args):
        if args[1:3] == ["label", "create"]:
            return 1, "", "HTTP 502: Bad Gateway"
        return history(args)

    fake = fake_gh(handler)
    assert sweep_issues.main() == 0
    assert sum(c[1:3] == ["label", "create"] for c in fake.calls) == 4 and sleeps == [2, 5, 10]
    assert "::warning title=transient-giveup::" in capsys.readouterr().out


def test_sweep_permanent_failure_stays_red(fake_gh, scheduled):
    fake_gh(lambda args: (1, "", "HTTP 403: Resource not accessible by integration"))
    assert sweep_issues.main() == 1
