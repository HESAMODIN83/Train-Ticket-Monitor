#!/usr/bin/env python3
"""
Train ticket monitor for Flytoday.ir and Alibaba.ir.

Every CHECK_INTERVAL_SECONDS it asks both sites for the trains on the searches
you pasted into the SETTINGS block below.  When a train has free seats AND its
price is at most MAX_PRICE_RIAL, it notifies you with:

  * a highlighted message in this window + sound beeps
  * an always-on-top popup with a button that opens the booking page
  * a Windows toast notification
  * a Telegram message (only if TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID are set)

Run:      double-click  start.bat        (or:  python train_ticket_monitor.py)
Options:  --once         check one time, print every train it found, then exit
          --test-alert   send a fake alert so you can check that notifications work
"""

import base64
import logging
import logging.handlers
import os
import subprocess
import sys
import threading
import time
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime
from html import escape as xml_escape
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import requests

try:
    import tkinter as tk
    from tkinter import ttk
except Exception:  # tkinter is optional: without it you still get the other alerts
    tk = None
try:
    import winsound
except Exception:  # not on Windows
    winsound = None

# ─────────────────────────────── SETTINGS (edit these) ───────────────────────────────

# Paste the search page URLs from your browser's address bar, one per line.
# To watch another day just change the date inside the URL:
#     Flytoday  ->  departureDate=2026-12-01     (Gregorian date)
#     Alibaba   ->  departing=1405-09-10         (Jalali date)
# You can add or remove lines freely; both sites can be mixed in this list.
SEARCH_URLS = [
    "https://www.flytoday.ir/train/tehran-mashhad?origin=1&destination=191&departureDate=2026-12-01&adt=1&chd=0&inf=0&genderType=3&lang=fa&search=tehran-mashhad",
    "https://www.flytoday.ir/train/tehran-mashhad?origin=1&destination=191&departureDate=2026-12-02&adt=1&chd=0&inf=0&genderType=3&lang=fa&search=tehran-mashhad",
    "https://www.alibaba.ir/train/THR-MHD?adult=1&child=0&infant=0&ticketType=Family&isExclusive=false&departing=1405-09-10",
    "https://www.alibaba.ir/train/THR-MHD?adult=1&child=0&infant=0&ticketType=Family&isExclusive=false&departing=1405-09-11",
]

MAX_PRICE_RIAL = 30_000_000       # alert for tickets costing this much or less (Rial). 30,000,000 Rial = 3,000,000 Toman
CHECK_INTERVAL_SECONDS = 60       # seconds between checks
REPEAT_ALERT_SECONDS = 300        # while a matching ticket is still available, remind you again after this long
POPUP_AUTO_CLOSE_SECONDS = 120    # the alert popup closes itself after this long

# Optional: also get the alert on your phone. Leave both empty to disable.
#   1. In Telegram, talk to @BotFather -> /newbot -> copy the token it gives you.
#   2. Send any message to your new bot, then open
#      https://api.telegram.org/bot<TOKEN>/getUpdates and copy "chat": {"id": ...}
TELEGRAM_BOT_TOKEN = ""
TELEGRAM_CHAT_ID = ""

# ─────────────────────────────────── END OF SETTINGS ───────────────────────────────────

USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36")
TIMEOUT = (10, 30)                # (connect, read) seconds per web request
OUTAGE_ALERT_AFTER = 5            # tell you when this many checks in a row all failed

log = logging.getLogger("train_monitor")


# ───────────────────────────────── calendar helpers ─────────────────────────────────

