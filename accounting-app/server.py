#!/usr/bin/env python3
"""Local-only SQLite service for HASEB. Binds exclusively to loopback."""
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import json
import sqlite3
import threading
import webbrowser
import hashlib
import secrets
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from http.cookies import SimpleCookie
from contextlib import contextmanager

ROOT = Path(__file__).resolve().parent
DATA_DIR = Path.home() / ".daftar-accounting"
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "accounts.sqlite3"
HOST, PORT = "127.0.0.1", 8765
LOCK = threading.RLock()
MAX_BODY = 8 * 1024 * 1024
LOGIN_FAILURES = {}
LOGIN_LOCK = threading.Lock()

SCHEMA = """
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS app_state (
  id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS settings (
  key TEXT PRIMARY KEY, value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS products (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, sku TEXT NOT NULL DEFAULT '', category TEXT NOT NULL DEFAULT '',
  price REAL NOT NULL DEFAULT 0, cost REAL NOT NULL DEFAULT 0, stock REAL NOT NULL DEFAULT 0, min_stock REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS contacts (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL, phone TEXT NOT NULL DEFAULT '',
  email TEXT NOT NULL DEFAULT '', tax_number TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS transactions (
  id TEXT PRIMARY KEY, number TEXT NOT NULL UNIQUE, kind TEXT NOT NULL, date TEXT NOT NULL,
  party TEXT NOT NULL DEFAULT '', net REAL NOT NULL DEFAULT 0, tax REAL NOT NULL DEFAULT 0,
  gross REAL NOT NULL DEFAULT 0, payment TEXT NOT NULL DEFAULT '', reversed INTEGER NOT NULL DEFAULT 0, payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_transactions_date ON transactions(date);
CREATE INDEX IF NOT EXISTS idx_transactions_party ON transactions(party);
CREATE TABLE IF NOT EXISTS journal_entries (
  id TEXT PRIMARY KEY, date TEXT NOT NULL, ref TEXT NOT NULL DEFAULT '', description TEXT NOT NULL DEFAULT '', reversed INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_journal_date ON journal_entries(date);
CREATE TABLE IF NOT EXISTS journal_lines (
  id INTEGER PRIMARY KEY AUTOINCREMENT, entry_id TEXT NOT NULL REFERENCES journal_entries(id) ON DELETE CASCADE,
  account TEXT NOT NULL, debit REAL NOT NULL DEFAULT 0, credit REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS custom_accounts (
  key TEXT PRIMARY KEY, code TEXT NOT NULL UNIQUE, name TEXT NOT NULL, type TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS module_records (
  module TEXT NOT NULL, id TEXT NOT NULL, record_date TEXT NOT NULL DEFAULT '', amount REAL NOT NULL DEFAULT 0,
  payload TEXT NOT NULL, PRIMARY KEY(module,id)
);
CREATE INDEX IF NOT EXISTS idx_module_date ON module_records(module,record_date);
CREATE TABLE IF NOT EXISTS users (
  id TEXT PRIMARY KEY, username TEXT NOT NULL UNIQUE, display_name TEXT NOT NULL,
  role TEXT NOT NULL, salt BLOB NOT NULL, password_hash BLOB NOT NULL,
  active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS sessions (
  token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  expires_at INTEGER NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_sessions_expiry ON sessions(expires_at);
CREATE TABLE IF NOT EXISTS pos_shifts (
  id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id), username TEXT NOT NULL,
  branch TEXT NOT NULL DEFAULT 'الفرع الرئيسي', cashbox TEXT NOT NULL DEFAULT 'الصندوق الرئيسي',
  opening_cash_cents INTEGER NOT NULL, closing_cash_cents INTEGER,
  expected_cash_cents INTEGER, difference_cents INTEGER,
  status TEXT NOT NULL CHECK(status IN ('open','closed')),
  opened_at TEXT NOT NULL, closed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_pos_shift_open ON pos_shifts(user_id,status);
CREATE TABLE IF NOT EXISTS user_permissions (
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  permission TEXT NOT NULL, granted INTEGER NOT NULL CHECK(granted IN (0,1)),
  PRIMARY KEY(user_id,permission)
);
"""


