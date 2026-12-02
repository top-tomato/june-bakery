"""ตัวเลขบัญชีของร้าน: ยอดเดือน แบ่งเงินหุ้นส่วน และภาษีโดยประมาณ (ใช้ในหน้าทีมงาน /team/)

เงินเข้า = ออเดอร์ (จำนวน × ราคา) ตามวันที่บันทึก · เงินออก = รายจ่ายตามวันที่จ่าย
ไม่มีการคิดยอดเงินในบัญชีธนาคาร: นักบัญชีพิมพ์ยอดจากแอปธนาคารตอนปิดยอดเอง
"""

import calendar
from dataclasses import dataclass, field
from datetime import date, datetime, time
from decimal import ROUND_HALF_UP, Decimal

from django.db.models import F, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from menu.models import Expense, MonthClose, Order, Payout, ShopInfo, TeamMember

TH_MONTHS_LONG = ["มกราคม", "กุมภาพันธ์", "มีนาคม", "เมษายน", "พฤษภาคม", "มิถุนายน", "กรกฎาคม", "สิงหาคม", "กันยายน", "ตุลาคม", "พฤศจิกายน", "ธันวาคม"]
ZERO = Decimal(0)


def baht(v: Decimal | int | float) -> Decimal:
    return Decimal(v).quantize(Decimal(1), rounding=ROUND_HALF_UP)


def month_of(d: date) -> date:
    return d.replace(day=1)


def month_end(m: date) -> date:
    return m.replace(day=calendar.monthrange(m.year, m.month)[1])


def month_label(m: date) -> str:
    return f"{TH_MONTHS_LONG[m.month - 1]} {m.year + 543}"


def parse_month(s: str | None, default: date) -> date:
    try:
        y, mo = (int(x) for x in (s or "").split("-"))
        return date(y, mo, 1)
    except ValueError:
        return month_of(default)


def _aware(d: date, end: bool = False) -> datetime:
    return timezone.make_aware(datetime.combine(d, time.max if end else time.min))


def orders_between(a: date, b: date):  # noqa: ANN201
    return Order.objects.filter(created_at__gte=_aware(a), created_at__lte=_aware(b, end=True))


def expenses_between(a: date, b: date):  # noqa: ANN201
    return Expense.objects.filter(date__gte=a, date__lte=b)


def income_of(qs) -> Decimal:  # noqa: ANN001
    return Decimal(qs.aggregate(v=Sum(F("qty") * F("unit_price")))["v"] or 0)


def spend_of(qs) -> Decimal:  # noqa: ANN001
    """Costs only: deposits (money that comes back) are left out."""
    return paid_of(qs.exclude(category__in=Expense.NOT_SPEND))


def paid_of(qs) -> Decimal:  # noqa: ANN001
    return Decimal(qs.aggregate(v=Sum("amount"))["v"] or 0)


@dataclass
class Share:
    member: TeamMember
    pct: Decimal
    share: Decimal
    reimburse: Decimal
    payout: Payout | None = None

    @property
    def total(self) -> Decimal:
        return self.share + self.reimburse


@dataclass
class Month:
    month: date
    income: Decimal
    spend: Decimal
    boxes: int
    keep_pct: int
    close: MonthClose | None
    by_category: list[tuple[str, Decimal]] = field(default_factory=list)
    cash_in: Decimal = ZERO
    cash_out: Decimal = ZERO
    deposits: Decimal = ZERO

    @property
    def label(self) -> str:
        return month_label(self.month)

    @property
    def profit(self) -> Decimal:
        return self.income - self.spend

    @property
    def keep(self) -> Decimal:
        return baht(self.profit * self.keep_pct / 100) if self.profit > 0 else ZERO

    @property
    def pool(self) -> Decimal:
        return max(ZERO, self.profit - self.keep)

    @property
    def closed(self) -> bool:
        return bool(self.close and self.close.closed_at)

    @property
    def cost_per_box(self) -> Decimal | None:
        goods = sum((v for k, v in self.by_category if k in ("ingredients", "packaging")), ZERO)
        return baht(goods / self.boxes) if self.boxes else None


