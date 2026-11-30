#!/usr/bin/env python3
"""
Train ticket monitor with a graphical interface (Flytoday.ir + Alibaba.ir).

You manage a list of RULES in the window. Each rule says:
  which sites, which route, a DATE RANGE, a DEPARTURE TIME WINDOW,
  the MAX PRICE, and how many passengers.
Every check interval the app asks all sites for all dates of every enabled rule,
and when a train has enough free seats, departs inside the time window and costs
at most the max price, it alerts you: sound, centered popup with booking buttons,
Windows toast, and optional Telegram message.

Settings are saved to monitor_settings.json next to this file.
Run with:  start_gui.bat   (or:  .venv\\Scripts\\pythonw.exe ticket_monitor_gui.py)
"""

from __future__ import annotations

import json
import logging
import logging.handlers
import os
import queue
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import requests
import tkinter as tk
from tkinter import messagebox, ttk

import train_ticket_monitor as tm   # site clients, calendar, sound/toast/telegram

HERE = Path(__file__).resolve().parent
SETTINGS_FILE = HERE / "monitor_settings.json"
CITY_CACHE_FILE = HERE / "monitor_cities.json"
LOG_FILE = HERE / "monitor_gui.log"
MAX_DATES_PER_RULE = 45          # safety cap for a date range
CITY_CACHE_MAX_AGE_DAYS = 7

# Fallback so Tehran → Mashhad always works, even before/between city-list refreshes.
CITY_FALLBACK = [
    {"fa": "تهران", "ft": 1, "ft_slug": "tehran", "ali": "THR"},
    {"fa": "مشهد", "ft": 191, "ft_slug": "mashhad", "ali": "MHD"},
]

# Old saved rules with a fixed route string are mapped to cities on load.
LEGACY_ROUTES = {"Tehran → Mashhad": ("تهران", "مشهد")}

USER_AGENT = tm.USER_AGENT

# Persian number words -> digits, used when matching exclude keywords against train names
_FA_NUMBERS = {"یک": "1", "دو": "2", "سه": "3", "چهار": "4", "پنج": "5",
               "شش": "6", "شیش": "6", "هفت": "7", "هشت": "8", "ده": "10"}


def normalize_fa(text: str) -> str:
    """Squash Persian text for keyword matching: drop spaces/ZWNJ, unify ی/ي and ک/ك
    (the sites mix Arabic and Persian forms), turn number words into digits."""
    text = text.replace(" ", "").replace("\u200c", "")
    text = text.replace("\u064a", "\u06cc").replace("\u0643", "\u06a9")
    for word, digit in _FA_NUMBERS.items():
        text = text.replace(word, digit)
    return text.lower()

log = logging.getLogger("train_monitor")   # reuse the module's logger


# ───────────────────────────────────── rule model ─────────────────────────────────────

@dataclass
class Rule:
    id: str
    enabled: bool
    flytoday: bool
    alibaba: bool
    url: str                   # optional custom search URL; overrides the city pickers
    origin: str                # city name, Persian, as shown on the sites
    destination: str
    date_from: date
    date_to: date
    time_from: str             # "HH:MM" departure window
    time_to: str
    max_price: int             # in unit below
    unit: str                  # "Rial" or "Toman"
    passengers: int
    route: str = ""            # legacy label from older saved settings
    exclude: str = ""          # comma-separated keywords; trains whose name contains one are never alerted
    status: str = ""           # last check summary (not saved)

    def route_label(self) -> str:
        if self.origin:
            return f"{self.origin} → {self.destination}"
        return self.route or "custom URL"

    def max_price_rial(self) -> int:
        return self.max_price * 10 if self.unit == "Toman" else self.max_price

    def excluded(self, t: tm.Ticket) -> bool:
        raw = normalize_fa(t.raw or f"{t.company} {t.kind}")
        return any(normalize_fa(kw) in raw for kw in self.exclude.split(",") if kw.strip())

    def matches(self, t: tm.Ticket) -> bool:
        dep = t.departure.strftime("%H:%M")
        lo, hi = self.time_from, self.time_to
        in_window = lo <= dep <= hi if lo <= hi else (dep >= lo or dep <= hi)
        return (t.seats >= self.passengers
                and t.price <= self.max_price_rial()
                and in_window
                and not self.excluded(t))


# ───────────────────────────────── city database ─────────────────────────────────