def jalali_to_gregorian(jy: int, jm: int, jd: int) -> date:
    """Jalali (شمسی) date -> Gregorian date. Standard 33-year-cycle algorithm."""
    jy += 1595
    days = -355668 + 365 * jy + (jy // 33) * 8 + ((jy % 33) + 3) // 4
    days += (jm - 1) * 31 if jm < 7 else 186 + (jm - 7) * 30
    days += jd
    gy = 400 * (days // 146097)
    days %= 146097
    if days > 36524:
        days -= 1
        gy += 100 * (days // 36524)
        days %= 36524
        if days >= 365:
            days += 1
    gy += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        gy += (days - 1) // 365
        days = (days - 1) % 365
    leap = gy % 4 == 0 and (gy % 100 != 0 or gy % 400 == 0)
    month_days = [31, 29 if leap else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]
    gd, gm = days + 1, 1
    while gd > month_days[gm - 1]:
        gd -= month_days[gm - 1]
        gm += 1
    return date(gy, gm, gd)


def gregorian_to_jalali(d: date) -> tuple[int, int, int]:
    """Gregorian date -> (jy, jm, jd)."""
    gy, gm, gd = d.year, d.month, d.day
    month_starts = [0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334]
    jy = 979
    gy -= 1600
    y = gy + 1 if gm > 2 else gy
    days = (365 * gy + (y + 3) // 4 - (y + 99) // 100 + (y + 399) // 400
            - 80 + gd + month_starts[gm - 1])
    jy += 33 * (days // 12053)
    days %= 12053
    jy += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        jy += (days - 1) // 365
        days = (days - 1) % 365
    if days < 186:
        return jy, 1 + days // 31, 1 + days % 31
    return jy, 7 + (days - 186) // 30, 1 + (days - 186) % 30


def parse_date(text: str) -> date:
    """'2026-12-01' (Gregorian) or '1405-09-10' (Jalali) -> Gregorian date."""
    y, m, d = (int(part) for part in text.strip().split("-"))
    return date(y, m, d) if y >= 1600 else jalali_to_gregorian(y, m, d)


def jalali_label(d: date) -> str:
    return "{:04d}/{:02d}/{:02d}".format(*gregorian_to_jalali(d))


def rial(amount: int) -> str:
    return f"{amount:,} Rial"


# ─────────────────────────────────── site clients ───────────────────────────────────

class SiteError(Exception):
    """The site could not be asked (network problem, block, changed reply format)."""


@dataclass
class Ticket:
    site: str
    day: date                 # departure day (Gregorian)
    train: str
    departure: datetime
    arrival: datetime | None
    seats: int                # free seats right now
    price: int                # Rial, what you actually pay (discount included)
    full_price: int           # Rial, before discount
    passengers: int           # seats needed for the passengers in your search
    company: str
    kind: str
    url: str                  # the page where it can be bought
    raw: str = ""             # all name text (wagon + type + company), for keyword filters
    book_url: str = ""        # direct link to THIS train's booking form (empty if unknown)

    @property
    def key(self) -> tuple:
        return (self.site, self.day, self.train, self.departure.strftime("%H:%M"),
                self.price, self.kind)


def _json(response: requests.Response) -> dict:
    """Return the JSON body of a response, or raise a readable SiteError."""
    if response.status_code in (403, 429):
        raise SiteError(f"HTTP {response.status_code} - the site is refusing requests "
                        "(rate limit / anti-bot). Try a larger CHECK_INTERVAL_SECONDS.")
    if response.status_code != 200:
        raise SiteError(f"HTTP {response.status_code}")
    try:
        return response.json()
    except ValueError:
        snippet = response.text[:80].replace("\n", " ")
        raise SiteError(f"unexpected reply instead of JSON ({snippet!r})") from None


class Source:
    """One search URL from the SETTINGS block."""
    name = "?"

    def __init__(self, url: str):
        self.url = url
        parts = urlsplit(url)
        self.q = {k: v[0] for k, v in parse_qs(parts.query).items()}
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": USER_AGENT,
            "Accept-Language": "fa-IR,fa;q=0.9,en-US;q=0.8,en;q=0.7",
            "Accept-Encoding": "gzip, deflate",
        })

    def fetch(self) -> list[Ticket]:
        raise NotImplementedError


class Flytoday(Source):
    name = "Flytoday"
    API = "https://www.flytoday.ir/api/gateway/V2/DomesticRails/Search"

    def __init__(self, url: str):
        super().__init__(url)
        q = self.q
        self.origin, self.destination = int(q["origin"]), int(q["destination"])
        self.day = parse_date(q["departureDate"])
        adults, children = int(q.get("adt", 1)), int(q.get("chd", 0))
        self.passengers = adults + children
        self.body = {
            "sexCode": int(q.get("genderType", 3)),
            "adultsCount": adults,
            "childCount": children,
            "infantCount": int(q.get("inf", 0)),
            "isExclusive": str(q.get("isExclusive", "false")).lower() == "true",
            "tripType": "OneWay",
            "originDestination": [{"origin": self.origin, "destination": self.destination,
                                   "moveDate": self.day.isoformat()}],
        }
        self.headers = {
            "x-app": "www.flytoday.ir",
            "x-currency": "IRR",          # keep prices in Rial
            "x-origin": "https://www.flytoday.ir",
            "x-proxy-cache": "no-store",
            "x-path": url,
            "Origin": "https://www.flytoday.ir",
            "Referer": url,
        }
        self._warmed_up = False

    def fetch(self) -> list[Ticket]:
        if not self._warmed_up:
            # Load the page once so the site hands out its cookies, like a browser does.
            try:
                self.session.get(self.url, timeout=TIMEOUT)
            except requests.RequestException:
                log.debug("%s: page warm-up failed, trying the API anyway", self.name)
            self._warmed_up = True
        data = _json(self.session.post(self.API, json=self.body, headers=self.headers,
                                       timeout=TIMEOUT))
        if "itinerariesList" not in data:
            raise SiteError(f"unexpected reply from the search API: {str(data)[:120]}")
        now = datetime.now()
        tickets = []
        for group in data["itinerariesList"] or []:
            for it in group.get("itineraries") or []:
                departure = datetime.fromisoformat(it["moveDate"])
                if it.get("hasTrainedMoved") or departure < now:
                    continue
                tickets.append(Ticket(
                    site=self.name, day=departure.date(), train=str(it["trainNumber"]),
                    departure=departure,
                    arrival=datetime.fromisoformat(it["arrivalDate"]) if it.get("arrivalDate") else None,
                    seats=int(it.get("remainingSeats") or 0),
                    price=int(it["finalPrice"]), full_price=int(it["price"]),
                    passengers=self.passengers,
                    company=it.get("railCompanyName", ""), kind=it.get("trainType", ""),
                    url=self.url,
                    raw=f"{it.get('wagonName', '')} {it.get('trainType', '')} "
                        f"{it.get('railCompanyName', '')}",
                    book_url=("https://www.flytoday.ir/train/book/" + it["fareSourceCode"]
                              if it.get("fareSourceCode") else ""))
        return tickets


class Alibaba(Source):
    name = "Alibaba"
    API = "https://ws.alibaba.ir/api/v2/train/available"

    def __init__(self, url: str):
        super().__init__(url)
        q = self.q
        self.origin, self.destination = urlsplit(url).path.rstrip("/").split("/")[-1].split("-")
        self.day = parse_date(q["departing"])
        self.passengers = int(q.get("adult", 1)) + int(q.get("child", 0))
        self.body = {
            "departureDate": self.day.isoformat(),   # the API takes Gregorian dates
            "origin": self.origin,
            "destination": self.destination,
            "passengerCount": self.passengers,
            "isExclusiveCompartment": str(q.get("isExclusive", "false")).lower() == "true",
            "ticketType": q.get("ticketType", "Family"),
        }
        self.headers = {
            "Origin": "https://www.alibaba.ir",
            "Referer": "https://www.alibaba.ir/",
            "Accept": "application/json, text/plain, */*",
        }

    def fetch(self) -> list[Ticket]:
        data = _json(self.session.post(self.API, json=self.body, headers=self.headers,
                                       timeout=TIMEOUT))
        if not data.get("success"):
            raise SiteError(f"search refused: {str(data.get('error'))[:120]}")
        request_id = data["result"]["requestId"]
        result = {}
        for _ in range(8):                       # the search runs in the background: poll until done
            data = _json(self.session.get(f"{self.API}/{request_id}", headers=self.headers,
                                          timeout=TIMEOUT))
            result = data.get("result") or {}
            if result.get("isCompleted"):
                break
            time.sleep(1.5)
        # The passengers page is opened with the *search* request id; the site then shows the
        # trains of that search and pre-selects the one whose proposalId matches the URL query.
        passengers_page = (f"https://www.alibaba.ir/train/{self.origin}-{self.destination}"
                           f"/{request_id}/passengers")
        now = datetime.now()
        tickets = []
        for it in result.get("departing") or []:
            departure = datetime.fromisoformat(it["departureDateTime"])
            if departure < now:
                continue
            tickets.append(Ticket(
                site=self.name, day=departure.date(), train=str(it["trainNumber"]),
                departure=departure,
                arrival=datetime.fromisoformat(it["arrivalDateTime"]) if it.get("arrivalDateTime") else None,
                seats=int(it.get("seat") or 0),
                price=int(it["cost"]), full_price=int(it["fullPrice"]),
                passengers=self.passengers,
                company=it.get("companyName", ""), kind=it.get("wagonName", ""),
                url=self.url,
                raw=f"{it.get('wagonName', '')} {it.get('companyName', '')}",
                book_url=(f"{passengers_page}?proposalId={it['proposalId']}&"
                          f"departing={it['departureDateTime']}") if it.get("proposalId") else ""))
        return tickets


SITE_CLASSES = {"flytoday.ir": Flytoday, "alibaba.ir": Alibaba}


def build_sources() -> list[Source]:
    sources = []
    for url in SEARCH_URLS:
        if not url.strip():
            continue
        host = urlsplit(url).netloc.lower()
        cls = next((c for h, c in SITE_CLASSES.items() if host == h or host.endswith("." + h)), None)
        if cls is None:
            log.error("Unsupported URL (only flytoday.ir and alibaba.ir): %s", url)
            continue
        try:
            sources.append(cls(url))
        except (KeyError, ValueError) as exc:
            log.error("Could not read this URL (%s): %s", exc, url)
    return sources


# ───────────────────────────────── notifications ─────────────────────────────────

def describe(t: Ticket, with_names: bool = True) -> str:
    line = (f"{t.site} | {jalali_label(t.day)} ({t.day.isoformat()}) | train {t.train} "
            f"at {t.departure:%H:%M} | {t.seats} seats | {rial(t.price)}")
    if with_names:
        line += f" | {t.company} | {t.kind}"
    return line


def beep() -> None:
    if winsound is None:
        return

    def play():
        for _ in range(6):
            winsound.Beep(2500, 200)
            winsound.Beep(2000, 200)
            time.sleep(0.25)

    threading.Thread(target=play, daemon=True).start()


def toast(title: str, text: str) -> None:
    """Windows 10/11 toast notification (best effort - needs Windows PowerShell)."""
    xml = ('<toast><visual><binding template="ToastGeneric">'
           f'<text>{xml_escape(title)}</text><text>{xml_escape(text)}</text>'
           '</binding></visual><audio src="ms-winsoundevent:Notification.Looping.Alarm"/></toast>')
    script = f"""
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.UI.Notifications.ToastNotification, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
$xml = New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml(@'
{xml}
'@)
$toast = New-Object Windows.UI.Notifications.ToastNotification $xml
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("{{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}}\\WindowsPowerShell\\v1.0\\powershell.exe").Show($toast)
"""
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden",
             "-EncodedCommand", base64.b64encode(script.encode("utf-16-le")).decode()],
            capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        log.debug("Toast failed: %s", exc)


def dnd_active() -> bool:
    """True while Windows is set to Do Not Disturb (toasts are hidden then)."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        state = ctypes.c_int(0)
        ctypes.windll.shell32.SHQueryUserNotificationState(ctypes.byref(state))
        return state.value in (2, 5, 7)   # fullscreen / busy (DND) / quiet time
    except Exception:
        return False


_popup_busy = threading.Lock()


def _open_url(url: str, root: "tk.Tk") -> None:
    """Open a booking page in the default browser; copy the link if that fails."""
    opened = False
    try:
        os.startfile(url)                      # Windows: default browser
        opened = True
    except (OSError, AttributeError):
        try:
            opened = bool(webbrowser.open(url))
        except Exception:  # noqa: BLE001
            pass
    if not opened:
        root.clipboard_clear()
        root.clipboard_append(url)
        log.warning("Could not open the browser - the link was copied to the clipboard: %s", url)
    root.destroy()


def popup(title: str, lines: list[str], urls: list[str]) -> None:
    """Always-on-top window. One 'Open' button per booking page. Skipped if one is already open."""
    if tk is None or not _popup_busy.acquire(blocking=False):
        return

    def run():
        try:
            root = tk.Tk()
            root.title(title)
            root.attributes("-topmost", True)
            width, height = 760, 360
            screen_w = root.winfo_screenwidth()
            screen_h = root.winfo_screenheight()
            root.geometry(f"{width}x{height}+{(screen_w - width) // 2}+{(screen_h - height) // 2}")
            root.lift()
            root.focus_force()
            frame = ttk.Frame(root, padding=24)
            frame.pack(fill="both", expand=True)
            ttk.Label(frame, text=title, font=("Segoe UI", 18, "bold")).pack(anchor="w")
            body = ttk.Frame(frame)
            body.pack(fill="both", expand=True, pady=14)
            for i, line in enumerate(lines):
                ttk.Label(body, text=line, font=("Segoe UI", 12)).grid(row=i, column=0, sticky="w", pady=2)
            buttons = ttk.Frame(frame)
            buttons.pack(fill="x")
            for url in dict.fromkeys(urls):
                host = urlsplit(url).netloc.removeprefix("www.")
                ttk.Button(buttons, text=f"Open {host}", width=22,
                           command=lambda u=url: _open_url(u, root)).pack(side="left", padx=(0, 10))
            ttk.Button(buttons, text="Dismiss", command=root.destroy).pack(side="left")
            root.after(POPUP_AUTO_CLOSE_SECONDS * 1000, root.destroy)
            root.mainloop()
        except Exception as exc:  # a popup problem must never stop the monitor
            log.debug("Popup failed: %s", exc)
        finally:
            _popup_busy.release()

    threading.Thread(target=run, name="popup", daemon=False).start()


def send_telegram(text: str) -> None:
    if not (TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID):
        return

    def run():
        try:
            r = requests.post(f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
                              json={"chat_id": TELEGRAM_CHAT_ID, "text": text}, timeout=(5, 15))
            if not r.ok:
                log.warning("Telegram did not accept the message: %s %s", r.status_code, r.text[:150])
        except requests.RequestException as exc:
            log.warning("Telegram message failed: %s", exc)

    threading.Thread(target=run, daemon=True).start()


# ─────────────────────────────────── monitor loop ───────────────────────────────────

_alerted: dict[tuple, float] = {}     # ticket key -> time of last alert


def find_matches(tickets: list[Ticket]) -> list[Ticket]:
    """Tickets with enough free seats at or below MAX_PRICE_RIAL, cheapest first."""
    return sorted((t for t in tickets if t.seats >= t.passengers and t.price <= MAX_PRICE_RIAL),
                  key=lambda t: t.price)


def alert(matches: list[Ticket]) -> None:
    """Notify about new matches (and re-notify about old ones every REPEAT_ALERT_SECONDS)."""
    now = time.time()
    fresh = [t for t in matches if now - _alerted.get(t.key, 0) >= REPEAT_ALERT_SECONDS]
    for t in fresh:
        _alerted[t.key] = now
    if not fresh:
        return
    lines = ["*** TICKET FOUND ***"] + ["    " + describe(t) for t in fresh]
    log.warning("\n".join(lines))
    beep()
    toast("Train ticket found", describe(fresh[0], with_names=False) +
          (f"\n+{len(fresh) - 1} more" if len(fresh) > 1 else ""))
    popup(f"Ticket found - {rial(fresh[0].price)}", [describe(t, with_names=False) for t in fresh],
          [t.url for t in fresh])
    send_telegram("Ticket found:\n" + "\n".join(describe(t) + "\n" + t.url for t in fresh))


def report_outage() -> None:
    log.error("None of the searches worked for %d checks in a row. "
              "Check your internet connection (or the sites may be blocking this PC).", OUTAGE_ALERT_AFTER)
    beep()
    toast("Train ticket monitor", "Lost connection to the sites - check the monitor window")
    popup("Ticket monitor: no connection",
          [f"None of the searches worked for {OUTAGE_ALERT_AFTER} checks in a row.",
           "Check your internet connection, or the sites may be blocking this PC."],
          [])


def check_all(sources: list[Source], verbose: bool = False) -> dict[Source, list[Ticket] | None]:
    """Ask every search at once. Returns {source: tickets or None if it failed}."""
    with ThreadPoolExecutor(max_workers=len(sources)) as pool:
        futures = {s: pool.submit(s.fetch) for s in sources}
        results = {}
        for source, future in futures.items():
            try:
                results[source] = future.result()
            except SiteError as exc:
                results[source] = None
                log.error("%s %s (%s): FAILED - %s", source.name, source.day,
                          jalali_label(source.day), exc)
            except Exception as exc:  # noqa: BLE001 - keep the other searches running
                results[source] = None
                log.error("%s %s (%s): FAILED - %s: %s", source.name, source.day,
                          jalali_label(source.day), type(exc).__name__, exc)
            else:
                tickets = results[source]
                with_seats = [t for t in tickets if t.seats >= t.passengers]
                cheapest = f", cheapest {rial(min(t.price for t in with_seats))}" if with_seats else ""
                log.info("%-8s %s (%s): %d trains, %d with seats%s", source.name, source.day,
                         jalali_label(source.day), len(tickets), len(with_seats), cheapest)
                if verbose:
                    for t in sorted(tickets, key=lambda t: (t.seats < t.passengers, t.price)):
                        log.info("         %-8s %s -> %s  %4d seats  %14s  %s %s  %s",
                                 t.train, t.departure.strftime("%H:%M"),
                                 t.arrival.strftime("%H:%M") if t.arrival else "--:--",
                                 t.seats, rial(t.price), "OK " if t.seats >= t.passengers else "full",
                                 t.company, t.kind)
    return results


def setup_logging() -> None:
    for stream in (sys.stdout, sys.stderr):
        if stream is not None:
            stream.reconfigure(encoding="utf-8", errors="replace")
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%H:%M:%S"))
    file_handler = logging.handlers.RotatingFileHandler(
        Path(__file__).with_name("train_monitor.log"), maxBytes=2_000_000, backupCount=1,
        encoding="utf-8")
    file_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.setLevel(logging.INFO)
    log.addHandler(console)
    log.addHandler(file_handler)


def main(argv: list[str]) -> int:
    setup_logging()
    sources = build_sources()
    if not sources:
        log.error("Nothing to watch. Put at least one Flytoday or Alibaba search URL in SEARCH_URLS.")
        return 1

    if "--test-alert" in argv:
        log.info("Sending a test alert with fake tickets...")
        first = next((s for s in sources if isinstance(s, Flytoday)), sources[0])
        second = next((s for s in sources if isinstance(s, Alibaba)), sources[-1])
        fake = [
            Ticket("Flytoday" if isinstance(first, Flytoday) else "Alibaba", first.day, "000",
                   datetime.now(), None, 2, 29_500_000, 35_900_000, 1, "test", "test", first.url),
            Ticket("Alibaba" if isinstance(second, Alibaba) else "Flytoday", second.day, "111",
                   datetime.now(), None, 5, 25_000_000, 30_000_000, 1, "test", "test", second.url),
        ]
        alert(fake)
        log.info("Test alert sent. The popup closes itself in %d seconds.", POPUP_AUTO_CLOSE_SECONDS)
        return 0

    log.info("Train ticket monitor")
    log.info("  max price : %s (train must also have free seats)", rial(MAX_PRICE_RIAL))
    log.info("  interval  : every %d seconds, Ctrl+C to stop", CHECK_INTERVAL_SECONDS)
    log.info("  searches  :")
    for s in sources:
        log.info("    %-8s %s (%s)", s.name, s.day, jalali_label(s.day))
    channels = ["console + sound", "popup" if tk else "no popup (tkinter missing)",
                "Windows toast", "Telegram" if TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID else "no Telegram"]
    log.info("  alerts    : %s", ", ".join(channels))
    if dnd_active():
        log.warning("NOTE: Windows Do Not Disturb is ON, so toast notifications are hidden. "
                    "The popup and sound still work.")

    if "--once" in argv:
        check_all(sources, verbose=True)
        return 0

    failures, outage_reported = 0, False
    while True:
        started = time.monotonic()
        results = check_all(sources)
        matches = find_matches([t for tickets in results.values() if tickets for t in tickets])
        if matches:
            alert(matches)
        if all(tickets is None for tickets in results.values()):
            failures += 1
            if failures >= OUTAGE_ALERT_AFTER and not outage_reported:
                report_outage()
                outage_reported = True
        else:
            if outage_reported:
                log.info("Connection is back.")
            failures, outage_reported = 0, False
        wait = max(1.0, CHECK_INTERVAL_SECONDS - (time.monotonic() - started))
        log.info("Next check in %d seconds", wait)
        time.sleep(wait)


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        print("\nStopped.")
        sys.exit(0)
