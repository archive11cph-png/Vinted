"""Vinted Snipebot – Discord-bot + dashboard i ét.
Start med start.bat (Windows) eller start.sh (Mac/Linux) og åbn http://localhost:5000
"""
import asyncio
import hashlib
import hmac
import os
import socket
import webbrowser
import json
import logging
import threading
import re
import time
import uuid
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse

import discord
import requests

try:  # undgår "certificate verify failed" på Mac
    import certifi
    os.environ.setdefault("SSL_CERT_FILE", certifi.where())
except Exception:
    pass
try:  # ligner en rigtig Chrome-browser, så Vinted blokerer mindre
    from curl_cffi import requests as cffi_requests
except Exception:
    cffi_requests = None
from flask import Flask, jsonify, redirect, request, send_file, session

BASE = Path(__file__).parent
DATA = Path(os.environ.get("DATA_DIR") or BASE / "data")
DATA.mkdir(parents=True, exist_ok=True)
CFG_PATH = DATA / "config.json"
SEEN_PATH = DATA / "seen.json"
lock = threading.RLock()
logs = deque(maxlen=150)

DOMAINS = {
    "dk": "Danmark", "se": "Sverige", "de": "Tyskland", "fr": "Frankrig", "nl": "Holland",
    "be": "Belgien", "pl": "Polen", "es": "Spanien", "it": "Italien", "pt": "Portugal",
    "cz": "Tjekkiet", "lt": "Litauen", "at": "Østrig", "fi": "Finland",
    "co.uk": "UK", "com": "USA",
}


def log(msg):
    line = f"{datetime.now():%H:%M:%S}  {msg}"
    logs.appendleft(line)
    print(line, flush=True)


# ───────────────────────── config / seen ─────────────────────────
DEFAULT_CFG = {"token": "", "interval": 30, "max_per_cycle": 10, "running": True, "searches": []}

_proxy = os.environ.get("VINTED_PROXY", "").strip()
PROXIES = {"http": _proxy, "https": _proxy} if _proxy else None


def get_token(cfg):
    return (cfg.get("token") or os.environ.get("DISCORD_TOKEN", "")).strip()


def load_cfg():
    with lock:
        if CFG_PATH.exists():
            try:
                return {**DEFAULT_CFG, **json.loads(CFG_PATH.read_text("utf-8"))}
            except Exception:
                pass
        return {**DEFAULT_CFG, "searches": []}


def save_cfg(cfg):
    with lock:
        CFG_PATH.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), "utf-8")


def load_seen():
    with lock:
        if SEEN_PATH.exists():
            try:
                return json.loads(SEEN_PATH.read_text("utf-8"))
            except Exception:
                pass
        return {}


def save_seen(seen):
    with lock:
        SEEN_PATH.write_text(json.dumps(seen), "utf-8")


# ───────────────────────── Vinted ─────────────────────────
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


SKIP_PARAMS = {"page", "time", "order", "per_page", "search_id", "disabled_personalization", "currency"}


def domain_from_url(url):
    host = (urlparse(url or "").netloc or "").lower()
    if "vinted." in host:
        d = host.split("vinted.", 1)[1]
        if d in DOMAINS:
            return d
    return None


def build_params(s):
    """Laver API-parametre ud fra et indsat Vinted-link (alle filtre) + evt. manuelle felter."""
    domain = domain_from_url(s.get("url")) or s.get("domain", "dk")
    params = {}
    url = (s.get("url") or "").strip()
    if url:
        u = urlparse(url)
        m = re.search(r"/catalog/(\d+)", u.path)
        if m:
            params["catalog_ids"] = m.group(1)
        for k, v in parse_qsl(u.query):
            if k in SKIP_PARAMS or not v:
                continue
            k = k.replace("[]", "")
            if k == "catalog":
                k = "catalog_ids"
            params[k] = f"{params[k]},{v}" if k in params and k != "search_text" else v
    if s.get("query"):
        params["search_text"] = s["query"]
    if s.get("price_min") is not None:
        params["price_from"] = s["price_min"]
    if s.get("price_max") is not None:
        params["price_to"] = s["price_max"]
    params.update({"order": "newest_first", "per_page": 30, "page": 1})
    return domain, params


