#!/usr/bin/env python3
"""BCN flat alerts: watch agency websites and send new matching rentals to Telegram.

How it works (one run):
  1. For each agency in config.yaml, download its rental listing page(s).
  2. Collect every link that matches the agency's `link_pattern` (one link = one flat).
  3. Links never seen before are opened; price, bedrooms, m2 and title are read.
  4. Flats that pass the criteria in config.yaml are sent to Telegram.
  5. Everything seen is stored in state.json so a flat is only ever sent once.

Usage:
  python flats.py                 normal run
  python flats.py --dry-run       print instead of sending, do not save state
  python flats.py --only "Lucas"  run only agencies whose name contains the text
  python flats.py --probe URL     show the links found on a page (to add a new agency)
  python flats.py --test-telegram send a test message to check the Telegram setup
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import unicodedata
import urllib.robotparser
from datetime import datetime, timezone
from html import escape
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
import yaml
from bs4 import BeautifulSoup

HERE = Path(__file__).parent
STATE_FILE = HERE / "state.json"
CONFIG_FILE = HERE / "config.yaml"
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
HEADERS = {"User-Agent": UA, "Accept-Language": "es-ES,es;q=0.9,ca;q=0.8,en;q=0.7"}
ZERO_RUNS_BEFORE_WARNING = 3

session = requests.Session()
session.headers.update(HEADERS)
_robots: dict[str, urllib.robotparser.RobotFileParser | None] = {}


# ---------------------------------------------------------------- fetching
def allowed(url: str) -> bool:
    """Respect each site's robots.txt. If robots.txt cannot be read, allow."""
    host = "{0.scheme}://{0.netloc}".format(urlparse(url))
    if host not in _robots:
        rp = urllib.robotparser.RobotFileParser()
        try:
            r = session.get(host + "/robots.txt", timeout=15)
            rp.parse(r.text.splitlines()) if r.status_code == 200 else rp.parse([])
            _robots[host] = rp
        except requests.RequestException:
            _robots[host] = None
    rp = _robots[host]
    return True if rp is None else rp.can_fetch(UA, url)


def fetch(url: str) -> tuple[str, bytes]:
    """Return (final_url, raw html). Raw bytes let the parser detect the page encoding."""
    if not allowed(url):
        raise PermissionError("blocked by robots.txt")
    r = session.get(url, timeout=30)
    r.raise_for_status()
    return r.url, r.content


def page_links(base_url: str, html: bytes) -> list[str]:
    soup = BeautifulSoup(html, "html.parser")
    out = []
    for a in soup.find_all("a", href=True):
        link = urljoin(base_url, a["href"]).split("#")[0]
        if link.startswith("http"):
            out.append(link)
    return list(dict.fromkeys(out))


# ---------------------------------------------------------------- parsing a flat
MONTHLY_RE = re.compile(r"(?<![\d.,])(\d{1,3}(?:[.,]\d{3})+|\d{3,5})(?:[.,]\d{1,2})?\s*(?:€|eur\w*)\s*/?\s*(?:al\s+|per\s+|por\s+)?(?:mes|month|mensual)", re.I)
PRICE_RE = re.compile(r"(?<![\d.,])(\d{1,3}(?:[.,]\d{3})+|\d{3,6})(?:[.,]\d{1,2})?\s*(?:€|eur\b|euros\b)", re.I)
PRICE_PRE_RE = re.compile(r"€\s*(\d{1,3}(?:[.,]\d{3})+|\d{3,6})", re.I)
BEDS_RE = re.compile(r"(\d{1,2})\s*(?:habitaci\w*|habs?\b\.?|dormitori\w*|dorm\b\.?|bedrooms?|beds?\b)", re.I)
M2_RE = re.compile(r"(\d{2,4})(?:[.,]\d+)?\s*(?:m2|m²|m\s?<sup>2|mts?\b|metros)", re.I)


def _plain(txt: str) -> str:
    """Lower-case, no accents, hyphens as spaces (links write 'sant-gervasi')."""
    txt = unicodedata.normalize("NFKD", txt.lower())
    return "".join(ch for ch in txt if not unicodedata.combining(ch)).replace("-", " ")


def _to_int(txt: str) -> int | None:
    digits = re.sub(r"\D", "", txt)
    return int(digits) if digits else None


