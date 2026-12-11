import base64
import csv
import gzip
import html
import io
import json
import os
import re
import secrets
import smtplib
import threading
import time
import urllib.error
import urllib.request
import zipfile
from datetime import datetime, timedelta, timezone, time as dtime
from decimal import Decimal, ROUND_HALF_UP
from email.message import EmailMessage
from functools import wraps
from types import SimpleNamespace

from dotenv import load_dotenv
from flask import Flask, Response, jsonify, request, session, send_from_directory
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import case, event, func, inspect, or_, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.orm import aliased, selectinload
from werkzeug.security import generate_password_hash, check_password_hash

import ai_agent

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))
DB_URI = (os.environ.get("DATABASE_URL") or "").strip() or f"sqlite:///{os.path.join(BASE_DIR, 'shop.db')}"
if DB_URI.startswith("postgres://"):
    DB_URI = "postgresql://" + DB_URI[len("postgres://"):]
if DB_URI.startswith("postgresql://"):
    try:
        import psycopg  # noqa: F401
        DB_URI = "postgresql+psycopg://" + DB_URI[len("postgresql://"):]
    except ImportError:
        DB_URI = "postgresql+psycopg2://" + DB_URI[len("postgresql://"):]

app = Flask(__name__, static_folder="static", static_url_path="/static")
app.config.update(
    SECRET_KEY=os.environ.get("SECRET_KEY", "dev-only-change-me"),
    SQLALCHEMY_DATABASE_URI=DB_URI,
    SQLALCHEMY_ENGINE_OPTIONS={"connect_args": {"timeout": 20, "check_same_thread": False}}
    if DB_URI.startswith("sqlite")
    else {"pool_size": 5, "max_overflow": 10, "pool_recycle": 180, "pool_pre_ping": True, "connect_args": {"connect_timeout": 10}},
    SEND_FILE_MAX_AGE_DEFAULT=3600,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=24),
)
db = SQLAlchemy(app)


@event.listens_for(Engine, "connect")
def _sqlite_pragma(dbapi_conn, _record):
    if DB_URI.startswith("sqlite"):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA synchronous=NORMAL")
        cur.execute("PRAGMA busy_timeout=20000")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()


# ---------- helpers ----------
def now_ist():
    return datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=5, minutes=30)

def _today_ist_str():
    return now_ist().strftime("%Y-%m-%d")

