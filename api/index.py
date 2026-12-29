
"""Stock price range alerts for many users, with phone notifications through ntfy.

Vercel environment variables:
  APP_PASSWORD          used only by the scheduler that calls /?check=1
  GOOGLE_VERIFICATION   optional, the code from Google Search Console
  plus the two that Upstash Redis adds by itself
"""
import base64
import hashlib
import hmac
import html
import json
import math
import os
import re
import secrets
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler

MAX_USERS = 200          # keeps one check run short and within free limits
SESSION_SECONDS = 30 * 24 * 3600

# Countries with several time zones are listed by city.
COUNTRIES = {
    "India": "Asia/Kolkata", "Pakistan": "Asia/Karachi", "Bangladesh": "Asia/Dhaka",
    "Nepal": "Asia/Kathmandu", "Sri Lanka": "Asia/Colombo",
    "United Arab Emirates": "Asia/Dubai", "Saudi Arabia": "Asia/Riyadh",
    "Singapore": "Asia/Singapore", "Malaysia": "Asia/Kuala_Lumpur",
    "Indonesia (Jakarta)": "Asia/Jakarta", "Philippines": "Asia/Manila",
    "Thailand": "Asia/Bangkok", "Vietnam": "Asia/Ho_Chi_Minh", "China": "Asia/Shanghai",
    "Hong Kong": "Asia/Hong_Kong", "Japan": "Asia/Tokyo", "South Korea": "Asia/Seoul",
    "Australia (Sydney)": "Australia/Sydney", "Australia (Perth)": "Australia/Perth",
    "New Zealand": "Pacific/Auckland", "United Kingdom": "Europe/London",
    "Ireland": "Europe/Dublin", "Germany": "Europe/Berlin", "France": "Europe/Paris",
    "Netherlands": "Europe/Amsterdam", "Switzerland": "Europe/Zurich",
    "Turkey": "Europe/Istanbul", "Russia (Moscow)": "Europe/Moscow",
    "Egypt": "Africa/Cairo", "Nigeria": "Africa/Lagos", "Kenya": "Africa/Nairobi",
    "South Africa": "Africa/Johannesburg", "USA (New York)": "America/New_York",
    "USA (Chicago)": "America/Chicago", "USA (Denver)": "America/Denver",
    "USA (Los Angeles)": "America/Los_Angeles", "Canada (Toronto)": "America/Toronto",
    "Canada (Vancouver)": "America/Vancouver", "Mexico (Mexico City)": "America/Mexico_City",
    "Brazil (Sao Paulo)": "America/Sao_Paulo",
}


def country_options(selected=""):
    first = '<option value="">Choose your country</option>'
    return first + "".join(
        f'<option{" selected" if name == selected else ""}>{html.escape(name)}</option>'
        for name in sorted(COUNTRIES))


CLOCK = """<section data-zone="{zone}" id="clock">
<h2>World clock</h2><table id="world"></table>
<h2>Trading sessions</h2><small id="yours"></small><table id="sessions"></table>
<small>Usual forex session hours. Holidays are not included.</small>
</section>
<script>
(function () {
  var mine = document.getElementById("clock").dataset.zone ||
             Intl.DateTimeFormat().resolvedOptions().timeZone;
  var cities = [["Your time", mine], ["Tokyo", "Asia/Tokyo"], ["London", "Europe/London"],
                ["New York", "America/New_York"], ["Sydney", "Australia/Sydney"]];
  var sessions = [["Asia (Tokyo)", "Asia/Tokyo", 9, 18], ["London", "Europe/London", 8, 17],
                  ["New York", "America/New_York", 8, 17], ["Sydney", "Australia/Sydney", 7, 16]];
  function format(date, zone, options) {
    options.timeZone = zone;
    return new Intl.DateTimeFormat("en-GB", options).format(date);
  }
  // Calendar date and time in a zone, written as if it were UTC.
  function wall(date, zone) {
    var p = {};
    new Intl.DateTimeFormat("en-US", {timeZone: zone, hourCycle: "h23", year: "numeric",
      month: "numeric", day: "numeric", hour: "numeric", minute: "numeric", second: "numeric"})
      .formatToParts(date).forEach(function (x) { p[x.type] = Number(x.value); });
    return Date.UTC(p.year, p.month - 1, p.day, p.hour, p.minute, p.second);
  }
  // The real moment when clocks in a zone show the given wall time.
  function moment(wanted, zone) {
    var guess = wanted - (wall(new Date(wanted), zone) - wanted);
    return new Date(wanted - (wall(new Date(guess), zone) - guess));
  }
  // The session running now, or else the next one (weekends skipped).
  function next(now, s) {
    var today = new Date(wall(now, s[1]));
    for (var i = 0; i < 5; i++) {
      var day = Date.UTC(today.getUTCFullYear(), today.getUTCMonth(), today.getUTCDate() + i);
      var weekday = new Date(day).getUTCDay();
      var start = moment(day + s[2] * 3600000, s[1]), end = moment(day + s[3] * 3600000, s[1]);
      if (weekday !== 0 && weekday !== 6 && end > now) return [start, end];
    }
  }
  function row(cells) {
    return "<tr><td>" + cells.join("</td><td>") + "</td></tr>";
  }
  function draw() {
    var now = new Date();
    var time = {weekday: "short", hour: "2-digit", minute: "2-digit"};
    document.getElementById("world").innerHTML = cities.map(function (c) {
      return row([c[0], format(now, c[1], Object.assign({second: "2-digit"}, time))]);
    }).join("");
    document.getElementById("yours").textContent = "Times shown for " + mine.replace("_", " ");
    document.getElementById("sessions").innerHTML = sessions.map(function (s) {
      var n = next(now, s);
      var status = n[0] <= now ? '<b style="color:#22c55e">OPEN</b>' : "closed";
      return row([s[0], format(n[0], mine, Object.assign({}, time)) + " - " +
                  format(n[1], mine, Object.assign({}, time)), status]);
    }).join("");
  }
  draw();
  setInterval(draw, 1000);
})();
</script>"""