# Vinted lukkede /api/v2/catalog/items i september 2026 (giver 404).
# Kataloget ligger nu på api.vinted.<land>/svc-catalogue/items og kræver en anonym token,
# og id-filtrene hedder attribute_ids[...].
API_PARAM_MAP = {
    "catalog_ids": "attribute_ids[catalog]", "brand_ids": "attribute_ids[brand]",
    "size_ids": "attribute_ids[size]", "color_ids": "attribute_ids[color]",
    "material_ids": "attribute_ids[material]", "status_ids": "attribute_ids[status]",
}


def api_params(params):
    return {API_PARAM_MAP.get(k, k): v for k, v in params.items() if v not in (None, "")}


def web_params(s):
    """Parametre til selve kategorisiden (bruges som reserve)."""
    pairs = []
    url = (s.get("url") or "").strip()
    if url:
        u = urlparse(url)
        pairs = [(k, v) for k, v in parse_qsl(u.query) if k not in SKIP_PARAMS and v]
        m = re.search(r"/catalog/(\d+)", u.path)
        if m:
            pairs.append(("catalog[]", m.group(1)))
    if s.get("query"):
        pairs = [p for p in pairs if p[0] != "search_text"] + [("search_text", s["query"])]
    if s.get("price_min") is not None:
        pairs = [p for p in pairs if p[0] != "price_from"] + [("price_from", s["price_min"])]
    if s.get("price_max") is not None:
        pairs = [p for p in pairs if p[0] != "price_to"] + [("price_to", s["price_max"])]
    pairs.append(("order", "newest_first"))
    return pairs


def norm_item(it, domain):
    """Gør svar fra det nye API ens med det gamle format, så resten af koden virker."""
    box = it.get("item_box") or {}
    title = it.get("title") or ""
    first = box.get("first_line")
    brand = it.get("brand_title") or (first if first and first != title else None)
    parts = [p.strip() for p in (box.get("second_line") or "").split("·") if p.strip()]
    size = it.get("size_title") or (parts[0] if len(parts) > 1 else None)
    status = it.get("status") or (parts[-1] if parts else None)
    url = it.get("url") or f"/items/{it.get('id')}"
    if url.startswith("/"):
        url = f"https://www.vinted.{domain}{url}"
    out = dict(it)
    out.update(brand_title=brand, size_title=size, status=status, url=url)
    return out