_EMAIL_RE = re.compile(r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$")
_PHONE_RE = re.compile(r"^\d{10}$")
_OTP_RE = re.compile(r"^\d{6}$")

def clean_password(raw):
    pw = raw or ""
    if re.search(r"\s", pw):
        raise ApiError("Password cannot contain spaces")
    if (
        len(pw) < 8
        or not re.search(r"[A-Za-z]", pw)
        or not re.search(r"\d", pw)
        or not re.search(r"[^A-Za-z0-9]", pw)
    ):
        raise ApiError(
            "Password must be at least 8 characters with a letter, a number, and a special character (e.g. @, #, $, !)"
        )
    return pw

def clean_email(raw):
    val = (raw or "").strip().lower()
    if not val or not _EMAIL_RE.fullmatch(val) or ".." in val.split("@", 1)[0]:
        raise ApiError("Enter a valid email address (e.g. name@gmail.com)")
    return val

def clean_phone(raw, required=True, label="Phone number"):
    val = (raw or "").strip()
    if not val:
        if required:
            raise ApiError(f"{label} is required (10 digits)")
        return ""
    if not _PHONE_RE.fullmatch(val):
        raise ApiError(f"{label} must be exactly 10 digits (numbers only)")
    return val

def clean_name(raw, label="Name", min_len=2, max_len=120):
    val = " ".join((raw or "").split())
    if len(val) < min_len or not re.search(r"[A-Za-z0-9]", val):
        raise ApiError(f"Enter a valid {label.lower()}")
    return val[:max_len]

def num(v, default=None):
    try:
        d = Decimal(str(v))
        return d if d.is_finite() else default
    except Exception:
        return default

def q2(d):
    return Decimal(d).quantize(Decimal("0.01"), ROUND_HALF_UP)

def f(d):
    return float(d) if d is not None else 0.0

class ApiError(Exception):
    def __init__(self, message, status=400):
        self.message, self.status = message, status

@app.errorhandler(ApiError)
def handle_api_error(e):
    db.session.rollback()
    return jsonify(message=e.message), e.status

@app.errorhandler(500)
def handle_500(e):
    return jsonify(message="Server error"), 500

@app.after_request
def _compress_response(resp):
    mime = resp.mimetype or ""
    is_static_text = (request.path == "/" or request.path.startswith("/static/")) and mime.startswith(
        ("text/", "application/javascript", "image/svg+xml")
    )
    if is_static_text:
        resp.direct_passthrough = False
        if request.path.startswith("/static/") and request.args.get("v"):
            resp.headers["Cache-Control"] = "public, max-age=86400"
        else:
            resp.headers["Cache-Control"] = "no-cache"
    if (
        resp.status_code < 300
        and not resp.direct_passthrough
        and "Content-Encoding" not in resp.headers
        and "gzip" in request.headers.get("Accept-Encoding", "")
        and mime.startswith(("application/json", "text/", "application/javascript", "image/svg+xml"))
    ):
        data = resp.get_data()
        if len(data) > 512:
            resp.set_data(gzip.compress(data, compresslevel=5))
            resp.headers["Content-Encoding"] = "gzip"
            resp.headers["Vary"] = "Accept-Encoding"
    return resp


def _session_user_and_shop():
    """Verify current session still exists in Shop & user tables and belongs to today's IST date."""
    uid, sid = session.get("uid"), session.get("shop_id")
    if not uid or not sid or session.get("login_date") != _today_ist_str():
        return None, None
    try:
        M = shop_models(sid)
        ua = aliased(User)
        row = (
            db.session.query(Shop, M.User, User.id)
            .select_from(Shop)
            .join(M.User, M.User.id == uid)
            .outerjoin(User, (User.id == M.User.global_user_id) & (User.shop_id == Shop.id))
            .filter(Shop.id == sid, db.session.query(ua.id).filter(ua.shop_id == Shop.id).exists())
            .first()
        )
    except (OperationalError, ProgrammingError):
        db.session.rollback()
        return None, None
    if not row:
        return None, None
    shop, su, admin_uid = row
    if su.role == "admin" and not admin_uid:
        return None, None
    return su, shop


def login_required(fn):
    @wraps(fn)
    def w(*a, **k):
        su, _shop = _session_user_and_shop()
        if su is None:
            session.clear()
            raise ApiError("Login required", 401)
        session["role"] = su.role
        session["name"] = su.name
        return fn(*a, **k)
    return w

def admin_required(fn):
    @wraps(fn)
    @login_required
    def w(*a, **k):
        if session.get("role") != "admin":
            raise ApiError("Admin only", 403)
        return fn(*a, **k)
    return w

def current_shop_id():
    return session["shop_id"]

def run_tx(fn, retries=4):
    """Execute a DB transaction with automatic retry on transient lock errors."""
    for attempt in range(retries):
        try:
            return fn()
        except OperationalError as err:
            db.session.rollback()
            msg = str(err).lower()
            if ("locked" in msg or "deadlock" in msg) and attempt < retries - 1:
                time.sleep(0.05 * (attempt + 1))
                continue
            raise

def next_seq(shop_id, col):
    Shop.query.filter_by(id=shop_id).update({col: col + 1}, synchronize_session=False)
    return db.session.query(col).filter_by(id=shop_id).scalar()


# ---------- global models & per-shop dynamic tables ----------
class Shop(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    db_key = db.Column(db.String(64), default="", nullable=False)
    owner_name = db.Column(db.String(100), default="", nullable=False)
    owner_email = db.Column(db.String(120), default="", nullable=False)
    admin_user_id = db.Column(db.Integer, nullable=True)
    address = db.Column(db.String(255), default="")
    phone = db.Column(db.String(20), default="")
    bill_seq = db.Column(db.Integer, default=0, nullable=False)
    purchase_seq = db.Column(db.Integer, default=0, nullable=False)
    return_seq = db.Column(db.Integer, default=0, nullable=False)
    created_at = db.Column(db.DateTime, default=now_ist)

    def to_dict(self):
        return dict(
            id=self.id, name=self.name, dbKey=self.db_key,
            ownerName=self.owner_name, ownerEmail=self.owner_email, adminUserId=self.admin_user_id,
            address=self.address, phone=self.phone,
            createdAt=self.created_at.strftime("%d %b %Y, %I:%M %p") if self.created_at else "",
        )

class User(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    shop_id = db.Column(db.Integer, db.ForeignKey("shop.id", ondelete="CASCADE"), nullable=False, index=True)
    shop_name = db.Column(db.String(120), default="", nullable=False)
    owner_name = db.Column(db.String(100), default="", nullable=False)
    name = db.Column(db.String(100), nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(10), default="admin")

    def to_dict(self):
        return dict(
            id=self.id, shopId=self.shop_id, shopName=self.shop_name,
            ownerName=self.owner_name, name=self.name, email=self.email, role=self.role,
        )

class VerificationCode(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    channel = db.Column(db.String(10), nullable=False)
    target = db.Column(db.String(120), nullable=False, index=True)
    code_hash = db.Column(db.String(255), nullable=False)
    attempts = db.Column(db.Integer, default=0, nullable=False)
    expires_at = db.Column(db.DateTime, nullable=False)
    created_at = db.Column(db.DateTime, default=now_ist, nullable=False)

class SupportTicket(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    ticket_no = db.Column(db.String(20), unique=True)
    shop_id = db.Column(db.Integer, index=True)
    shop_name = db.Column(db.String(120), default="")
    user_name = db.Column(db.String(100), nullable=False)
    user_email = db.Column(db.String(120), nullable=False)
    phone = db.Column(db.String(20), default="")
    user_role = db.Column(db.String(20), default="guest")
    category = db.Column(db.String(60), default="General")
    subject = db.Column(db.String(150), nullable=False)
    message = db.Column(db.Text, nullable=False)
    page = db.Column(db.String(100), default="")
    photo_id = db.Column(db.String(30), default="", nullable=False)
    photo_name = db.Column(db.String(160), default="", nullable=False)
    photo_mime = db.Column(db.String(40), default="", nullable=False)
    photo_data = db.Column(db.Text, default="", nullable=False)
    delivered = db.Column(db.Boolean, default=False, nullable=False)
    created_at = db.Column(db.DateTime, default=now_ist, index=True)

    def to_dict(self):
        has_photo = bool(self.photo_data)
        pid = (self.photo_id or f"PHO-{self.id:04d}") if has_photo else ""
        return dict(
            id=self.id, ticketNo=self.ticket_no or f"SUP-{self.id:04d}",
            shopName=self.shop_name, userName=self.user_name, userEmail=self.user_email,
            phone=self.phone, userRole=self.user_role, category=self.category,
            subject=self.subject, message=self.message, page=self.page,
            hasPhoto=has_photo, photoId=pid, photoName=self.photo_name if has_photo else "",
            photoUrl=f"/api/support/{self.id}/photo" if has_photo else "",
            delivered=self.delivered, date=self.created_at.strftime("%d %b %Y, %I:%M %p"),
        )


_MODEL_LOCK = threading.RLock()
_SHOP_CACHE = {}

_RESERVED_DB_NAMES = {
    "public", "pg_catalog", "information_schema", "auth", "storage",
    "realtime", "vault", "extensions", "graphql", "graphql_public",
    "supabase_functions", "net", "pgsodium", "shop", "user", "verification_code",
}


def _slugify_shop_db(shop_name):
    slug = re.sub(r"[^a-z0-9]+", "_", (shop_name or "").strip().lower()).strip("_")
    if not slug:
        slug = "shop"
    if slug[0].isdigit():
        slug = f"s_{slug}"
    slug = slug[:40].strip("_") or "shop"
    if slug in _RESERVED_DB_NAMES or slug.startswith("pg_"):
        slug = f"shop_{slug}"[:40].strip("_")
    return slug


def _unique_db_key(shop_name):
    base = _slugify_shop_db(shop_name)
    taken = {r[0] for r in db.session.query(Shop.db_key).all() if r[0]}
    if db.engine.dialect.name in ("postgresql", "mysql"):
        try:
            taken.update(inspect(db.engine).get_schema_names())
        except Exception:
            pass
    candidate = base
    n = 2
    while candidate in taken or candidate in _RESERVED_DB_NAMES:
        suffix = f"_{n}"
        candidate = f"{base[:40 - len(suffix)].strip('_')}{suffix}"
        n += 1
    return candidate


def shop_models(shop_id):
    """Return cached SQLAlchemy models inside the shop's own named schema/prefix."""
    sid = int(shop_id)
    key = (id(db.engine), sid)
    cached = _SHOP_CACHE.get(key)
    if cached is not None:
        return cached

    with _MODEL_LOCK:
        cached = _SHOP_CACHE.get(key)
        if cached is not None:
            return cached

        shop = db.session.get(Shop, sid)
        db_key = (shop.db_key if shop else "") or ""
        dialect = db.engine.dialect.name
        use_schema = bool(db_key) and dialect in ("postgresql", "mysql")

        tables_ready = False
        if use_schema:
            if not re.fullmatch(r"[a-z][a-z0-9_]{0,60}", db_key):
                raise ValueError(f"Invalid shop schema identifier: {db_key}")
            if dialect == "postgresql":
                with db.engine.connect() as conn:
                    cnt = conn.execute(
                        text("SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = :s"),
                        {"s": db_key},
                    ).scalar() or 0
                    tables_ready = cnt >= 14
            if not tables_ready:
                with db.engine.begin() as conn:
                    if dialect == "postgresql":
                        conn.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{db_key}"'))
                    else:
                        conn.execute(text(f"CREATE DATABASE IF NOT EXISTS `{db_key}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"))
            p = ""
            fk_prefix = f"{db_key}."
            ext = {"schema": db_key, "extend_existing": True}
        else:
            p = f"{db_key}_" if db_key else f"shop_{sid}_"
            fk_prefix = p
            ext = {"extend_existing": True}

        ShopUser = type(f"Shop{sid}User", (db.Model,), {
            "__tablename__": f"{p}user",
            "__table_args__": ext,
            "id": db.Column(db.Integer, primary_key=True),
            "global_user_id": db.Column(db.Integer, unique=True, index=True),
            "name": db.Column(db.String(100), nullable=False),
            "email": db.Column(db.String(120), unique=True, nullable=False),
            "password_hash": db.Column(db.String(255), nullable=False),
            "role": db.Column(db.String(10), default="staff"),
            "created_at": db.Column(db.DateTime, default=now_ist),
            "to_dict": lambda self: dict(
                id=self.id, shopId=sid,
                name=self.name, email=self.email, role=self.role,
            ),
        })

        Product = type(f"Shop{sid}Product", (db.Model,), {
            "__tablename__": f"{p}product",
            "__table_args__": ext,
            "id": db.Column(db.Integer, primary_key=True),
            "name": db.Column(db.String(150), nullable=False),
            "sku": db.Column(db.String(60), index=True),
            "price": db.Column(db.Numeric(10, 2), nullable=False),
            "cost_price": db.Column(db.Numeric(10, 2), default=0),
            "stock": db.Column(db.Numeric(10, 3), default=0),
            "unit": db.Column(db.String(15), default="pcs"),
            "gst_percent": db.Column(db.Numeric(5, 2), default=0),
            "low_stock_limit": db.Column(db.Numeric(10, 3), default=5),
            "to_dict": lambda self: dict(
                id=self.id, name=self.name, sku=self.sku or "", price=f(self.price),
                costPrice=f(self.cost_price), stock=f(self.stock), unit=self.unit,
                gstPercent=f(self.gst_percent), lowStockLimit=f(self.low_stock_limit),
            ),
        })

        BillItem = type(f"Shop{sid}BillItem", (db.Model,), {
            "__tablename__": f"{p}bill_item",
            "__table_args__": ext,
            "id": db.Column(db.Integer, primary_key=True),
            "bill_id": db.Column(db.Integer, db.ForeignKey(f"{fk_prefix}bill.id", ondelete="CASCADE"), nullable=False),
            "product_id": db.Column(db.Integer),
            "name": db.Column(db.String(150)),
            "unit": db.Column(db.String(15)),
            "price": db.Column(db.Numeric(10, 2)),
            "qty": db.Column(db.Numeric(10, 3)),
            "gst_percent": db.Column(db.Numeric(5, 2)),
            "amount": db.Column(db.Numeric(10, 2)),
            "to_dict": lambda self: dict(
                name=self.name, unit=self.unit, price=f(self.price), qty=f(self.qty),
                gstPercent=f(self.gst_percent), amount=f(self.amount),
            ),
        })

        Bill = type(f"Shop{sid}Bill", (db.Model,), {
            "__tablename__": f"{p}bill",
            "__table_args__": ext,
            "id": db.Column(db.Integer, primary_key=True),
            "bill_no": db.Column(db.String(20), unique=True),
            "customer_name": db.Column(db.String(100), default=""),
            "customer_phone": db.Column(db.String(20), default=""),
            "subtotal": db.Column(db.Numeric(10, 2)),
            "gst": db.Column(db.Numeric(10, 2)),
            "discount": db.Column(db.Numeric(10, 2), default=0),
            "total": db.Column(db.Numeric(10, 2)),
            "payment_mode": db.Column(db.String(10), default="cash"),
            "cashier": db.Column(db.String(100)),
            "created_at": db.Column(db.DateTime, default=now_ist, index=True),
            "items": db.relationship(BillItem, cascade="all, delete-orphan"),
            "to_dict": lambda self: dict(
                id=self.id, billNo=self.bill_no, billType="sell",
                customerName=self.customer_name, customerPhone=self.customer_phone,
                subtotal=f(self.subtotal), gst=f(self.gst), discount=f(self.discount), total=f(self.total),
                paymentMode=self.payment_mode, cashier=self.cashier,
                date=self.created_at.strftime("%d %b %Y, %I:%M %p"),
                ts=self.created_at.isoformat(),
                items=[i.to_dict() for i in self.items],
            ),
        })

        PurchaseItem = type(f"Shop{sid}PurchaseItem", (db.Model,), {
            "__tablename__": f"{p}purchase_item",
            "__table_args__": ext,
            "id": db.Column(db.Integer, primary_key=True),
            "purchase_id": db.Column(db.Integer, db.ForeignKey(f"{fk_prefix}purchase.id", ondelete="CASCADE"), nullable=False),
            "product_id": db.Column(db.Integer),
            "name": db.Column(db.String(150)),
            "unit": db.Column(db.String(15)),
            "cost_price": db.Column(db.Numeric(10, 2)),
            "qty": db.Column(db.Numeric(10, 3)),
            "gst_percent": db.Column(db.Numeric(5, 2), default=0),
            "amount": db.Column(db.Numeric(10, 2)),
            "to_dict": lambda self: dict(
                name=self.name, unit=self.unit, costPrice=f(self.cost_price), qty=f(self.qty),
                gstPercent=f(self.gst_percent), amount=f(self.amount),
            ),
        })

        Purchase = type(f"Shop{sid}Purchase", (db.Model,), {
            "__tablename__": f"{p}purchase",
            "__table_args__": ext,
            "id": db.Column(db.Integer, primary_key=True),
            "purchase_no": db.Column(db.String(20), unique=True),
            "supplier_name": db.Column(db.String(100), default=""),
            "supplier_phone": db.Column(db.String(20), default=""),
            "supplier_bill_no": db.Column(db.String(40), default=""),
            "subtotal": db.Column(db.Numeric(10, 2)),
            "gst": db.Column(db.Numeric(10, 2), default=0),
            "discount": db.Column(db.Numeric(10, 2), default=0),
            "total": db.Column(db.Numeric(10, 2)),
            "payment_mode": db.Column(db.String(10), default="cash"),
            "buyer": db.Column(db.String(100)),
            "created_at": db.Column(db.DateTime, default=now_ist, index=True),
            "items": db.relationship(PurchaseItem, cascade="all, delete-orphan"),
            "to_dict": lambda self: dict(
                id=self.id, purchaseNo=self.purchase_no, billType="buy",
                supplierName=self.supplier_name, supplierPhone=self.supplier_phone,
                supplierBillNo=self.supplier_bill_no, subtotal=f(self.subtotal),
                gst=f(self.gst), discount=f(self.discount), total=f(self.total),
                paymentMode=self.payment_mode, buyer=self.buyer,
                date=self.created_at.strftime("%d %b %Y, %I:%M %p"),
                ts=self.created_at.isoformat(),
                items=[i.to_dict() for i in self.items],
            ),
        })

        Expense = type(f"Shop{sid}Expense", (db.Model,), {
            "__tablename__": f"{p}expense",
            "__table_args__": ext,
            "id": db.Column(db.Integer, primary_key=True),
            "title": db.Column(db.String(150), nullable=False),
            "category": db.Column(db.String(50), default="general"),
            "amount": db.Column(db.Numeric(10, 2), nullable=False),
            "payment_mode": db.Column(db.String(10), default="cash"),
            "notes": db.Column(db.String(255), default=""),
            "added_by": db.Column(db.String(100)),
            "spent_at": db.Column(db.DateTime, default=now_ist, index=True),
            "to_dict": lambda self: dict(
                id=self.id, title=self.title, category=self.category, amount=f(self.amount),
                paymentMode=self.payment_mode, notes=self.notes, addedBy=self.added_by,
                date=self.spent_at.strftime("%d %b %Y, %I:%M %p"),
            ),
        })

        Customer = type(f"Shop{sid}Customer", (db.Model,), {
            "__tablename__": f"{p}customer",
            "__table_args__": ext,
            "id": db.Column(db.Integer, primary_key=True),
            "name": db.Column(db.String(100), nullable=False),
            "phone": db.Column(db.String(20), unique=True, nullable=False),
            "credit_balance": db.Column(db.Numeric(10, 2), default=0),
            "created_at": db.Column(db.DateTime, default=now_ist),
            "to_dict": lambda self: dict(
                id=self.id, name=self.name, phone=self.phone,
                creditBalance=f(self.credit_balance), date=self.created_at.strftime("%d %b %Y"),
            ),
        })

        CustomerPayment = type(f"Shop{sid}CustomerPayment", (db.Model,), {
            "__tablename__": f"{p}customer_payment",
            "__table_args__": ext,
            "id": db.Column(db.Integer, primary_key=True),
            "customer_id": db.Column(db.Integer, db.ForeignKey(f"{fk_prefix}customer.id", ondelete="CASCADE"), nullable=False),
            "amount": db.Column(db.Numeric(10, 2), nullable=False),
            "payment_mode": db.Column(db.String(10), default="cash"),
            "note": db.Column(db.String(200), default=""),
            "received_by": db.Column(db.String(100)),
            "paid_at": db.Column(db.DateTime, default=now_ist),
            "to_dict": lambda self: dict(
                id=self.id, customerId=self.customer_id, amount=f(self.amount),
                paymentMode=self.payment_mode, note=self.note, receivedBy=self.received_by,
                date=self.paid_at.strftime("%d %b %Y, %I:%M %p"),
            ),
        })

        Supplier = type(f"Shop{sid}Supplier", (db.Model,), {
            "__tablename__": f"{p}supplier",
            "__table_args__": ext,
            "id": db.Column(db.Integer, primary_key=True),
            "name": db.Column(db.String(100), nullable=False),
            "phone": db.Column(db.String(20), unique=True, nullable=False),
            "due_balance": db.Column(db.Numeric(10, 2), default=0),
            "created_at": db.Column(db.DateTime, default=now_ist),
            "to_dict": lambda self: dict(
                id=self.id, name=self.name, phone=self.phone,
                dueBalance=f(self.due_balance), date=self.created_at.strftime("%d %b %Y"),
            ),
        })

        SupplierPayment = type(f"Shop{sid}SupplierPayment", (db.Model,), {
            "__tablename__": f"{p}supplier_payment",
            "__table_args__": ext,
            "id": db.Column(db.Integer, primary_key=True),
            "supplier_id": db.Column(db.Integer, db.ForeignKey(f"{fk_prefix}supplier.id", ondelete="CASCADE"), nullable=False),
            "amount": db.Column(db.Numeric(10, 2), nullable=False),
            "payment_mode": db.Column(db.String(10), default="cash"),
            "note": db.Column(db.String(200), default=""),
            "paid_by": db.Column(db.String(100)),
            "paid_at": db.Column(db.DateTime, default=now_ist),
            "to_dict": lambda self: dict(
                id=self.id, supplierId=self.supplier_id, amount=f(self.amount),
                paymentMode=self.payment_mode, note=self.note, paidBy=self.paid_by,
                date=self.paid_at.strftime("%d %b %Y, %I:%M %p"),
            ),
        })

        BillReturnItem = type(f"Shop{sid}BillReturnItem", (db.Model,), {
            "__tablename__": f"{p}bill_return_item",
            "__table_args__": ext,
            "id": db.Column(db.Integer, primary_key=True),
            "return_id": db.Column(db.Integer, db.ForeignKey(f"{fk_prefix}bill_return.id", ondelete="CASCADE"), nullable=False),
            "product_id": db.Column(db.Integer),
            "name": db.Column(db.String(150)),
            "unit": db.Column(db.String(15)),
            "qty": db.Column(db.Numeric(10, 3)),
            "amount": db.Column(db.Numeric(10, 2)),
            "to_dict": lambda self: dict(name=self.name, unit=self.unit, qty=f(self.qty), amount=f(self.amount)),
        })

        BillReturn = type(f"Shop{sid}BillReturn", (db.Model,), {
            "__tablename__": f"{p}bill_return",
            "__table_args__": ext,
            "id": db.Column(db.Integer, primary_key=True),
            "return_no": db.Column(db.String(20), unique=True),
            "bill_id": db.Column(db.Integer, unique=True, nullable=False),
            "bill_no": db.Column(db.String(20)),
            "customer_name": db.Column(db.String(100), default=""),
            "customer_phone": db.Column(db.String(20), default=""),
            "refund_amount": db.Column(db.Numeric(10, 2)),
            "payment_mode": db.Column(db.String(10), default="cash"),
            "reason": db.Column(db.String(200), default=""),
            "processed_by": db.Column(db.String(100)),
            "created_at": db.Column(db.DateTime, default=now_ist, index=True),
            "items": db.relationship(BillReturnItem, cascade="all, delete-orphan"),
            "to_dict": lambda self: dict(
                id=self.id, returnNo=self.return_no, billId=self.bill_id, billNo=self.bill_no,
                customerName=self.customer_name, customerPhone=self.customer_phone,
                refundAmount=f(self.refund_amount), paymentMode=self.payment_mode,
                reason=self.reason, processedBy=self.processed_by,
                date=self.created_at.strftime("%d %b %Y, %I:%M %p"),
                ts=self.created_at.isoformat(),
                items=[i.to_dict() for i in self.items],
            ),
        })

        StockLog = type(f"Shop{sid}StockLog", (db.Model,), {
            "__tablename__": f"{p}stock_log",
            "__table_args__": ext,
            "id": db.Column(db.Integer, primary_key=True),
            "product_id": db.Column(db.Integer, index=True),
            "product_name": db.Column(db.String(150)),
            "change_qty": db.Column(db.Numeric(10, 3), nullable=False),
            "reason": db.Column(db.String(30), nullable=False),
            "ref_no": db.Column(db.String(30), default=""),
            "user_name": db.Column(db.String(100)),
            "created_at": db.Column(db.DateTime, default=now_ist, index=True),
            "to_dict": lambda self: dict(
                id=self.id, productId=self.product_id, productName=self.product_name,
                changeQty=f(self.change_qty), reason=self.reason, refNo=self.ref_no,
                userName=self.user_name, date=self.created_at.strftime("%d %b %Y, %I:%M %p"),
            ),
        })

        ns = SimpleNamespace(
            User=ShopUser, Product=Product, Bill=Bill, BillItem=BillItem,
            Purchase=Purchase, PurchaseItem=PurchaseItem,
            Expense=Expense, Customer=Customer, CustomerPayment=CustomerPayment,
            Supplier=Supplier, SupplierPayment=SupplierPayment,
            BillReturn=BillReturn, BillReturnItem=BillReturnItem, StockLog=StockLog,
        )
        tables = [cls.__table__ for cls in vars(ns).values()]
        if not tables_ready:
            db.metadata.create_all(bind=db.engine, tables=tables, checkfirst=True)
        _SHOP_CACHE[key] = ns
        return ns


def _sync_shop_user(M, u):
    su = M.User.query.filter(or_(M.User.global_user_id == u.id, M.User.email == u.email)).first()
    if su is None:
        su = M.User(global_user_id=u.id, name=u.name, email=u.email, password_hash=u.password_hash, role=u.role)
        db.session.add(su)
    else:
        su.global_user_id, su.name, su.email, su.password_hash, su.role = (
            u.id, u.name, u.email, u.password_hash, u.role,
        )
    db.session.flush()
    return su


def _email_exists(email):
    if User.query.filter_by(email=email).first():
        return True
    for s in Shop.query.order_by(Shop.id).all():
        if User.query.filter_by(shop_id=s.id).count() == 0:
            continue
        try:
            M = shop_models(s.id)
            if M.User.query.filter_by(email=email).first():
                return True
        except (OperationalError, ProgrammingError):
            db.session.rollback()
            continue
    return False


def delete_shop_completely(shop_id):
    """Remove a shop, its admins, and its entire schema / prefixed tables."""
    sid = int(shop_id)
    shop = db.session.get(Shop, sid)
    db_key = (shop.db_key if shop else "") or ""
    dialect = db.engine.dialect.name

    with _MODEL_LOCK:
        ns = _SHOP_CACHE.pop((id(db.engine), sid), None)
        if ns is not None:
            for cls in vars(ns).values():
                tbl = cls.__table__
                if tbl.key in db.metadata.tables:
                    db.metadata.remove(tbl)

    User.query.filter_by(shop_id=sid).delete()
    db.session.commit()

    with db.engine.begin() as conn:
        if db_key and dialect == "postgresql" and re.fullmatch(r"[a-z][a-z0-9_]{0,60}", db_key):
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{db_key}" CASCADE'))
        elif db_key and dialect == "mysql" and re.fullmatch(r"[a-z][a-z0-9_]{0,60}", db_key):
            conn.execute(text(f"DROP DATABASE IF EXISTS `{db_key}`"))
        prefixes = [f"shop_{sid}_"]
        if db_key and dialect not in ("postgresql", "mysql"):
            prefixes.insert(0, f"{db_key}_")
        tbl_names = [
            "bill_return_item", "bill_return", "supplier_payment", "supplier",
            "customer_payment", "customer", "expense", "purchase_item", "purchase",
            "bill_item", "bill", "stock_log", "product", "user",
        ]
        q = '"' if dialect == "postgresql" else "`"
        for pref in prefixes:
            for t in tbl_names:
                conn.execute(text(f"DROP TABLE IF EXISTS {q}{pref}{t}{q}"))

    db.session.expire_all()
    if db.session.get(Shop, sid) is not None:
        Shop.query.filter_by(id=sid).delete()
        db.session.commit()


def _install_pg_shop_delete_trigger():
    if db.engine.dialect.name != "postgresql":
        return
    db.session.remove()
    with db.engine.connect() as conn:
        fk_ok = conn.execute(text("""
            SELECT EXISTS (
                SELECT 1 FROM pg_constraint c
                JOIN pg_class t ON t.oid = c.conrelid
                JOIN pg_namespace n ON n.oid = t.relnamespace
                WHERE n.nspname = 'public' AND t.relname = 'user'
                  AND c.contype = 'f' AND c.confrelid = 'public.shop'::regclass
                  AND c.confdeltype = 'c'
            )
        """)).scalar()
        trg_count = conn.execute(text("""
            SELECT COUNT(*) FROM pg_trigger t
            JOIN pg_class c ON c.oid = t.tgrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public' AND NOT t.tgisinternal
              AND ((c.relname = 'user' AND t.tgname = 'trg_delete_shop_on_admin_delete')
                OR (c.relname = 'shop' AND t.tgname = 'trg_delete_shop_schema_on_shop_delete'))
        """)).scalar()
        has_helper = conn.execute(text("""
            SELECT EXISTS (
                SELECT 1 FROM pg_proc p
                JOIN pg_namespace n ON n.oid = p.pronamespace
                WHERE n.nspname = 'public' AND p.proname = 'fn_drop_shop_artifacts'
            )
        """)).scalar()
    if fk_ok and trg_count == 2 and has_helper:
        return

    with db.engine.begin() as conn:
        conn.execute(text("SET LOCAL lock_timeout = '5s'"))
        if not fk_ok:
            conn.execute(text("""
                DO $$
                DECLARE
                    con_name TEXT;
                BEGIN
                    SELECT c.conname INTO con_name
                    FROM pg_constraint c
                    JOIN pg_class t ON t.oid = c.conrelid
                    JOIN pg_namespace n ON n.oid = t.relnamespace
                    WHERE n.nspname = 'public' AND t.relname = 'user'
                      AND c.contype = 'f' AND c.confrelid = 'public.shop'::regclass
                    LIMIT 1;
                    IF con_name IS NOT NULL THEN
                        EXECUTE format('ALTER TABLE public."user" DROP CONSTRAINT %I', con_name);
                    END IF;
                    ALTER TABLE public."user"
                        ADD CONSTRAINT user_shop_id_fkey FOREIGN KEY (shop_id) REFERENCES public.shop(id) ON DELETE CASCADE;
                END $$;
            """))
        if trg_count < 2 or not has_helper:
            conn.execute(text("""
                CREATE OR REPLACE FUNCTION public.fn_drop_shop_artifacts(p_shop_id INT, p_db_key TEXT)
                RETURNS VOID AS $$
                DECLARE
                    v_tbl TEXT;
                    v_tables TEXT[] := ARRAY[
                        'bill_return_item', 'bill_return',
                        'supplier_payment', 'supplier',
                        'customer_payment', 'customer',
                        'expense',
                        'purchase_item', 'purchase',
                        'bill_item', 'bill',
                        'stock_log', 'product', 'user'
                    ];
                BEGIN
                    IF p_db_key IS NOT NULL AND p_db_key <> '' AND p_db_key ~ '^[a-z][a-z0-9_]{0,60}$' THEN
                        EXECUTE format('DROP SCHEMA IF EXISTS %I CASCADE', p_db_key);
                    END IF;
                    FOREACH v_tbl IN ARRAY v_tables LOOP
                        EXECUTE format('DROP TABLE IF EXISTS public.%I CASCADE', 'shop_' || p_shop_id || '_' || v_tbl);
                    END LOOP;
                END;
                $$ LANGUAGE plpgsql;

                CREATE OR REPLACE FUNCTION public.fn_delete_shop_on_admin_delete()
                RETURNS TRIGGER AS $$
                DECLARE
                    v_db_key TEXT;
                BEGIN
                    IF NOT EXISTS (SELECT 1 FROM public."user" WHERE shop_id = OLD.shop_id) THEN
                        SELECT db_key INTO v_db_key FROM public.shop WHERE id = OLD.shop_id;
                        IF FOUND THEN
                            PERFORM public.fn_drop_shop_artifacts(OLD.shop_id, v_db_key);
                            DELETE FROM public.shop WHERE id = OLD.shop_id;
                        END IF;
                    END IF;
                    RETURN OLD;
                END;
                $$ LANGUAGE plpgsql;

                CREATE OR REPLACE FUNCTION public.fn_delete_shop_schema_on_shop_delete()
                RETURNS TRIGGER AS $$
                BEGIN
                    IF pg_trigger_depth() = 1 THEN
                        PERFORM public.fn_drop_shop_artifacts(OLD.id, OLD.db_key);
                    END IF;
                    RETURN OLD;
                END;
                $$ LANGUAGE plpgsql;

                DROP TRIGGER IF EXISTS trg_delete_shop_on_admin_delete ON public."user";
                CREATE TRIGGER trg_delete_shop_on_admin_delete
                AFTER DELETE ON public."user"
                FOR EACH ROW
                EXECUTE FUNCTION public.fn_delete_shop_on_admin_delete();

                DROP TRIGGER IF EXISTS trg_delete_shop_schema_on_shop_delete ON public.shop;
                CREATE TRIGGER trg_delete_shop_schema_on_shop_delete
                AFTER DELETE ON public.shop
                FOR EACH ROW
                EXECUTE FUNCTION public.fn_delete_shop_schema_on_shop_delete();
            """))


def _pg_schema_ready():
    if db.engine.dialect.name != "postgresql":
        return False
    try:
        with db.engine.connect() as conn:
            return bool(conn.execute(text("""
                SELECT
                    (SELECT COUNT(DISTINCT table_name) FROM information_schema.tables
                     WHERE table_schema = 'public' AND table_name IN ('shop','user','verification_code','support_ticket')) = 4
                    AND (SELECT COUNT(DISTINCT column_name) FROM information_schema.columns
                         WHERE table_schema = 'public' AND table_name = 'shop'
                           AND column_name IN ('phone','db_key','owner_name','owner_email','admin_user_id')) = 5
                    AND (SELECT COUNT(DISTINCT column_name) FROM information_schema.columns
                         WHERE table_schema = 'public' AND table_name = 'user'
                           AND column_name IN ('shop_id','shop_name','owner_name')) = 3
                    AND (SELECT COUNT(DISTINCT column_name) FROM information_schema.columns
                         WHERE table_schema = 'public' AND table_name = 'support_ticket'
                           AND column_name IN ('photo_id','photo_name','photo_mime','photo_data')) = 4
                    AND (SELECT COUNT(*) FROM pg_trigger t
                         JOIN pg_class c ON c.oid = t.tgrelid
                         JOIN pg_namespace n ON n.oid = c.relnamespace
                         WHERE n.nspname = 'public' AND NOT t.tgisinternal
                           AND ((c.relname = 'user' AND t.tgname = 'trg_delete_shop_on_admin_delete')
                             OR (c.relname = 'shop' AND t.tgname = 'trg_delete_shop_schema_on_shop_delete'))) = 2
                    AND NOT EXISTS (SELECT 1 FROM public.shop s WHERE s.db_key = '' OR s.owner_email = ''
                                    OR NOT EXISTS (SELECT 1 FROM public."user" u WHERE u.shop_id = s.id))
                    AND NOT EXISTS (SELECT 1 FROM public."user" WHERE role = 'staff')
            """)).scalar())
    except Exception:
        return False


def ensure_shop_schema():
    """Create registry tables, keep main user admin-only, and ensure per-shop schemas/users."""
    if _pg_schema_ready():
        return
    db.metadata.create_all(
        bind=db.engine,
        tables=[Shop.__table__, User.__table__, VerificationCode.__table__, SupportTicket.__table__],
        checkfirst=True,
    )
    insp = inspect(db.engine)
    q = '"' if db.engine.dialect.name == "postgresql" else "`"
    if insp.has_table("shop"):
        shop_cols = {c["name"] for c in insp.get_columns("shop")}
        if "phone" not in shop_cols:
            db.session.execute(text(f"ALTER TABLE {q}shop{q} ADD COLUMN phone VARCHAR(20) NOT NULL DEFAULT ''"))
            db.session.commit()
        if "db_key" not in shop_cols:
            db.session.execute(text(f"ALTER TABLE {q}shop{q} ADD COLUMN db_key VARCHAR(64) NOT NULL DEFAULT ''"))
            db.session.commit()
        if "owner_name" not in shop_cols:
            db.session.execute(text(f"ALTER TABLE {q}shop{q} ADD COLUMN owner_name VARCHAR(100) NOT NULL DEFAULT ''"))
            db.session.commit()
        if "owner_email" not in shop_cols:
            db.session.execute(text(f"ALTER TABLE {q}shop{q} ADD COLUMN owner_email VARCHAR(120) NOT NULL DEFAULT ''"))
            db.session.commit()
        if "admin_user_id" not in shop_cols:
            db.session.execute(text(f"ALTER TABLE {q}shop{q} ADD COLUMN admin_user_id INT"))
            db.session.commit()
    if insp.has_table("user"):
        user_cols = {c["name"] for c in insp.get_columns("user")}
        if "shop_id" not in user_cols:
            s = Shop.query.first()
            if not s:
                s_name = os.environ.get("SHOP_NAME", "My Shop")
                s = Shop(name=s_name, db_key=_unique_db_key(s_name), address=os.environ.get("SHOP_ADDRESS", ""), phone="")
                db.session.add(s); db.session.commit()
            db.session.execute(text(f"ALTER TABLE {q}user{q} ADD COLUMN shop_id INT NOT NULL DEFAULT {s.id}"))
            db.session.commit()
        if "shop_name" not in user_cols:
            db.session.execute(text(f"ALTER TABLE {q}user{q} ADD COLUMN shop_name VARCHAR(120) NOT NULL DEFAULT ''"))
            db.session.commit()
        if "owner_name" not in user_cols:
            db.session.execute(text(f"ALTER TABLE {q}user{q} ADD COLUMN owner_name VARCHAR(100) NOT NULL DEFAULT ''"))
            db.session.commit()
    if insp.has_table("support_ticket"):
        sup_cols = {c["name"] for c in insp.get_columns("support_ticket")}
        if "photo_id" not in sup_cols:
            db.session.execute(text(f"ALTER TABLE {q}support_ticket{q} ADD COLUMN photo_id VARCHAR(30) NOT NULL DEFAULT ''"))
            db.session.commit()
        if "photo_name" not in sup_cols:
            db.session.execute(text(f"ALTER TABLE {q}support_ticket{q} ADD COLUMN photo_name VARCHAR(160) NOT NULL DEFAULT ''"))
            db.session.commit()
        if "photo_mime" not in sup_cols:
            db.session.execute(text(f"ALTER TABLE {q}support_ticket{q} ADD COLUMN photo_mime VARCHAR(40) NOT NULL DEFAULT ''"))
            db.session.commit()
        if "photo_data" not in sup_cols:
            db.session.execute(text(f"ALTER TABLE {q}support_ticket{q} ADD COLUMN photo_data TEXT NOT NULL DEFAULT ''"))
            db.session.commit()
    shop_ids = [r[0] for r in db.session.query(Shop.id).order_by(Shop.id).all()]
    db.session.commit()
    for sid in shop_ids:
        s = db.session.get(Shop, sid)
        if s is None:
            db.session.commit()
            continue
        if User.query.filter_by(shop_id=sid).count() == 0:
            delete_shop_completely(sid)
            continue
        if not s.db_key and not insp.has_table(f"shop_{s.id}_product"):
            s.db_key = _unique_db_key(s.name)
        db.session.commit()
        M = shop_models(sid)
        for u in User.query.filter_by(shop_id=sid).order_by(User.id):
            _sync_shop_user(M, u)
        # Main user table keeps only admins; staff live strictly inside each shop's user table
        User.query.filter_by(shop_id=sid, role="staff").delete()
        admins = User.query.filter_by(shop_id=sid).order_by(User.id).all()
        s_cur = db.session.get(Shop, sid)
        primary_admin = admins[0] if admins else None
        primary_owner = next((a.owner_name for a in admins if a.owner_name), primary_admin.name if primary_admin else "")
        if s_cur and primary_admin:
            if not s_cur.owner_name:
                s_cur.owner_name = primary_owner or primary_admin.name
            if not s_cur.owner_email:
                s_cur.owner_email = primary_admin.email
            if not s_cur.admin_user_id:
                s_cur.admin_user_id = primary_admin.id
        for a in admins:
            if not a.shop_name and s_cur:
                a.shop_name = s_cur.name
            if not a.owner_name:
                a.owner_name = primary_owner or a.name
        db.session.commit()
    db.session.remove()
    _install_pg_shop_delete_trigger()

with app.app_context():
    ensure_shop_schema()


# ---------- pages ----------
@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html")

@app.get("/api/health")
def health():
    return jsonify(ok=True)


# ---------- auth & shop ----------
def start_session(su, shop_id):
    session.clear()
    session.permanent = True
    session.update(uid=su.id, shop_id=shop_id, name=su.name, role=su.role, login_date=_today_ist_str())

APP_NAME = "NexaBill"
SUPPORT_EMAIL = (os.environ.get("SUPPORT_EMAIL") or "billingmail11@gmail.com").strip()

@app.get("/api/init")
def init():
    su, shop = _session_user_and_shop()
    if su and shop:
        user = su.to_dict()
    else:
        user = None
        shop = None
        if session:
            session.clear()
    return jsonify(
        user=user,
        needsSetup=db.session.query(User.id).limit(1).first() is None,
        appName=APP_NAME,
        shop=shop.name if shop else APP_NAME,
        address=shop.address if shop else os.environ.get("SHOP_ADDRESS", ""),
        phone=shop.phone if shop else "",
    )

def _create_shop_and_owner(shop_name, shop_address, shop_phone, name, email, pw, require_contact=True):
    shop_name = clean_name(shop_name, "Shop name")
    name = clean_name(name, "Owner name")
    email = clean_email(email)
    shop_phone = clean_phone(shop_phone, required=require_contact, label="Shop phone number")
    pw = clean_password(pw)
    if require_contact and not shop_address:
        raise ApiError("Shop address is required")
    if _email_exists(email):
        raise ApiError("Email already used")
    shop = Shop(
        name=shop_name, db_key=_unique_db_key(shop_name),
        owner_name=name, owner_email=email,
        address=shop_address, phone=shop_phone,
    )
    db.session.add(shop); db.session.flush()
    u = User(
        shop_id=shop.id, shop_name=shop_name, owner_name=name,
        name=name, email=email, password_hash=generate_password_hash(pw), role="admin",
    )
    db.session.add(u); db.session.flush()
    shop.admin_user_id = u.id
    db.session.commit()
    M = shop_models(shop.id)  # create shop-named schema/tables (including per-shop user table)
    su = _sync_shop_user(M, u)
    db.session.commit()
    start_session(su, shop.id)
    return su, shop

@app.post("/api/auth/setup")
def setup():
    if User.query.count():
        raise ApiError("Setup already done. Use Register Shop instead.", 403)
    d = request.get_json(silent=True) or {}
    u, shop = _create_shop_and_owner(
        (d.get("shopName") or os.environ.get("SHOP_NAME", "My Shop")).strip(),
        (d.get("shopAddress") or os.environ.get("SHOP_ADDRESS", "")).strip(),
        (d.get("shopPhone") or "").strip(),
        (d.get("name") or "").strip(),
        (d.get("email") or "").strip().lower(),
        d.get("password") or "",
        require_contact=False,
    )
    return jsonify(user=u.to_dict(), shop=shop.name, address=shop.address, phone=shop.phone)

def _send_email(email, owner_name, subject, text_body, html_body, reply_to=None, attachments=None):
    brevo_key = (os.environ.get("BREVO_API_KEY") or "").strip()
    sender_email = (os.environ.get("SENDER_EMAIL") or os.environ.get("SMTP_USER") or "").strip()
    if brevo_key and sender_email:
        body = {
            "sender": {"name": APP_NAME, "email": sender_email},
            "to": [{"email": email, "name": owner_name}],
            "subject": subject,
            "htmlContent": html_body,
        }
        if reply_to and reply_to[0]:
            body["replyTo"] = {"email": reply_to[0], "name": reply_to[1] or reply_to[0]}
        if attachments:
            body["attachment"] = [{"content": att["b64"], "name": att["name"]} for att in attachments]
        payload = json.dumps(body).encode()
        req = urllib.request.Request(
            "https://api.brevo.com/v3/smtp/email",
            data=payload,
            headers={"api-key": brevo_key, "Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                if resp.status >= 400:
                    raise ApiError("Failed to send email", 502)
        except urllib.error.HTTPError as err:
            raw = err.read().decode("utf-8", errors="replace")
            try:
                msg = json.loads(raw).get("message") or raw
            except Exception:
                msg = raw or str(err)
            raise ApiError(f"Email delivery error: {msg}", 502)
        return True

    smtp_user = (os.environ.get("SMTP_USER") or "").strip()
    smtp_pass = (os.environ.get("SMTP_PASS") or "").strip()
    if smtp_user and smtp_pass:
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = os.environ.get("SMTP_FROM") or f"{APP_NAME} <{smtp_user}>"
        msg["To"] = email
        if reply_to and reply_to[0]:
            msg["Reply-To"] = reply_to[0]
        msg.set_content(text_body)
        msg.add_alternative(html_body, subtype="html")
        for att in (attachments or []):
            maintype, _, subtype = att["mime"].partition("/")
            msg.add_attachment(att["raw"], maintype=maintype or "image", subtype=subtype or "png", filename=att["name"])
        host = os.environ.get("SMTP_HOST", "smtp.gmail.com")
        port = int(os.environ.get("SMTP_PORT", "587"))
        with smtplib.SMTP(host, port, timeout=15) as s:
            s.starttls()
            s.login(smtp_user, smtp_pass)
            s.send_message(msg)
        return True
    return False

def _deliver_email_otp(email, code, shop_name, owner_name):
    subject = f"{APP_NAME} — Verification Code: {code}"
    text_body = (
        f"Hi {owner_name},\n\n"
        f"Use the 6-digit verification code below to verify your email for \"{shop_name}\" on {APP_NAME}:\n\n"
        f"{code}\n\n"
        "This code is valid for 10 minutes.\n"
    )
    html_body = (
        f"""<div style="font-family:system-ui,-apple-system,sans-serif;max-width:480px;margin:auto;padding:24px;border:1px solid #e6dfd4;border-radius:14px;background:#fff;color:#1e1b18">
          <h2 style="margin:0 0 8px;color:#c2410c">{APP_NAME}</h2>
          <p style="margin:0 0 12px">Hi <b>{html.escape(owner_name)}</b>,</p>
          <p style="margin:0 0 16px">Use this verification code to confirm your email for <b>{html.escape(shop_name)}</b>:</p>
          <div style="padding:14px;border-radius:10px;background:#f6f3ed;text-align:center;font-size:28px;font-weight:800;letter-spacing:6px;color:#1e1b18">{html.escape(code)}</div>
          <p style="margin:14px 0 0;font-size:13px;color:#6e675f">Valid for 10 minutes.</p>
        </div>"""
    )
    if _send_email(email, owner_name, subject, text_body, html_body):
        return True
    print(f"[{APP_NAME} OTP EMAIL] {email} ({shop_name}) -> {code}", flush=True)
    return False

def _deliver_welcome_email(email, shop_name, owner_name):
    subject = f"Welcome to {APP_NAME} — Thank you for registering!"
    text_body = (
        f"Hi {owner_name},\n\n"
        f"Thank you for registering \"{shop_name}\" on {APP_NAME}!\n\n"
        "Your shop account is now active. You can start adding products, creating SELL & BUY bills, "
        "managing staff, and tracking customer Udhaar right away.\n\n"
        f"Best regards,\nTeam {APP_NAME}\n"
    )
    html_body = (
        f"""<div style="font-family:system-ui,-apple-system,sans-serif;max-width:480px;margin:auto;padding:24px;border:1px solid #e6dfd4;border-radius:14px;background:#fff;color:#1e1b18">
          <h2 style="margin:0 0 8px;color:#c2410c">{APP_NAME}</h2>
          <p style="margin:0 0 12px">Hi <b>{html.escape(owner_name)}</b>,</p>
          <p style="margin:0 0 12px"><b>Thank you for registering "{html.escape(shop_name)}" on {APP_NAME}!</b></p>
          <p style="margin:0 0 14px;color:#4a443e;line-height:1.5">Your shop workspace and dedicated database tables are now active. You can start adding products, creating SELL &amp; BUY bills, managing staff, and tracking customer Udhaar.</p>
          <div style="padding:10px 14px;border-radius:10px;background:#e6f5f0;color:#0f6b56;font-size:13px;font-weight:600">Account verified &amp; ready to use</div>
        </div>"""
    )
    try:
        if not _send_email(email, owner_name, subject, text_body, html_body):
            print(f"[{APP_NAME} WELCOME EMAIL] {email} ({shop_name})", flush=True)
    except Exception as err:
        print(f"[{APP_NAME} WELCOME EMAIL ERROR] {email}: {err}", flush=True)

@app.post("/api/auth/send-otp")
def send_otp():
    d = request.get_json(silent=True) or {}
    shop_name = clean_name(d.get("shopName"), "Shop name")
    shop_address = (d.get("shopAddress") or "").strip()
    if not shop_address:
        raise ApiError("Shop address is required")
    shop_phone = clean_phone(d.get("shopPhone"), required=True, label="Shop phone number")
    name = clean_name(d.get("name"), "Owner name")
    email = clean_email(d.get("email"))
    pw = clean_password(d.get("password"))
    if _email_exists(email):
        raise ApiError("Email already used")

    now = now_ist()
    recent = VerificationCode.query.filter_by(channel="email", target=email).order_by(VerificationCode.id.desc()).first()
    if recent and recent.created_at > now - timedelta(seconds=60):
        wait_s = max(1, int(60 - (now - recent.created_at).total_seconds()))
        raise ApiError(f"Please wait {wait_s} seconds before requesting a new code", 429)

    code = f"{secrets.randbelow(900000) + 100000}"
    delivered = _deliver_email_otp(email, code, shop_name, name)
    VerificationCode.query.filter_by(channel="email", target=email).delete()
    db.session.add(VerificationCode(
        channel="email", target=email, code_hash=generate_password_hash(code),
        expires_at=now + timedelta(minutes=10), created_at=now,
    ))
    db.session.commit()

    res = dict(ok=True, target=email, delivered=delivered)
    if not delivered:
        res["previewCode"] = code
    return jsonify(res)

@app.post("/api/auth/register-shop")
def register_shop():
    d = request.get_json(silent=True) or {}
    shop_name = (d.get("shopName") or "").strip()
    shop_address = (d.get("shopAddress") or "").strip()
    shop_phone = (d.get("shopPhone") or "").strip()
    name = (d.get("name") or "").strip()
    email = clean_email(d.get("email"))
    pw = d.get("password") or ""
    otp = (d.get("otp") or "").strip()
    if not _OTP_RE.fullmatch(otp):
        raise ApiError("Verification code must be 6 digits")

    vc = VerificationCode.query.filter_by(channel="email", target=email).order_by(VerificationCode.id.desc()).first()
    if not vc or vc.expires_at < now_ist():
        raise ApiError("Verification code expired or not found. Request a new code.")
    if vc.attempts >= 5:
        raise ApiError("Too many wrong attempts. Request a new verification code.")
    if not check_password_hash(vc.code_hash, otp):
        vc.attempts += 1
        db.session.commit()
        raise ApiError("Wrong verification code")

    VerificationCode.query.filter_by(channel="email", target=email).delete()
    u, shop = _create_shop_and_owner(
        shop_name, shop_address, shop_phone, name, email, pw, require_contact=True,
    )
    _deliver_welcome_email(email, shop.name, name)
    return jsonify(user=u.to_dict(), shop=shop.name, dbKey=shop.db_key, address=shop.address, phone=shop.phone), 201

@app.put("/api/shop")
@admin_required
def shop_update():
    d = request.get_json(silent=True) or {}
    name = clean_name(d.get("shopName"), "Shop name")
    address = (d.get("shopAddress") or "").strip()
    if not address:
        raise ApiError("Shop address is required")
    phone = clean_phone(d.get("shopPhone"), required=True, label="Shop phone number")
    shop = db.session.get(Shop, current_shop_id())
    shop.name, shop.address, shop.phone = name, address, phone
    User.query.filter_by(shop_id=shop.id).update({"shop_name": name})
    db.session.commit()
    return jsonify(shop=shop.name, address=shop.address, phone=shop.phone)

@app.post("/api/auth/login")
def login():
    d = request.get_json(silent=True) or {}
    email = clean_email(d.get("email"))
    pw = d.get("password") or ""
    if not pw:
        raise ApiError("Password is required")
    su = None
    shop = None
    admin_row = db.session.query(User, Shop).join(Shop, Shop.id == User.shop_id).filter(User.email == email).first()
    if admin_row:
        admin_u, shop = admin_row
        M = shop_models(shop.id)
        su = M.User.query.filter_by(email=email).first()
        if su is None:
            su = _sync_shop_user(M, admin_u)
            db.session.commit()
    else:
        active_shops = Shop.query.join(User, User.shop_id == Shop.id).distinct().order_by(Shop.id).all()
        for s in active_shops:
            try:
                M = shop_models(s.id)
                cand = M.User.query.filter_by(email=email, role="staff").first()
            except (OperationalError, ProgrammingError):
                db.session.rollback()
                continue
            if cand:
                su, shop = cand, s
                break
    if not su or not shop or not check_password_hash(su.password_hash, pw):
        raise ApiError("Wrong email or password")
    start_session(su, shop.id)
    return jsonify(user=su.to_dict(), shop=shop.name, address=shop.address, phone=shop.phone)

@app.post("/api/auth/logout")
def logout():
    session.clear()
    return jsonify(ok=True)

@app.get("/api/users")
@admin_required
def users_list():
    sid = current_shop_id()
    M = shop_models(sid)
    if M.User.query.count() == 0:
        for u in User.query.filter_by(shop_id=sid).order_by(User.id):
            _sync_shop_user(M, u)
        db.session.commit()
    return jsonify([u.to_dict() for u in M.User.query.order_by(M.User.id)])

@app.post("/api/users")
@admin_required
def users_add():
    d = request.get_json(silent=True) or {}
    name = clean_name(d.get("name"), "Name")
    email = clean_email(d.get("email"))
    pw = clean_password(d.get("password"))
    if _email_exists(email):
        raise ApiError("Email already used")
    sid = current_shop_id()
    role = "admin" if d.get("role") == "admin" else "staff"
    pw_hash = generate_password_hash(pw)
    M = shop_models(sid)
    global_uid = None
    if role == "admin":
        shop = db.session.get(Shop, sid)
        owner_row = User.query.filter_by(shop_id=sid).order_by(User.id).first()
        owner_name = (owner_row.owner_name if owner_row and owner_row.owner_name else name)
        u = User(
            shop_id=sid, shop_name=shop.name if shop else "", owner_name=owner_name,
            name=name, email=email, password_hash=pw_hash, role="admin",
        )
        db.session.add(u); db.session.commit()
        global_uid = u.id
    su = M.User(global_user_id=global_uid, name=name, email=email, password_hash=pw_hash, role=role)
    db.session.add(su); db.session.commit()
    return jsonify(su.to_dict()), 201

@app.delete("/api/users/<int:uid>")
@admin_required
def users_del(uid):
    if uid == session["uid"]:
        raise ApiError("You can't remove yourself")
    sid = current_shop_id()
    M = shop_models(sid)
    su = db.session.get(M.User, uid)
    if su:
        if su.global_user_id:
            User.query.filter_by(id=su.global_user_id, shop_id=sid).delete()
        db.session.delete(su)
        db.session.commit()
    return jsonify(ok=True)


# ---------- support ----------
_ALLOWED_PHOTO_MIMES = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/webp": "webp",
    "image/gif": "gif",
}
_MAX_PHOTO_BYTES = 3 * 1024 * 1024


def _parse_support_photo(raw_data_url, raw_name):
    data_url = (raw_data_url or "").strip()
    if not data_url:
        return "", "", "", None
    m = re.match(r"^data:(image/[a-zA-Z0-9.+-]+);base64,([A-Za-z0-9+/=\r\n]+)$", data_url)
    if not m:
        raise ApiError("Invalid photo format. Please upload a PNG, JPG, WebP, or GIF image.")
    mime = m.group(1).lower()
    if mime not in _ALLOWED_PHOTO_MIMES:
        raise ApiError("Only PNG, JPG, WebP, or GIF photos are supported.")
    b64_clean = re.sub(r"\s+", "", m.group(2))
    try:
        raw_bytes = base64.b64decode(b64_clean, validate=True)
    except Exception:
        raise ApiError("Corrupted image data. Please choose the photo again.")
    if not raw_bytes or len(raw_bytes) > _MAX_PHOTO_BYTES:
        raise ApiError("Photo size must be under 3 MB.")
    norm_mime = "image/jpeg" if mime == "image/jpg" else mime
    ext = _ALLOWED_PHOTO_MIMES[mime]
    safe_base = re.sub(r"[^A-Za-z0-9._-]+", "_", (raw_name or "").strip()).strip("._") or f"screenshot.{ext}"
    if "." not in safe_base:
        safe_base = f"{safe_base}.{ext}"
    safe_name = safe_base[:150]
    norm_b64 = base64.b64encode(raw_bytes).decode("ascii")
    return safe_name, norm_mime, norm_b64, dict(name=safe_name, mime=norm_mime, b64=norm_b64, raw=raw_bytes)


@app.get("/api/support")
@login_required
def support_list():
    rows = SupportTicket.query.filter_by(shop_id=current_shop_id()).order_by(SupportTicket.id.desc()).limit(25).all()
    return jsonify([r.to_dict() for r in rows])


@app.get("/api/support/<int:tid>/photo")
@login_required
def support_photo(tid):
    t = SupportTicket.query.filter_by(id=tid, shop_id=current_shop_id()).first_or_404()
    if not t.photo_data:
        raise ApiError("No photo attached", 404)
    raw = base64.b64decode(t.photo_data)
    return Response(raw, mimetype=t.photo_mime or "image/jpeg",
                    headers={"Cache-Control": "private, max-age=3600"})


@app.post("/api/support")
def support_create():
    d = request.get_json(silent=True) or {}
    su, shop = _session_user_and_shop()
    name = clean_name(d.get("name") or (su.name if su else ""), "Name")
    email = clean_email(d.get("email") or (su.email if su else ""))
    phone = clean_phone(d.get("phone") if "phone" in d else (shop.phone if shop else ""), required=False, label="Phone number")
    category = (d.get("category") or "Bug / Error").strip()[:60]
    subject = (d.get("subject") or "").strip()[:150]
    message = (d.get("message") or "").strip()
    page = (d.get("page") or "").strip()[:100]

    if not category or not subject or len(message) < 5:
        raise ApiError("Category, subject, and issue details (min 5 characters) are required")

    photo_name, photo_mime, photo_b64, photo_att = _parse_support_photo(d.get("photoData"), d.get("photoName"))

    t = SupportTicket(
        shop_id=shop.id if shop else None,
        shop_name=shop.name if shop else "",
        user_name=name,
        user_email=email,
        phone=phone,
        user_role=su.role if su else "guest",
        category=category,
        subject=subject,
        message=message,
        page=page,
        photo_name=photo_name,
        photo_mime=photo_mime,
        photo_data=photo_b64,
    )
    db.session.add(t); db.session.flush()
    t.ticket_no = f"SUP-{t.id:04d}"
    if photo_b64:
        t.photo_id = f"PHO-{t.id:04d}"
        if photo_att:
            photo_att["name"] = f"{t.photo_id}_{photo_name}"

    shop_line = f"{shop.name} (ID #{shop.id}, DB: {shop.db_key or f'shop_{shop.id}'})" if shop else "Not signed in (Guest)"
    mail_subject = f"[{APP_NAME} Support · {t.ticket_no}{f' · {t.photo_id}' if t.photo_id else ''}] {category}: {subject}"
    photo_line = f"Photo ID: {t.photo_id} ({photo_name})\n" if t.photo_id else ""
    text_body = (
        f"Support Ticket: {t.ticket_no}\n"
        f"{photo_line}"
        f"Complaint Category: {category}\n"
        f"Complaint Subject: {subject}\n"
        f"Reporter: {name} <{email}>\n"
        f"Phone: {phone or '-'}\n"
        f"Role: {t.user_role}\n"
        f"Shop: {shop_line}\n"
        f"Page: {page or '-'}\n\n"
        f"Complaint Details:\n{message}\n"
    )
    photo_row_html = (
        f'<tr><td style="padding:4px 0;color:#6e675f">Photo ID</td><td><b>{html.escape(t.photo_id)}</b> · {html.escape(photo_name)} (attached)</td></tr>'
        if t.photo_id else ""
    )
    html_body = f"""<div style="font-family:system-ui,-apple-system,sans-serif;max-width:560px;margin:auto;padding:24px;border:1px solid #e6dfd4;border-radius:14px;background:#fff;color:#1e1b18">
      <h2 style="margin:0 0 6px;color:#c2410c">{APP_NAME} Support · {html.escape(t.ticket_no)}{f' · {html.escape(t.photo_id)}' if t.photo_id else ''}</h2>
      <p style="margin:0 0 14px;font-size:13px;color:#6e675f"><b>{html.escape(category)}</b> — {html.escape(subject)}</p>
      <table style="width:100%;border-collapse:collapse;font-size:13px;margin-bottom:14px">
        <tr><td style="padding:4px 0;color:#6e675f;width:120px">Reporter</td><td><b>{html.escape(name)}</b> &lt;{html.escape(email)}&gt;</td></tr>
        <tr><td style="padding:4px 0;color:#6e675f">Phone</td><td>{html.escape(phone or '-')}</td></tr>
        <tr><td style="padding:4px 0;color:#6e675f">Role</td><td>{html.escape(t.user_role)}</td></tr>
        <tr><td style="padding:4px 0;color:#6e675f">Shop</td><td>{html.escape(shop_line)}</td></tr>
        <tr><td style="padding:4px 0;color:#6e675f">Page</td><td>{html.escape(page or '-')}</td></tr>
        <tr><td style="padding:4px 0;color:#6e675f">Complaint</td><td><b>{html.escape(category)}</b> — {html.escape(subject)}</td></tr>
        {photo_row_html}
      </table>
      <div style="font-size:12px;font-weight:700;color:#6e675f;text-transform:uppercase;margin-bottom:6px">Complaint Details</div>
      <div style="padding:14px;border-radius:10px;background:#f6f3ed;white-space:pre-wrap;line-height:1.5">{html.escape(message)}</div>
    </div>"""

    delivered = False
    ack_delivered = False
    try:
        delivered = _send_email(
            SUPPORT_EMAIL, f"{APP_NAME} Support", mail_subject, text_body, html_body,
            reply_to=(email, name), attachments=[photo_att] if photo_att else None,
        )
        if not delivered:
            print(f"[{APP_NAME} SUPPORT REPORT -> {SUPPORT_EMAIL}] {t.ticket_no} | {t.photo_id or 'NO-PHOTO'} | {email}: {subject}", flush=True)
    except Exception as err:
        print(f"[{APP_NAME} SUPPORT EMAIL ERROR] {t.ticket_no}: {getattr(err, 'message', err)}", flush=True)

    ack_subject = f"{APP_NAME} Support — Ticket {t.ticket_no} Received"
    ack_text = (
        f"Hi {name},\n\n"
        f"We have received your support report on {APP_NAME}.\n\n"
        f"Ticket Number: {t.ticket_no}\n"
        f"{f'Photo ID: {t.photo_id}\n' if t.photo_id else ''}"
        f"Category: {category}\n"
        f"Subject: {subject}\n\n"
        "Our support team will review your issue and get back to you on this email.\n\n"
        f"Best regards,\nTeam {APP_NAME}\n"
    )
    ack_html = f"""<div style="font-family:system-ui,-apple-system,sans-serif;max-width:500px;margin:auto;padding:24px;border:1px solid #e6dfd4;border-radius:14px;background:#fff;color:#1e1b18">
      <h2 style="margin:0 0 8px;color:#c2410c">{APP_NAME} Support</h2>
      <p style="margin:0 0 12px">Hi <b>{html.escape(name)}</b>,</p>
      <p style="margin:0 0 14px">Thank you for contacting {APP_NAME} Support. Your issue report has been received.</p>
      <div style="padding:12px 14px;border-radius:10px;background:#f6f3ed;text-align:center;margin-bottom:14px">
        <div style="font-size:11px;text-transform:uppercase;letter-spacing:0.06em;color:#6e675f;font-weight:700">Your Ticket Number</div>
        <div style="font-size:24px;font-weight:800;color:#1e1b18;margin-top:2px">{html.escape(t.ticket_no)}</div>
        {f'<div style="font-size:12px;font-weight:700;color:#0f6b56;margin-top:4px">Photo ID: {html.escape(t.photo_id)}</div>' if t.photo_id else ''}
      </div>
      <p style="margin:0 0 6px;font-size:13px"><b>Category:</b> {html.escape(category)}</p>
      <p style="margin:0 0 14px;font-size:13px"><b>Subject:</b> {html.escape(subject)}</p>
      <p style="margin:0;font-size:13px;color:#6e675f">Please keep your ticket number <b>{html.escape(t.ticket_no)}</b> for reference. Our team will reply to you shortly.</p>
    </div>"""
    try:
        ack_delivered = _send_email(email, name, ack_subject, ack_text, ack_html)
        if not ack_delivered:
            print(f"[{APP_NAME} SUPPORT TICKET ACK -> {email}] {t.ticket_no}", flush=True)
    except Exception as err:
        print(f"[{APP_NAME} SUPPORT ACK ERROR] {t.ticket_no}: {getattr(err, 'message', err)}", flush=True)

    t.delivered = delivered
    db.session.commit()
    return jsonify(ticket=t.to_dict(), delivered=delivered, ackDelivered=ack_delivered), 201


# ---------- products ----------
def log_stock(M, pid, pname, delta, reason, ref=""):
    db.session.add(M.StockLog(product_id=pid, product_name=pname, change_qty=delta,
                              reason=reason, ref_no=ref, user_name=session.get("name", "")))

def fill_product(p, d):
    name = (d.get("name") or "").strip()
    sku = (d.get("sku") or "").strip()
    unit = (d.get("unit") or "").strip()
    price = num(d.get("price"))
    cost_price = num(d.get("costPrice"))
    stock = num(d.get("stock"))
    gst_percent = num(d.get("gstPercent"))
    low_stock_limit = num(d.get("lowStockLimit"))
    if not name or not sku or not unit:
        raise ApiError("Product name, barcode/code, and unit are required")
    if None in (price, cost_price, stock, gst_percent, low_stock_limit):
        raise ApiError("All product fields are required")
    if min(price, cost_price, stock, gst_percent, low_stock_limit) < 0 or gst_percent > 100:
        raise ApiError("Numbers can't be negative and GST can't be above 100")
    p.name, p.sku, p.unit = name, sku, unit
    p.price, p.cost_price, p.stock = price, cost_price, stock
    p.gst_percent, p.low_stock_limit = gst_percent, low_stock_limit

@app.get("/api/products")
@login_required
def products_list():
    M = shop_models(current_shop_id())
    s = (request.args.get("search") or "").strip()
    qry = M.Product.query
    if s:
        qry = qry.filter(or_(M.Product.name.ilike(f"%{s}%"), M.Product.sku.ilike(f"%{s}%")))
    return jsonify([p.to_dict() for p in qry.order_by(M.Product.name).limit(2000)])

@app.post("/api/products")
@admin_required
def products_add():
    M = shop_models(current_shop_id())
    p = M.Product(); fill_product(p, request.get_json(silent=True) or {})
    db.session.add(p); db.session.flush()
    if p.stock > 0:
        log_stock(M, p.id, p.name, p.stock, "initial", f"PRD-{p.id}")
    db.session.commit()
    return jsonify(p.to_dict()), 201


@app.post("/api/products/bulk")
@admin_required
def products_bulk_add():
    M = shop_models(current_shop_id())
    d = request.get_json(silent=True) or {}
    rows = d.get("items") or []
    if not isinstance(rows, list) or not rows:
        raise ApiError("Provide at least one product row")
    if len(rows) > 1000:
        raise ApiError("Maximum 1000 products per bulk upload")

    def _do():
        created = []
        base_seq = (db.session.query(func.max(M.Product.id)).scalar() or 0) + 1
        for idx, raw in enumerate(rows, start=1):
            if not isinstance(raw, dict):
                raise ApiError(f"Row {idx}: invalid product row")
            item = dict(raw)
            if not (item.get("sku") or "").strip():
                item["sku"] = f"SKU-{base_seq + idx - 1:04d}"
            if not (item.get("unit") or "").strip():
                item["unit"] = "pcs"
            for k, dv in (("costPrice", 0), ("stock", 0), ("gstPercent", 0), ("lowStockLimit", 5)):
                if item.get(k) in (None, ""):
                    item[k] = dv
            p = M.Product()
            try:
                fill_product(p, item)
            except ApiError as err:
                db.session.rollback()
                raise ApiError(f"Row {idx}: {err.message}")
            db.session.add(p)
            created.append(p)
        db.session.flush()
        for p in created:
            if p.stock > 0:
                log_stock(M, p.id, p.name, p.stock, "initial", f"PRD-{p.id}")
        db.session.commit()
        return dict(ok=True, count=len(created), items=[p.to_dict() for p in created[:20]])

    return jsonify(run_tx(_do)), 201

@app.put("/api/products/<int:pid>")
@admin_required
def products_edit(pid):
    M = shop_models(current_shop_id())
    p = M.Product.query.filter_by(id=pid).first_or_404()
    old_stock = p.stock or Decimal(0)
    fill_product(p, request.get_json(silent=True) or {})
    diff = p.stock - old_stock
    if diff != 0:
        log_stock(M, p.id, p.name, diff, "adjust", f"PRD-{p.id}")
    db.session.commit()
    return jsonify(p.to_dict())

def _restock_product_for_shop(sid, pid, qty_raw):
    M = shop_models(sid)
    qty = num(qty_raw)
    if qty is None or qty <= 0:
        raise ApiError("Enter a quantity above 0")
    p = M.Product.query.filter_by(id=pid).first_or_404()
    M.Product.query.filter_by(id=pid).update({M.Product.stock: M.Product.stock + qty}, synchronize_session=False)
    log_stock(M, p.id, p.name, qty, "restock", f"PRD-{p.id}")
    db.session.commit()
    db.session.refresh(p)
    return p.to_dict()

@app.post("/api/products/<int:pid>/restock")
@admin_required
def products_restock(pid):
    d = request.get_json(silent=True) or {}
    return jsonify(_restock_product_for_shop(current_shop_id(), pid, d.get("qty")))

@app.delete("/api/products/<int:pid>")
@admin_required
def products_del(pid):
    M = shop_models(current_shop_id())
    M.Product.query.filter_by(id=pid).delete(); db.session.commit()
    return jsonify(ok=True)


# ---------- bills ----------
def _create_bill_for_shop(sid, d, cashier_name):
    M = shop_models(sid)
    cname = clean_name(d.get("customerName"), "Customer name")
    cphone = clean_phone(d.get("customerPhone"), required=True, label="Customer phone")
    disc_val = num(d.get("discount", 0))
    if disc_val is None or disc_val < 0:
        raise ApiError("Discount is required (enter 0 if none)")
    want = {}
    try:
        for i in d.get("items") or []:
            qty = num(i.get("qty"))
            if qty is None or qty <= 0:
                raise ApiError("Quantity must be above 0")
            pid = int(i.get("productId"))
            want[pid] = want.get(pid, Decimal(0)) + qty
    except (TypeError, ValueError):
        raise ApiError("Invalid item")
    if not want:
        raise ApiError("Add at least one item")
    mode = d.get("paymentMode") if d.get("paymentMode") in ("cash", "upi", "card", "credit") else "cash"

    def _do():
        products = {p.id: p for p in M.Product.query.filter(M.Product.id.in_(list(want))).all()}
        if len(products) != len(want):
            raise ApiError("Some product no longer exists")
        try:
            items = []
            for pid, qty in sorted(want.items()):
                p = products[pid]
                n = M.Product.query.filter(M.Product.id == pid, M.Product.stock >= qty) \
                    .update({M.Product.stock: M.Product.stock - qty}, synchronize_session=False)
                if n != 1:
                    raise ApiError(f"Not enough stock for {p.name}")
                items.append(M.BillItem(product_id=pid, name=p.name, unit=p.unit, price=p.price, qty=qty,
                                        gst_percent=p.gst_percent or 0, amount=q2(p.price * qty)))
            seq = next_seq(sid, Shop.bill_seq)
            subtotal = q2(sum((i.amount for i in items), Decimal(0)))
            gst = q2(sum((i.amount * i.gst_percent / 100 for i in items), Decimal(0)))
            disc = q2(min(disc_val, subtotal + gst))
            bill = M.Bill(bill_no=f"INV-{seq:05d}", customer_name=cname, customer_phone=cphone,
                          subtotal=subtotal, gst=gst, discount=disc, total=q2(subtotal + gst - disc),
                          payment_mode=mode, cashier=cashier_name, items=items)
            db.session.add(bill); db.session.flush()
            for it in items:
                log_stock(M, it.product_id, it.name, -it.qty, "sale", bill.bill_no)
            if mode == "credit":
                cust = M.Customer.query.filter_by(phone=cphone).first()
                if not cust:
                    cust = M.Customer(name=cname, phone=cphone, credit_balance=bill.total)
                    db.session.add(cust)
                else:
                    cust.name = cname
                    cust.credit_balance = (cust.credit_balance or Decimal(0)) + bill.total
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise
        res = bill.to_dict()
        res["returned"] = False
        return res

    return run_tx(_do)

@app.post("/api/bills")
@login_required
def bills_create():
    d = request.get_json(silent=True) or {}
    return jsonify(_create_bill_for_shop(current_shop_id(), d, session["name"])), 201

def apply_date_filter(qry, col, args):
    try:
        if args.get("from"):
            qry = qry.filter(col >= datetime.strptime(args["from"], "%Y-%m-%d"))
        if args.get("to"):
            qry = qry.filter(col < datetime.strptime(args["to"], "%Y-%m-%d") + timedelta(days=1))
    except ValueError:
        raise ApiError("Invalid date")
    return qry

@app.get("/api/bills")
@login_required
def bills_list():
    M = shop_models(current_shop_id())
    a = request.args
    qry = apply_date_filter(M.Bill.query, M.Bill.created_at, a)
    s = (a.get("search") or "").strip()
    if s:
        like = f"%{s}%"
        qry = qry.filter(or_(M.Bill.bill_no.ilike(like), M.Bill.customer_name.ilike(like), M.Bill.customer_phone.ilike(like)))
    rows = qry.options(selectinload(M.Bill.items)).order_by(M.Bill.id.desc()).limit(200).all()
    ret_ids = {r[0] for r in db.session.query(M.BillReturn.bill_id).filter(M.BillReturn.bill_id.in_([b.id for b in rows])).all()} if rows else set()
    out = []
    for b in rows:
        d = b.to_dict()
        d["returned"] = b.id in ret_ids
        out.append(d)
    return jsonify(out)

@app.post("/api/bills/<int:bid>/return")
@admin_required
def bills_return(bid):
    sid = current_shop_id()
    M = shop_models(sid)
    d = request.get_json(silent=True) or {}
    reason = (d.get("reason") or "").strip()
    if not reason:
        raise ApiError("Return reason is required")
    user_name = session["name"]

    def _do():
        bill = M.Bill.query.filter_by(id=bid).first_or_404()
        if M.BillReturn.query.filter_by(bill_id=bid).first():
            raise ApiError("This bill is already returned")
        mode = d.get("paymentMode") if d.get("paymentMode") in ("cash", "upi", "card", "credit") else bill.payment_mode
        try:
            seq = next_seq(sid, Shop.return_seq)
            ret_items = []
            restored_pids = set()
            for it in sorted(bill.items, key=lambda x: x.product_id or 0):
                if it.product_id:
                    updated = M.Product.query.filter_by(id=it.product_id).update({M.Product.stock: M.Product.stock + it.qty}, synchronize_session=False)
                    if updated == 1:
                        restored_pids.add(it.product_id)
                ret_items.append(M.BillReturnItem(product_id=it.product_id, name=it.name, unit=it.unit, qty=it.qty, amount=it.amount))
            ret = M.BillReturn(return_no=f"RET-{seq:05d}", bill_id=bill.id, bill_no=bill.bill_no,
                               customer_name=bill.customer_name, customer_phone=bill.customer_phone,
                               refund_amount=bill.total, payment_mode=mode, reason=reason,
                               processed_by=user_name, items=ret_items)
            db.session.add(ret); db.session.flush()
            for it in ret_items:
                if it.product_id in restored_pids:
                    log_stock(M, it.product_id, it.name, it.qty, "return", ret.return_no)
            if bill.payment_mode == "credit" and bill.customer_phone:
                cust = M.Customer.query.filter_by(phone=bill.customer_phone).first()
                if cust:
                    cust.credit_balance = max(Decimal(0), (cust.credit_balance or Decimal(0)) - bill.total)
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise
        return ret.to_dict()

    return jsonify(run_tx(_do)), 201

@app.get("/api/returns")
@admin_required
def returns_list():
    M = shop_models(current_shop_id())
    return jsonify([r.to_dict() for r in M.BillReturn.query.options(selectinload(M.BillReturn.items)).order_by(M.BillReturn.id.desc()).limit(200)])


# ---------- purchases (buying) ----------
@app.post("/api/purchases")
@admin_required
def purchases_create():
    sid = current_shop_id()
    M = shop_models(sid)
    d = request.get_json(silent=True) or {}
    sname = clean_name(d.get("supplierName"), "Supplier name")
    sphone = clean_phone(d.get("supplierPhone"), required=True, label="Supplier phone")
    sbill = (d.get("supplierBillNo") or "").strip()
    if not sbill:
        raise ApiError("Supplier bill number is required")
    disc_val = num(d.get("discount"))
    if disc_val is None or disc_val < 0:
        raise ApiError("Discount is required (enter 0 if none)")
    rows = []
    pids = set()
    try:
        for i in d.get("items") or []:
            qty = num(i.get("qty"))
            cost = num(i.get("costPrice"))
            gst_pct = num(i.get("gstPercent"))
            if qty is None or qty <= 0:
                raise ApiError("Quantity must be above 0")
            if cost is None or cost < 0 or gst_pct is None or gst_pct < 0 or gst_pct > 100:
                raise ApiError("Invalid buying price or GST %")
            pid = int(i.get("productId"))
            pids.add(pid)
            rows.append((pid, qty, q2(cost), gst_pct))
    except (TypeError, ValueError):
        raise ApiError("Invalid purchase item")
    if not rows:
        raise ApiError("Add at least one item")
    mode = d.get("paymentMode") if d.get("paymentMode") in ("cash", "upi", "card", "credit") else "cash"
    buyer_name = session["name"]

    def _do():
        products = {p.id: p for p in M.Product.query.filter(M.Product.id.in_(list(pids))).all()}
        if len(products) != len(pids):
            raise ApiError("Some product no longer exists")
        try:
            seq = next_seq(sid, Shop.purchase_seq)
            items = []
            stock_add = {}
            latest_cost = {}
            for pid, qty, cost, gst_pct in rows:
                p = products[pid]
                stock_add[pid] = stock_add.get(pid, Decimal(0)) + qty
                if cost > 0:
                    latest_cost[pid] = cost
                items.append(M.PurchaseItem(product_id=pid, name=p.name, unit=p.unit, cost_price=cost, qty=qty,
                                            gst_percent=gst_pct, amount=q2(cost * qty)))
            for pid, qty in sorted(stock_add.items()):
                upd = {M.Product.stock: M.Product.stock + qty}
                if pid in latest_cost:
                    upd[M.Product.cost_price] = latest_cost[pid]
                M.Product.query.filter_by(id=pid).update(upd, synchronize_session=False)

            subtotal = q2(sum((i.amount for i in items), Decimal(0)))
            gst = q2(sum((i.amount * i.gst_percent / 100 for i in items), Decimal(0)))
            disc = q2(min(disc_val, subtotal + gst))
            purchase = M.Purchase(purchase_no=f"PUR-{seq:05d}", supplier_name=sname,
                                  supplier_phone=sphone, supplier_bill_no=sbill,
                                  subtotal=subtotal, gst=gst, discount=disc, total=q2(subtotal + gst - disc),
                                  payment_mode=mode, buyer=buyer_name, items=items)
            db.session.add(purchase); db.session.flush()
            for it in items:
                log_stock(M, it.product_id, it.name, it.qty, "purchase", purchase.purchase_no)
            if mode == "credit":
                sup = M.Supplier.query.filter_by(phone=sphone).first()
                if not sup:
                    sup = M.Supplier(name=sname, phone=sphone, due_balance=purchase.total)
                    db.session.add(sup)
                else:
                    sup.name = sname
                    sup.due_balance = (sup.due_balance or Decimal(0)) + purchase.total
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise
        return purchase.to_dict()

    return jsonify(run_tx(_do)), 201

@app.get("/api/purchases")
@admin_required
def purchases_list():
    M = shop_models(current_shop_id())
    a = request.args
    qry = apply_date_filter(M.Purchase.query, M.Purchase.created_at, a)
    s = (a.get("search") or "").strip()
    if s:
        like = f"%{s}%"
        qry = qry.filter(or_(M.Purchase.purchase_no.ilike(like), M.Purchase.supplier_name.ilike(like),
                             M.Purchase.supplier_phone.ilike(like), M.Purchase.supplier_bill_no.ilike(like)))
    return jsonify([p.to_dict() for p in qry.options(selectinload(M.Purchase.items)).order_by(M.Purchase.id.desc()).limit(200)])


# ---------- expenses ----------
@app.get("/api/expenses")
@admin_required
def expenses_list():
    M = shop_models(current_shop_id())
    a = request.args
    qry = apply_date_filter(M.Expense.query, M.Expense.spent_at, a)
    s = (a.get("search") or "").strip()
    if s:
        like = f"%{s}%"
        qry = qry.filter(or_(M.Expense.title.ilike(like), M.Expense.category.ilike(like), M.Expense.notes.ilike(like)))
    return jsonify([e.to_dict() for e in qry.order_by(M.Expense.id.desc()).limit(200)])

def _create_expense_for_shop(sid, d, added_by):
    M = shop_models(sid)
    title = (d.get("title") or "").strip()
    cat = (d.get("category") or "").strip()
    notes = (d.get("notes") or "").strip()
    amt = num(d.get("amount"))
    if not title or not cat or not notes:
        raise ApiError("Title, category, and notes are required")
    if amt is None or amt <= 0:
        raise ApiError("Enter an amount above 0")
    mode = d.get("paymentMode") if d.get("paymentMode") in ("cash", "upi", "card") else "cash"
    e = M.Expense(title=title, category=cat, amount=q2(amt), payment_mode=mode, notes=notes, added_by=added_by)
    db.session.add(e); db.session.commit()
    return e.to_dict()

@app.post("/api/expenses")
@admin_required
def expenses_add():
    d = request.get_json(silent=True) or {}
    return jsonify(_create_expense_for_shop(current_shop_id(), d, session["name"])), 201

@app.delete("/api/expenses/<int:eid>")
@admin_required
def expenses_del(eid):
    M = shop_models(current_shop_id())
    M.Expense.query.filter_by(id=eid).delete(); db.session.commit()
    return jsonify(ok=True)


# ---------- customers (udhaar) ----------
@app.get("/api/customers")
@login_required
def customers_list():
    M = shop_models(current_shop_id())
    s = (request.args.get("search") or "").strip()
    qry = M.Customer.query
    if s:
        like = f"%{s}%"
        qry = qry.filter(or_(M.Customer.name.ilike(like), M.Customer.phone.ilike(like)))
    return jsonify([c.to_dict() for c in qry.order_by(M.Customer.credit_balance.desc(), M.Customer.name).limit(500)])

@app.post("/api/customers")
@login_required
def customers_add():
    M = shop_models(current_shop_id())
    d = request.get_json(silent=True) or {}
    name = clean_name(d.get("name"), "Customer name")
    phone = clean_phone(d.get("phone"), required=True, label="Customer phone")
    bal = num(d.get("creditBalance"))
    if bal is None or bal < 0:
        raise ApiError("Opening balance (0 or more) is required")
    if M.Customer.query.filter_by(phone=phone).first():
        raise ApiError("Customer with this phone already exists")
    c = M.Customer(name=name, phone=phone, credit_balance=q2(bal))
    db.session.add(c); db.session.commit()
    return jsonify(c.to_dict()), 201

@app.get("/api/customers/<int:cid>/payments")
@login_required
def customer_payments_list(cid):
    M = shop_models(current_shop_id())
    M.Customer.query.filter_by(id=cid).first_or_404()
    rows = M.CustomerPayment.query.filter_by(customer_id=cid).order_by(M.CustomerPayment.id.desc()).limit(50).all()
    return jsonify([p.to_dict() for p in rows])

@app.post("/api/customers/<int:cid>/pay")
@login_required
def customer_pay(cid):
    M = shop_models(current_shop_id())
    d = request.get_json(silent=True) or {}
    amt = num(d.get("amount"))
    note = (d.get("note") or "").strip()
    if amt is None or amt <= 0 or not note:
        raise ApiError("Payment amount (> 0) and note are required")
    amt = q2(amt)
    mode = d.get("paymentMode") if d.get("paymentMode") in ("cash", "upi", "card") else "cash"
    receiver = session["name"]

    def _do():
        c = M.Customer.query.filter_by(id=cid).first_or_404()
        n = M.Customer.query.filter(M.Customer.id == cid, M.Customer.credit_balance >= amt) \
            .update({M.Customer.credit_balance: M.Customer.credit_balance - amt}, synchronize_session=False)
        if n != 1:
            raise ApiError("Amount exceeds pending credit balance")
        p = M.CustomerPayment(customer_id=c.id, amount=amt, payment_mode=mode, note=note, received_by=receiver)
        db.session.add(p); db.session.commit()
        db.session.refresh(c)
        return dict(customer=c.to_dict(), payment=p.to_dict())

    return jsonify(run_tx(_do)), 201


# ---------- suppliers (due ledger) ----------
@app.get("/api/suppliers")
@admin_required
def suppliers_list():
    M = shop_models(current_shop_id())
    s = (request.args.get("search") or "").strip()
    qry = M.Supplier.query
    if s:
        like = f"%{s}%"
        qry = qry.filter(or_(M.Supplier.name.ilike(like), M.Supplier.phone.ilike(like)))
    return jsonify([x.to_dict() for x in qry.order_by(M.Supplier.due_balance.desc(), M.Supplier.name).limit(500)])

@app.post("/api/suppliers")
@admin_required
def suppliers_add():
    M = shop_models(current_shop_id())
    d = request.get_json(silent=True) or {}
    name = clean_name(d.get("name"), "Supplier name")
    phone = clean_phone(d.get("phone"), required=True, label="Supplier phone")
    bal = num(d.get("dueBalance"))
    if bal is None or bal < 0:
        raise ApiError("Opening due (0 or more) are required")
    if M.Supplier.query.filter_by(phone=phone).first():
        raise ApiError("Supplier with this phone already exists")
    sup = M.Supplier(name=name, phone=phone, due_balance=q2(bal))
    db.session.add(sup); db.session.commit()
    return jsonify(sup.to_dict()), 201

@app.get("/api/suppliers/<int:sup_id>/payments")
@admin_required
def supplier_payments_list(sup_id):
    M = shop_models(current_shop_id())
    M.Supplier.query.filter_by(id=sup_id).first_or_404()
    rows = M.SupplierPayment.query.filter_by(supplier_id=sup_id).order_by(M.SupplierPayment.id.desc()).limit(50).all()
    return jsonify([p.to_dict() for p in rows])

@app.post("/api/suppliers/<int:sup_id>/pay")
@admin_required
def supplier_pay(sup_id):
    M = shop_models(current_shop_id())
    d = request.get_json(silent=True) or {}
    amt = num(d.get("amount"))
    note = (d.get("note") or "").strip()
    if amt is None or amt <= 0 or not note:
        raise ApiError("Payment amount (> 0) and note are required")
    amt = q2(amt)
    mode = d.get("paymentMode") if d.get("paymentMode") in ("cash", "upi", "card") else "cash"
    payer = session["name"]

    def _do():
        sup = M.Supplier.query.filter_by(id=sup_id).first_or_404()
        n = M.Supplier.query.filter(M.Supplier.id == sup_id, M.Supplier.due_balance >= amt) \
            .update({M.Supplier.due_balance: M.Supplier.due_balance - amt}, synchronize_session=False)
        if n != 1:
            raise ApiError("Amount exceeds pending supplier due")
        p = M.SupplierPayment(supplier_id=sup.id, amount=amt, payment_mode=mode, note=note, paid_by=payer)
        db.session.add(p); db.session.commit()
        db.session.refresh(sup)
        return dict(supplier=sup.to_dict(), payment=p.to_dict())

    return jsonify(run_tx(_do)), 201


# ---------- stock log ----------
@app.get("/api/stock-logs")
@admin_required
def stock_logs_list():
    M = shop_models(current_shop_id())
    s = (request.args.get("search") or "").strip()
    qry = M.StockLog.query
    if s:
        like = f"%{s}%"
        qry = qry.filter(or_(M.StockLog.product_name.ilike(like), M.StockLog.ref_no.ilike(like), M.StockLog.reason.ilike(like)))
    return jsonify([l.to_dict() for l in qry.order_by(M.StockLog.id.desc()).limit(250)])


# ---------- dashboard ----------
def _build_summary_data(sid, is_admin):
    M = shop_models(sid)
    today = now_ist().date()
    day0 = lambda d: datetime.combine(d, dtime.min)
    today_start = day0(today)
    month_start = day0(today.replace(day=1))
    week_start = day0(today - timedelta(days=6))
    bill_since = min(month_start, week_start)

    dayq = func.date(M.Bill.created_at)
    week = {str(r[0]): (f(r[1]), r[2]) for r in db.session.query(dayq, func.sum(M.Bill.total), func.count(M.Bill.id))
            .filter(M.Bill.created_at >= week_start).group_by(dayq).all()}
    days = []
    for i in range(6, -1, -1):
        d = str(today - timedelta(days=i))
        days.append(dict(date=d, total=week.get(d, (0, 0))[0], count=week.get(d, (0, 0))[1]))

    # Combine today/month bill totals + today/month payment mode breakdown in 1 query
    pm_rows = db.session.query(
        M.Bill.payment_mode,
        func.sum(case((M.Bill.created_at >= today_start, M.Bill.total), else_=0)),
        func.sum(case((M.Bill.created_at >= today_start, 1), else_=0)),
        func.sum(case((M.Bill.created_at >= today_start, M.Bill.gst), else_=0)),
        func.sum(case((M.Bill.created_at >= today_start, M.Bill.discount), else_=0)),
        func.sum(case((M.Bill.created_at >= month_start, M.Bill.total), else_=0)),
        func.sum(case((M.Bill.created_at >= month_start, 1), else_=0)),
        func.sum(case((M.Bill.created_at >= month_start, M.Bill.gst), else_=0)),
    ).filter(M.Bill.created_at >= bill_since).group_by(M.Bill.payment_mode).all()

    modes_today = {m: dict(mode=m, total=0.0, count=0) for m in ("cash", "upi", "card", "credit")}
    modes_month = {m: dict(mode=m, total=0.0, count=0) for m in ("cash", "upi", "card", "credit")}
    today_total = today_gst = today_disc = month_sales = month_gst_out = 0.0
    today_count = month_count = 0
    for mode, t_tot, t_cnt, t_gst, t_disc, m_tot, m_cnt, m_gst in pm_rows:
        k = mode if mode in modes_today else "cash"
        tt, tc = f(t_tot), int(t_cnt or 0)
        mt, mc = f(m_tot), int(m_cnt or 0)
        modes_today[k]["total"] += tt; modes_today[k]["count"] += tc
        modes_month[k]["total"] += mt; modes_month[k]["count"] += mc
        today_total += tt; today_count += tc
        today_gst += f(t_gst); today_disc += f(t_disc)
        month_sales += mt; month_count += mc; month_gst_out += f(m_gst)
    today_avg = round(today_total / today_count, 2) if today_count else 0.0

    ret_subq = db.session.query(M.BillReturn.bill_id)
    top = db.session.query(M.BillItem.name, func.sum(M.BillItem.qty), func.sum(M.BillItem.amount)) \
        .join(M.Bill, M.Bill.id == M.BillItem.bill_id) \
        .filter(M.Bill.created_at >= day0(today - timedelta(days=29)), ~M.Bill.id.in_(ret_subq)).group_by(M.BillItem.name) \
        .order_by(func.sum(M.BillItem.qty).desc()).limit(5).all()

    all_prods = db.session.query(M.Product.id, M.Product.name, M.Product.unit).all()
    prod_ids = {p[0] for p in all_prods}
    sales_rows = (
        db.session.query(
            M.BillItem.product_id,
            M.BillItem.name,
            func.sum(case((M.Bill.created_at >= today_start, M.BillItem.qty), else_=0)),
            func.sum(case((M.Bill.created_at >= today_start, M.BillItem.amount), else_=0)),
            func.sum(M.BillItem.qty),
            func.sum(M.BillItem.amount),
        )
        .join(M.Bill, M.Bill.id == M.BillItem.bill_id)
        .filter(M.Bill.created_at >= month_start, ~M.Bill.id.in_(ret_subq))
        .group_by(M.BillItem.product_id, M.BillItem.name)
        .all()
    )

    def _build_prod_sales(qty_idx, rev_idx):
        by_pid = {}
        extra_sold = []
        for pid, name, t_qty, t_rev, m_qty, m_rev in sales_rows:
            row = (t_qty, t_rev, m_qty, m_rev)
            qty_val, rev_val = f(row[qty_idx]), f(row[rev_idx])
            if pid and pid in prod_ids:
                prev = by_pid.get(pid, (0.0, 0.0))
                by_pid[pid] = (prev[0] + qty_val, prev[1] + rev_val)
            elif qty_val > 0:
                extra_sold.append(dict(name=name, unit="", qty=round(qty_val, 3), revenue=round(rev_val, 2)))
        prod_entries = [
            dict(name=p_name, unit=p_unit or "", qty=round(by_pid.get(pid, (0.0, 0.0))[0], 3), revenue=round(by_pid.get(pid, (0.0, 0.0))[1], 2))
            for pid, p_name, p_unit in all_prods
        ]
        sold_all = [x for x in prod_entries if x["qty"] > 0] + extra_sold
        high = sorted(sold_all, key=lambda x: (-x["qty"], -x["revenue"], x["name"].lower()))[:3]
        low_list = sorted(prod_entries, key=lambda x: (x["qty"], x["revenue"], x["name"].lower()))[:3]
        return dict(high=high, low=low_list)

    product_sales_today = _build_prod_sales(0, 1)
    product_sales_month = _build_prod_sales(2, 3)

    p_stats = db.session.query(
        func.count(M.Product.id),
        func.sum(case((M.Product.stock <= M.Product.low_stock_limit, 1), else_=0)),
        func.sum(case((M.Product.stock <= 0, 1), else_=0)),
        func.sum(func.coalesce(func.nullif(M.Product.cost_price, 0), M.Product.price) * M.Product.stock),
        func.sum(M.Product.price * M.Product.stock),
    ).first()
    low = M.Product.query.filter(M.Product.stock <= M.Product.low_stock_limit).order_by(M.Product.stock).limit(10).all()
    recent_bills = [b.to_dict() for b in M.Bill.query.options(selectinload(M.Bill.items)).order_by(M.Bill.id.desc()).limit(5).all()]

    udhaar_sq = db.session.query(func.sum(M.Customer.credit_balance)).scalar_subquery()
    if is_admin:
        recent_purchases = [p.to_dict() for p in M.Purchase.query.options(selectinload(M.Purchase.items)).order_by(M.Purchase.id.desc()).limit(5).all()]
        pur_row = db.session.query(
            func.sum(case((M.Purchase.created_at >= today_start, M.Purchase.total), else_=0)),
            func.sum(case((M.Purchase.created_at >= today_start, 1), else_=0)),
            func.sum(M.Purchase.total),
            func.count(M.Purchase.id),
            func.sum(M.Purchase.gst),
        ).filter(M.Purchase.created_at >= month_start).first()
        exp_row = db.session.query(
            func.sum(case((M.Expense.spent_at >= today_start, M.Expense.amount), else_=0)),
            func.sum(case((M.Expense.spent_at >= today_start, 1), else_=0)),
            func.sum(M.Expense.amount),
            func.count(M.Expense.id),
        ).filter(M.Expense.spent_at >= month_start).first()
        ret_subq = db.session.query(M.BillReturn.bill_id)
        cogs_sq = db.session.query(func.sum(M.BillItem.qty * func.coalesce(M.Product.cost_price, 0))) \
            .join(M.Bill, M.Bill.id == M.BillItem.bill_id) \
            .outerjoin(M.Product, M.Product.id == M.BillItem.product_id) \
            .filter(M.Bill.created_at >= month_start, ~M.Bill.id.in_(ret_subq)).scalar_subquery()
        ret_sq = db.session.query(func.sum(M.BillReturn.refund_amount)) \
            .filter(M.BillReturn.created_at >= month_start).scalar_subquery()
        sup_sq = db.session.query(func.sum(M.Supplier.due_balance)).scalar_subquery()
        month_cogs, month_returns, udhaar_total, supplier_due_total = db.session.query(
            cogs_sq, ret_sq, udhaar_sq, sup_sq,
        ).first()
        pur_today_tot, pur_today_cnt, pur_month_tot, pur_month_cnt, pur_month_gst = (
            f(pur_row[0]), int(pur_row[1] or 0), f(pur_row[2]), int(pur_row[3] or 0), f(pur_row[4]),
        )
        exp_today_tot, exp_today_cnt, month_exp, exp_month_cnt = (
            f(exp_row[0]), int(exp_row[1] or 0), f(exp_row[2]), int(exp_row[3] or 0),
        )
        month_ret = f(month_returns)
        month_profit = round((month_sales - month_ret) - month_gst_out - f(month_cogs) - month_exp, 2)
    else:
        recent_purchases = []
        udhaar_total = db.session.query(udhaar_sq).scalar()
        supplier_due_total = 0.0
        pur_today_tot = pur_month_tot = pur_month_gst = exp_today_tot = month_exp = month_ret = month_profit = 0.0
        pur_today_cnt = pur_month_cnt = exp_today_cnt = exp_month_cnt = 0

    return dict(
        today=dict(total=round(today_total, 2), count=today_count, avg=today_avg, gst=round(today_gst, 2), discount=round(today_disc, 2)),
        yesterday=dict(total=days[-2]["total"], count=days[-2]["count"]),
        month=dict(total=round(month_sales, 2), count=month_count, gstOut=round(month_gst_out, 2), returns=month_ret, profit=month_profit),
        purchasesToday=dict(total=pur_today_tot, count=pur_today_cnt),
        purchasesMonth=dict(total=pur_month_tot, count=pur_month_cnt, gstIn=pur_month_gst),
        expensesToday=dict(total=exp_today_tot, count=exp_today_cnt),
        expensesMonth=dict(total=month_exp, count=exp_month_cnt),
        udhaarTotal=f(udhaar_total),
        supplierDueTotal=f(supplier_due_total),
        days=days,
        paymentsToday=[modes_today[m] for m in ("cash", "upi", "card", "credit")],
        paymentsMonth=[modes_month[m] for m in ("cash", "upi", "card", "credit")],
        productSalesToday=product_sales_today,
        productSalesMonth=product_sales_month,
        top=[dict(name=n, qty=f(q), revenue=f(rev)) for n, q, rev in top],
        lowStock=[p.to_dict() for p in low],
        lowStockCount=int(p_stats[1] or 0), outOfStockCount=int(p_stats[2] or 0),
        productCount=int(p_stats[0] or 0), stockValue=f(p_stats[3]), retailValue=f(p_stats[4]),
        recentBills=recent_bills, recentPurchases=recent_purchases,
    )

@app.get("/api/reports/summary")
@login_required
def summary():
    return jsonify(_build_summary_data(current_shop_id(), session.get("role") == "admin"))


def _csv_cell(v):
    if isinstance(v, (int, float)):
        return v
    if isinstance(v, Decimal):
        return float(v)
    s = "" if v is None else str(v)
    if s and s[0] in ("=", "+", "-", "@"):
        return "'" + s
    return s


def _render_csv_bytes(sections, include_banner=False):
    buf = io.StringIO()
    w = csv.writer(buf)
    for idx, (_key, _fname, title, headers, rows) in enumerate(sections):
        if include_banner:
            if idx > 0:
                w.writerow([])
            w.writerow([f"=== {title} ({len(rows)}) ==="])
        w.writerow(headers)
        for r in rows:
            w.writerow([_csv_cell(c) for c in r])
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


def _collect_shop_export_sections(sid):
    shop = db.session.get(Shop, sid)
    M = shop_models(sid)
    fmt_dt = lambda dt: dt.strftime("%Y-%m-%d %H:%M:%S") if dt else ""

    users = M.User.query.order_by(M.User.id).all()
    products = M.Product.query.order_by(M.Product.id).all()
    bills = M.Bill.query.options(selectinload(M.Bill.items)).order_by(M.Bill.id.desc()).all()
    purchases = M.Purchase.query.options(selectinload(M.Purchase.items)).order_by(M.Purchase.id.desc()).all()
    customers = {c.id: c for c in M.Customer.query.order_by(M.Customer.id).all()}
    cust_pays = M.CustomerPayment.query.order_by(M.CustomerPayment.id.desc()).all()
    suppliers = {s.id: s for s in M.Supplier.query.order_by(M.Supplier.id).all()}
    sup_pays = M.SupplierPayment.query.order_by(M.SupplierPayment.id.desc()).all()
    expenses = M.Expense.query.order_by(M.Expense.id.desc()).all()
    returns = M.BillReturn.query.order_by(M.BillReturn.id.desc()).all()
    stock_logs = M.StockLog.query.order_by(M.StockLog.id.desc()).all()

    bill_item_rows = [
        [b.bill_no, fmt_dt(b.created_at), i.name, i.unit, f(i.price), f(i.qty), f(i.gst_percent), f(i.amount)]
        for b in bills for i in b.items
    ]
    pur_item_rows = [
        [p.purchase_no, fmt_dt(p.created_at), i.name, i.unit, f(i.cost_price), f(i.qty), f(i.gst_percent), f(i.amount)]
        for p in purchases for i in p.items
    ]

    return shop, [
        ("shop", "01_shop_details", "SHOP DETAILS",
         ["Shop ID", "Shop Name", "DB Schema", "Address", "Phone", "Created At"],
         [[shop.id, shop.name, shop.db_key or f"shop_{shop.id}", shop.address, shop.phone, fmt_dt(shop.created_at)]] if shop else []),
        ("users", "02_users", "STAFF & ADMINS",
         ["ID", "Name", "Email", "Role", "Created At"],
         [[u.id, u.name, u.email, u.role, fmt_dt(u.created_at)] for u in users]),
        ("products", "03_products", "PRODUCTS",
         ["ID", "Name", "SKU / Code", "Selling Price", "Cost Price", "Stock", "Unit", "GST %", "Low Stock Limit"],
         [[p.id, p.name, p.sku or "", f(p.price), f(p.cost_price), f(p.stock), p.unit, f(p.gst_percent), f(p.low_stock_limit)] for p in products]),
        ("bills", "04_sell_bills", "SELL BILLS",
         ["Bill No", "Date", "Customer Name", "Customer Phone", "Subtotal", "GST", "Discount", "Total", "Payment Mode", "Cashier"],
         [[b.bill_no, fmt_dt(b.created_at), b.customer_name, b.customer_phone, f(b.subtotal), f(b.gst), f(b.discount), f(b.total), b.payment_mode, b.cashier] for b in bills]),
        ("bill_items", "05_sell_bill_items", "SELL BILL ITEMS",
         ["Bill No", "Date", "Item Name", "Unit", "Rate", "Qty", "GST %", "Amount"],
         bill_item_rows),
        ("purchases", "06_purchase_bills", "PURCHASE / BUY BILLS",
         ["Purchase No", "Date", "Supplier Name", "Supplier Phone", "Supplier Bill No", "Subtotal", "GST", "Discount", "Total", "Payment Mode", "Buyer"],
         [[p.purchase_no, fmt_dt(p.created_at), p.supplier_name, p.supplier_phone, p.supplier_bill_no, f(p.subtotal), f(p.gst), f(p.discount), f(p.total), p.payment_mode, p.buyer] for p in purchases]),
        ("purchase_items", "07_purchase_items", "PURCHASE BILL ITEMS",
         ["Purchase No", "Date", "Item Name", "Unit", "Cost Price", "Qty", "GST %", "Amount"],
         pur_item_rows),
        ("customers", "08_customers_udhaar", "CUSTOMERS / UDHAAR",
         ["ID", "Name", "Phone", "Pending Udhaar", "Created At"],
         [[c.id, c.name, c.phone, f(c.credit_balance), fmt_dt(c.created_at)] for c in customers.values()]),
        ("customer_payments", "09_customer_payments", "CUSTOMER UDHAAR PAYMENTS",
         ["Customer Name", "Phone", "Amount", "Payment Mode", "Note", "Received By", "Date"],
         [[customers[cp.customer_id].name if cp.customer_id in customers else "",
           customers[cp.customer_id].phone if cp.customer_id in customers else "",
           f(cp.amount), cp.payment_mode, cp.note, cp.received_by, fmt_dt(cp.paid_at)] for cp in cust_pays]),
        ("suppliers", "10_suppliers", "SUPPLIERS / DUES",
         ["ID", "Name", "Phone", "Pending Due", "Created At"],
         [[s.id, s.name, s.phone, f(s.due_balance), fmt_dt(s.created_at)] for s in suppliers.values()]),
        ("supplier_payments", "11_supplier_payments", "SUPPLIER PAYMENTS",
         ["Supplier Name", "Phone", "Amount", "Payment Mode", "Note", "Paid By", "Date"],
         [[suppliers[sp.supplier_id].name if sp.supplier_id in suppliers else "",
           suppliers[sp.supplier_id].phone if sp.supplier_id in suppliers else "",
           f(sp.amount), sp.payment_mode, sp.note, sp.paid_by, fmt_dt(sp.paid_at)] for sp in sup_pays]),
        ("expenses", "12_expenses", "EXPENSES",
         ["ID", "Date", "Title", "Category", "Amount", "Payment Mode", "Notes", "Added By"],
         [[x.id, fmt_dt(x.spent_at), x.title, x.category, f(x.amount), x.payment_mode, x.notes, x.added_by] for x in expenses]),
        ("returns", "13_bill_returns", "BILL RETURNS",
         ["Return No", "Bill No", "Date", "Customer Name", "Customer Phone", "Refund Amount", "Payment Mode", "Reason", "Processed By"],
         [[r.return_no, r.bill_no, fmt_dt(r.created_at), r.customer_name, r.customer_phone, f(r.refund_amount), r.payment_mode, r.reason, r.processed_by] for r in returns]),
        ("stock_logs", "14_stock_logs", "STOCK LOGS",
         ["ID", "Date", "Product ID", "Product Name", "Qty Change", "Reason", "Ref No", "By"],
         [[l.id, fmt_dt(l.created_at), l.product_id, l.product_name, f(l.change_qty), l.reason, l.ref_no, l.user_name] for l in stock_logs]),
    ]


# ---------- NexaAI Agentic Co-pilot ----------
def _ai_match_product(M, query):
    q = (query or "").strip()
    if not q:
        return None, []
    exact = M.Product.query.filter(or_(func.lower(M.Product.sku) == q.lower(), func.lower(M.Product.name) == q.lower())).first()
    if exact:
        return exact, [exact]
    cands = M.Product.query.filter(or_(M.Product.name.ilike(f"%{q}%"), M.Product.sku.ilike(f"%{q}%"))).order_by(M.Product.name).limit(6).all()
    if len(cands) == 1:
        return cands[0], cands
    return None, cands


def _ai_tool_runner(sid, uid, user_name, role):
    is_admin = role == "admin"
    M = shop_models(sid)
    secret = app.config["SECRET_KEY"]

    def _safe_prod(p):
        d = p.to_dict()
        if not is_admin:
            d.pop("costPrice", None)
        return d

    def _sign_proposal(action_type, title, summary, fields, payload):
        token = ai_agent.make_action_token(secret, {
            "sid": sid, "uid": uid, "role": role,
            "type": action_type, "payload": payload,
        })
        return {
            "token": token,
            "type": action_type,
            "title": title,
            "summary": summary,
            "fields": fields,
        }

    def exec_tool(name, args):
        args = args if isinstance(args, dict) else {}
        if name == "get_shop_summary":
            return _build_summary_data(sid, is_admin), None

        if name == "get_low_stock_products":
            out_only = bool(args.get("include_out_only"))
            cond = (M.Product.stock <= 0) if out_only else (M.Product.stock <= M.Product.low_stock_limit)
            rows = M.Product.query.filter(cond).order_by(M.Product.stock, M.Product.name).limit(25).all()
            items = []
            for p in rows:
                d = _safe_prod(p)
                target = max(float(p.low_stock_limit or 5) * 3, 10.0)
                d["suggestedReorder"] = max(1, round(target - float(p.stock or 0)))
                items.append(d)
            return {"count": len(items), "items": items}, None

        if name == "search_products":
            q = (args.get("query") or "").strip()
            qry = M.Product.query
            if q:
                qry = qry.filter(or_(M.Product.name.ilike(f"%{q}%"), M.Product.sku.ilike(f"%{q}%")))
            rows = qry.order_by(M.Product.name).limit(20).all()
            return {"count": len(rows), "products": [_safe_prod(p) for p in rows]}, None

        if name == "get_udhaar_customers":
            q = (args.get("search") or "").strip()
            only_pending = args.get("only_pending", True)
            qry = M.Customer.query
            if only_pending:
                qry = qry.filter(M.Customer.credit_balance > 0)
            if q:
                qry = qry.filter(or_(M.Customer.name.ilike(f"%{q}%"), M.Customer.phone.ilike(f"%{q}%")))
            rows = qry.order_by(M.Customer.credit_balance.desc(), M.Customer.name).limit(25).all()
            total_pending = sum(f(c.credit_balance) for c in rows)
            return {"totalPending": round(total_pending, 2), "customers": [c.to_dict() for c in rows]}, None

        if name == "get_recent_bills":
            q = (args.get("search") or "").strip()
            lim = max(1, min(15, int(args.get("limit") or 8)))
            qry = M.Bill.query.options(selectinload(M.Bill.items))
            if q:
                qry = qry.filter(or_(M.Bill.bill_no.ilike(f"%{q}%"), M.Bill.customer_name.ilike(f"%{q}%"), M.Bill.customer_phone.ilike(f"%{q}%")))
            rows = qry.order_by(M.Bill.id.desc()).limit(lim).all()
            ret_ids = {r[0] for r in db.session.query(M.BillReturn.bill_id).filter(M.BillReturn.bill_id.in_([b.id for b in rows])).all()} if rows else set()
            out = []
            for b in rows:
                d = b.to_dict()
                d["returned"] = b.id in ret_ids
                out.append(d)
            return {"bills": out}, None

        if name == "get_supplier_dues":
            if not is_admin:
                return {"error": "Admin access required for supplier dues"}, None
            q = (args.get("search") or "").strip()
            qry = M.Supplier.query
            if q:
                qry = qry.filter(or_(M.Supplier.name.ilike(f"%{q}%"), M.Supplier.phone.ilike(f"%{q}%")))
            rows = qry.filter(M.Supplier.due_balance > 0).order_by(M.Supplier.due_balance.desc()).limit(25).all()
            return {"totalDue": round(sum(f(s.due_balance) for s in rows), 2), "suppliers": [s.to_dict() for s in rows]}, None

        if name == "get_recent_expenses":
            if not is_admin:
                return {"error": "Admin access required for expenses"}, None
            q = (args.get("search") or "").strip()
            lim = max(1, min(15, int(args.get("limit") or 8)))
            qry = M.Expense.query
            if q:
                qry = qry.filter(or_(M.Expense.title.ilike(f"%{q}%"), M.Expense.category.ilike(f"%{q}%"), M.Expense.notes.ilike(f"%{q}%")))
            rows = qry.order_by(M.Expense.id.desc()).limit(lim).all()
            return {"expenses": [e.to_dict() for e in rows]}, None

        if name == "propose_expense":
            if not is_admin:
                return {"error": "Only Admins can record expenses"}, None
            title = (args.get("title") or "").strip()
            amt = num(args.get("amount"))
            cat = (args.get("category") or "general").strip().lower()
            if cat not in ("rent", "electricity", "salary", "transport", "maintenance", "general"):
                cat = "general"
            mode = (args.get("payment_mode") or "cash").strip().lower()
            if mode not in ("cash", "upi", "card"):
                mode = "cash"
            notes = (args.get("notes") or f"Recorded by {user_name} via NexaAI").strip()
            if not title or amt is None or amt <= 0:
                return {"error": "Expense title and positive amount are required"}, None
            amt_f = round(float(amt), 2)
            act = _sign_proposal(
                "expense",
                "Confirm Expense Entry",
                f"{title} — Rs.{amt_f:,.2f} ({mode.upper()})",
                [
                    {"label": "Title", "value": title},
                    {"label": "Category", "value": cat.title()},
                    {"label": "Amount", "value": f"Rs.{amt_f:,.2f}"},
                    {"label": "Payment", "value": mode.upper()},
                    {"label": "Notes", "value": notes},
                ],
                {"title": title, "category": cat, "amount": amt_f, "paymentMode": mode, "notes": notes},
            )
            return {"proposed": True, "amount": amt_f}, act

        if name == "propose_restock":
            if not is_admin:
                return {"error": "Only Admins can restock products"}, None
            pq = (args.get("product_query") or "").strip()
            qty = num(args.get("qty"))
            if qty is None or qty <= 0:
                return {"error": "Restock quantity must be greater than 0"}, None
            prod, cands = _ai_match_product(M, pq)
            if not prod:
                if cands:
                    return {"error": f"Multiple products matched '{pq}': " + ", ".join(p.name for p in cands) + ". Please specify exact name."}, None
                return {"error": f"No product found matching '{pq}'."}, None
            qty_f = round(float(qty), 3)
            new_stock = round(float(prod.stock or 0) + qty_f, 3)
            act = _sign_proposal(
                "restock",
                "Confirm Stock Addition",
                f"+{qty_f} {prod.unit} to {prod.name}",
                [
                    {"label": "Product", "value": f"{prod.name} ({prod.sku})"},
                    {"label": "Current stock", "value": f"{float(prod.stock or 0)} {prod.unit}"},
                    {"label": "Add qty", "value": f"+{qty_f} {prod.unit}"},
                    {"label": "New stock", "value": f"{new_stock} {prod.unit}"},
                ],
                {"productId": prod.id, "qty": qty_f},
            )
            return {"proposed": True, "product": _safe_prod(prod)}, act

        if name == "propose_bill":
            try:
                cname = clean_name(args.get("customer_name"), "Customer name")
                cphone = clean_phone(args.get("customer_phone"), required=True, label="Customer phone")
            except ApiError as exc:
                return {"error": exc.message}, None
            mode = (args.get("payment_mode") or "cash").strip().lower()
            if mode not in ("cash", "upi", "card", "credit"):
                mode = "cash"
            disc_val = num(args.get("discount", 0))
            if disc_val is None or disc_val < 0:
                disc_val = Decimal(0)
            raw_items = args.get("items") or []
            if not raw_items:
                return {"error": "Provide at least one product and quantity"}, None

            resolved = []
            line_summary = []
            subtotal = Decimal(0)
            gst = Decimal(0)
            for ri in raw_items:
                pq = (ri.get("product_query") or "").strip()
                qty = num(ri.get("qty"))
                if qty is None or qty <= 0:
                    return {"error": f"Invalid quantity for '{pq}'"}, None
                prod, cands = _ai_match_product(M, pq)
                if not prod:
                    if cands:
                        return {"error": f"Multiple products matched '{pq}': " + ", ".join(p.name for p in cands) + ". Please use exact name."}, None
                    return {"error": f"No product found matching '{pq}'."}, None
                if (prod.stock or Decimal(0)) < qty:
                    return {"error": f"Not enough stock for {prod.name} (available: {float(prod.stock or 0)} {prod.unit})"}, None
                amt = q2(prod.price * qty)
                item_gst = q2(amt * (prod.gst_percent or Decimal(0)) / 100)
                subtotal += amt
                gst += item_gst
                resolved.append({"productId": prod.id, "qty": float(qty)})
                line_summary.append(f"{float(qty)} x {prod.name} (Rs.{float(amt):,.2f})")

            disc = q2(min(disc_val, subtotal + gst))
            total = q2(subtotal + gst - disc)
            act = _sign_proposal(
                "bill",
                "Confirm Customer Bill",
                f"{cname} ({cphone}) — Total Rs.{float(total):,.2f}",
                [
                    {"label": "Customer", "value": f"{cname} ({cphone})"},
                    {"label": "Payment", "value": mode.upper()},
                    {"label": "Items", "value": ", ".join(line_summary)},
                    {"label": "Subtotal + GST", "value": f"Rs.{float(subtotal):,.2f} + Rs.{float(gst):,.2f}"},
                    {"label": "Grand Total", "value": f"Rs.{float(total):,.2f}"},
                ],
                {
                    "customerName": cname,
                    "customerPhone": cphone,
                    "discount": float(disc),
                    "paymentMode": mode,
                    "items": resolved,
                },
            )
            return {"proposed": True, "total": float(total)}, act

        return {"error": f"Unknown tool: {name}"}, None

    return exec_tool


@app.get("/api/ai/status")
@login_required
def ai_status():
    return jsonify(ai_agent.provider_status())


@app.post("/api/ai/chat")
@login_required
def ai_chat():
    d = request.get_json(silent=True) or {}
    msg = (d.get("message") or "").strip()
    if not msg:
        raise ApiError("Message is required")
    history = d.get("history") if isinstance(d.get("history"), list) else []
    sid = current_shop_id()
    shop = db.session.get(Shop, sid)
    ctx = {
        "shopId": sid,
        "shopName": shop.name if shop else APP_NAME,
        "userName": session["name"],
        "role": session["role"],
        "isAdmin": session["role"] == "admin",
    }
    exec_tool = _ai_tool_runner(sid, session["uid"], session["name"], session["role"])
    result = ai_agent.run_agent_chat(msg[:1500], history, ctx, exec_tool)
    return jsonify(result)


@app.post("/api/ai/confirm")
@login_required
def ai_confirm():
    d = request.get_json(silent=True) or {}
    token = (d.get("token") or "").strip()
    data = ai_agent.read_action_token(app.config["SECRET_KEY"], token)
    if not data:
        raise ApiError("Confirmation expired or invalid. Please ask NexaAI again.", 400)
    if data.get("sid") != current_shop_id() or data.get("uid") != session.get("uid"):
        raise ApiError("Unauthorized confirmation for this shop or user", 403)

    atype = data.get("type")
    payload = data.get("payload") or {}
    sid = current_shop_id()
    is_admin = session.get("role") == "admin"

    if atype == "bill":
        bill = _create_bill_for_shop(sid, payload, session["name"])
        return jsonify(ok=True, actionType="bill", message=f"Saved bill {bill['billNo']}!", result=bill), 201
    if atype == "expense":
        if not is_admin:
            raise ApiError("Admin only", 403)
        exp = _create_expense_for_shop(sid, payload, session["name"])
        return jsonify(ok=True, actionType="expense", message=f"Recorded expense '{exp['title']}'!", result=exp), 201
    if atype == "restock":
        if not is_admin:
            raise ApiError("Admin only", 403)
        prod = _restock_product_for_shop(sid, int(payload["productId"]), payload["qty"])
        return jsonify(ok=True, actionType="restock", message=f"Updated stock for {prod['name']} -> {prod['stock']} {prod['unit']}!", result=prod), 200
    raise ApiError("Unsupported action type", 400)


@app.get("/api/export/csv")
@admin_required
def export_shop_csv():
    sid = current_shop_id()
    table = (request.args.get("table") or "all").strip().lower()
    shop, sections = _collect_shop_export_sections(sid)
    slug = (shop.db_key if shop and shop.db_key else f"shop_{sid}")

    if table == "all":
        data = _render_csv_bytes(sections, include_banner=True)
        return Response(data, mimetype="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{slug}-full-data.csv"'})

    if table == "zip":
        zbuf = io.BytesIO()
        with zipfile.ZipFile(zbuf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for sec in sections:
                zf.writestr(f"{sec[1]}.csv", _render_csv_bytes([sec], include_banner=False))
        return Response(zbuf.getvalue(), mimetype="application/zip",
                        headers={"Content-Disposition": f'attachment; filename="{slug}-all-csv.zip"'})

    match = next((s for s in sections if s[0] == table), None)
    if not match:
        raise ApiError("Invalid export option", 400)
    data = _render_csv_bytes([match], include_banner=False)
    return Response(data, mimetype="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{slug}-{table}.csv"'})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=True)
