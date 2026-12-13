"""MCP server for AI agents: read the shop's money, and (with a write key) add expenses.

Streamable HTTP, JSON responses only: POST /mcp/ with a JSON-RPC message, header `Authorization: Bearer <key>`.
Keys are made on /team/members/ (only a hash is stored). Everything an agent adds waits in รอตรวจ
for the accountant; agents can't delete, close a month, review, or mark money as sent. Every call is logged (AgentLog).

Connect Claude Code:  claude mcp add --transport http june https://junedessert.com/mcp/ --header "Authorization: Bearer <key>"
"""

import base64
import binascii
import hashlib
import json
from datetime import date, time
from decimal import Decimal, InvalidOperation
from typing import Any

from django.core.files.base import ContentFile
from django.db import transaction
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from menu import books
from menu.models import AgentLog, AgentToken, Expense, ExpenseItem, ExpensePhoto, MonthClose, TeamMember

PROTOCOL = "2025-06-18"
MAX_IMAGE = 10 * 1024 * 1024
CATS = dict(Expense.CATEGORIES)
PAID = {"bank": "จ่ายจากบัญชีร้าน", "cash": "เงินสดร้าน", "own": "เงินตัวเองของคนจ่าย ร้านคืนให้", "invest": "เงินตัวเองของหุ้นส่วน นับเป็นเงินลงทุน ไม่ต้องคืน"}


class ToolError(Exception):
    pass


def token_hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def _n(v: Decimal) -> float:
    return float(v)


def _month(s: str | None) -> date:
    return books.parse_month(s, timezone.localdate())


def _expense_json(e: Expense) -> dict[str, Any]:
    return {"id": e.pk, "date": e.date.isoformat(), "time": e.paid_time.strftime("%H:%M") if e.paid_time else None, "note": e.note, "amount": _n(e.amount), "category": e.category, "category_th": e.get_category_display(),
            "paid_from": e.paid_from, "payer": (e.payer.team.name if e.payer and hasattr(e.payer, "team") else None) if e.paid_from in ("own", "invest") else "shop",
            "has_receipt": bool(e.receipt), "pictures": (1 if e.receipt else 0) + e.photos.count(), "reviewed": bool(e.reviewed_at), "by_agent": e.agent.name if e.agent else None,
            "items": [{"name": i.name, "amount": _n(i.amount), "category": i.category, "not_shop": i.not_shop} for i in e.items.all()]}


# ---------------------------------------------------------------- tools


def t_shop_money(tok: AgentToken, a: dict) -> dict:  # noqa: ARG001
    m = books.shop_money()
    return {"net": _n(m.net), "in_bank_and_cash": _n(m.have), "owed_to_team": [{"name": t.name if t else None, "amount": _n(v)} for t, v in m.owe],
            "invested": _n(m.invested), "capital": [{"name": c.member.name, "share_pct": _n(c.pct), "should_put": _n(c.should), "put": _n(c.put), "gap": _n(c.gap)} for c in m.capital],
            "transfers_needed": [{"from": x.sender.name, "to": x.receiver.name, "amount": _n(x.amount)} for x in m.moves]}


def t_month_summary(tok: AgentToken, a: dict) -> dict:  # noqa: ARG001
    mb = books.month_books(_month(a.get("month")))
    return {"month": f"{mb.month:%Y-%m}", "label": mb.label, "income": _n(mb.income), "spend": _n(mb.spend), "profit": _n(mb.profit), "boxes": mb.boxes,
            "by_category": [{"category": k, "category_th": CATS.get(k, k), "amount": _n(v)} for k, v in mb.by_category], "closed": mb.closed,
            "bills": [{"name": d.bill.name, "amount": _n(d.bill.amount), "due": d.due.isoformat(), "paid": bool(d.paid)} for d in books.bills_for(mb.month)]}


def t_list_expenses(tok: AgentToken, a: dict) -> dict:  # noqa: ARG001
    qs = Expense.objects.select_related("paid_by__team", "created_by__team", "agent").prefetch_related("items")
    if a.get("month"):
        m = _month(a["month"])
        qs = qs.filter(date__gte=m, date__lte=books.month_end(m))
    if a.get("unreviewed_only"):
        qs = qs.filter(reviewed_at__isnull=True)
    limit = max(1, min(int(a.get("limit") or 50), 200))
    return {"expenses": [_expense_json(e) for e in qs[:limit]]}