def parse_ldjson(html, domain):
    found = []
    for m in re.finditer(r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', html, re.S | re.I):
        try:
            data = json.loads(m.group(1))
        except Exception:
            continue
        stack = [data]
        while stack:
            d = stack.pop()
            if isinstance(d, list):
                stack.extend(d)
            elif isinstance(d, dict):
                if d.get("@type") == "ItemList":
                    for el in d.get("itemListElement", []):
                        if isinstance(el, dict):
                            found.append(el.get("item") if isinstance(el.get("item"), dict) else el)
                else:
                    stack.extend(v for v in d.values() if isinstance(v, (dict, list)))
    out = []
    for it in found:
        url = it.get("url") or ""
        mid = re.search(r"/items/(\d+)", url)
        if not mid:
            continue
        offers = it.get("offers") or {}
        if isinstance(offers, list):
            offers = offers[0] if offers else {}
        brand = it.get("brand")
        brand = brand.get("name") if isinstance(brand, dict) else brand
        img = it.get("image")
        if isinstance(img, list):
            img = img[0] if img else None
        if isinstance(img, dict):
            img = img.get("url")
        if url.startswith("/"):
            url = f"https://www.vinted.{domain}{url}"
        out.append({"id": int(mid.group(1)), "title": it.get("name") or "", "url": url,
                    "price": {"amount": offers.get("price"), "currency_code": offers.get("priceCurrency", "")},
                    "photo": {"url": img}, "brand_title": brand, "size_title": None, "status": None})
    return out


def _cookie(sess, name):
    for getter in (lambda: [(c.name, c.value) for c in sess.cookies.jar],
                   lambda: [(c.name, c.value) for c in sess.cookies]):
        try:
            for n, v in getter():
                if n == name:
                    return v
        except Exception:
            pass
    try:
        return sess.cookies.get(name)
    except Exception:
        return None


class Vinted:
    def __init__(self):
        self.sessions = {}
        self.last_path = ""

    engine = property(lambda self: "curl_cffi" if cffi_requests else "requests")

    def _headers(self, api=False):
        h = {"Accept-Language": "da,en;q=0.8"}
        if not cffi_requests:
            h["User-Agent"] = UA
        if api:
            h["Accept"] = "application/json, text/plain, */*"
        return h

    def _session(self, domain, fresh=False):
        s = self.sessions.get(domain)
        if s and not fresh and time.time() - s[1] < 900:
            return s[0]
        sess = cffi_requests.Session(impersonate="chrome") if cffi_requests else requests.Session()
        sess.get(f"https://www.vinted.{domain}/", headers=self._headers(), timeout=20, proxies=PROXIES)  # cookies + token
        self.sessions[domain] = (sess, time.time())
        return sess

    def _api(self, domain, params):
        host = f"api.vinted.{domain}"
        last = None
        for attempt in range(2):
            sess = self._session(domain, fresh=attempt == 1)
            headers = {**self._headers(api=True), "Origin": f"https://www.vinted.{domain}",
                       "Referer": f"https://www.vinted.{domain}/"}
            token, anon = _cookie(sess, "access_token_web"), _cookie(sess, "anon_id")
            if token:
                headers["Authorization"] = f"Bearer {token}"
            if anon:
                headers["X-Anon-Id"] = anon
            r = sess.get(f"https://{host}/svc-catalogue/items?{urlencode(params)}", headers=headers,
                         timeout=20, proxies=PROXIES)
            if r.status_code in (401, 403, 429):
                last = f"HTTP {r.status_code}{'' if token else ', ingen token-cookie'}"
                time.sleep(2)
                continue
            if r.status_code != 200:
                raise RuntimeError(f"HTTP {r.status_code} fra {host}: {r.text[:100]!r}")
            data = r.json()
            items = data.get("items") if isinstance(data, dict) else None
            if items is None:
                raise RuntimeError(f"uventet svar fra {host}: {str(data)[:140]}")
            return items
        raise RuntimeError(f"afvist af {host} ({last})")

    def _html(self, domain, s):
        sess = self._session(domain)
        r = sess.get(f"https://www.vinted.{domain}/catalog?{urlencode(web_params(s))}", headers=self._headers(),
                     timeout=25, proxies=PROXIES)
        if r.status_code != 200:
            raise RuntimeError(f"HTTP {r.status_code}")
        return parse_ldjson(r.text, domain)

    def search(self, s):
        domain, params = build_params(s)
        errors = []
        try:
            items = [norm_item(i, domain) for i in self._api(domain, api_params(params))]
            self.last_path = "api"
            return items
        except Exception as ex:  # noqa
            errors.append(f"API: {ex}")
        try:
            items = self._html(domain, s)
            if items:
                self.last_path = "html"
                return items
            errors.append("Side: ingen opslag kunne læses")
        except Exception as ex:  # noqa
            errors.append(f"Side: {ex}")
        raise RuntimeError(" | ".join(errors))


vinted = Vinted()


def money(v, cur=""):
    if v is None:
        return None
    if isinstance(v, dict):
        amount, cur = v.get("amount"), v.get("currency_code", "")
    else:
        amount = v
    try:
        a = float(amount)
        amount = f"{a:g}" if a == int(a) else f"{a:.2f}"
    except Exception:
        pass
    return f"{amount} {cur}".strip()


def passes(it, s):
    text = f"{it.get('title', '')} {it.get('brand_title', '')}".lower()
    inc = [w.strip().lower() for w in (s.get("include") or "").split(",") if w.strip()]
    exc = [w.strip().lower() for w in (s.get("exclude") or "").split(",") if w.strip()]
    return all(w in text for w in inc) and not any(w in text for w in exc)


def make_embed(it, s):
    url = it.get("url") or f"https://www.vinted.{s['domain']}/items/{it['id']}"
    e = discord.Embed(title=(it.get("title") or "Uden titel")[:250], url=url,
                      color=0x09B1BA, timestamp=datetime.now(timezone.utc))
    e.add_field(name="💰 Pris", value=money(it.get("price"), it.get("currency")) or "?", inline=True)
    if it.get("total_item_price"):
        e.add_field(name="🧾 Inkl. gebyr", value=money(it["total_item_price"]), inline=True)
    if it.get("brand_title"):
        e.add_field(name="🏷️ Brand", value=it["brand_title"], inline=True)
    if it.get("size_title"):
        e.add_field(name="📏 Størrelse", value=it["size_title"], inline=True)
    if it.get("status"):
        e.add_field(name="✨ Stand", value=str(it["status"]), inline=True)
    if it.get("favourite_count") is not None:
        e.add_field(name="❤️ Likes", value=str(it["favourite_count"]), inline=True)
    user = it.get("user") or {}
    if user.get("login"):
        prof = user.get("profile_url")
        e.add_field(name="👤 Sælger", value=f"[{user['login']}]({prof})" if prof else user["login"], inline=True)
    photo = (it.get("photo") or {}).get("url")
    if photo:
        e.set_image(url=photo)
    e.set_footer(text=f"{s.get('name', 'Søgning')} • vinted.{s['domain']}")
    return e, url


# ───────────────────────── Discord ─────────────────────────
class Bot:
    def __init__(self):
        self.loop = None
        self.client = None
        self.thread = None
        self.status = "offline"
        self.error = ""
        self.name = ""
        self.user_id = None

    def start(self, token):
        self.stop()
        self.status, self.error = "connecting", ""
        self.thread = threading.Thread(target=self._run, args=(token,), daemon=True)
        self.thread.start()

    def _run(self, token):
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        client = discord.Client(intents=discord.Intents.default())
        self.client = client

        @client.event
        async def on_ready():
            self.status = "online"
            self.name = str(client.user)
            self.user_id = client.user.id
            log(f"Discord-bot online som {self.name}")

        try:
            self.loop.run_until_complete(client.start(token))
        except discord.LoginFailure:
            self.status, self.error = "error", "Discord afviste tokenen. Tryk Reset Token under fanen Bot, kopiér den nye token med det samme, og indsæt den igen."
            log(self.error)
        except Exception as ex:  # noqa
            self.status, self.error = "error", f"Kunne ikke forbinde til Discord ({type(ex).__name__}: {ex})"
            log(self.error)
        finally:
            if self.status != "error":
                self.status = "offline"

    def stop(self):
        if self.client and self.loop and self.loop.is_running():
            try:
                asyncio.run_coroutine_threadsafe(self.client.close(), self.loop).result(5)
            except Exception:
                pass
        if self.thread:
            self.thread.join(timeout=5)
        self.status, self.name, self.user_id = "offline", "", None

    def guilds(self):
        if self.status != "online":
            return []
        out = []
        for g in self.client.guilds:
            chans = [{"id": str(c.id), "name": c.name} for c in g.text_channels
                     if c.permissions_for(g.me).send_messages]
            out.append({"id": str(g.id), "name": g.name, "channels": chans})
        return out

    async def _create_channel(self, guild_id, name):
        g = self.client.get_guild(int(guild_id))
        return await g.create_text_channel(name)

    def create_channel(self, guild_id, name):
        fut = asyncio.run_coroutine_threadsafe(self._create_channel(guild_id, name), self.loop)
        return fut.result(timeout=20)

    async def _send(self, channel_id, embed, url):
        ch = self.client.get_channel(int(channel_id)) or await self.client.fetch_channel(int(channel_id))
        view = discord.ui.View()
        view.add_item(discord.ui.Button(label="Åbn på Vinted", url=url, style=discord.ButtonStyle.link))
        await ch.send(embed=embed, view=view)

    def send(self, channel_id, embed, url):
        fut = asyncio.run_coroutine_threadsafe(self._send(channel_id, embed, url), self.loop)
        fut.result(timeout=20)


bot = Bot()


# ───────────────────────── scanner ─────────────────────────
def process(s, cfg, force_first=False):
    items = vinted.search(s)
    seen = load_seen()
    key = s["id"]
    if key not in seen and not force_first:
        seen[key] = [i["id"] for i in items]
        save_seen(seen)
        log(f"[{s['name']}] Klar – sender kun nye opslag herfra ({len(items)} eksisterende ignoreret)")
        return 0
    known = set(seen.get(key, []))
    new = [i for i in items if i["id"] not in known]
    seen[key] = (list(known) + [i["id"] for i in new])[-2000:]
    save_seen(seen)
    sent = 0
    for it in reversed(new):  # ældste først
        if not passes(it, s):
            continue
        if sent >= cfg["max_per_cycle"]:
            break
        e, url = make_embed(it, s)
        bot.send(s["channel_id"], e, url)
        sent += 1
        time.sleep(1)
    if sent:
        log(f"[{s['name']}] Sendte {sent} nye opslag")
    return sent


def scanner():
    while True:
        cfg = load_cfg()
        if bot.status == "online" and cfg.get("running", True):
            for s in cfg["searches"]:
                if not s.get("enabled") or not s.get("channel_id"):
                    continue
                try:
                    process(s, cfg)
                except Exception as ex:  # noqa
                    log(f"[{s['name']}] Fejl: {ex}")
                time.sleep(2)
        time.sleep(max(10, int(cfg.get("interval", 30))))


# ───────────────────────── web / dashboard ─────────────────────────
app = Flask(__name__)
logging.getLogger("werkzeug").setLevel(logging.ERROR)

PASSWORD = os.environ.get("DASHBOARD_PASSWORD", "")
CLOUD = bool(os.environ.get("PORT"))
app.secret_key = os.environ.get("SECRET_KEY") or hashlib.sha256(("vsb-" + PASSWORD).encode()).hexdigest()
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  PERMANENT_SESSION_LIFETIME=timedelta(days=30))