def fetch_cities_raw() -> dict:
    """Download the station lists from both sites."""
    ua = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    ft = requests.get("https://www.flytoday.ir/api/gateway/V2/DomesticRails/Stations",
                      headers=ua, timeout=(10, 20)).json()["stations"]
    ali = requests.get("https://ws.alibaba.ir/api/v1/basic-info/train/stations",
                       headers={**ua, "Origin": "https://www.alibaba.ir",
                                "Referer": "https://www.alibaba.ir/"},
                       timeout=(10, 20)).json()["result"]["items"]
    return {
        "flytoday": [{"code": s["stationCode"], "slug": s["name"], "fa": s["nameFa"]}
                     for s in ft],
        "alibaba": [{"en": next((d["value"] for d in s["displayName"] if d["language"] == "en-US"), s["name"]),
                     "fa": next((d["value"] for d in s["displayName"] if d["language"] == "fa-IR"), s["name"])}
                    for s in ali],
    }


def merge_cities(raw: dict) -> list[dict]:
    """Merge both lists into one by Persian name: {fa, ft, ft_slug, ali}."""
    merged: dict[str, dict] = {}
    for s in raw.get("flytoday", []):
        key = normalize_fa(s["fa"])
        merged.setdefault(key, {"fa": s["fa"], "ft": s["code"],
                                "ft_slug": s["slug"], "ali": None})
    for s in raw.get("alibaba", []):
        entry = merged.setdefault(normalize_fa(s["fa"]),
                                  {"fa": s["fa"], "ft": None, "ft_slug": "", "ali": s["en"]})
        entry["ali"] = s["en"]
    return sorted(merged.values(), key=lambda c: (c["ali"] is None, c["fa"]))


def load_cities() -> list[dict]:
    """Merged city list from the cache, or the built-in fallback."""
    if CITY_CACHE_FILE.exists():
        try:
            data = json.loads(CITY_CACHE_FILE.read_text(encoding="utf-8"))
            fetched = date.fromisoformat(data["fetched"])
            if (date.today() - fetched).days < CITY_CACHE_MAX_AGE_DAYS:
                return merge_cities(data["raw"])
        except Exception as exc:  # noqa: BLE001
            log.debug("city cache unusable: %s", exc)
    return list(CITY_FALLBACK)


def refresh_cities() -> list[dict]:
    """Fetch fresh lists from the sites and cache them. Returns the merged list."""
    raw = fetch_cities_raw()
    CITY_CACHE_FILE.write_text(
        json.dumps({"fetched": date.today().isoformat(), "raw": raw}, ensure_ascii=False),
        encoding="utf-8")
    return merge_cities(raw)


def find_city(name: str, cities: list[dict]) -> dict | None:
    """City entry by (possibly suffixed) display name."""
    bare = re.sub(r"\s*\((Flytoday|Alibaba) only\)\s*$", "", name.strip())
    key = normalize_fa(bare)
    return next((c for c in cities if normalize_fa(c["fa"]) == key), None)


def flytoday_url(rule: Rule, day: date, cities: list[dict]) -> str:
    if rule.url and not rule.origin:                  # custom URL mode
        return re.sub(r"departureDate=\d{4}-\d{2}-\d{2}", f"departureDate={day.isoformat()}", rule.url)
    origin, destination = find_city(rule.origin, cities), find_city(rule.destination, cities)
    if origin is None or destination is None:
        raise ValueError(f"unknown city {rule.origin}/{rule.destination}")
    if origin["ft"] is None or destination["ft"] is None:
        raise ValueError(f"Flytoday has no station in {origin['fa']} or {destination['fa']}")
    slug = f"{origin['ft_slug']}-{destination['ft_slug']}"
    return (f"https://www.flytoday.ir/train/{slug}?origin={origin['ft']}&destination={destination['ft']}"
            f"&departureDate={day.isoformat()}&adt={rule.passengers}&chd=0&inf=0"
            f"&genderType=3&lang=fa&search={slug}")


def alibaba_url(rule: Rule, day: date, cities: list[dict]) -> str:
    jalali = "{:04d}-{:02d}-{:02d}".format(*tm.gregorian_to_jalali(day))
    if rule.url and not rule.origin:                  # custom URL mode
        return re.sub(r"departing=\d{4}-\d{2}-\d{2}", f"departing={jalali}", rule.url)
    origin, destination = find_city(rule.origin, cities), find_city(rule.destination, cities)
    if origin is None or destination is None:
        raise ValueError(f"unknown city {rule.origin}/{rule.destination}")
    if origin["ali"] is None or destination["ali"] is None:
        raise ValueError(f"Alibaba has no train station in {origin['fa']} or {destination['fa']}")
    return (f"https://www.alibaba.ir/train/{origin['ali']}-{destination['ali']}"
            f"?adult={rule.passengers}&child=0&infant=0&ticketType=Family&isExclusive=false"
            f"&departing={jalali}")


