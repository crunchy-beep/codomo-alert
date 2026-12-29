"""Posts new Codomo (formerly Holland2Stay) homes in your city to Discord.

It only reads the public listing pages. It never logs in, books or registers
interest: Codomo's terms forbid using scripts for that.
"""
import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

# ---------------- settings you can change ----------------
CITY = "eindhoven"        # as written in the Codomo web address
MAX_TOTAL = 750           # rent + service costs, euros per month
COUNT_ALLOWANCE = True    # also alert if only the housing allowance brings
                          # the home under MAX_TOTAL
MAX_ALLOWANCE = 300       # rough ceiling if you're under 21; Codomo's listed
                          # figures assume 21+. Check with a proefberekening.
DIRECT_ONLY = True        # skip "Show interest" homes, where Codomo picks
PING = "@everyone"        # who to notify; use "" for silent posts
# ---------------------------------------------------------

BASE = os.environ.get("CODOMO_BASE", "https://codomo.eu")
WEBHOOK = os.environ.get("DISCORD_WEBHOOK_URL", "")
STATE = Path("seen.json")
MAX_PAGES = 40
PAUSE = float(os.environ.get("CODOMO_PAUSE", "1.5"))
FORGET_AFTER = 3          # missed checks before a home counts as gone
HOME_PATH = re.compile(r"/homes/nl/en/([^/?#]+)/([^/?#]+)/([^/?#]+)/?$")
MONEY = r"€\s*([\d,]+(?:\.\d+)?)"


def euros(pattern, text):
    m = re.search(pattern, text, re.I)
    return float(m.group(1).replace(",", "")) if m else None


def home_links(node):
    return {a["href"] for a in node.find_all("a", href=HOME_PATH)}


def parse(html):
    """Return {url: home} for every home on one listing page."""
    soup = BeautifulSoup(html, "html.parser")
    homes = {}
    for a in soup.find_all("a", href=HOME_PATH):
        url = urljoin(BASE, a["href"])
        if url in homes:
            continue
        # The card is the biggest block that links to this home only.
        card = a
        while card.parent is not None and len(home_links(card.parent)) == 1:
            card = card.parent
        text = " ".join(card.get_text(" ").split())
        labels = " ".join(x["aria-label"] for x in card.find_all(attrs={"aria-label": True}))
        city, building, unit = HOME_PATH.search(a["href"]).groups()
        heading = card.find(["h2", "h3", "h4"])
        name = " ".join(heading.get_text(" ").split()) if heading else unit.replace("-", " ")
        rent = euros(r"(?<!Excl\. )(?<!Excl\.)" + MONEY + r"\s*/\s*month", text)
        date = re.search(r"\b\d{1,2} [A-Z][a-z]{2,8} \d{4}\b", text)
        size = re.search(r"([\d.]+)\s*m\s*(?:2|²)", text)
        words = (text + " " + labels).lower()
        homes[url] = {
            "city": city,
            "building": building.replace("-", " ").title(),
            "name": name,
            "rent": rent,
            "extra": euros(r"Excl\.\s*" + MONEY, text) or 0,
            "allowance": euros(r"allowance:?\s*up to\s*" + MONEY, text) or 0,
            "date": date.group(0) if date else "see listing",
            "size": size.group(1) + " m²" if size else "see listing",
            "student": "student only" in text.lower(),
            "direct": "book directly" in words,
            "interest": "show interest" in words or "register interest" in words,
        }
    return homes


def crawl():
    session = requests.Session()
    session.headers["User-Agent"] = "personal-housing-alert/1.0 (non-commercial)"
    homes = {}
    for page in range(1, MAX_PAGES + 1):
        for attempt in range(3):
            try:
                r = session.get(f"{BASE}/homes/nl/en", params={"page": page}, timeout=30)
                if r.status_code < 500:
                    break
            except requests.RequestException:
                if attempt == 2:
                    raise
            time.sleep(5)
        if r.status_code == 404 and page > 1:
            break
        r.raise_for_status()
        found = parse(r.text)
        if not set(found) - set(homes):
            break
        homes.update(found)
        time.sleep(PAUSE)
    if not homes:
        sys.exit("No homes found: Codomo changed its page or is blocking this server.")
    return homes