LOGIN_HTML = """<!DOCTYPE html><html lang="da"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Log ind</title><style>body{margin:0;background:#0f1115;color:#e7eaf0;font:15px system-ui,sans-serif;display:grid;place-items:center;min-height:100vh}
form{background:#171a21;border:1px solid #262b36;border-radius:14px;padding:26px;width:min(340px,92vw)}h1{font-size:19px;margin:0 0 16px}
input{width:100%;padding:11px;border-radius:8px;border:1px solid #262b36;background:#0f1218;color:#e7eaf0;font:inherit;margin-bottom:12px}
button{width:100%;padding:11px;border:0;border-radius:8px;background:#09b1ba;color:#04292b;font:inherit;font-weight:700;cursor:pointer}.e{color:#ef5b5b;margin-bottom:10px}</style></head>
<body><form method="post"><h1>🎯 Vinted Snipebot</h1><div class="e">__ERR__</div><input type="password" name="password" placeholder="Adgangskode" autofocus><button>Log ind</button></form></body></html>"""


@app.before_request
def guard():
    p = request.path
    if p in ("/health", "/login"):
        return None
    if CLOUD and not PASSWORD:
        return ("Sæt variablen DASHBOARD_PASSWORD i din hosting (fx Railway → Variables) og genstart. "
                "Så er dashboardet beskyttet med en adgangskode.", 503)
    if PASSWORD and not session.get("ok"):
        if p.startswith("/api/"):
            return jsonify(error="Log ind først"), 401
        return redirect("/login")
    return None


