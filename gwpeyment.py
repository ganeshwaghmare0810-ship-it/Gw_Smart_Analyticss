# -*- coding: utf-8 -*-
"""
GW Smart Analytics - COMPLETE PAYMENT SYSTEM (single file)

Kasa chalvaycha:
    python gwpeyment.py
    mag browser madhe ughda:  http://localhost:8080

Fakt Python 3.8+ pahije, kahi install karaychi garaj nahi. Sagla kahi ya ek file madhe aahe:
  1. New user registration (unique user ID + email + phone + password)
  2. Subscription (PRICE_RUPEES / SUBSCRIPTION_DAYS divas)
  3. Cashfree payment (server-side verification + signed webhook)
  4. Database verification (unique order ID + payment ID + status + subscription)
  5. Dashboard unlock (fakt active subscription asel tevha)
  6. Automatic PDF receipt

SECRETS kadhich code madhe lihu naka. Fakt environment variables (kinva local .env file):
    CASHFREE_APP_ID, CASHFREE_SECRET_KEY, CASHFREE_ENV (SANDBOX/PRODUCTION),
    CASHFREE_WEBHOOK_SECRET (optional), PUBLIC_BASE_URL, DASHBOARD_URL (optional)

Cashfree credentials naslyas payment band rahil. Fake/demo payment ne subscription unlock hot nahi.
"""
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, urlparse


# =====================================================================
# SETTINGS (secrets fakt environment variables madhun yetat)
# =====================================================================
def _load_dotenv(path=None):
    """Local sathi .env file vachto. Render/server var dashboard madhlya env vars vaparle jatat."""
    path = path or os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_dotenv()

CASHFREE_APP_ID = os.environ.get("CASHFREE_APP_ID", "").strip()
CASHFREE_SECRET_KEY = os.environ.get("CASHFREE_SECRET_KEY", "").strip()
CASHFREE_ENV = os.environ.get("CASHFREE_ENV", "SANDBOX").strip().upper()
CASHFREE_API_VERSION = "2025-01-01"
CASHFREE_WEBHOOK_SECRET = os.environ.get("CASHFREE_WEBHOOK_SECRET", "").strip()
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/")
DASHBOARD_URL = os.environ.get("DASHBOARD_URL", "").strip()

PRICE_RUPEES = 99           # subscription price
SUBSCRIPTION_DAYS = 30      # subscription validity
HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8080"))
DB_FILE = os.environ.get(
    "GW_PAYMENT_DB",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "gw_payments.db"),
)
TOKEN_HOURS = 24 * 7        # login kiti divas tikto
# =====================================================================

DEMO_MODE = not (CASHFREE_APP_ID and CASHFREE_SECRET_KEY) or CASHFREE_APP_ID.startswith("TEST_GW_")
CASHFREE_BASE_URL = (
    "https://api.cashfree.com/pg" if CASHFREE_ENV == "PRODUCTION" else "https://sandbox.cashfree.com/pg"
)
CASHFREE_CHECKOUT_MODE = "production" if CASHFREE_ENV == "PRODUCTION" else "sandbox"
PRICE_PAISE = PRICE_RUPEES * 100
IST = timezone(timedelta(hours=5, minutes=30))
MAX_BODY = 64 * 1024
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
PHONE_RE = re.compile(r"^[6-9]\d{9}$")