def build_sources_for_rule(rule: Rule, cities: list[dict]) -> list[tm.Source]:
    sources: list[tm.Source] = []
    today = date.today()

    def pair(site_key: str) -> bool:
        origin, destination = find_city(rule.origin, cities), find_city(rule.destination, cities)
        if origin is None or destination is None:
            log.error("Rule '%s': unknown city (%s -> %s)", rule.route_label(), rule.origin, rule.destination)
            return False
        if origin[site_key] is None or destination[site_key] is None:
            log.warning("Rule '%s': %s has no train station in '%s' or '%s' - that site is skipped",
                        rule.route_label(), "Flytoday" if site_key == "ft" else "Alibaba",
                        rule.origin, rule.destination)
            return False
        return True

    use_ft = rule.flytoday and (bool(rule.url) or pair("ft"))
    use_ali = rule.alibaba and (bool(rule.url) or pair("ali"))
    if not (use_ft or use_ali):
        return sources

    day = max(rule.date_from, today)                    # never query days already past
    count = 0
    while day <= rule.date_to and count < MAX_DATES_PER_RULE:
        try:
            if use_ft:
                sources.append(tm.Flytoday(flytoday_url(rule, day, cities)))
            if use_ali:
                sources.append(tm.Alibaba(alibaba_url(rule, day, cities)))
        except (KeyError, ValueError) as exc:
            log.error("Rule '%s': cannot build a search for %s (%s)", rule.route_label(), day, exc)
        day += timedelta(days=1)
        count += 1
    return sources


# ───────────────────────────────── settings persistence ─────────────────────────────────

@dataclass
class Globals:
    interval: int = 60
    repeat: int = 300
    popup_close: int = 120
    telegram_token: str = ""
    telegram_chat: str = ""

    def apply(self) -> None:
        tm.REPEAT_ALERT_SECONDS = self.repeat
        tm.POPUP_AUTO_CLOSE_SECONDS = self.popup_close
        tm.TELEGRAM_BOT_TOKEN = self.telegram_token
        tm.TELEGRAM_CHAT_ID = self.telegram_chat


def load_settings() -> tuple[Globals, list[Rule]]:
    g, rules = Globals(), []
    if SETTINGS_FILE.exists():
        try:
            data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
            g = Globals(**data.get("globals", {}))
            for r in data.get("rules", []):
                if not r.get("origin") and r.get("route") in LEGACY_ROUTES:
                    r["origin"], r["destination"] = LEGACY_ROUTES[r["route"]]
                r["date_from"] = tm.parse_date(r["date_from"])
                r["date_to"] = tm.parse_date(r["date_to"])
                rules.append(Rule(**{k: v for k, v in r.items() if k not in ("status", "route")}))
        except Exception as exc:  # corrupt file must not stop the app
            log.error("Could not read %s (%s) - starting with defaults", SETTINGS_FILE, exc)
    if not rules:
        d1, d2 = date(2026, 12, 1), date(2026, 12, 2)
        rules = [Rule(id="1", enabled=True, flytoday=True, alibaba=True,
                      url="", origin="تهران", destination="مشهد",
                      date_from=d1, date_to=d2, time_from="00:00", time_to="23:59",
                      max_price=30_000_000, unit="Rial", passengers=1)]
    return g, rules


def save_settings(g: Globals, rules: list[Rule]) -> None:
    data = {"globals": g.__dict__,
            "rules": [{"id": r.id, "enabled": r.enabled, "flytoday": r.flytoday,
                       "alibaba": r.alibaba, "url": r.url,
                       "origin": r.origin, "destination": r.destination,
                       "date_from": r.date_from.isoformat(), "date_to": r.date_to.isoformat(),
                       "time_from": r.time_from, "time_to": r.time_to,
                       "max_price": r.max_price, "unit": r.unit,
                       "passengers": r.passengers,
                       "exclude": r.exclude} for r in rules]}
    SETTINGS_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


# ─────────────────────────────────────── checker ───────────────────────────────────────