def _jsonld_price(soup: BeautifulSoup) -> int | None:
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(tag.string or "")
        except (ValueError, TypeError):
            continue
        stack = [data]
        while stack:
            node = stack.pop()
            if isinstance(node, dict):
                if "price" in node and isinstance(node["price"], (int, float, str)):
                    try:
                        value = int(float(str(node["price"]).replace(",", ".")))
                        if 200 <= value <= 30000:
                            return value
                    except ValueError:
                        pass
                stack.extend(node.values())
            elif isinstance(node, list):
                stack.extend(node)
    return None


def _first_price(text: str, patterns=None) -> int | None:
    for rx in patterns or (PRICE_RE, PRICE_PRE_RE):
        for m in rx.finditer(text):
            value = _to_int(m.group(1))
            # 200-30000 keeps monthly rents and drops sale prices, deposits in cents, phone numbers
            if value and 200 <= value <= 30000:
                return value
    return None


def parse_flat(url: str, html: bytes) -> dict:
    soup = BeautifulSoup(html, "html.parser")
    price = _jsonld_price(soup)
    for junk in soup(["script", "style", "noscript", "svg", "header", "footer", "nav"]):
        junk.decompose()

    def meta(name: str) -> str:
        tag = soup.find("meta", attrs={"property": name}) or soup.find("meta", attrs={"name": name})
        return (tag.get("content") or "").strip() if tag else ""

    h1 = soup.find("h1")
    title = (h1.get_text(" ", strip=True) if h1 else "") or meta("og:title") or (soup.title.string if soup.title else "") or url
    title = re.sub(r"\s+", " ", title or "").strip()[:160]
    desc = meta("og:description") or meta("description")
    body = soup.get_text(" ", strip=True)
    page_title = soup.title.get_text(" ", strip=True) if soup.title else ""
    head = f"{title} {page_title} {desc}"

    # Order of trust: structured data, the title/description, the first euro amount near
    # the top of the page (the headline price), then any "X € per month" further down.
    if price is None:
        price = _first_price(head) or _first_price(body[:6000]) or _first_price(body, (MONTHLY_RE,))
    beds = BEDS_RE.search(head) or BEDS_RE.search(body[:6000])
    m2 = M2_RE.search(head) or M2_RE.search(body[:6000])
    return {
        "url": url,
        "title": title,
        "price": price,
        "bedrooms": int(beds.group(1)) if beds else None,
        "m2": int(m2.group(1)) if m2 else None,
        "text": f"{url} {head} {body[:3000]}".lower(),
    }


# ---------------------------------------------------------------- criteria
def judge(flat: dict, c: dict) -> tuple[bool, str]:
    """Return (passes, reason). Unknown values never reject a flat: better a
    false alert than a missed flat."""
    text = flat["text"]
    short = f"{flat['url']} {flat['title']}".lower()
    def has(word: str, where: str) -> bool:
        return re.search(rf"(?<![a-zà-ú]){re.escape(word.lower())}(?![a-zà-ú])", where) is not None

    for word in c.get("exclude_keywords", []):
        if has(word, short):
            return False, f"excluded word '{word}'"
    # Property types only count where the type is normally written: the last part of the link
    # or the first three words of the title. "Local comercial en Balmes" is dropped,
    # "Apartment close to local shops" is kept.
    slug = flat["url"].rstrip("/").rsplit("/", 1)[-1].lower()
    lead = " ".join(flat["title"].lower().split()[:3])
    for word in c.get("exclude_types", []):
        if has(word, slug) or has(word, lead):
            return False, f"excluded type '{word}'"
    p = flat["price"]
    if p is not None:
        if p > c.get("max_rent", 10**9):
            return False, f"rent {p} above max"
        if p < c.get("min_rent", 0):
            return False, f"rent {p} below min"
    b = flat["bedrooms"]
    if b is not None and b < c.get("min_bedrooms", 0):
        return False, f"{b} bedrooms below min"
    m = flat["m2"]
    if m is not None and m < c.get("min_m2", 0):
        return False, f"{m} m2 below min"
    # Accents are ignored on both sides, so "sant marti" also matches "Sant Martí".
    zones = [_plain(z) for z in c.get("zones", [])]
    if zones and not any(z in _plain(text) for z in zones):
        return False, "zone not in list"
    return True, "ok"


