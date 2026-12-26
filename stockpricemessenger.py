# """Stock price range alert -> phone notification through ntfy.
# Run:  python app.py   then open http://localhost:8000
# No packages to install (Python 3.8+).
# """
# import html
# import json
# import re
# import threading
# import time
# import urllib.parse
# import urllib.request
# from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
# from pathlib import Path

# PORT = 8000
# CHECK_EVERY = 60  # seconds
# FILE = Path(__file__).with_name("alert.json")

# lock = threading.RLock()
# status = "No alert set yet."


# def load():
#     try:
#         return json.loads(FILE.read_text())
#     except(OSError,ValueError):
#         return {}


# def save(alert):
#     FILE.write_text(json.dumps(alert))


# def get_price(symbol):
#     """Latest price from Yahoo Finance (free, unofficial, may be delayed)."""
#     url = "https://query1.finance.yahoo.com/v8/finance/chart/" + urllib.parse.quote(symbol)
#     req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
#     with urllib.request.urlopen(req, timeout=15) as r:
#         meta = json.load(r)["chart"]["result"][0]["meta"]
#     return float(meta["regularMarketPrice"])

# def get_price(symbol):
#     """Latest price from Yahoo Finance (free, unofficial, may be delayed)."""
#     if symbol == "XAUUSD":  # spot gold in USD per troy ounce, from xaus.com
#         req = urllib.request.Request("https://xaus.com/api/v1/spot", headers={"User-Agent": "Mozilla/5.0"})
#         with urllib.request.urlopen(req, timeout=15) as r:
#             return float(json.load(r)["spot_usd_oz"])
#     url = "https://query1.finance.yahoo.com/v8/finance/chart/" + urllib.parse.quote(symbol)
#     req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
#     with urllib.request.urlopen(req, timeout=15) as r:
#         meta = json.load(r)["chart"]["result"][0]["meta"]
#     return float(meta["regularMarketPrice"])

# def notify(topic, message):
#     req = urllib.request.Request(
#         "https://ntfy.sh/" + topic,
#         data=message.encode(),
#         headers={"Title": "Stock alert", "Priority": "high", "Tags": "chart_with_upwards_trend"},
#     )
#     urllib.request.urlopen(req, timeout=15).close()


# def check():
#     """Notify once when the price enters the range; re-arm when it leaves."""
#     global status
#     with lock:
#         a = load()
#         if not a:
#             return
#         try:
#             price = get_price(a["symbol"])
#             inside = a["low"] <= price <= a["high"]
#             if inside and not a.get("sent"):
#                 notify(a["topic"], f"{a['symbol']} is {price:.2f}, inside your range {a['low']} - {a['high']}")
#             a["sent"] = inside
#             save(a)
#             where = "IN range" if inside else "outside range"
#             status = f"{a['symbol']}: {price:.2f} ({where}), checked {time.strftime('%H:%M:%S')}"
#         except Exception as e:  # keep running after network or symbol errors
#             status = f"Could not check {a['symbol']}: {e}"


# def checker():
#     while True:
#         check()
#         time.sleep(CHECK_EVERY)


# PAGE = """<!doctype html>
# <meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
# <title>Stock Alert</title>
# <style>
#  body{{font:16px system-ui,sans-serif;background:#0f172a;color:#e2e8f0;display:grid;place-items:center;min-height:100vh;margin:0}}
#  form{{background:#1e293b;padding:28px;border-radius:14px;width:min(340px,86vw)}}
#  label{{display:block;margin-top:14px;font-size:14px;color:#94a3b8}}
#  input,button{{width:100%;box-sizing:border-box;padding:11px;margin-top:5px;border-radius:8px;border:1px solid #334155;font:inherit}}
#  input{{background:#0f172a;color:inherit}}
#  button{{margin-top:22px;background:#22c55e;color:#052e16;border:0;font-weight:700;cursor:pointer}}
#  p{{font-size:14px;margin:16px 0 0}}
# </style>
# <form method="post">
#  <h2 style="margin:0">Stock price alert</h2>
#  <label>Stock symbol (e.g. RELIANCE.NS, TCS.NS, AAPL)<input name="symbol" value="{symbol}" required></label>
#  <label>Lowest price<input name="low" type="number" step="any" min="0" value="{low}" required></label>
#  <label>Highest price<input name="high" type="number" step="any" min="0" value="{high}" required></label>
#  <label>ntfy topic (same as in the phone app)<input name="topic" value="{topic}" required></label>
#  <button>Set alert</button>
#  <p>{status}</p>
# </form>"""


# class Handler(BaseHTTPRequestHandler):
#     def do_GET(self):
#         a = load()
#         values = {k: html.escape(str(a.get(k, ""))) for k in ("symbol", "low", "high", "topic")}
#         body = PAGE.format(status=html.escape(status), **values).encode()
#         self.send_response(200)
#         self.send_header("Content-Type", "text/html; charset=utf-8")
#         self.end_headers()
#         self.wfile.write(body)

#     def do_POST(self):
#         global status
#         # Refuse forms sent from other websites.
#         origin = self.headers.get("Origin")
#         if origin and urllib.parse.urlparse(origin).netloc != self.headers.get("Host"):
#             return self.send_error(403)
#         raw = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
#         f = {k: v[0].strip() for k, v in urllib.parse.parse_qs(raw).items()}
#         try:
#             a = {"symbol": f["symbol"].upper(), "low": float(f["low"]),
#                  "high": float(f["high"]), "topic": f["topic"]}
#             if a["low"] > a["high"]:
#                 raise ValueError("lowest price is above highest price")
#             if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", a["topic"]):
#                 raise ValueError("topic can use only letters, numbers, - and _")
#             with lock:
#                 save(a)
#                 check()
#         except (KeyError, ValueError) as e:
#             status = f"Not saved: {e}"
#         self.send_response(303)
#         self.send_header("Location", "/")
#         self.end_headers()


# if __name__ == "__main__":
#     threading.Thread(target=checker, daemon=True).start()
#     print(f"Open http://localhost:{PORT}")
#     ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