def checker(stop: threading.Event, ui: "queue.Queue", g: Globals, rules: list[Rule],
            cities: list[dict]) -> None:
    """Runs in a background thread. One fetch-cycle, then sleep, repeat."""
    while not stop.is_set():
        started = time.monotonic()
        active = [r for r in rules if r.enabled]
        if not active:
            ui.put(("log", "No rules are enabled - nothing to check."))
            ui.put(("status", None, "stopped: enable a rule"))
            if stop.wait(15):
                break
            continue

        planned = []
        for rule in active:
            for source in build_sources_for_rule(rule, cities):
                planned.append((rule, source))
        ui.put(("log", f"Checking {len(planned)} searches "
                       f"(interval {g.interval}s)..."))

        results: dict[int, list[tm.Ticket]] = {r.id: [] for r in active}
        errors = 0
        if planned:
            with ThreadPoolExecutor(max_workers=min(16, len(planned))) as pool:
                futures = {pool.submit(s.fetch): (r, s) for r, s in planned}
                for future, (rule, source) in futures.items():
                    try:
                        tickets = future.result()
                    except Exception as exc:  # noqa: BLE001 - one bad search must not stop the rest
                        errors += 1
                        ui.put(("log", f"  {source.name} {source.day} ({tm.jalali_label(source.day)}): "
                                       f"FAILED - {exc}"))
                        continue
                    results[rule.id].extend(tickets)

        all_matches: list[tm.Ticket] = []
        for rule in active:
            tickets = results.get(rule.id, [])
            with_seats = [t for t in tickets if t.seats >= rule.passengers]
            matches = sorted((t for t in tickets if rule.matches(t)), key=lambda t: t.price)
            cheapest = (f", cheapest {tm.rial(min(t.price for t in with_seats))}" if with_seats else "")
            if errors and not tickets:
                status = "failed"
            elif matches:
                status = f"MATCH! {len(matches)} ticket(s) found"
            else:
                status = f"{len(with_seats)} with seats / {len(tickets)} trains{cheapest}"
            ui.put(("status", rule.id, status))
            ui.put(("log", f"  {rule.route}: {status}"))
            all_matches.extend(matches)

        # only alert about tickets that were not already announced recently
        now = time.time()
        fresh = [t for t in all_matches if now - tm._alerted.get(t.key, 0) >= g.repeat]
        for t in fresh:
            tm._alerted[t.key] = now
        if fresh:
            lines = [tm.describe(t) for t in fresh]
            urls = [t.url for t in fresh]
            ui.put(("alert", lines, urls))
        elif all_matches:
            ui.put(("log", f"  {len(all_matches)} matching ticket(s) still available "
                           f"(next reminder in {g.repeat}s)"))

        wait = max(1.0, g.interval - (time.monotonic() - started))
        ui.put(("status", None, f"checking {len(planned)} searches - next check in {int(wait)}s"))
        if stop.wait(wait):
            break


# ─────────────────────────────────── add / edit dialog ───────────────────────────────────

def normalize_time(text: str) -> str:
    return datetime.strptime(text.strip(), "%H:%M").strftime("%H:%M")


def parse_date_text(text: str) -> date:
    return tm.parse_date(text.strip().replace("/", "-"))


