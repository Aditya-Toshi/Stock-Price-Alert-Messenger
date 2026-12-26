"""Stock price range alert for Vercel, with phone notifications through ntfy."""
import base64
import hmac
import html
import json
import os
import re
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler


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
    """Latest price from Yahoo Finance (free, unofficial, may be delayed)."""
    if symbol == "XAUUSD":  # spot gold in USD per troy ounce, from xaus.com
        req = urllib.request.Request("https://xaus.com/api/v1/spot", headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=15) as r:
            return float(json.load(r)["spot_usd_oz"])
    url = "https://query1.finance.yahoo.com/v8/finance/chart/" + urllib.parse.quote(symbol)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=15) as r:
        meta = json.load(r)["chart"]["result"][0]["meta"]
    return float(meta["regularMarketPrice"])


def notify(topic, message):
    req = urllib.request.Request(
        "https://ntfy.sh/" + topic,
        data=message.encode(),
        headers={"Title": "Stock alert", "Priority": "high", "Tags": "chart_with_upwards_trend"},
    )
    urllib.request.urlopen(req, timeout=15).close()


def check():
    """Notify once when the price enters the range; re-arm when it leaves."""
    raw = redis("GET", "alert")
    if not raw:
        return "No alert set yet."
    a = json.loads(raw)
    price = get_price(a["symbol"])
    inside = a["low"] <= price <= a["high"]
    if not inside:
        redis("DEL", "sent")
    elif redis("GET", "sent") != raw:  # not yet notified for this alert
        notify(a["topic"], f"{a['symbol']} is {price:.2f}, inside your range {a['low']} - {a['high']}")
        redis("SET", "sent", raw)
    now = time.strftime("%H:%M UTC", time.gmtime())
    return f"{a['symbol']}: {price:.2f} ({'IN range' if inside else 'outside range'}), checked {now}"


PAGE = """<!doctype html>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Stock Alert</title>
<style>
 body{{font:16px system-ui,sans-serif;background:#0f172a;color:#e2e8f0;display:grid;place-items:center;min-height:100vh;margin:0}}
 form{{background:#1e293b;padding:28px;border-radius:14px;width:min(340px,86vw)}}
 label{{display:block;margin-top:14px;font-size:14px;color:#94a3b8}}
 input,button{{width:100%;box-sizing:border-box;padding:11px;margin-top:5px;border-radius:8px;border:1px solid #334155;font:inherit}}
 input{{background:#0f172a;color:inherit}}
 button{{margin-top:22px;background:#22c55e;color:#052e16;border:0;font-weight:700;cursor:pointer}}
 p{{font-size:14px;margin:16px 0 0}}
</style>
<form method="post">
 <h2 style="margin:0">Stock price alert</h2>
 <label>Stock symbol (e.g. RELIANCE.NS, TCS.NS, AAPL)<input name="symbol" value="{symbol}" required></label>
 <label>Lowest price<input name="low" type="number" step="any" min="0" value="{low}" required></label>
 <label>Highest price<input name="high" type="number" step="any" min="0" value="{high}" required></label>
 <label>ntfy topic (same as in the phone app)<input name="topic" value="{topic}" required></label>
 <button>Set alert</button>
 <p>{status}</p>
</form>"""


class handler(BaseHTTPRequestHandler):
    def allowed(self):
        """Ask for a password (any username). Locked if APP_PASSWORD is not set."""
        password = os.environ.get("APP_PASSWORD", "")
        try:
            sent = base64.b64decode(self.headers.get("Authorization", "")[6:]).decode()
        except ValueError:
            sent = ""
        if password and hmac.compare_digest(sent.partition(":")[2].encode(), password.encode()):
            return True
        self.reply(401, "Password required", {"WWW-Authenticate": 'Basic realm="Stock Alert"'})
        return False

    def reply(self, code, body, headers=None):
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body.encode())

    def show(self, message=None):
        try:
            a = json.loads(redis("GET", "alert") or "{}")
            message = message or check()
        except Exception as e:
            a, message = locals().get("a", {}), message or f"Could not check: {e}"
        values = {k: html.escape(str(a.get(k, ""))) for k in ("symbol", "low", "high", "topic")}
        self.reply(200, PAGE.format(status=html.escape(message), **values))

    def do_GET(self):
        if not self.allowed():
            return
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        if "check" not in query:
            return self.show()
        try:  # called every minute by the scheduler
            check()
            self.reply(200, "ok")
        except Exception as e:
            self.reply(500, html.escape(f"Could not check: {e}"))

    def do_POST(self):
        if not self.allowed():
            return
        # Refuse forms sent from other websites.
        origin = self.headers.get("Origin")
        if origin and urllib.parse.urlparse(origin).netloc != self.headers.get("Host"):
            return self.reply(403, "Forbidden")
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
        f = {k: v[0].strip() for k, v in urllib.parse.parse_qs(raw).items()}
        try:
            a = {"symbol": f["symbol"].upper(), "low": float(f["low"]),
                 "high": float(f["high"]), "topic": f["topic"]}
            if a["low"] > a["high"]:
                raise ValueError("lowest price is above highest price")
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", a["topic"]):
                raise ValueError("topic can use only letters, numbers, - and _")
            redis("SET", "alert", json.dumps(a))
            redis("DEL", "sent")
        except Exception as e:
            return self.show(f"Not saved: {e}")
        self.reply(303, "", {"Location": "/"})
