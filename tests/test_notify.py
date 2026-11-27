"""The maintainers are told of a submission awaiting approval, a publication and a failed deploy."""

import json
import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".github", "scripts"))
import process_issue  # noqa: E402


class FakeGh:
    """Answers `gh api user/<id>` from a table and records every other call."""

    def __init__(self, logins):
        self.logins = logins
        self.calls = []

    def __call__(self, *args, check=True):
        self.calls.append(args)
        if args[:1] == ("api",) and args[1].startswith("user/"):
            login = self.logins.get(int(args[1].split("/")[1]))
            return subprocess.CompletedProcess(args, 0 if login else 1, (login or "") + "\n", "" if login else "HTTP 404")
        return subprocess.CompletedProcess(args, 0, "", "")


@pytest.fixture
def config(tmp_path):
    def write(data):
        path = tmp_path / "config.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return str(path)
    return write


def test_maintainers_are_named_by_login(monkeypatch, config):
    monkeypatch.setattr(process_issue, "gh", FakeGh({161474134: "erray007", 7: "second"}))
    assert process_issue.maintainer_logins(config({"maintainers": [161474134, 7]})) == ["erray007", "second"]


def test_an_unknown_or_malformed_maintainer_is_left_out(monkeypatch, config, tmp_path):
    monkeypatch.setattr(process_issue, "gh", FakeGh({161474134: "erray007"}))
    assert process_issue.maintainer_logins(config({"maintainers": [161474134, 99, "x", True, 161474134]})) == ["erray007"]
    assert process_issue.maintainer_logins(config({})) == []
    assert process_issue.maintainer_logins(str(tmp_path / "missing.json")) == []
    broken = tmp_path / "broken.json"
    broken.write_text("{", encoding="utf-8")
    assert process_issue.maintainer_logins(str(broken)) == []


def test_the_cc_line_mentions_every_maintainer():
    assert process_issue.cc_line(["erray007", "second"], "onayınızı bekliyor", "awaits your approval") == \
        "\n\ncc @erray007 @second: onayınızı bekliyor / awaits your approval"
    assert process_issue.cc_line([], "x", "y") == ""


def test_the_issue_is_assigned_to_the_maintainers(monkeypatch):
    monkeypatch.setenv("GITHUB_REPOSITORY", "erray007/duygor-addons")
    fake = FakeGh({})
    monkeypatch.setattr(process_issue, "gh", fake)
    process_issue.assign(6, ["erray007", "second"])
    assert fake.calls == [("issue", "edit", "6", "--repo", "erray007/duygor-addons", "--add-assignee", "erray007,second")]
    fake.calls.clear()
    process_issue.assign(6, [])
    assert fake.calls == []


def test_a_failed_deploy_is_told_on_the_issue_with_the_run(monkeypatch):
    monkeypatch.setattr(process_issue, "maintainer_logins", lambda config=None: ["erray007"])
    posted = []
    monkeypatch.setattr(process_issue, "comment_from_file", lambda number, text: posted.append((number, text)))
    process_issue.post_publish_failure(6, "https://github.com/erray007/duygor-addons/actions/runs/1")
    number, text = posted[0]
    assert number == 6
    assert text.count("https://github.com/erray007/duygor-addons/actions/runs/1") == 2
    assert text.endswith("cc @erray007: yayın başarısız / publishing failed")