@app.route("/login", methods=["GET", "POST"])
def login():
    if not PASSWORD:
        return redirect("/")
    err = ""
    if request.method == "POST":
        if hmac.compare_digest(request.form.get("password", ""), PASSWORD):
            session["ok"] = True
            session.permanent = True
            return redirect("/")
        time.sleep(1.5)
        err = "Forkert adgangskode"
    return LOGIN_HTML.replace("__ERR__", err)


@app.get("/logout")
def logout():
    session.clear()
    return redirect("/login")


@app.get("/health")
def health():
    return "ok"


@app.get("/")
def index():
    return send_file(BASE / "dashboard.html")


@app.get("/api/state")
def state():
    cfg = load_cfg()
    invite = (f"https://discord.com/oauth2/authorize?client_id={bot.user_id}&scope=bot&permissions=19472"
              if bot.user_id else "")
    return jsonify(status=bot.status, error=bot.error, bot_name=bot.name, invite=invite,
                   has_token=bool(get_token(cfg)), running=cfg.get("running", True), auth=bool(PASSWORD), cloud=CLOUD, interval=cfg["interval"],
                   max_per_cycle=cfg["max_per_cycle"], searches=cfg["searches"],
                   guilds=bot.guilds(), logs=list(logs), domains=DOMAINS)