def t_list_members(tok: AgentToken, a: dict) -> dict:  # noqa: ARG001
    return {"members": [{"name": t.name, "partner": t.is_partner, "share_pct": _n(t.share_pct), "accountant": t.is_accountant} for t in TeamMember.objects.filter(user__is_active=True)],
            "categories": CATS, "paid_from": PAID}


def _dec(v: Any, field: str) -> Decimal:
    try:
        d = Decimal(str(v).replace(",", ""))
    except (InvalidOperation, ValueError) as e:
        raise ToolError(f"{field} must be a number") from e
    if not d.is_finite() or d <= 0:
        raise ToolError(f"{field} must be more than 0")
    return d.quantize(Decimal("0.01"))


def _image(b64: str | None, name: str | None) -> ContentFile | None:
    if not b64:
        return None
    try:
        raw = base64.b64decode(b64.split(",", 1)[-1], validate=True)
    except (binascii.Error, ValueError) as e:
        raise ToolError("receipt_base64 is not base64") from e
    if len(raw) > MAX_IMAGE:
        raise ToolError("receipt image is over 10MB")
    kind = "png" if raw[:8] == b"\x89PNG\r\n\x1a\n" else "jpg" if raw[:3] == b"\xff\xd8\xff" else "webp" if raw[8:12] == b"WEBP" else None
    if not kind:
        raise ToolError("receipt must be a JPEG, PNG or WebP image")
    return ContentFile(raw, name=f"{(name or 'receipt').rsplit('.', 1)[0][:40]}.{kind}")


def _items(rows: Any) -> list[ExpenseItem]:
    out = []
    for i, r in enumerate(rows or []):
        if not isinstance(r, dict) or not str(r.get("name", "")).strip():
            raise ToolError(f"items[{i}] needs a name")
        cat = r.get("category") or "ingredients"
        if cat not in CATS:
            raise ToolError(f"items[{i}].category must be one of {list(CATS)}")
        out.append(ExpenseItem(name=str(r["name"]).strip()[:120], amount=_dec(r.get("amount"), f"items[{i}].amount"), category=cat, not_shop=bool(r.get("not_shop")), pos=i))
    return out


def _time(v: Any) -> time | None:
    if v in (None, ""):
        return None
    try:
        return time.fromisoformat(str(v).strip()).replace(second=0, microsecond=0)
    except ValueError as e:
        raise ToolError("time must be HH:MM") from e


def t_add_expense(tok: AgentToken, a: dict) -> dict:
    amount = _dec(a.get("amount"), "amount")
    paid_time = _time(a.get("time"))
    cat = a.get("category") or "ingredients"
    if cat not in CATS:
        raise ToolError(f"category must be one of {list(CATS)}")
    paid = a.get("paid_from") or "bank"
    if paid not in PAID:
        raise ToolError(f"paid_from must be one of {list(PAID)}")
    try:
        d = date.fromisoformat(a.get("date") or timezone.localdate().isoformat())
    except ValueError as e:
        raise ToolError("date must be YYYY-MM-DD") from e
    if d > timezone.localdate():
        raise ToolError("date is in the future")
    if MonthClose.is_closed(d):
        raise ToolError("that month is closed")
    payer = None
    if paid in ("own", "invest"):
        payer = TeamMember.objects.filter(name=(a.get("payer") or "").strip(), user__is_active=True).select_related("user").first()
        if not payer:
            raise ToolError(f"payer must be a team member's name: {list(TeamMember.objects.values_list('name', flat=True))}")
        if paid == "invest" and not payer.is_partner:
            raise ToolError("only partners can put money in as invest; use own")
    items = _items(a.get("items"))
    shop = sum((i.amount for i in items if not i.not_shop), Decimal(0))
    if items and shop != amount:
        raise ToolError(f"items for the shop add up to {shop}, not amount {amount}")
    img = _image(a.get("receipt_base64"), a.get("receipt_filename"))
    with transaction.atomic():
        e = Expense(date=d, paid_time=paid_time, amount=amount, category=cat, note=str(a.get("note") or "")[:160], paid_from=paid, created_by=tok.user,
                    paid_by=payer.user if payer and payer.user_id != tok.user_id else None, bought_at="" if img else str(a.get("bought_at") or "")[:120], agent=tok)
        if img:
            e.receipt.save(img.name, img, save=False)
        e.save()
        for i in items:
            i.expense = e
        ExpenseItem.objects.bulk_create(items)
    return {"created": _expense_json(e), "note": "waiting in รอตรวจ for the accountant"}