PERMISSION_LABELS = {
    "admin.access":"دخول الإدارة العامة", "dashboard.read":"عرض المؤشرات",
    "users.read":"عرض المستخدمين", "users.manage":"إدارة المستخدمين والصلاحيات",
    "accounting.read":"عرض المحاسبة", "accounting.write":"تعديل وترحيل المحاسبة",
    "reports.read":"عرض التقارير", "pos.access":"دخول نقطة البيع",
    "pos.shift":"فتح وإغلاق الورديات", "pos.sell":"اعتماد البيع",
    "pos.discount":"منح خصم حتى 15%", "pos.discount.unlimited":"تجاوز سقف الخصم",
    "pos.credit":"السماح بالبيع الآجل", "stock.read":"عرض المخزون",
    "stock.write":"تعديل المخزون", "settings.manage":"تعديل إعدادات المنشأة",
    "invoice.void":"إلغاء المستندات المعتمدة بعكس محاسبي", "data.export":"تصدير البيانات"
}
ROLE_PERMISSIONS = {
    "owner": set(PERMISSION_LABELS),
    "general_manager": set(PERMISSION_LABELS),
    "financial_manager": {"accounting.read","accounting.write","reports.read","dashboard.read","users.read","data.export"},
    "accountant": {"accounting.read","accounting.write","reports.read","data.export"},
    "branch_manager": {"pos.access","pos.shift","pos.sell","pos.discount","pos.credit","dashboard.read"},
    "cashier_supervisor": {"pos.access","pos.shift","pos.sell","pos.discount"},
    "cashier": {"pos.access","pos.shift","pos.sell"},
    "auditor": {"accounting.read","reports.read","dashboard.read","data.export"},
}