TOKEN_RE = re.compile(r"[\w-]{15,}\.[\w-]{4,}\.[\w-]{15,}")


def token_hint(t):
    if re.fullmatch(r"\d{17,20}", t):
        return "Det her er et ID (tal), ikke tokenen. Tokenen er en lang tekst med to punktummer."
    if re.fullmatch(r"[a-fA-F0-9]{64}", t):
        return "Det her ligner en Public Key. Tokenen findes under fanen Bot → Reset Token."
    if re.fullmatch(r"[\w-]{28,36}", t):
        return "Det her ligner en Client Secret. Tokenen findes under fanen Bot → Reset Token."
    return "Tokenen skal have tre dele adskilt af punktummer. Tryk Reset Token under fanen Bot, og kopiér hele teksten."


@app.post("/api/token")
def set_token():
    token = (request.json.get("token") or "").strip().strip("\"'")
    if token.lower().startswith("bot "):
        token = token[4:]
    token = "".join(token.split())
    if not token:
        return jsonify(error="Indsæt en token"), 400
    if not TOKEN_RE.fullmatch(token):
        return jsonify(error=token_hint(token)), 400
    cfg = load_cfg()
    cfg["token"] = token
    cfg["running"] = True
    save_cfg(cfg)
    bot.start(token)
    return jsonify(ok=True)


@app.post("/api/disconnect")
def disconnect():
    cfg = load_cfg()
    cfg["token"] = ""
    save_cfg(cfg)
    bot.stop()
    return jsonify(ok=True)


@app.post("/api/engine")
def engine():
    want = bool((request.json or {}).get("running"))
    cfg = load_cfg()
    cfg["running"] = want
    save_cfg(cfg)
    if want:
        tok = get_token(cfg)
        if not tok:
            return jsonify(error="Indsæt din bot-token først"), 400
        if bot.status not in ("online", "connecting"):
            bot.start(tok)
        log("Botten startes")
    else:
        bot.stop()
        log("Botten stoppet")
    return jsonify(ok=True)


@app.post("/api/settings")
def settings():
    d = request.json
    cfg = load_cfg()
    cfg["interval"] = max(10, int(d.get("interval", 30)))
    cfg["max_per_cycle"] = max(1, min(30, int(d.get("max_per_cycle", 10))))
    save_cfg(cfg)
    return jsonify(ok=True)


def num(v):
    try:
        return None if v in (None, "") else float(v)
    except Exception:
        return None


@app.post("/api/search")
def upsert_search():
    d = request.json
    cfg = load_cfg()
    sid = d.get("id") or uuid.uuid4().hex[:8]
    url = (d.get("url") or "").strip()
    new = {
        "id": sid,
        "name": (d.get("name") or "Ny søgning")[:60],
        "query": (d.get("query") or "").strip(),
        "url": url,
        "domain": domain_from_url(url) or (d.get("domain") if d.get("domain") in DOMAINS else "dk"),
        "price_min": num(d.get("price_min")),
        "price_max": num(d.get("price_max")),
        "include": d.get("include") or "",
        "exclude": d.get("exclude") or "",
        "channel_id": str(d.get("channel_id") or ""),
        "enabled": bool(d.get("enabled", True)),
    }
    for i, s in enumerate(cfg["searches"]):
        if s["id"] == sid:
            cfg["searches"][i] = new
            break
    else:
        cfg["searches"].append(new)
    save_cfg(cfg)
    return jsonify(ok=True, id=sid)