def redis(*command):
    """Run one command on Upstash Redis through its REST API."""
    url = os.environ.get("KV_REST_API_URL") or os.environ["UPSTASH_REDIS_REST_URL"]
    token = os.environ.get("KV_REST_API_TOKEN") or os.environ["UPSTASH_REDIS_REST_TOKEN"]
    req = urllib.request.Request(
        url, data=json.dumps(command).encode(), headers={"Authorization": "Bearer " + token}
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.load(r)["result"]


def get_price(symbol):
    """XAUUSD from xaus.com, everything else from Yahoo Finance (unofficial)."""
    if symbol == "XAUUSD":
        url = "https://xaus.com/api/v1/spot"
    else:
        url = "https://query1.finance.yahoo.com/v8/finance/chart/" + urllib.parse.quote(symbol)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=10) as r:
        data = json.load(r)
    if symbol == "XAUUSD":
        return float(data["spot_usd_oz"])
    return float(data["chart"]["result"][0]["meta"]["regularMarketPrice"])


def notify(topic, message):
    req = urllib.request.Request(
        "https://ntfy.sh/" + topic,
        data=message.encode(),
        headers={"Title": "Stock alert", "Priority": "high", "Tags": "chart_with_upwards_trend"},
    )
    urllib.request.urlopen(req, timeout=10).close()


def check_one(user, raw, price, last_sent):
    """Notify once when the price enters the range; re-arm when it leaves."""
    a = json.loads(raw)
    if not a["low"] <= price <= a["high"]:
        if last_sent:
            redis("HDEL", "sent", user)
    elif last_sent != raw:
        notify(a["topic"], f"{a['symbol']} is {price:.2f}, inside your range {a['low']} - {a['high']}")
        redis("HSET", "sent", user, raw)


def pairs(flat):
    return dict(zip(flat[::2], flat[1::2]))


def safe_price(symbol):
    try:
        return get_price(symbol)
    except Exception:
        return None


def check_all():
    """Check every user's alert, fetching each symbol only once."""
    alerts = pairs(redis("HGETALL", "alerts"))
    sent = pairs(redis("HGETALL", "sent"))
    symbols = list({json.loads(raw)["symbol"] for raw in alerts.values()})
    with ThreadPoolExecutor(8) as pool:
        prices = dict(zip(symbols, pool.map(safe_price, symbols)))
    failed = 0
    for user, raw in alerts.items():
        price = prices[json.loads(raw)["symbol"]]
        try:
            if price is None:
                raise ValueError("no price")
            check_one(user, raw, price, sent.get(user))
        except Exception:  # one bad alert must not stop the others
            failed += 1
    return f"checked {len(alerts)}, failed {failed}"


def hash_password(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 600_000).hex()


def too_many(key, limit, seconds):
    count = redis("INCR", key)
    if count == 1:
        redis("EXPIRE", key, seconds)
    return count > limit

MENU = (("home", "Home"), ("alert", "My alert"), ("clock", "World clock"), ("quant", "Quant Analysis"), ("settings", "Settings"))


def sidebar(user, page):
    links = "".join(
        f'<a href="/?page={key}"{" class=on" if key == page else ""}>{label}</a>'
        for key, label in MENU)
    return (f'<button id="menu" type="button" aria-label="Open or close menu">&#9776;</button>'
            f'<nav id="side"><p>{html.escape(user)}</p>{links}'
            '<form method="post" action="/"><button class="plain" name="action" value="logout">'
            'Sign out</button></form></nav>' + SIDEBAR_SCRIPT)


