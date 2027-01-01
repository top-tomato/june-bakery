"""หน้าทีมงาน /team/ (mock/liff-team.html): หลังร้านสำหรับคนในทีม เปิดใน LINE (LIFF) หรือเบราว์เซอร์

สิทธิ์เปิดปิดเป็นข้อต่อคน (TeamMember): รายรับ รายจ่าย หุ้นส่วน นักบัญชี หน้าไหนไม่มีสิทธิ์ = หน้า "ไม่มีสิทธิ์" (403)
เจ้าของ (superuser ของหลังร้านเดิม) เข้าได้ทุกหน้าแม้ยังไม่ได้เพิ่มตัวเองเป็นทีมงาน
แก้/ลบได้: นักบัญชีแก้ได้ทุกรายการ · คนอื่นแก้ได้แค่รายการที่ตัวเองจดวันนี้ · เดือนที่ปิดยอดแล้วแก้ไม่ได้ทั้งหมด
"""

import csv
import hashlib
import secrets
from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from functools import wraps
from typing import Any

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model, login
from django.db import transaction
from django.db.models import Count, F
from django.db.models.functions import Coalesce
from django.http import FileResponse, Http404, HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from menu import books, line_auth, line_bot, richmenu
from menu.models import AgentLog, AgentToken, CapitalMove, LinePerson, ClosedDay, Expense, ExpenseItem, ExpensePhoto, MonthClose, MonthlyBill, Order, OrderPhoto, Payout, Product, ShopInfo, TeamMember

INVITE_HOURS = 24
VIEWER, VIEWER_HOURS = "group_viewer", 12  # someone in the partners' LINE group, not bound yet: summary pages only
TH_DAYS_LONG = ["จันทร์", "อังคาร", "พุธ", "พฤหัสบดี", "ศุกร์", "เสาร์", "อาทิตย์"]
TH_MONTHS = ["ม.ค.", "ก.พ.", "มี.ค.", "เม.ย.", "พ.ค.", "มิ.ย.", "ก.ค.", "ส.ค.", "ก.ย.", "ต.ค.", "พ.ย.", "ธ.ค."]


def th_day(d: date) -> str:
    return f"{TH_DAYS_LONG[d.weekday()]} {d.day} {TH_MONTHS[d.month - 1]}"


# ---------------------------------------------------------------- who is asking


def member_of(request: HttpRequest) -> TeamMember | None:
    u = request.user
    if not u.is_authenticated or not u.is_active:
        return None
    tm = TeamMember.objects.filter(user=u).first()
    if tm:
        return tm
    if u.is_superuser:  # the owner: everything but a partner share, until added to the team
        return TeamMember(user=u, name=u.get_username(), can_income=True, can_expense=True, is_accountant=True)
    return None


def team_view(perm: str | None = None) -> Callable:
    """Login (LINE or password) + a TeamMember with at least one permission (+ `perm` if given). Passes `tm`."""

    def deco(view: Callable) -> Callable:
        @wraps(view)
        def wrapped(request: HttpRequest, *a: Any, **kw: Any) -> HttpResponse:
            go = liff_target(request)
            if go:
                return redirect(go)
            if not request.user.is_authenticated:
                return render(request, "team/login.html", {"liff": line_auth.enabled(), "liff_id": settings.LIFF_ID, "next": request.get_full_path(), "title": "เข้าสู่ระบบ"}, status=401)
            tm = member_of(request)
            if not tm or not tm.any_perm or (perm and not getattr(tm, perm)):
                return render(request, "team/noaccess.html", ctx(request, tm, "ไม่มีสิทธิ์"), status=403)
            return view(request, tm, *a, **kw)

        return wrapped

    return deco


def group_viewer(request: HttpRequest) -> bool:
    v = request.session.get(VIEWER)
    return isinstance(v, dict) and float(v.get("until", 0)) > timezone.now().timestamp()


def slip_view(view: Callable) -> Callable:
    """team_view, plus a group_viewer (not bound yet) sees receipts and slips like a partner: they are on the summary pages."""
    team = team_view()(view)

    @wraps(view)
    def wrapped(request: HttpRequest, *a: Any, **kw: Any) -> HttpResponse:
        if not member_of(request) and group_viewer(request):
            return view(request, TeamMember(name="กลุ่มหุ้นส่วน", is_partner=True), *a, **kw)
        return team(request, *a, **kw)

    return wrapped


def liff_target(request: HttpRequest) -> str | None:
    """A rich menu button opens liff.line.me/<id>/income/ and LINE lands on /team/?liff.state=/income/ :
    send the person on to /team/income/ (only paths under /team/)."""
    state = request.GET.get("liff.state", "")
    if not state.startswith("/") or state.startswith("//") or "\\" in state:
        return None
    target = "/team" + state
    if not url_has_allowed_host_and_scheme(target, allowed_hosts={request.get_host()}) or not target.startswith("/team/"):
        return None
    return target


def ctx(request: HttpRequest, tm: TeamMember | None, title: str, back: str | None = None, **more: Any) -> dict[str, Any]:
    today = timezone.localdate()
    badges = {}
    if tm and tm.is_accountant:  # counts for the side menu on a computer
        badges["review"] = Order.objects.filter(reviewed_at__isnull=True).count() + Expense.objects.filter(reviewed_at__isnull=True).count()
    if tm and tm.can_income:
        badges["prep"] = _prep_qs(today, today).filter(delivered_at__isnull=True).count()
    return {"tm": tm, "title": title, "back": back, "today": today, "today_label": th_day(today), "liff": line_auth.enabled(), "badges": badges} | more


def can_edit(tm: TeamMember, obj: Order | Expense) -> bool:
    when = obj.created_at.date() if isinstance(obj, Order) else obj.date
    if MonthClose.is_closed(when):
        return False
    if tm.is_accountant:
        return True
    return obj.created_by_id == tm.user_id and timezone.localtime(obj.created_at).date() == timezone.localdate()


def _dec(v: str | None) -> Decimal | None:
    try:
        d = Decimal(str(v or "").replace(",", "").strip())
    except InvalidOperation:
        return None
    return d if d.is_finite() else None


# ---------------------------------------------------------------- login with LINE + linking


@require_POST
def auth_line(request: HttpRequest) -> JsonResponse:
    claims = line_auth.id_token_claims(request.POST.get("id_token", "")) or {}
    sub = claims.get("sub")
    tm = TeamMember.objects.filter(line_user_id=sub, user__is_active=True).select_related("user").first() if sub else None
    if not tm:
        if not sub:
            return JsonResponse({"ok": False, "error": "เข้าสู่ระบบด้วย LINE ไม่สำเร็จ ลองปิดแล้วเปิดใหม่"}, status=403)
        # not in the team yet: note the name so the accountant can bind them on the team page (no invite link)
        now = timezone.now()
        lp, _ = LinePerson.objects.get_or_create(line_user_id=sub)
        lp.name = str(claims.get("name") or lp.name)[:100]
        lp.picture = str(claims.get("picture") or lp.picture)[:500]
        lp.seen_at = lp.fetched_at = now
        lp.save()
        if line_bot.in_group(sub):  # in the partners' group: may look at the summary pages before being bound
            request.session[VIEWER] = {"sub": sub, "until": (now + timedelta(hours=VIEWER_HOURS)).timestamp()}
            return JsonResponse({"ok": True})
        return JsonResponse({"ok": False, "error": "ยังไม่ได้เปิดสิทธิ์ ส่งชื่อ LINE ให้นักบัญชีแล้ว รอเปิดสิทธิ์แล้วกดใหม่อีกครั้ง"}, status=403)
    richmenu.sync_member(tm)  # keeps the menu right even for people linked before menus existed
    login(request, tm.user, backend="django.contrib.auth.backends.ModelBackend")
    return JsonResponse({"ok": True})


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_invite(tm: TeamMember) -> str:
    token = secrets.token_urlsafe(24)
    tm.invite_hash = _hash(token)
    tm.invite_expires = timezone.now() + timedelta(hours=INVITE_HOURS)
    tm.save(update_fields=["invite_hash", "invite_expires"])
    return token


