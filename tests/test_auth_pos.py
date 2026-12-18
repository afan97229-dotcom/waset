import http.cookiejar
import importlib.util
import json
import sqlite3
from pathlib import Path
import tempfile
import threading
import unittest
from urllib.request import Request, build_opener, HTTPCookieProcessor
from http.server import ThreadingHTTPServer

SERVER_PATH = Path(__file__).parents[1] / "accounting-app" / "server.py"
spec = importlib.util.spec_from_file_location("haseb_server", SERVER_PATH)
app = importlib.util.module_from_spec(spec)
spec.loader.exec_module(app)

class HasebHttpTests(unittest.TestCase):
    def setUp(self):
        app.LOGIN_FAILURES.clear()
        self.temp = tempfile.TemporaryDirectory()
        app.DB_PATH = Path(self.temp.name) / "test.sqlite3"
        with app.db_session() as con:
            con.executescript(app.SCHEMA)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        app.PORT = self.httpd.server_port
        self.base = f"http://127.0.0.1:{app.PORT}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.cookies = http.cookiejar.CookieJar()
        self.client = build_opener(HTTPCookieProcessor(self.cookies))

    def tearDown(self):
        self.httpd.shutdown(); self.httpd.server_close(); self.thread.join(timeout=2); self.temp.cleanup()

    def request(self, path, method="GET", payload=None, expected=200):
        data = None if payload is None else json.dumps(payload).encode()
        req = Request(self.base + path, data=data, method=method, headers={"Content-Type":"application/json"} if data else {})
        try:
            response = self.client.open(req, timeout=5)
            code = response.status; raw = response.read(); body = json.loads(raw) if response.headers.get_content_type()=="application/json" else raw.decode(errors="replace")
        except Exception as exc:
            if hasattr(exc, "code"):
                code = exc.code; raw=exc.read()
                try: body=json.loads(raw)
                except Exception: body=raw.decode(errors="replace")
            else: raise
        self.assertEqual(code, expected, body)
        return body

    def create_owner_and_data(self):
        self.request("/api/state", expected=401)
        self.request("/api/auth/setup", "POST", {"displayName":"Owner","username":"owner","password":"Owner-Password-2026!"}, 201)
        state = app.fresh_state()
        state["products"] = [{"id":"p1","name":"قميص","sku":"S-1","barcode":"10001","category":"رجالي","price":10,"cost":4,"stock":5,"minStock":1}]
        state["settings"]["taxRate"] = 15
        self.request("/api/state", "PUT", state)
        created=self.request("/api/auth/users", "POST", {"displayName":"Cashier","username":"cashier","role":"cashier","password":"Cashier-Password-2026!"}, 201)
        return created["id"]

    def test_setup_and_role_enforced_pos_checkout_idempotency(self):
        self.create_owner_and_data()
        self.request("/api/auth/logout", "POST", {})
        self.request("/api/auth/login", "POST", {"username":"cashier","password":"Cashier-Password-2026!","portal":"cashier"})
        self.request("/api/state", expected=403)
        self.request("/admin", expected=403)
        self.request("/accounting", expected=403)
        pos = self.request("/api/pos/state")
        self.assertNotIn("cost", pos["products"][0])
        self.request("/api/pos/shift/open", "POST", {"openingCash":100}, 201)
        payload={"idempotencyKey":"idempotency-key-0001","items":[{"productId":"p1","quantity":1}],"payments":{"cash":11.5},"discount":0,"customer":"عميل نقدي"}
        first=self.request("/api/pos/checkout","POST",payload,201)
        second=self.request("/api/pos/checkout","POST",payload,200)
        self.assertFalse(first["duplicate"]); self.assertTrue(second["duplicate"])
        self.assertEqual(first["transaction"]["gross"],11.5)
        self.request("/api/auth/logout","POST",{})
        self.request("/api/auth/login","POST",{"username":"owner","password":"Owner-Password-2026!","portal":"admin"})
        stored=self.request("/api/state")["state"]
        self.assertEqual(stored["products"][0]["stock"],4)
        self.assertEqual(len(stored["transactions"]),1)
        journal=stored["journal"][-1]["lines"]
        self.assertEqual(round(sum(x["debit"] for x in journal),2),round(sum(x["credit"] for x in journal),2))

    def test_portal_route_serves_haseb_login_shell(self):
        shell=self.request("/cashier")
        self.assertIn("حاسب HASEB",shell)
        self.assertIn('id="authRoot"',shell)
        self.assertIn('"display": "standalone"',self.request("/manifest.webmanifest"))

    def test_existing_state_survives_additive_schema_upgrade(self):
        app.DB_PATH = Path(self.temp.name) / "legacy.sqlite3"
        legacy = {"settings":{"businessName":"دفتر سابق","currency":"ر.س"},"products":[],"contacts":[],"transactions":[],"journal":[]}
        with sqlite3.connect(app.DB_PATH) as con:
            con.execute("CREATE TABLE app_state (id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
            con.execute("INSERT INTO app_state(id,payload) VALUES(1,?)",(json.dumps(legacy,ensure_ascii=False),))
        with app.db_session() as con:
            con.executescript(app.SCHEMA)
        state, initialized = app.load_state()
        self.assertTrue(initialized)
        self.assertEqual(state["settings"]["businessName"],"دفتر سابق")
        with app.db_session() as con:
            self.assertIsNotNone(con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='users'").fetchone())
            self.assertEqual(con.execute("SELECT COUNT(*) FROM users").fetchone()[0],0)

    def test_cashier_cannot_create_account_users_or_use_admin(self):
        self.create_owner_and_data()
        self.request("/api/auth/logout","POST",{})
        self.request("/api/auth/login","POST",{"username":"cashier","password":"Cashier-Password-2026!","portal":"cashier"})
        self.request("/api/auth/users",expected=403)
        self.request("/api/admin/summary",expected=403)
        self.request("/api/pos/shift/open","POST",{"openingCash":0},201)
        self.request("/api/pos/checkout","POST",{"idempotencyKey":"credit-key-0000001","items":[{"productId":"p1","quantity":1}],"payments":{"on_account":11.5},"discount":0},403)
        self.request("/api/pos/checkout","POST",{"idempotencyKey":"discount-key-0000001","items":[{"productId":"p1","quantity":1}],"payments":{"cash":11.49},"discount":0.01},403)

    def test_owner_can_grant_user_specific_pos_permissions(self):
        cashier_id=self.create_owner_and_data()
        permissions=["pos.access","pos.shift","pos.sell","pos.discount","pos.credit"]
        self.request("/api/auth/users","PUT",{"id":cashier_id,"permissions":permissions,"active":True},200)
        self.request("/api/auth/logout","POST",{})
        logged_in=self.request("/api/auth/login","POST",{"username":"cashier","password":"Cashier-Password-2026!","portal":"cashier"})
        self.assertIn("pos.credit",logged_in["user"]["permissions"])
        self.request("/api/pos/shift/open","POST",{"openingCash":0},201)
        sale=self.request("/api/pos/checkout","POST",{"idempotencyKey":"cashier-credit-permission-1","items":[{"productId":"p1","quantity":1}],"payments":{"on_account":11.5},"discount":0},201)
        self.assertEqual(sale["transaction"]["payments"],{"on_account":11.5})

    def test_individual_user_denial_overrides_role_permission(self):
        cashier_id=self.create_owner_and_data()
        self.request("/api/auth/users","PUT",{"id":cashier_id,"permissions":["pos.access","pos.sell"]},200)
        self.request("/api/auth/logout","POST",{})
        self.request("/api/auth/login","POST",{"username":"cashier","password":"Cashier-Password-2026!","portal":"cashier"})
        self.request("/api/pos/shift/open","POST",{"openingCash":0},403)

if __name__ == "__main__":
    unittest.main()
