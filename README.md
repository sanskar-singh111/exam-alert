# exam-alert

> **Unofficial.** Not affiliated with the Railway Recruitment Boards (RRB), the Union
> Public Service Commission (UPSC), the Institute of Banking Personnel Selection (IBPS), the
> Reserve Bank of India (RBI), Indian Railways or any government body. Always confirm a
> notice on the official website.
> See [PRIVACY.md](PRIVACY.md) and [TERMS.md](TERMS.md).

Watches Indian government exam websites and sends a **Telegram** message when a
new notice appears (results, answer keys, admit cards, notifications).

The owner of the bot gets every notice plus health messages; other people can
choose what they get with bot commands (`/exam upsc`, `/follow 06/2024`,
`/follow cds`, `/exam bank`, `/region Mumbai`, ...), see section 5. Who may use it is set by the access mode and the owner's
`/allow` and `/deny`.

Sources currently configured, by exam board:

- **RRB**: all 21 regional pages on the unified portal
  `https://rrb.indianrailways.gov.in/<region>`. The old standalone RRB domains now
  only redirect there or are offline.
- **UPSC**: the "What's New" list on `https://www.upsc.gov.in/home/` (civil services,
  CDS, NDA & NA, CAPF, ESE and every other UPSC exam and recruitment).
- **IBPS**: the newest notices on `https://www.ibps.in/` and its Recent Updates page (PO, Clerk, SO and RRB, which
  here means Regional Rural Banks, not Railways).
- **RBI**: the Vacancies and Results pages of `https://opportunities.rbi.org.in/`, without
  contract posts such as medical consultants.

## How to use the bot

