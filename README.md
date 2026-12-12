<img src="assets/banner.png" width="100%" alt="Telegram schedule reminder bot" />

# Telegram Schedule Reminder Bot

A private Telegram bot that messages you the moment each activity in your timetable starts,
keeps reminding you until you respond, and tracks what you completed, skipped, or moved.

- Week 1 (19–25 October 2026, Asia/Kolkata) is already loaded in `schedule.json`.
- Later weeks (through 30 November) are added as new files. **No code changes needed.**
- Only **your** Telegram user ID can use the bot. Everyone else is rejected.

> **Reminders only arrive while `bot.py` is running.** A laptop that is asleep or off sends nothing.
> For reliable reminders, run it on an always-on computer or server (see [Section 8](#8-keep-it-running-when-your-laptop-is-off)).

---

## How the reminders behave

| Moment | What happens |
|---|---|
| A task's start time (checked every 5 s) | Instant reminder with time, date, task, action, and buttons: ✅ Done · ▶️ Start · ⏭️ Skip · 🕒 Reschedule |
| You do nothing | **+5 min, +10 min, +15 min:** a "STILL PENDING" nag. **After that, a "NO RESPONSE" nag every 1 minute.** |
| You tap Start, Done, Skip or Reschedule | Nagging stops immediately |
| The task's end time passes | Nagging stops (it never nags past the end of the block) |

Old nag messages are deleted as new ones arrive, so the chat holds one live reminder, not 250.

**Not nagged** (one reminder only): sleep targets, exams, free time, breaks, and anything marked
*optional* or *conditional* (e.g. "Gym, only if rested"). Change this in `schedule.json` → `settings.nag`.
Set `"first_count": 0` for every-minute nagging from the start, or `"first_count": 999` for 5-minute nagging only.

**If the bot was offline** it does *not* replay old reminders. It sends one message listing what it missed
(marked overdue in `/status`), then sends a "late reminder" for whatever block is running now, and carries on.

**Other rules**
- Reminders are suppressed while a (not skipped) exam is in progress.
- A daily summary arrives at 21:30 (completed / skipped / remaining + one suggestion). It is not sent during an exam or after that day's bedtime.
- Halfway check-ins and end-of-task prompts exist but are **off by default** (`halfway_checkin`, `completion_prompt`).
- Uncertain items stay uncertain: Friday's and Saturday's NPTEL exams show **"❓ Not confirmed"**, Thursday's gym is **conditional**, Friday's late review is **optional**, and Sunday's "Evening" block has **no invented time**.
- If two tasks overlap, `/today` shows a **⚠️ Conflicts** section instead of dropping either.

---

## Commands

| Command | What it does |
|---|---|
| `/start`, `/help` | Explain the bot and commands |
| `/today`, `/tomorrow`, `/week` | Timetable with ✅ done · ⏭️ skipped · ▶️ in progress · ⚠️ overdue · ⏳ upcoming |
| `/next` | What is happening now and what is next |
| `/status` | Completed, pending, skipped, overdue, in progress |
| `/done` | Tap the task you finished |
| `/skip` | Tap a task to skip; then optionally reply with a reason |
| `/reschedule` | Tap a task, then pick *in 15 min / 30 min / 1 h / 2 h / tomorrow same time*, or type a time (`7:30 pm`, `19:30`, `+45`, `1h30m`, `tomorrow 7am`) |
| `/pause [30m\|2h]` | Pause reminders (buttons if you give no duration) |
| `/resume` | Resume reminders |
| `/backup` | Sends you a copy of the task database |

---

## 1. Windows setup

You need **Python 3.11 or newer** (check: `py --version`). Install it from <https://www.python.org/downloads/>
and tick **"Add python.exe to PATH"** if it is missing.

Open **PowerShell** in the folder that contains `bot.py`:

```powershell
cd C:\path\to\reminder-bot

# create an isolated environment and install dependencies
py -m venv .venv
.venv\Scripts\python.exe -m pip install --upgrade pip
.venv\Scripts\python.exe -m pip install -r requirements.txt

# create your private config file
copy .env.example .env
notepad .env
```

I use `.venv\Scripts\python.exe` directly so you never need to "activate" the environment
(which PowerShell's script policy sometimes blocks). If you prefer activating it: `.venv\Scripts\Activate.ps1`.

## 2. Validate the schedule (no Telegram needed)

```powershell
.venv\Scripts\python.exe bot.py --check
```

Expected: `OK: 7 days (2026-10-19 to 2026-10-25), 69 tasks ...` and `No time conflicts found.`
Any mistake in a schedule file is reported with the file, date, and task.

## 3. Create the bot with BotFather

1. In Telegram, open **@BotFather** (the one with the blue verified tick).
2. Send `/newbot`, choose a display name, then a username ending in `bot`.
3. BotFather replies with a **token** like `123456789:AAH...`. Copy it into `.env` as `TELEGRAM_BOT_TOKEN=`.
4. **Treat the token like a password.** Never paste it in a chat, screenshot, or GitHub.
   If it ever leaks: BotFather → `/revoke` → choose the bot → you get a new token; update `.env`.

## 4. Get your Telegram user ID (without third-party bots)

1. Open your new bot in Telegram, press **Start**, and send `hi`.
2. Put the token in `.env`, then run:
   ```powershell
   .venv\Scripts\python.exe bot.py --find-my-id
   ```
3. It prints `User ID 123456789 (first name: ...)`. That number goes in `.env` as `AUTHORIZED_USER_ID=`.
   It runs only on your computer and shows only people who messaged *your* bot.

## 5. Configure `.env`

```ini
TELEGRAM_BOT_TOKEN=123456789:your-token-from-botfather
AUTHORIZED_USER_ID=123456789
```

`.env` is listed in `.gitignore`. The token and your ID are never in the source code,
and the logger masks anything that looks like a token.

## 6. Test without sending anything (dry-run)

Dry-run uses a **simulated clock** and prints messages to the console instead of Telegram.
It needs no token and uses a separate database (`data/dry_run.sqlite3`).

```powershell
# watch Monday 7:00 AM: instant reminder, then 5-min nags, then 1-min nags (clock runs 60x faster)
.venv\Scripts\python.exe bot.py --dry-run --fresh --now "2026-10-19 06:59" --speed 60 --until "2026-10-19 07:25"
```

Interactive mode (run without `--until`) lets you type the same commands as Telegram:
`today`, `tomorrow`, `week`, `status`, `next`, `list`, `done N`, `start N`, `skip N reason`,
`resched N 7:30pm`, `pause`, `resume`, and `time 2026-10-19 07:20` to **jump the clock**
(this simulates the bot having been offline, so you can see the missed-reminder message).

```powershell
.venv\Scripts\python.exe bot.py --dry-run --fresh --now "2026-10-19 06:58" --speed 30
```

Run the automated tests:

```powershell
.venv\Scripts\python.exe -m pip install pytest
.venv\Scripts\python.exe -m pytest -v
```

## 7. Run the bot for real

```powershell
.venv\Scripts\python.exe bot.py
```

You should receive "🟢 Reminder bot online" in Telegram. Send `/today`. Stop with **Ctrl+C** (it shuts down cleanly).
Logs go to the console and to `logs\bot.log` (rotated).

**Restarts are safe.** Every reminder is recorded in SQLite *before* it is sent, so a restart cannot repeat it.

### Backing up your task history

```powershell
.venv\Scripts\python.exe bot.py --backup           # writes backups\reminders-YYYYMMDD-HHMMSS.sqlite3
```

or send `/backup` in Telegram. To restore, stop the bot and copy a backup over `data\reminders.sqlite3`.

## 8. Keep it running when your laptop is off

The bot is a normal program: **no program running, no reminders.** Pick one:

**A. A cheap always-on Linux server (recommended, ~₹300–500/month or a free-tier VM).**
Any small VPS works (Oracle Cloud free tier, Hetzner, DigitalOcean, AWS Lightsail, a Raspberry Pi at home).

```bash
sudo apt update && sudo apt install -y python3 python3-venv git
sudo useradd -r -m -d /opt/reminder-bot botuser
# copy the project folder to /opt/reminder-bot (scp / git / WinSCP), then:
cd /opt/reminder-bot
sudo -u botuser python3 -m venv .venv
sudo -u botuser .venv/bin/pip install -r requirements.txt
sudo -u botuser cp .env.example .env && sudo -u botuser nano .env      # token + user ID
sudo -u botuser .venv/bin/python bot.py --check
```

Create `/etc/systemd/system/reminder-bot.service`:

```ini
[Unit]
Description=Telegram schedule reminder bot
After=network-online.target
Wants=network-online.target

[Service]
User=botuser
WorkingDirectory=/opt/reminder-bot
ExecStart=/opt/reminder-bot/.venv/bin/python bot.py
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now reminder-bot
sudo systemctl status reminder-bot          # should say "active (running)"
journalctl -u reminder-bot -f               # live logs
# nightly database backup (as botuser):  crontab -e
# 0 3 * * * cd /opt/reminder-bot && .venv/bin/python bot.py --backup
```

**B. A Windows PC that stays on** (home desktop). Task Scheduler → *Create Task* → trigger *At startup*
→ action: Program `C:\path\to\reminder-bot\.venv\Scripts\python.exe`, Arguments `bot.py`,
Start in `C:\path\to\reminder-bot` → tick *Run whether user is logged on or not* → Settings: *If the task fails, restart every 1 minute*.
Disable sleep in Windows power settings.

**C. A container host (Railway, Fly.io, Render).** Attach a **persistent volume** and set `DB_PATH` to a path on it.
Without one, the task history is wiped on every redeploy, so statuses reset and a restart right after a reminder
could repeat it. Set the two variables in the host's dashboard instead of using a `.env` file.

Do not run two copies with the same token at once: Telegram will reject one with a `Conflict` error.

## 9. Add Week 2 and later weeks (through 30 November)

Everything in `schedule.json` stays as is. Each new week goes in its **own file** in the `schedules\` folder.
All files are loaded automatically at startup.

```powershell
.venv\Scripts\python.exe bot.py --new-week 2026-10-26     # creates schedules\week-2026-10-26.json
notepad schedules\week-2026-10-26.json                    # fill it in
.venv\Scripts\python.exe bot.py --check                   # validate before restarting
```

Then restart the bot (Ctrl+C, run it again; on a server: `sudo systemctl restart reminder-bot`).
Repeat with `2026-11-02`, `2026-11-09`, `2026-11-16`, `2026-11-23`, `2026-11-30`.

### File format

```json
{
  "days": {
    "2026-10-26": {
      "note": "Week 2 - Monday",
      "tasks": [
        { "start": "05:00", "end": "06:00", "title": "Gym", "category": "gym",
          "action": "Warm up, finish your workout, log it." },
        { "start": "07:00", "end": "11:30", "title": "Exam preparation", "category": "study" },
        { "start": "14:00", "end": "17:00", "title": "NPTEL exam", "category": "exam",
          "unconfirmed": "Venue to be confirmed" },
        { "start": "22:00", "end": "23:00", "title": "Review mistakes", "category": "review", "optional": true },
        { "start": "05:00", "end": "06:00", "title": "Gym", "category": "gym", "conditional": "only if rested" },
        { "when": "Evening", "title": "Relax and prepare", "category": "free" },
        { "start": "22:30", "title": "Sleep target", "category": "sleep" }
      ]
    }
  }
}
```

| Field | Meaning |
|---|---|
| `start`, `end` | 24-hour `HH:MM` (shown as 12-hour). `end` is optional. `"24:00"` = midnight at the end of that day. |
| `title` | Required |
| `category` | `gym` `routine` `meal` `study` `college` `client` `exam` `sleep` `break` `free` `review` `planning` `commute` `other`. Sets the header emoji, default action, and nag behaviour. |
| `action` | The 🎯 instruction in the reminder. Optional; each category has a default. |
| `optional` | `true` = clearly labelled optional, never nagged, never counted as overdue. |
| `conditional` | Text such as `"only if rested"`. Treated like optional. |
| `unconfirmed` | Shows "❓ Not confirmed: …" in the reminder and `/today`. Delete the line once confirmed. |
| `when` | Label for a task with **no start time** (e.g. `"Evening"`). Shown in `/today`, no reminder. Add a `start` later to enable one. |
| `remind` | `false` = list it but never send a reminder |
| `nag` | `true` / `false` overrides the category default for this task |
| `allow_overlap` | `true` = do not report this task as a conflict |
| `id` | Optional stable ID. The default is date + title, e.g. `2026-10-19_gym` |

**Correcting a time later:** edit `start`/`end` in the file and restart. If the task has not fired yet it will fire
at the new time. If it already fired today, use `/reschedule` in Telegram instead.
Dates must be unique across all files (a duplicate date is reported as an error).

Global settings (nag timing, summary time, brand name, halfway check-ins) live in the `settings` block of `schedule.json`.

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| `Configuration error in .env` | Fill in both values; the user ID is digits only |
| `Conflict: terminated by other getUpdates request` | Another copy of the bot is running with the same token. Stop it. |
| No reminders | Is `bot.py` still running? Did the laptop sleep? Is `/pause` active? (`/status` shows ⏸️) |
| `unknown timezone` | `pip install tzdata` (already in `requirements.txt`) |
| Stranger messages the bot | They get "Not authorized" and the attempt is logged with their ID only |

## Project files

| File | Purpose |
|---|---|
| `bot.py` | The bot (Telegram handlers, scheduler tick, SQLite, dry-run, CLI tools) |
| `schedule.json` | Settings + Week 1 timetable |
| `schedules/` | Extra week files (Week 2 onward) |
| `.env.example` | Template for your secrets (copy to `.env`) |
| `requirements.txt` | Dependencies: python-telegram-bot (with APScheduler job queue), python-dotenv, tzdata |
| `tests/test_bot.py` | Automated tests (no network required) |
| `data/` `logs/` `backups/` | Created at runtime. Git-ignored |