def link(request: HttpRequest, token: str) -> HttpResponse:
    tm = TeamMember.objects.filter(invite_hash=_hash(token), invite_expires__gt=timezone.now()).select_related("user").first()
    if not tm:
        return render(request, "team/link.html", {"bad": True, "title": "ลิงก์ใช้ไม่ได้"}, status=404)
    if request.method == "POST":
        sub = line_auth.verify_id_token(request.POST.get("id_token", ""))
        if not sub:
            return JsonResponse({"ok": False, "error": "ยืนยันกับ LINE ไม่ผ่าน ลองเปิดลิงก์ในแอป LINE อีกครั้ง"}, status=400)
        if TeamMember.objects.filter(line_user_id=sub).exclude(pk=tm.pk).exists():
            return JsonResponse({"ok": False, "error": "LINE นี้ผูกกับคนอื่นในทีมอยู่แล้ว"}, status=409)
        if tm.line_user_id and tm.line_user_id != sub:  # moved to another LINE: the old one gets the shop menu back
            richmenu.unlink(tm.line_user_id)
        tm.line_user_id = sub
        tm.invite_hash, tm.invite_expires = "", None
        tm.save(update_fields=["line_user_id", "invite_hash", "invite_expires"])
        tm.user.is_active = True
        tm.user.save(update_fields=["is_active"])
        richmenu.sync_member(tm)
        login(request, tm.user, backend="django.contrib.auth.backends.ModelBackend")
        return JsonResponse({"ok": True, "next": reverse("team:home")})
    return render(request, "team/link.html", {"member": tm, "title": "ผูกบัญชี LINE", "liff": line_auth.enabled(), "liff_id": settings.LIFF_ID, "post_url": request.path})


# ---------------------------------------------------------------- home


@team_view()
def home(request: HttpRequest, tm: TeamMember) -> HttpResponse:
    today = timezone.localdate()
    c = ctx(request, tm, "หลังร้าน")
    if tm.can_income:
        c["prep"] = _prep_qs(today, today)
    if tm.can_income or tm.can_expense:
        c["mine"] = _mine(tm, today, today)
    if tm.is_partner or tm.is_accountant:
        c["mb"] = books.month_books(today)
        c["money"] = books.shop_money()
        c["bills"] = books.bills_for(today)
    if tm.is_partner:
        partners, _ = books.split(c["mb"])
        c["my_share"] = next((s for s in partners if s.member.pk == tm.pk), None)
    if tm.is_accountant:
        c["to_review"] = _review_items("all")
        last = books.month_of(today - timedelta(days=today.day))
        c["last_month"] = last
        c["last_closed"] = MonthClose.is_closed(last)
        c["last_label"] = books.month_label(last)
    return render(request, "team/home.html", c)


# ---------------------------------------------------------------- income (orders)


@team_view("can_income")
def income(request: HttpRequest, tm: TeamMember, pk: int | None = None) -> HttpResponse:
    o = get_object_or_404(Order, pk=pk) if pk else None
    if o and not can_edit(tm, o):
        messages.error(request, "แก้รายการนี้ไม่ได้แล้ว (เลยวันที่จด หรือปิดยอดเดือนแล้ว) บอกนักบัญชี")
        return redirect("team:mine")
    products = list(Product.objects.filter(is_active=True))
    people = list(TeamMember.objects.all())  # for "รับเงินโดย"
    if request.method == "POST":
        p = request.POST
        if MonthClose.is_closed(timezone.localdate()) and not o:
            messages.error(request, "เดือนนี้ปิดยอดแล้ว จดเพิ่มไม่ได้")
            return redirect("team:home")
        o = o or Order(created_by=request.user)
        other = p.get("product") == "other"
        prod = None if other else Product.objects.filter(pk=p.get("product")).first() or (products[0] if products else None)
        o.kind = "pre" if p.get("kind") == "pre" else "now"
        o.product = prod
        o.product_name = (p.get("product_name") or "").strip()[:120] if other else prod.full_name if prod else (o.product_name or "ขนม")
        if other and not o.product_name:
            messages.error(request, "พิมพ์ชื่อขนม")
            return render(request, "team/income.html", ctx(request, tm, "+ รายรับ", "team:home", o=o, products=products, people=people, pickup=p))
        got_today = p.get("got_date") == timezone.localdate().isoformat() and not p.get("got_time")
        if tm.is_accountant and p.get("got_date") and not (got_today and not o.pk):  # the accountant writes down money that came in on an earlier day
            try:
                at = timezone.make_aware(datetime.combine(date.fromisoformat(p["got_date"]), time.fromisoformat(p.get("got_time") or "12:00")))
            except ValueError:
                at = None
            if not at or at > timezone.now():
                messages.error(request, "วันเวลาที่ได้เงินไม่ถูก")
                return render(request, "team/income.html", ctx(request, tm, "+ รายรับ", "team:home", o=o, products=products, people=people, pickup=p))
            if MonthClose.is_closed(timezone.localtime(at).date()):
                messages.error(request, "เดือนนั้นปิดยอดแล้ว")
                return render(request, "team/income.html", ctx(request, tm, "+ รายรับ", "team:home", o=o, products=products, people=people, pickup=p))
            o.created_at = at
        try:
            o.qty = max(1, int(p.get("qty", "1")))
        except ValueError:
            o.qty = 1
        price = _dec(p.get("unit_price"))
        o.unit_price = int(price) if price is not None and price >= 0 else (prod.price if prod and prod.price is not None else 0)
        o.channel = p.get("channel") if p.get("channel") in dict(Order.CHANNELS) else "line"
        o.payment = p.get("payment") if p.get("payment") in dict(Order.PAYMENTS) else "transfer"
        o.who = (p.get("who") or "").strip()[:120]
        got = p.get("got_by", "")  # empty = บัญชีร้าน
        o.got_by_id = got_m.user_id if got.isdigit() and (got_m := TeamMember.objects.filter(user_id=got).first()) else None
        o.note = (p.get("note") or "").strip()[:160]
        o.pickup_at = None
        if o.kind == "pre":
            try:
                d = date.fromisoformat(p.get("pickup_date", ""))
                t = time.fromisoformat(p.get("pickup_time") or "10:00")
                o.pickup_at = timezone.make_aware(datetime.combine(d, t))
            except ValueError:
                pass
            if o.pickup_at and ClosedDay.objects.filter(date=timezone.localtime(o.pickup_at).date()).exists():
                messages.error(request, "วันนั้นร้านหยุด เลือกวันอื่นนะ")
                return render(request, "team/income.html", ctx(request, tm, "+ รายรับ", "team:home", o=o, products=products, people=people, pickup=p))
        try:
            o.full_clean(exclude=["product", "created_by", "reviewed_by"])
        except forms.ValidationError as e:
            messages.error(request, next(iter(e.messages), "ข้อมูลไม่ครบ"))
            return render(request, "team/income.html", ctx(request, tm, "+ รายรับ", "team:home", o=o, products=products, people=people, pickup=p))
        pics = request.FILES.getlist("slip")  # several at once: the first is the slip, the rest go under it
        if any(f.size > 10 * 1024 * 1024 for f in pics):
            messages.error(request, "รูปใหญ่เกิน 10MB")
            return render(request, "team/income.html", ctx(request, tm, "+ รายรับ", "team:home", o=o, products=products, people=people, pickup=p))
        if pics:
            o.slip = pics[0]
        o.reviewed_at = o.reviewed_by = None  # changed = check again
        o.query = ""
        o.save()
        for f in pics[1:]:
            OrderPhoto.objects.create(order=o, image=f, created_by=request.user)
        messages.success(request, "บันทึกรายรับแล้ว · รอนักบัญชีตรวจ")
        return redirect("team:mine")
    return render(request, "team/income.html", ctx(request, tm, "แก้รายรับ" if o else "+ รายรับ", "team:mine" if o else "team:home", o=o, products=products, people=people, pickup={}))


