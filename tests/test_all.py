import io
import os
import sys
import tempfile
import unittest
import zipfile

# Configure isolated SQLite DB and disable external email before importing app
_TMP_DIR = tempfile.TemporaryDirectory()
_DB_PATH = os.path.join(_TMP_DIR.name, "test_shop.db")
os.environ["DATABASE_URL"] = f"sqlite:///{_DB_PATH}"
os.environ["SECRET_KEY"] = "test-secret-key"
os.environ["BREVO_API_KEY"] = ""
os.environ["SMTP_USER"] = ""
os.environ["SMTP_PASS"] = ""

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

import app as shop_app  # noqa: E402


class ShopBillingTestSuite(unittest.TestCase):
    @classmethod
    def tearDownClass(cls):
        with shop_app.app.app_context():
            shop_app.db.session.remove()
            shop_app.db.engine.dispose()
        _TMP_DIR.cleanup()

    def setUp(self):
        with shop_app.app.app_context():
            shop_app._SHOP_CACHE.clear()
            shop_app.db.drop_all()
            shop_app.ensure_shop_schema()
        self.client = shop_app.app.test_client()

    def _register_shop(self, client, shop_name, owner_name, email, password="Password@123", address="12 Main Rd", phone="9876543210"):
        payload = {
            "shopName": shop_name,
            "shopAddress": address,
            "shopPhone": phone,
            "name": owner_name,
            "email": email,
            "password": password,
        }
        r1 = client.post("/api/auth/send-otp", json=payload)
        self.assertEqual(r1.status_code, 200, r1.get_json())
        code = r1.get_json()["previewCode"]
        payload["otp"] = code
        r2 = client.post("/api/auth/register-shop", json=payload)
        self.assertEqual(r2.status_code, 201, r2.get_json())
        return r2.get_json()

    def test_01_static_assets_health_and_init(self):
        for path in ("/", "/static/app.js", "/static/style.css", "/static/logo.svg", "/static/app.js?v=4"):
            with self.client.get(path, headers={"Accept-Encoding": "gzip"}) as resp:
                self.assertEqual(resp.status_code, 200, path)
                self.assertEqual(resp.headers.get("Content-Encoding"), "gzip", path)
                if "v=" in path:
                    self.assertIn("max-age=", resp.headers.get("Cache-Control", ""))
                else:
                    self.assertEqual(resp.headers.get("Cache-Control"), "no-cache")

        health = self.client.get("/api/health")
        self.assertEqual(health.status_code, 200)
        self.assertTrue(health.get_json()["ok"])

        init_data = self.client.get("/api/init").get_json()
        self.assertIsNone(init_data["user"])
        self.assertTrue(init_data["needsSetup"])

    def test_02_register_multiple_shops_and_main_shop_table_fields(self):
        s1 = self._register_shop(self.client, "Senthil Store", "Senthilvelan", "senthil@example.com")
        self.assertEqual(s1["shop"], "Senthil Store")

        c2 = shop_app.app.test_client()
        s2 = self._register_shop(c2, "Sivam Store", "Siva", "siva@example.com", address="Kattur", phone="7755223366")
        self.assertEqual(s2["shop"], "Sivam Store")

        # Duplicate email rejected across shops
        dup = self.client.post("/api/auth/send-otp", json={
            "shopName": "Other", "shopAddress": "Addr", "shopPhone": "9999999999",
            "name": "Other", "email": "siva@example.com", "password": "Password@123",
        })
        self.assertEqual(dup.status_code, 400)

        with shop_app.app.app_context():
            shops = shop_app.Shop.query.order_by(shop_app.Shop.id).all()
            users = shop_app.User.query.order_by(shop_app.User.id).all()
            self.assertEqual(len(shops), 2)
            self.assertEqual(len(users), 2)
            self.assertEqual(shops[0].owner_name, "Senthilvelan")
            self.assertEqual(shops[0].owner_email, "senthil@example.com")
            self.assertEqual(shops[0].admin_user_id, users[0].id)
            self.assertEqual(shops[1].owner_name, "Siva")
            self.assertEqual(shops[1].owner_email, "siva@example.com")
            self.assertEqual(shops[1].admin_user_id, users[1].id)

    def test_03_login_staff_isolation_and_shop_update(self):
        self._register_shop(self.client, "Alpha Mart", "Owner A", "ownera@example.com")
        # Update shop info
        upd = self.client.put("/api/shop", json={
            "shopName": "Alpha Super Mart", "shopAddress": "New Street", "shopPhone": "9000011111"
        })
        self.assertEqual(upd.status_code, 200)
        self.assertEqual(upd.get_json()["shop"], "Alpha Super Mart")

        # Add staff user (must stay in per-shop user table only)
        st = self.client.post("/api/users", json={
            "name": "Cashier One", "email": "staff1@example.com", "password": "Password@123", "role": "staff"
        })
        self.assertEqual(st.status_code, 201)
        with shop_app.app.app_context():
            self.assertEqual(shop_app.User.query.filter_by(email="staff1@example.com").count(), 0)

        # Register second shop and verify isolation
        c2 = shop_app.app.test_client()
        self._register_shop(c2, "Beta Mart", "Owner B", "ownerb@example.com")
        p = self.client.post("/api/products", json={
            "name": "Sugar 1kg", "sku": "SUG1", "price": 50, "costPrice": 40,
            "stock": 10, "unit": "kg", "gstPercent": 5, "lowStockLimit": 2,
        })
        self.assertEqual(p.status_code, 201)
        self.assertEqual(len(c2.get("/api/products").get_json()), 0)

        # Staff login & role restrictions
        staff_client = shop_app.app.test_client()
        lg = staff_client.post("/api/auth/login", json={"email": "staff1@example.com", "password": "Password@123"})
        self.assertEqual(lg.status_code, 200)
        self.assertEqual(lg.get_json()["user"]["role"], "staff")
        self.assertEqual(staff_client.post("/api/products", json={}).status_code, 403)
        self.assertEqual(staff_client.get("/api/expenses").status_code, 403)
        self.assertEqual(staff_client.get("/api/products").status_code, 200)

    def test_04_products_crud_bulk_and_restock(self):
        self._register_shop(self.client, "Prod Shop", "Admin", "prod@example.com")

        bad = self.client.post("/api/products", json={"name": "Bad", "sku": "B1", "price": -5, "costPrice": 1, "stock": 1, "unit": "pcs", "gstPercent": 0, "lowStockLimit": 1})
        self.assertEqual(bad.status_code, 400)

        r = self.client.post("/api/products", json={
            "name": "Rice 5kg", "sku": "R5", "price": 320, "costPrice": 280,
            "stock": 20, "unit": "bag", "gstPercent": 5, "lowStockLimit": 4,
        })
        self.assertEqual(r.status_code, 201)
        pid = r.get_json()["id"]

        ed = self.client.put(f"/api/products/{pid}", json={
            "name": "Rice 5kg Premium", "sku": "R5", "price": 340, "costPrice": 280,
            "stock": 25, "unit": "bag", "gstPercent": 5, "lowStockLimit": 4,
        })
        self.assertEqual(ed.status_code, 200)
        self.assertEqual(ed.get_json()["stock"], 25.0)

        rs = self.client.post(f"/api/products/{pid}/restock", json={"qty": 5})
        self.assertEqual(rs.status_code, 200)
        self.assertEqual(rs.get_json()["stock"], 30.0)

        bulk = self.client.post("/api/products/bulk", json={
            "items": [
                {"name": "Oil 1L", "price": 150, "stock": 12},
                {"name": "Salt 1kg", "price": 25, "stock": 30},
            ]
        })
        self.assertEqual(bulk.status_code, 201)
        self.assertEqual(bulk.get_json()["count"], 2)

        logs = self.client.get("/api/stock-logs").get_json()
        self.assertGreaterEqual(len(logs), 4)

    def test_05_billing_udhaar_and_bill_return(self):
        self._register_shop(self.client, "Bill Shop", "Admin", "bill@example.com")
        pid = self.client.post("/api/products", json={
            "name": "Tea Pack", "sku": "TEA1", "price": 100, "costPrice": 75,
            "stock": 10, "unit": "pcs", "gstPercent": 10, "lowStockLimit": 2,
        }).get_json()["id"]

        # Insufficient stock rejected
        over = self.client.post("/api/bills", json={
            "customerName": "Ravi", "customerPhone": "9876500001", "discount": 0,
            "paymentMode": "cash", "items": [{"productId": pid, "qty": 15}],
        })
        self.assertEqual(over.status_code, 400)

        # Credit bill: 2 * 100 = 200 + 10% GST (20) - 10 discount = 210
        bill_r = self.client.post("/api/bills", json={
            "customerName": "Ravi", "customerPhone": "9876500001", "discount": 10,
            "paymentMode": "credit", "items": [{"productId": pid, "qty": 2}],
        })
        self.assertEqual(bill_r.status_code, 201)
        bill = bill_r.get_json()
        self.assertEqual(bill["billNo"], "INV-00001")
        self.assertEqual(bill["total"], 210.0)

        # Customer udhaar created & partial payment
        cust = self.client.get("/api/customers").get_json()[0]
        self.assertEqual(cust["creditBalance"], 210.0)
        pay = self.client.post(f"/api/customers/{cust['id']}/pay", json={
            "amount": 50, "paymentMode": "upi", "note": "Part cash"
        })
        self.assertEqual(pay.status_code, 201)
        self.assertEqual(pay.get_json()["customer"]["creditBalance"], 160.0)

        # Return bill -> stock restored to 10, udhaar reduced to 0
        ret = self.client.post(f"/api/bills/{bill['id']}/return", json={"reason": "Damaged pack"})
        self.assertEqual(ret.status_code, 201)
        self.assertEqual(ret.get_json()["returnNo"], "RET-00001")

        # Duplicate return blocked
        ret2 = self.client.post(f"/api/bills/{bill['id']}/return", json={"reason": "Again"})
        self.assertEqual(ret2.status_code, 400)

        prod_after = self.client.get("/api/products").get_json()[0]
        self.assertEqual(prod_after["stock"], 10.0)
        cust_after = self.client.get("/api/customers").get_json()[0]
        self.assertEqual(cust_after["creditBalance"], 0.0)

    def test_06_purchases_suppliers_expenses_and_summary(self):
        self._register_shop(self.client, "Ledger Shop", "Admin", "ledger@example.com")
        pid = self.client.post("/api/products", json={
            "name": "Soap", "sku": "SP1", "price": 40, "costPrice": 25,
            "stock": 5, "unit": "pcs", "gstPercent": 0, "lowStockLimit": 5,
        }).get_json()["id"]

        pur = self.client.post("/api/purchases", json={
            "supplierName": "Metro Traders", "supplierPhone": "9123456789", "supplierBillNo": "MT-99",
            "discount": 0, "paymentMode": "credit",
            "items": [{"productId": pid, "qty": 10, "costPrice": 30, "gstPercent": 0}],
        })
        self.assertEqual(pur.status_code, 201)
        self.assertEqual(pur.get_json()["purchaseNo"], "PUR-00001")
        self.assertEqual(pur.get_json()["total"], 300.0)

        sup = self.client.get("/api/suppliers").get_json()[0]
        self.assertEqual(sup["dueBalance"], 300.0)
        spay = self.client.post(f"/api/suppliers/{sup['id']}/pay", json={
            "amount": 100, "paymentMode": "cash", "note": "Advance"
        })
        self.assertEqual(spay.status_code, 201)
        self.assertEqual(spay.get_json()["supplier"]["dueBalance"], 200.0)

        exp = self.client.post("/api/expenses", json={
            "title": "EB Bill", "category": "electricity", "amount": 500, "paymentMode": "upi", "notes": "Dec"
        })
        self.assertEqual(exp.status_code, 201)

        summary = self.client.get("/api/reports/summary").get_json()
        self.assertEqual(summary["purchasesMonth"]["total"], 300.0)
        self.assertEqual(summary["expensesMonth"]["total"], 500.0)
        self.assertEqual(summary["supplierDueTotal"], 200.0)
        self.assertEqual(summary["productCount"], 1)

        # Add a second product + bill to verify high/low product sales for today and month
        pid2 = self.client.post("/api/products", json={
            "name": "Shampoo", "sku": "SH1", "price": 120, "costPrice": 90,
            "stock": 20, "unit": "btl", "gstPercent": 0, "lowStockLimit": 2,
        }).get_json()["id"]
        self.client.post("/api/bills", json={
            "customerName": "Kumar", "customerPhone": "9876543211", "discount": 0,
            "paymentMode": "cash", "items": [{"productId": pid2, "qty": 4}],
        })
        summary2 = self.client.get("/api/reports/summary").get_json()
        self.assertLessEqual(len(summary2["productSalesToday"]["high"]), 3)
        self.assertLessEqual(len(summary2["productSalesToday"]["low"]), 3)
        self.assertEqual(summary2["productSalesToday"]["high"][0]["name"], "Shampoo")
        self.assertEqual(summary2["productSalesToday"]["high"][0]["qty"], 4.0)
        self.assertEqual(summary2["productSalesToday"]["low"][0]["name"], "Soap")
        self.assertEqual(summary2["productSalesToday"]["low"][0]["qty"], 0.0)
        self.assertEqual(summary2["productSalesMonth"]["high"][0]["name"], "Shampoo")
        self.assertEqual(summary2["productSalesMonth"]["low"][0]["name"], "Soap")

    def test_07_exports_support_and_shop_delete(self):
        self._register_shop(self.client, "Export Shop", "Admin", "exp@example.com")
        self.client.post("/api/products", json={
            "name": "Pen", "sku": "PN1", "price": 10, "costPrice": 5,
            "stock": 50, "unit": "pcs", "gstPercent": 0, "lowStockLimit": 5,
        })

        csv_all = self.client.get("/api/export/csv?table=all")
        self.assertEqual(csv_all.status_code, 200)
        self.assertIn(b"Export Shop", csv_all.data)
        self.assertIn(b"Pen", csv_all.data)

        zip_resp = self.client.get("/api/export/csv?table=zip")
        self.assertEqual(zip_resp.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(zip_resp.data)) as zf:
            names = zf.namelist()
            self.assertEqual(len(names), 14)

        # Tiny valid 1x1 PNG
        png_b64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aW1sAAAAASUVORK5CYII="
        sup_t = self.client.post("/api/support", json={
            "category": "Bug / Error", "subject": "Test ticket", "message": "Printer alignment check",
            "photoName": "screen.png", "photoData": f"data:image/png;base64,{png_b64}",
        })
        self.assertEqual(sup_t.status_code, 201)
        ticket = sup_t.get_json()["ticket"]
        self.assertEqual(ticket["ticketNo"], "SUP-0001")
        self.assertEqual(ticket["photoId"], "PHO-0001")
        self.assertTrue(ticket["hasPhoto"])
        self.assertEqual(ticket["photoName"], "screen.png")

        sup_list = self.client.get("/api/support").get_json()
        self.assertEqual(len(sup_list), 1)
        self.assertTrue(sup_list[0]["hasPhoto"])

        with self.client.get(ticket["photoUrl"]) as p_resp:
            self.assertEqual(p_resp.status_code, 200)
            self.assertEqual(p_resp.mimetype, "image/png")

        bad_sup = self.client.post("/api/support", json={
            "category": "Bug / Error", "subject": "Bad photo", "message": "Invalid upload test",
            "photoName": "bad.txt", "photoData": "data:text/plain;base64,aGVsbG8=",
        })
        self.assertEqual(bad_sup.status_code, 400)

        with shop_app.app.app_context():
            sid = shop_app.Shop.query.first().id
            shop_app.delete_shop_completely(sid)
            self.assertEqual(shop_app.Shop.query.count(), 0)
            self.assertEqual(shop_app.User.query.count(), 0)

    def test_08_input_validation_and_daily_session(self):
        # Reject non-numeric or non-10-digit phone and invalid email on OTP/registration
        bad_phone = self.client.post("/api/auth/send-otp", json={
            "shopName": "Phone Shop", "shopAddress": "Main Rd", "shopPhone": "98abc12345",
            "name": "Owner", "email": "owner@gmail.com", "password": "Password@123",
        })
        self.assertEqual(bad_phone.status_code, 400)

        short_phone = self.client.post("/api/auth/send-otp", json={
            "shopName": "Phone Shop", "shopAddress": "Main Rd", "shopPhone": "98765",
            "name": "Owner", "email": "owner@gmail.com", "password": "Password@123",
        })
        self.assertEqual(short_phone.status_code, 400)

        bad_email = self.client.post("/api/auth/send-otp", json={
            "shopName": "Phone Shop", "shopAddress": "Main Rd", "shopPhone": "9876543210",
            "name": "Owner", "email": "not-an-email", "password": "Password@123",
        })
        self.assertEqual(bad_email.status_code, 400)

        # Reject weak passwords (missing number, missing special char, too short, spaces)
        for weak_pw in ("Password@", "Password123", "Pa@1", "Pass @123"):
            bad_pw = self.client.post("/api/auth/send-otp", json={
                "shopName": "Phone Shop", "shopAddress": "Main Rd", "shopPhone": "9876543210",
                "name": "Owner", "email": "owner@gmail.com", "password": weak_pw,
            })
            self.assertEqual(bad_pw.status_code, 400, weak_pw)

        self._register_shop(self.client, "Daily Shop", "Admin One", "daily@gmail.com")

        # Staff creation rejects weak passwords and accepts strong ones
        self.assertEqual(self.client.post("/api/users", json={
            "name": "Staff Weak", "email": "weakstaff@gmail.com", "password": "password123", "role": "staff"
        }).status_code, 400)
        self.assertEqual(self.client.post("/api/users", json={
            "name": "Staff Strong", "email": "strongstaff@gmail.com", "password": "Staff@123", "role": "staff"
        }).status_code, 201)

        # Reject invalid phone on customer, supplier, bill, shop update, and support
        self.assertEqual(self.client.post("/api/customers", json={
            "name": "Cust", "phone": "abc", "creditBalance": 0
        }).status_code, 400)
        self.assertEqual(self.client.post("/api/suppliers", json={
            "name": "Sup", "phone": "123456", "dueBalance": 0
        }).status_code, 400)
        self.assertEqual(self.client.put("/api/shop", json={
            "shopName": "Daily Shop", "shopAddress": "Main Rd", "shopPhone": "12345abcde"
        }).status_code, 400)
        self.assertEqual(self.client.post("/api/support", json={
            "category": "Bug / Error", "subject": "Check", "message": "Phone validation test", "phone": "999"
        }).status_code, 400)

        # Same-day session remains logged in automatically
        same_day = self.client.get("/api/init").get_json()
        self.assertIsNotNone(same_day["user"])

        # Previous-day session expires and requires fresh login for the new day
        with self.client.session_transaction() as sess:
            sess["login_date"] = "2000-01-01"
        next_day = self.client.get("/api/init").get_json()
        self.assertIsNone(next_day["user"])
        self.assertEqual(self.client.get("/api/products").status_code, 401)

    def test_09_agentic_ai_tools_and_confirmed_actions(self):
        self._register_shop(self.client, "AI Shop", "Admin", "aishop@gmail.com")
        pid = self.client.post("/api/products", json={
            "name": "Basmati Rice 1kg", "sku": "GR001", "price": 120, "costPrice": 95,
            "stock": 3, "unit": "pcs", "gstPercent": 5, "lowStockLimit": 5,
        }).get_json()["id"]
        self.client.post("/api/users", json={
            "name": "Cashier AI", "email": "cashierai@gmail.com", "password": "Staff@123", "role": "staff"
        })

        st = self.client.get("/api/ai/status")
        self.assertEqual(st.status_code, 200)
        self.assertEqual(st.get_json()["primary"], "local")

        # Read tools work with live DB values
        low = self.client.post("/api/ai/chat", json={"message": "Low stock and reorder suggestions"}).get_json()
        self.assertIn("Basmati Rice 1kg", low["reply"])
        self.assertIn("Scanned low stock items", low["toolCalls"])

        # Proposal 1: Add expense -> must NOT mutate DB before confirm
        exp_prop = self.client.post("/api/ai/chat", json={"message": "add expense EB Bill 1500 upi"}).get_json()
        self.assertIsNotNone(exp_prop["pendingAction"])
        self.assertEqual(len(self.client.get("/api/expenses").get_json()), 0)

        exp_conf = self.client.post("/api/ai/confirm", json={"token": exp_prop["pendingAction"]["token"]})
        self.assertEqual(exp_conf.status_code, 201)
        self.assertEqual(len(self.client.get("/api/expenses").get_json()), 1)

        # Proposal 2: Restock product -> confirm increments stock
        rs_prop = self.client.post("/api/ai/chat", json={"message": "restock Basmati Rice 1kg 10"}).get_json()
        self.assertIsNotNone(rs_prop["pendingAction"])
        rs_conf = self.client.post("/api/ai/confirm", json={"token": rs_prop["pendingAction"]["token"]})
        self.assertEqual(rs_conf.status_code, 200)
        self.assertEqual(self.client.get(f"/api/products").get_json()[0]["stock"], 13.0)

        # Proposal 3: Create bill -> confirm saves bill & reduces stock
        bill_prop = self.client.post("/api/ai/chat", json={"message": "bill Ravi 9876543210 2 Basmati Rice 1kg upi"}).get_json()
        self.assertIsNotNone(bill_prop["pendingAction"])
        self.assertEqual(bill_prop["pendingAction"]["type"], "bill")
        bill_conf = self.client.post("/api/ai/confirm", json={"token": bill_prop["pendingAction"]["token"]})
        self.assertEqual(bill_conf.status_code, 201)
        self.assertEqual(bill_conf.get_json()["result"]["billNo"], "INV-00001")
        self.assertEqual(self.client.get("/api/products").get_json()[0]["stock"], 11.0)

        # Sales summary tool reflects new bill & expense
        summ = self.client.post("/api/ai/chat", json={"message": "Today's sales summary"}).get_json()
        self.assertIn("252.00", summ["reply"])

        # Cross-shop/user isolation: another user or staff cannot confirm admin action or other shop token
        staff_client = shop_app.app.test_client()
        staff_client.post("/api/auth/login", json={"email": "cashierai@gmail.com", "password": "Staff@123"})
        self.assertEqual(staff_client.post("/api/ai/confirm", json={"token": exp_prop["pendingAction"]["token"]}).status_code, 403)
        staff_exp = staff_client.post("/api/ai/chat", json={"message": "add expense Tea 50 cash"}).get_json()
        self.assertIsNone(staff_exp.get("pendingAction"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
