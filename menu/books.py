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

from menu.models import CapitalMove, Expense, ExpenseItem, MonthlyBill, MonthClose, Order, Payout, ShopInfo, TeamMember

TH_MONTHS_LONG = ["มกราคม", "กุมภาพันธ์", "มีนาคม", "เมษายน", "พฤษภาคม", "มิถุนายน", "กรกฎาคม", "สิงหาคม", "กันยายน", "ตุลาคม", "พฤศจิกายน", "ธันวาคม"]
ZERO = Decimal(0)


def baht(v: Decimal | int | float) -> Decimal:
    return Decimal(v).quantize(Decimal(1), rounding=ROUND_HALF_UP)


def satang(v: Decimal) -> Decimal:
    return v.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def money_text(v: Decimal) -> str:
    """1,234 or 99.75: the satang show only when there are any (templates use floatformat:"-2")."""
    return f"{v:,.0f}" if v == v.to_integral_value() else f"{v:,.2f}"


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


def spend_by_category(exps) -> list[tuple[str, Decimal]]:  # noqa: ANN001
    """เงินออกตามหมวด: an expense with receipt lines counts by its lines' หมวด (shop lines only), others by their own หมวด."""
    tot: dict[str, Decimal] = {}
    for k, v in exps.filter(items__isnull=True).values_list("category").annotate(v=Sum("amount")):
        tot[k] = tot.get(k, ZERO) + Decimal(v)
    for k, v in ExpenseItem.objects.filter(expense__in=exps, not_shop=False).values_list("category").annotate(v=Sum("amount")):
        tot[k] = tot.get(k, ZERO) + Decimal(v)
    return sorted(tot.items(), key=lambda x: -x[1])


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
    by_cat = spend_by_category(exps.exclude(category__in=Expense.NOT_SPEND))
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


# ---------------------------------------------------------------- the shop's money + partners' capital


@dataclass
class Capital:
    member: TeamMember
    pct: Decimal
    should: Decimal  # by share %
    put: Decimal  # own money spent as "invest" + sent to other partners − received from them

    @property
    def gap(self) -> Decimal:  # + put in too much · − still owes
        return self.put - self.should

    @property
    def short(self) -> Decimal:
        return -self.gap


@dataclass
class Move:
    sender: TeamMember
    receiver: TeamMember
    amount: Decimal


@dataclass
class ShopMoney:
    have: Decimal  # bank + cash by the books
    owe: list[tuple[TeamMember | None, Decimal]]  # own money not paid back yet, per person
    deposits: Decimal
    invested: Decimal
    capital: list[Capital]
    moves: list[Move]

    @property
    def owe_total(self) -> Decimal:
        return sum((v for _, v in self.owe), ZERO)

    @property
    def net(self) -> Decimal:
        return self.have - self.owe_total


def _by_payer(qs) -> dict[int, Decimal]:  # noqa: ANN001
    rows = qs.annotate(who=Coalesce("paid_by", "created_by")).filter(who__isnull=False)
    return {uid: Decimal(v) for uid, v in rows.values_list("who").annotate(v=Sum("amount"))}


def settle(capital: list[Capital]) -> list[Move]:
    """Fewest transfers so everyone has put in their share: who owes most pays whoever is owed most."""
    owes = sorted(([c.member, -c.gap] for c in capital if c.gap <= -1), key=lambda x: -x[1])
    owed = sorted(([c.member, c.gap] for c in capital if c.gap >= 1), key=lambda x: -x[1])
    moves, i, j = [], 0, 0
    while i < len(owes) and j < len(owed):
        amt = satang(min(owes[i][1], owed[j][1]))
        if amt >= 1:
            moves.append(Move(owes[i][0], owed[j][0], amt))
        owes[i][1] -= amt
        owed[j][1] -= amt
        if owes[i][1] < 1:
            i += 1
        if owed[j][1] < 1:
            j += 1
    return moves


