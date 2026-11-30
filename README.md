# Train Ticket Monitor — Flytoday & Alibaba

Two ways to run it — pick one:

1. **GUI app (recommended):** double-click **`start_gui.bat`**.
   A window opens where you manage rules with date ranges, time windows and prices — no editing files.
2. **Simple script:** double-click **`start.bat`** and edit the SETTINGS block in
   `train_ticket_monitor.py` by hand.

A "rule" says: which sites (Flytoday / Alibaba), which route, a **date range**, a **departure
time window**, the **max price**, and the number of passengers. When a matching train has
enough free seats, you get:

- 🔊 repeated sound beeps
- 🪟 an always-on-top popup, centered on screen, with a button that opens the booking page
- 🔔 a Windows toast notification
- ✈️ an optional Telegram message (phone notification away from home)

Everything is also written to the log area in the window (and `monitor_gui.log`).

## Using the GUI

- **Add rule** — one search rule. In the dialog you choose:
  - *Sites*: Flytoday, Alibaba, or both.
  - *From / To city*: dropdowns with every train city (139 cities, fetched live from both
    sites and cached in `monitor_cities.json`, refreshed weekly). Cities marked
    "(Flytoday only)" are automatically skipped on Alibaba. For unusual cases you can
    instead paste **any** search URL from either site's address bar in *Search URL*.
  - *From / To date*: type dates as Jalali like `1405/09/10` **or** Gregorian like `2026-11-30`.
    A range of days is checked day by day (up to 45 days).
  - *Departure time from/to*: only trains leaving inside this window trigger alerts.
  - *Max price*: a number plus a **Rial/Toman** unit selector — write `3000000 Toman` or
    `30000000 Rial`, both are the same.
  - *Passengers*: alert only when at least this many seats are free.
  - *Exclude trains with*: keywords whose train names must **never** alert, comma separated,
    e.g. `سالنی, 4 ستاره, 5 ستاره, چهار تخته, شیش تخته`. Matching is tolerant: it ignores
    spaces, treats `4ستاره` like `4 ستاره`, unifies `ی`/`ي` spelling, and understands number
    words (`چهار` = `4`, `شیش` = `6`). You can also exclude a company name (e.g. `فدک`).
- **Edit / Delete** — select a row in the table first.
- **Check now** — restart checking immediately (rules are re-read every cycle, so edits apply
  even while it runs).
- **Start / Stop** — the checking loop. ▶ Start begins checking every N seconds.
- **⚙ Settings** — check interval, how often to repeat the alert while a ticket is still
  available, popup auto-close, and Telegram token/chat.
- Everything you set is saved to `monitor_settings.json` automatically and restored next time.

## Watching another day or route

In the GUI: **Add rule** and pick the dates. For the simple script instead, edit
`SEARCH_URLS` in `train_ticket_monitor.py`:

- Flytoday: `departureDate=2026-12-01` (Gregorian date)
- Alibaba: `departing=1405-09-10` (Jalali/شمسی date — the tool converts it automatically)

For another route, do one search on the site, copy the address-bar URL, and paste it as a new line.
The script auto-detects Flytoday vs Alibaba from the URL.

## Optional: Telegram alerts on your phone

1. In Telegram, talk to **@BotFather** → `/newbot` → copy the token it gives you.
2. Send any message to your new bot.
3. Open `https://api.telegram.org/bot<TOKEN>/getUpdates` in a browser and copy the `"chat": {"id": ...}` number.
4. In the GUI open **⚙ Settings** and paste both values (or fill the two `TELEGRAM_*` lines
   in the script's SETTINGS block).

## Other ways to run it

```
start.bat --once          one check, list every train found, then exit
start.bat --test-alert    fake alert to verify popup / sound / toast / Telegram work
```

## Good to know

- An alert only fires when the train **has enough free seats** for your passenger count **and**
  the price is within the limit — sold-out trains never trigger it.
- If Windows **Do Not Disturb** (استراحت / حالت تمرکز) is on, toasts are hidden by Windows; the
  script warns you about this at startup. Popup + sound still work.
- If the sites start refusing requests (HTTP 403/429, too many requests), increase the check
  interval in ⚙ Settings. A 60-second interval from one PC is normally fine.
- Long date ranges mean more requests per cycle; a 45-day range on both sites is about 90
  searches and still finishes in under a minute.
- When seats open up they are often gone in minutes — when you hear the beep, go book right away.
- If your internet drops it keeps retrying and tells you in the log.