class RuleDialog(tk.Toplevel):
    def __init__(self, master: tk.Misc, app: "App", rule: Rule | None):
        super().__init__(master)
        self.app = app
        self.rule = rule
        self.result: Rule | None = None
        city_displays = [c["fa"] + (" (Flytoday only)" if c["ft"] is not None and c["ali"] is None else
                                    " (Alibaba only)" if c["ali"] is None and c["ft"] is None else "")
                         for c in app.cities] or ["تهران", "مشهد"]
        self.title("Edit rule" if rule else "Add rule")
        self.resizable(False, False)
        frm = ttk.Frame(self, padding=16)
        frm.pack(fill="both", expand=True)

        def label(row: int, col: int, text: str) -> ttk.Label:
            w = ttk.Label(frm, text=text)
            w.grid(row=row, column=col, sticky="w", pady=3, padx=(18, 4))
            return w

        # sites
        self.var_ft = tk.BooleanVar(value=rule.flytoday if rule else True)
        self.var_ali = tk.BooleanVar(value=rule.alibaba if rule else True)
        label(0, 0, "Sites:")
        ttk.Checkbutton(frm, text="Flytoday", variable=self.var_ft).grid(row=0, column=1, sticky="w")
        ttk.Checkbutton(frm, text="Alibaba", variable=self.var_ali).grid(row=0, column=2, sticky="w")

        # route: pick cities
        label(1, 0, "From city:")
        self.cb_origin = ttk.Combobox(frm, values=city_displays, state="readonly", width=36)
        self.cb_origin.grid(row=1, column=1, columnspan=2, sticky="w")
        label(2, 0, "To city:")
        self.cb_destination = ttk.Combobox(frm, values=city_displays, state="readonly", width=36)
        self.cb_destination.grid(row=2, column=1, columnspan=2, sticky="w")

        label(3, 0, "Search URL (optional):")
        self.ent_url = ttk.Entry(frm, width=60)
        self.ent_url.insert(0, rule.url if rule else "")
        self.ent_url.grid(row=3, column=1, columnspan=2, sticky="w")
        ttk.Label(frm, text="paste a URL from either site to override the city pickers above").grid(
            row=4, column=1, columnspan=2, sticky="w")

        # dates
        label(5, 0, "From date:")
        self.ent_from = ttk.Entry(frm, width=18)
        self.ent_from.insert(0, tm.jalali_label(rule.date_from) if rule else "1405/09/10")
        self.ent_from.grid(row=5, column=1, sticky="w")
        label(6, 0, "To date:")
        self.ent_to = ttk.Entry(frm, width=18)
        self.ent_to.insert(0, tm.jalali_label(rule.date_to) if rule else "1405/09/11")
        self.ent_to.grid(row=6, column=1, sticky="w")
        ttk.Label(frm, text="Jalali 1405/09/10  or  Gregorian 2026-11-30").grid(
            row=7, column=1, columnspan=2, sticky="w")

        # time window
        label(8, 0, "Departure time from:")
        self.ent_t1 = ttk.Entry(frm, width=9)
        self.ent_t1.insert(0, rule.time_from if rule else "00:00")
        self.ent_t1.grid(row=8, column=1, sticky="w")
        label(8, 1, "to:")
        self.ent_t2 = ttk.Entry(frm, width=9)
        self.ent_t2.insert(0, rule.time_to if rule else "23:59")
        self.ent_t2.grid(row=8, column=2, sticky="w")

        # price
        label(9, 0, "Max price:")
        self.ent_price = ttk.Entry(frm, width=14)
        self.ent_price.insert(0, f"{rule.max_price:_}" if rule else "30_000_000")
        self.ent_price.grid(row=9, column=1, sticky="w")
        self.var_unit = tk.StringVar(value=rule.unit if rule else "Rial")
        ttk.Combobox(frm, textvariable=self.var_unit, values=["Rial", "Toman"],
                     state="readonly", width=7).grid(row=9, column=2, sticky="w")

        # passengers + enabled
        label(10, 0, "Passengers:")
        self.var_pax = tk.IntVar(value=rule.passengers if rule else 1)
        ttk.Spinbox(frm, from_=1, to=9, textvariable=self.var_pax, width=5).grid(
            row=10, column=1, sticky="w")
        self.var_enabled = tk.BooleanVar(value=rule.enabled if rule else True)
        ttk.Checkbutton(frm, text="Enabled", variable=self.var_enabled).grid(
            row=10, column=2, sticky="w")

        # excluded trains
        label(11, 0, "Exclude trains with:")
        self.ent_exclude = ttk.Entry(frm, width=44)
        self.ent_exclude.insert(0, rule.exclude if rule else "")
        self.ent_exclude.grid(row=11, column=1, columnspan=2, sticky="w")
        ttk.Label(frm, text="comma separated, e.g.:  سالنی, 4 ستاره, 5 ستاره, چهار تخته, شیش تخته").grid(
            row=12, column=1, columnspan=2, sticky="w")

        btns = ttk.Frame(frm)
        btns.grid(row=13, column=0, columnspan=3, pady=(14, 0))
        ttk.Button(btns, text="Save", command=self._save).pack(side="left", padx=(0, 8))
        ttk.Button(btns, text="Cancel", command=self.destroy).pack(side="left")
        self.cb_origin.set(rule.origin if rule else "تهران")
        self.cb_destination.set(rule.destination if rule else "مشهد")
        self.transient(master)
        self.grab_set()
        self.wait_window()

    def _save(self) -> None:
        try:
            ft, ali = self.var_ft.get(), self.var_ali.get()
            if not (ft or ali):
                raise ValueError("choose at least one site (Flytoday or Alibaba)")
            url = self.ent_url.get().strip()
            origin = self.cb_origin.get().strip()
            destination = self.cb_destination.get().strip()
            if url:                              # custom URL mode
                host = urlsplit(url).netloc.lower()
                if not any(host.endswith(h) for h in ("flytoday.ir", "alibaba.ir")):
                    raise ValueError("the URL must be from flytoday.ir or alibaba.ir")
                if not re.search(r"departureDate=\d{4}-\d{2}-\d{2}", url):
                    raise ValueError("the Flytoday URL must contain departureDate=YYYY-MM-DD "
                                     "(do one search on the site and copy the address)")
                if not re.search(r"departing=\d{4}-\d{2}-\d{2}", url):
                    raise ValueError("the Alibaba URL must contain departing=YYYY-MM-DD "
                                     "(do one search on the site and copy the address)")
            else:
                if not origin or not destination:
                    raise ValueError("choose the From and To cities")
                if normalize_fa(origin) == normalize_fa(destination):
                    raise ValueError("origin and destination must be different cities")
            date_from = parse_date_text(self.ent_from.get())
            date_to = parse_date_text(self.ent_to.get())
            if date_to < date_from:
                raise ValueError("'to date' is before 'from date'")
            if (date_to - date_from).days + 1 > MAX_DATES_PER_RULE:
                raise ValueError(f"date range too long (max {MAX_DATES_PER_RULE} days)")
            time_from = normalize_time(self.ent_t1.get())
            time_to = normalize_time(self.ent_t2.get())
            max_price = int(self.ent_price.get().replace("_", "").replace(",", "").strip())
            if max_price <= 0:
                raise ValueError("max price must be a positive number")
            pax = int(self.var_pax.get())
        except (ValueError, KeyError) as exc:
            messagebox.showerror("Check your inputs", str(exc), parent=self)
            return
        base = self.rule or Rule(id=str(time.time()), enabled=True, flytoday=True,
                                 alibaba=True, url="", origin="", destination="",
                                 date_from=date_from, date_to=date_to, time_from="00:00",
                                 time_to="23:59", max_price=0, unit="Rial", passengers=1)
        base.enabled = self.var_enabled.get()
        base.flytoday, base.alibaba = ft, ali
        base.url = url
        base.origin, base.destination = origin, destination
        base.date_from, base.date_to = date_from, date_to
        base.time_from, base.time_to = time_from, time_to
        base.max_price, base.unit, base.passengers = max_price, self.var_unit.get(), pax
        base.exclude = self.ent_exclude.get().strip()
        base.status = ""
        self.result = base
        self.destroy()