SIDEBAR_SCRIPT = """<script>
(function () {
  var wide = window.matchMedia("(min-width:800px)").matches, saved = null;
  try { saved = localStorage.getItem("menu"); } catch (e) {}
  // On a phone the menu starts closed; on a computer it remembers your choice.
  if (wide && saved !== "closed") document.body.classList.add("open");
  document.getElementById("menu").onclick = function () {
    var open = document.body.classList.toggle("open");
    try { if (wide) localStorage.setItem("menu", open ? "open" : "closed"); } catch (e) {}
  };
})();
</script>"""

PAGE = """<!doctype html>
<html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Stock Price Alert - free phone notifications for your price range</title>
<meta name="description" content="Set a price range for a stock or gold and get a notification on your phone when the price enters it.">
{verification}
<style>
 body{{font:16px system-ui,sans-serif;background:#0f172a;color:#e2e8f0;display:grid;place-items:center;min-height:100vh;margin:0}}
 main{{width:min(360px,90vw);padding:24px 0}}
 form{{background:#1e293b;padding:22px;border-radius:14px;margin-top:14px}}
 label{{display:block;margin-bottom:12px;font-size:14px;color:#94a3b8}}
 input,button{{width:100%;box-sizing:border-box;padding:11px;margin-top:5px;border-radius:8px;border:1px solid #334155;font:inherit}}
 input{{background:#0f172a;color:#e2e8f0}}
 button{{background:#22c55e;color:#052e16;border:0;font-weight:700;cursor:pointer}}
 .plain{{background:#334155;color:#e2e8f0}}
 select{{width:100%;padding:11px;margin-top:5px;border-radius:8px;border:1px solid #334155;font:inherit;background:#0f172a;color:#e2e8f0}}
 section{{background:#1e293b;padding:6px 22px 18px;border-radius:14px;margin:14px 0}}
 table{{width:100%;border-collapse:collapse;font-size:13px}}
 td{{padding:6px 4px 6px 0;border-bottom:1px solid #334155}}
 small,p{{font-size:14px;color:#94a3b8}}
 .msg{{color:#facc15}}
 #side{{position:fixed;top:0;bottom:0;left:0;width:220px;box-sizing:border-box;padding:70px 14px 14px;background:#1e293b;transform:translateX(-100%);transition:transform .2s;z-index:1}}
 #side a,#side button{{display:block;width:100%;box-sizing:border-box;margin:0 0 6px;padding:11px;border-radius:8px;color:#e2e8f0;text-decoration:none;text-align:left}}
 #side a.on{{background:#334155}}
 #side form{{padding:0;margin:18px 0 0;background:none}}
 #menu{{position:fixed;top:14px;left:14px;width:44px;margin:0;z-index:2;background:#334155;color:#e2e8f0}}
 body.open #side{{transform:none}}
 @media (min-width:800px){{body.open{{padding-left:220px}}}}
 @media (max-width:799px){{main{{padding-top:70px}}}}
 a{{color:#22c55e}}
</style></head><body>{sidebar}<main>
<h1>Stock price alert</h1>
<p>Get a notification on your phone when a price enters your range.</p>
<p class="msg">{message}</p>
{content}
{clock}
<small>Prices can be delayed or wrong. Alerts are not guaranteed. Not financial advice.</small>
</main></body></html>"""

LOGIN = """<form method="post"><h2>Log in</h2>
<input type="hidden" name="action" value="login">
<label>Username<input name="username" autocomplete="username" required></label>
<label>Password<input name="password" type="password" autocomplete="current-password" required></label>
<button>Log in</button></form>
<form method="post"><h2>Create account</h2>
<input type="hidden" name="action" value="signup">
<label>Username (letters, numbers, _)<input name="username" minlength="3" maxlength="20" required></label>
<label>Password (8 or more characters)<input name="password" type="password" minlength="8" autocomplete="new-password" required></label>
<label>Country<select name="country" required>{countries}</select></label>
<button>Create account</button></form>"""