def connect():
    db = sqlite3.connect(DB_PATH, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA foreign_keys=ON")
    return db

@contextmanager
def db_session():
    con = connect()
    try:
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()

def fresh_state():
    return {"settings":{"businessName":"حاسب","currency":"ر.س","taxRate":15,"openingCash":0,"openingBank":0},"products":[],"contacts":[],"transactions":[],"journal":[],"nextInvoice":1}

def load_state():
    with LOCK, db_session() as con:
        row = con.execute("SELECT payload FROM app_state WHERE id=1").fetchone()
        return (json.loads(row["payload"]), True) if row else (fresh_state(), False)

def save_state(state):
    if not isinstance(state, dict):
        raise ValueError("صيغة البيانات غير صحيحة")
    products = state.get("products", [])
    contacts = state.get("contacts", [])
    transactions = state.get("transactions", [])
    journal = state.get("journal", [])
    if not all(isinstance(x, list) for x in (products, contacts, transactions, journal)):
        raise ValueError("قوائم البيانات غير صحيحة")
    if max(map(len, (products, contacts, transactions, journal))) > 100000:
        raise ValueError("حجم السجل أكبر من الحد المسموح")
    payload = json.dumps(state, ensure_ascii=False, separators=(",", ":"))
    with LOCK, db_session() as con:
        con.executescript(SCHEMA)
        con.execute("BEGIN IMMEDIATE")
        con.execute("DELETE FROM journal_lines")
        con.execute("DELETE FROM journal_entries")
        con.execute("DELETE FROM transactions")
        con.execute("DELETE FROM products")
        con.execute("DELETE FROM contacts")
        con.execute("DELETE FROM settings")
        con.execute("DELETE FROM custom_accounts")
        con.execute("DELETE FROM module_records")
        for key, value in (state.get("settings") or {}).items():
            con.execute("INSERT INTO settings(key,value) VALUES(?,?)", (str(key), json.dumps(value, ensure_ascii=False)))
        for p in products:
            con.execute("INSERT INTO products VALUES(?,?,?,?,?,?,?,?)", (str(p["id"]),str(p.get("name","")),str(p.get("sku","")),str(p.get("category","")),float(p.get("price",0) or 0),float(p.get("cost",0) or 0),float(p.get("stock",0) or 0),float(p.get("minStock",0) or 0)))
        for c in contacts:
            con.execute("INSERT INTO contacts VALUES(?,?,?,?,?,?)", (str(c["id"]),str(c.get("name","")),str(c.get("type","customer")),str(c.get("phone","")),str(c.get("email","")),str(c.get("taxNumber",""))))
        for t in transactions:
            con.execute("INSERT INTO transactions VALUES(?,?,?,?,?,?,?,?,?,?,?)", (str(t["id"]),str(t["number"]),str(t.get("type","")),str(t.get("date","")),str(t.get("party","")),float(t.get("net",0) or 0),float(t.get("tax",0) or 0),float(t.get("gross",0) or 0),str(t.get("payment","")),int(bool(t.get("reversed"))),json.dumps(t,ensure_ascii=False)))
        for j in journal:
            entry_id = str(j.get("id") or "")
            con.execute("INSERT INTO journal_entries VALUES(?,?,?,?,?)", (entry_id,str(j.get("date","")),str(j.get("ref","")),str(j.get("description","")),int(bool(j.get("reversed")))))
            for line in j.get("lines",[]):
                con.execute("INSERT INTO journal_lines(entry_id,account,debit,credit) VALUES(?,?,?,?)", (entry_id,str(line.get("account","")),float(line.get("debit",0) or 0),float(line.get("credit",0) or 0)))
        for account in state.get("customAccounts",[]):
            con.execute("INSERT INTO custom_accounts VALUES(?,?,?,?)", (str(account["key"]),str(account.get("code","")),str(account.get("name","")),str(account.get("type","expense"))))
        for module in ("quotes","purchaseOrders","assets","employees","payrollRuns","budgets","warehouses","warehouseStocks","stockMoves","bankRecs","audit"):
            for record in state.get(module,[]):
                date = str(record.get("date",record.get("period","")))
                amount = float(record.get("gross",record.get("cost",record.get("total",record.get("amount",0)))) or 0)
                con.execute("INSERT INTO module_records(module,id,record_date,amount,payload) VALUES(?,?,?,?,?)", (module,str(record.get("id","")),date,amount,json.dumps(record,ensure_ascii=False)))
        con.execute("INSERT INTO app_state(id,payload,updated_at) VALUES(1,?,CURRENT_TIMESTAMP) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload,updated_at=CURRENT_TIMESTAMP", (payload,))

class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def end_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; connect-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'")
        super().end_headers()

    def send_json(self, status, value):
        body = json.dumps(value, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def local_request(self):
        host = self.headers.get("Host", "")
        origin = self.headers.get("Origin", "")
        return host in (f"127.0.0.1:{PORT}", f"localhost:{PORT}") and (not origin or origin in (f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}"))

    def send_json(self, status, value, cookie=None):
        body = json.dumps(value, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0 or length > MAX_BODY:
            raise ValueError("حجم الطلب غير مقبول")
        value = json.loads(self.rfile.read(length))
        if not isinstance(value, dict):
            raise ValueError("صيغة البيانات غير صحيحة")
        return value

    def authorized_local(self):
        if not self.local_request():
            self.send_json(403, {"error":"غير مصرح"})
            return False
        return True

    def current_user(self):
        cookies = SimpleCookie()
        try:
            cookies.load(self.headers.get("Cookie", ""))
            token = cookies.get("haseb_session").value if cookies.get("haseb_session") else ""
        except Exception:
            token = ""
        if not token:
            return None
        digest = hashlib.sha256(token.encode()).hexdigest()
        with db_session() as con:
            row = con.execute("SELECT u.id,u.username,u.display_name,u.role,u.active,s.expires_at FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token_hash=?", (digest,)).fetchone()
            if not row or not row["active"] or row["expires_at"] < int(time.time()):
                if row:
                    con.execute("DELETE FROM sessions WHERE token_hash=?", (digest,))
                return None
            permissions=set(ROLE_PERMISSIONS.get(row["role"],set()))
            for override in con.execute("SELECT permission,granted FROM user_permissions WHERE user_id=?",(row["id"],)).fetchall():
                if override["granted"]: permissions.add(override["permission"])
                else: permissions.discard(override["permission"])
            return {"id":row["id"],"username":row["username"],"displayName":row["display_name"],"role":row["role"],"permissions":sorted(permissions)}

    def allowed(self, user, portal):
        if not user: return False
        permission={"cashier":"pos.access","accounting":"accounting.read","admin":"admin.access"}.get(portal)
        return bool(permission and permission in user.get("permissions",[]))

    def has_permission(self,user,permission):
        return bool(user and permission in user.get("permissions",[]))

    def make_session(self, user_id):
        token = secrets.token_urlsafe(32)
        digest = hashlib.sha256(token.encode()).hexdigest()
        expires = int(time.time()) + 8*60*60
        with db_session() as con:
            con.execute("INSERT INTO sessions(token_hash,user_id,expires_at) VALUES(?,?,?)", (digest,user_id,expires))
        secure = "; Secure" if self.headers.get("X-Forwarded-Proto") == "https" else ""
        return f"haseb_session={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age=28800{secure}"

    def do_GET(self):
        if not self.authorized_local(): return
        path = self.path.split("?",1)[0]
        if path == "/api/auth/status":
            user = self.current_user()
            with db_session() as con:
                count = con.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"]
            return self.send_json(200,{"setupNeeded":count==0,"user":user,"allowedPortals":[p for p in ("cashier","accounting","admin") if self.allowed(user,p)],"permissionCatalog":PERMISSION_LABELS if user and "users.manage" in user.get("permissions",[]) else {}})
        if path == "/api/auth/users":
            user = self.current_user()
            if not self.has_permission(user,"users.read"): return self.send_json(403,{"error":"لا تملك صلاحية عرض المستخدمين"})
            with db_session() as con:
                rows=con.execute("SELECT id,username,display_name,role,active,created_at FROM users ORDER BY created_at").fetchall()
                overrides={r["user_id"]:con.execute("SELECT permission,granted FROM user_permissions WHERE user_id=?",(r["id"],)).fetchall() for r in rows}
            users=[]
            for r in rows:
                u=dict(r); perms=set(ROLE_PERMISSIONS.get(u["role"],set()))
                for o in overrides.get(u["id"],[]):
                    if o["granted"]: perms.add(o["permission"])
                    else: perms.discard(o["permission"])
                u["permissions"]=sorted(perms); users.append(u)
            return self.send_json(200,{"users":users})
        if path == "/api/state":
            user = self.current_user()
            if not self.has_permission(user,"accounting.read"): return self.send_json(401 if not user else 403,{"error":"لا تملك صلاحية الاطلاع على السجلات المحاسبية"})
            state, initialized = load_state()
            return self.send_json(200,{"state":state,"initialized":initialized,"user":user})
        if path == "/api/admin/summary":
            user=self.current_user()
            if not self.has_permission(user,"dashboard.read"): return self.send_json(403,{"error":"غير مصرح"})
            state,_=load_state(); tx=[t for t in state.get("transactions",[]) if not t.get("reversed")]
            sales=sum(float(t.get("net",0) or 0) for t in tx if t.get("type") in ("sale","income"))
            expenses=sum(float(t.get("net",0) or 0) for t in tx if t.get("type")=="expense")
            cogs=0.0
            journals={j.get("ref"):j for j in state.get("journal",[]) if not j.get("reversed")}
            for t in tx:
                if t.get("type")!="sale": continue
                if t.get("costTotal") is not None: cogs+=float(t.get("costTotal") or 0)
                else: cogs+=sum(float(line.get("debit",0) or 0) for line in journals.get(t.get("number"),{}).get("lines",[]) if line.get("account")=="purchases")
            low=sum(1 for p in state.get("products",[]) if float(p.get("stock",0) or 0)<=float(p.get("minStock",0) or 0))
            invoices=sum(1 for t in tx if t.get("type") in ("sale","purchase","saleReturn","purchaseReturn"))
            return self.send_json(200,{"sales":round(sales,2),"grossProfitEstimate":round(sales-cogs,2),"profitEstimate":round(sales-cogs-expenses,2),"expenses":round(expenses,2),"invoices":invoices,"products":len(state.get("products",[])),"lowStock":low})
        if path == "/api/pos/state":
            user=self.current_user()
            if not self.has_permission(user,"pos.access"): return self.send_json(403,{"error":"لا تملك صلاحية بوابة الكاشير"})
            state,_=load_state()
            with db_session() as con:
                shift=con.execute("SELECT id,branch,cashbox,opening_cash_cents,opened_at FROM pos_shifts WHERE user_id=? AND status='open' ORDER BY opened_at DESC LIMIT 1",(user["id"],)).fetchone()
            products=[{"id":p.get("id"),"name":p.get("name"),"sku":p.get("sku"),"barcode":p.get("barcode",""),"category":p.get("category"),"price":p.get("price",0),"stock":p.get("stock",0),"image":p.get("image","")} for p in state.get("products",[])]
            return self.send_json(200,{"products":products,"taxRate":state.get("settings",{}).get("taxRate",0),"shift":dict(shift) if shift else None})
        if path == "/api/auth/users" or path.startswith("/api/"):
            return self.send_json(404,{"error":"غير موجود"})
        if path in ("/cashier","/accounting","/admin"):
            portal=path[1:]
            user=self.current_user()
            if user and not self.allowed(user,portal):
                self.send_response(403); self.send_header("Content-Type","text/html; charset=utf-8"); self.end_headers(); self.wfile.write("غير مصرح".encode()); return
            self.path="/index.html"
        elif path == "/":
            self.path="/index.html"
        return super().do_GET()

    def do_PUT(self):
        if not self.authorized_local(): return
        path=self.path.split("?",1)[0]
        user=self.current_user()
        if path=="/api/auth/users":
            if not self.has_permission(user,"users.manage"): return self.send_json(403,{"error":"لا تملك صلاحية إدارة المستخدمين"})
            if not user: return self.send_json(401,{"error":"سجل الدخول أولًا"})
            try: data=self.read_json()
            except (ValueError,json.JSONDecodeError): return self.send_json(400,{"error":"بيانات غير صالحة"})
            target=str(data.get("id",""))
            if not target or target==user["id"]: return self.send_json(400,{"error":"لا يمكن تعديل المستخدم الحالي بهذه الطريقة"})
            role=data.get("role"); active=data.get("active"); requested=data.get("permissions")
            try:
                with db_session() as con:
                    row=con.execute("SELECT role FROM users WHERE id=?",(target,)).fetchone()
                    if not row: return self.send_json(404,{"error":"المستخدم غير موجود"})
                    if row["role"]=="owner": return self.send_json(403,{"error":"لا يمكن تعديل حساب المالك الرئيسي"})
                    if role is not None:
                        if role not in ROLE_PERMISSIONS or (role in {"owner","general_manager"} and user["role"]!="owner"): return self.send_json(403,{"error":"الدور غير مسموح لحسابك"})
                        con.execute("UPDATE users SET role=? WHERE id=?",(role,target))
                    if active is not None: con.execute("UPDATE users SET active=? WHERE id=?",(int(bool(active)),target))
                    if requested is not None:
                        if not isinstance(requested,list) or not set(requested).issubset(PERMISSION_LABELS): return self.send_json(400,{"error":"قائمة صلاحيات غير صالحة"})
                        if user["role"]!="owner" and "admin.access" in requested: return self.send_json(403,{"error":"منح صلاحية الإدارة العامة محصور بالمالك"})
                        con.execute("DELETE FROM user_permissions WHERE user_id=?",(target,))
                        effective=set(requested)
                        for permission in PERMISSION_LABELS:
                            con.execute("INSERT INTO user_permissions(user_id,permission,granted) VALUES(?,?,?)",(target,permission,int(permission in effective)))
                return self.send_json(200,{"updated":True})
            except sqlite3.IntegrityError: return self.send_json(400,{"error":"تعذر حفظ الصلاحيات"})
        if path != "/api/state": return self.send_json(404,{"error":"غير موجود"})
        if not self.has_permission(user,"accounting.write"): return self.send_json(401 if not user else 403,{"error":"لا تملك صلاحية تعديل السجلات المحاسبية"})
        try:
            state=self.read_json(); save_state(state)
            return self.send_json(200,{"saved":True})
        except (ValueError,KeyError,TypeError,json.JSONDecodeError,sqlite3.IntegrityError) as exc:
            return self.send_json(400,{"error":str(exc)})

    def do_POST(self):
        if not self.authorized_local(): return
        path=self.path.split("?",1)[0]
        try: data=self.read_json()
        except (ValueError,json.JSONDecodeError): return self.send_json(400,{"error":"بيانات الطلب غير صالحة"})
        if path == "/api/auth/setup":
            username=str(data.get("username","")).strip().lower(); name=str(data.get("displayName","")).strip(); password=str(data.get("password",""))
            if len(username)<3 or len(name)<2 or len(password)<12: return self.send_json(400,{"error":"أدخل اسم مستخدم، اسمًا ظاهرًا، وكلمة مرور من 12 خانة على الأقل"})
            with db_session() as con:
                if con.execute("SELECT 1 FROM users LIMIT 1").fetchone(): return self.send_json(409,{"error":"تم إعداد النظام مسبقًا"})
                uid=secrets.token_hex(16); salt=secrets.token_bytes(16); ph=hashlib.pbkdf2_hmac("sha256",password.encode(),salt,310000)
                con.execute("INSERT INTO users(id,username,display_name,role,salt,password_hash) VALUES(?,?,?,?,?,?)",(uid,username,name,"owner",salt,ph))
            return self.send_json(201,{"created":True},self.make_session(uid))
        if path == "/api/auth/login":
            username=str(data.get("username","")).strip().lower(); password=str(data.get("password","")); portal=str(data.get("portal",""))
            now=time.time(); key=username[:80] or "unknown"
            with LOGIN_LOCK:
                LOGIN_FAILURES[key]=[stamp for stamp in LOGIN_FAILURES.get(key,[]) if now-stamp<900]
                if len(LOGIN_FAILURES[key])>=5: return self.send_json(429,{"error":"تم إيقاف محاولات الدخول مؤقتًا بعد محاولات غير ناجحة"})
            with db_session() as con:
                row=con.execute("SELECT id,username,display_name,role,salt,password_hash,active FROM users WHERE username=?",(username,)).fetchone()
            if not row or not row["active"] or not secrets.compare_digest(hashlib.pbkdf2_hmac("sha256",password.encode(),row["salt"],310000),row["password_hash"]):
                with LOGIN_LOCK: LOGIN_FAILURES.setdefault(key,[]).append(now)
                return self.send_json(401,{"error":"اسم المستخدم أو كلمة المرور غير صحيحة"})
            with LOGIN_LOCK: LOGIN_FAILURES.pop(key,None)
            permissions=set(ROLE_PERMISSIONS.get(row["role"],set()))
            with db_session() as con:
                overrides=con.execute("SELECT permission,granted FROM user_permissions WHERE user_id=?",(row["id"],)).fetchall()
            for override in overrides:
                if override["granted"]: permissions.add(override["permission"])
                else: permissions.discard(override["permission"])
            user={"id":row["id"],"username":row["username"],"displayName":row["display_name"],"role":row["role"],"permissions":sorted(permissions)}
            if not self.allowed(user,portal): return self.send_json(403,{"error":"حسابك لا يملك صلاحية هذه البوابة"})
            return self.send_json(200,{"user":user},self.make_session(user["id"]))
        if path == "/api/auth/logout":
            cookies=SimpleCookie(); cookies.load(self.headers.get("Cookie","")); token=cookies.get("haseb_session").value if cookies.get("haseb_session") else ""
            if token:
                with db_session() as con: con.execute("DELETE FROM sessions WHERE token_hash=?",(hashlib.sha256(token.encode()).hexdigest(),))
            return self.send_json(200,{"loggedOut":True},"haseb_session=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0")
        user=self.current_user()
        if path == "/api/auth/users":
            if not self.has_permission(user,"users.manage"): return self.send_json(403,{"error":"لا تملك صلاحية إدارة المستخدمين"})
            if not user: return self.send_json(401,{"error":"سجل الدخول أولًا"})
            username=str(data.get("username","")).strip().lower(); name=str(data.get("displayName","")).strip(); role=str(data.get("role","")); password=str(data.get("password",""))
            roles={"general_manager","financial_manager","accountant","branch_manager","cashier_supervisor","cashier","auditor"}
            if role not in roles or (role=="general_manager" and user["role"]!="owner") or len(username)<3 or len(name)<2 or len(password)<12: return self.send_json(400,{"error":"تحقق من البيانات والدور وكلمة المرور (12 خانة على الأقل)"})
            uid=secrets.token_hex(16); salt=secrets.token_bytes(16); ph=hashlib.pbkdf2_hmac("sha256",password.encode(),salt,310000)
            try:
                with db_session() as con: con.execute("INSERT INTO users(id,username,display_name,role,salt,password_hash) VALUES(?,?,?,?,?,?)",(uid,username,name,role,salt,ph))
            except sqlite3.IntegrityError: return self.send_json(409,{"error":"اسم المستخدم مستخدم مسبقًا"})
            return self.send_json(201,{"created":True,"id":uid})
        if path == "/api/pos/shift/open":
            if not self.has_permission(user,"pos.shift"): return self.send_json(403,{"error":"لا تملك صلاحية فتح الورديات"})
            try: opening=int(round(float(data.get("openingCash",0))*100))
            except (TypeError,ValueError): return self.send_json(400,{"error":"رصيد بداية غير صالح"})
            if opening<0: return self.send_json(400,{"error":"رصيد بداية الوردية لا يمكن أن يكون سالبًا"})
            sid=secrets.token_hex(16); now=datetime.now(timezone.utc).isoformat()
            with db_session() as con:
                if con.execute("SELECT 1 FROM pos_shifts WHERE user_id=? AND status='open'",(user["id"],)).fetchone(): return self.send_json(409,{"error":"لديك وردية مفتوحة بالفعل"})
                con.execute("INSERT INTO pos_shifts(id,user_id,username,branch,cashbox,opening_cash_cents,status,opened_at) VALUES(?,?,?,?,?,?,?,?)",(sid,user["id"],user["username"],"الفرع الرئيسي","الصندوق الرئيسي",opening,"open",now))
            return self.send_json(201,{"shiftId":sid,"openedAt":now})
        if path == "/api/pos/shift/close":
            if not self.has_permission(user,"pos.shift"): return self.send_json(403,{"error":"لا تملك صلاحية فتح الورديات"})
            try: counted=int(round(float(data.get("countedCash",0))*100))
            except (TypeError,ValueError): return self.send_json(400,{"error":"الجرد النقدي غير صالح"})
            if counted<0: return self.send_json(400,{"error":"الجرد النقدي لا يمكن أن يكون سالبًا"})
            state,_=load_state()
            with LOCK, db_session() as con:
                shift=con.execute("SELECT * FROM pos_shifts WHERE user_id=? AND status='open' ORDER BY opened_at DESC LIMIT 1",(user["id"],)).fetchone()
                if not shift: return self.send_json(409,{"error":"لا توجد وردية مفتوحة"})
                cash_sales=0
                for t in state.get("transactions",[]):
                    if t.get("shiftId")==shift["id"]:
                        cash_sales+=int(round(float(t.get("payments",{}).get("cash",0))*100))
                expected=int(shift["opening_cash_cents"])+cash_sales
                delta=counted-expected; now=datetime.now(timezone.utc).isoformat()
                con.execute("UPDATE pos_shifts SET status='closed',closing_cash_cents=?,expected_cash_cents=?,difference_cents=?,closed_at=? WHERE id=?",(counted,expected,delta,now,shift["id"]))
            state.setdefault("audit",[]).append({"id":secrets.token_hex(16),"date":now,"action":"إغلاق وردية","details":f"{user['username']} · متوقع {expected/100:.2f} · فعلي {counted/100:.2f} · فرق {delta/100:.2f}"})
            save_state(state)
            return self.send_json(200,{"expectedCash":expected/100,"countedCash":counted/100,"difference":delta/100})
        if path == "/api/pos/checkout":
            if not self.has_permission(user,"pos.sell"): return self.send_json(403,{"error":"لا تملك صلاحية البيع عبر نقطة البيع"})
            key=str(data.get("idempotencyKey", ""))
            if len(key)<16 or len(key)>100: return self.send_json(400,{"error":"مفتاح العملية غير صالح"})
            with LOCK:
                state,_=load_state()
                duplicate=next((t for t in state.get("transactions",[]) if t.get("idempotencyKey")==key),None)
                if duplicate: return self.send_json(200,{"transaction":duplicate,"duplicate":True})
                with db_session() as con:
                    shift=con.execute("SELECT id FROM pos_shifts WHERE user_id=? AND status='open' ORDER BY opened_at DESC LIMIT 1",(user["id"],)).fetchone()
                if not shift: return self.send_json(409,{"error":"افتح الوردية قبل البيع"})
                try:
                    items=data.get("items",[]); payments=data.get("payments",{})
                    if not isinstance(items,list) or not items: return self.send_json(400,{"error":"أضف صنفًا واحدًا على الأقل"})
                    products={p.get("id"):p for p in state.get("products",[])}; lines=[]; net=Decimal("0.00"); cost_total=Decimal("0.00"); seen=set()
                    for line in items:
                        product=products.get(str(line.get("productId","")))
                        qty=Decimal(str(line.get("quantity",0)))
                        if not product or qty<=0: return self.send_json(400,{"error":"أحد الأصناف أو كمياته غير صالح"})
                        if product["id"] in seen: return self.send_json(400,{"error":"لا تكرر الصنف في السلة؛ اجمع الكمية في سطر واحد"})
                        seen.add(product["id"])
                        stock=Decimal(str(product.get("stock",0) or 0))
                        if qty>stock: return self.send_json(409,{"error":f"المخزون غير كافٍ للصنف {product.get('name','')}"})
                        price=Decimal(str(product.get("price",0) or 0)); total=(price*qty).quantize(Decimal("0.01"))
                        net+=total; cost_total+=Decimal(str(product.get("cost",0) or 0))*qty
                        lines.append({"productId":product["id"],"productName":product.get("name",""),"quantity":float(qty),"unitPrice":float(price),"total":float(total)})
                    discount=Decimal(str(data.get("discount",0) or 0)).quantize(Decimal("0.01"))
                    cap=Decimal("1") if self.has_permission(user,"pos.discount.unlimited") else (Decimal("0.15") if self.has_permission(user,"pos.discount") else Decimal("0"))
                    if discount<0 or (net and discount/net>cap): return self.send_json(403,{"error":"تجاوز الخصم الحد المسموح لصلاحيتك"})
                    taxable=max(Decimal("0.00"),net-discount); tax_rate=Decimal(str(state.get("settings",{}).get("taxRate",0) or 0)); tax=(taxable*tax_rate/100).quantize(Decimal("0.01")); gross=taxable+tax
                    pay={}
                    allowed_methods={"cash","mada","bank","on_account"}
                    if not set(payments.keys()).issubset(allowed_methods): return self.send_json(400,{"error":"طريقة دفع غير مدعومة"})
                    for method,amount in payments.items():
                        amt=Decimal(str(amount or 0)).quantize(Decimal("0.01"))
                        if amt<0: return self.send_json(400,{"error":"مبلغ الدفع لا يمكن أن يكون سالبًا"})
                        if amt: pay[str(method)]=float(amt)
                    if sum(Decimal(str(v)) for v in pay.values())!=gross: return self.send_json(400,{"error":"مجموع وسائل الدفع يجب أن يساوي إجمالي الفاتورة"})
                    if pay.get("on_account",0) and not self.has_permission(user,"pos.credit"): return self.send_json(403,{"error":"البيع الآجل غير مسموح لصلاحيتك"})
                    num=int(state.get("nextInvoice",1)); number=f"POS-{num:07d}"
                    date=datetime.now().astimezone().date().isoformat(); tid=secrets.token_hex(16)
                    transaction={"id":tid,"number":number,"type":"sale","date":date,"party":str(data.get("customer","عميل نقدي")),"description":"فاتورة نقطة بيع","net":float(taxable),"tax":float(tax),"gross":float(gross),"payment":"mixed" if len(pay)>1 else (next(iter(pay)) if pay else "cash"),"payments":pay,"items":lines,"shiftId":shift["id"],"cashier":user["username"],"discount":float(discount),"idempotencyKey":key,"costTotal":float(cost_total)}
                    for line in lines:
                        product=products[line["productId"]]; product["stock"]=float(Decimal(str(product.get("stock",0)))-Decimal(str(line["quantity"])))
                    state.setdefault("transactions",[]).append(transaction); state["nextInvoice"]=num+1
                    state.setdefault("journal",[]).append({"id":secrets.token_hex(16),"date":date,"ref":number,"description":"مبيعات نقطة بيع","lines":[{"account":"cash","debit":float(pay.get("cash",0)),"credit":0},{"account":"bank","debit":float(pay.get("mada",0))+float(pay.get("bank",0)),"credit":0},{"account":"receivable","debit":float(pay.get("on_account",0)),"credit":0},{"account":"sales","debit":0,"credit":float(taxable)},{"account":"vatOut","debit":0,"credit":float(tax)},{"account":"purchases","debit":float(cost_total),"credit":0},{"account":"inventory","debit":0,"credit":float(cost_total)}]})
                    state.setdefault("audit",[]).append({"id":secrets.token_hex(16),"date":datetime.now(timezone.utc).isoformat(),"action":"بيع نقطة بيع","details":f"{number} · {user['username']}"})
                    save_state(state)
                    return self.send_json(201,{"transaction":transaction,"duplicate":False})
                except (InvalidOperation,ValueError,KeyError,TypeError,sqlite3.IntegrityError) as exc:
                    return self.send_json(400,{"error":str(exc)})
        if path.startswith("/api/"): return self.send_json(404,{"error":"غير موجود"})
        return self.send_json(405,{"error":"الطريقة غير مدعومة"})

    def log_message(self, fmt, *args):
        print("[حاسب] " + fmt % args)

def main():
    with db_session() as con:
        con.executescript(SCHEMA)
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"حاسب يعمل محلياً: http://{HOST}:{PORT}")
    print(f"قاعدة البيانات: {DB_PATH}")
    try:
        webbrowser.open(f"http://{HOST}:{PORT}/index.html")
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nتم إيقاف حاسب.")
    finally:
        server.server_close()

if __name__ == "__main__":
    main()
