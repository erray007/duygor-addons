"""Opens the issues `cli scan` printed; the CLI itself never opens any.

Usage: open_issues.py <scan.json>. Needs GH_TOKEN and GITHUB_REPOSITORY. Title and body go to
`gh` as one `--title=` argument and a body file, never through a shell. Every '@' is defused
except the owner mention the registry puts on the first line of a body.

Creating an issue is not idempotent: after a transient failure it is repeated only when no issue
with the same title was created since the first attempt. When any issue could not be opened,
`incomplete=true` goes to $GITHUB_OUTPUT so the workflow drops the scan state (the next scan raises
the issues again), even when ghcli lets a transient give-up end the step green.
"""

import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone

import ghcli
from text_safety import defuse, defuse_body


def created_since(repo, title, since):
    """Whether an issue with this title was created at or after since (an ISO time)."""
    out = ghcli.run(["gh", "api", "--paginate", "repos/%s/issues?state=all&sort=created&direction=desc&since=%s&per_page=100" % (repo, since), "--jq", ".[] | select(.pull_request | not) | select(.created_at >= \"%s\") | .title | tojson" % since]).stdout
    return title.strip() in {json.loads(line).strip() for line in out.splitlines() if line.strip()}


def create(repo, title, body_path):
    # A minute of slack for the clock difference between the runner and GitHub.
    since = (datetime.now(timezone.utc) - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    ghcli.run(["gh", "issue", "create", "--repo", repo, "--title=" + title, "--body-file", body_path], done=lambda: created_since(repo, title, since))


def write_output(name, value):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write("%s=%s\n" % (name, value))


def main(scan_path):
    with open(scan_path, encoding="utf-8") as f:
        issues = json.load(f)
    if not isinstance(issues, list):
        sys.stderr.write("scan output must be a JSON list\n")
        return 1
    failed = 0
    for issue in issues:
        title = defuse(str(issue.get("title", "")).replace("\n", " "))
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".md", delete=False) as body:
            body.write(defuse_body(str(issue.get("body", ""))))
        try:
            create(os.environ["GITHUB_REPOSITORY"], title, body.name)
        except Exception as e:
            sys.stderr.write("could not open the issue %r: %s\n" % (title, e))
            ghcli.note(e)
            failed += 1
        finally:
            os.unlink(body.name)
    if failed:
        write_output("incomplete", "true")
    return ghcli.exit_code(failed)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