# HOME = """<section><h2>Welcome, {user}</h2>
# <svg viewBox="0 0 320 140" width="100%" role="img" aria-label="Price chart with an alert bell">
# <rect width="320" height="140" rx="10" fill="#0f172a"/>
# <rect y="42" width="320" height="34" fill="#22c55e" opacity="0.15"/>
# <polyline points="15,115 55,95 85,108 125,78 160,90 200,60 230,68 270,48" fill="none" stroke="#22c55e" stroke-width="4" stroke-linejoin="round" stroke-linecap="round"/>
# <circle cx="270" cy="48" r="6" fill="#facc15"/>
# <path d="M270 12c-8 0-11 7-11 13v6l-4 5h30l-4-5v-6c0-6-3-13-11-13z" fill="#facc15"/>
# <circle cx="270" cy="39" r="3" fill="#facc15"/>
# </svg>
# <p>{summary}</p>
# <p><a href="/?page=alert">Set or change your alert</a></p>
# <p><a href="/?page=clock">See world clock and trading sessions</a></p></section>"""

# HOME = """<style>
#  main{{width:100%;padding:0}}
#  main>h1,main>h1+p,main>p.msg:empty{{display:none}}
#  main>small{{display:block;position:relative;padding:12px 24px;text-align:center}}
#  .hero{{position:relative;min-height:100vh;display:flex;flex-direction:column;justify-content:center;align-items:center;text-align:center;padding:70px 20px;box-sizing:border-box;overflow:hidden;background:radial-gradient(circle at top,#1e3a5f,#060b16 70%)}}
#  .hero .bg{{position:absolute;inset:0;width:100%;height:100%;opacity:.35}}
#  .hero div{{position:relative;max-width:640px}}
#  .hero h2{{font-size:clamp(32px,6vw,58px);line-height:1.1;margin:0 0 14px}}
#  .hero p{{font-size:17px;color:#cbd5e1}}
#  .hero a{{display:inline-block;margin:8px 6px;padding:13px 24px;border-radius:8px;font-weight:700;text-decoration:none;background:#22c55e;color:#052e16}}
#  .hero a+a{{background:#334155;color:#e2e8f0}}
# </style>
# <div class="hero">
# <svg class="bg" viewBox="0 0 1240 800" preserveAspectRatio="xMidYMid slice" aria-hidden="true">
# <path d="M66 597V654M107 521V617M148 519V555M189 450V559M271 497V530M435 548V618M476 520V594M558 524V597M640 532V593M722 494V560M763 452V535M845 444V509M886 438V501M968 422V498M1050 353V467" stroke="#22c55e" stroke-width="2"/>
# <path d="M66 644V606M107 606V546M148 546V545M189 545V474M271 515V507M435 609V574M476 574V546M558 585V559M640 567V543M722 549V507M763 507V478M845 499V474M886 474V447M968 466V443M1050 448V375" stroke="#22c55e" stroke-width="18"/>
# <path d="M25 628V664M230 464V536M312 482V562M353 507V605M394 564V637M517 531V594M599 538V579M681 518V583M804 459V510M927 424V495M1009 421V474M1091 360V415M1132 352V436M1173 394V444M1214 394V448" stroke="#ef4444" stroke-width="2"/>
# <path d="M25 640V644M230 474V515M312 507V541M353 541V579M394 579V609M517 546V585M599 559V567M681 543V549M804 478V499M927 447V466M1009 443V448M1091 375V382M1132 382V404M1173 404V418M1214 418V425" stroke="#ef4444" stroke-width="18"/>
# </svg>
# <div><p>Welcome, {user}</p>
# <h2>Never miss your price level</h2>
# <p>{summary}</p>
# <a href="/?page=alert">Set alert</a><a href="/?page=quant">Quant Analysis</a></div>
# </div>"""

# HOME = """<style>main>h1,main>h1+p,main>p.msg,main>small{{display:none}}</style>"""

# HOME = """<style>
#  main>h1,main>h1+p,main>p.msg,main>small{{display:none}}
#  body::before{{content:"";position:fixed;inset:0;z-index:-1;background:#0a1b1e url(/home.jpg) right center/cover no-repeat}}
#  @media (max-aspect-ratio:4/3){{body::before{{background-size:120% auto}}}}
#  <button, text color:White;>Mission Quant</button>
# </style>"""

# HOME = """<style>
#  main>h1,main>h1+p,main>p.msg,main>small{{display:none}}
#  body::before{{content:"";position:fixed;inset:0;z-index:-1;background:#0a1b1e url(/fight.jpg) right center/cover no-repeat}}
#  @media (max-aspect-ratio:4/3){{body::before{{background-size:120% auto}}}}
#  .mission{{position:fixed;bottom:12vh;left:50%;transform:translateX(-50%);white-space:nowrap;padding:14px 32px;border-radius:8px;background:#22c55e;color:white;font-weight:700;text-decoration:none}}
# </style>