# ─────────────────────────────────────── the app ───────────────────────────────────────

class App(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("Train Ticket Monitor - Flytoday & Alibaba")
        self.geometry("980x600")
        self.g, self.rules = load_settings()
        self.g.apply()
        self.cities = load_cities()
        self.ui: queue.Queue = queue.Queue()
        self.checker_stop: threading.Event | None = None
        self.checker_thread: threading.Thread | None = None

        # refresh the city lists from the sites in the background
        threading.Thread(target=self._refresh_cities_bg, name="cities", daemon=True).start()

        top = ttk.Frame(self, padding=10)
        top.pack(fill="x")
        self.btn_start = ttk.Button(top, text="▶ Start", command=self.start_checker, width=10)
        self.btn_start.pack(side="left")
        self.btn_stop = ttk.Button(top, text="■ Stop", command=self.stop_checker, width=10,
                                   state="disabled")
        self.btn_stop.pack(side="left", padx=6)
        self.lbl_status = ttk.Label(top, text="stopped")
        self.lbl_status.pack(side="left", padx=10)
        ttk.Button(top, text="⚙ Settings", command=self.open_settings).pack(side="right")

        columns = ("on", "sites", "route", "days", "hours", "price", "pax", "exclude", "status")
        self.tree = ttk.Treeview(self, columns=columns, show="headings", height=6)
        widths = (44, 100, 140, 150, 84, 130, 40, 160, 200)
        heads = ("On", "Sites", "Route", "Dates", "Hours", "Max price", "Pax", "Exclude", "Last check")
        for col, head, width in zip(columns, heads, widths):
            self.tree.heading(col, text=head)
            self.tree.column(col, width=width, anchor="w")
        self.tree.pack(fill="both", expand=True, padx=10)

        rule_btns = ttk.Frame(self, padding=(10, 6))
        rule_btns.pack(fill="x")
        ttk.Button(rule_btns, text="Add rule", command=self.add_rule, width=12).pack(side="left")
        ttk.Button(rule_btns, text="Edit", command=self.edit_rule, width=12).pack(side="left", padx=6)
        ttk.Button(rule_btns, text="Delete", command=self.delete_rule, width=12).pack(side="left")
        ttk.Button(rule_btns, text="Check now", command=self.check_now, width=12).pack(side="right")
        ttk.Button(rule_btns, text="🔔 Test alert", command=self.test_alert, width=12).pack(side="right", padx=6)

        self.txt_log = tk.Text(self, height=10, state="disabled", font=("Consolas", 9))
        self.txt_log.pack(fill="both", expand=True, padx=10, pady=(6, 10))

        self.refresh_table()
        self.after(150, self.drain_queue)
        self.protocol("WM_DELETE_WINDOW", self.on_close)

    def _refresh_cities_bg(self) -> None:
        try:
            merged = refresh_cities()
            self.cities[:] = merged
            self.ui.put(("cities", len(merged)))
        except Exception as exc:  # noqa: BLE001 - cache/fallback stays in place
            log.warning("Could not refresh the city lists (%s) - using the cached ones", exc)

    # ── table ──
    def row_values(self, rule: Rule) -> tuple:
        days = tm.jalali_label(rule.date_from)
        if rule.date_to != rule.date_from:
            days += f" → {tm.jalali_label(rule.date_to)}"
        sites = "+".join(s for s, on in (("Flytoday", rule.flytoday), ("Alibaba", rule.alibaba)) if on)
        return (rule.enabled, sites, rule.route_label(), days,
                f"{rule.time_from}-{rule.time_to}",
                f"{rule.max_price:,} {rule.unit}", rule.passengers, rule.exclude, rule.status)

    def refresh_table(self) -> None:
        self.tree.delete(*self.tree.get_children())
        for rule in self.rules:
            self.tree.insert("", "end", iid=rule.id, values=self.row_values(rule))

    def selected_rule(self) -> Rule | None:
        sel = self.tree.selection()
        return next((r for r in self.rules if r.id == sel[0]), None) if sel else None

    # ── rule buttons ──
    def add_rule(self) -> None:
        dlg = RuleDialog(self, self, None)
        if dlg.result:
            self.rules.append(dlg.result)
            save_settings(self.g, self.rules)
            self.refresh_table()

    def edit_rule(self) -> None:
        rule = self.selected_rule()
        if not rule:
            messagebox.showinfo("Edit", "Select a rule in the table first.")
            return
        dlg = RuleDialog(self, self, rule)
        if dlg.result:
            self.rules[self.rules.index(rule)] = dlg.result
            save_settings(self.g, self.rules)
            self.refresh_table()

    def delete_rule(self) -> None:
        rule = self.selected_rule()
        if not rule:
            messagebox.showinfo("Delete", "Select a rule in the table first.")
            return
        if messagebox.askyesno("Delete", f"Delete the rule for {rule.route}?"):
            self.rules.remove(rule)
            save_settings(self.g, self.rules)
            self.refresh_table()

    def check_now(self) -> None:
        if self.checker_thread and self.checker_thread.is_alive():
            self.stop_checker()
        self.start_checker()

    # ── checker lifecycle ──
    def start_checker(self) -> None:
        if self.checker_thread and self.checker_thread.is_alive():
            return
        save_settings(self.g, self.rules)
        self.checker_stop = threading.Event()
        self.checker_thread = threading.Thread(
            target=checker, args=(self.checker_stop, self.ui, self.g, self.rules, self.cities),
            name="checker", daemon=True)
        self.checker_thread.start()
        self.btn_start.configure(state="disabled")
        self.btn_stop.configure(state="normal")

    def stop_checker(self) -> None:
        if self.checker_stop:
            self.checker_stop.set()
        self.btn_start.configure(state="normal")
        self.btn_stop.configure(state="disabled")

    def open_settings(self) -> None:
        dlg = tk.Toplevel(self)
        dlg.title("Settings")
        dlg.resizable(False, False)
        frm = ttk.Frame(dlg, padding=16)
        frm.pack(fill="both", expand=True)

        def field(row: int, text: str, width: int = 44) -> ttk.Entry:
            ttk.Label(frm, text=text).grid(row=row, column=0, sticky="w", pady=4)
            ent = ttk.Entry(frm, width=width)
            ent.grid(row=row, column=1, sticky="w")
            return ent

        e_interval = field(0, "Check interval (seconds):")
        e_interval.insert(0, str(self.g.interval))
        e_repeat = field(1, "Repeat alert while still available (seconds):")
        e_repeat.insert(0, str(self.g.repeat))
        e_popup = field(2, "Popup auto close (seconds):")
        e_popup.insert(0, str(self.g.popup_close))
        e_token = field(3, "Telegram bot token (optional):")
        e_token.insert(0, self.g.telegram_token)
        e_chat = field(4, "Telegram chat id (optional):")
        e_chat.insert(0, self.g.telegram_chat)

        def do_save() -> None:
            try:
                self.g.interval = max(15, int(e_interval.get()))
                self.g.repeat = max(0, int(e_repeat.get()))
                self.g.popup_close = max(10, int(e_popup.get()))
                self.g.telegram_token = e_token.get().strip()
                self.g.telegram_chat = e_chat.get().strip()
            except ValueError:
                messagebox.showerror("Settings", "Numbers are not valid.", parent=dlg)
                return
            self.g.apply()
            save_settings(self.g, self.rules)
            log.info("Settings saved: interval=%ds repeat=%ds popup=%ds telegram=%s",
                     self.g.interval, self.g.repeat, self.g.popup_close,
                     "on" if self.g.telegram_token else "off")
            dlg.destroy()

        ttk.Button(frm, text="Save", command=do_save).grid(row=5, column=0, columnspan=2,
                                                           pady=(12, 0))
        dlg.transient(self)
        dlg.grab_set()

    # ── queue drain: background thread -> UI ──
    def drain_queue(self) -> None:
        try:
            while True:
                msg = self.ui.get_nowait()
                kind = msg[0]
                if kind == "log":
                    self.append_log(msg[1])
                elif kind == "cities":
                    self.append_log(f"City lists refreshed from the sites ({msg[1]} cities).")
                elif kind == "status":
                    _, rule_id, text = msg
                    if rule_id:
                        rule = next((r for r in self.rules if r.id == rule_id), None)
                        if rule:
                            rule.status = text
                            self.tree.item(rule_id, values=self.row_values(rule))
                    else:
                        self.lbl_status.configure(text=text)
                elif kind == "alert":
                    self.show_alert(msg[1], msg[2])
        except queue.Empty:
            pass
        self.after(150, self.drain_queue)

    # ── alerts ──
    def show_alert(self, lines: list[str], urls: list[str]) -> None:
        title = f"TICKET FOUND - {tm.rial(0) if not lines else ''}"
        price_line = ""
        first = lines[0] if lines else ""
        m = re.search(r"([\d,]+) Rial", first)
        if m:
            price_line = f"{m.group(1)} Rial ({int(m.group(1).replace(',', '')) // 10:,} Toman)"
        self.append_log("*** TICKET FOUND ***")
        for line in lines:
            self.append_log("    " + line)
        threading.Thread(target=tm.beep, daemon=True).start()
        threading.Thread(target=tm.toast,
                         args=("Train ticket found", price_line or first[:80]),
                         daemon=True).start()
        tm.send_telegram("Ticket found:\n" + "\n".join(l + "\n" for l in lines))

        win = tk.Toplevel(self)
        win.title("Ticket found!")
        win.attributes("-topmost", True)
        win.geometry("820x420")
        win.update_idletasks()
        win.geometry(f"+{(self.winfo_screenwidth() - 820) // 2}+{(self.winfo_screenheight() - 420) // 2}")
        win.lift()
        win.focus_force()
        frm = ttk.Frame(win, padding=20)
        frm.pack(fill="both", expand=True)
        ttk.Label(frm, text="🎫 Ticket found!", font=("Segoe UI", 20, "bold")).pack(anchor="w")
        body = ttk.Frame(frm)
        body.pack(fill="both", expand=True, pady=12)
        for i, line in enumerate(lines):
            ttk.Label(body, text=line, font=("Segoe UI", 11)).grid(row=i, column=0, sticky="w", pady=2)
        btns = ttk.Frame(frm)
        btns.pack(fill="x")
        for url in dict.fromkeys(urls):
            host = urlsplit(url).netloc.removeprefix("www.")
            ttk.Button(btns, text=f"Open {host}", width=24,
                       command=lambda u=url: (self.open_url(u), win.destroy())).pack(side="left", padx=(0, 10))
        ttk.Button(btns, text="Dismiss", command=win.destroy).pack(side="left")
        win.after(tm.POPUP_AUTO_CLOSE_SECONDS * 1000, win.destroy)

    def open_url(self, url: str) -> None:
        """Open a booking page in the default browser, with fallbacks if that fails."""
        opened = False
        try:
            os.startfile(url)                      # Windows: open with the default browser
            opened = True
        except (OSError, AttributeError):
            try:
                opened = bool(webbrowser.open(url))
            except Exception:  # noqa: BLE001 - last resort below
                pass
        if not opened:
            self.clipboard_clear()
            self.clipboard_append(url)
            messagebox.showinfo(
                "Couldn't open the browser",
                "The link was copied to the clipboard.\n"
                "Paste it into your browser address bar:\n\n" + url, parent=self)

    def test_alert(self) -> None:
        """Fake alert with the first enabled rule's real booking pages, to test everything."""
        rule = next((r for r in self.rules if r.enabled), None)
        if rule is None:
            messagebox.showinfo("Test alert", "Enable a rule first.")
            return
        today = date.today()
        urls = []
        if rule.flytoday:
            try:
                urls.append(flytoday_url(rule, today, self.cities))
            except ValueError:
                urls.append("https://www.flytoday.ir")
        if rule.alibaba:
            try:
                urls.append(alibaba_url(rule, today, self.cities))
            except ValueError:
                urls.append("https://www.alibaba.ir/train-ticket")
        fake = tm.Ticket(
            site="Flytoday" if rule.flytoday else "Alibaba", day=today, train="999",
            departure=datetime.combine(today, datetime.strptime("22:30", "%H:%M").time()),
            arrival=None, seats=4, price=min(rule.max_price_rial(), 29_500_000),
            full_price=min(rule.max_price_rial(), 35_900_000), passengers=rule.passengers,
            company="این یک پیام آزمایشی است", kind="test alert", url=urls[0])
        self.show_alert([tm.describe(fake)], urls[:2] or ["https://www.flytoday.ir"])
    # ── misc ──
    def append_log(self, text: str) -> None:
        self.txt_log.configure(state="normal")
        self.txt_log.insert("end", f"{datetime.now():%H:%M:%S}  {text}\n")
        self.txt_log.see("end")
        self.txt_log.configure(state="disabled")

    def on_close(self) -> None:
        self.stop_checker()
        save_settings(self.g, self.rules)
        self.destroy()


def main() -> None:
    file_handler = logging.handlers.RotatingFileHandler(
        LOG_FILE, maxBytes=2_000_000, backupCount=1, encoding="utf-8")
    file_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(file_handler)
    log.setLevel(logging.INFO)
    app = App()
    log.info("GUI started")
    app.mainloop()


if __name__ == "__main__":
    main()
