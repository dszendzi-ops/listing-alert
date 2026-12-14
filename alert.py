"""Prague Listing Alert Agent for ResiCo.

Runs every 10 minutes on GitHub Actions. It pulls flats for sale in Prague 1, 2, 3 and 10
from Sreality, applies the spec's filters, asks Claude for a verdict on each new match,
and emails it. State (listings already seen) lives in seen.json, kept in the Actions cache.

Logs are public in a public repo, so this script prints counts only, never listing details.
"""

import json
import os
import re
import smtplib
import sys
import time
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from html import escape
from zoneinfo import ZoneInfo

import requests

# ---------------------------------------------------------------- settings
PRAGUE = ZoneInfo("Europe/Prague")
STATE_FILE = "seen.json"

DEFAULT_CAP = 145_000          # CZK per m2
CAP_BY_DISTRICT = {1: 150_000}  # Prague 1 gets a higher cap
MIN_M2, MAX_M2 = 50, 95
WHATSAPP_SCORE = 5              # used once WhatsApp is switched on

# district number -> (Sreality district id, priority, cadastral areas)
AREAS = {
    2: (5002, 1, ["Vinohrady", "Nové Město", "Vyšehrad", "Nusle"]),
    3: (5003, 2, ["Žižkov", "Vinohrady"]),
    1: (5001, 3, ["Staré Město", "Nové Město", "Malá Strana", "Josefov", "Hradčany"]),
    10: (5010, 4, ["Vinohrady", "Vršovice"]),
}

SUB_SLUG = {2: "1+kk", 3: "1+1", 4: "2+kk", 5: "2+1", 6: "3+kk", 7: "3+1", 8: "4+kk",
            9: "4+1", 10: "5+kk", 11: "5+1", 12: "6-a-vice", 16: "atypicky"}

API = "https://www.sreality.cz/api/v1/estates"
HEADERS = {"User-Agent": "Mozilla/5.0 (personal listing alert; low volume)"}

MODEL = os.environ.get("CLAUDE_MODEL", "claude-sonnet-5-5")
EMAIL_FROM = os.environ.get("GMAIL_ADDRESS", "")
EMAIL_TO = [a.strip() for a in os.environ.get("ALERT_TO", EMAIL_FROM).split(",") if a.strip()]
DRY_RUN = os.environ.get("DRY_RUN", "") == "1"


# ---------------------------------------------------------------- state
def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"listings": {}, "last_digest": "", "empty_runs": 0, "health_sent": ""}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)


# ---------------------------------------------------------------- Sreality (v1 feed)
def fetch_district(district_id):
    """All flats for sale in one Prague district (the feed returns 100 per page)."""
    out, offset = [], 0
    while offset < 3000:
        params = {"category_main_cb": 1, "category_type_cb": 1, "locality_region_id": 10,
                  "locality_district_id": district_id, "limit": 100, "offset": offset}
        r = requests.get(f"{API}/search", params=params, headers=HEADERS, timeout=40)
        if r.status_code != 200:
            raise RuntimeError(f"HTTP {r.status_code}")
        data = r.json()
        results = data.get("results") or []
        out.extend(results)
        total = (data.get("pagination") or {}).get("total", 0)
        offset += len(results)
        if not results or offset >= total:
            break
        time.sleep(1)
    return out


def fetch_detail(hash_id):
    r = requests.get(f"{API}/{hash_id}", headers=HEADERS, timeout=30)
    r.raise_for_status()
    return r.json().get("result") or {}