HOME = """<style>
 main>h1,main>h1+p,main>p.msg,main>small{{display:none}}
 main{{width:100%}}
 body::before{{content:"";position:fixed;inset:0;z-index:-1;background:#0a1b1e url(/fight.jpg) right center/cover no-repeat}}
 @media (max-aspect-ratio:4/3){{body::before{{background-position:right bottom;background-size:120% auto}}}}
 .boxes{{position:fixed;left:1200px;top:50%;transform:translateY(-50%);width:320px;max-height:85vh;overflow:auto;text-color:Black}}
  @media (max-width:799px){{.boxes{{left:65vw;width:86vw}}}}
 .box{{background:rgba(30,41,59,.85);border-radius:12px;padding:16px 20px;margin-bottom:14px}}
 .box h3{{margin:0 0 6px;color:white}}
 .box p{{margin:0;color:#cbd5e1}}
</style>
<div class="boxes">
<div class="box"><h2>Price alerts</h2></div>
<div class="box"><h2>Trade clock</h2></div>
<div class="box"><h2>Quant Analysis</h2></div>
</div>"""


ALERT = """<form method="post"><input type="hidden" name="action" value="save">
<label>Symbol (TCS.NS, AAPL, XAUUSD, BTC-USD)<input name="symbol" value="{symbol}" required></label>
<label>Lowest price<input name="low" type="number" step="any" min="0" value="{low}" required></label>
<label>Highest price<input name="high" type="number" step="any" min="0" value="{high}" required></label>
<label>Your ntfy topic<input name="topic" value="{topic}" required></label>
<small>Install the ntfy app and subscribe to this exact topic.</small>
<button>Set alert</button></form>
<form method="post"><button class="plain" name="action" value="remove">Remove alert</button></form>"""

SETTINGS = """<form method="post"><input type="hidden" name="action" value="country">
<label>Your country (for session times)<select name="country" required>{countries}</select></label>
<button class="plain">Save country</button></form>
<form method="post">
<button class="plain" name="action" value="delete" onclick="return confirm('Delete your account?')">Delete account</button>
</form>"""

def daily_candles(symbol):
    """Completed daily candles from Yahoo Finance as (date, open, high, low, close)."""
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/" + urllib.parse.quote(symbol)
           + "?range=6mo&interval=1d")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=10) as r:
        data = json.load(r)["chart"]["result"][0]
    meta, quote = data["meta"], data["indicators"]["quote"][0]
    today = meta["currentTradingPeriod"]["regular"]
    candles = []
    for t, o, h, l, c in zip(data["timestamp"], quote["open"], quote["high"],
                             quote["low"], quote["close"]):
        unfinished = t >= today["start"] and time.time() < today["end"]
        if unfinished or None in (o, h, l, c) or l <= 0:
            continue
        date = time.strftime("%d %b %Y", time.gmtime(t + meta["gmtoffset"]))
        candles.append((date, o, h, l, c))
    return candles


def gk_levels(o, h, l, c, k=1.20):
    """Garman-Klass daily volatility and the projected bottom and top."""
    variance = 0.5 * math.log(h / l) ** 2 - (2 * math.log(2) - 1) * math.log(c / o) ** 2
    sigma = math.sqrt(max(variance, 0))
    return sigma, c * math.exp(-k * sigma), c * math.exp(k * sigma)


def hit_rates(candles):
    """How often the next day actually stayed inside the projected levels."""
    closed_inside = whole_inside = 0
    for day, after in zip(candles, candles[1:]):
        _, bottom, top = gk_levels(*day[1:])
        closed_inside += bottom <= after[4] <= top
        whole_inside += bottom <= after[3] and after[2] <= top
    days = len(candles) - 1
    return days, 100 * closed_inside / days, 100 * whole_inside / days


QUANT = """<form method="get"><input type="hidden" name="page" value="quant">
<h2>Quant Analysis</h2>
<label>Symbol (BTC-USD, TCS.NS, AAPL, GC=F)<input name="symbol" value="{symbol}" required></label>
<button>Get levels</button></form>
{result}
<form method="get"><input type="hidden" name="page" value="quant">
<h2>Enter values yourself</h2><small>For XAUUSD or your broker's candle.</small>
<label>Open<input name="o" type="number" step="any" required></label>
<label>High<input name="h" type="number" step="any" required></label>
<label>Low<input name="l" type="number" step="any" required></label>
<label>Close<input name="c" type="number" step="any" required></label>
<button>Calculate</button></form>"""


def level_table(title, candle):
    o, h, l, c = candle
    sigma, bottom, top = gk_levels(o, h, l, c)
    rows = (("Projected top", top), ("Projected bottom", bottom),
            ("Open", o), ("High", h), ("Low", l), ("Close", c))
    cells = "".join(f"<tr><td>{name}</td><td><b>{value:.3f}</b></td></tr>" for name, value in rows)
    return (f"<section><h2>{html.escape(title)}</h2><table>{cells}"
            f"<tr><td>Daily GK volatility</td><td>{sigma * 100:.3f}%</td></tr></table>")