def shop_money() -> ShopMoney:
    """Since the shop opened: money in the shop, money it owes the team, and who put in what."""
    exps = Expense.objects.all()
    paid_back = Decimal(Payout.objects.aggregate(v=Sum("reimburse"))["v"] or 0)
    shares = Decimal(Payout.objects.aggregate(v=Sum("share"))["v"] or 0)
    have = income_of(Order.objects.all()) - paid_of(exps.filter(paid_from__in=("bank", "cash"))) - shares - paid_back
    # owed = own money spent − what was paid back at the split (paid back per person through Payout.reimburse)
    own = _by_payer(exps.filter(paid_from="own"))
    back = {uid: Decimal(v) for uid, v in Payout.objects.values_list("member__user").annotate(v=Sum("reimburse"))}
    people = {tm.user_id: tm for tm in TeamMember.objects.select_related("user")}
    owe = [(people.get(uid), v - back.get(uid, ZERO)) for uid, v in own.items() if v - back.get(uid, ZERO) >= 1]
    invest = _by_payer(exps.filter(paid_from="invest"))
    invested = sum(invest.values(), ZERO)
    live = CapitalMove.objects.filter(void_at__isnull=True)
    sent = {k: Decimal(v) for k, v in live.values_list("sender").annotate(v=Sum("amount"))}
    got = {k: Decimal(v) for k, v in live.values_list("receiver").annotate(v=Sum("amount"))}
    capital = [Capital(tm, tm.share_pct, satang(invested * tm.share_pct / 100), invest.get(tm.user_id, ZERO) + sent.get(tm.pk, ZERO) - got.get(tm.pk, ZERO))
               for tm in people.values() if tm.is_partner]
    capital.sort(key=lambda c: (-c.pct, c.member.name))
    return ShopMoney(have, sorted(owe, key=lambda x: -x[1]), paid_of(exps.filter(category__in=Expense.NOT_SPEND)), invested, capital, settle(capital))


# ---------------------------------------------------------------- 3 piles (สรุปหุ้นส่วน)

RESERVE_PCT = 10  # of everything sold, kept for tax, broken things, slow months


@dataclass
class Piles:
    sold: Decimal  # every order since the shop opened
    invested: Decimal  # partners' own money put in ("invest" expenses)
    used: Decimal  # paid from the shop + invest expenses + own money paid back
    shared: Decimal  # profit already paid out to partners
    have: Decimal  # sold + invested − used − shared
    owe: Decimal  # own money the shop still has to pay back
    target: Decimal  # working money to keep: one month of bills (rent, wages)
    working: Decimal
    reserve: Decimal
    reserve_goal: Decimal
    profit: Decimal
    split: list[tuple[TeamMember, Decimal]]  # profit by share %
    topup: list[tuple[TeamMember, Decimal]]  # what each partner adds if working money is short
    bills: list[str]

    @property
    def short(self) -> Decimal:
        return self.target - self.working


def _by_pct(partners: list[TeamMember], amount: Decimal) -> list[tuple[TeamMember, Decimal]]:
    return [(tm, baht(amount * tm.share_pct / 100)) for tm in partners] if amount >= 1 else []


def piles(money: ShopMoney | None = None) -> Piles:
    """What is in the shop, split in 3: reserve (10% of sales) first, then working money up to one month
    of bills, the rest is profit waiting for the month-end split. Money owed back to the team comes off first."""
    money = money or shop_money()
    sold = income_of(Order.objects.all())
    shared = Decimal(Payout.objects.aggregate(v=Sum("share"))["v"] or 0)
    used = sold + money.invested - shared - money.have
    left = max(ZERO, money.net)
    reserve_goal = baht(sold * RESERVE_PCT / 100)
    reserve = min(left, reserve_goal)
    bills = list(MonthlyBill.objects.filter(is_active=True))
    target = sum((b.amount for b in bills), ZERO)
    working = min(left - reserve, target)
    profit = left - reserve - working
    partners = sorted((tm for tm in TeamMember.objects.filter(is_partner=True)), key=lambda t: (-t.share_pct, t.name))
    return Piles(sold, money.invested, used, shared, money.have, money.owe_total, target, working, reserve, reserve_goal,
                 profit, _by_pct(partners, profit), _by_pct(partners, target - working), [b.name for b in bills])


# ---------------------------------------------------------------- monthly bills


@dataclass
class BillDue:
    bill: MonthlyBill
    due: date
    paid: Expense | None

    def days(self, today: date) -> int:
        return (self.due - today).days


def bills_for(m: date) -> list[BillDue]:
    """Every active bill for month m and the expense that paid it (if any)."""
    m = month_of(m)
    paid = {e.bill_id: e for e in expenses_between(m, month_end(m)).filter(bill__isnull=False)}
    end = month_end(m).day
    return [BillDue(b, m.replace(day=min(b.day, end)), paid.get(b.pk)) for b in MonthlyBill.objects.filter(is_active=True)]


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