@team_view()
def income_detail(request: HttpRequest, tm: TeamMember, pk: int) -> HttpResponse:
    """One income: the facts and the customer's slip, like an expense's page."""
    o = get_object_or_404(Order.objects.select_related("created_by__team", "got_by__team", "reviewed_by__team"), pk=pk)
    if not (tm.is_accountant or tm.is_partner or tm.user_id == o.created_by_id):
        raise Http404
    can_pics = can_edit(tm, o) or (tm.user_id == o.created_by_id and not MonthClose.is_closed(timezone.localtime(o.created_at).date()))
    if request.method == "POST":
        act = request.POST.get("act")
        if act == "ok" and tm.is_accountant:
            o.reviewed_at, o.reviewed_by, o.query = timezone.now(), request.user, ""
            o.save(update_fields=["reviewed_at", "reviewed_by", "query"])
            messages.success(request, "ตรวจแล้ว")
        elif act == "photo" and can_pics:
            f = request.FILES.get("photo")
            if not f:
                messages.error(request, "เลือกรูปก่อน")
            elif f.size > 10 * 1024 * 1024:
                messages.error(request, "รูปใหญ่เกิน 10MB")
            elif not o.slip:  # the first picture is the slip itself
                o.slip = f
                o.save(update_fields=["slip"])
                messages.success(request, "แนบรูปแล้ว")
            else:
                OrderPhoto.objects.create(order=o, image=f, created_by=request.user)
                messages.success(request, "เพิ่มรูปแล้ว")
        elif act == "photo_del" and can_pics:
            pid = request.POST.get("photo", "")
            ph = OrderPhoto.objects.filter(order=o, pk=pid).first() if pid.isdigit() else None
            if ph:
                ph.image.delete(save=False)
                ph.delete()
                messages.success(request, "ลบรูปแล้ว")
        return redirect("team:income-detail", o.pk)
    return render(request, "team/income_detail.html", ctx(request, tm, f"รายรับ #{o.pk}", "team:ledger" if tm.is_accountant else "team:mine", o=o,
                                                          got=_name(o.got_by) if o.got_by_id else "บัญชีร้าน", can_fix=can_edit(tm, o),
                                                          can_pics=can_pics, photos=list(o.photos.all())))


def _prep_qs(a: date, b: date | None):  # noqa: ANN202
    qs = Order.objects.filter(kind="pre", pickup_at__gte=books._aware(a))
    if b:
        qs = qs.filter(pickup_at__lte=books._aware(b, end=True))
    return qs.order_by("pickup_at")


@team_view("can_income")
def prep(request: HttpRequest, tm: TeamMember) -> HttpResponse:
    today = timezone.localdate()
    which = request.GET.get("d", "today")
    a, b = {"today": (today, today), "tomorrow": (today + timedelta(days=1), today + timedelta(days=1))}.get(which, (today, None))
    rows = list(_prep_qs(a, b))
    days: dict[date, list[Order]] = {}
    for o in rows:
        days.setdefault(timezone.localtime(o.pickup_at).date(), []).append(o)
    counts = {k: _prep_qs(*v).count() for k, v in {"today": (today, today), "tomorrow": (today + timedelta(days=1),) * 2, "all": (today, None)}.items()}
    return render(request, "team/prep.html", ctx(request, tm, "ต้องเตรียม", "team:home", which=which, days=[(th_day(d), os, sum(o.qty for o in os)) for d, os in days.items()], counts=counts))


@team_view("can_income")
@require_POST
def delivered(request: HttpRequest, tm: TeamMember, pk: int) -> HttpResponse:
    o = get_object_or_404(Order, pk=pk)
    o.delivered_at = None if o.delivered_at else timezone.now()
    o.save(update_fields=["delivered_at"])
    return redirect(request.POST.get("next") or "team:prep")


# ---------------------------------------------------------------- expenses


class ExpenseForm(forms.ModelForm):
    class Meta:
        model = Expense
        fields = ["amount", "note", "category", "paid_from", "date", "paid_time", "receipt", "bought_at"]

    def clean_amount(self) -> Decimal:
        v = self.cleaned_data["amount"]
        if v is None or v <= 0:
            raise forms.ValidationError("ใส่จำนวนเงินก่อน")
        return v

    def clean_receipt(self):  # noqa: ANN201
        f = self.cleaned_data.get("receipt")
        if f and getattr(f, "size", 0) > 10 * 1024 * 1024:
            raise forms.ValidationError("รูปใหญ่เกิน 10MB")
        return f

    def clean_date(self) -> date:
        d = self.cleaned_data["date"]
        if MonthClose.is_closed(d):
            raise forms.ValidationError("เดือนนั้นปิดยอดแล้ว ลงรายการไม่ได้")
        if d > timezone.localdate():
            raise forms.ValidationError("วันที่ยังมาไม่ถึง")
        return d


@team_view("can_expense")
def expense(request: HttpRequest, tm: TeamMember, pk: int | None = None) -> HttpResponse:
    e = get_object_or_404(Expense, pk=pk) if pk else None
    if e and not can_edit(tm, e):
        messages.error(request, "แก้รายการนี้ไม่ได้แล้ว (เลยวันที่จด หรือปิดยอดเดือนแล้ว) บอกนักบัญชี")
        return redirect("team:mine")
    if request.method == "POST":
        form = ExpenseForm(request.POST, request.FILES, instance=e)
        if form.is_valid():
            x = form.save(commit=False)
            if not e:
                x.created_by = request.user
            if x.paid_from == "invest":
                x.paid_from = "own"
            if tm.is_accountant:  # the accountant writes down slips for everyone: say whose money it was
                pick = request.POST.get("paid_by", "")
                who = TeamMember.objects.filter(user_id=pick).select_related("user").first() if pick.isdigit() else None
                x.paid_by = who.user if who and x.paid_from == "own" and who.user_id != x.created_by_id else None
            # a partner's own money can be capital (ลงทุน) instead of a debt the shop pays back
            if x.paid_from == "own" and request.POST.get("own_kind") == "invest":
                payer = TeamMember.objects.filter(user_id=x.paid_by_id or x.created_by_id or request.user.pk).first()
                if (payer and payer.is_partner) or (not payer and tm.is_partner):
                    x.paid_from = "invest"
            if request.POST.get("no_receipt"):
                x.receipt = ""
            x.reviewed_at = x.reviewed_by = None
            x.query = ""
            x.save()
            messages.success(request, "บันทึกรายจ่ายแล้ว · รอนักบัญชีตรวจ")
            return redirect("team:mine")
        messages.error(request, next(iter(sum(form.errors.values(), [])), "ข้อมูลไม่ครบ"))
    else:
        # defaults are for a new expense only: an edit shows what was saved
        form = ExpenseForm(instance=e) if e else ExpenseForm(initial={"date": timezone.localdate(), "paid_from": "bank"})
    # partners' own money is capital unless they say the shop pays it back
    invest = (request.POST.get("own_kind") == "invest") if request.method == "POST" else (e.paid_from == "invest" if e else True)
    return render(request, "team/expense.html", ctx(request, tm, "แก้รายจ่าย" if e else "+ รายจ่าย", "team:mine" if e else "team:home", form=form, e=e, cats=Expense.CATEGORIES, froms=Expense.FORM_FROM,
                                                 partner_ids=list(TeamMember.objects.filter(is_partner=True).values_list("user_id", flat=True)),
                                                 payers=TeamMember.objects.select_related("user").order_by("name") if tm.is_accountant else [],
                                                 payer_id=(e.payer.pk if e and e.payer else request.user.pk), invest=invest))