def hourly_closes(symbol):
    """Closing prices of finished 1-hour candles from Yahoo Finance."""
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/" + urllib.parse.quote(symbol)
           + "?range=1mo&interval=1h")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=10) as r:
        data = json.load(r)["chart"]["result"][0]
    closes = data["indicators"]["quote"][0]["close"]
    return [c for t, c in zip(data["timestamp"], closes)
            if c is not None and t + 3600 <= time.time()]


def z_box(label, closes, n):
    """One box with the Z-score and the 1 and 2 sigma levels of the last n closes."""
    title = f"<section><h2>{label} (N = {n})</h2>"
    if len(closes) < n:
        return title + "<p>Not enough price data.</p></section>"
    window = closes[-n:]
    current = window[-1]
    mean = sum(window) / n
    std_dev = math.sqrt(sum((x - mean) ** 2 for x in window) / (n - 1))
    if std_dev == 0:
        return title + "<p>The price did not move, so there is no Z-score.</p></section>"
    rows = (("Last close", f"{current:.2f}"),
            ("Current Z", f"{(current - mean) / std_dev:+.2f} σ"),
            ("+2σ (High)", f"{mean + 2 * std_dev:.2f}"),
            ("+1σ", f"{mean + std_dev:.2f}"),
            ("Mean", f"{mean:.2f}"),
            ("-1σ", f"{mean - std_dev:.2f}"),
            ("-2σ (Low)", f"{mean - 2 * std_dev:.2f}"))
    cells = "".join(f"<tr><td>{name}</td><td><b>{value}</b></td></tr>" for name, value in rows)
    return title + f"<table>{cells}</table></section>"


def zscore_boxes(symbol, candles):
    daily = [candle[4] for candle in candles]
    try:
        hourly = hourly_closes(symbol)
    except Exception:
        hourly = []
    week = 7 if symbol.endswith("-USD") else 5  # crypto trades every day
    return (z_box("1-Day Intraday Z-Score", hourly, 24)
            + z_box("1-Week Z-Score", daily, week)
            + z_box("1-Month Z-Score", daily, 20))

def vpin_bias(opens, closes, volumes, window=10, lookback=20):
    """VPIN (0 to 1) and signed bias (-1 to +1) for the latest bar."""
    diffs = [c - o for o, c in zip(opens, closes)]
    alpha = 2.0 / (window + 1.0)
    imbalance = net = total = None
    for i, diff in enumerate(diffs):
        end = max(i + 1, lookback)  # the first bars reuse the first full window
        part = diffs[end - lookback:end]
        mean = sum(part) / lookback
        sigma = math.sqrt(sum((x - mean) ** 2 for x in part) / (lookback - 1)) or 1e-8
        buy = 0.5 * (1 + math.erf(diff / sigma / math.sqrt(2)))  # normal CDF
        flow = volumes[i] * (2 * buy - 1)  # buy volume minus sell volume
        if total is None:
            imbalance, net, total = abs(flow), flow, volumes[i]
        else:
            imbalance += alpha * (abs(flow) - imbalance)
            net += alpha * (flow - net)
            total += alpha * (volumes[i] - total)
    vpin = min(max(imbalance / (total or 1e-8), 0), 1)
    bias = min(max(net / (total or 1e-8), -1), 1)
    return vpin, bias


def vpin_box(symbol):
    title = "<section><h2>VPIN Intraday Bias (1-minute)</h2>"
    try:
        url = ("https://query1.finance.yahoo.com/v8/finance/chart/" + urllib.parse.quote(symbol)
               + "?range=5d&interval=1m")
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.load(r)["chart"]["result"][0]
        quote = data["indicators"]["quote"][0]
        # Keep finished minutes that have a price and some volume.
        bars = [(t, o, c, v) for t, o, c, v in zip(data["timestamp"], quote["open"],
                                                   quote["close"], quote["volume"])
                if None not in (o, c, v) and v > 0 and t + 60 <= time.time()]
        if len(bars) < 20:
            return title + "<p>Not enough volume data for this symbol.</p></section>"
        stamps, opens, closes, volumes = zip(*bars)
        vpin, bias = vpin_bias(opens, closes, volumes)
        offset = data["meta"]["gmtoffset"]
        updated = time.strftime("%d %b %H:%M", time.gmtime(stamps[-1] + offset))
    except Exception:
        return title + "<p>Could not get intraday data.</p></section>"
    if bias >= 0.35:
        regime = "BULLISH_TREND (Long Only)"
    elif bias <= -0.35:
        regime = "BEARISH_TREND (Short Only)"
    else:
        regime = "BALANCED_CHOP (Mean Reversion)"
    rows = (("Last close", f"{closes[-1]:.2f}"), ("Last volume", f"{volumes[-1]:,.0f}"),
            ("VPIN", f"{vpin:.3f}"), ("Bias score", f"{bias:+.3f}"), ("Regime", regime),
            ("Data up to (exchange time)", updated))
    cells = "".join(f"<tr><td>{name}</td><td><b>{value}</b></td></tr>" for name, value in rows)
    return title + f"<table>{cells}</table><small>Experimental estimate, not a trade signal.</small></section>"