# ---------------------------------------------------------------- telegram
def send(text: str, dry: bool) -> None:
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if dry or not token or not chat:
        print("--- message ---\n" + re.sub(r"<[^>]+>", "", text) + "\n")
        return
    r = requests.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data={"chat_id": chat, "text": text, "parse_mode": "HTML", "disable_web_page_preview": "false"},
        timeout=20,
    )
    if r.status_code != 200:
        print("Telegram error:", r.status_code, r.text[:200], file=sys.stderr)
    time.sleep(1.1)  # Telegram allows about 1 message per second per chat


def flat_message(agency: str, f: dict) -> str:
    def show(v, unit):
        return f"{v} {unit}" if v is not None else f"? {unit}"

    line = " · ".join([show(f["price"], "€/month"), show(f["bedrooms"], "bed"), show(f["m2"], "m²")])
    return f"🏠 <b>{escape(agency)}</b>\n{escape(f['title'])}\n{line}\n{escape(f['url'])}"


# ---------------------------------------------------------------- main loop
def run_agency(ag: dict, state: dict, cfg: dict, dry: bool) -> None:
    name = ag["name"]
    st = state.setdefault(name, {"seen": {}, "zero_runs": 0, "baseline": False})
    pattern = re.compile(ag["link_pattern"])
    exclude = re.compile(ag["exclude_pattern"]) if ag.get("exclude_pattern") else None
    found: list[str] = []
    errors = []
    for url in ag["urls"]:
        try:
            base, html = fetch(url)
            found += [l for l in page_links(base, html) if pattern.search(l) and not (exclude and exclude.search(l))]
        except Exception as e:  # noqa: BLE001 - one broken site must not stop the others
            errors.append(f"{url}: {e}")
        time.sleep(cfg["settings"]["delay_seconds"])
    found = list(dict.fromkeys(found))
    print(f"[{name}] {len(found)} listings on page" + (f" | errors: {errors}" if errors else ""))

    if not found:
        st["zero_runs"] += 1
        if st["zero_runs"] == ZERO_RUNS_BEFORE_WARNING:
            send(f"⚠️ <b>{escape(name)}</b>: no listings found in {ZERO_RUNS_BEFORE_WARNING} runs in a row. "
                 f"The site may have changed or be blocking. {escape('; '.join(errors)[:300])}", dry)
        return
    st["zero_runs"] = 0

    new = [l for l in found if l not in st["seen"]]
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    first_run = not st["baseline"]
    if first_run and not cfg["settings"].get("alert_on_first_run", False):
        # First time we see this agency: remember what is already published, alert only on what comes after.
        for l in new:
            st["seen"][l] = now
        st["baseline"] = True
        print(f"[{name}] baseline saved ({len(new)} existing listings, no alerts)")
        return
    st["baseline"] = True

    for link in new[: cfg["settings"]["max_new_per_agency"]]:
        try:
            _, html = fetch(link)
            flat = parse_flat(link, html)
        except Exception as e:  # noqa: BLE001
            print(f"[{name}] could not open {link}: {e}")
            continue  # not marked as seen, retried next run
        ok, reason = judge(flat, cfg["criteria"])
        print(f"[{name}] {'MATCH' if ok else 'skip '} {flat['price']}€ {flat['bedrooms']}bed {flat['m2']}m2 {reason} {link}")
        if ok:
            send(flat_message(name, flat), dry)
        st["seen"][link] = now
        time.sleep(cfg["settings"]["delay_seconds"])


def probe(url: str) -> None:
    base, html = fetch(url)
    links = page_links(base, html)
    print(f"{len(links)} links on {base}\n")
    for l in links:
        print(l)
    print("\nPick the links that are individual flats and write a regex that matches only them.")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--only")
    ap.add_argument("--probe")
    ap.add_argument("--test-telegram", action="store_true")
    args = ap.parse_args()
    if args.test_telegram:
        return send("✅ BCN flat alerts is connected. New matching flats will arrive here.", False)
    if args.probe:
        return probe(args.probe)

    cfg = yaml.safe_load(CONFIG_FILE.read_text(encoding="utf-8"))
    state = json.loads(STATE_FILE.read_text(encoding="utf-8")) if STATE_FILE.exists() else {}
    for ag in cfg["agencies"]:
        if not ag.get("enabled", True):
            continue
        if args.only and args.only.lower() not in ag["name"].lower():
            continue
        try:
            run_agency(ag, state, cfg, args.dry_run)
        except Exception as e:  # noqa: BLE001
            print(f"[{ag['name']}] failed: {e}", file=sys.stderr)
    if not args.dry_run:
        STATE_FILE.write_text(json.dumps(state, indent=1, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    main()