@team_view()
def expense_detail(request: HttpRequest, tm: TeamMember, pk: int) -> HttpResponse:
    """One expense: the facts, the slip, and the lines on the receipt (optional)."""
    e = get_object_or_404(Expense.objects.select_related("created_by__team", "paid_by__team", "reviewed_by", "agent"), pk=pk)
    mine = tm.user_id in (e.created_by_id, e.paid_by_id)
    if not (tm.is_accountant or tm.is_partner or mine):
        raise Http404
    can_lines = can_edit(tm, e) or (mine and not MonthClose.is_closed(e.date))
    if request.method == "POST":
        act = request.POST.get("act")
        if act == "ok" and tm.is_accountant:
            e.reviewed_at, e.reviewed_by, e.query = timezone.now(), request.user, ""
            e.save(update_fields=["reviewed_at", "reviewed_by", "query"])
            messages.success(request, "ตรวจแล้ว")
        elif act == "items" and can_lines:
            names, amts, cats, nots = (request.POST.getlist(k) for k in ("i_name", "i_amount", "i_cat", "i_not"))
            keep = []
            for i, (n, a, c) in enumerate(zip(names, amts, cats, strict=False)):
                v = _dec(a)
                if n.strip() and v is not None:
                    keep.append(ExpenseItem(expense=e, name=n.strip()[:120], amount=v, category=c if c in dict(Expense.CATEGORIES) else "other",
                                            not_shop=str(i) in nots, pos=i))
            with transaction.atomic():
                e.items.all().delete()
                ExpenseItem.objects.bulk_create(keep)
            messages.success(request, f"บันทึกของในใบเสร็จ {len(keep)} บรรทัด")
        elif act == "photo" and can_lines:
            f = request.FILES.get("photo")
            if not f:
                messages.error(request, "เลือกรูปก่อน")
            elif f.size > 10 * 1024 * 1024:
                messages.error(request, "รูปใหญ่เกิน 10MB")
            elif not e.receipt:  # the first picture is the receipt itself
                e.receipt = f
                e.save(update_fields=["receipt"])
                messages.success(request, "แนบรูปแล้ว")
            else:
                ExpensePhoto.objects.create(expense=e, image=f, created_by=request.user)
                messages.success(request, "เพิ่มรูปแล้ว")
        elif act == "photo_del" and can_lines:
            ph = ExpensePhoto.objects.filter(expense=e, pk=request.POST.get("photo", "")).first() if request.POST.get("photo", "").isdigit() else None
            if ph:
                ph.image.delete(save=False)
                ph.delete()
                messages.success(request, "ลบรูปแล้ว")
        return redirect("team:expense-detail", e.pk)
    items = list(e.items.all())
    shop = sum((i.amount for i in items if not i.not_shop), Decimal(0))
    not_shop = sum((i.amount for i in items if i.not_shop), Decimal(0))
    by = {}
    for i in items:
        if not i.not_shop:
            by[i.get_category_display()] = by.get(i.get_category_display(), Decimal(0)) + i.amount
    how = {"bank": "บัญชีร้าน", "cash": "เงินสดร้าน", "own": "เงินตัวเอง · ร้านคืนให้", "invest": "เงินตัวเอง · ลงทุน (ไม่ต้องคืน)"}[e.paid_from]
    return render(request, "team/expense_detail.html", ctx(request, tm, "รายละเอียดรายจ่าย", "team:ledger" if tm.is_accountant else "team:mine",
                                                         e=e, items=items, shop=shop, not_shop=not_shop, by=sorted(by.items(), key=lambda x: -x[1]),
                                                         how=how, day=f"{th_day(e.date)} {e.date.year + 543}", payer=_name(e.payer) if e.paid_from in ("own", "invest") else "ร้าน",
                                                         can_lines=can_lines, can_fix=can_edit(tm, e), cats=Expense.CATEGORIES,
                                                         matches=not items or shop == e.amount, photos=list(e.photos.all())))


@slip_view
def receipt(request: HttpRequest, tm: TeamMember, pk: int) -> FileResponse:
    e = get_object_or_404(Expense, pk=pk)
    if not e.receipt or not (tm.is_accountant or tm.is_partner or tm.user_id in (e.created_by_id, e.paid_by_id)):
        raise Http404
    r = FileResponse(e.receipt.open("rb"))
    r["Cache-Control"] = "private, max-age=3600"
    return r


@slip_view
def receipt_photo(request: HttpRequest, tm: TeamMember, pk: int) -> FileResponse:
    """One of the extra pictures of an expense: same people as its receipt."""
    ph = get_object_or_404(ExpensePhoto.objects.select_related("expense"), pk=pk)
    e = ph.expense
    if not (tm.is_accountant or tm.is_partner or tm.user_id in (e.created_by_id, e.paid_by_id)):
        raise Http404
    r = FileResponse(ph.image.open("rb"))
    r["Cache-Control"] = "private, max-age=3600"
    return r


@slip_view
def order_photo(request: HttpRequest, tm: TeamMember, pk: int) -> FileResponse:
    """One of the extra pictures of an income: same people as its slip."""
    ph = get_object_or_404(OrderPhoto.objects.select_related("order"), pk=pk)
    if not (tm.is_accountant or tm.is_partner or tm.user_id == ph.order.created_by_id):
        raise Http404
    r = FileResponse(ph.image.open("rb"))
    r["Cache-Control"] = "private, max-age=3600"
    return r


@slip_view
def receipts(request: HttpRequest, tm: TeamMember, pk: int) -> HttpResponse:
    """All pictures of one expense on one page (the summary's thumbnail opens this when there is more than one)."""
    e = get_object_or_404(Expense, pk=pk)
    if not e.receipt or not (tm.is_accountant or tm.is_partner or tm.user_id in (e.created_by_id, e.paid_by_id)):
        raise Http404
    urls = [reverse("team:receipt", args=[e.pk])] + [reverse("team:receipt_photo", args=[p.pk]) for p in e.photos.all()]
    return render(request, "team/receipts.html", {"e": e, "urls": urls})


@team_view()
@require_POST
def delete(request: HttpRequest, tm: TeamMember, kind: str, pk: int) -> HttpResponse:
    obj = get_object_or_404(Order if kind == "in" else Expense, pk=pk)
    if not can_edit(tm, obj):
        messages.error(request, "ลบรายการนี้ไม่ได้")
    else:
        obj.delete()
        messages.success(request, "ลบแล้ว")
    return redirect(request.POST.get("next") or "team:mine")


# ---------------------------------------------------------------- mine


def _mine(tm: TeamMember, a: date, b: date) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if tm.can_income or tm.is_accountant:
        for o in books.orders_between(a, b).filter(created_by=tm.user):
            rows.append(_row_in(o, tm))
    if tm.can_expense or tm.is_accountant:
        for e in books.expenses_between(a, b).filter(created_by=tm.user):
            rows.append(_row_out(e, tm))
    return sorted(rows, key=lambda r: r["at"], reverse=True)


def _row_in(o: Order, tm: TeamMember | None = None) -> dict[str, Any]:
    sub = [o.get_channel_display(), o.get_payment_display()]
    if o.kind == "pre":
        sub.insert(0, f"รับ {timezone.localtime(o.pickup_at):%d/%m %H:%M}" if o.pickup_at else "สั่งล่วงหน้า")
    title = f"{o.product_name} {o.qty} กล่อง" + (f" · {o.who}" if o.who else "")
    return {"kind": "in", "o": o, "pk": o.pk, "title": title, "sub": " · ".join(sub), "amount": o.total, "at": o.created_at,
            "who": _name(o.created_by), "edit": tm and can_edit(tm, o), "issue": o.query or ("เงินสด" if o.payment == "cash" else ""), "issue_kind": "r" if o.query else "w"}


