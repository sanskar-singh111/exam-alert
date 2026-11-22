# exam-alert

Watches Indian government exam websites and reports **new** notices (results,
answer keys, admit cards, notifications). This is Phase 1: scraping and
de-duplication only. New notices are printed to the console. Telegram comes next.

Sources currently configured: all 21 RRB regional pages on the unified portal
`https://rrb.indianrailways.gov.in/<region>`. The old standalone RRB domains now
only redirect there or are offline.

## Setup (Windows, Python 3.11+)

```bat
cd path\to\exam-alert
py -3.11 -m venv venv
venv\Scripts\activate
pip install -r requirements.txt
```

macOS/Linux: `python3.11 -m venv venv && source venv/bin/activate && pip install -r requirements.txt`

## Run

```bat
python -m exam_alert --once          :: check every source that is due, then exit
python -m exam_alert --once --force  :: check every source now, ignoring intervals
python -m exam_alert                 :: keep running; checks each source on its interval
```

- **First run** records everything currently on each page as "seen" without
  reporting it (the baseline), so you don't get hundreds of fake "new" notices.
- After that, only notices that weren't there before are printed as `[NEW]`.
- Each source is checked at most once per `check_interval_minutes` (never under 5).
  This interval is remembered between runs, so you can safely run `--once` from
  Windows Task Scheduler every few minutes.

## Test

```bat
python -m pytest -q
```

## Adding a source

Add an entry to `sources.yaml`:

```yaml
  - name: Some Board
    url: https://example.gov.in/notices
    selector: "ul.latest-news li"   # one element per notice
    check_interval_minutes: 30
```

Open the page in a browser, right-click a notice, choose **Inspect**, and pick a
selector that matches every notice row. If a site can't be handled by a
selector, write a custom adapter (see `exam_alert/adapters/__init__.py`).

## Files it writes

- `data/notices.db`: SQLite database of seen notices (delete it to start over)
- `logs/app.log`: detailed log, rotated at 1 MB, last 5 files kept

## Known limitations

- National recruitment notices appear on all 21 RRB regional pages, each with a
  region-specific link, so each one counts as a separate notice. Once Telegram is
  added, either keep only the regions you care about (`enabled: false` on the
  others) or group alerts by title.
- RRB titles include the date the notice was updated, e.g.
  `(07/2026) Exam Results (16-11-2026)`. If RRB adds a new document to an
  existing notice and updates that date, it is reported as new, which is
  usually what you want.