# ---------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------
def db():
    con = sqlite3.connect(DB_FILE, timeout=15, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    return con


def init_db():
    con = db()
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS users (
            id            TEXT PRIMARY KEY,
            email         TEXT NOT NULL UNIQUE,
            phone         TEXT NOT NULL DEFAULT '',
            password_hash TEXT NOT NULL,
            created_at    INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS payments (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id     TEXT NOT NULL REFERENCES users(id),
            order_id    TEXT NOT NULL UNIQUE,
            payment_id  TEXT UNIQUE,
            amount      INTEGER NOT NULL,
            currency    TEXT NOT NULL DEFAULT 'INR',
            status      TEXT NOT NULL,
            created_at  INTEGER NOT NULL,
            paid_at     INTEGER
        );
        CREATE TABLE IF NOT EXISTS subscriptions (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id     TEXT NOT NULL REFERENCES users(id),
            payment_id  TEXT NOT NULL UNIQUE,
            starts_at   INTEGER NOT NULL,
            expires_at  INTEGER NOT NULL
        );
        """
    )
    # Phone collection aadhi navhta, junya database sathi column add kara.
    user_columns = {r[1] for r in con.execute("PRAGMA table_info(users)").fetchall()}
    if "phone" not in user_columns:
        con.execute("ALTER TABLE users ADD COLUMN phone TEXT NOT NULL DEFAULT ''")
    row = con.execute("SELECT value FROM settings WHERE key='token_secret'").fetchone()
    if not row:
        con.execute("INSERT INTO settings (key, value) VALUES ('token_secret', ?)", (secrets.token_hex(32),))
        row = con.execute("SELECT value FROM settings WHERE key='token_secret'").fetchone()
    con.close()
    return row["value"].encode()


TOKEN_SECRET = None


# ---------------------------------------------------------------------
# Passwords + login tokens
# ---------------------------------------------------------------------
def hash_password(password, salt=None):
    salt = salt or secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 200_000)
    return base64.b64encode(salt).decode() + "$" + base64.b64encode(dk).decode()


def verify_password(password, stored):
    try:
        salt_b64, _ = stored.split("$", 1)
        salt = base64.b64decode(salt_b64)
    except Exception:
        return False
    return hmac.compare_digest(hash_password(password, salt), stored)


def make_token(user_id):
    payload = {"u": user_id, "e": int(time.time()) + TOKEN_HOURS * 3600}
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    sig = hmac.new(TOKEN_SECRET, body.encode(), hashlib.sha256).hexdigest()
    return body + "." + sig


def read_token(token):
    try:
        body, sig = token.split(".", 1)
        good = hmac.new(TOKEN_SECRET, body.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, good):
            return None
        payload = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        if payload["e"] < time.time():
            return None
        return payload["u"]
    except Exception:
        return None


# ---------------------------------------------------------------------
# Tiny in-memory rate limiter (login / register brute-force pasun)
# ---------------------------------------------------------------------
_rl_lock = threading.Lock()
_rl_hits = {}


def rate_limited(key, limit=10, window=300):
    now = time.time()
    with _rl_lock:
        hits = [t for t in _rl_hits.get(key, []) if now - t < window]
        if len(hits) >= limit:
            _rl_hits[key] = hits
            return True
        hits.append(now)
        _rl_hits[key] = hits
        return False


# ---------------------------------------------------------------------
# Cashfree API
# ---------------------------------------------------------------------
def cashfree_request(method, path, body=None):
    url = CASHFREE_BASE_URL + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("x-client-id", CASHFREE_APP_ID)
    req.add_header("x-client-secret", CASHFREE_SECRET_KEY)
    req.add_header("x-api-version", CASHFREE_API_VERSION)
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            return resp.status, json.loads(resp.read().decode() or "null")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode() or "null")
        except Exception:
            return e.code, None
    except Exception as e:  # network / timeout
        print("Cashfree request failed:", e, file=sys.stderr)
        return 0, None


# ---------------------------------------------------------------------
# Subscription logic
# ---------------------------------------------------------------------
def subscription_expiry(user_id):
    """Active subscription cha expiry (epoch) kiva None."""
    con = db()
    try:
        row = con.execute(
            "SELECT MAX(expires_at) AS m FROM subscriptions WHERE user_id=? AND expires_at>?",
            (user_id, int(time.time())),
        ).fetchone()
        return row["m"]
    finally:
        con.close()


def activate(order_id, cf_payment_id, paid_paise):
    """Payment PAID mark karto ani subscription deto. Don-veli call kela tari fakt ekdach activate hoto."""
    con = db()
    try:
        con.execute("BEGIN IMMEDIATE")
        p = con.execute("SELECT * FROM payments WHERE order_id=?", (order_id,)).fetchone()
        if not p:
            con.execute("ROLLBACK")
            return False
        if p["status"] == "PAID":
            con.execute("COMMIT")
            return True
        if paid_paise != p["amount"]:
            con.execute("ROLLBACK")
            print("Amount mismatch for", order_id, paid_paise, p["amount"], file=sys.stderr)
            return False
        now = int(time.time())
        con.execute(
            "UPDATE payments SET status='PAID', payment_id=?, paid_at=? WHERE order_id=?",
            (str(cf_payment_id), now, order_id),
        )
        last = con.execute(
            "SELECT MAX(expires_at) AS m FROM subscriptions WHERE user_id=?", (p["user_id"],)
        ).fetchone()["m"] or 0
        start = max(now, last)  # active subscription asel tar tya nantar join hote
        con.execute(
            "INSERT INTO subscriptions (user_id, payment_id, starts_at, expires_at) VALUES (?,?,?,?)",
            (p["user_id"], str(cf_payment_id), start, start + SUBSCRIPTION_DAYS * 86400),
        )
        con.execute("COMMIT")
        return True
    except sqlite3.IntegrityError as e:
        con.execute("ROLLBACK")
        print("activate integrity error:", e, file=sys.stderr)
        return False
    except Exception:
        try:
            con.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        con.close()


def verify_order(order_id, user_id=None):
    """Cashfree server la vicharun order paid aahe ka te check karto. Browser var vishwas nahi."""
    con = db()
    try:
        p = con.execute("SELECT * FROM payments WHERE order_id=?", (order_id,)).fetchone()
    finally:
        con.close()
    if not p or (user_id and p["user_id"] != user_id):
        return {"status": "NOT_FOUND"}
    if p["status"] == "PAID":
        return {"status": "PAID"}
    if DEMO_MODE:
        return {"status": p["status"]}

    code, data = cashfree_request("GET", "/orders/%s/payments" % quote(order_id, safe=""))
    if code != 200 or not isinstance(data, list):
        return {"status": "PENDING"}
    for x in data:
        if x.get("payment_status") == "SUCCESS" and x.get("payment_currency", "INR") == "INR":
            try:
                paid = int(round(float(x.get("payment_amount", 0)) * 100))
            except (TypeError, ValueError):
                continue
            if activate(order_id, x.get("cf_payment_id"), paid):
                return {"status": "PAID"}
            return {"status": "FAILED"}
    statuses = {x.get("payment_status") for x in data}
    if "PENDING" in statuses:
        return {"status": "PENDING"}
    if data:
        return {"status": "FAILED"}
    return {"status": "CREATED"}


# ---------------------------------------------------------------------
# PDF receipt (library nahi, hand-made minimal PDF)
# ---------------------------------------------------------------------
def _pdf_esc(s):
    return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def build_pdf(items):
    """items: ("text", x, y, size, bold, text) kiva ("raw", "pdf operators")."""
    ops = []
    for it in items:
        if it[0] == "raw":
            ops.append(it[1])
        else:
            _, x, y, size, bold, text = it
            ops.append("BT /%s %d Tf %d %d Td (%s) Tj ET" % ("F2" if bold else "F1", size, x, y, _pdf_esc(text)))
    stream = "\n".join(ops).encode("latin-1", "replace")
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R /F2 6 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += ("%d 0 obj\n" % i).encode() + o + b"\nendobj\n"
    xref = len(out)
    out += ("xref\n0 %d\n" % (len(objs) + 1)).encode()
    out += b"0000000000 65535 f \n"
    for off in offsets:
        out += ("%010d 00000 n \n" % off).encode()
    out += ("trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)).encode()
    return bytes(out)


def fmt_ist(ts):
    return datetime.fromtimestamp(ts, IST).strftime("%d %b %Y, %I:%M %p IST")


def make_receipt(user, pay, sub):
    rows = [
        ("Receipt No", "GW-REC-%06d" % pay["id"]),
        ("Date", fmt_ist(pay["paid_at"])),
        ("User ID", user["id"]),
        ("Email", user["email"]),
        ("Order ID", pay["order_id"]),
        ("Payment ID", pay["payment_id"] or "-"),
        ("Amount Paid", "Rs. %.2f %s" % (pay["amount"] / 100.0, pay["currency"])),
        ("Status", "PAID"),
        ("Plan", "GW Smart Analytics - %d days" % SUBSCRIPTION_DAYS),
        ("Valid From", fmt_ist(sub["starts_at"]) if sub else "-"),
        ("Valid Until", fmt_ist(sub["expires_at"]) if sub else "-"),
    ]
    items = [
        ("raw", "0.10 0.25 0.55 rg 0 770 595 72 re f"),
        ("raw", "1 1 1 rg"),
        ("text", 50, 800, 22, True, "GW Smart Analytics"),
        ("text", 50, 780, 11, False, "Payment Receipt"),
        ("raw", "0 g"),
    ]
    y = 720
    for label, value in rows:
        items.append(("text", 50, y, 11, True, label))
        items.append(("text", 190, y, 11, False, value))
        y -= 28
    items.append(("raw", "0.5 g"))
    items.append(("text", 50, 80, 9, False, "This is a computer generated receipt and does not require a signature."))
    return build_pdf(items)


# ---------------------------------------------------------------------
# Web page (single page app)
# ---------------------------------------------------------------------
PAGE = r"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>GW Smart Analytics - Subscription</title>
<script src="https://sdk.cashfree.com/js/v3/cashfree.js"></script>
<style>
*{box-sizing:border-box}body{margin:0;font-family:system-ui,Segoe UI,Arial,sans-serif;background:#0f172a;color:#e2e8f0}
.wrap{max-width:460px;margin:40px auto;padding:0 16px}
h1{font-size:22px;margin:0 0 4px}.sub{color:#94a3b8;margin:0 0 20px;font-size:14px}
.card{background:#1e293b;border-radius:14px;padding:22px;margin-bottom:16px}
input{width:100%;padding:11px;margin:6px 0 12px;border-radius:8px;border:1px solid #334155;background:#0f172a;color:#e2e8f0;font-size:15px}
button{width:100%;padding:12px;border:0;border-radius:8px;background:#3b82f6;color:#fff;font-size:15px;font-weight:600;cursor:pointer}
button.alt{background:#334155;margin-top:8px}button:disabled{opacity:.6;cursor:wait}
.tabs{display:flex;gap:8px;margin-bottom:14px}.tabs button{background:#334155}.tabs button.on{background:#3b82f6}
.msg{padding:10px 12px;border-radius:8px;margin-bottom:14px;font-size:14px}
.ok{background:#14532d}.err{background:#7f1d1d}.info{background:#1e3a8a}
.price{font-size:34px;font-weight:700}.muted{color:#94a3b8;font-size:13px}
.row{display:flex;justify-content:space-between;align-items:center;padding:8px 0;border-bottom:1px solid #334155;font-size:14px}
.hidden{display:none}label{font-size:13px;color:#94a3b8}
</style></head><body><div class="wrap">
<h1>GW Smart Analytics</h1><p class="sub">Subscription &amp; payments</p>
<div id="msg"></div>

<div id="auth" class="card hidden">
  <div class="tabs"><button id="tLogin" class="on">Login</button><button id="tReg">Register</button></div>
  <label>Email</label><input id="email" type="email" autocomplete="email">
  <div id="phoneBox" class="hidden"><label>Mobile (10 digits)</label><input id="phone" inputmode="numeric" maxlength="10"></div>
  <label>Password (min 8 characters)</label><input id="pw" type="password" autocomplete="current-password">
  <button id="go">Login</button>
</div>

<div id="acct" class="hidden">
  <div class="card">
    <div class="row"><span class="muted">User ID</span><b id="uid"></b></div>
    <div class="row"><span class="muted">Email</span><span id="uemail"></span></div>
    <div class="row"><span class="muted">Subscription</span><b id="ustate"></b></div>
    <button id="logout" class="alt">Logout</button>
  </div>
  <div class="card">
    <div class="price">&#8377;__PRICE__ <span class="muted">/ __DAYS__ days</span></div>
    <p class="muted">Pay securely with Cashfree (UPI, cards, netbanking). Dashboard payment nantar lagech unlock hoil.</p>
    <button id="pay">Pay &amp; Subscribe</button>
    <button id="dash" class="hidden">Open Dashboard</button>
  </div>
  <div class="card"><b>Payments &amp; receipts</b><div id="plist" class="muted" style="margin-top:8px">No payments yet.</div></div>
</div>
</div>
<script>
var MODE="__MODE__", token=localStorage.getItem("gw_token")||"", me=null, regMode=false;
var $=function(i){return document.getElementById(i)};
function show(t,c){var m=$("msg");m.className="msg "+c;m.textContent=t;}
function clearMsg(){$("msg").className="";$("msg").textContent="";}
function api(path,opt){
  opt=opt||{};var h={"Content-Type":"application/json"};if(token)h["Authorization"]="Bearer "+token;
  return fetch(path,{method:opt.method||"GET",headers:h,body:opt.body?JSON.stringify(opt.body):undefined}).then(function(r){
    if(opt.blob&&r.ok)return r.blob();
    return r.json().catch(function(){return{}}).then(function(d){if(!r.ok)throw new Error(d.error||("Error "+r.status));return d;});
  });
}
function fmt(ts){return new Date(ts*1000).toLocaleString("en-IN")}
function setTab(reg){regMode=reg;$("tReg").className=reg?"on":"";$("tLogin").className=reg?"":"on";
  $("phoneBox").className=reg?"":"hidden";$("go").textContent=reg?"Create account":"Login";
  $("pw").autocomplete=reg?"new-password":"current-password";}
$("tLogin").onclick=function(){setTab(false)};$("tReg").onclick=function(){setTab(true)};
$("go").onclick=function(){
  clearMsg();var b=$("go");b.disabled=true;
  var body={email:$("email").value.trim(),password:$("pw").value};
  if(regMode)body.phone=$("phone").value.trim();
  api(regMode?"/api/register":"/api/login",{method:"POST",body:body}).then(function(d){
    token=d.token;localStorage.setItem("gw_token",token);return load();
  }).catch(function(e){show(e.message,"err")}).then(function(){b.disabled=false});
};
$("logout").onclick=function(){token="";localStorage.removeItem("gw_token");me=null;render();};
function render(){
  $("auth").className=me?"card hidden":"card";$("acct").className=me?"":"hidden";
  if(!me)return;
  $("uid").textContent=me.user.id;$("uemail").textContent=me.user.email;
  var active=!!me.subscription_expires;
  $("ustate").textContent=active?"Active until "+fmt(me.subscription_expires):"Not subscribed";
  $("dash").className=active?"alt":"hidden";
  var box=$("plist");box.textContent="";
  if(!me.payments.length){box.textContent="No payments yet.";return;}
  me.payments.forEach(function(p){
    var r=document.createElement("div");r.className="row";
    var l=document.createElement("span");l.textContent=p.order_id.slice(-10)+" - "+p.status;r.appendChild(l);
    if(p.status==="PAID"){var a=document.createElement("button");a.textContent="Receipt";a.style.width="auto";a.style.padding="6px 12px";
      a.onclick=function(){receipt(p.order_id)};r.appendChild(a);}
    box.appendChild(r);
  });
}
function receipt(oid){
  api("/api/receipt/"+encodeURIComponent(oid),{blob:true}).then(function(b){
    var u=URL.createObjectURL(b),a=document.createElement("a");a.href=u;a.download="GW-Receipt-"+oid+".pdf";
    document.body.appendChild(a);a.click();a.remove();setTimeout(function(){URL.revokeObjectURL(u)},4000);
  }).catch(function(e){show(e.message,"err")});
}
function load(){
  return api("/api/me").then(function(d){me=d;render();}).catch(function(){token="";localStorage.removeItem("gw_token");me=null;render();});
}
$("pay").onclick=function(){
  clearMsg();var b=$("pay");b.disabled=true;
  var body={};
  if(!me.user.has_phone){var ph=prompt("Mobile number (10 digits) - Cashfree sathi pahije:");if(!ph){b.disabled=false;return;}body.phone=ph.trim();}
  api("/api/create-order",{method:"POST",body:body}).then(function(d){
    var cf=Cashfree({mode:MODE});
    return cf.checkout({paymentSessionId:d.payment_session_id,redirectTarget:"_self"});
  }).catch(function(e){show(e.message,"err");b.disabled=false;});
};
$("dash").onclick=function(){
  api("/api/dashboard").then(function(d){
    if(d.url){window.open(d.url,"_blank","noopener");}else{show(d.message,"info");}
  }).catch(function(e){show(e.message,"err")});
};
function checkReturn(){
  var oid=new URLSearchParams(location.search).get("order_id");
  if(!oid||!me)return Promise.resolve();
  history.replaceState(null,"",location.pathname);
  show("Payment verify hotay...","info");
  var tries=0;
  function once(){
    return api("/api/verify",{method:"POST",body:{order_id:oid}}).then(function(d){
      if(d.status==="PAID"){show("Payment successful! Subscription active.","ok");return load();}
      if(d.status==="PENDING"&&++tries<6){return new Promise(function(r){setTimeout(r,3000)}).then(once);}
      if(d.status==="PENDING"||d.status==="CREATED"){show("Payment ajun confirm zali nahi. Thoda wait kara ani page refresh kara.","info");}
      else{show("Payment fail zali ("+d.status+"). Parat try kara.","err");}
    });
  }
  return once().catch(function(e){show(e.message,"err")});
}
setTab(false);
if(token){load().then(checkReturn);}else{render();}
</script></body></html>
"""


def render_page():
    return (
        PAGE.replace("__PRICE__", str(PRICE_RUPEES))
        .replace("__DAYS__", str(SUBSCRIPTION_DAYS))
        .replace("__MODE__", CASHFREE_CHECKOUT_MODE)
        .encode("utf-8")
    )


# ---------------------------------------------------------------------
# HTTP server
# ---------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "GWPay/1.0"

    # ---- helpers
    def _client_ip(self):
        xff = self.headers.get("X-Forwarded-For", "")
        return xff.split(",")[0].strip() if xff else self.client_address[0]

    def _send(self, code, ctype, body, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code, obj):
        self._send(code, "application/json; charset=utf-8", json.dumps(obj).encode())

    def _raw_body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n < 0 or n > MAX_BODY:
            raise ValueError("Request too large")
        return self.rfile.read(n) if n else b""

    def _body(self):
        raw = self._raw_body()
        if not raw:
            return {}
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Invalid JSON")
        return data

    def _user(self):
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return None
        uid = read_token(auth[7:].strip())
        if not uid:
            return None
        con = db()
        try:
            return con.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        finally:
            con.close()

    def _base_url(self):
        if PUBLIC_BASE_URL:
            return PUBLIC_BASE_URL
        proto = self.headers.get("X-Forwarded-Proto", "http")
        return "%s://%s" % (proto, self.headers.get("Host", "localhost:%d" % PORT))

    # ---- routing
    def do_GET(self):
        try:
            path = urlparse(self.path).path
            if path in ("/", "/index.html"):
                return self._send(200, "text/html; charset=utf-8", render_page())
            if path == "/health":
                return self._json(200, {"ok": True, "demo_mode": DEMO_MODE})
            if path == "/api/me":
                return self.api_me()
            if path == "/api/dashboard":
                return self.api_dashboard()
            if path.startswith("/api/receipt/"):
                return self.api_receipt(path[len("/api/receipt/"):])
            return self._json(404, {"error": "Not found"})
        except Exception:
            traceback.print_exc()
            self._json(500, {"error": "Server error"})

    def do_POST(self):
        try:
            path = urlparse(self.path).path
            if path == "/api/register":
                return self.api_register()
            if path == "/api/login":
                return self.api_login()
            if path == "/api/create-order":
                return self.api_create_order()
            if path == "/api/verify":
                return self.api_verify()
            if path == "/api/webhook":
                return self.api_webhook()
            return self._json(404, {"error": "Not found"})
        except (ValueError, json.JSONDecodeError) as e:
            self._json(400, {"error": str(e) or "Bad request"})
        except Exception:
            traceback.print_exc()
            self._json(500, {"error": "Server error"})

    # ---- endpoints
    def api_register(self):
        if rate_limited("reg:" + self._client_ip()):
            return self._json(429, {"error": "Khup prayatna zale. Thoda velane parat try kara."})
        b = self._body()
        email = str(b.get("email", "")).strip().lower()
        phone = str(b.get("phone", "")).strip()
        password = str(b.get("password", ""))
        if not EMAIL_RE.match(email) or len(email) > 254:
            return self._json(400, {"error": "Valid email taka."})
        if not PHONE_RE.match(phone):
            return self._json(400, {"error": "10 digit mobile number taka."})
        if len(password) < 8 or len(password) > 200:
            return self._json(400, {"error": "Password kimaan 8 characters cha pahije."})
        uid = "GWU" + secrets.token_hex(4).upper()
        con = db()
        try:
            con.execute(
                "INSERT INTO users (id, email, phone, password_hash, created_at) VALUES (?,?,?,?,?)",
                (uid, email, phone, hash_password(password), int(time.time())),
            )
        except sqlite3.IntegrityError:
            return self._json(409, {"error": "Ha email aadhich register aahe. Login kara."})
        finally:
            con.close()
        self._json(200, {"token": make_token(uid)})

    def api_login(self):
        if rate_limited("login:" + self._client_ip()):
            return self._json(429, {"error": "Khup prayatna zale. Thoda velane parat try kara."})
        b = self._body()
        email = str(b.get("email", "")).strip().lower()
        password = str(b.get("password", ""))
        con = db()
        try:
            u = con.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
        finally:
            con.close()
        if not u or not verify_password(password, u["password_hash"]):
            return self._json(401, {"error": "Email kiva password chukicha aahe."})
        self._json(200, {"token": make_token(u["id"])})

    def api_me(self):
        u = self._user()
        if not u:
            return self._json(401, {"error": "Login kara."})
        con = db()
        try:
            pays = con.execute(
                "SELECT order_id, status, amount, created_at FROM payments WHERE user_id=? ORDER BY id DESC LIMIT 20",
                (u["id"],),
            ).fetchall()
        finally:
            con.close()
        self._json(
            200,
            {
                "user": {"id": u["id"], "email": u["email"], "has_phone": bool(u["phone"])},
                "subscription_expires": subscription_expiry(u["id"]),
                "payments": [dict(p) for p in pays],
            },
        )

    def api_create_order(self):
        u = self._user()
        if not u:
            return self._json(401, {"error": "Login kara."})
        if DEMO_MODE:
            return self._json(503, {"error": "Payment setup purna nahi (Cashfree keys set kara)."})
        b = self._body()
        phone = u["phone"]
        if not phone:
            phone = str(b.get("phone", "")).strip()
            if not PHONE_RE.match(phone):
                return self._json(400, {"error": "Valid 10 digit mobile number pahije."})
            con = db()
            try:
                con.execute("UPDATE users SET phone=? WHERE id=?", (phone, u["id"]))
            finally:
                con.close()
        order_id = "GW%d%s" % (int(time.time()), secrets.token_hex(4))
        base = self._base_url()
        if CASHFREE_ENV == "PRODUCTION" and not base.startswith("https://"):
            return self._json(400, {"error": "Production sathi https PUBLIC_BASE_URL pahije."})
        payload = {
            "order_id": order_id,
            "order_amount": float(PRICE_RUPEES),
            "order_currency": "INR",
            "order_note": "GW Smart Analytics %d day subscription" % SUBSCRIPTION_DAYS,
            "customer_details": {
                "customer_id": u["id"],
                "customer_email": u["email"],
                "customer_phone": phone,
            },
            "order_meta": {
                "return_url": base + "/?order_id={order_id}",
                "notify_url": base + "/api/webhook",
            },
        }
        code, data = cashfree_request("POST", "/orders", payload)
        if code not in (200, 201) or not isinstance(data, dict) or not data.get("payment_session_id"):
            print("Cashfree create order failed:", code, data, file=sys.stderr)
            msg = (data or {}).get("message") if isinstance(data, dict) else None
            return self._json(502, {"error": "Payment start hou shakla nahi. %s" % (msg or "Thodya velane try kara.")})
        con = db()
        try:
            con.execute(
                "INSERT INTO payments (user_id, order_id, amount, currency, status, created_at) VALUES (?,?,?,?,?,?)",
                (u["id"], order_id, PRICE_PAISE, "INR", "CREATED", int(time.time())),
            )
        finally:
            con.close()
        self._json(200, {"order_id": order_id, "payment_session_id": data["payment_session_id"]})

    def api_verify(self):
        u = self._user()
        if not u:
            return self._json(401, {"error": "Login kara."})
        order_id = str(self._body().get("order_id", "")).strip()
        if not order_id or len(order_id) > 64:
            return self._json(400, {"error": "order_id pahije."})
        res = verify_order(order_id, u["id"])
        self._json(404 if res["status"] == "NOT_FOUND" else 200, res)

    def api_webhook(self):
        raw = self._raw_body()
        if DEMO_MODE:
            return self._json(503, {"error": "Not configured"})
        ts = self.headers.get("x-webhook-timestamp", "")
        sig = self.headers.get("x-webhook-signature", "")
        secret = (CASHFREE_WEBHOOK_SECRET or CASHFREE_SECRET_KEY).encode()
        expected = base64.b64encode(hmac.new(secret, ts.encode() + raw, hashlib.sha256).digest()).decode()
        if not sig or not hmac.compare_digest(expected, sig):
            return self._json(401, {"error": "Bad signature"})
        try:
            order_id = json.loads(raw.decode("utf-8"))["data"]["order"]["order_id"]
        except Exception:
            return self._json(200, {"ok": True})  # test ping etc.
        verify_order(str(order_id))  # payload var vishwas nahi, Cashfree la parat vichartो
        self._json(200, {"ok": True})

    def api_dashboard(self):
        u = self._user()
        if not u:
            return self._json(401, {"error": "Login kara."})
        if not subscription_expiry(u["id"]):
            return self._json(402, {"error": "Dashboard sathi active subscription pahije."})
        if DASHBOARD_URL:
            return self._json(200, {"url": DASHBOARD_URL})
        self._json(200, {"message": "Subscription active aahe. DASHBOARD_URL set kara (kiva yethe dashboard data dya)."})

    def api_receipt(self, order_id):
        u = self._user()
        if not u:
            return self._json(401, {"error": "Login kara."})
        con = db()
        try:
            pay = con.execute(
                "SELECT * FROM payments WHERE order_id=? AND user_id=? AND status='PAID'", (order_id, u["id"])
            ).fetchone()
            sub = None
            if pay and pay["payment_id"]:
                sub = con.execute("SELECT * FROM subscriptions WHERE payment_id=?", (pay["payment_id"],)).fetchone()
        finally:
            con.close()
        if not pay:
            return self._json(404, {"error": "Receipt milali nahi."})
        self._send(
            200,
            "application/pdf",
            make_receipt(u, pay, sub),
            {"Content-Disposition": 'attachment; filename="GW-Receipt-%s.pdf"' % re.sub(r"[^A-Za-z0-9_-]", "", order_id)},
        )


def main():
    global TOKEN_SECRET
    TOKEN_SECRET = init_db()
    if DEMO_MODE:
        print("WARNING: CASHFREE_APP_ID / CASHFREE_SECRET_KEY set nahit. Payment band aahe.", file=sys.stderr)
    else:
        print("Cashfree mode:", CASHFREE_ENV)
    print("Server chalu aahe: http://localhost:%d" % PORT)
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()