@app.post("/api/vinted-test")
def vinted_test():
    try:
        items = vinted.search({"domain": (request.json or {}).get("domain", "dk")})
        return jsonify(ok=True, count=len(items), engine=vinted.engine, path=vinted.last_path)
    except Exception as ex:  # noqa
        log(f"Vinted-test fejlede: {ex}")
        return jsonify(error=f"{type(ex).__name__}: {ex}"), 500


@app.post("/api/channel")
def make_channel():
    d = request.json
    if bot.status != "online":
        return jsonify(error="Botten er ikke online"), 400
    try:
        ch = bot.create_channel(d["guild_id"], (d.get("name") or "vinted")[:90])
        log(f"Oprettede kanal #{ch.name}")
        return jsonify(ok=True, id=str(ch.id))
    except discord.Forbidden:
        return jsonify(error="Botten må ikke oprette kanaler. Tryk 'Tilføj bot til en server' igen – den beder nu om rettigheden."), 403
    except Exception as ex:  # noqa
        return jsonify(error=str(ex)), 500


@app.delete("/api/search/<sid>")
def delete_search(sid):
    cfg = load_cfg()
    cfg["searches"] = [s for s in cfg["searches"] if s["id"] != sid]
    save_cfg(cfg)
    seen = load_seen()
    seen.pop(sid, None)
    save_seen(seen)
    return jsonify(ok=True)


@app.post("/api/search/<sid>/reset")
def reset_search(sid):
    seen = load_seen()
    seen.pop(sid, None)
    save_seen(seen)
    return jsonify(ok=True)


@app.post("/api/search/<sid>/test")
def test_search(sid):
    cfg = load_cfg()
    s = next((x for x in cfg["searches"] if x["id"] == sid), None)
    if not s:
        return jsonify(error="Søgning findes ikke"), 404
    if bot.status != "online":
        return jsonify(error="Botten er ikke online"), 400
    if not s.get("channel_id"):
        return jsonify(error="Vælg en kanal først"), 400
    try:
        items = vinted.search(s)
        chosen = [i for i in items if passes(i, s)][:3]
        if not chosen:
            return jsonify(error="Ingen opslag fundet med de filtre – prøv et bredere link"), 404
        for it in reversed(chosen):
            e, url = make_embed(it, s)
            bot.send(s["channel_id"], e, url)
            time.sleep(1)
        return jsonify(ok=True, sent=len(chosen))
    except Exception as ex:  # noqa
        log(f"[{s['name']}] Test fejlede: {ex}")
        return jsonify(error=str(ex)), 500


def free_port(start=8787):
    for p in range(start, start + 20):
        with socket.socket() as sk:
            if sk.connect_ex(("127.0.0.1", p)) != 0:
                return p
    return start


if __name__ == "__main__":
    cfg = load_cfg()
    tok = get_token(cfg)
    if tok and cfg.get("running", True):
        bot.start(tok)
    threading.Thread(target=scanner, daemon=True).start()
    env_port = os.environ.get("PORT")
    port = int(env_port) if env_port else free_port()
    host = "0.0.0.0" if env_port else "127.0.0.1"
    log(f"Dashboard kører på port {port}  (Vinted-motor: {vinted.engine}{', proxy' if PROXIES else ''})")
    if not env_port:
        threading.Timer(1.5, lambda: webbrowser.open(f"http://localhost:{port}")).start()
    try:
        from waitress import serve
    except ImportError:
        serve = None
    if serve:
        serve(app, host=host, port=port, threads=8)
    else:
        app.run(host=host, port=port, debug=False)
