"""Free multi-provider Agentic AI engine for NexaBill POS & Shop Ledger.

Supports:
1. Google Gemini Free Tier REST API (GEMINI_API_KEY)
2. Groq Free Tier REST API (GROQ_API_KEY)
3. OpenRouter Free Models REST API (OPENROUTER_API_KEY)
4. Built-in Smart Local Tool Agent (zero API keys, unlimited lifetime free fallback)

All database actions use signed confirmation tokens bound to (shop_id, uid, role)
so write operations never mutate shop data without explicit user approval.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

_CONFIRM_SALT = "nexabill-ai-action-v1"
_CONFIRM_MAX_AGE_SECONDS = 900  # 15 minutes

_TOOL_LABELS = {
    "get_shop_summary": "Checked live shop summary",
    "get_low_stock_products": "Scanned low stock items",
    "search_products": "Searched products",
    "get_udhaar_customers": "Checked customer Udhaar",
    "get_recent_bills": "Checked recent bills",
    "get_supplier_dues": "Checked supplier dues",
    "get_recent_expenses": "Checked recent expenses",
    "propose_expense": "Prepared expense entry",
    "propose_restock": "Prepared stock restock",
    "propose_bill": "Prepared customer bill",
}


def make_action_token(secret_key: str, data: dict) -> str:
    """Create a short-lived signed confirmation token for a pending DB write."""
    s = URLSafeTimedSerializer(secret_key, salt=_CONFIRM_SALT)
    return s.dumps(data)


def read_action_token(secret_key: str, token: str) -> dict | None:
    """Verify and decode a confirmation token; returns None if invalid or expired."""
    if not token:
        return None
    s = URLSafeTimedSerializer(secret_key, salt=_CONFIRM_SALT)
    try:
        data = s.loads(token, max_age=_CONFIRM_MAX_AGE_SECONDS)
        return data if isinstance(data, dict) else None
    except (BadSignature, SignatureExpired):
        return None


def provider_status() -> dict:
    """Return configured free AI provider chain (cloud keys + built-in fallback)."""
    chain = []
    if (os.environ.get("GEMINI_API_KEY") or "").strip():
        chain.append({"id": "gemini", "label": "Gemini Free AI"})
    if (os.environ.get("GROQ_API_KEY") or "").strip():
        chain.append({"id": "groq", "label": "Groq Free AI"})
    if (os.environ.get("OPENROUTER_API_KEY") or "").strip():
        chain.append({"id": "openrouter", "label": "OpenRouter Free AI"})
    chain.append({"id": "local", "label": "Smart Local Engine (Free)"})
    primary = chain[0]
    return {
        "primary": primary["id"],
        "label": primary["label"],
        "cloudConfigured": primary["id"] != "local",
        "providers": chain,
    }


def _money(val) -> str:
    try:
        n = float(val or 0)
    except (TypeError, ValueError):
        n = 0.0
    return f"Rs.{n:,.2f}"


def _json_post(url: str, headers: dict, payload: dict, timeout: int = 20) -> dict:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _tool_specs(is_admin: bool) -> list[dict]:
    """Tool schemas shared across Gemini and OpenAI-compatible providers."""
    specs = [
        {
            "name": "get_shop_summary",
            "description": "Get live today and monthly sales totals, bill counts, payment mode split, top high/low selling products, Udhaar total, and stock overview.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
        {
            "name": "get_low_stock_products",
            "description": "List low-stock and out-of-stock products with current stock, unit, low alert limit, and suggested reorder quantity.",
            "parameters": {
                "type": "object",
                "properties": {
                    "include_out_only": {"type": "boolean", "description": "Set true to only show zero-stock items."},
                },
                "required": [],
            },
        },
        {
            "name": "search_products",
            "description": "Search products in the current shop by product name or barcode/SKU.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Product name or SKU to search; empty returns top products."},
                },
                "required": [],
            },
        },
        {
            "name": "get_udhaar_customers",
            "description": "List customers and their pending Udhaar (credit) balances.",
            "parameters": {
                "type": "object",
                "properties": {
                    "search": {"type": "string", "description": "Optional customer name or 10-digit phone filter."},
                    "only_pending": {"type": "boolean", "description": "Default true: return customers with creditBalance > 0."},
                },
                "required": [],
            },
        },
        {
            "name": "get_recent_bills",
            "description": "Get recent sell bills/invoices, optionally filtered by bill number, customer name, or phone.",
            "parameters": {
                "type": "object",
                "properties": {
                    "search": {"type": "string", "description": "Optional bill number (INV-...), customer name, or phone."},
                    "limit": {"type": "integer", "description": "Max bills to return (1-15)."},
                },
                "required": [],
            },
        },
        {
            "name": "propose_bill",
            "description": "Prepare a SELL bill preview card for user confirmation before saving. Always ask for missing customer name or 10-digit phone if unknown.",
            "parameters": {
                "type": "object",
                "properties": {
                    "customer_name": {"type": "string", "description": "Customer full name."},
                    "customer_phone": {"type": "string", "description": "Customer 10-digit mobile number."},
                    "payment_mode": {"type": "string", "enum": ["cash", "upi", "card", "credit"]},
                    "discount": {"type": "number", "description": "Discount amount in rupees (default 0)."},
                    "items": {
                        "type": "array",
                        "description": "Items to sell.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "product_query": {"type": "string", "description": "Product name or SKU."},
                                "qty": {"type": "number", "description": "Quantity > 0."},
                            },
                            "required": ["product_query", "qty"],
                        },
                    },
                },
                "required": ["customer_name", "customer_phone", "items"],
            },
        },
    ]
    if is_admin:
        specs.extend([
            {
                "name": "get_supplier_dues",
                "description": "List suppliers and pending payable dues (admin only).",
                "parameters": {
                    "type": "object",
                    "properties": {"search": {"type": "string", "description": "Optional supplier name or phone."}},
                    "required": [],
                },
            },
            {
                "name": "get_recent_expenses",
                "description": "List recent shop expenses (admin only).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "search": {"type": "string", "description": "Optional keyword in title, category, or notes."},
                        "limit": {"type": "integer", "description": "Max rows (1-15)."},
                    },
                    "required": [],
                },
            },
            {
                "name": "propose_expense",
                "description": "Prepare a shop expense entry preview for admin confirmation before saving.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string", "description": "Expense title, e.g. EB Bill, Shop Rent."},
                        "amount": {"type": "number", "description": "Amount in rupees > 0."},
                        "category": {"type": "string", "enum": ["rent", "electricity", "salary", "transport", "maintenance", "general"]},
                        "payment_mode": {"type": "string", "enum": ["cash", "upi", "card"]},
                        "notes": {"type": "string", "description": "Short expense note."},
                    },
                    "required": ["title", "amount"],
                },
            },
            {
                "name": "propose_restock",
                "description": "Prepare a product stock addition preview for admin confirmation before saving.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "product_query": {"type": "string", "description": "Product name or SKU."},
                        "qty": {"type": "number", "description": "Stock quantity to add > 0."},
                    },
                    "required": ["product_query", "qty"],
                },
            },
        ])
    return specs


def _gemini_schema(schema: dict) -> dict:
    """Convert JSON schema types to uppercase Gemini Schema types recursively."""
    out = {}
    t = schema.get("type")
    if t:
        out["type"] = t.upper()
    for k in ("description", "enum", "required"):
        if k in schema:
            out[k] = schema[k]
    if "properties" in schema:
        out["properties"] = {pk: _gemini_schema(pv) for pk, pv in schema["properties"].items()}
    if "items" in schema:
        out["items"] = _gemini_schema(schema["items"])
    return out


def _system_prompt(ctx: dict) -> str:
    return (
        f"You are NexaAI, the built-in Agentic AI Co-pilot for '{ctx['shopName']}' on NexaBill POS & Shop Ledger.\n"
        f"Current user: {ctx['userName']} (role: {ctx['role']}).\n"
        "Rules:\n"
        "- Reply concisely in the user's language (English or clear Tanglish if user uses Tamil/Tanglish).\n"
        "- Always call tools for live numbers — never guess or invent sales, stock, bills, or customer balances.\n"
        "- When a user asks to create a bill, record an expense, or restock items, call the propose_* tool so a confirmation card appears.\n"
        "- Tell the user clearly to review and click Confirm on the action card when a proposal is created.\n"
        "- Respect role permissions: staff cannot view profit, purchases, expenses, or supplier dues."
    )


def _run_gemini(message: str, history: list, ctx: dict, exec_tool) -> tuple[str, list[str], dict | None]:
    api_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    model = (os.environ.get("GEMINI_MODEL") or "gemini-2.5-flash").strip()
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"

    decls = [
        {"name": s["name"], "description": s["description"], "parameters": _gemini_schema(s["parameters"])}
        for s in _tool_specs(ctx["isAdmin"])
    ]
    contents = []
    for h in history[-6:]:
        role = "model" if h.get("role") == "assistant" else "user"
        txt = str(h.get("text") or "").strip()
        if txt:
            contents.append({"role": role, "parts": [{"text": txt[:1200]}]})
    contents.append({"role": "user", "parts": [{"text": message}]})

    called: list[str] = []
    pending_action: dict | None = None

    for _ in range(4):
        payload = {
            "systemInstruction": {"parts": [{"text": _system_prompt(ctx)}]},
            "contents": contents,
            "tools": [{"functionDeclarations": decls}],
            "generationConfig": {"temperature": 0.2, "maxOutputTokens": 900},
        }
        res = _json_post(url, {}, payload)
        cand = (res.get("candidates") or [{}])[0]
        content = cand.get("content") or {}
        parts = content.get("parts") or []
        fn_calls = [p["functionCall"] for p in parts if "functionCall" in p]
        if not fn_calls:
            text = "\n".join(p.get("text", "") for p in parts if "text" in p).strip()
            if not text:
                raise ValueError("Empty Gemini response")
            return text, called, pending_action

        contents.append({"role": "model", "parts": parts})
        fn_responses = []
        for fc in fn_calls:
            name = fc.get("name", "")
            args = fc.get("args") or {}
            out, act = exec_tool(name, args)
            called.append(name)
            if act:
                pending_action = act
            fn_responses.append({
                "functionResponse": {
                    "name": name,
                    "response": {"result": out},
                }
            })
        contents.append({"role": "user", "parts": fn_responses})

    raise ValueError("Gemini exceeded max tool steps")


def _run_openai_compat(provider: str, message: str, history: list, ctx: dict, exec_tool) -> tuple[str, list[str], dict | None]:
    if provider == "groq":
        api_key = (os.environ.get("GROQ_API_KEY") or "").strip()
        url = "https://api.groq.com/openai/v1/chat/completions"
        model = (os.environ.get("GROQ_MODEL") or "llama-3.3-70b-versatile").strip()
    else:
        api_key = (os.environ.get("OPENROUTER_API_KEY") or "").strip()
        url = "https://openrouter.ai/api/v1/chat/completions"
        model = (os.environ.get("OPENROUTER_MODEL") or "openrouter/free").strip()

    tools = [{"type": "function", "function": s} for s in _tool_specs(ctx["isAdmin"])]
    msgs = [{"role": "system", "content": _system_prompt(ctx)}]
    for h in history[-6:]:
        r = "assistant" if h.get("role") == "assistant" else "user"
        txt = str(h.get("text") or "").strip()
        if txt:
            msgs.append({"role": r, "content": txt[:1200]})
    msgs.append({"role": "user", "content": message})

    called: list[str] = []
    pending_action: dict | None = None
    headers = {"Authorization": f"Bearer {api_key}"}

    for _ in range(4):
        payload = {
            "model": model,
            "messages": msgs,
            "tools": tools,
            "tool_choice": "auto",
            "temperature": 0.2,
            "max_tokens": 900,
        }
        res = _json_post(url, headers, payload)
        choice = (res.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        tcs = msg.get("tool_calls") or []
        if not tcs:
            text = (msg.get("content") or "").strip()
            if not text:
                raise ValueError(f"Empty {provider} response")
            return text, called, pending_action

        msgs.append(msg)
        for tc in tcs:
            fn = tc.get("function") or {}
            name = fn.get("name", "")
            raw_args = fn.get("arguments") or "{}"
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
            except ValueError:
                args = {}
            out, act = exec_tool(name, args)
            called.append(name)
            if act:
                pending_action = act
            msgs.append({
                "role": "tool",
                "tool_call_id": tc.get("id", name),
                "content": json.dumps(out, default=str),
            })

    raise ValueError(f"{provider} exceeded max tool steps")


# ---------- Built-in Zero-Key Smart Local Agent Engine ----------

def _pick_mode(text: str, default: str = "cash") -> str:
    low = text.lower()
    if "upi" in low or "gpay" in low or "phonepe" in low or "paytm" in low:
        return "upi"
    if "card" in low:
        return "card"
    if "credit" in low or "udhaar" in low or "udhar" in low or "due" in low:
        return "credit"
    return default


def _guess_expense_category(text: str) -> str:
    low = text.lower()
    if any(w in low for w in ("eb", "electric", "current", "power")):
        return "electricity"
    if "rent" in low or "vadagai" in low:
        return "rent"
    if any(w in low for w in ("salary", "sambalam", "staff", "wage")):
        return "salary"
    if any(w in low for w in ("auto", "petrol", "diesel", "transport", "delivery", "travel")):
        return "transport"
    if any(w in low for w in ("repair", "service", "clean", "maintenance")):
        return "maintenance"
    return "general"


def _clean_phrase(s: str) -> str:
    return " ".join(re.sub(r"\s+", " ", s or "").strip(" ,.-:").split())


def _parse_local_bill(msg: str) -> dict | None:
    """Parse natural bill commands like 'bill Ravi 9876543210 2 Basmati Rice upi'."""
    phone_m = re.search(r"\b(\d{10})\b", msg)
    if not phone_m:
        return None
    phone = phone_m.group(1)
    before = msg[:phone_m.start()].strip()
    after = msg[phone_m.end():].strip()

    # Extract customer name from text before phone (strip leading keywords like bill/sell/for/to)
    cname = re.sub(r"^(?:create\s+bill|new\s+bill|make\s+bill|bill|sell|invoice|to|for|customer)\s+", "", before, flags=re.I)
    cname = re.sub(r"\s+(?:ku|kaaga|to|for|phone|ph|mobile)\s*$", "", cname, flags=re.I)
    cname = _clean_phrase(cname)
    if not cname:
        cname = "Customer"

    mode = _pick_mode(msg, default="cash")
    # Strip trailing payment/action words from items clause
    items_str = re.sub(r"^(?:ku|for|items?|buy|order)\s+", "", after, flags=re.I)
    items_str = re.sub(r"\b(?:by|via|mode|payment|in)?\s*(?:cash|upi|gpay|card|credit|udhaar)\b", "", items_str, flags=re.I)
    items_str = re.sub(r"\b(?:bill\s+podu|podu|create\s+bill|save|bill|please|pls)\b", "", items_str, flags=re.I)

    items = []
    for chunk in re.split(r"\s*(?:,|&|\band\b|\+)\s*", items_str):
        chunk = _clean_phrase(chunk)
        if not chunk:
            continue
        m_qty_first = re.match(r"^(\d+(?:\.\d+)?)(?:\s*(?:x|\*)\s*|\s+)(.+)$", chunk, flags=re.I)
        m_qty_last = re.match(r"^(.+?)\s+(?:(?:x|\*)\s*)?(\d+(?:\.\d+)?)\s*(?:pcs|pc|nos)?$", chunk, flags=re.I)
        if m_qty_first:
            items.append({"product_query": _clean_phrase(m_qty_first.group(2)), "qty": float(m_qty_first.group(1))})
        elif m_qty_last:
            items.append({"product_query": _clean_phrase(m_qty_last.group(1)), "qty": float(m_qty_last.group(2))})
        else:
            items.append({"product_query": chunk, "qty": 1.0})

    if not items:
        return None
    return {
        "customer_name": cname,
        "customer_phone": phone,
        "payment_mode": mode,
        "discount": 0,
        "items": items,
    }


def _parse_local_expense(msg: str) -> dict | None:
    """Parse expense commands like 'add expense EB bill 1500 upi'."""
    low = msg.lower()
    if not any(w in low for w in ("add expense", "expense add", "record expense", "selavu", "kharcha", "expense ")):
        return None
    m_amt = re.search(r"(?:rs\.?|₹)?\s*(\d+(?:\.\d+)?)\s*(?:rs\.?|rupees?|inr)?", msg, flags=re.I)
    if not m_amt:
        return None
    amount = float(m_amt.group(1))
    if amount <= 0:
        return None
    mode = _pick_mode(msg, default="cash")
    if mode == "credit":
        mode = "cash"
    cleaned = msg[:m_amt.start()] + " " + msg[m_amt.end():]
    cleaned = re.sub(
        r"\b(add|record|save|create|expense|expenses|selavu|kharcha|la|ku|for|by|via|cash|upi|card|rs|rupees|inr|pannu|please)\b",
        " ",
        cleaned,
        flags=re.I,
    )
    title = _clean_phrase(cleaned) or "Shop Expense"
    cat = _guess_expense_category(msg)
    return {
        "title": title[:120],
        "amount": amount,
        "category": cat,
        "payment_mode": mode,
        "notes": f"Added via NexaAI ({mode.upper()})",
    }


def _parse_local_restock(msg: str) -> dict | None:
    """Parse restock commands like 'restock Basmati Rice 20' or 'add stock Sugar 1kg 15'."""
    low = msg.lower()
    if not any(w in low for w in ("restock", "add stock", "stock add", "increase stock")):
        return None
    # Strip command prefix so numbers inside product names like "Rice 1kg" aren't confused unless at end
    stripped = re.sub(r"^(?:please\s+)?(?:restock|add\s+stock|stock\s+add|increase\s+stock)\s+", "", msg.strip(), flags=re.I)
    stripped = re.sub(r"\b(?:stock|add|pannu|please|qty|quantity)\b", " ", stripped, flags=re.I)
    stripped = _clean_phrase(stripped)
    m = re.match(r"^(.+?)\s+(\d+(?:\.\d+)?)\s*(?:pcs|pc|kg|ltr|pkt|bag|box|btl)?$", stripped, flags=re.I)
    if not m:
        m2 = re.match(r"^(\d+(?:\.\d+)?)\s*(?:pcs|pc|kg|ltr|pkt|bag|box|btl)?\s+(.+)$", stripped, flags=re.I)
        if not m2:
            return None
        qty, pq = float(m2.group(1)), _clean_phrase(m2.group(2))
    else:
        pq, qty = _clean_phrase(m.group(1)), float(m.group(2))
    if not pq or qty <= 0:
        return None
    return {"product_query": pq, "qty": qty}


def _run_local_agent(message: str, ctx: dict, exec_tool) -> tuple[str, list[str], dict | None]:
    msg = message.strip()
    low = msg.lower()
    called: list[str] = []

    def call(name, args=None):
        called.append(name)
        return exec_tool(name, args or {})

    # 1. Action proposals (write intent)
    exp_args = _parse_local_expense(msg)
    if exp_args:
        if not ctx["isAdmin"]:
            return "Only shop Admins can record expenses.", called, None
        res, act = call("propose_expense", exp_args)
        if act:
            return (
                f"Expense ready: **{act['fields'][0]['value']}** ({_money(exp_args['amount'])} via {exp_args['payment_mode'].upper()}).\n"
                "Review the card below and click **Confirm & Execute** to save it.",
                called,
                act,
            )
        return res.get("error", "Could not prepare expense."), called, None

    restock_args = _parse_local_restock(msg)
    if restock_args:
        if not ctx["isAdmin"]:
            return "Only shop Admins can restock products.", called, None
        res, act = call("propose_restock", restock_args)
        if act:
            return (
                f"Restock ready for **{res['product']['name']}** (+{restock_args['qty']} {res['product']['unit']}).\n"
                "Click **Confirm & Execute** below to update stock.",
                called,
                act,
            )
        return res.get("error", "Could not match product for restock."), called, None

    if any(w in low for w in ("bill ", "invoice", "sell ", "bill podu")):
        bill_args = _parse_local_bill(msg)
        if bill_args:
            res, act = call("propose_bill", bill_args)
            if act:
                return (
                    f"Bill preview ready for **{bill_args['customer_name']}** ({bill_args['customer_phone']}) — Total **{_money(res['total'])}**.\n"
                    "Click **Confirm & Execute** below to create and save this bill.",
                    called,
                    act,
                )
            return res.get("error", "Could not prepare bill."), called, None

    # 2. Read & insight queries
    if any(w in low for w in ("low stock", "out of stock", "reorder", "shortage", "kammi", "alert")):
        out_only = "out of stock" in low
        res, _ = call("get_low_stock_products", {"include_out_only": out_only})
        items = res.get("items") or []
        if not items:
            return "All products are healthy above their low-stock limits right now.", called, None
        lines = [f"**{len(items)} product(s) need attention:**"]
        for it in items[:10]:
            tag = "OUT OF STOCK" if it["stock"] <= 0 else f"{it['stock']} {it['unit']} left"
            lines.append(f"- **{it['name']}** ({tag}, alert at {it['lowStockLimit']}) -> Suggested reorder: **+{it['suggestedReorder']} {it['unit']}**")
        return "\n".join(lines), called, None

    if any(w in low for w in ("udhaar", "udhar", "credit", "customer")):
        res, _ = call("get_udhaar_customers", {"only_pending": True})
        rows = res.get("customers") or []
        if not rows:
            return f"Total pending Udhaar is **{_money(0)}** — no customers owe credit right now.", called, None
        lines = [f"Total Pending Udhaar: **{_money(res.get('totalPending', 0))}** ({len(rows)} customers):"]
        for c in rows[:8]:
            lines.append(f"- **{c['name']}** ({c['phone']}): **{_money(c['creditBalance'])}**")
        return "\n".join(lines), called, None

    if any(w in low for w in ("supplier", "due", "payable")):
        if not ctx["isAdmin"]:
            return "Supplier dues are visible to Admins only.", called, None
        res, _ = call("get_supplier_dues", {})
        rows = res.get("suppliers") or []
        if not rows:
            return f"No supplier dues pending (**{_money(0)}**).", called, None
        lines = [f"Total Supplier Payable Due: **{_money(res.get('totalDue', 0))}**:"]
        for s in rows[:8]:
            lines.append(f"- **{s['name']}** ({s['phone']}): **{_money(s['dueBalance'])}**")
        return "\n".join(lines), called, None

    if any(w in low for w in ("expense", "selavu", "kharcha", "spend")):
        if not ctx["isAdmin"]:
            return "Expense reports are visible to Admins only.", called, None
        res, _ = call("get_recent_expenses", {"limit": 8})
        summ, _ = call("get_shop_summary", {})
        exps = res.get("expenses") or []
        em = summ.get("expensesMonth") or {}
        et = summ.get("expensesToday") or {}
        lines = [f"Expenses — Today: **{_money(et.get('total'))}** ({et.get('count', 0)}), This Month: **{_money(em.get('total'))}** ({em.get('count', 0)})."]
        for x in exps[:6]:
            lines.append(f"- {x['date']}: **{x['title']}** ({x['category']}, {x['paymentMode'].upper()}) — **{_money(x['amount'])}**")
        return "\n".join(lines), called, None

    if any(w in low for w in ("top", "high", "low sell", "best", "slow", "seller")):
        summ, _ = call("get_shop_summary", {})
        is_today = "today" in low or "inniku" in low
        ps = summ.get("productSalesToday" if is_today else "productSalesMonth") or {}
        period_lbl = "Today" if is_today else "This Month"
        high = ps.get("high") or []
        low_p = ps.get("low") or []
        lines = [f"**Product Performance ({period_lbl}):**"]
        lines.append("Top Selling (High):")
        lines.extend([f"- **{p['name']}**: {p['qty']} {p['unit']} ({_money(p['revenue'])})" for p in high] or ["- No sales recorded yet."])
        lines.append("Slow Moving (Low):")
        lines.extend([f"- **{p['name']}**: {p['qty']} {p['unit']} ({_money(p['revenue'])})" for p in low_p] or ["- No products yet."])
        return "\n".join(lines), called, None

    if any(w in low for w in ("recent bill", "bills", "inv-", "invoice")):
        m_inv = re.search(r"(INV-\d+)", msg, flags=re.I)
        q = m_inv.group(1) if m_inv else ""
        res, _ = call("get_recent_bills", {"search": q, "limit": 6})
        bills = res.get("bills") or []
        if not bills:
            return "No matching bills found.", called, None
        lines = ["**Recent Bills:**"]
        for b in bills:
            ret = " [RETURNED]" if b.get("returned") else ""
            lines.append(f"- **{b['billNo']}**{ret} · {b['customerName'] or 'Walk-in'} ({b['paymentMode'].upper()}) — **{_money(b['total'])}**")
        return "\n".join(lines), called, None

    if any(w in low for w in ("search ", "find ", "price of", "stock of", "product ")):
        pq = re.sub(r"^(?:search|find|check|price\s+of|stock\s+of|product)\s+", "", msg, flags=re.I).strip()
        res, _ = call("search_products", {"query": pq})
        prods = res.get("products") or []
        if not prods:
            return f"No products matched '{pq}'.", called, None
        lines = [f"**Matching Products ({len(prods)}):**"]
        for p in prods[:8]:
            lines.append(f"- **{p['name']}** ({p['sku']}) — Sell: **{_money(p['price'])}**, Stock: **{p['stock']} {p['unit']}**, GST: {p['gstPercent']}%")
        return "\n".join(lines), called, None

    # Default or sales/profit/summary question -> return comprehensive live summary
    if any(w in low for w in ("sale", "profit", "summary", "dashboard", "today", "month", "inniku", "evlo", "report", "status", "help", "hi", "hello")):
        summ, _ = call("get_shop_summary", {})
        td = summ.get("today") or {}
        mo = summ.get("month") or {}
        pm_today = ", ".join(
            f"{m['mode'].upper()}: {_money(m['total'])}"
            for m in (summ.get("paymentsToday") or []) if m.get("total", 0) > 0
        ) or "No payments today"
        lines = [
            f"**{ctx['shopName']} — Live Snapshot:**",
            f"- **Today's Sales**: **{_money(td.get('total'))}** ({td.get('count', 0)} bills) | {pm_today}",
            f"- **This Month Sales**: **{_money(mo.get('total'))}** ({mo.get('count', 0)} bills)",
        ]
        if ctx["isAdmin"]:
            em = summ.get("expensesMonth") or {}
            lines.append(f"- **Monthly Net Profit**: **{_money(mo.get('profit'))}** | Expenses: **{_money(em.get('total'))}** | Supplier Dues: **{_money(summ.get('supplierDueTotal'))}**")
        lines.append(f"- **Pending Customer Udhaar**: **{_money(summ.get('udhaarTotal'))}**")
        lines.append(f"- **Inventory**: {summ.get('productCount', 0)} products ({summ.get('lowStockCount', 0)} low stock, {summ.get('outOfStockCount', 0)} out of stock)")
        if "help" in low or "hi" in low or "hello" in low:
            lines.append("\nTry asking: *\"Low stock & reorder\"*, *\"Top sellers\"*, *\"Pending Udhaar\"*, *\"bill Ravi 9876543210 2 Sugar 1kg upi\"*, or *\"add expense EB bill 1200 upi\"*.")
        return "\n".join(lines), called, None

    # Fallback: try product search before showing summary help
    res, _ = call("search_products", {"query": msg})
    prods = res.get("products") or []
    if prods:
        lines = [f"**Products matching '{msg}':**"]
        for p in prods[:6]:
            lines.append(f"- **{p['name']}** ({p['sku']}) — Sell: **{_money(p['price'])}**, Stock: **{p['stock']} {p['unit']}**")
        return "\n".join(lines), called, None

    return (
        "I didn't fully understand that request. Try:\n"
        "- **Insights**: `Today's sales`, `Low stock & reorder`, `Top sellers`, `Pending Udhaar`, `Monthly profit`\n"
        "- **Actions**: `bill Ravi 9876543210 2 Basmati Rice upi`, `add expense EB bill 1200 upi`, `restock Sugar 1kg 20`"
    ), called, None


def run_agent_chat(message: str, history: list, ctx: dict, exec_tool) -> dict:
    """Route chat turn across configured free cloud LLMs, falling back cleanly to Local Agent."""
    st = provider_status()
    errors = []

    for prov in st["providers"]:
        pid = prov["id"]
        if pid == "local":
            break
        try:
            if pid == "gemini":
                reply, called, act = _run_gemini(message, history, ctx, exec_tool)
            else:
                reply, called, act = _run_openai_compat(pid, message, history, ctx, exec_tool)
            return {
                "reply": reply,
                "provider": pid,
                "engineLabel": prov["label"],
                "toolCalls": [_TOOL_LABELS.get(c, c) for c in dict.fromkeys(called)],
                "pendingAction": act,
            }
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, ValueError, KeyError) as exc:
            errors.append(f"{pid}: {exc}")
            continue

    reply, called, act = _run_local_agent(message, ctx, exec_tool)
    return {
        "reply": reply,
        "provider": "local",
        "engineLabel": "Smart Local Engine (Free)" + (" (Fallback)" if errors else ""),
        "toolCalls": [_TOOL_LABELS.get(c, c) for c in dict.fromkeys(called)],
        "pendingAction": act,
    }