def month_books(m: date) -> Month:
    m = month_of(m)
    end = month_end(m)
    orders = orders_between(m, end)
    exps = expenses_between(m, end)
    close = MonthClose.objects.filter(month=m).first()
    keep = close.keep_pct if close and close.closed_at else ShopInfo.load().keep_pct
    cats = dict(Expense.CATEGORIES)
    by_cat = [(k, Decimal(v)) for k, v in exps.exclude(category__in=Expense.NOT_SPEND).values_list("category").annotate(v=Sum("amount")).order_by("-v")]
    return Month(
        month=m,
        income=income_of(orders),
        spend=spend_of(exps),
        boxes=int(orders.aggregate(v=Sum("qty"))["v"] or 0),
        keep_pct=keep,
        close=close,
        by_category=[(k, v) for k, v in by_cat if k in cats],
        cash_in=income_of(orders.filter(payment="cash")),
        cash_out=paid_of(exps.filter(paid_from="cash")),  # the cash drawer: every baht that left it, deposits too
        deposits=paid_of(exps.filter(category__in=Expense.NOT_SPEND)),
    )


def reimbursements(m: date) -> dict[int, Decimal]:
    """user id -> money they paid for the shop themselves this month, deposits included (paid back at the split)."""
    rows = expenses_between(month_of(m), month_end(m)).filter(paid_from="own").annotate(who=Coalesce("paid_by", "created_by")).filter(who__isnull=False)
    return {uid: Decimal(v) for uid, v in rows.values_list("who").annotate(v=Sum("amount"))}


def split(mb: Month) -> tuple[list[Share], list[Share]]:
    """(partners, others): each partner's profit share + money to pay back; non-partners only get paid back."""
    back = reimbursements(mb.month)
    paid = {p.member_id: p for p in Payout.objects.filter(month=mb.month)}
    partners, others = [], []
    for tm in TeamMember.objects.select_related("user"):
        r = back.get(tm.user_id, ZERO)
        if tm.is_partner:
            partners.append(Share(tm, tm.share_pct, baht(mb.pool * tm.share_pct / 100), r, paid.get(tm.pk)))
        elif r:
            others.append(Share(tm, ZERO, ZERO, r, paid.get(tm.pk)))
    return partners, others


# ---------------------------------------------------------------- tax (estimate only)

PIT_BRACKETS = [(150_000, 0), (300_000, 5), (500_000, 10), (750_000, 15), (1_000_000, 20), (2_000_000, 25), (5_000_000, 30), (None, 35)]
ALLOWANCE_PER_PARTNER = 30_000


def pit(net: Decimal) -> Decimal:
    """Thai personal income tax on net income (the progressive table). A partnership that isn't registered files like a person."""
    tax, lower = ZERO, 0
    for upper, rate in PIT_BRACKETS:
        if net <= lower:
            break
        top = net if upper is None else min(net, Decimal(upper))
        tax += (top - lower) * rate / 100
        if upper is None or net <= upper:
            break
        lower = upper
    return baht(tax)


@dataclass
class TaxEstimate:
    title: str
    form: str
    due: date
    income: Decimal
    spend: Decimal
    partners: int

    @property
    def allowance(self) -> Decimal:
        return Decimal(ALLOWANCE_PER_PARTNER * max(1, self.partners))

    @property
    def flat(self) -> Decimal:
        return baht(self.income * Decimal("0.6"))

    def net(self, deduct: Decimal) -> Decimal:
        return max(ZERO, self.income - deduct - self.allowance)

    @property
    def net_flat(self) -> Decimal:
        return self.net(self.flat)

    @property
    def net_actual(self) -> Decimal:
        return self.net(self.spend)

    @property
    def tax_flat(self) -> Decimal:
        return pit(self.net_flat)

    @property
    def tax_actual(self) -> Decimal:
        return pit(self.net_actual)

    @property
    def better(self) -> str:
        return "flat" if self.tax_flat <= self.tax_actual else "actual"


def tax_estimates(today: date) -> list[TaxEstimate]:
    """The next filings: ภ.ง.ด.90 for last year (due 31 Mar) and ภ.ง.ด.94 for Jan–Jun this year (due 30 Sep)."""
    partners = TeamMember.objects.filter(is_partner=True).count()
    out = []
    for y, form, a, b, due in (
        (today.year - 1, "ภ.ง.ด.90", date(today.year - 1, 1, 1), date(today.year - 1, 12, 31), date(today.year, 3, 31)),
        (today.year, "ภ.ง.ด.94", date(today.year, 1, 1), date(today.year, 6, 30), date(today.year, 9, 30)),
        (today.year, "ภ.ง.ด.90", date(today.year, 1, 1), date(today.year, 12, 31), date(today.year + 1, 3, 31)),
    ):
        if due < today:
            continue
        half = "ครึ่งปี ม.ค.–มิ.ย." if form == "ภ.ง.ด.94" else "ทั้งปี"
        out.append(TaxEstimate(f"{form} {half} {y + 543}", form, due, income_of(orders_between(a, b)), spend_of(expenses_between(a, b)), partners))
    return out