def _num(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return v
    if isinstance(v, dict):
        for k in ("value_raw", "value", "amount"):
            if isinstance(v.get(k), (int, float)) and not isinstance(v.get(k), bool):
                return v[k]
    return None


def find_price(e):
    for k in ("price_czk", "price_summary_czk", "price", "price_total_czk"):
        n = _num(e.get(k))
        if n:
            return n
    for k, v in e.items():   # any other price-like field that is a whole-flat amount
        if "price" in k and "m2" not in k and "unit" not in k:
            n = _num(v)
            if n and n > 100_000:
                return n
    return None


def listing_url(e, loc):
    sub = (e.get("category_sub_cb") or {}).get("name", "byt").replace(" ", "-")
    slug = "-".join(s for s in (loc.get("city_seo_name"), loc.get("citypart_seo_name"),
                                loc.get("street_seo_name")) if s) or "praha"
    return f"https://www.sreality.cz/detail/prodej/byt/{sub}/{slug}/{e['hash_id']}"


STATS = {"no_price": 0, "keys_shown": False}


def parse(e):
    """Turn a raw listing into a candidate dict, or None if it fails the basic rules."""
    name = e.get("advert_name") or e.get("name") or ""
    loc = e.get("locality") or {}
    m_area = re.search(r"(\d+)\s*m²", name)
    district_text = loc.get("district") or ""
    m_d = re.search(r"Praha\s*(\d+)", district_text)
    cad = (loc.get("citypart") or "").strip()
    if not m_area or not m_d:
        return None
    area, district = int(m_area.group(1)), int(m_d.group(1))
    if district not in AREAS or cad not in AREAS[district][2]:
        return None
    if not (MIN_M2 <= area <= MAX_M2):
        return None
    lname = name.lower()
    if "podíl" in lname or "draž" in lname or any("auction" in k and e.get(k) for k in e):
        return None
    price = find_price(e)
    if not price:
        STATS["no_price"] += 1
        if not STATS["keys_shown"]:
            print("No price found; listing fields are:", sorted(k for k in e if "image" not in k))
            STATS["keys_shown"] = True
        return None
    if price < 500_000:
        return None
    per_m2 = price / area
    if per_m2 > CAP_BY_DISTRICT.get(district, DEFAULT_CAP):
        return None
    street = loc.get("street") or ""
    images = ["https:" + u if u.startswith("//") else u for u in (e.get("advert_images") or [])][:4]
    return {
        "id": str(e["hash_id"]), "name": name,
        "locality": ", ".join(s for s in (street, f"{district_text} - {cad}") if s),
        "district": district, "cadastral": cad, "priority": AREAS[district][1], "area": area,
        "price": int(price), "per_m2": int(per_m2), "url": listing_url(e, loc), "images": images,
    }


def _find_named(obj, words):
    """Look through the detail record for a field whose key mentions one of `words`."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if any(w in k.lower() for w in words):
                if isinstance(v, dict) and "name" in v:
                    return str(v["name"])
                if isinstance(v, (str, int)):
                    return str(v)
            found = _find_named(v, words)
            if found:
                return found
    elif isinstance(obj, list):
        for v in obj:
            found = _find_named(v, words)
            if found:
                return found
    return ""


def _strip(obj):
    """Detail record without images and long text, for Claude's key fields."""
    if isinstance(obj, dict):
        return {k: _strip(v) for k, v in obj.items()
                if "image" not in k and k not in ("advert_description",) and v not in (None, "", [], {})}
    if isinstance(obj, list):
        return [_strip(v) for v in obj[:10]]
    return obj


def detail_fields(detail):
    ownership = _find_named(detail, ("ownership", "vlastnictvi", "vlastnictví"))
    text = detail.get("advert_description") or ""
    facts = json.dumps(_strip(detail), ensure_ascii=False)[:5000]
    return ownership, text, facts


# ---------------------------------------------------------------- Claude
SCORING_PROMPT = """You assess Prague flats for ResiCo, a company that buys flats of about 70 m2
in Prague 1, 2, 3 and Vinohrady/Vrsovice in Prague 10, refurbishes them and sells them.
Purchase assumption is about CZK 141,000 per m2. Personal ownership (osobni) only.
Good fits: original or dated condition needing a full refurbishment, upper floors with a lift,
good street, clean title. Poor fits: ground floor, tenant in place, encumbrances, area inflated
by cellar/terrace/garden, already renovated (little margin left).

Reply with JSON only, no other text:
{"condition": "...", "ownership": "...", "floor_lift": "...", "area_check": "...",
 "red_flags": "...", "fit": "flip | long-term let | pass - one line of reasoning", "score": 1-10}"""


def score(c, facts, text, images):
    import anthropic
    client = anthropic.Anthropic()
    body = (f"{c['name']}\n{c['locality']}\nPrice CZK {c['price']:,} ({c['per_m2']:,}/m2)\n\n"
            f"Key fields:\n{facts}\n\nDescription:\n{text[:4000]}")

    def ask(with_images):
        content = [{"type": "text", "text": body}]
        if with_images:
            content += [{"type": "image", "source": {"type": "url", "url": u}} for u in images]
        msg = client.messages.create(model=MODEL, max_tokens=600, system=SCORING_PROMPT,
                                     messages=[{"role": "user", "content": content}])
        raw = msg.content[0].text
        return json.loads(raw[raw.find("{"): raw.rfind("}") + 1])

    try:
        return ask(bool(images))
    except Exception:
        try:
            return ask(False)
        except Exception as exc:
            return {"fit": f"Claude scoring failed ({type(exc).__name__})", "score": 0}


# ---------------------------------------------------------------- email
def send_email(subject, html):
    if DRY_RUN:
        print(f"[dry run] would email: {len(subject)}-char subject")
        return
    msg = MIMEMultipart("alternative")
    msg["Subject"], msg["From"], msg["To"] = subject, EMAIL_FROM, ", ".join(EMAIL_TO)
    msg.attach(MIMEText(html, "html", "utf-8"))
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as s:
        s.login(EMAIL_FROM, os.environ["GMAIL_APP_PASSWORD"])
        s.sendmail(EMAIL_FROM, EMAIL_TO, msg.as_string())


def label(c):
    return f"P{c['district']} · {c['cadastral']} · {c['area']} m²"


def alert_html(c, v, image, old_price=None):
    drop = (f"<p><b>Price drop:</b> CZK {old_price:,} → {c['price']:,}</p>" if old_price else "")
    rows = "".join(f"<tr><td><b>{escape(k.replace('_', ' ').title())}</b></td><td>{escape(str(v.get(k, '')))}</td></tr>"
                   for k in ["condition", "ownership", "floor_lift", "area_check", "red_flags", "fit", "score"])
    img = f'<p><img src="{escape(image)}" width="480"></p>' if image else ""
    return (f"<h3>{escape(c['name'])}</h3><p>{escape(c['locality'])} · priority {c['priority']}</p>"
            f"<p><b>CZK {c['price']:,}</b> · {c['per_m2']:,} CZK/m²</p>{drop}{img}"
            f"<table cellpadding='4'>{rows}</table>"
            f"<p><a href='{escape(c['url'])}'>Open on Sreality</a></p>")


def digest_html(entries):
    rows = "".join(
        f"<tr><td>P{e['district']}</td><td>{escape(e['cadastral'])}</td><td>{e['area']} m²</td>"
        f"<td>{e['price']:,}</td><td>{e['per_m2']:,}</td><td>{e.get('score', '')}</td>"
        f"<td>{escape(str(e.get('fit', '')))}</td><td><a href='{escape(e['url'])}'>link</a></td></tr>"
        for e in entries)
    return ("<table cellpadding='4' border='1' style='border-collapse:collapse'>"
            "<tr><th>District</th><th>Area</th><th>Size</th><th>Price CZK</th><th>CZK/m²</th>"
            f"<th>Score</th><th>Fit</th><th></th></tr>{rows}</table>")


# ---------------------------------------------------------------- main
def main():
    state = load_state()
    listings = state["listings"]
    first_run = not listings
    now = datetime.now(PRAGUE)
    today = now.strftime("%Y-%m-%d")

    raw_total, candidates = 0, []
    for district, (did, _, _) in AREAS.items():
        try:
            estates = fetch_district(did)
        except Exception as exc:
            print(f"District {district}: fetch failed ({exc})")
            continue
        raw_total += len(estates)
        candidates += [c for c in (parse(e) for e in estates) if c]
        time.sleep(1)

    print(f"Fetched {raw_total} listings, {len(candidates)} pass price/size/area rules"
          + (f"; {STATS['no_price']} in-area listings had no readable price" if STATS["no_price"] else ""))

    # Health check: nothing at all came back
    if raw_total == 0:
        state["empty_runs"] = state.get("empty_runs", 0) + 1
        if state["empty_runs"] >= 6 and state.get("health_sent") != today:
            send_email("Listing alert: no listings found for an hour",
                       "<p>Sreality returned nothing for 6 runs in a row. The API may have changed.</p>")
            state["health_sent"] = today
        save_state(state)
        return
    state["empty_runs"] = 0

    new_alerts = 0
    baseline = []
    for c in sorted(candidates, key=lambda x: (x["priority"], x["per_m2"])):
        prev = listings.get(c["id"])
        old_price = None
        if prev:
            if c["price"] >= prev["price"]:
                continue                      # already alerted, no drop
            old_price = prev["price"]

        images = c.pop("images", [])
        try:
            ownership, text, facts = detail_fields(fetch_detail(c["id"]))
        except Exception:
            ownership, text, facts = "", "", ""
        record = {**c, "first_seen": prev["first_seen"] if prev else today, "day": today}

        if "družstev" in ownership.lower():
            listings[c["id"]] = {**record, "excluded": "družstevní"}
            continue

        if first_run:
            record["digested"] = True         # already sent in the go-live email
            baseline.append(record)
            listings[c["id"]] = record
            continue

        verdict = score(c, facts, text, images)
        record.update({"score": verdict.get("score", 0), "fit": verdict.get("fit", "")})
        listings[c["id"]] = record
        prefix = "Price drop · " if old_price else ""
        subject = f"🏠 {prefix}{label(c)} · {c['per_m2'] // 1000}k/m² · Claude {verdict.get('score', '?')}/10"
        send_email(subject, alert_html(c, verdict, images[0] if images else None, old_price))
        new_alerts += 1
        time.sleep(1)

    if baseline:
        send_email(f"Listing alert is live: {len(baseline)} flats currently match",
                   "<p>These match the filters today. From now on you'll get an email for each new "
                   "match, with Claude's verdict.</p>" + digest_html(baseline))

    # 7:00 digest of yesterday's matches
    if now.hour >= 7 and state.get("last_digest") != today and not first_run:
        yesterday = [e for e in listings.values()
                     if e.get("day") and e["day"] < today and e["day"] >= state.get("last_digest", "")
                     and not e.get("excluded") and e.get("digested") is not True]
        if yesterday:
            yesterday.sort(key=lambda e: (e["priority"], -int(e.get("score") or 0)))
            send_email(f"Daily digest: {len(yesterday)} matches", digest_html(yesterday))
            for e in yesterday:
                e["digested"] = True
        state["last_digest"] = today

    save_state(state)
    print(f"Sent {new_alerts} alerts" + (f"; baseline of {len(baseline)}" if baseline else ""))


if __name__ == "__main__":
    sys.exit(main())