def fits(h):
    if h["city"] != CITY:
        return False
    if DIRECT_ONLY and h["interest"] and not h["direct"]:
        return False
    if h["rent"] is None:
        return True  # better an extra alert than a missed home
    total = h["rent"] + h["extra"]
    return total <= MAX_TOTAL or (COUNT_ALLOWANCE and total - min(h["allowance"], MAX_ALLOWANCE) <= MAX_TOTAL)


def embed(url, h):
    total = None if h["rent"] is None else h["rent"] + h["extra"]
    if total is None:
        cost = "Price not found, see listing"
    else:
        cost = f"**€{total:,.2f}/month** (rent €{h['rent']:,.2f} + costs €{h['extra']:,.2f})"
        if h["allowance"]:
            cost += f"\nHousing allowance: maybe up to €{min(h['allowance'], MAX_ALLOWANCE):,.0f}"
        if total > MAX_TOTAL:
            cost += "\n⚠️ Over budget unless you get the allowance"
    how = ("⚡ Book directly: first to book and pay gets it" if h["direct"]
           else "🙋 Show interest: open at least 2 days, speed doesn't matter" if h["interest"]
           else "Booking type not found, see listing")
    return {
        "title": h["name"][:250],
        "url": url,
        "color": 0xE67E22 if h["direct"] else 0x2E7D32,
        "description": f"{cost}\n{how}",
        "fields": [
            {"name": "Available", "value": h["date"], "inline": True},
            {"name": "Size", "value": h["size"], "inline": True},
            {"name": "Building", "value": h["building"], "inline": True},
            {"name": "Student only", "value": "Yes" if h["student"] else "No", "inline": True},
        ],
    }


def post(payload):
    for _ in range(5):
        r = requests.post(WEBHOOK, json=payload, timeout=30)
        if r.status_code != 429:
            break
        time.sleep(float(r.json().get("retry_after", 2)) + 0.5)
    if not r.ok:
        # Don't use raise_for_status here: it would print the secret webhook URL.
        sys.exit(f"Discord refused the message (HTTP {r.status_code}).")


def save(seen):
    STATE.write_text(json.dumps(seen, indent=1, sort_keys=True) + "\n")


def main():
    if not WEBHOOK:
        sys.exit("DISCORD_WEBHOOK_URL is not set.")
    first_run = not STATE.exists()
    seen = {} if first_run else json.loads(STATE.read_text())  # {url: missed checks}
    homes = crawl()
    matches = {u: h for u, h in homes.items() if fits(h)}
    new = [u for u in matches if u not in seen]
    new.sort(key=lambda u: not matches[u]["direct"])
    in_city = sum(h["city"] == CITY for h in homes.values())
    print(f"{len(homes)} homes, {in_city} in {CITY}, {len(matches)} fit, {len(new)} new")

    if first_run:
        post({"content": f"✅ Codomo alerts are on. {in_city} homes listed in "
                         f"{CITY.title()}, {len(matches)} within your limits."})
    for i in range(0, len(new), 10):
        batch = new[i:i + 10]
        post({"content": f"{PING} 🏠 {len(batch)} new in {CITY.title()}".strip(),
              "embeds": [embed(u, matches[u]) for u in batch]})
        seen.update({u: 0 for u in batch})
        save(seen)

    # Forget homes that are gone, so they alert again if they come back.
    seen = {u: 0 if u in matches else n + 1 for u, n in seen.items()}
    save({u: n for u, n in seen.items() if n < FORGET_AFTER})


if __name__ == "__main__":
    main()