def quant_page(path, default_symbol):
    query = urllib.parse.parse_qs(urllib.parse.urlparse(path).query)
    symbol = query.get("symbol", [default_symbol])[0].strip().upper()
    try:
        if "o" in query:
            o, h, l, c = (float(query[name][0]) for name in "ohlc")
            if not (0 < l <= min(o, c) and max(o, c) <= h):
                raise ValueError("check the values: High must be highest and Low lowest")
            result = level_table("Levels from your values", (o, h, l, c)) + "</section>"
        elif symbol == "XAUUSD":
            result = "<section><p>XAUUSD is not fetched automatically. Enter its values below.</p></section>"
        elif not re.fullmatch(r"[A-Z0-9.^=&-]{1,20}", symbol):
            raise ValueError("that symbol is not valid")
        else:
            candles = daily_candles(symbol)
            date, *last = candles[-1]
            days, closed, whole = hit_rates(candles)
            result = (level_table(f"{symbol}: from the {date} candle", last)
                      + f"<p>Levels are for the next session. In the past {days} days, the next close "
                        f"stayed inside them {closed:.0f}% of the time, and the whole day's range "
                        f"{whole:.0f}% of the time.</p></section>")
            result += zscore_boxes(symbol, candles)
            result += vpin_box(symbol)
    except ValueError as e:
        result = f"<section><p>{html.escape(str(e))}</p></section>"
    except Exception:
        result = "<section><p>Could not get data for that symbol.</p></section>"
    return QUANT.format(symbol=html.escape(symbol), result=result)
  
