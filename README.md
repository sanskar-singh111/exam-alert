# exam-alert

Watches Indian government exam websites and sends a **Telegram** message when a
new notice appears (results, answer keys, admit cards, notifications).

Sources currently configured: all 21 RRB regional pages on the unified portal
`https://rrb.indianrailways.gov.in/<region>`. The old standalone RRB domains now
only redirect there or are offline.

## 1. Setup (Windows, Python 3.11+)

```bat
cd "C:\path\to\Exam Alert"
py -3.11 -m venv venv
venv\Scripts\activate
pip install -r requirements.txt
```

macOS/Linux:

```bash
cd "/path/to/Exam Alert"
python3.11 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

## 2. Telegram setup

1. Copy `.env.example` to `.env` (git ignores `.env`, so it stays private).
2. Open `.env` and paste your bot token from @BotFather after `TELEGRAM_BOT_TOKEN=`.
   Never share the token or commit it.
3. In Telegram, send any message (e.g. "hi") to your bot.
4. Run the helper. It prints your chat ID and, with `--save`, writes it into `.env`:

   ```bat
   python scripts/get_chat_id.py --save
   ```

   Telegram only keeps unread bot messages for 24 hours. If it says "No messages
   found", send the bot another message and run it again.

## 3. Run

```bat
python -m exam_alert                   :: run continuously (Ctrl+C to stop)
python -m exam_alert --once            :: check sources that are due, send alerts, exit
python -m exam_alert --once --force    :: check every source now, ignoring intervals
python -m exam_alert --console         :: print alerts here instead of sending to Telegram
```

- **First run** records everything currently on each page as "seen" without
  alerting (the baseline), so you don't get hundreds of old notices.
- Only one copy can run at a time. A second copy exits with code 3, because two
  copies could send the same alert twice.

## 4. How alerts work

- **One notice = one alert.** National notices appear on all 21 regional pages,
  each with its own link. Notices with the same title (ignoring case and
  spacing) are combined into one message line listing where they appeared:
  `Appeared on: Chandigarh, Mumbai, Patna +18 more` (or `All 21 regions`).
  The database still keeps one row per region.
- **Each alert shows:** title, category (the tab it was under: Pre-exam / Exam /
  Post-exam), a direct link, the regions, and when it was found (IST).
- **Timing.** The 21 regions are on one server, so they are checked one at a
  time, about every 43 seconds, each region once every 15 minutes (never a burst
  of requests, and at least 2 seconds between requests to the same server).
- **Fast alerts.** A new notice is sent as soon as it is found on **any** region,
  within seconds of that region's check. It doesn't wait for the other regions.
- **Region list updates.** When the same notice then shows up on more regions,
  the message you already got is **edited** to update "Appeared on" (no new
  message). At most one edit per message every 2 minutes, and no edits after
  3 hours. If an edit fails (message deleted, too old, rate limit, no
  internet), it is logged and skipped; it never causes a second alert.
- **New region after 3 hours.** If a region shows the notice for the first
  time after that alert's 3 hours are over, you get a short separate alert:
  "notice on a new region", with that region's own link and when the notice was
  first alerted. Regions after that are edited into this new message for its
  own 3 hours. A region that was already recorded for the notice (even with a
  different link) never alerts again, and a restart never re-sends it.
- **Updates.** RRB often adds a new line that reuses the link of an older line
  with a newer date, e.g. `(06/2024) Document Verification (21-11-2026)` next to
  the same link dated 15-11-2026. Such alerts get the line
  `🔄 Update: previous entry 15 Nov 2026` (the most recent older date for that
  link on that region's page), so you can tell an update from a brand-new notice.
- **Batching.** Notices found in the same check go into as few messages as
  possible, each under Telegram's 4,096-character limit (with room left for the
  region list to grow), at most about one message per second. Health warnings
  and the daily check-in are sent as separate messages.
- **Delivery safety.** A notice is marked as alerted only after Telegram confirms
  the message. If sending fails (no internet, Telegram down), it stays pending
  and is retried every minute until it goes through. Once confirmed, it is never
  sent again.
- **Health.** If a source fails 5 checks in a row you get **one** warning, and
  **one** "working again" message when it recovers, not a message every cycle.
- **Daily check-in** at 9:00 AM IST: checks run, failures, and notices found in
  the last 24 hours, so you know it's still alive. If the Mac is asleep or off
  at 9:00, it is sent when the app is running again (up to 9:00 PM that day) and
  says it was sent late.

## 5. Run in the background on a Mac (launchd)

Install (starts now, starts again at every login, restarts automatically if it crashes):

```bash
cd "/Users/sanskarsingh/Code/Exam Alert"
"venv/bin/python" scripts/mac_agent.py install
```

Other commands:

```bash
"venv/bin/python" scripts/mac_agent.py status      # is it running?
"venv/bin/python" scripts/mac_agent.py uninstall   # stop it and remove it
"venv/bin/python" scripts/mac_agent.py show        # print the plist without installing
```

The plist is written to `~/Library/LaunchAgents/com.examalert.monitor.plist`.
Logs: `logs/app.log` (everything) and `logs/launchd.err.log` (warnings and crashes).
After sleep, `app.log` has one line like "Resumed after 42 min paused" instead of
a warning for every check that was missed.

Before changing code or the database, stop it first (`uninstall`), then
`install` again afterwards.

**Important: it does not run while the Mac is asleep.** Closing the lid or
letting the Mac go to sleep pauses it completely, so no checks and no alerts
until the Mac wakes up. It also only runs while you are logged in. It resumes
on its own after wake. To reduce sleeping while plugged in: System Settings →
Battery (or Energy) → turn on "Prevent automatic sleeping when the display is
off". A closed lid still sleeps. For 24/7 use, run it on the Windows PC.

## 6. Run 24/7 on Windows (Task Scheduler)

`run.bat` starts the app and restarts it 60 seconds after any crash. Task
Scheduler starts `run.bat` when the PC boots, even before you log in.

1. Do the setup steps in sections 1 and 2 on the PC (venv, `.env`, chat ID).
   Test once: `python -m exam_alert --once`.
2. Open **Task Scheduler** (Start menu → type "Task Scheduler").
3. Right panel: **Create Task…** (not "Create Basic Task").
4. **General** tab:
   - Name: `exam-alert`
   - Select **Run whether user is logged on or not**
   - Configure for: Windows 10 / Windows 11
5. **Triggers** tab → **New…**
   - Begin the task: **At startup**
   - Check **Delay task for: 1 minute** (lets the network come up)
   - OK
6. **Actions** tab → **New…**
   - Action: **Start a program**
   - Program/script: the full path to run.bat **in quotes**, for example
     `"C:\Users\YOU\Code\Exam Alert\run.bat"`
   - Start in: the project folder **without quotes**, for example
     `C:\Users\YOU\Code\Exam Alert`
   - OK
7. **Conditions** tab:
   - Uncheck **Start the task only if the computer is on AC power**
   - Uncheck **Stop if the computer switches to battery power**
8. **Settings** tab:
   - Check **Allow task to be run on demand**
   - Check **If the task fails, restart every: 1 minute**, **Attempt to restart up to: 999 times**
   - **Uncheck** "Stop the task if it runs longer than: 3 days"
   - If the task is already running: **Do not start a new instance**
9. Click OK and enter your Windows password when asked.
10. Right-click the task → **Run** to start it now. Check `logs\app.log` after a
    minute. To stop it: right-click → **End**.

Output from the app also goes to `logs\service.out.log`.

### Windows power and sleep settings (required for 24/7)

A sleeping PC can't check anything. Change these:

- Settings → System → **Power & battery** (Windows 11) or **Power & sleep**
  (Windows 10) → **When plugged in, put my device to sleep after: Never**.
  Turning the screen off is fine.
- Or run in an **administrator** Command Prompt:

  ```bat
  powercfg /change standby-timeout-ac 0
  powercfg /change hibernate-timeout-ac 0
  ```

- Laptop only: Control Panel → Power Options → **Choose what closing the lid
  does** → When plugged in: **Do nothing**.
- Windows Update may restart the PC. That's fine: the task starts again at boot
  without anyone logging in.
- Optional: in the BIOS/UEFI, enable "Restore on AC power loss" (or similar) so
  the PC turns back on after a power cut.

## 7. Test

```bat
python -m pytest -q
```

## Adding a source

Add an entry to `sources.yaml`:

```yaml
  - name: Some Board          # unique; stored in the database, don't rename later
    label: Some Board         # short name shown in alerts
    url: https://example.gov.in/notices
    selector: "ul.latest-news li"   # one element per notice
    check_interval_minutes: 30
