# duygor-addons

Registry tooling for the DuyGör add-on store. `duygor_registry` validates `.dgp` packages
(zip files) before they are published to the store index. The Android app applies the same
rules, so the two must stay identical.

- `duygor_registry.version`: store version rules (`is_valid`, `compare`, `is_newer`).
- `duygor_registry.package`: `inspect(data: bytes) -> PackageInfo`, raises `PackageError`
  (`code`, `message_tr`, `message_en`) with one of `zip`, `manifest`, `main`, `path`, `size`,
  `id`, `version`, `lang`.
- `duygor_registry.language`: language tag normalization.

- `duygor_registry.github`: minimal GitHub REST client (`GITHUB_TOKEN`, urllib) and
  `parse_release_url`.
- `duygor_registry.registry`: `register`, `remove`, `scan`, `build_index`. State is one record per
  add-on in `addons/<id>.json`; an id belongs forever to the numeric GitHub user id and the
  repository that first registered it.
- Download counts: GitHub counts downloads per release asset, so each new version starts from 0.
  The scan therefore stores in the record's `downloads` the sum of `download_count` over the
  `.dgp` assets of every non-draft release of the repository (prereleases included, releases
  list read 100 per page, at most `github.MAX_RELEASE_PAGES` pages). Only a published, not
  removed record whose repository still belongs to its registered owner is counted; when the
  count fails the previous value stays and the scan goes on. The number follows GitHub, so it
  drops when a release is deleted. Each index.json entry carries it as `downloads` (an integer,
  0 when the record has none); the app reads it with `optLong`, so older apps ignore it. A
  changed count is a registry change, so the hourly Scan now commits and deploys whenever any
  add-on was downloaded since the previous run.
- `duygor_registry.cli`: what the workflows run:
  - `register --issue-json <path>` / `remove --issue-json <path>`: the file holds
    `{"issue_number", "author_id", "author_login", "body"}`; prints
    `{ok, message_tr, message_en, changed, pending, addon_id, version, related, comment}`.
    `pending` is true when the submission was reserved and awaits approval (see below); `related`
    (`[{number, comment}]`) lists other issues to answer and close.
  - `approve --issue-json <path> --sender-id <id>` / `reject ...`: a maintainer's decision on a
    submit issue; prints the same fields plus `authorized` (false, with nothing changed, when the
    sender is not in `config.json` → `maintainers`).
  - `check-sender --sender-id <id> --decision approve|reject`: `{maintainer, comment}`.
  - `scan`: prints the issues to open as `[{title, body}]`.
  - `build-index --out site/index.json`: `storeEnabled` comes from `config.json`.
- `duygor_registry.trust`: maintainers (`config.json` → `"maintainers"`, numeric GitHub user ids)
  and approved authors (`trusted_authors.json`, a list of `{id, login, approved_at}` sorted by id).
  A malformed file stops the CLI (exit 2) instead of trusting or distrusting anyone.

## First-submission approval

Approval is per author (numeric GitHub user id), not per add-on. Maintainers are always trusted.

- A submit form from an author who is neither a maintainer nor in `trusted_authors.json` runs every
  check; on success the record is saved with `"status": "pending"`, which reserves the id for that
  author and repository but never publishes it, and remembers the submit issue (`pending_issues`).
  The issue first gets the label `onay-bekliyor`, then one bilingual "awaiting approval" comment
  per pending version (marker `<!-- duygor-pending:<id>:<version> -->`), and stays open.
  Submitting again while pending gives the same answer and takes the newer package. An author who
  is not approved yet holds at most 3 pending ids (`registry.MAX_PENDING`); a fourth new id is
  rejected until a maintainer decides. A remove form withdraws a pending submission, frees the id
  and answers and closes its submit issues.
- Pending reservations do not expire yet: a pending id stays reserved until a maintainer decides or
  the author withdraws it (or a maintainer deletes `addons/<id>.json`).
- Pending records are never scanned, never hidden by the integrity check and never in index.json.
  Records without `status` (all records registered before this feature) are published.
- **Approve:** a maintainer adds the label `onaylandi`. The author joins `trusted_authors.json` and
  every pending add-on of the author is published from its repository's latest release at approval
  time (not the release named in the form), checked again now. The decided issue and every other
  submit issue of a published record are answered and closed. If a release fails the checks, the
  author stays approved, that record stays pending (its issues open) and the author's next form
  publishes it. With nothing pending, the form itself is handled as a trusted submission.
- **Reject:** a maintainer adds `reddedildi`; the pending record is deleted (the id is free for
  anyone) and its issues closed. A published record is never touched.
- Every finished decision closes the issue and removes `onay-bekliyor`, `onaylandi` and
  `reddedildi`, so no decision label is left on a closed issue.
- Who decided is read from the issue's events (`review_issue.labeler`): only an addition of the
  label that still stands counts, i.e. the label was not removed and the issue was not closed or
  reopened after it. An old decision therefore never replays on a reopened issue. In the Review
  workflow (`issues: labeled`) that account must also be the event's `sender`.
- That account's maintainer status (`cli check-sender`, `config.json` → `maintainers`) is checked
  before anything else about the issue: a decision label from anyone else is removed again, with
  one comment per issue saying that only maintainers can decide, so it can never block a
  maintainer's label. `cli approve`/`reject` check the sender again. Labels added by bots are ignored.
- A maintainer's label acts only on an issue awaiting approval (`onay-bekliyor`) with exactly one
  decision label. On a form that was not processed yet, the submission is registered first; once it
  is pending, the sweep applies the label.
- From then on the author's new releases (hourly scan) and new add-ons (submit form) publish
  automatically.