def _row_out(e: Expense, tm: TeamMember | None = None) -> dict[str, Any]:
    no_rc = not e.receipt
    sub = [e.get_category_display(), dict(Expense.PAID_FROM)[e.paid_from].split(" (")[0]]
    if e.paid_from in ("own", "invest") and e.paid_by_id:
        sub[1] = f"เงิน{_name(e.paid_by)}"
    if e.paid_from == "invest":
        sub[1] = ("ลงทุน · " + sub[1]) if e.paid_by_id else "ลงทุน"
    if no_rc:
        sub.append(f"ไม่มีใบเสร็จ{': ' + e.bought_at if e.bought_at else ''}")
    at = e.paid_at
    return {"kind": "out", "o": e, "pk": e.pk, "title": e.note or e.get_category_display(), "sub": " · ".join(sub), "amount": e.amount, "at": at,
            "who": _name(e.created_by), "edit": tm and can_edit(tm, e), "receipt": bool(e.receipt),
            "issue": e.query or ("ไม่มีใบเสร็จ" if no_rc else ""), "issue_kind": "r"}


def _name(u: Any) -> str:
    if not u:
        return "-"
    tm = getattr(u, "team", None)  # reverse one-to-one; missing = AttributeError subclass
    return tm.name if tm else u.get_username()


@team_view()
def mine(request: HttpRequest, tm: TeamMember) -> HttpResponse:
    today = timezone.localdate()
    return render(request, "team/mine.html", ctx(request, tm, "ที่ฉันจด", "team:home", today_rows=_mine(tm, today, today), earlier=_mine(tm, today - timedelta(days=30), today - timedelta(days=1))))


# ---------------------------------------------------------------- partner


@team_view("is_partner")
def shop(request: HttpRequest, tm: TeamMember) -> HttpResponse:
    mb = books.month_books(books.parse_month(request.GET.get("m"), timezone.localdate()))
    partners, _ = books.split(mb)
    mine_ = next((s for s in partners if s.member.pk == tm.pk), None)
    history = Payout.objects.filter(member=tm).exclude(month=mb.month)[:12] if tm.pk else []
    return render(request, "team/shop.html", ctx(request, tm, "ร้านเดือนนี้", "team:home", mb=mb, mine=mine_, history=[(books.month_label(p.month), p) for p in history]))


@team_view()
@require_POST
def bill_pay(request: HttpRequest, tm: TeamMember, pk: int) -> HttpResponse:
    """จ่ายแล้ว on a monthly bill: write the expense for this month, then open it to attach the slip."""
    if not (tm.is_accountant or (tm.is_partner and tm.can_expense)):
        return render(request, "team/noaccess.html", ctx(request, tm, "ไม่มีสิทธิ์"), status=403)
    b = get_object_or_404(MonthlyBill, pk=pk, is_active=True)
    today = timezone.localdate()
    if MonthClose.is_closed(today):
        messages.error(request, "เดือนนี้ปิดยอดแล้ว")
        return redirect("team:home")
    due = next((d for d in books.bills_for(today) if d.bill.pk == b.pk), None)
    if due and due.paid:
        return redirect("team:expense-edit", due.paid.pk)
    e = Expense.objects.create(date=today, amount=b.amount, category=b.category, note=f"{b.name} {books.month_label(books.month_of(today))}",
                               paid_from="bank", bill=b, created_by=request.user)
    messages.success(request, f"ลง{b.name} {books.money_text(b.amount)} บาทแล้ว · แนบสลิปแล้วกดบันทึก")
    return redirect("team:expense-edit", e.pk)


class MoveForm(forms.Form):
    """โอนแล้ว: who sent whom, how much, when, and the slip (required)."""

    sender = forms.ModelChoiceField(TeamMember.objects.filter(is_partner=True))
    receiver = forms.ModelChoiceField(TeamMember.objects.filter(is_partner=True))
    amount = forms.DecimalField(max_digits=10, decimal_places=2, min_value=Decimal("0.01"))
    sent_at = forms.DateTimeField(input_formats=["%Y-%m-%dT%H:%M"])
    slip = forms.ImageField()

    def clean_slip(self):  # noqa: ANN201
        f = self.cleaned_data["slip"]
        if getattr(f, "size", 0) > 10 * 1024 * 1024:
            raise forms.ValidationError("รูปใหญ่เกิน 10MB")
        return f

    def clean_sent_at(self) -> datetime:
        v = self.cleaned_data["sent_at"]
        if v > timezone.now() + timedelta(minutes=5):
            raise forms.ValidationError("วันเวลาโอนอยู่ในอนาคต")
        return v

    def clean(self) -> dict[str, Any]:
        d = super().clean()
        if d.get("sender") and d.get("sender") == d.get("receiver"):
            raise forms.ValidationError("คนโอนกับคนรับต้องไม่ใช่คนเดียวกัน")
        return d


@team_view()
def capital(request: HttpRequest, tm: TeamMember) -> HttpResponse:
    """Partners' money put into the shop, by share %, who sends whom, and the log of transfers (with slips)."""
    if not (tm.is_partner or tm.is_accountant):
        return render(request, "team/noaccess.html", ctx(request, tm, "ไม่มีสิทธิ์"), status=403)
    if request.method == "POST":
        if request.POST.get("act") == "void":
            mv = get_object_or_404(CapitalMove, pk=request.POST.get("pk"), void_at__isnull=True)
            reason = (request.POST.get("reason") or "").strip()[:160]
            if not (tm.is_accountant or mv.by_id == request.user.pk):
                messages.error(request, "ยกเลิกได้เฉพาะนักบัญชีหรือคนที่บันทึก")
            elif not reason:
                messages.error(request, "ใส่เหตุผลที่ยกเลิกก่อน")
            else:
                mv.void_at, mv.void_by, mv.void_reason = timezone.now(), request.user, reason
                mv.save(update_fields=["void_at", "void_by", "void_reason"])
                messages.success(request, f"ยกเลิกแล้ว: {mv.sender.name} โอนให้ {mv.receiver.name} {books.money_text(mv.amount)} บาท")
            return redirect("team:capital")
        f = MoveForm(request.POST, request.FILES)
        if f.is_valid():
            d = f.cleaned_data
            CapitalMove.objects.create(sender=d["sender"], receiver=d["receiver"], amount=d["amount"], sent_at=d["sent_at"], slip=d["slip"], by=request.user)
            messages.success(request, f"บันทึกแล้ว: {d['sender'].name} โอนให้ {d['receiver'].name} {books.money_text(d['amount'])} บาท")
        else:
            messages.error(request, " · ".join(e for errs in f.errors.values() for e in errs))
        return redirect("team:capital")
    money = books.shop_money()
    log = CapitalMove.objects.select_related("sender", "receiver", "by__team", "void_by__team")[:100]
    now = timezone.localtime().strftime("%Y-%m-%dT%H:%M")
    return render(request, "team/capital.html", ctx(request, tm, "เงินลงทุน", "team:home", money=money, log=log, now=now))


SUMMARY_PAGES = {"": "ยอดร้าน", "income": "รายรับ", "spend": "รายจ่าย"}