def t_attach_receipt(tok: AgentToken, a: dict) -> dict:
    e = Expense.objects.filter(pk=a.get("expense_id"), agent=tok, reviewed_at__isnull=True).first()
    if not e:
        raise ToolError("only an expense this key added, not reviewed yet")
    img = _image(a.get("receipt_base64"), a.get("receipt_filename"))
    if not img:
        raise ToolError("receipt_base64 is required")
    if e.receipt:  # already has one: this is one more picture (a slip next to the receipt)
        ExpensePhoto(expense=e).image.save(img.name, img, save=True)
    else:
        e.receipt.save(img.name, img, save=False)
        e.bought_at = ""
        e.save(update_fields=["receipt", "bought_at"])
    return {"updated": _expense_json(e)}


def t_set_paid_time(tok: AgentToken, a: dict) -> dict:
    """The time on the slip, for sorting. Only the accountant's key; it doesn't send the expense back to รอตรวจ."""
    if not (tok.user.is_superuser or TeamMember.objects.filter(user=tok.user, is_accountant=True).exists()):  # same rule as the team pages
        raise ToolError("only the accountant's key can set the time")
    e = Expense.objects.filter(pk=a.get("expense_id")).first()
    if not e:
        raise ToolError("no such expense")
    if MonthClose.is_closed(e.date):
        raise ToolError("that month is closed")
    e.paid_time = _time(a.get("time"))
    e.save(update_fields=["paid_time"])
    return {"updated": _expense_json(e)}


_month_arg = {"month": {"type": "string", "description": "YYYY-MM (default: this month)"}}
_item = {"type": "object", "properties": {"name": {"type": "string"}, "amount": {"type": "number"}, "category": {"type": "string", "enum": list(CATS)},
                                          "not_shop": {"type": "boolean", "description": "crossed out / personal: not counted"}}, "required": ["name", "amount"]}
TOOLS: dict[str, tuple[Any, bool, str, dict]] = {
    "shop_money": (t_shop_money, False, "Money now since the shop opened: bank+cash, what the shop owes the team, partners' capital by share %, and who must send whom.", {}),
    "month_summary": (t_month_summary, False, "One month: income, spend, profit, boxes sold, spend by category, monthly bills and whether they're paid.", _month_arg),
    "list_expenses": (t_list_expenses, False, "Expenses, newest first, with their receipt lines.",
                      _month_arg | {"unreviewed_only": {"type": "boolean"}, "limit": {"type": "integer", "description": "1-200, default 50"}}),
    "list_members": (t_list_members, False, "Team members (names to use as payer), expense categories and paid_from values.", {}),
    "add_expense": (t_add_expense, True,
                    "Add one expense (one receipt = one expense). It waits in รอตรวจ for the accountant. Read every line of the receipt; "
                    "lines crossed out are not_shop and are left out of amount. paid_from own/invest needs payer.",
                    {"amount": {"type": "number", "description": "baht the shop spent (shop lines only)"}, "date": {"type": "string", "description": "YYYY-MM-DD"},
                     "time": {"type": "string", "description": "HH:MM paid, from the slip"},
                     "note": {"type": "string"}, "category": {"type": "string", "enum": list(CATS)}, "paid_from": {"type": "string", "enum": list(PAID)},
                     "payer": {"type": "string", "description": "team member name when paid_from is own/invest"},
                     "bought_at": {"type": "string", "description": "where, when there is no receipt image"},
                     "receipt_base64": {"type": "string", "description": "JPEG/PNG/WebP, max 10MB"}, "receipt_filename": {"type": "string"},
                     "items": {"type": "array", "items": _item}}),
    "attach_receipt": (t_attach_receipt, True, "Attach a receipt image to an expense this key added (until it is reviewed). If it already has one, this adds another picture.",
                       {"expense_id": {"type": "integer"}, "receipt_base64": {"type": "string"}, "receipt_filename": {"type": "string"}}),
    "set_paid_time": (t_set_paid_time, True, "Set the time an expense was paid (HH:MM from its slip; empty clears it). Accountant's key only; it stays reviewed.",
                      {"expense_id": {"type": "integer"}, "time": {"type": "string", "description": "HH:MM"}}),
}
REQUIRED = {"add_expense": ["amount", "category"], "attach_receipt": ["expense_id", "receipt_base64"], "set_paid_time": ["expense_id"]}