The public instance is **ResultPing**, [@ResultPing_bot](https://t.me/ResultPing_bot) on
Telegram. Open it, send `/start`, then choose what you want:

| Command | What it does |
|---|---|
| `/start` | Welcome and a short how-to |
| `/exam upsc` | Choose exam boards: `rrb`, `upsc`, `ibps`, `rbi`, or a group: `defence` (only CDS and NDA from UPSC), `bank` (IBPS and RBI) |
| `/follow 06/2024` | Notices for one RRB exam (its CEN number); RPF: `/follow RPF 01/2024` |
| `/follow cds 2027` | Notices for one UPSC exam by name (the year is optional) |
| `/follow ibps po` | Notices for one bank exam: `ibps po`, `ibps clerk`, `ibps so`, `ibps rrb`, `rbi grade b`, `rbi assistant` |
| `/region Mumbai` | Only notices from that RRB region |
| `/category post` | Only one stage: `pre` (notifications), `exam` (admit cards), `post` (answer keys, results) |
| `/all` | Every notice from your boards |
| `/list` | What you get now |
| `/unexam`, `/unfollow`, `/unregion` | Remove a board, exam or region (`all` removes every one) |
| `/help` | All commands |
| `/privacy` | What is stored about you and for how long ([PRIVACY.md](PRIVACY.md)) |
| `/terms` | The rules and limits of this free service ([TERMS.md](TERMS.md)) |
| `/stop` | Delete everything stored about you and stop all messages |

Filters combine: `/follow 06/2024` + `/region Mumbai` = only 06/2024 notices from Mumbai.
Details in section 5. To run your own copy, read on.

## How it works / what you need

**How it works.** Each source in `sources.yaml` is a web page with a list of
notices, and belongs to an exam board (RRB, UPSC, IBPS or RBI). The app fetches every page
on a schedule (every 15 minutes, IBPS every 5, RBI every 30), picks out the notices (with a CSS selector,
or for UPSC from the data embedded in the page), and compares them with a
SQLite database of notices it has already seen. A new notice is sent to Telegram
at once and marked as alerted only after Telegram confirms delivery. Bot
commands arrive by long polling, so the app needs no open ports and no web
server.

**What you need:**

- Python 3.11 or newer
- Your own Telegram bot: create one with [@BotFather](https://t.me/BotFather)
  and keep its token (section 2)
- A computer that stays on: a small Linux server (section 6), a Mac (section 7)
  or a Windows PC (section 8). Only one copy may run at a time.

## Results

Measured on an Azure VM from 26 Nov to 11 Dec 2026:

| | |
|---|---|
| Time running | 14.6 days |
| Checks | 29,395, none failed |
| Crashes | 0 |
| Notices alerted | 103, with 0 duplicates and 0 lost messages |
| Detection to delivery | median 0.89 s from finding a notice to Telegram confirming the message |
| Automated tests | 157, all passing |

The time from RRB posting a notice to the app finding it isn't recorded. While
the app is running it is at most about one check interval (15 minutes, see
"Known limitations").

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

   This helper reads the bot's incoming messages, so only use it for first-time
   setup, never while the bot is running (e.g. on a server): it would take
   people's commands away from the running bot.
5. Optional, who else may use the bot (see section 5):

   ```
   ACCESS_MODE=private          # private (default) or public
   ALLOWED_CHAT_IDS=111,222     # private mode: these chats may use it besides you
   MAX_USERS=300                # most people who may use it besides you (default 300)
   ```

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

- **One notice = one message.** National notices appear on all 21 regional pages,
  each with its own link. Notices with the same title (ignoring case and
  spacing) are one alert listing where they appeared
  (`Regions: Mumbai, Patna, Ajmer +18 more`, or `All 21 regions`). The database
  still keeps one row per region.
- **What an alert looks like.** Short lines, to be read at a glance on a phone:

  ```
  RRB  |  Selection list                      (bold)

  (06/2024) Selection List (19-12-2026)

  Regions: Mumbai, Patna, Prayagraj +15 more
  Found: 19 Dec, 5:24 PM
  Update: previous entry 15 Nov               (only for an update, see below)
  Late region: first alerted 18 Dec, 9:40 AM  (only for a late region)
  [Open notice]                               (a button that opens the link)
  ```

  The first line is the board and what the notice is, read from the start of
  the title: Result, Answer key, Admit card, Notification, Selection list,
  Document verification, Exam city, Exam schedule, Medical exam, and so on
  (`Notice` when it can't be told). This word is only for display; `/category`
  still uses the RRB tab, or the stage read from the title on other boards. The title is
  shown as the site writes it, RRB's date included; IBPS and RBI titles get the date shown
  next to them on the site. Times are IST; the year is left out when it is
  the current one. Only RRB alerts have a regions line. An IBPS RRB alert says
  "RRB here: Regional Rural Banks, not Railways". The link is never in the text:
  it is the "Open notice" button, sent again with every edit so it stays.
- **Region order.** Each person sees their own `/region` regions first, then the
  region the notice was found on (the page the button opens), then the rest
  A to Z. Three names are shown, then `+N more`.
- **Timing.** The 21 regions are on one server, so they are checked one at a
  time, about every 43 seconds, each region once every 15 minutes (never a burst
  of requests, and at least 2 seconds between requests to the same server).
- **Fast alerts.** A new notice is sent as soon as it is found on **any** region,
  within seconds of that region's check. It doesn't wait for the other regions.
- **Region list updates.** When the same notice then shows up on more regions,
  the message you already got is **edited** to update its regions (no new
  message). At most one edit per message every 2 minutes, and no edits after
  3 hours. If an edit fails (message deleted, too old, rate limit, no
  internet), it is logged and skipped; it never causes a second alert.
- **New region after 3 hours.** If a region shows the notice for the first
  time after that alert's 3 hours are over, you get a separate alert for it,
  with that region's own link and the line `Late region: first alerted ...`. Regions after that are edited into this new message for its
  own 3 hours. A region that was already recorded for the notice (even with a
  different link) never alerts again, and a restart never re-sends it.
- **Updates.** RRB often adds a new line that reuses the link of an older line
  with a newer date, e.g. `(06/2024) Document Verification (21-11-2026)` next to
  the same link dated 15-11-2026. Such alerts get the line
  `Update: previous entry 15 Nov` (the most recent older date for that
  link on that region's page), so you can tell an update from a brand-new notice.
- **No batching.** Every notice is its own message, even when several are found
  in the same check, oldest first. Health warnings and the daily check-in are
  sent as separate messages; several sources failing (or recovering) at once are
  one warning listing them all.
- **Old messages stay as they are.** Each alert message records the layout it was
  sent in (`LAYOUT` in `exam_alert/alerts.py`). Only messages in the current
  layout are ever edited, so changing the layout never rewrites alerts people
  already have. Regions that appear for an older message are only recorded.
- **Delivery safety.** A notice is marked as alerted only after Telegram confirms
  the message. If sending fails (no internet, Telegram down), it stays pending
  and is retried every minute until it goes through. Once confirmed, it is never
  sent again. All of this is tracked per chat (see section 5).
- **Telegram limits.** At most one message per chat every 1.1 seconds and 25 per
  second in total (Telegram allows about 1 and 30). Connections to Telegram idle
  for over a minute are closed and reopened: Azure silently drops idle outgoing
  connections after about 4 minutes, which made the first send after a quiet
  spell hang for 15 seconds. The site checks do the same.
- **Health.** If a source fails 5 checks in a row you get **one** warning (how
  many failed checks, since when, the last error), and
  **one** "working again" message when it recovers, not a message every cycle.
  A page that suddenly shows no notices at all counts as a failed check too, so a
  change in the site's layout is reported instead of silently stopping alerts.
  If 6 or more sources fail within an hour, even if each fails only now and then,
  you get **one** warning about that too, and one message when it is over.
- **Daily check-in** at 9:00 AM IST, in short sections (Last 24 hours, Sources,
  Users): checks run, failures, and notices found and alerted in the last 24 hours,
  so you know it's still alive. If the app isn't running
  at 9:00, it is sent when the app is running again (up to 9:00 PM that day) and
  says it was sent late.

## 5. Bot commands and who gets what

People talk to the bot in a private chat. Groups and channels are ignored.

| Command | What it does |
|---|---|
| `/start` | Welcome and a short how-to |
| `/help` | All commands |
| `/exam upsc` | Choose exam boards: `rrb`, `upsc`, `ibps`, `rbi`, `defence`, `bank`. Several: `/exam rrb upsc`; `/exam all`; `/exam` alone lists them and shows yours. If you weren't getting anything yet, `/exam upsc` means "every UPSC notice"; otherwise it adds UPSC to what you have |
| `/unexam rrb` | Remove a board (`/unexam all`) |
| `/follow 06/2024` | Notices for that RRB CEN (several at once: `/follow 06/2024 07/2024`). RPF notices number their CENs separately: `/follow RPF 01/2024` |
| `/follow cds 2027` | Notices for a UPSC exam by name: `cse` (or `ias`), `cds`, `nda`, `capf`, `ifos`, `ese`, `cms`, `ies/iss`, `geo`. The year is optional. Up to 20 follows in all (CENs and exams) |
| `/follow ibps po` | Notices for a bank exam by name: `ibps po`, `ibps clerk`, `ibps so`, `ibps rrb`, `rbi grade b`, `rbi assistant` (`po`, `clerk`, `so`, `grade b` and `assistant` work too). No year: IBPS titles have none, and RBI's panel year often isn't the year a notice comes out |
| `/unfollow 06/2024` | Stop following it (`/unfollow cds` also stops `cds 2027`; `/unfollow all`: every one) |
| `/region Mumbai` | Only RRB notices from that region. Case doesn't matter; close misspellings get a suggestion ("Did you mean: Mumbai?"); old names like Bangalore or Trivandrum work. Several: `/region Mumbai, Patna` |
| `/unregion Mumbai` | Remove a region (`/unregion all`) |
| `/category pre\|exam\|post` | Only that stage: pre = notifications, applications; exam = admit cards, city intimation, interviews; post = answer keys, results. Several: `/category exam post`; `/category all` for every stage |
| `/all` | Every notice from your boards (clears the filters above) |
| `/list` | What you get now |
| `/stop` | Deletes everything stored about you and stops all messages |
| `/privacy` | Short privacy summary and a link to [PRIVACY.md](PRIVACY.md) |
| `/terms` | Short terms summary and a link to [TERMS.md](TERMS.md) |

`/start`, `/help` and the welcome after `/allow` end with a line saying the bot is
unofficial. `/privacy` and `/terms` also work for chats that aren't allowed yet (they
store nothing). If you run your own copy, change the links and contact address at the
top of `exam_alert/commands.py`, and the two files, to your own.

**Exam boards.** Each source belongs to a board (`board:` in `sources.yaml`): `rrb`,
`upsc`, `ibps` or `rbi`. People pick boards with `/exam`; `defence` is not a board of its
own but the defence officer exams of UPSC (CDS and NDA & NA), so `/exam defence` gives
those without the rest of UPSC. `bank` is short for IBPS and RBI together. New people start on RRB, as the bot always did, and
everyone who used the bot before boards existed was moved to exactly RRB (database
v6), so nobody gets another board's notices without asking for it.

**RRB or RRB?** The board `rrb` is always the Railway Recruitment Boards. IBPS also has an
exam called RRB, for the Regional Rural Banks. It is only ever `ibps rrb`: `/follow rrb`
and `/exam ibps rrb` change nothing and explain the two instead, someone on the RRB board
never gets an IBPS notice because of the name, and `/follow ibps rrb` never gives a
Railway one.

**Matching.** A notice goes to a person if it is on one of their boards and matches
**all** the filters they set that apply to its board:
`/follow 06/2024` + `/region Mumbai` = only 06/2024 notices from Mumbai.

- The CEN is read from the title, e.g. `(06/2024) Document Verification (...)`, and
  only on RRB notices (UPSC titles have numbers like "Notice No. 04/2027" that are not CENs).
- A UPSC exam is recognised by its name in the title ("Combined Defence Services
  Examination (I), 2027" is `cds` and `cds 2027`).
- Follows narrow down only their own board: with `/exam rrb upsc` and `/follow cds`,
  you get every RRB notice and only the CDS ones from UPSC. An exam followed by name
  reaches you even if its board isn't one of yours.
- `/region` applies only to RRB notices.
- `/category` applies on every board. UPSC and IBPS have no tabs, so the stage is read from
  the title ("Final Result", "e-Admit Card", "Online Exam Call Letter", ...). RBI's
  Vacancies page is `pre` and its Results page `post`. A UPSC or IBPS notice whose stage can't be told is still sent to people who set `/category`, rather than
  silently missed.

Someone who hasn't set any filter (and hasn't used `/all` or `/exam`) gets nothing yet.
People only get notices found after they joined.

**The owner** (the chat in `TELEGRAM_CHAT_ID`) always gets every notice, the
health warnings and the 9:00 check-in, whatever their own filters say. Nobody
else ever gets health messages. The check-in also counts users and the alert
messages sent to them (that line is left out while nobody else uses the bot).
The owner's own `/exam`, `/follow`, `/region`, `/category` and `/stop` never reduce what
the owner gets; they only change what `/list` shows.

**Owner commands.** Only the owner can use these. For anyone else they behave
exactly like a command that doesn't exist ("Sorry, I don't know /status"), and
the log shows them as `(unknown command)`.

| Command | What it does |
|---|---|
| `/allow 123456789` | Let that chat use the bot. Works at once, no restart. The person gets a short welcome explaining `/follow`, `/region` and `/all` |
| `/deny 123456789` | Take access away at once: deletes everything about that chat, the same as their own `/stop`, and nothing more is sent to them (no alerts, no edits). The person isn't told |
| `/users` | Counts only: people who have used the bot, how many are allowed, how many have active filters, how many blocked the bot. No chat IDs |
| `/users ids` | The same, plus the chat IDs (allowed ones, and everyone who used the bot with their state) |
| `/status` | How long the app has been running (and the server), the code version (git commit), checks and failures today (IST), the last alert, the last backup's name and size, the database size and free disk space |

**Per person, the same rules as before:** each one gets their own message for a
notice, edited when more of *their* regions show it (at most every 2 minutes, for
3 hours), then a separate "new region" alert. A row counts as sent to someone
only after Telegram confirms that message to them; failures are retried, never
dropped, never sent twice.

**Blocked bot.** If someone blocks the bot, Telegram answers 403: the app stops
sending to them (nothing piles up for them) and keeps their filters. Writing to
the bot again unblocks them. Their data is deleted by `/stop`, or automatically
30 days after they blocked it.

**Abuse limits.**

- At most 20 commands a minute per chat (the owner has no limit). The first command
  over the limit gets a polite "please wait a minute"; the rest are dropped silently.
  This is kept in memory only.
- Messages longer than 500 characters are ignored: no reply, and the log only says
  `(ignored: message over 500 characters)`.
- `MAX_USERS` in `.env` (default 300) caps how many people, not counting the owner, may
  use the bot. When it is reached, a new person gets a polite "full" reply and nothing
  is stored; `/help`, `/list`, `/stop`, `/privacy` and `/terms` still work. Chats in
  `ALLOWED_CHAT_IDS` or let in with `/allow` always get in. The owner gets one message
  when 80% of the places are taken, and another only after the number first fell below
  70%.

**Access mode** (in `.env`, restart after changing it):

- `ACCESS_MODE=private` (default): only the owner, the chat IDs in
  `ALLOWED_CHAT_IDS` (comma-separated) and the chats the owner let in with
  `/allow` can use the bot. Anyone else gets a polite "not open to everyone
  yet" reply, and nothing about them is stored. Someone removed from the list
  stops getting alerts.
- `ACCESS_MODE=public`: anyone can use it (except chats the owner used `/deny` on).

Both lists count: `ALLOWED_CHAT_IDS` from `.env` plus the `/allow` list, which
is kept in the database and survives restarts. `/deny` wins over both: a chat
in `ALLOWED_CHAT_IDS` that the owner denied stays out until the owner uses
`/allow` on it again.

To let a friend in: ask them to send `/start` to the bot. You get one message,
`Access request from chat 123456789. Reply /allow 123456789`. Send that `/allow`
and they're in. You get at most one request per chat per 24 hours, however
often they send `/start` (this is only remembered in memory, so a restart can
let one more through). Other messages from them don't send you a request.
Nothing about a person who isn't allowed is stored. The log line
`Chat 123456789 is not allowed (private mode)` is still there too.

**What is stored about a person:** only their chat ID, their filters, when the
entry was created and last changed, and whether they blocked the bot. No names,
no usernames, no message text. The log has chat IDs and command names
(e.g. `Chat 123: /follow`), never what was typed. For each person the database
also keeps which notices were sent to them and their message IDs (needed for
edits and to never send twice); `/stop` deletes that too. For a chat the owner
used `/allow` on, the database also keeps that chat ID in the allow list. After
`/deny` nothing is kept, except a "denied" entry when `.env` or public mode
would otherwise let the chat in.

**How commands arrive.** The app asks Telegram for new messages with long
polling (`getUpdates`), so the server needs no open ports. On the very first start,
messages sent to the bot before that are skipped rather than answered all at
once. Only one copy of the bot may poll at a time.

## 6. Deploy on a Linux server (runs 24/7)

For 24/7 alerts, run it on a small always-on Linux server. `deploy/server_setup.sh`
works on any Ubuntu 24.04 LTS server; the helper scripts in `scripts/` assume an
Azure VM (see "Example: Azure" below). **Run only one copy at a time** (server,
Mac or Windows), or the same notice is alerted twice.

### Set up the server

1. Create an Ubuntu 24.04 LTS server with SSH key login only (passwords
   disabled). Allow inbound port 22 from your own IP only; nothing else needs to
   be open, because bot commands arrive by long polling.
2. On the server, get the code and run the setup (as root, safe to run again):

   ```bash
   git clone https://github.com/YOU/exam-alert.git
   cd exam-alert
   sudo REPO=https://github.com/YOU/exam-alert.git bash deploy/server_setup.sh
   ```

   `REPO` is the repository the server installs and later updates from. For a
   public repository use its HTTPS URL as above. For a private one use its SSH
   URL (`git@github.com:YOU/exam-alert.git`): the first run then prints a key
   and stops; add it on GitHub (repo Settings → Deploy keys, **without** write
   access) and run the script again.
3. Copy your `.env` to the server with the command in "Copy .env" below; it also
   starts the service.

### What the setup does

- App in `/opt/exam-alert` (a git clone), owned by the user `examalert`
  (no login, no sudo). Its venv is in `/opt/exam-alert/venv`.
- `.env` is `/opt/exam-alert/.env`, mode 600, owned by `examalert`.
- Updates are a `git pull` from `REPO` (see "Update the code on the server").
- systemd service `exam-alert` (`deploy/exam-alert.service`): runs as
  `examalert`, starts at boot, restarts 30 s after any exit. Output goes to the
  journal; the app also writes `/opt/exam-alert/logs/app.log`.
- Daily database backup at 03:00 IST (`deploy/backup_db.sh`, cron file
  `deploy/exam-alert.cron`): `data/backups/notices-YYYY-MM-DD.db.gz` (named by the
  IST date it was made, e.g. the 03:00 IST backup on 30 Nov is `notices-2026-11-30`), last 7 kept,
  each checked with `PRAGMA integrity_check`. Result lines go to `logs/backup.log`.
  A one-off backup made by hand before a deploy goes in the same folder with a
  name starting `pre-` (e.g. `pre-v7-notices-2026-12-19T194059IST.db.gz`); the
  daily run deletes those once they are more than 7 days old, so no backup is kept
  longer than PRIVACY.md says.
- Security updates install automatically every day. If one needs a reboot
  (e.g. a new kernel), the server reboots at 03:30 IST and the service starts again.
- 1 GiB swap file, journal capped at 200 MB and one month (so logs with chat IDs
  don't stay longer than PRIVACY.md says).
- The backup and reboot times assume the server clock is UTC (the default on
  cloud images). Alerts and the 9:00 check-in always use IST; `app.log` times
  are UTC; `scripts/vm_status.sh` shows log times in IST.

### Example: Azure

The helper scripts (`scripts/deploy.sh`, `scripts/vm_status.sh`,
`scripts/azure_allow_my_ip.sh`) use the Azure CLI (`az login`) and the resource
names below, which are set in `scripts/azure_env.sh`. If yours differ, change
them there. The SSH key is `~/.ssh/exam_alert_azure` unless you set
`EXAM_ALERT_SSH_KEY`.

Everything is in one resource group, `rg-exam-alert`. Azure for Students
subscriptions only allow a few regions; pick one your subscription offers.

| Resource | Name | Details |
|---|---|---|
| Virtual machine | `vm-exam-alert` | Standard_B2ats_v2 (2 vCPU, 1 GiB RAM), Ubuntu 24.04 LTS, admin user `azureuser`, SSH key login only (passwords disabled), auto-shutdown off |
| OS disk | `osdisk-exam-alert` | Premium SSD, 64 GiB (P6) |
| Public IP | `pip-exam-alert` | Standard, static |
| Network | `vnet-exam-alert`, `vm-exam-alertVMNic` | private network and network card |
| Firewall (NSG) | `nsg-exam-alert` | one inbound rule, `allow-ssh-my-ip`: port 22 from your IP only. Nothing else is open. |
| Budget | `exam-alert-monthly` | ₹450 (about $5) a month on the subscription, email at 50% and 100% of actual cost (optional). The amount is in the subscription's billing currency, here rupees |

### Costs on Azure for Students (checked 26 Nov 2026)

Azure for Students gives $100 credit for 12 months, no card. Azure can't charge
anything beyond the credit; if the credit runs out, the subscription is disabled.

| Item | Free amount (first 12 months) | Monthly cost |
|---|---|---|
| B2ats v2 VM | 750 hours/month (enough for one VM 24/7) | $0 |
| P6 64 GiB SSD | 2 × P6 disks | $0 |
| Data out | 15 GB (12 months) + 100 GB (always) | $0 (this app uses well under 1 GB) |
| Network, firewall, budget | always free | $0 |
| **Standard static public IP** | **not free** | **about $3.65** ($0.005/hour) |
| **Total** | | **about $3.65/month, about $44/year from the credit** |

The OS disk is 64 GiB on purpose: smaller premium disks (P4, the 30 GiB
default) are not in the free list.

After the 12 free months (around Nov 2027) the same setup would cost about
$19/month (VM about $4.50, disk about $10.90, IP $3.65), so decide by then.

Check the spend: Azure portal → **Cost Management** → Cost analysis, and the
portal's **Education** page for remaining credit. Free-service usage shows up a
day or two after use.

### Update the code on the server

The server pulls from `REPO`, not from your computer, so push your commits first.
On Azure:

```bash
git push
scripts/deploy.sh           # git pull, pip install -r requirements.txt, restart, show the log
```

`deploy.sh` also installs a changed `deploy/exam-alert.service` or
`deploy/exam-alert.cron`. On any other server, log in and run:

```bash
sudo -u examalert -H git -C /opt/exam-alert pull --ff-only
sudo -u examalert -H /opt/exam-alert/venv/bin/pip install -q -r /opt/exam-alert/requirements.txt
sudo systemctl restart exam-alert
```

Changes to `.env` are not in git: copy the file again (see "Copy .env" below).

### Check status

On Azure:

```bash
scripts/vm_status.sh        # service state, uptime, disk, last backup, last 30 log lines
scripts/vm_status.sh 200    # more log lines
```

On the server itself:

```bash
sudo journalctl -u exam-alert -f                 # follow the log (UTC times)
sudo tail -f /opt/exam-alert/logs/app.log        # the app's own log
sudo systemctl restart exam-alert                # restart
```

On Azure, log in with `ssh -i ~/.ssh/exam_alert_azure azureuser@<VM IP>`. Get
the VM IP with
`az network public-ip show -g rg-exam-alert -n pip-exam-alert --query ipAddress -o tsv`.
The helper scripts look it up themselves (they need `az login`; or set
`EXAM_ALERT_HOST=<VM IP>`).

### When your IP changes (Azure)

SSH only accepts the IP in the firewall rule, and home IPs change. If SSH (or
`deploy.sh` / `vm_status.sh`) times out, run:

```bash
scripts/azure_allow_my_ip.sh
```

It points the firewall rule at your current IP and removes the old one. The app
keeps running either way; this only affects your SSH access.

### Copy .env (first setup, and after changing the token, chat ID or access settings)

Set `SRV` to the server's admin login, then copy the file and restart the
service (this also starts it the first time):

```bash
SRV=admin@<server IP>
# Azure: SRV=azureuser@$(az network public-ip show -g rg-exam-alert -n pip-exam-alert --query ipAddress -o tsv)
scp .env $SRV:.env.upload
ssh $SRV 'sudo install -o examalert -g examalert -m 600 ~/.env.upload /opt/exam-alert/.env && shred -u ~/.env.upload && sudo systemctl restart exam-alert'
```

Add `-i ~/.ssh/your_key` to `scp` and `ssh` if the key isn't your default one
(on Azure: `-i ~/.ssh/exam_alert_azure`).

### Alert when the app stops (healthchecks.io)

The daily check-in only tells you the app is alive once a day, and a stopped
app can't send anything. For a faster alert, use a free
[healthchecks.io](https://healthchecks.io) check as a dead man's switch:

1. Create a check with **Period 5 minutes** and **Grace 10 minutes**, and turn on
   the alert you want (email, Telegram, ...).
2. Put its ping URL in the server's `.env` as `HEALTHCHECK_URL=...` and restart
   the service.

Then the app:

- pings `<url>/start` when it starts;
- pings `<url>` every 5 minutes, but only while it is healthy: at least one
  region check finished in the last 10 minutes and the alert sender ran in the
  last 5 minutes. The ping carries nothing else (no counts, no IDs);
- sends nothing when it stops, so a stopped service, a crash, a hung scheduler
  or a VM that is down all end in an alert after about 15 minutes.

A slow or unreachable healthchecks.io never delays checks or alerts: the ping
runs on its own thread with a 5-second timeout and errors only go to the log.
The URL is replaced with `***` in the logs. Leave `HEALTHCHECK_URL` empty to
turn this off.

To add (or replace) the URL on the server without it showing on screen or in
your shell history, set `SRV` as in "Copy .env" below, run these, and paste the
URL at the prompt (nothing is shown while you paste; press Enter):

```bash
printf 'Ping URL: '; read -rs HC; echo
```

```bash
ssh $SRV 'sudo -u examalert sh -c "f=/opt/exam-alert/.env; sed -i /^HEALTHCHECK_URL=/d \$f; tail -c1 \$f | read -r _ || echo >> \$f; cat >> \$f" && sudo systemctl restart exam-alert' <<< "HEALTHCHECK_URL=$HC"; unset HC
```

The URL goes to the server through SSH's input, never on a command line, and
the service restarts with it. Copying `.env` from your computer (below)
replaces the server's file, so run this again afterwards if your local `.env`
has no `HEALTHCHECK_URL`.

To test it, stop the service for about 20 minutes (`sudo systemctl stop
exam-alert`), check that the alert arrives, then start it again.

### Bot menu and description

`scripts/set_bot_profile.py` sets the command menu Telegram shows (the owner's chat
also gets the owner commands), the bot's description and its short description. Run it
on the server, where `.env` is. Without `--apply` it only prints the texts:

```bash
sudo -u examalert /opt/exam-alert/venv/bin/python /opt/exam-alert/scripts/set_bot_profile.py
sudo -u examalert /opt/exam-alert/venv/bin/python /opt/exam-alert/scripts/set_bot_profile.py --apply
```

Change the texts at the top of the script for your own bot first.

### Preview the message layout

`scripts/send_preview.py` makes sample messages with the app's own code (an RRB
alert on many regions, a UPSC alert, an alert with an update line, two IBPS alerts, an
RBI alert, the daily check-in and `/help`) in a throwaway database, and sends them, each marked
`PREVIEW`, to the owner chat only. It never opens the live database. Without
`--send` it only prints them; `--only ibps,rbi` picks some of them by name:

```bash
sudo -u examalert /opt/exam-alert/venv/bin/python /opt/exam-alert/scripts/send_preview.py
sudo -u examalert /opt/exam-alert/venv/bin/python /opt/exam-alert/scripts/send_preview.py --send
```

### Stop or delete the Azure VM

Pause (no alerts while paused; the static IP still costs about $3.65/month):

```bash
az vm deallocate -g rg-exam-alert -n vm-exam-alert
az vm start -g rg-exam-alert -n vm-exam-alert      # resume later
```

Delete everything (no more cost at all). Copy the database first if you want to
keep the alert history, e.g. to run it on another machine:

```bash
IP=$(az network public-ip show -g rg-exam-alert -n pip-exam-alert --query ipAddress -o tsv)
ssh -i ~/.ssh/exam_alert_azure azureuser@$IP 'sudo systemctl stop exam-alert && sudo cp /opt/exam-alert/data/notices.db /tmp/notices.db && sudo chmod 644 /tmp/notices.db'
scp -i ~/.ssh/exam_alert_azure azureuser@$IP:/tmp/notices.db data/notices.db
az group delete -n rg-exam-alert --yes                     # VM, disk, IP, network: all gone
az consumption budget delete --budget-name exam-alert-monthly   # optional
```

If you added a deploy key, remove it on GitHub too (repo Settings → Deploy keys).

## 7. Run in the background on a Mac (launchd)

Good for trying it out or if your Mac is always on; for alerts around the clock,
use a server (section 6). Run only one copy at a time: to move between machines,
stop the old copy and copy its `data/notices.db` to the new one, so notices
already alerted aren't sent again.

Install (starts now, starts again at every login, restarts automatically if it crashes):

```bash
cd "/path/to/Exam Alert"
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
off". A closed lid still sleeps. For 24/7 use, run it on a server (section 6).

## 8. Run 24/7 on Windows (Task Scheduler)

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

## 9. Test

```bat
python -m pytest -q
```

The tests never talk to the real Telegram. `tests/fake_telegram.py` is a small
fake Bot API server (sendMessage, editMessageText, getUpdates, 403 for blocked
chats); the end-to-end tests run the bot against it, including
`python -m exam_alert` itself, and the whole access flow: a stranger's `/start`,
the owner's request message, `/allow`, the welcome, a matching alert, `/deny`. To try the bot by hand without Telegram:

```bash
python -m tests.fake_telegram --port 8081      # in one terminal
TELEGRAM_API_BASE=http://127.0.0.1:8081 TELEGRAM_BOT_TOKEN=123456:fake-token-for-tests \
  TELEGRAM_CHAT_ID=1 python -m exam_alert --db /tmp/test.db --env-file /dev/null
```

Never start the real bot on a second computer while another copy is running.

## Adding a source

Add an entry to `sources.yaml`:

```yaml
  - name: Some Board          # unique; stored in the database, don't rename later
    label: Some Board         # short name shown in alerts
    board: rrb                # exam board, a key of BOARDS in exam_alert/boards.py
    url: https://example.gov.in/notices
    selector: "ul.latest-news li"   # one element per notice
    check_interval_minutes: 30
```

A new board needs an entry in `BOARDS` in `exam_alert/boards.py` (and, for following
its exams by name, entries in `EXAMS`). A new source's first check records what is on the
page without alerting anyone, and people get a new board only after choosing it.
`html_list` has more options for pages that need them (a title made of several parts, a
date, `exclude` for notices to record without an alert): see the top of
`exam_alert/adapters/html_list.py`.

Certificates are always checked. A failed SSL handshake is retried like any other
connection problem, with the check still on, and then counts as a failed check. Only if a
site's certificate is really broken, set `verify_ssl: false` on that one source: it is then
read without the check (someone on the way could change the page), and every check logs a
warning. No source needs this today.

Open the page in a browser, right-click a notice, choose **Inspect**, and pick a
selector that matches every notice row. If a site can't be handled by a
selector, write a custom adapter (see `exam_alert/adapters/__init__.py`).

## Files it writes (all ignored by git)

- `.env`: your bot token and chat ID
- `data/notices.db`: SQLite database of seen notices, the owner's `/allow` list, the users and their
  filters, what was sent to which chat, sent alert messages (kept for editing
  their region list), check history, and queued health messages. Delete it to
  start over (the next run makes a new baseline). Upgrading from an older
  version happens on start and keeps everything; earlier alerts count as sent
  to the owner.
- `data/notices.lock`: stops two copies running at once
- `logs/app.log`: detailed log, rotated at 1 MB, last 5 files kept (about a month
  with one source list like this one). The bot token and `HEALTHCHECK_URL` are always replaced with `***`.

## Known limitations

- Alerts arrive up to about 15 minutes after RRB posts (each region is checked
  every 15 minutes), plus any time the app isn't running (e.g. while the server
  reboots). The first region to be checked triggers the alert; the region list
  then fills in by edits.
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
  alert (e.g. while the app was stopped) gives one extra "Late region" alert for
  those regions.
- Alerts sent before the fast-alerts update, or in an older layout (before the
  one-notice-per-message layout of Dec 2026), are never edited; regions that
  appear for them within 3 hours are only recorded.
- Someone who joins gets only notices found after that. A person filtering by
  region gets a notice when it first appears on one of *their* regions, even if
  other regions had it earlier.
- An RRB title without a CEN in it (rare) never matches `/follow`; use `/region`,
  `/category` or `/all` for those. A UPSC title that doesn't name a known exam (for
  example a recruitment for a ministry post) never matches `/follow`; `/exam upsc` gets it.
- UPSC is read from the data embedded in its home page (the site relaunched in Nov 2026).
  If UPSC changes that, the page shows no notices, which counts as a failed check: the
  owner gets the usual warning after a few in a row.
- The UPSC list has no tabs, so its stage (pre, exam, post) is guessed from words in the
  title and can be wrong or missing. The same goes for IBPS.
- The IBPS home page shows only its 4 newest notices, so it is checked every 5 minutes, and
  the longer Recent Updates page every 15. That page doesn't list everything, so a notice
  can still be missed if IBPS posts more than 4 within 5 minutes. When IBPS removes one, an
  older one moves up; it is recorded without an alert if it is more than 7 days old.
- A notice on both IBPS pages is one alert because its text and date are the same on both
  (`match_selector`). If IBPS ever words it differently on the two, it is alerted twice.
- RBI notices about contract posts (titles with engagement, consultant, pharmacist, contract,
  part-time, young professional or intern, as whole words) are recorded but never alerted; the list is
  `exclude` in `sources.yaml`. A real exam with one of those words in its title would be
  left out too.
- RBI's site has bot protection. If it answers with a CAPTCHA page, the bot doesn't try to
  solve it: the check counts as failed, with the usual warning after a few in a row.

## License

MIT, see [LICENSE](LICENSE). Copyright (c) 2026 Sanskar Singh.