class handler(BaseHTTPRequestHandler):
    def reply(self, code, body="", headers=None):
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body.encode())

    def token(self):
        found = re.search(r"(?:^|;\s*)session=([A-Za-z0-9_-]+)", self.headers.get("Cookie", ""))
        return found.group(1) if found else None

    def user(self):
        token = self.token()
        return redis("GET", "session:" + token) if token else None

    def page_name(self):
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        page = query.get("page", ["home"])[0]
        return page if page in dict(MENU) else "home"

    def show(self, user, message="", page=None):
        page = page or self.page_name()
        content, clock, side = LOGIN.replace("{countries}", country_options()), "", ""
        if user:
            side = sidebar(user, page)
            a = json.loads(redis("HGET", "alerts", user) or "{}")
            if page == "clock":
                country = redis("HGET", "country", user) or ""
                content, clock = "", CLOCK.replace("{zone}", COUNTRIES.get(country, ""))
            elif page == "quant":
                content = quant_page(self.path, a.get("symbol", "BTC-USD"))
            elif page == "settings":
                country = redis("HGET", "country", user) or ""
                content = SETTINGS.replace("{countries}", country_options(country))
            elif page == "alert":
                values = {k: html.escape(str(a.get(k, ""))) for k in ("symbol", "low", "high", "topic")}
                values["topic"] = values["topic"] or f"alert-{secrets.token_hex(6)}"
                content = ALERT.format(**values)
                if a and not message:
                    price = safe_price(a["symbol"])
                    message = (f"{a['symbol']} now: {price:.2f}" if price is not None
                               else f"Could not get a price for {a['symbol']}. Check the symbol.")
            else:
                summary = (f"Your alert: {a['symbol']} from {a['low']} to {a['high']}" if a
                           else "You have not set an alert yet.")
                content = HOME.format(user=html.escape(user), summary=html.escape(summary))
        code = os.environ.get("GOOGLE_VERIFICATION", "")
        meta = f'<meta name="google-site-verification" content="{html.escape(code)}">' if code else ""
        self.reply(200, PAGE.format(verification=meta, message=html.escape(message),
                                    sidebar=side, content=content, clock=clock))

    def scheduler_allowed(self):
        password = os.environ.get("APP_PASSWORD", "")
        try:
            sent = base64.b64decode(self.headers.get("Authorization", "")[6:]).decode()
        except ValueError:
            sent = ""
        return bool(password) and hmac.compare_digest(
            sent.partition(":")[2].encode(), password.encode())

    def do_GET(self):
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        try:
            if "check" in query:  # called every minute by the scheduler
                if not self.scheduler_allowed():
                    return self.reply(401, "Password required",
                                      {"WWW-Authenticate": 'Basic realm="Scheduler"'})
                return self.reply(200, check_all())
            self.show(self.user())
        except Exception as e:
            print("GET failed:", repr(e))
            self.reply(500, "Something went wrong. Please try again.")

    def do_POST(self):
        try:
            origin = self.headers.get("Origin")
            if origin and urllib.parse.urlparse(origin).netloc != self.headers.get("Host"):
                return self.reply(403, "Forbidden")
            length = int(self.headers.get("Content-Length", 0))
            if length > 2000:
                return self.reply(413, "Too large")
            raw = self.rfile.read(length).decode()
            f = {k: v[0].strip() for k, v in urllib.parse.parse_qs(raw).items()}
            action = f.get("action")
            if action in ("login", "signup"):
                return self.sign_in(action, f.get("username", "").lower(), f.get("password", ""),
                                    f.get("country", ""))
            user = self.user()
            if not user:
                return self.show(None, "Please log in first.")
            if action == "country" and f.get("country") in COUNTRIES:
                redis("HSET", "country", user, f["country"])
                return self.reply(303, headers={"Location": "/?page=settings"})
            if action == "save":
                return self.save_alert(user, f)
            if action in ("remove", "delete"):
                redis("HDEL", "alerts", user)
                redis("HDEL", "sent", user)
            if action == "delete":
                redis("DEL", "user:" + user)
                redis("HDEL", "country", user)
                redis("SREM", "users", user)
            if action in ("logout", "delete"):
                redis("DEL", "session:" + self.token())
            self.reply(303, headers={"Location": "/?page=alert" if action == "remove" else "/"})
        except Exception as e:
            print("POST failed:", repr(e))
            self.reply(500, "Something went wrong. Please try again.")

    def sign_in(self, action, user, password, country):
        ip = self.headers.get("x-forwarded-for", "local").split(",")[0].strip()
        if too_many(f"rate:{action}:{ip}", 10 if action == "login" else 5, 900):
            return self.show(None, "Too many attempts. Try again in 15 minutes.")
        if not re.fullmatch(r"[a-z0-9_]{3,20}", user) or not 8 <= len(password) <= 100:
            return self.show(None, "Use a 3-20 character username and a password of 8 or more.")
        saved = redis("GET", "user:" + user)
        if action == "signup":
            if country not in COUNTRIES:
                return self.show(None, "Please choose your country.")
            if redis("SCARD", "users") >= MAX_USERS:
                return self.show(None, "Sign-ups are closed because the site is full.")
            salt = secrets.token_hex(16)
            if saved or not redis("SET", "user:" + user, salt + ":" + hash_password(password, salt), "NX"):
                return self.show(None, "That username is taken.")
            redis("SADD", "users", user)
            redis("HSET", "country", user, country)
            # Clear anything left behind by an earlier account with this name.
            redis("HDEL", "alerts", user)
        else:
            salt, _, digest = (saved or "00:").partition(":")
            if not hmac.compare_digest(hash_password(password, salt), digest):
                return self.show(None, "Wrong username or password.")
        token = secrets.token_urlsafe(32)
        redis("SET", "session:" + token, user, "EX", SESSION_SECONDS)
        cookie = f"session={token}; Path=/; Max-Age={SESSION_SECONDS}; HttpOnly; Secure; SameSite=Lax"
        self.reply(303, headers={"Location": "/", "Set-Cookie": cookie})

    def save_alert(self, user, f):
        try:
            a = {"symbol": f["symbol"].upper(), "low": float(f["low"]),
                 "high": float(f["high"]), "topic": f["topic"]}
            if not re.fullmatch(r"[A-Z0-9.^=&-]{1,20}", a["symbol"]):
                raise ValueError("that symbol is not valid")
            if not 0 <= a["low"] <= a["high"] < 1e12:
                raise ValueError("check the lowest and highest price")
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", a["topic"]):
                raise ValueError("topic can use only letters, numbers, - and _")
        except (KeyError, ValueError) as e:
            return self.show(user, f"Not saved: {e}", "alert")
        price = safe_price(a["symbol"])
        if price is None:
            return self.show(user, "Not saved: could not get a price for that symbol.", "alert")
        raw = json.dumps(a)
        redis("HSET", "alerts", user, raw)
        redis("HDEL", "sent", user)
        try:
            check_one(user, raw, price, None)
        except Exception:
            return self.show(user, "Saved, but the notification failed. It will be retried.", "alert")
        inside = a["low"] <= price <= a["high"]
        self.show(user, f"Saved. {a['symbol']} is {price:.2f}, " +
                  ("in your range. Notification sent." if inside else "outside your range."), "alert")