- The sweep (run by the Submit, Review and hourly Scan workflows, even after an earlier step
  failed) never resubmits an `onay-bekliyor` issue. It reviews every decision label on such an issue,
  with the same checks: a stray label from a non-maintainer is removed first, then the maintainer's
  label is applied, so the two never stay stuck together. Result comments carry a marker of their
  text and closing skips issues that are already closed, so a retried run does not repeat itself. If a decision still seems stuck, removing and re-adding the
  label starts a new Review run.

Labels: `eklenti-gonder`, `eklenti-kaldir` (forms), `onay-bekliyor`, `onaylandi`, `reddedildi`
(approval). Every job creates or corrects them (`gh label create --force`) before it adds any.

Store limits on top of the install rules (`registry._inspect`): name at most 100 characters in
every language, author at most 100, description at most 2000, at most 64 language files; such
packages are rejected. Release notes are cut to 10000 characters. Text that cannot be encoded as
UTF-8 (lone surrogates such as `\ud800`) in the name, description, author or release notes is
rejected. Each add-on's index entry, measured exactly as index.json is written (control characters
escaped as `\u00XX` count 6 bytes), may take at most 64 KiB; a larger package is rejected at
register and scan, and a stored record over the budget is skipped by `build-index`. index.json
stays under 2 MiB: when the entries would not fit, `build-index` drops the most recently
registered add-ons until it does, printing `dropped <id>` to stderr, so established add-ons stay
even when they publish updates. The order is each record's `registered_at` (UTC time of its first
successful registration, set once and never changed), then id; records older than that field
use their current Release `published` time. Unreadable or corrupt record files are skipped by
`build-index` (`skipped <file>` on stderr); `scan` still fails on them so they get noticed.

Python 3.11, standard library only.

## Emergency actions

The Pages site is deployed only by the Scan workflow (its `pages` job, after the index was
rebuilt and committed) or by a manual run of the Pages workflow; a plain push does not rebuild
`site/index.json`. So every emergency change is: edit on `main`, push, then run **Actions → Scan →
Run workflow** (workflow_dispatch). The scan rebuilds the index, commits it and deploys it; the
app sees the change on its next store refresh.

- Kill switch (turn the store off for every user): set `"storeEnabled": false` in `config.json`,
  push, run Scan. The index is then built without reading any record (`"addons": []`), so it always
  deploys, whatever state the add-on records are in. It also deploys when the Scan's scan or
  open-issues step fails (a corrupt record, a GitHub outage): the workflow then drops that scan's
  state, still builds, commits and deploys the index from `main`, and the run ends red. A
  `config.json` that cannot be read or parsed, or whose `storeEnabled` is not `true`/`false`,
  closes the store (fail closed) with an `ERROR`/`::error` line in the log; a missing file means
  open. Set it back to `true` the same way to turn the store on again.
- Withdraw an author's approval: delete their entry from `trusted_authors.json`, push. Their new
  add-ons then wait for approval again; already published add-ons stay and keep receiving updates,
  so take them off as below if needed.
- Take one add-on off the store: set `"removed": true` in `addons/<id>.json` (the id stays
  reserved for its owner, who can republish it with the submit form), or delete
  `addons/<id>.json` to free the id entirely; push, run Scan.
- Oversized add-ons never block a deploy: `build-index` skips entries over 64 KiB (`skipped <id>`)
  and drops the most recently registered add-ons while index.json would reach 2 MiB
  (`dropped <id>`), both on the
  "Build the index" step's stderr. If those lines appear, take the spam add-ons off as above so the
  dropped legitimate ones come back on the next Scan. A failure with `index.json would be ... too
  large` can then only come from a broken build (even the empty index too big); the previous index
  stays live.

## Transient GitHub failures

Transient means GitHub's own momentary trouble: HTTP 5xx, 429, a rate-limited 403 (rate limit
headers or message), a failed connection, read or timeout. Everything else is permanent: other
4xx answers, invalid packages, ownership problems, a corrupt record, an index build failure
(`IndexTooLarge`), any unexpected exception.

- Transient failures are retried in place after 2, 5 and 10 seconds: in `duygor_registry.github`
  for API calls and downloads, in `.github/scripts/ghcli.py` for every `gh` call of the workflow
  scripts. After one call gave up, later calls of the same client or script try once only, so an
  outage costs one round of waits (17 s) plus the attempts, far from the 30-minute job timeout.
  A `gh` call is stopped after 300 s and counts as transient.
- Calls with a visible effect are never duplicated. The API client repeats a POST only when GitHub
  certainly did not act on it (connection refused, unknown host, rate limit refusal). `gh issue
  create` and `gh issue comment` are repeated only after checking that the issue (same title,
  created since the first attempt) or the comment (same text) did not appear after all.
- A per-record GitHub failure in `scan` and a failed download count never fail the run (the next
  scan retries). A step of a **scheduled** Scan run whose only failures are transient give-ups ends
  green with a `::warning` annotation titled `transient-giveup`. When the issue step gives up, the
  scan state is still dropped (`incomplete=true`), so the next scan raises the issues again.
- The run still turns red when: any failure is permanent; the run is not scheduled (Submit,
  Review, a manual Scan); the two previous completed scheduled Scan runs on main were both bad
  (failed, or green with a `transient-giveup` annotation), so the third bad run in a row notifies;
  or those earlier runs cannot be read. There is no state file: `ghcli` reads `gh run list` and
  the earlier runs' check-run annotations (`actions: read`, `checks: read`). Cancelled and skipped
  runs do not count.
- A failed Pages deploy is retried once after 30 seconds; only the retry can fail the job.
- `git pull`/`git push` in `commit_registry.sh` keep their own single retry and stay red on failure.

## Running the tests

```
pip install -r requirements-dev.txt
python -m pytest -q
```