def summary(request: HttpRequest, page: str = "") -> HttpResponse:
    """Read-only pages for partners, opened from the LINE group bot: ยอดร้าน (money, 3 piles, shares, transfers with slips),
    รายรับ (every sale with the customer's slip) and รายจ่าย (every expense with its receipt).
    Also open to anyone in the registered partners' group who isn't bound yet (group_viewer, 12 hours, then LINE checks again)."""
    go = liff_target(request)
    if go:
        return redirect(go)
    tm = member_of(request)
    if not ((tm and (tm.is_partner or tm.is_accountant)) or group_viewer(request)):
        if not request.user.is_authenticated:
            return render(request, "team/login.html", {"liff": line_auth.enabled(), "liff_id": settings.LIFF_ID, "next": request.get_full_path(), "title": "เข้าสู่ระบบ"}, status=401)
        return render(request, "team/noaccess.html", ctx(request, tm, "ไม่มีสิทธิ์"), status=403)
    if page not in SUMMARY_PAGES:
        raise Http404
    at = request.GET.get("at", "")
    if not page and at in ("income", "spend"):  # cards pinned before the pages were split
        return redirect("team:summary_page", page=at)
    c = ctx(request, tm, SUMMARY_PAGES[page], "team:home", plain=True, page=page or "main", now=timezone.localtime())
    if page == "spend":
        months: dict[date, dict[str, Any]] = {}
        for e in Expense.objects.select_related("paid_by__team", "created_by__team").annotate(n_more=Count("photos")).order_by("-date", F("paid_time").desc(nulls_last=True), "-created_at")[:200]:
            m = months.setdefault(books.month_of(e.date), {"label": books.month_label(e.date), "total": Decimal(0), "rows": []})
            m["total"] += e.amount
            who = _name(e.payer) if e.paid_from in ("own", "invest") else "เงินร้าน"
            m["rows"].append({"e": e, "who": who})
        c["months"] = months.values()
    elif page == "income":
        sales: dict[date, dict[str, Any]] = {}
        for o in Order.objects.order_by("-created_at", "-pk")[:200]:
            d = timezone.localtime(o.created_at).date()
            m = sales.setdefault(books.month_of(d), {"label": books.month_label(d), "total": 0, "rows": []})
            m["total"] += o.total
            m["rows"].append(o)
        c["sales"] = sales.values()
    else:
        c["money"] = money = books.shop_money()
        c["piles"] = books.piles(money)
        c["moves"] = CapitalMove.objects.filter(void_at__isnull=True).select_related("sender", "receiver")[:50]
    return render(request, "team/summary.html", c)


def _books_reader(request: HttpRequest) -> tuple[TeamMember | None, HttpResponse | None]:
    """Partners, the accountant, or someone in the registered partners' group (like the summary pages)."""
    tm = member_of(request)
    if (tm and (tm.is_partner or tm.is_accountant)) or group_viewer(request):
        return tm, None
    if not request.user.is_authenticated:
        return tm, render(request, "team/login.html", {"liff": line_auth.enabled(), "liff_id": settings.LIFF_ID, "next": request.get_full_path(), "title": "เข้าสู่ระบบ"}, status=401)
    return tm, render(request, "team/noaccess.html", ctx(request, tm, "ไม่มีสิทธิ์"), status=403)


def reports(request: HttpRequest) -> HttpResponse:
    """รายงานปิดยอด: the months that are closed, newest first, each with its profit. Opened from the LINE group bot."""
    go = liff_target(request)
    if go:
        return redirect(go)
    tm, no = _books_reader(request)
    if no:
        return no
    closed_list = books.closed_months()
    rows = [books.month_line(mc.month) for mc in closed_list]
    closed = {mc.month: mc for mc in closed_list}
    since = books.MonthLine(timezone.localdate(), sum((r.income for r in rows), Decimal(0)), sum((r.spend for r in rows), Decimal(0)), sum((r.deposit for r in rows), Decimal(0)))
    return render(request, "team/reports.html", ctx(request, tm, "รายงานปิดยอด", None, plain=not (tm and tm.any_perm),
                                                    rows=[(r, closed[r.month]) for r in rows], since=since))


def report(request: HttpRequest, ym: str) -> HttpResponse:
    """One month's close report: cards on a phone, two A4 pages on a computer and on paper.
    Partners see closed months only; the accountant also sees an open month as a draft (from the close page)."""
    go = liff_target(request)
    if go:
        return redirect(go)
    tm, no = _books_reader(request)
    if no:
        return no
    try:
        y, mo = (int(x) for x in ym.split("-"))
        m = date(y, mo, 1)
    except ValueError:
        raise Http404 from None
    mc = MonthClose.objects.filter(month=m).first()
    closed = bool(mc and mc.closed_at)
    if not closed and not (tm and tm.is_accountant):
        raise Http404
    if books.month_end(m) >= timezone.localdate() and not closed:
        raise Http404
    r = books.report(m)
    months = [x.month for x in books.closed_months()]
    older = next((x for x in months if x < m), None)
    newer = next((x for x in reversed(months) if x > m), None)
    return render(request, "team/report.html", ctx(request, tm, f"รายงานปิดยอด {r.mb.label}", None, plain=not (tm and tm.any_perm), r=r, mc=mc, closed=closed,
                                                   older=older, newer=newer, ym=f"{m:%Y-%m}",
                                                   issued_label=_th_date(timezone.localdate()), closed_label=_th_date(timezone.localtime(mc.closed_at).date()) if closed else ""))


def _th_date(d: date) -> str:
    return f"{d.day} {TH_MONTHS[d.month - 1]} {d.year + 543}"


@slip_view
def order_slip(request: HttpRequest, tm: TeamMember, pk: int) -> FileResponse:
    o = get_object_or_404(Order, pk=pk)
    if not o.slip or not (tm.is_accountant or tm.is_partner or tm.user_id == o.created_by_id):
        raise Http404
    r = FileResponse(o.slip.open("rb"))
    r["Cache-Control"] = "private, max-age=3600"
    return r


@slip_view
def capital_slip(request: HttpRequest, tm: TeamMember, pk: int) -> FileResponse:
    mv = get_object_or_404(CapitalMove, pk=pk)
    if not mv.slip or not (tm.is_accountant or tm.is_partner):
        raise Http404
    r = FileResponse(mv.slip.open("rb"))
    r["Cache-Control"] = "private, max-age=3600"
    return r


# ---------------------------------------------------------------- accountant