def tools_for(tok: AgentToken) -> list[dict]:
    return [{"name": n, "description": d, "inputSchema": {"type": "object", "properties": p, "required": REQUIRED.get(n, [])},
             "annotations": {"readOnlyHint": not w}} for n, (_, w, d, p) in TOOLS.items() if tok.can_write or not w]


# ---------------------------------------------------------------- JSON-RPC over HTTP


def _err(i: Any, code: int, msg: str, status: int = 200) -> JsonResponse:
    return JsonResponse({"jsonrpc": "2.0", "id": i, "error": {"code": code, "message": msg}}, status=status)


def _ok(i: Any, result: dict) -> JsonResponse:
    return JsonResponse({"jsonrpc": "2.0", "id": i, "result": result}, json_dumps_params={"ensure_ascii": False})


def _auth(request: HttpRequest) -> AgentToken | None:
    h = request.headers.get("Authorization", "")
    if not h.startswith("Bearer ") or len(h) < 20:
        return None
    return AgentToken.objects.filter(token_hash=token_hash(h[7:].strip()), is_active=True, user__is_active=True).select_related("user").first()


@csrf_exempt
def endpoint(request: HttpRequest) -> HttpResponse:
    if request.method != "POST":
        return HttpResponse(status=405, headers={"Allow": "POST"})
    tok = _auth(request)
    if not tok:
        return HttpResponse(json.dumps({"error": "missing or wrong key"}), status=401, content_type="application/json",
                            headers={"WWW-Authenticate": 'Bearer realm="june"'})
    try:
        msg = json.loads(request.body or b"{}")
    except json.JSONDecodeError:
        return _err(None, -32700, "parse error", 400)
    if not isinstance(msg, dict):
        return _err(None, -32600, "send one JSON-RPC message per request", 400)
    i, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
    if i is None:  # notification (e.g. notifications/initialized)
        return HttpResponse(status=202)
    AgentToken.objects.filter(pk=tok.pk).update(last_used=timezone.now())
    if method == "initialize":
        return _ok(i, {"protocolVersion": params.get("protocolVersion") or PROTOCOL, "capabilities": {"tools": {}},
                       "serverInfo": {"name": "june-bakery-books", "version": "1"},
                       "instructions": "บัญชีร้าน June Bakery · amounts are baht · add_expense goes to รอตรวจ; the accountant approves it."})
    if method == "ping":
        return _ok(i, {})
    if method == "tools/list":
        return _ok(i, {"tools": tools_for(tok)})
    if method == "tools/call":
        name, args = params.get("name"), params.get("arguments") or {}
        spec = TOOLS.get(name)
        if not spec or (spec[1] and not tok.can_write):
            return _err(i, -32602, f"unknown tool {name}")
        logged = {k: (f"<{len(v)} chars>" if k == "receipt_base64" and isinstance(v, str) else v) for k, v in args.items()}
        try:
            out = spec[0](tok, args)
            AgentLog.objects.create(token=tok, tool=name, args=json.dumps(logged, ensure_ascii=False, default=str)[:4000], ok=True,
                                    result=json.dumps(out, ensure_ascii=False, default=str)[:300])
            return _ok(i, {"content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False, default=str)}], "structuredContent": out, "isError": False})
        except ToolError as e:
            AgentLog.objects.create(token=tok, tool=name, args=json.dumps(logged, ensure_ascii=False, default=str)[:4000], ok=False, result=str(e)[:300])
            return _ok(i, {"content": [{"type": "text", "text": str(e)}], "isError": True})
    return _err(i, -32601, f"method not found: {method}")