```

Open the page in a browser, right-click a notice, choose **Inspect**, and pick a
selector that matches every notice row. If a site can't be handled by a
selector, write a custom adapter (see `exam_alert/adapters/__init__.py`).

## Files it writes (all ignored by git)

- `.env`: your bot token and chat ID
- `data/notices.db`: SQLite database of seen notices, alert status, sent alert
  messages (kept for editing their region list), check history, and queued
  health messages. Delete it to start over (the next run
  makes a new baseline).
- `data/notices.lock`: stops two copies running at once
- `logs/app.log`: detailed log, rotated at 1 MB, last 5 files kept. The bot
  token is always replaced with `***`.

## Known limitations

- Alerts arrive up to about 15 minutes after RRB posts (each region is checked
  every 15 minutes), plus any time the Mac is asleep. The first region to be
  checked triggers the alert; the region list then fills in by edits.
- If the app is killed in the split second after Telegram accepted a message but
  before the database recorded it, or if Telegram delivers a message but the
  reply times out, that message is sent again on the next try. Telegram has no
  way to prevent this, so the app chooses a rare duplicate over a lost alert.
- RRB titles include the date the notice was last updated, e.g.
  `(07/2026) Exam Results (16-11-2026)`. If RRB adds a document to an existing
  notice and changes that date, it is alerted (marked "Update: previous entry
  ..."), which is usually what you want. The link goes to the page for that exam
  and category, so the alert can't say what exactly changed.
- Notices are grouped by exact title. Two regions posting their own update for
  the same exam on the same day (e.g. both "(05/2024) Document Verification
  (23-11-2026)") within 3 hours count as one notice: the second region is added
  to the first alert's region list, not sent separately.
- A national notice that reaches some regions more than 3 hours after the first
  alert (e.g. while the Mac slept) gives one extra "notice on a new region"
  message for those regions.
- Alerts sent before the fast-alerts update can't be edited; regions that appear
  for them within 3 hours are only recorded.