def _review_items(tab: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if tab in ("all", "in", "issue"):
        rows += [_row_in(o) for o in Order.objects.filter(reviewed_at__isnull=True).select_related("created_by")]
    if tab in ("all", "out", "issue"):
        rows += [_row_out(e) for e in Expense.objects.filter(reviewed_at__isnull=True).select_related("created_by", "paid_by")]
    if tab == "issue":
        rows = [r for r in rows if r["issue_kind"] == "r" and r["issue"]]
    return sorted(rows, key=lambda r: r["at"])


@team_view("is_accountant")
def review(request: HttpRequest, tm: TeamMember) -> HttpResponse:
    if request.method == "POST":
        obj = get_object_or_404(Order if request.POST.get("kind") == "in" else Expense, pk=request.POST.get("pk"))
        if request.POST.get("act") == "ask":
            obj.query = (request.POST.get("q") or "ขอรูปใบเสร็จด้วยนะ").strip()[:160]
            obj.save(update_fields=["query"])
            messages.success(request, "ฝากถามไว้แล้ว คนจดจะเห็นในหน้า \"ที่ฉันจด\"")
        else:
            obj.reviewed_at, obj.reviewed_by, obj.query = timezone.now(), request.user, ""
            obj.save(update_fields=["reviewed_at", "reviewed_by", "query"])
        return redirect(f"{reverse('team:review')}?t={request.POST.get('t', 'all')}")
    tab = request.GET.get("t", "all")
    counts = {t: len(_review_items(t)) for t in ("all", "in", "out", "issue")}
    return render(request, "team/review.html", ctx(request, tm, "รอตรวจ", "team:home", rows=_review_items(tab), tab=tab, counts=counts))


def _month_nav(m: date) -> dict[str, Any]:
    prev = books.month_of(m - timedelta(days=1))
    nxt = books.month_of(books.month_end(m) + timedelta(days=1))
    return {"prev": f"{prev:%Y-%m}", "next": f"{nxt:%Y-%m}" if nxt <= timezone.localdate() else None, "m_param": f"{m:%Y-%m}"}


def _ledger_rows(a: date, b: date, typ: str, who: str) -> list[dict[str, Any]]:
    """One row per order / expense for the table: plain words per column."""
    rows: list[dict[str, Any]] = []
    if typ in ("all", "in"):
        qs = books.orders_between(a, b).select_related("created_by__team", "got_by__team")
        for o in (qs.filter(got_by_id=who) if who.isdigit() else qs):
            title = f"{o.product_name} {o.qty} กล่อง" + (f" · {o.who}" if o.who else "")
            rows.append({"kind": "in", "o": o, "pk": o.pk, "at": o.created_at, "day": timezone.localtime(o.created_at).date(), "title": title,
                         "cat": o.get_channel_display(), "who": _name(o.got_by) if o.got_by_id else "บัญชีร้าน", "how": o.get_payment_display(), "how_kind": "",
                         "receipt": bool(o.slip), "amount": o.total, "by": _name(o.created_by)})
    if typ in ("all", "out"):
        qs2 = books.expenses_between(a, b).select_related("created_by__team", "paid_by__team").annotate(payer_id=Coalesce("paid_by", "created_by"))
        for e in (qs2.filter(payer_id=who) if who.isdigit() else qs2):
            how = {"bank": "บัญชีร้าน", "cash": "เงินสดร้าน", "own": "ร้านคืนให้", "invest": "ลงทุน (ไม่ต้องคืน)"}[e.paid_from]
            who_paid = _name(e.payer) if e.paid_from in ("own", "invest") else "ร้าน"
            rows.append({"kind": "out", "o": e, "pk": e.pk, "at": e.paid_at, "day": e.date, "time": e.paid_time, "title": e.note or e.get_category_display(),
                         "cat": e.get_category_display(), "deposit": e.category in Expense.NOT_SPEND, "who": who_paid, "how": how, "how_kind": e.paid_from,
                         "receipt": bool(e.receipt), "no_receipt": e.bought_at if not e.receipt else "", "amount": e.amount, "by": _name(e.created_by)})
    rows.sort(key=lambda r: r["at"], reverse=True)
    last = None
    for r in rows:  # month headings in the all-months view
        m = books.month_of(r["day"])
        r["new_month"] = books.month_label(m) if m != last else ""
        last = m
    return rows


@team_view("is_accountant")
def ledger(request: HttpRequest, tm: TeamMember) -> HttpResponse:
    today = timezone.localdate()
    mp = request.GET.get("m", "all")
    if mp == "all":
        first = [d for d in (Expense.objects.order_by("date").values_list("date", flat=True).first(),
                             (lambda t: t and timezone.localtime(t).date())(Order.objects.order_by("created_at").values_list("created_at", flat=True).first())) if d]
        a, b = books.month_of(min(first) if first else today), today
        label, fname = "ทุกเดือน", "all"
    else:
        a = books.parse_month(mp, today)
        b, label, fname, mp = books.month_end(a), books.month_label(a), f"{a:%Y-%m}", f"{a:%Y-%m}"
    typ, who = request.GET.get("t", "all"), request.GET.get("u", "")
    rows = _ledger_rows(a, b, typ, who)
    if request.GET.get("csv"):
        resp = HttpResponse(content_type="text/csv; charset=utf-8")
        resp["Content-Disposition"] = f'attachment; filename="june-{fname}.csv"'
        resp.write("\ufeff")  # Excel opens Thai text correctly with a BOM
        w = csv.writer(resp)
        w.writerow(["วันที่", "ประเภท", "รายการ", "หมวด", "รับ / จ่ายโดย", "จ่ายแบบ", "เงินเข้า", "เงินออก", "คนจด", "ใบเสร็จ", "ตรวจแล้ว"])
        for r in sorted(rows, key=lambda r: r["at"]):
            w.writerow([f"{r['day']:%Y-%m-%d}", "รายรับ" if r["kind"] == "in" else "รายจ่าย", r["title"], r["cat"], r["who"], r["how"],
                        r["amount"] if r["kind"] == "in" else "", r["amount"] if r["kind"] == "out" else "", r.get("by", r["who"]),
                        "มี" if r["receipt"] else ("" if r["kind"] == "in" else "ไม่มี"), "ใช่" if r["o"].reviewed_at else ""])
        return resp
    exps = books.expenses_between(a, b)
    totals = {"income": books.income_of(books.orders_between(a, b)), "spend": books.spend_of(exps),
              "deposits": books.paid_of(exps.filter(category__in=Expense.NOT_SPEND))}
    months, m = [], books.month_of(today)
    while m >= a and len(months) < 24:
        months.append((f"{m:%Y-%m}", books.month_label(m)))
        m = books.month_of(m - timedelta(days=1))
    return render(request, "team/ledger.html", ctx(request, tm, "รายการทั้งหมด", "team:home", rows=rows, typ=typ, who=who, people=TeamMember.objects.all(),
                                                   m_param=mp, label=label, months=months, totals=totals, all_months=mp == "all"))


@team_view("is_accountant")
def close(request: HttpRequest, tm: TeamMember) -> HttpResponse:
    today = timezone.localdate()
    m = books.parse_month(request.GET.get("m") or request.POST.get("m"), today)
    mc, _ = MonthClose.objects.get_or_create(month=m, defaults={"keep_pct": ShopInfo.load().keep_pct})
    end = books.month_end(m)
    unreviewed = books.orders_between(m, end).filter(reviewed_at__isnull=True).count() + books.expenses_between(m, end).filter(reviewed_at__isnull=True).count()
    if request.method == "POST":
        act = request.POST.get("act")
        if act == "cash":
            mc.cash_counted = _dec(request.POST.get("v"))
            mc.save(update_fields=["cash_counted"])
        elif act == "bank":
            mc.bank_balance = _dec(request.POST.get("v"))
            mc.save(update_fields=["bank_balance"])
        elif act == "close":
            if unreviewed or mc.cash_counted is None or mc.bank_balance is None:
                messages.error(request, "ทำขั้น 1–3 ให้ครบก่อน")
            elif end >= today:
                messages.error(request, "ปิดยอดได้หลังสิ้นเดือน")
            else:
                mc.closed_at, mc.closed_by, mc.keep_pct = timezone.now(), request.user, ShopInfo.load().keep_pct
                mc.save()
                messages.success(request, f"ปิดยอด {books.month_label(m)} แล้ว")
                return redirect(f"{reverse('team:split')}?m={m:%Y-%m}")
        elif act == "reopen":
            if Payout.objects.filter(month=m).exists():
                messages.error(request, "โอนเงินเดือนนี้ไปแล้ว เปิดยอดใหม่ไม่ได้")
            else:
                mc.closed_at = None
                mc.save(update_fields=["closed_at"])
                messages.success(request, "เปิดยอดอีกครั้งแล้ว แก้รายการได้")
        return redirect(f"{reverse('team:close')}?m={m:%Y-%m}")
    mb = books.month_books(m)
    return render(request, "team/close.html", ctx(request, tm, "ปิดยอดเดือน", "team:home", mb=mb, mc=mc, unreviewed=unreviewed, month_over=end < today,
                                                  cash_expected=mb.cash_in - mb.cash_out, unpaid_bills=[d for d in books.bills_for(m) if not d.paid]) | _month_nav(m))


@team_view("is_accountant")
def split_view(request: HttpRequest, tm: TeamMember) -> HttpResponse:
    m = books.parse_month(request.GET.get("m") or request.POST.get("m"), timezone.localdate())
    mb = books.month_books(m)
    partners, others = books.split(mb)
    if request.method == "POST":
        if not mb.closed:
            messages.error(request, "ปิดยอดเดือนนี้ก่อน แล้วค่อยโอน")
        else:
            s = next((x for x in partners + others if str(x.member.pk) == request.POST.get("member")), None)
            if s and s.payout:
                s.payout.delete()
            elif s:
                Payout.objects.create(month=m, member=s.member, share=s.share, reimburse=s.reimburse, paid_by=request.user)
        return redirect(f"{reverse('team:split')}?m={m:%Y-%m}")
    total_pct = sum((s.pct for s in partners), Decimal(0))
    return render(request, "team/split.html", ctx(request, tm, "แบ่งเงินหุ้นส่วน", "team:home", mb=mb, partners=partners, others=others, total_pct=total_pct) | _month_nav(m))


@team_view("is_accountant")
def tax(request: HttpRequest, tm: TeamMember) -> HttpResponse:
    return render(request, "team/tax.html", ctx(request, tm, "ภาษี", "team:home", items=books.tax_estimates(timezone.localdate()), allowance=books.ALLOWANCE_PER_PARTNER))


# ---------------------------------------------------------------- team members


@team_view("is_accountant")
def members(request: HttpRequest, tm: TeamMember) -> HttpResponse:
    shop_info = ShopInfo.load()
    invite_url = None
    if request.method == "POST":
        act = request.POST.get("act")
        if act == "add":
            name = (request.POST.get("name") or "").strip()[:40]
            if not name:
                messages.error(request, "ใส่ชื่อก่อน")
                return redirect("team:members")
            with transaction.atomic():
                User = get_user_model()
                u = User(username=f"team-{secrets.token_hex(5)}", is_active=True)
                u.set_unusable_password()  # logs in with LINE only
                u.save()
                n = TeamMember.objects.count()
                m = TeamMember.objects.create(user=u, name=name, color=TeamMember.COLORS[n % len(TeamMember.COLORS)],
                                              **{f: bool(request.POST.get(f)) for f, _ in TeamMember.PERMS})
            token = new_invite(m)
            request.session["invite"] = [m.pk, token]
            messages.success(request, f"เพิ่ม {name} แล้ว ส่งลิงก์ให้ทาง LINE")
            return redirect("team:members")
        m = get_object_or_404(TeamMember, pk=request.POST.get("pk")) if request.POST.get("pk") else None
        if act == "perm" and m and request.POST.get("f") in dict(TeamMember.PERMS):
            f = request.POST["f"]
            if f == "is_accountant" and m.is_accountant and not TeamMember.objects.filter(is_accountant=True).exclude(pk=m.pk).exists():
                messages.error(request, "ต้องมีนักบัญชีอย่างน้อย 1 คน")
            else:
                setattr(m, f, not getattr(m, f))
                m.save(update_fields=[f])
                richmenu.sync_member(m)
        elif act == "pct" and m:
            v = _dec(request.POST.get("v"))
            if v is None or not 0 <= v <= 100:
                messages.error(request, "% หุ้นต้องอยู่ระหว่าง 0–100")
            else:
                m.share_pct = v
                m.save(update_fields=["share_pct"])
        elif act == "invite" and m:
            request.session["invite"] = [m.pk, new_invite(m)]
        elif act == "remove" and m:
            if m.is_accountant and not TeamMember.objects.filter(is_accountant=True).exclude(pk=m.pk).exists():
                messages.error(request, "ต้องมีนักบัญชีอย่างน้อย 1 คน")
            else:
                for f, _ in TeamMember.PERMS:
                    setattr(m, f, False)
                richmenu.unlink(m.line_user_id or "")
                m.line_user_id, m.invite_hash, m.invite_expires = None, "", None
                m.save()
                m.user.is_active = False
                m.user.save(update_fields=["is_active"])
                messages.success(request, f"เอา {m.name} ออกจากทีมแล้ว")
        elif act in ("bind", "bind_new"):
            lp = get_object_or_404(LinePerson, pk=request.POST.get("lp"))
            if TeamMember.objects.filter(line_user_id=lp.line_user_id).exists():
                messages.error(request, "LINE นี้ผูกกับคนในทีมอยู่แล้ว")
                return redirect("team:members")
            with transaction.atomic():
                if act == "bind_new":
                    u = get_user_model()(username=f"team-{secrets.token_hex(5)}", is_active=True)
                    u.set_unusable_password()  # logs in with LINE only
                    u.save()
                    n = TeamMember.objects.count()
                    m = TeamMember.objects.create(user=u, name=(lp.name or "คนใหม่")[:40], color=TeamMember.COLORS[n % len(TeamMember.COLORS)])
                elif not m or m.line_user_id:
                    messages.error(request, "เลือกคนในทีมที่ยังไม่ผูก LINE ก่อน")
                    return redirect("team:members")
                m.line_user_id, m.invite_hash, m.invite_expires = lp.line_user_id, "", None
                m.save(update_fields=["line_user_id", "invite_hash", "invite_expires"])
                m.user.is_active = True
                m.user.save(update_fields=["is_active"])
            richmenu.sync_member(m)
            messages.success(request, f'ผูก LINE "{lp.name or "-"}" กับ {m.name} แล้ว' + (" · กดเปิดสิทธิ์ให้ด้วย" if act == "bind_new" else ""))
        elif act == "richmenus":
            done = sum(richmenu.sync_member(p) for p in TeamMember.objects.exclude(line_user_id=None).select_related("user"))
            if richmenu.enabled():
                messages.success(request, f"ให้ {done} คนใช้เมนูหลักของร้านแล้ว" if not richmenu.PER_PERSON else f"ตั้ง rich menu ให้ {done} คนแล้ว")
            else:
                messages.error(request, "ยังไม่ได้ตั้ง LINE_CHANNEL_ACCESS_TOKEN")
        elif act == "bill_add":
            name, amt, day = (request.POST.get("name") or "").strip()[:60], _dec(request.POST.get("amount")), _dec(request.POST.get("day"))
            cat = request.POST.get("category") if request.POST.get("category") in dict(Expense.CATEGORIES) else "other"
            if name and amt and amt > 0:
                MonthlyBill.objects.create(name=name, amount=amt, day=int(min(max(day or 1, 1), 28)), category=cat)
        elif act == "bill_save":
            b = get_object_or_404(MonthlyBill, pk=request.POST.get("pk"))
            amt, day = _dec(request.POST.get("amount")), _dec(request.POST.get("day"))
            if amt and amt > 0:
                b.amount = amt
            if day:
                b.day = int(min(max(day, 1), 28))
            b.save()
        elif act == "bill_remove":
            MonthlyBill.objects.filter(pk=request.POST.get("pk")).update(is_active=False)
        elif act == "agent_add":
            name = (request.POST.get("name") or "").strip()[:60] or "AI agent"
            key = "june_" + secrets.token_urlsafe(32)
            from menu.mcp import token_hash

            AgentToken.objects.create(name=name, token_hash=token_hash(key), can_write=bool(request.POST.get("write")), user=request.user)
            request.session["agent_key"] = [name, key]
        elif act == "agent_off":
            AgentToken.objects.filter(pk=request.POST.get("pk")).update(is_active=False)
        elif act == "keep":
            v = _dec(request.POST.get("v"))
            if v is not None and 0 <= v <= 100:
                shop_info.keep_pct = int(v)
                shop_info.save(update_fields=["keep_pct"])
        return redirect("team:members")
    inv = request.session.pop("invite", None)
    if inv:
        invite_url = request.build_absolute_uri(reverse("team:link", args=[inv[1]]))
        if line_auth.enabled():  # open straight inside LINE
            invite_url = f"https://liff.line.me/{settings.LIFF_ID}/link/{inv[1]}/"
    people = list(TeamMember.objects.select_related("user"))
    bound = {p.line_user_id: p for p in people if p.line_user_id}
    group_people = sorted(((lp, bound.get(lp.line_user_id)) for lp in LinePerson.objects.all()[:30]), key=lambda x: x[1] is not None)  # not bound yet first
    unbound = [p for p in people if not p.line_user_id]
    for p in people:
        p.flags = [(f, label, getattr(p, f)) for f, label in TeamMember.PERMS]  # type: ignore[attr-defined]
    partners = [p for p in people if p.is_partner]
    return render(request, "team/members.html", ctx(request, tm, "ทีมงาน", "team:home", people=people, group_people=group_people, unbound=unbound, perms=TeamMember.PERMS, invite_url=invite_url,
                                                    invite_for=inv[0] if inv else None, total_pct=sum((p.share_pct for p in partners), Decimal(0)),
                                                    n_partners=len(partners), keep_pct=shop_info.keep_pct, has_acct=any(p.is_accountant for p in people),
                                                    bills=MonthlyBill.objects.filter(is_active=True), cats=Expense.CATEGORIES,
                                                    agents=AgentToken.objects.filter(is_active=True), agent_key=request.session.pop("agent_key", None),
                                                    agent_logs=AgentLog.objects.select_related("token")[:15],
                                                    mcp_url=request.build_absolute_uri("/mcp/")))
