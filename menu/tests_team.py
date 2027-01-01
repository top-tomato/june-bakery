"""หน้าทีมงาน /team/: สิทธิ์ รายรับ รายจ่าย ตรวจ ปิดยอด แบ่งเงิน ภาษี ทีมงาน และล็อกอินด้วย LINE"""

import base64
import hashlib
import hmac
import json
import tempfile
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from menu import books, line_bot
from menu.models import (
    CapitalMove,
    Expense,
    LineGroup,
    LinePerson,
    MonthClose,
    MonthlyBill,
    Order,
    Payout,
    ShopInfo,
    TeamMember,
)
from menu.tests import TINY_GIF, make_product

MEDIA = tempfile.mkdtemp()


def member(name: str, **perms: object) -> TeamMember:
    u = get_user_model().objects.create_user(username=f"team-{name}")
    return TeamMember.objects.create(user=u, name=name, **perms)


def at(d: date, h: int = 12) -> datetime:
    return timezone.make_aware(datetime.combine(d, time(h)))


def last_month() -> date:
    today = timezone.localdate()
    return books.month_of(today.replace(day=1) - timedelta(days=1))


@override_settings(MEDIA_ROOT=MEDIA)
class TeamAccessTests(TestCase):
    def setUp(self) -> None:
        self.product = make_product(price=120)
        self.mer = member("เมร์", can_income=True)
        self.top = member("ท๊อป", is_partner=True, can_expense=True, is_accountant=True, share_pct=Decimal(30))
        self.june = member("จูน", is_partner=True, can_expense=True, can_income=True, share_pct=Decimal(70))

    def test_login_required_and_pages_follow_permissions(self) -> None:
        self.assertEqual(self.client.get(reverse("team:home")).status_code, 401)
        self.client.force_login(self.mer.user)
        home = self.client.get(reverse("team:home"))
        self.assertContains(home, "+ รายรับ")
        self.assertNotContains(home, "+ รายจ่าย")
        for name in ("team:expense", "team:review", "team:split", "team:shop", "team:members", "team:tax", "team:ledger", "team:close"):
            self.assertEqual(self.client.get(reverse(name)).status_code, 403, name)
        self.assertEqual(self.client.get(reverse("team:prep")).status_code, 200)

    def test_someone_without_any_permission_or_team_row_is_refused(self) -> None:
        stranger = get_user_model().objects.create_user(username="x")
        self.client.force_login(stranger)
        self.assertEqual(self.client.get(reverse("team:home")).status_code, 403)
        owner = get_user_model().objects.create_superuser(username="owner", password="pw-123-xyz")
        self.client.force_login(owner)
        self.assertEqual(self.client.get(reverse("team:review")).status_code, 200)  # the owner sees everything

    def test_income_is_saved_for_review_and_shows_in_mine(self) -> None:
        self.client.force_login(self.mer.user)
        r = self.client.post(reverse("team:income"), {"kind": "now", "product": self.product.pk, "qty": "2", "unit_price": "120", "channel": "store", "payment": "cash"})
        self.assertRedirects(r, reverse("team:mine"))
        o = Order.objects.get()
        self.assertEqual((o.total, o.created_by, o.reviewed_at), (240, self.mer.user, None))
        self.assertContains(self.client.get(reverse("team:mine")), "+240")
        # pre-order needs a name and a pickup time
        r = self.client.post(reverse("team:income"), {"kind": "pre", "qty": "1", "unit_price": "120"})
        self.assertEqual(Order.objects.count(), 1)

    @override_settings(MEDIA_ROOT=MEDIA)
    def test_income_says_who_got_the_money_and_its_slip_opens_from_the_ledger(self) -> None:
        base = {"kind": "now", "product": self.product.pk, "qty": "1", "unit_price": "120", "channel": "line", "payment": "transfer"}
        self.client.force_login(self.june.user)
        self.assertContains(self.client.get(reverse("team:income")), "รับเงินโดย")
        self.client.post(reverse("team:income"), base | {"got_by": "", "slip": SimpleUploadedFile("s.gif", TINY_GIF, content_type="image/gif")})
        self.client.post(reverse("team:income"), base | {"unit_price": "450", "payment": "cash", "got_by": str(self.mer.user_id)})
        self.client.post(reverse("team:income"), base | {"unit_price": "99", "got_by": "999999"})  # not in the team = บัญชีร้าน
        shop, cash, odd = Order.objects.order_by("pk")
        self.assertEqual((shop.got_by, cash.got_by, odd.got_by), (None, self.mer.user, None))
        self.client.force_login(self.top.user)
        page = self.client.get(reverse("team:ledger")).content.decode()
        self.assertIn("รับ / จ่ายโดย", page)
        self.assertNotIn("จดโดย", page)
        self.assertIn("บัญชีร้าน", page)
        self.assertIn(reverse("team:order_slip", args=[shop.pk]), page)  # the customer's slip opens
        self.assertNotIn(reverse("team:order_slip", args=[cash.pk]), page)  # no slip, no link
        self.assertEqual(self.client.get(reverse("team:order_slip", args=[shop.pk])).status_code, 200)
        by_mer = self.client.get(reverse("team:ledger") + f"?u={self.mer.user_id}&t=in").content.decode()
        self.assertIn("+450", by_mer)
        self.assertNotIn("+120", by_mer)

    @override_settings(MEDIA_ROOT=MEDIA)
    def test_income_detail_page(self) -> None:
        base = {"kind": "now", "product": self.product.pk, "qty": "2", "unit_price": "120", "channel": "line", "payment": "transfer"}
        self.client.force_login(self.mer.user)
        self.client.post(reverse("team:income"), base | {"who": "คุณกระต่าย", "note": "ลูกค้าโอนเอง", "slip": SimpleUploadedFile("s.gif", TINY_GIF, content_type="image/gif")})
        o = Order.objects.get()
        url = reverse("team:income-detail", args=[o.pk])
        page = self.client.get(url)  # the one who wrote it can look
        self.assertContains(page, "+240 บาท")
        self.assertContains(page, "คุณกระต่าย")
        self.assertContains(page, "บัญชีร้าน")
        self.assertContains(page, reverse("team:order_slip", args=[o.pk]))
        self.assertNotContains(page, "ถูกต้อง")  # only the accountant reviews
        self.client.post(url, {"act": "ok"})
        o.refresh_from_db()
        self.assertIsNone(o.reviewed_at)
        stranger = member("คนอื่น", can_income=True)
        self.client.force_login(stranger.user)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.client.force_login(self.top.user)
        self.assertContains(self.client.get(reverse("team:ledger")), url)  # the row opens it
        self.assertContains(self.client.get(url), "ถูกต้อง")
        self.assertRedirects(self.client.post(url, {"act": "ok"}), url)
        o.refresh_from_db()
        self.assertEqual(o.reviewed_by, self.top.user)
        self.assertContains(self.client.get(url), "ตรวจแล้ว")

    @override_settings(MEDIA_ROOT=MEDIA)
    def test_income_takes_several_pictures(self) -> None:
        gif = lambda n: SimpleUploadedFile(n, TINY_GIF, content_type="image/gif")  # noqa: E731
        base = {"kind": "now", "product": self.product.pk, "qty": "1", "unit_price": "250", "channel": "line", "payment": "transfer"}
        self.client.force_login(self.mer.user)
        self.assertContains(self.client.get(reverse("team:income")), 'name="slip" accept="image/*" id="slipIn" multiple')
        self.client.post(reverse("team:income"), base | {"slip": [gif("a.gif"), gif("b.gif"), gif("c.gif")]})
        o = Order.objects.get()
        self.assertTrue(o.slip)
        self.assertEqual(o.photos.count(), 2)
        url = reverse("team:income-detail", args=[o.pk])
        page = self.client.get(url)
        self.assertContains(page, "3 รูป")
        first = o.photos.first()
        self.assertContains(page, reverse("team:order_photo", args=[first.pk]))
        self.assertEqual(self.client.get(reverse("team:order_photo", args=[first.pk])).status_code, 200)
        self.client.post(url, {"act": "photo", "photo": gif("d.gif")})
        self.client.post(url, {"act": "photo_del", "photo": first.pk})
        self.assertEqual(o.photos.count(), 2)
        self.assertFalse(o.photos.filter(pk=first.pk).exists())
        stranger = member("คนอื่น", can_income=True)
        self.client.force_login(stranger.user)
        self.assertEqual(self.client.get(reverse("team:order_photo", args=[o.photos.first().pk])).status_code, 404)
        self.client.post(url, {"act": "photo_del", "photo": o.photos.first().pk})
        self.assertEqual(o.photos.count(), 2)  # not theirs

    def test_accountant_writes_an_earlier_day_and_a_cake_not_on_the_menu(self) -> None:
        day = timezone.localdate() - timedelta(days=1)
        base = {"kind": "now", "qty": "200", "unit_price": "20", "channel": "line", "payment": "transfer"}
        TeamMember.objects.filter(pk=self.top.pk).update(can_income=True)
        self.client.force_login(self.top.user)
        page = self.client.get(reverse("team:income"))
        self.assertContains(page, 'name="got_date"')
        self.assertContains(page, 'value="other"')
        self.client.post(reverse("team:income"), base | {"product": "other", "product_name": ""})
        self.assertFalse(Order.objects.exists())  # "other" needs a name
        r = self.client.post(reverse("team:income"), base | {"product": "other", "product_name": "บราวนี่", "got_date": day.isoformat(), "got_time": "17:53"})
        self.assertRedirects(r, reverse("team:mine"))
        o = Order.objects.get()
        self.assertEqual((o.product, o.product_name, o.total), (None, "บราวนี่", 4000))
        self.assertEqual(timezone.localtime(o.created_at).replace(tzinfo=None), datetime.combine(day, time(17, 53)))
        page = self.client.get(reverse("team:income-edit", args=[o.pk]))
        self.assertContains(page, 'value="บราวนี่"')
        self.assertContains(page, 'value="17:53"')
        # today with no time keeps "now"; the future is refused
        before = timezone.now()
        self.client.post(reverse("team:income"), base | {"product": self.product.pk, "got_date": timezone.localdate().isoformat(), "got_time": ""})
        self.assertGreaterEqual(Order.objects.latest("pk").created_at, before)
        self.client.post(reverse("team:income"), base | {"product": self.product.pk, "got_date": (timezone.localdate() + timedelta(days=1)).isoformat()})
        self.assertEqual(Order.objects.count(), 2)
        # staff cannot move the day
        self.client.force_login(self.mer.user)
        self.assertNotContains(self.client.get(reverse("team:income")), 'name="got_date"')
        self.client.post(reverse("team:income"), base | {"product": self.product.pk, "got_date": day.isoformat(), "got_time": "09:00"})
        self.assertEqual(timezone.localtime(Order.objects.latest("pk").created_at).date(), timezone.localdate())

    def test_staff_edit_only_their_own_entries_of_today(self) -> None:
        o = Order.objects.create(product_name="ชิฟฟ่อน", qty=1, unit_price=120, created_by=self.mer.user, created_at=timezone.now() - timedelta(days=1))
        self.client.force_login(self.mer.user)
        self.assertRedirects(self.client.get(reverse("team:income-edit", args=[o.pk])), reverse("team:mine"))
        self.client.post(reverse("team:delete", args=["in", o.pk]))
        self.assertTrue(Order.objects.filter(pk=o.pk).exists())
        self.client.force_login(self.top.user)  # the accountant may fix it
        self.client.post(reverse("team:delete", args=["in", o.pk]))
        self.assertFalse(Order.objects.filter(pk=o.pk).exists())

    def test_expense_with_receipt_is_private(self) -> None:
        self.client.force_login(self.june.user)
        gif = SimpleUploadedFile("r.gif", TINY_GIF, content_type="image/gif")
        r = self.client.post(reverse("team:expense"), {"amount": "300", "note": "มะพร้าว", "category": "ingredients", "paid_from": "own",
                                                       "date": timezone.localdate().isoformat(), "receipt": gif})
        self.assertRedirects(r, reverse("team:mine"))
        e = Expense.objects.get()
        self.assertTrue(e.receipt.name.startswith("private/receipts/"))
        self.assertEqual(self.client.get(reverse("team:receipt", args=[e.pk])).status_code, 200)
        self.assertEqual(self.client.get("/media/" + e.receipt.name).status_code, 404)  # never served publicly
        self.client.force_login(self.mer.user)
        self.assertEqual(self.client.get(reverse("team:receipt", args=[e.pk])).status_code, 404)
        self.client.force_login(self.top.user)
        self.assertEqual(self.client.get(reverse("team:receipt", args=[e.pk])).status_code, 200)

    def test_expense_without_receipt_and_future_date(self) -> None:
        self.client.force_login(self.top.user)
        self.client.post(reverse("team:expense"), {"amount": "50", "category": "other", "paid_from": "cash", "date": timezone.localdate().isoformat(),
                                                   "bought_at": "ตลาด", "no_receipt": "1"})
        e = Expense.objects.get()
        self.assertEqual((e.bought_at, bool(e.receipt)), ("ตลาด", False))
        self.client.post(reverse("team:expense"), {"amount": "50", "category": "other", "paid_from": "cash", "date": (timezone.localdate() + timedelta(days=3)).isoformat()})
        self.assertEqual(Expense.objects.count(), 1)

    def test_review_ok_and_ask(self) -> None:
        e = Expense.objects.create(amount=500, note="กล่อง", created_by=self.june.user)
        o = Order.objects.create(product_name="ชิฟฟ่อน", qty=1, unit_price=120, created_by=self.mer.user)
        self.client.force_login(self.top.user)
        page = self.client.get(reverse("team:review"))
        self.assertContains(page, "ไม่มีใบเสร็จ")
        self.client.post(reverse("team:review"), {"kind": "out", "pk": e.pk, "act": "ask", "q": "ขอรูปใบเสร็จ"})
        self.client.post(reverse("team:review"), {"kind": "in", "pk": o.pk, "act": "ok"})
        e.refresh_from_db()
        o.refresh_from_db()
        self.assertEqual(e.query, "ขอรูปใบเสร็จ")
        self.assertIsNotNone(o.reviewed_at)
        self.client.force_login(self.june.user)
        self.assertContains(self.client.get(reverse("team:mine")), "ขอรูปใบเสร็จ")


@override_settings(MEDIA_ROOT=MEDIA)
class TeamBooksTests(TestCase):
    def setUp(self) -> None:
        self.top = member("ท๊อป", is_partner=True, can_expense=True, is_accountant=True, share_pct=Decimal(30))
        self.june = member("จูน", is_partner=True, can_expense=True, share_pct=Decimal(70))
        self.mer = member("เมร์", can_expense=True)
        self.m = last_month()
        d = self.m.replace(day=10)
        Order.objects.create(product_name="ชิฟฟ่อน", qty=500, unit_price=120, created_at=at(d), reviewed_at=at(d))
        Expense.objects.create(date=d, amount=37_000, category="ingredients", reviewed_at=at(d))
        Expense.objects.create(date=d, amount=700, category="packaging", paid_from="own", created_by=self.june.user, reviewed_at=at(d))
        Expense.objects.create(date=d, amount=300, category="other", paid_from="own", created_by=self.mer.user, reviewed_at=at(d))

    def test_month_and_split_math(self) -> None:
        mb = books.month_books(self.m)
        self.assertEqual((mb.income, mb.spend, mb.profit, mb.keep, mb.pool), (60_000, 38_000, 22_000, 4_400, 17_600))
        partners, others = books.split(mb)
        by = {s.member.name: s for s in partners}
        self.assertEqual((by["ท๊อป"].share, by["ท๊อป"].reimburse), (5_280, 0))
        self.assertEqual((by["จูน"].share, by["จูน"].reimburse, by["จูน"].total), (12_320, 700, 13_020))
        self.assertEqual([(s.member.name, s.reimburse) for s in others], [("เมร์", 300)])

    def test_deposit_counts_as_money_gone_and_is_paid_back(self) -> None:
        Expense.objects.create(date=self.m.replace(day=11), amount=15_000, category="deposit", paid_from="own", created_by=self.june.user)
        mb = books.month_books(self.m)
        self.assertEqual((mb.spend, mb.deposits, mb.profit), (53_000, 0, 7_000))  # owner's call: a deposit is spent
        self.assertIn("deposit", dict(mb.by_category))
        by = {s.member.name: s for s in books.split(mb)[0]}
        self.assertEqual(by["จูน"].reimburse, 15_700)

    def test_accountant_writes_down_someone_elses_slip(self) -> None:
        self.client.force_login(self.top.user)
        today = timezone.localdate().isoformat()
        page = self.client.get(reverse("team:expense"))
        self.assertContains(page, "ใครออกเงิน")
        self.client.post(reverse("team:expense"), {"amount": "2808", "note": "เตาอบ", "category": "other", "paid_from": "own",
                                                   "paid_by": self.june.user_id, "date": today, "bought_at": "Shopee", "no_receipt": "1"})
        e = Expense.objects.get(note="เตาอบ")
        self.assertEqual((e.created_by, e.paid_by, e.payer), (self.top.user, self.june.user, self.june.user))
        self.assertIn("เงินจูน", self.client.get(reverse("team:review")).content.decode())
        # staff can't say someone else paid: it's always their own money
        self.client.force_login(self.mer.user)
        self.assertNotContains(self.client.get(reverse("team:expense")), "ใครออกเงิน")
        self.client.post(reverse("team:expense"), {"amount": "40", "category": "other", "paid_from": "own", "paid_by": self.june.user_id,
                                                   "date": today, "bought_at": "ตลาด", "no_receipt": "1"})
        self.assertIsNone(Expense.objects.get(amount=40).paid_by)

    def test_close_locks_the_month_then_payouts_keep_the_numbers(self) -> None:
        self.client.force_login(self.top.user)
        url = reverse("team:close")
        m = f"{self.m:%Y-%m}"
        self.client.post(url, {"m": m, "act": "close"})
        self.assertFalse(MonthClose.is_closed(self.m))  # cash + bank not entered yet
        self.client.post(url, {"m": m, "act": "cash", "v": "1,850"})
        self.client.post(url, {"m": m, "act": "bank", "v": "41250"})
        r = self.client.post(url, {"m": m, "act": "close"})
        self.assertRedirects(r, f"{reverse('team:split')}?m={m}")
        self.assertTrue(MonthClose.is_closed(self.m))
        # nothing in a closed month can be added, changed or removed
        self.client.post(reverse("team:expense"), {"amount": "10", "category": "other", "paid_from": "bank", "date": self.m.replace(day=12).isoformat()})
        self.assertEqual(Expense.objects.count(), 3)
        e = Expense.objects.first()
        self.client.post(reverse("team:delete", args=["out", e.pk]))
        self.assertTrue(Expense.objects.filter(pk=e.pk).exists())
        # pay the partner: the amount is kept as it was
        self.client.post(reverse("team:split"), {"m": m, "member": self.june.pk})
        p = Payout.objects.get()
        self.assertEqual((p.share, p.reimburse), (12_320, 700))
        self.client.force_login(self.june.user)
        self.assertContains(self.client.get(reverse("team:shop") + f"?m={m}"), "โอนแล้ว")
        self.client.force_login(self.top.user)
        self.client.post(url, {"m": m, "act": "reopen"})
        self.assertTrue(MonthClose.is_closed(self.m))  # paid already: can't reopen

    def test_ledger_csv(self) -> None:
        self.client.force_login(self.top.user)
        r = self.client.get(reverse("team:ledger") + f"?m={self.m:%Y-%m}&csv=1")
        body = r.content.decode("utf-8")
        self.assertTrue(body.startswith("﻿"))
        self.assertIn("ชิฟฟ่อน", body)
        self.assertEqual(body.count("\n"), 5)  # header + 4 rows

    def test_tax_estimate(self) -> None:
        self.assertEqual(books.pit(Decimal(0)), 0)
        self.assertEqual(books.pit(Decimal(200_000)), 2_500)
        self.assertEqual(books.pit(Decimal(400_000)), 17_500)
        self.client.force_login(self.top.user)
        self.assertContains(self.client.get(reverse("team:tax")), "ภ.ง.ด.")


class TeamMembersAndLineTests(TestCase):
    def setUp(self) -> None:
        self.top = member("ท๊อป", is_accountant=True)

    def test_add_member_toggle_and_keep_one_accountant(self) -> None:
        self.client.force_login(self.top.user)
        r = self.client.post(reverse("team:members"), {"act": "add", "name": "เมร์", "can_income": "1"}, follow=True)
        self.assertContains(r, "/team/link/")
        mer = TeamMember.objects.get(name="เมร์")
        self.assertTrue(mer.can_income and not mer.can_expense)
        self.assertFalse(mer.user.has_usable_password())
        self.client.post(reverse("team:members"), {"act": "perm", "pk": mer.pk, "f": "can_expense"})
        mer.refresh_from_db()
        self.assertTrue(mer.can_expense)
        self.client.post(reverse("team:members"), {"act": "perm", "pk": self.top.pk, "f": "is_accountant"})
        self.top.refresh_from_db()
        self.assertTrue(self.top.is_accountant)  # the last accountant stays
        self.client.post(reverse("team:members"), {"act": "keep", "v": "25"})
        self.assertEqual(ShopInfo.load().keep_pct, 25)

    @override_settings(LIFF_ID="123-abc", LINE_LOGIN_CHANNEL_ID="123")
    def test_link_once_then_login_with_line(self) -> None:
        mer = member("เมร์", can_income=True)
        token = __import__("menu.team", fromlist=["new_invite"]).new_invite(mer)
        url = reverse("team:link", args=[token])
        self.assertContains(self.client.get(url), "คุณคือ เมร์ ใช่ไหม")
        with mock.patch("menu.line_auth.id_token_claims", return_value={"sub": "U" + "a" * 32}):
            r = self.client.post(url, {"id_token": "t"})
            self.assertTrue(r.json()["ok"])
            mer.refresh_from_db()
            self.assertEqual(mer.line_user_id, "U" + "a" * 32)
            self.assertEqual(self.client.get(url).status_code, 404)  # used up
            self.client.logout()
            self.assertTrue(self.client.post(reverse("team:auth-line"), {"id_token": "t"}).json()["ok"])
            self.assertEqual(self.client.get(reverse("team:home")).status_code, 200)
        with mock.patch("menu.line_auth.id_token_claims", return_value={"sub": "U" + "b" * 32, "name": "Jame", "picture": "https://p/x"}):
            self.client.logout()
            self.assertEqual(self.client.post(reverse("team:auth-line"), {"id_token": "t"}).status_code, 403)
        lp = LinePerson.objects.get(line_user_id="U" + "b" * 32)  # not in the team: the accountant sees the name to bind
        self.assertEqual((lp.name, lp.picture), ("Jame", "https://p/x"))

    def test_rich_menu_buttons_land_on_their_page(self) -> None:
        home = reverse("team:home")
        self.client.force_login(self.top.user)
        self.assertRedirects(self.client.get(home, {"liff.state": "/review/"}), reverse("team:review"))
        self.assertRedirects(self.client.get(home, {"liff.state": "/link/abc/"}), "/team/link/abc/", fetch_redirect_response=False)
        for bad in ("//evil.example/", "https://evil.example/", "/\\evil.example"):
            self.assertEqual(self.client.get(home, {"liff.state": bad}).status_code, 200, bad)
        self.client.logout()  # not logged in yet: still goes to the page, which shows the LINE login
        self.assertRedirects(self.client.get(home, {"liff.state": "/income/"}), reverse("team:income"), target_status_code=401)

    def test_expired_link(self) -> None:
        mer = member("เมร์", can_income=True)
        token = __import__("menu.team", fromlist=["new_invite"]).new_invite(mer)
        TeamMember.objects.filter(pk=mer.pk).update(invite_expires=timezone.now() - timedelta(minutes=1))
        self.assertEqual(self.client.get(reverse("team:link", args=[token])).status_code, 404)


@override_settings(LIFF_ID="123-abc", LINE_LOGIN_CHANNEL_ID="123", LINE_CHANNEL_ACCESS_TOKEN="test-token")
class TeamRichMenuTests(TestCase):
    """rich menu per person: menus are created once per set of permissions, linked per LINE user, unlinked when removed."""

    def setUp(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.n = 0

        def fake(method: str, url: str, body: bytes | None = None, ctype: str = "application/json") -> dict:
            self.calls.append((method, url.split("/v2/bot")[-1]))
            if url.endswith("/richmenu") and method == "POST":
                self.n += 1
                return {"richMenuId": f"richmenu-{self.n}"}
            return {}

        patcher = mock.patch("menu.richmenu._call", side_effect=fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        on = mock.patch("menu.richmenu.PER_PERSON", True)  # switched off in the shop; the machinery stays tested
        on.start()
        self.addCleanup(on.stop)
        self.top = member("ท๊อป", is_accountant=True, line_user_id="U" + "a" * 32)

    def test_switched_off_everyone_gets_the_shop_menu(self) -> None:
        from menu import richmenu

        with mock.patch("menu.richmenu.PER_PERSON", False):
            self.top.can_income = True
            self.assertTrue(richmenu.sync_member(self.top))
        self.assertEqual(self.calls, [("DELETE", f"/user/{self.top.line_user_id}/richmenu")])

    def test_buttons_follow_permissions(self) -> None:
        from menu import richmenu

        self.assertEqual([b.label for b in richmenu.buttons_for({"can_income"})], ["+ รายรับ", "ต้องเตรียม", "หน้าหลัก"])
        self.assertEqual([b.label for b in richmenu.buttons_for({"is_partner", "can_expense", "is_accountant"})], ["+ รายจ่าย", "บัญชี", "ร้านเดือนนี้", "หน้าหลัก"])
        self.assertEqual(len(richmenu.all_specs()), 15)
        for spec in richmenu.all_specs():  # every set of permissions has its picture
            self.assertTrue(richmenu.image_path(spec["key"]).is_file(), spec["key"])
        body = richmenu.menu_body("in", richmenu.buttons_for({"can_income"}))
        self.assertEqual(body["areas"][0]["action"]["uri"], "https://liff.line.me/123-abc/income/")
        self.assertEqual(sum(a["bounds"]["width"] for a in body["areas"]), 2500)

    def test_toggle_links_and_reuses_menus(self) -> None:
        self.client.force_login(self.top.user)
        mer = member("เมร์", can_income=True, line_user_id="U" + "b" * 32)
        url = reverse("team:members")
        self.client.post(url, {"act": "perm", "pk": mer.pk, "f": "can_expense"})  # in-out: create + upload + link
        self.assertEqual(self.calls, [("POST", "/richmenu"), ("POST", "/richmenu/richmenu-1/content"), ("POST", f"/user/{mer.line_user_id}/richmenu/richmenu-1")])
        self.calls.clear()
        self.client.post(url, {"act": "perm", "pk": mer.pk, "f": "can_expense"})  # back to in: a new menu
        self.client.post(url, {"act": "perm", "pk": mer.pk, "f": "can_expense"})  # in-out again: reused, only linked
        self.assertEqual(self.calls[-1], ("POST", f"/user/{mer.line_user_id}/richmenu/richmenu-1"))
        self.assertEqual(sum(1 for c in self.calls if c == ("POST", "/richmenu")), 1)

    def test_removed_member_gets_the_shop_menu_back(self) -> None:
        self.client.force_login(self.top.user)
        mer = member("เมร์", can_income=True, line_user_id="U" + "b" * 32)
        self.client.post(reverse("team:members"), {"act": "remove", "pk": mer.pk})
        self.assertIn(("DELETE", f"/user/{'U' + 'b' * 32}/richmenu"), self.calls)

    def test_linking_sets_the_menu_and_line_errors_do_not_break_the_page(self) -> None:
        from menu import richmenu
        from menu.team import new_invite

        jem = member("เจม", is_partner=True, can_expense=True)
        token = new_invite(jem)
        with mock.patch("menu.line_auth.id_token_claims", return_value={"sub": "U" + "c" * 32}):
            self.assertTrue(self.client.post(reverse("team:link", args=[token]), {"id_token": "t"}).json()["ok"])
        self.assertTrue(any(c[1].startswith(f"/user/{'U' + 'c' * 32}/richmenu/") for c in self.calls))
        with mock.patch("menu.richmenu._call", side_effect=richmenu.LineError("down")):
            self.assertFalse(richmenu.sync_member(TeamMember.objects.get(pk=jem.pk)))

    def test_resync_button_and_login_set_the_menu(self) -> None:
        self.client.force_login(self.top.user)
        self.client.post(reverse("team:members"), {"act": "richmenus"})
        self.assertIn(("POST", f"/user/{self.top.line_user_id}/richmenu/richmenu-1"), self.calls)
        self.calls.clear()
        self.client.logout()
        with mock.patch("menu.line_auth.id_token_claims", return_value={"sub": self.top.line_user_id}):
            self.assertTrue(self.client.post(reverse("team:auth-line"), {"id_token": "t"}).json()["ok"])
        self.assertEqual(self.calls, [("POST", f"/user/{self.top.line_user_id}/richmenu/richmenu-1")])

    @override_settings(LINE_CHANNEL_ACCESS_TOKEN="")
    def test_no_token_no_calls(self) -> None:
        from menu import richmenu

        self.assertFalse(richmenu.sync_member(self.top))
        self.assertEqual(self.calls, [])


@override_settings(MEDIA_ROOT=MEDIA)
@override_settings(MEDIA_ROOT=MEDIA)
class TeamCapitalTests(TestCase):
    """The 5 slips from 2 Dec 2026: partners paid with their own money and count it as capital."""

    def setUp(self) -> None:
        self.top = member("ท๊อป", is_partner=True, can_expense=True, is_accountant=True, share_pct=Decimal(20))
        self.june = member("จูน", is_partner=True, can_expense=True, share_pct=Decimal(40))
        self.james = member("เจมส์", is_partner=True, can_expense=True, share_pct=Decimal(40))
        self.mer = member("เมร์", can_expense=True)
        d = timezone.localdate()
        for amt, cat, who in ((1000, "deposit", self.june), (1000, "other", self.james), (800, "delivery", self.june), (15000, "deposit", self.june), (2808, "other", self.june)):
            Expense.objects.create(date=d, amount=amt, category=cat, paid_from="invest", created_by=self.top.user, paid_by=who.user)

    def test_capital_by_share_and_who_sends_whom(self) -> None:
        m = books.shop_money()
        self.assertEqual((m.have, m.owe_total, m.net, m.invested, m.deposits), (0, 0, 0, 20_608, 0))
        by = {c.member.name: c for c in m.capital}
        self.assertEqual((by["ท๊อป"].should, by["จูน"].put, by["เจมส์"].short), (Decimal("4121.60"), 19_608, Decimal("7243.20")))
        self.assertEqual(sorted((x.sender.name, x.receiver.name, x.amount) for x in m.moves), [("ท๊อป", "จูน", Decimal("4121.60")), ("เจมส์", "จูน", Decimal("7243.20"))])
        self.assertEqual(books.split(books.month_books(timezone.localdate()))[0][1].reimburse, 0)  # capital is never paid back
        # pressing โอนแล้ว evens it out
        self.client.force_login(self.james.user)
        page = self.client.get(reverse("team:capital"))
        self.assertContains(page, "7,243.20")
        for x in m.moves:
            self.client.post(reverse("team:capital"), self.sent(x.sender, x.receiver, x.amount))
        self.assertEqual(books.shop_money().moves, [])
        self.assertContains(self.client.get(reverse("team:capital")), "ไม่ต้องโอนให้กัน")
        self.client.force_login(self.mer.user)
        self.assertEqual(self.client.get(reverse("team:capital")).status_code, 403)

    def sent(self, a: TeamMember, b: TeamMember, amount: object, slip: bool = True) -> dict[str, object]:
        d: dict[str, object] = {"sender": a.pk, "receiver": b.pk, "amount": amount, "sent_at": timezone.localtime().strftime("%Y-%m-%dT%H:%M")}
        if slip:
            d["slip"] = SimpleUploadedFile("s.gif", TINY_GIF, content_type="image/gif")
        return d

    def test_transfer_needs_a_slip_and_stays_in_the_log(self) -> None:
        self.client.force_login(self.top.user)
        url = reverse("team:capital")
        self.client.post(url, self.sent(self.james, self.june, 7_243, slip=False))
        self.assertFalse(CapitalMove.objects.exists())  # no slip, nothing recorded
        self.client.post(url, self.sent(self.james, self.june, 7_243) | {"sent_at": "2999-01-01T10:00"})
        self.assertFalse(CapitalMove.objects.exists())  # not in the future
        self.client.post(url, self.sent(self.james, self.james, 7_243))
        self.assertFalse(CapitalMove.objects.exists())
        self.client.post(url, self.sent(self.james, self.june, 7_243))
        mv = CapitalMove.objects.get()
        self.assertTrue(mv.slip.name.startswith("private/capital/"))
        self.assertEqual((mv.by, mv.sent_at is not None), (self.top.user, True))
        self.assertEqual(self.client.get(reverse("team:capital_slip", args=[mv.pk])).status_code, 200)
        page = self.client.get(url)
        self.assertContains(page, "log การโอน")
        self.assertContains(page, "บันทึกแล้ว")
        self.client.force_login(self.mer.user)  # staff cannot see slips
        self.assertEqual(self.client.get(reverse("team:capital_slip", args=[mv.pk])).status_code, 404)
        # void: someone else's record needs the accountant; a reason is required; the row stays
        self.client.force_login(self.june.user)
        self.client.post(url, {"act": "void", "pk": mv.pk, "reason": "กดซ้ำ"})
        self.assertIsNone(CapitalMove.objects.get().void_at)
        self.client.force_login(self.top.user)
        self.client.post(url, {"act": "void", "pk": mv.pk, "reason": ""})
        self.assertIsNone(CapitalMove.objects.get().void_at)
        self.assertEqual({x.sender.name for x in books.shop_money().moves}, {"ท๊อป"})
        self.client.post(url, {"act": "void", "pk": mv.pk, "reason": "กดซ้ำ"})
        mv.refresh_from_db()
        self.assertEqual((mv.void_by, mv.void_reason), (self.top.user, "กดซ้ำ"))
        self.assertEqual({x.sender.name for x in books.shop_money().moves}, {"ท๊อป", "เจมส์"})  # voided money no longer counts
        page = self.client.get(url)
        self.assertContains(page, "ยกเลิกโดย ท๊อป")
        self.assertContains(page, "กดซ้ำ")

    def test_money_goes_negative_when_the_shop_owes(self) -> None:
        Expense.objects.create(amount=500, category="ingredients", paid_from="own", created_by=self.mer.user)
        Order.objects.create(product_name="ชิฟฟ่อน", qty=2, unit_price=120)
        Expense.objects.create(amount=100, category="packaging", paid_from="cash")
        m = books.shop_money()
        self.assertEqual((m.have, m.owe_total, m.net), (140, 500, -360))
        self.client.force_login(self.top.user)
        self.assertContains(self.client.get(reverse("team:home")), "ติดลบ")

    def test_expense_form_invest_only_for_partners(self) -> None:
        self.client.force_login(self.top.user)
        today = timezone.localdate().isoformat()
        base = {"category": "other", "paid_from": "own", "date": today, "bought_at": "x", "no_receipt": "1", "own_kind": "invest"}
        self.client.post(reverse("team:expense"), base | {"amount": "11", "paid_by": self.june.user_id})
        self.client.post(reverse("team:expense"), base | {"amount": "12", "paid_by": self.mer.user_id})
        self.assertEqual(Expense.objects.get(amount=11).paid_from, "invest")
        self.assertEqual(Expense.objects.get(amount=12).paid_from, "own")  # staff money is always paid back
        self.client.force_login(self.mer.user)
        self.client.post(reverse("team:expense"), base | {"amount": "13"})
        self.assertEqual(Expense.objects.get(amount=13).paid_from, "own")
        self.client.force_login(self.james.user)
        self.client.post(reverse("team:expense"), base | {"amount": "14"})
        self.assertEqual(Expense.objects.get(amount=14).paid_from, "invest")
        self.assertContains(self.client.get(reverse("team:mine")), "ลงทุน")


class TeamBillsAndLedgerTests(TestCase):
    def setUp(self) -> None:
        self.top = member("ท๊อป", is_partner=True, can_expense=True, is_accountant=True, share_pct=Decimal(100))
        self.mer = member("เมร์", can_expense=True)

    def test_shop_bills_come_from_the_migration_and_pay_once_a_month(self) -> None:
        from menu.models import MonthlyBill

        self.assertEqual(sorted(MonthlyBill.objects.values_list("name", "amount", "day")), [("ค่าจ้างพนักงาน", 15000, 1), ("ค่าเช่าร้าน", 8000, 1)])
        self.client.force_login(self.top.user)
        page = self.client.get(reverse("team:home"))
        self.assertContains(page, "ต้องจ่ายเดือนนี้")
        rent = MonthlyBill.objects.get(category="rent")
        r = self.client.post(reverse("team:bill-pay", args=[rent.pk]))
        e = Expense.objects.get(bill=rent)
        self.assertRedirects(r, reverse("team:expense-edit", args=[e.pk]))
        self.assertEqual((e.amount, e.category, e.paid_from), (8000, "rent", "bank"))
        self.client.post(reverse("team:bill-pay", args=[rent.pk]))  # twice = still one
        self.assertEqual(Expense.objects.filter(bill=rent).count(), 1)
        self.assertContains(self.client.get(reverse("team:close")), "ค่าจ้างพนักงาน")  # the unpaid one is listed
        self.client.post(reverse("team:members"), {"act": "bill_save", "pk": rent.pk, "amount": "8500", "day": "5"})
        rent.refresh_from_db()
        self.assertEqual((rent.amount, rent.day), (8500, 5))
        self.client.force_login(self.mer.user)
        self.assertEqual(self.client.post(reverse("team:bill-pay", args=[rent.pk])).status_code, 403)

    def test_ledger_all_months_table(self) -> None:
        today = timezone.localdate()
        old = books.month_of(today) - timedelta(days=1)
        Expense.objects.create(date=old, amount=1000, category="deposit", paid_from="invest", created_by=self.top.user, note="มัดจำจองร้าน")
        Expense.objects.create(date=today, amount=800, category="delivery", paid_from="bank", note="ค่า lalamove")
        self.client.force_login(self.top.user)
        page = self.client.get(reverse("team:ledger")).content.decode()
        for text in ("ทุกเดือน", "มัดจำจองร้าน", "ค่า lalamove", "ลงทุน (ไม่ต้องคืน)", books.month_label(books.month_of(old))):
            self.assertIn(text, page)
        one = self.client.get(reverse("team:ledger") + f"?m={today:%Y-%m}").content.decode()
        self.assertIn("ค่า lalamove", one)
        self.assertNotIn("มัดจำจองร้าน", one)
        csv_ = self.client.get(reverse("team:ledger") + "?m=all&csv=1").content.decode()
        self.assertIn("รับ / จ่ายโดย", csv_)


@override_settings(MEDIA_ROOT=MEDIA)
class ExpenseDetailTests(TestCase):
    def setUp(self) -> None:
        self.top = member("ท๊อป", is_partner=True, can_expense=True, is_accountant=True, share_pct=Decimal(20))
        self.june = member("จูน", is_partner=True, can_expense=True, share_pct=Decimal(80))
        self.mer = member("เมร์", can_expense=True)
        self.e = Expense.objects.create(amount=1892, category="ingredients", paid_from="invest", created_by=self.top.user, paid_by=self.june.user, note="Makro")

    def test_lines_change_the_category_report_and_check_the_total(self) -> None:
        self.client.force_login(self.top.user)
        url = reverse("team:expense-detail", args=[self.e.pk])
        self.assertContains(self.client.get(url), "ของในใบเสร็จ")
        self.client.post(url, {"act": "items", "i_name": ["แป้ง", "ถุง", "ของส่วนตัว"], "i_amount": ["1783", "109", "140"],
                               "i_cat": ["ingredients", "packaging", "other"], "i_not": ["2"]})
        self.assertEqual(self.e.items.count(), 3)
        self.assertTrue(self.e.items.get(name="ของส่วนตัว").not_shop)
        page = self.client.get(url)
        self.assertContains(page, "ตรงกับยอดรายจ่าย")
        by = dict(books.month_books(timezone.localdate()).by_category)
        self.assertEqual((by["ingredients"], by["packaging"]), (1783, 109))
        self.assertNotIn("other", by)
        self.client.post(url, {"act": "ok"})
        self.e.refresh_from_db()
        self.assertIsNotNone(self.e.reviewed_at)
        self.client.force_login(self.mer.user)
        self.assertEqual(self.client.get(url).status_code, 404)  # staff only see their own

    def test_satang_are_shown_not_rounded(self) -> None:
        milk = Expense.objects.create(amount=Decimal("99.75"), category="ingredients", paid_from="invest", created_by=self.top.user, note="นม")
        self.client.force_login(self.top.user)
        page = self.client.get(reverse("team:expense-detail", args=[milk.pk]))
        self.assertContains(page, "−99.75 บาท")
        self.assertContains(self.client.get(reverse("team:expense-detail", args=[self.e.pk])), "−1,892 บาท")  # whole baht stay whole
        self.assertContains(self.client.get(reverse("team:capital")), "1,991.75 บาท")
        for name in ("home", "ledger", "review", "shop", "summary"):
            self.assertEqual(self.client.get(reverse(f"team:{name}")).status_code, 200, name)
        self.assertEqual([books.money_text(Decimal(x)) for x in ("1234.00", "1234.5")], ["1,234", "1,234.50"])

    def test_partners_transfers_are_exact_to_the_satang(self) -> None:
        Expense.objects.create(amount=Decimal("99.75"), category="ingredients", paid_from="invest", created_by=self.top.user, paid_by=self.june.user)
        money = books.shop_money()  # จูน put in 1,991.75; ท๊อป's 20% of it is 398.35
        self.assertEqual([(m.sender.name, m.receiver.name, m.amount) for m in money.moves], [("ท๊อป", "จูน", Decimal("398.35"))])
        self.client.force_login(self.top.user)
        page = self.client.get(reverse("team:capital"))
        self.assertContains(page, 'name="amount" value="398.35"')  # what โอนแล้ว records

    def test_edit_page_shows_the_saved_date_and_payer(self) -> None:
        self.e.date = timezone.localdate() - timedelta(days=1)
        self.e.save()
        self.client.force_login(self.top.user)
        form = self.client.get(reverse("team:expense-edit", args=[self.e.pk])).context["form"]
        self.assertEqual(form["date"].value(), self.e.date)  # not today
        self.assertEqual(form["paid_from"].value(), "invest")  # not the shop account
        blank = self.client.get(reverse("team:expense")).context["form"]
        self.assertEqual((blank["date"].value(), blank["paid_from"].value()), (timezone.localdate(), "bank"))

    @override_settings(MEDIA_ROOT=MEDIA)
    def test_more_than_one_picture(self) -> None:
        self.client.force_login(self.top.user)
        url = reverse("team:expense-detail", args=[self.e.pk])
        pic = lambda n: SimpleUploadedFile(n, TINY_GIF, content_type="image/gif")
        self.client.post(url, {"act": "photo", "photo": pic("order.gif")})
        self.e.refresh_from_db()
        self.assertTrue(self.e.receipt)  # the first picture is the receipt
        self.assertEqual(self.e.photos.count(), 0)
        self.client.post(url, {"act": "photo", "photo": pic("slip.gif")})
        ph = self.e.photos.get()
        page = self.client.get(url)
        self.assertContains(page, "2 รูป")
        self.assertContains(page, reverse("team:receipt_photo", args=[ph.pk]))
        self.assertEqual(self.client.get(reverse("team:receipt_photo", args=[ph.pk])).status_code, 200)
        allp = self.client.get(reverse("team:receipts", args=[self.e.pk]))
        self.assertContains(allp, "2 รูป")
        spend = self.client.get(reverse("team:summary_page", args=["spend"]))
        self.assertContains(spend, reverse("team:receipts", args=[self.e.pk]))
        self.client.force_login(self.mer.user)
        self.assertEqual(self.client.get(reverse("team:receipt_photo", args=[ph.pk])).status_code, 404)
        self.client.force_login(self.top.user)
        self.client.post(url, {"act": "photo_del", "photo": ph.pk})
        self.assertEqual(self.e.photos.count(), 0)
        self.assertTrue(Expense.objects.get(pk=self.e.pk).receipt)  # the first one stays


@override_settings(MEDIA_ROOT=MEDIA)
class McpTests(TestCase):
    def setUp(self) -> None:
        from menu.mcp import token_hash
        from menu.models import AgentToken

        self.top = member("ท๊อป", is_partner=True, can_expense=True, is_accountant=True, share_pct=Decimal(20))
        self.june = member("จูน", is_partner=True, can_expense=True, share_pct=Decimal(80))
        self.ro = AgentToken.objects.create(name="read", token_hash=token_hash("k-read-0123456789"), user=self.top.user)
        self.rw = AgentToken.objects.create(name="write", token_hash=token_hash("k-write-0123456789"), user=self.top.user, can_write=True)

    def rpc(self, key: str, method: str, params: dict | None = None, i: int = 1):  # noqa: ANN201
        import json

        return self.client.post("/mcp/", json.dumps({"jsonrpc": "2.0", "id": i, "method": method, "params": params or {}}),
                                content_type="application/json", headers={"Authorization": f"Bearer {key}"})

    def call(self, key: str, name: str, args: dict) -> dict:
        return self.rpc(key, "tools/call", {"name": name, "arguments": args}).json()["result"]

    def test_auth_and_handshake(self) -> None:
        self.assertEqual(self.client.post("/mcp/", "{}", content_type="application/json").status_code, 401)
        self.assertEqual(self.rpc("wrong-key-0123456789", "initialize").status_code, 401)
        r = self.rpc("k-read-0123456789", "initialize", {"protocolVersion": "2025-06-18"}).json()
        self.assertEqual(r["result"]["capabilities"], {"tools": {}})
        names = [t["name"] for t in self.rpc("k-read-0123456789", "tools/list").json()["result"]["tools"]]
        self.assertIn("shop_money", names)
        self.assertNotIn("add_expense", names)  # read-only key
        self.assertIn("error", self.rpc("k-read-0123456789", "tools/call", {"name": "add_expense", "arguments": {}}).json())
        self.assertEqual(self.client.get("/mcp/").status_code, 405)

    def test_add_expense_goes_to_review_with_lines_and_receipt(self) -> None:
        import base64

        png = base64.b64encode(TINY_GIF).decode()
        bad = self.call("k-write-0123456789", "add_expense", {"amount": 10, "category": "ingredients", "receipt_base64": png})
        self.assertTrue(bad["isError"])  # a GIF isn't a receipt photo
        jpg = base64.b64encode(b"\xff\xd8\xff\xe0" + b"0" * 50).decode()
        r = self.call("k-write-0123456789", "add_expense", {
            "amount": 1892, "category": "ingredients", "paid_from": "invest", "payer": "จูน", "date": timezone.localdate().isoformat(), "note": "Makro",
            "receipt_base64": jpg, "items": [{"name": "แป้ง", "amount": 1783}, {"name": "ถุง", "amount": 109, "category": "packaging"},
                                             {"name": "ส่วนตัว", "amount": 140, "not_shop": True}]})
        self.assertFalse(r["isError"], r)
        e = Expense.objects.get(note="Makro")
        self.assertEqual((e.amount, e.paid_from, e.paid_by, e.agent, e.reviewed_at, e.items.count(), bool(e.receipt)),
                         (1892, "invest", self.june.user, self.rw, None, 3, True))
        more = self.call("k-write-0123456789", "attach_receipt", {"expense_id": e.pk, "receipt_base64": jpg})
        self.assertEqual(more["structuredContent"]["updated"]["pictures"], 2)  # a second picture, the first stays
        wrong = self.call("k-write-0123456789", "add_expense", {"amount": 100, "category": "ingredients", "items": [{"name": "x", "amount": 90}]})
        self.assertIn("add up", wrong["content"][0]["text"])
        money = self.call("k-read-0123456789", "shop_money", {})["structuredContent"]
        self.assertEqual(money["invested"], 1892)
        self.assertEqual(self.ro.logs.count() + self.rw.logs.count(), 5)


    def test_paid_time_sorts_the_day_and_stays_reviewed(self) -> None:
        d = (timezone.localdate() - timedelta(days=1)).isoformat()
        early = self.call("k-write-0123456789", "add_expense", {"amount": 500, "category": "wages", "date": d, "time": "13:18", "note": "ค่าแรง"})
        self.assertEqual(early["structuredContent"]["created"]["time"], "13:18")
        late = Expense.objects.create(date=d, amount=185, category="other", note="ค่ารถ", created_by=self.top.user)  # written down later, no time yet
        self.assertTrue(self.call("k-write-0123456789", "add_expense", {"amount": 1, "category": "other", "time": "25:00"})["isError"])
        late.reviewed_at = timezone.now()
        late.save()
        r = self.call("k-write-0123456789", "set_paid_time", {"expense_id": late.pk, "time": "23:15"})
        self.assertFalse(r["isError"], r)
        late.refresh_from_db()
        self.assertIsNotNone(late.reviewed_at)  # still reviewed
        self.assertEqual([e.note for e in Expense.objects.filter(date=d)], ["ค่ารถ", "ค่าแรง"])  # 23:15 before 13:18, newest first
        self.client.force_login(self.top.user)
        page = self.client.get(reverse("team:ledger"))
        self.assertLess(page.content.decode().index("ค่ารถ"), page.content.decode().index("ค่าแรง"))
        self.assertContains(page, "23:15")
        self.assertContains(page, f'<small class="lid">#{late.pk}</small>')  # the number we use in chat
        edit = self.client.get(reverse("team:expense-edit", args=[late.pk]))
        self.assertContains(edit, 'name="paid_time" value="23:15"')
        from menu.mcp import token_hash
        from menu.models import AgentToken

        AgentToken.objects.create(name="june", token_hash=token_hash("k-june-0123456789"), user=self.june.user, can_write=True)
        self.assertTrue(self.call("k-june-0123456789", "set_paid_time", {"expense_id": late.pk, "time": "10:00"})["isError"])  # not the accountant
        owner = get_user_model().objects.create_superuser("owner", password="x-0123456789")  # the owner isn't in the team list, the pages still treat them as the accountant
        AgentToken.objects.create(name="owner", token_hash=token_hash("k-owner-0123456789"), user=owner, can_write=True)
        self.assertFalse(self.call("k-owner-0123456789", "set_paid_time", {"expense_id": late.pk, "time": "23:15"})["isError"])

class McpSlashTests(TestCase):
    def test_url_without_slash_works(self) -> None:
        self.assertEqual(self.client.post("/mcp", "{}", content_type="application/json").status_code, 401)  # not a 301


@override_settings(MEDIA_ROOT=MEDIA)
class CloseReportTests(TestCase):
    """รายงานปิดยอด: the list of closed months, one month's report (cards / A4), who may see it, numbers as of the month's end."""

    def setUp(self) -> None:
        self.top = member("ท๊อป", is_partner=True, is_accountant=True, can_expense=True, share_pct=Decimal(20))
        self.june = member("จูน", is_partner=True, share_pct=Decimal(40))
        self.james = member("เจมส์", is_partner=True, share_pct=Decimal(40))
        self.mer = member("เมร์", can_income=True)
        MonthlyBill.objects.all().delete()
        self.m = last_month()
        self.prev = books.month_of(self.m - timedelta(days=1))
        d = self.m.replace(day=10)
        slip = SimpleUploadedFile("s.gif", TINY_GIF, content_type="image/gif")
        Expense.objects.create(date=self.prev.replace(day=20), amount=2_800, category="deposit", paid_from="invest", created_by=self.top.user, reviewed_at=at(d))
        Order.objects.create(product_name="Premium Set", qty=10, unit_price=500, who="คลินิก", created_at=at(d), reviewed_at=at(d), slip=slip)
        Order.objects.create(product_name="บราวนี่", qty=3, unit_price=150, created_at=at(d.replace(day=12)), reviewed_at=at(d))
        Expense.objects.create(date=d, amount=1_000, category="ingredients", paid_from="invest", created_by=self.june.user, reviewed_at=at(d))
        Expense.objects.create(date=d, amount=500, category="wages", note="ค่าแรงน้องเมร์ 9 ธ.ค.", paid_from="invest", created_by=self.top.user, reviewed_at=at(d))
        Expense.objects.create(date=d, amount=3_000, category="deposit", paid_from="invest", created_by=self.top.user, reviewed_at=at(d))

    def close(self, m: date, bank: str) -> None:
        MonthClose.objects.update_or_create(month=m, defaults={"cash_counted": Decimal(0), "bank_balance": Decimal(bank), "closed_at": timezone.now(), "closed_by": self.top.user})

    def test_numbers_as_of_the_month_end(self) -> None:
        # after the month: not in this report
        Expense.objects.create(date=timezone.localdate(), amount=9_999, category="other", paid_from="invest", created_by=self.james.user)
        r = books.report(self.m)
        self.assertEqual((r.mb.income, r.mb.spend, r.mb.profit, r.deposit), (5_450, 4_500, 950, 3_000))
        self.assertEqual([(h.month, h.profit, h.without_deposit) for h in r.history], [(self.prev, -2_800, 0), (self.m, 950, 3_950)])
        self.assertEqual((r.since.income, r.since.spend, r.since.profit, r.since.without_deposit), (5_450, 7_300, -1_850, 3_950))
        self.assertEqual([c["label"] for c in r.categories], ["มัดจำ", "วัตถุดิบ", "ค่าจ้าง"])
        self.assertEqual([c["pct"] for c in r.categories], ["67", "22", "11"])
        self.assertEqual((r.opening, r.paid_out, r.payouts, r.expected), (0, 0, 0, 5_450))
        self.assertEqual(r.invested, 7_300)  # 2,800 + 1,000 + 500 + 3,000, not the 9,999 after the month
        cap = {c.member.name: (c.should, c.put) for c in r.capital}
        self.assertEqual(cap["ท๊อป"], (1_460, 6_300))
        self.assertEqual([(mv.sender.name, mv.receiver.name, mv.amount) for mv in r.moves], [("เจมส์", "ท๊อป", 2_920), ("จูน", "ท๊อป", 1_920)])
        self.assertEqual([e.amount for e in r.wages], [500])
        self.assertEqual([c.ok for c in r.checks], [False, False, True, True])  # no receipts on the expenses, one sale without a slip
        self.assertEqual(len(r.sales), 2)

    def test_many_small_sales_fold_into_one_line(self) -> None:
        for i in range(8):
            Order.objects.create(product_name="คุกกี้", qty=1, unit_price=10 + i, created_at=at(self.m.replace(day=20)))
        r = books.report(self.m)
        self.assertEqual(len(r.sales), books.INCOME_ROWS + 1)
        self.assertEqual(r.sales[-1]["title"], "รายอื่นอีก 4 รายการ")
        self.assertEqual(sum(s["amount"] for s in r.sales), r.mb.income)

    def test_bank_check_after_close(self) -> None:
        self.close(self.m, "5450")
        r = books.report(self.m)
        self.assertTrue(r.matches)
        self.assertTrue(r.checks[-1].ok)
        self.close(self.m, "5000")
        r = books.report(self.m)
        self.assertEqual((r.matches, r.gap, r.checks[-1].ok), (False, -450, False))

    def test_who_sees_what(self) -> None:
        url = reverse("team:report", args=[f"{self.m:%Y-%m}"])
        lst = reverse("team:reports")
        self.assertEqual(self.client.get(lst).status_code, 401)
        self.client.force_login(self.mer.user)
        self.assertEqual(self.client.get(lst).status_code, 403)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.client.force_login(self.june.user)
        self.assertContains(self.client.get(lst), "ยังไม่มีเดือนที่ปิดยอด")
        self.assertEqual(self.client.get(url).status_code, 404)  # not closed: partners don't see it
        self.client.force_login(self.top.user)
        r = self.client.get(url)
        self.assertContains(r, "ร่าง · ยังไม่ปิดยอด")  # the accountant sees the draft
        self.assertEqual(self.client.get(reverse("team:report", args=[f"{timezone.localdate():%Y-%m}"])).status_code, 404)  # month not over
        self.assertEqual(self.client.get(reverse("team:report", args=["nope"])).status_code, 404)
        self.assertContains(self.client.get(reverse("team:close") + f"?m={self.m:%Y-%m}"), url)
        self.close(self.prev, "0")
        self.close(self.m, "5450")
        self.client.force_login(self.june.user)
        r = self.client.get(lst)
        self.assertContains(r, books.month_label(self.m))
        self.assertContains(r, books.month_label(self.prev))
        self.assertContains(r, "-1,850.00")
        self.assertContains(r, url)
        r = self.client.get(url)
        self.assertContains(r, "ปิดแล้ว")
        self.assertContains(r, "950.00")
        self.assertContains(r, "5,450.00")
        self.assertContains(r, "team/logo-dark.png")
        self.assertContains(r, "หน้า 2 / 2")
        self.assertContains(r, "2,920.00")
        self.assertContains(r, reverse("team:report", args=[f"{self.prev:%Y-%m}"]))  # ‹ older month
        self.client.force_login(self.top.user)
        self.assertContains(self.client.get(reverse("team:close") + f"?m={self.m:%Y-%m}"), "ดูรายงานปิดยอด")

    @override_settings(LIFF_ID="123-abc")
    def test_bot_button_lands_on_the_list(self) -> None:
        self.client.force_login(self.june.user)
        self.assertRedirects(self.client.get(reverse("team:home") + "?liff.state=/reports/"), reverse("team:reports"))


class PartnerSummaryTests(TestCase):
    """สรุปหุ้นส่วน: 3 piles, the read-only page, and the bot in the partners' LINE group."""

    def setUp(self) -> None:
        self.top = member("ท๊อป", is_partner=True, is_accountant=True, share_pct=Decimal(20))
        self.june = member("จูน", is_partner=True, share_pct=Decimal(40))
        self.james = member("เจม", is_partner=True, share_pct=Decimal(40))
        self.mer = member("เมร์", can_income=True)
        self.top.line_user_id, self.june.line_user_id = "Utop", "Ujune"
        self.top.save()
        self.june.save()
        MonthlyBill.objects.all().delete()  # the migration seeds the real ones; pin them here
        MonthlyBill.objects.create(name="ค่าเช่า", amount=8000)
        MonthlyBill.objects.create(name="ค่าจ้าง", amount=15000)
        Expense.objects.create(date=timezone.localdate(), amount=22_500, category="other", paid_from="invest", created_by=self.top.user, paid_by=self.june.user)

    def test_before_opening_everything_is_zero_and_partners_top_up_by_share(self) -> None:
        p = books.piles()
        self.assertEqual((p.sold, p.invested, p.used, p.have, p.working, p.reserve, p.profit), (0, 22_500, 22_500, 0, 0, 0, 0))
        self.assertEqual((p.target, p.short), (23_000, 23_000))
        self.assertEqual([(t.name, v) for t, v in p.topup], [("จูน", 9_200), ("เจม", 9_200), ("ท๊อป", 4_600)])

    def test_after_selling_reserve_first_then_working_money_then_profit(self) -> None:
        Order.objects.create(product_name="ชิฟฟ่อน", qty=500, unit_price=120)  # 60,000
        Expense.objects.create(date=timezone.localdate(), amount=30_000, category="ingredients", paid_from="bank", created_by=self.top.user)
        p = books.piles()
        self.assertEqual((p.sold, p.used, p.have), (60_000, 52_500, 30_000))
        self.assertEqual((p.reserve, p.working, p.profit), (6_000, 23_000, 1_000))
        self.assertEqual([(t.name, v) for t, v in p.split], [("จูน", 400), ("เจม", 400), ("ท๊อป", 200)])
        self.assertEqual(p.topup, [])

    def test_page_is_for_partners_only(self) -> None:
        url = reverse("team:summary")
        self.client.force_login(self.james.user)
        r = self.client.get(url)
        self.assertContains(r, "เงินร้าน 3 กอง")
        self.assertContains(r, "9,200")
        self.assertNotContains(r, 'id="spend"')
        r = self.client.get(reverse("team:summary_page", args=["spend"]))
        self.assertContains(r, 'id="spend"')
        self.assertContains(r, "22,500")
        self.assertNotContains(r, "เงินร้าน 3 กอง")
        self.assertRedirects(self.client.get(url + "?at=spend"), reverse("team:summary_page", args=["spend"]))  # old pinned card
        self.assertEqual(self.client.get(reverse("team:summary_page", args=["nope"])).status_code, 404)
        self.client.force_login(self.mer.user)
        self.assertEqual(self.client.get(url).status_code, 403)

    @override_settings(MEDIA_ROOT=MEDIA)
    def test_sale_with_customer_slip_shows_on_the_summary(self) -> None:
        p = make_product()
        self.client.force_login(self.mer.user)
        r = self.client.post(reverse("team:income"), {"kind": "now", "product": p.pk, "qty": "2", "unit_price": "350", "channel": "line",
                                                      "payment": "transfer", "slip": SimpleUploadedFile("s.gif", TINY_GIF, content_type="image/gif")})
        self.assertEqual(r.status_code, 302)
        o = Order.objects.get()
        self.assertTrue(o.slip.name.startswith("private/orders/"))
        slip = reverse("team:order_slip", args=[o.pk])
        self.assertEqual(self.client.get(slip).status_code, 200)  # the one who wrote it
        self.client.force_login(self.james.user)
        r = self.client.get(reverse("team:summary_page", args=["income"]))
        self.assertContains(r, 'id="income"')
        self.assertContains(r, slip)
        self.assertContains(r, "+700")
        self.assertEqual(self.client.get(slip).status_code, 200)
        self.client.force_login(member("อื่น", can_income=True).user)
        self.assertEqual(self.client.get(slip).status_code, 404)

    @override_settings(MEDIA_ROOT=MEDIA, LINE_CHANNEL_SECRET="s3cret", LINE_CHANNEL_ACCESS_TOKEN="tok", LIFF_ID="123-abc")
    def test_someone_in_the_group_sees_the_summary_before_being_bound(self) -> None:
        LineGroup.objects.create(group_id="Cg", by=self.top)
        o = Order.objects.create(product_name="บราวนี่", qty=1, unit_price=100, slip=SimpleUploadedFile("s.gif", TINY_GIF, content_type="image/gif"))
        url = reverse("team:summary")
        self.assertEqual(self.client.get(url).status_code, 401)  # LINE login first
        member_api = mock.patch("menu.richmenu._call", side_effect=line_bot.richmenu.LineError("404"))
        with mock.patch("menu.line_auth.id_token_claims", return_value={"sub": "Ustranger", "name": "X"}), member_api:
            self.assertEqual(self.client.post(reverse("team:auth-line"), {"id_token": "t"}).status_code, 403)  # not in the group
        self.assertEqual(self.client.get(url).status_code, 401)
        with mock.patch("menu.line_auth.id_token_claims", return_value={"sub": "Ujames", "name": "Jame"}), mock.patch("menu.richmenu._call", return_value={}):
            self.assertTrue(self.client.post(reverse("team:auth-line"), {"id_token": "t"}).json()["ok"])
        self.assertContains(self.client.get(url), "เงินร้าน 3 กอง")
        self.assertEqual(self.client.get(reverse("team:order_slip", args=[o.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse("team:home")).status_code, 401)  # summary pages only
        self.assertTrue(LinePerson.objects.filter(line_user_id="Ujames", name="Jame").exists())  # still shows up to bind

    def post(self, *events: dict, secret: str = "s3cret") -> object:
        body = json.dumps({"events": list(events)}).encode()
        sig = base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest()).decode()
        return self.client.post("/line/webhook/", body, content_type="application/json", headers={"X-Line-Signature": sig})

    @staticmethod
    def said(text: str, user: str = "Ujune", group: str | None = "Cgroup") -> dict:
        src = {"type": "group", "groupId": group, "userId": user} if group else {"type": "user", "userId": user}
        return {"type": "message", "replyToken": "rt", "source": src, "message": {"type": "text", "text": text}}

    @override_settings(LINE_CHANNEL_SECRET="s3cret", LINE_CHANNEL_ACCESS_TOKEN="tok", LIFF_ID="123-abc")
    def test_bot_answers_only_in_a_group_the_accountant_registered(self) -> None:
        with mock.patch.object(line_bot, "reply") as rep, mock.patch("menu.richmenu._call", return_value={}):
            self.assertEqual(self.post(self.said("bot"), secret="wrong").status_code, 403)
            self.assertEqual(self.post(self.said("bot")).status_code, 200)
            rep.assert_not_called()  # group not registered yet
            self.post(self.said("ลงทะเบียนกลุ่ม", user="Ujune"))
            self.assertFalse(LineGroup.objects.exists())  # only the accountant can
            self.post(self.said("ลงทะเบียนกลุ่ม", user="Utop"))
            self.assertTrue(LineGroup.objects.filter(group_id="Cgroup", by=self.top).exists())
            rep.reset_mock()
            self.post(self.said(" BOT "))
            msg = rep.call_args.args[1]
            self.assertEqual(msg["type"], "text")  # no card
            self.assertEqual(line_bot.quick_reply()["items"][0]["action"]["uri"], "https://liff.line.me/123-abc/summary/")
            qr = line_bot.quick_reply()["items"]
            self.assertEqual([i["action"]["label"] for i in qr], ["ยอดร้าน", "รายรับ", "รายจ่าย", "ปิดยอด"])
            self.assertEqual(qr[3]["action"]["uri"], "https://liff.line.me/123-abc/reports/")
            self.assertEqual(qr[1]["action"]["uri"], "https://liff.line.me/123-abc/summary/income/")
            self.assertTrue(all(i["imageUrl"].startswith("https://") and i["imageUrl"].endswith(".png") for i in qr))
            rep.reset_mock()
            self.post(self.said("Bot  Card"))
            card = rep.call_args.args[1]
            self.assertEqual(card["type"], "flex")
            body = card["contents"]["body"]["contents"]
            uris = [b["action"]["uri"] for b in body if b.get("action")]
            self.assertEqual(uris, ["https://liff.line.me/123-abc/summary/", "https://liff.line.me/123-abc/summary/income/",
                                    "https://liff.line.me/123-abc/summary/spend/", "https://liff.line.me/123-abc/reports/"])
            logo = card["contents"]["header"]["contents"][-1]
            self.assertEqual((logo["type"], logo["url"].endswith("linebot/logo.png")), ("image", True))
            rep.reset_mock()
            self.post(self.said("bot", group=None), self.said("ยอด"), self.said("bot ช่วยด้วย"))  # 1:1 chat and other words: quiet
            rep.assert_not_called()
            self.post({"type": "leave", "source": {"type": "group", "groupId": "Cgroup"}})
            self.assertFalse(LineGroup.objects.exists())

    @override_settings(LINE_CHANNEL_SECRET="", LINE_CHANNEL_ACCESS_TOKEN="")
    def test_bot_is_off_without_secrets(self) -> None:
        self.assertEqual(self.post(self.said("bot")).status_code, 503)


@override_settings(LINE_CHANNEL_SECRET="s3cret", LINE_CHANNEL_ACCESS_TOKEN="tok", LIFF_ID="123-abc")
class GroupPeopleTests(TestCase):
    """bot remembers who wrote in the registered group; the accountant binds them without an invite link."""

    def setUp(self) -> None:
        self.top = member("ท๊อป", is_partner=True, is_accountant=True, share_pct=Decimal(20), line_user_id="Utop")
        self.james = member("เจมส์", is_partner=True, share_pct=Decimal(40))
        self.james.user.is_active = False  # pressed เอาออก by mistake
        self.james.user.save()
        LineGroup.objects.create(group_id="Cg", by=self.top)
        self.calls: list[tuple[str, str]] = []

        def fake(method: str, url: str, body: bytes | None = None, ctype: str = "") -> dict:
            self.calls.append((method, url))
            return {"displayName": "Jame", "pictureUrl": "https://profile.line-scdn.net/x"} if "/member/" in url else {}
        p = mock.patch("menu.richmenu._call", side_effect=fake)
        p.start()
        self.addCleanup(p.stop)

    def say(self, user: str, group: str = "Cg", kind: str = "sticker") -> None:
        body = json.dumps({"events": [{"type": "message", "replyToken": "rt", "source": {"type": "group", "groupId": group, "userId": user}, "message": {"type": kind}}]}).encode()
        sig = base64.b64encode(hmac.new(b"s3cret", body, hashlib.sha256).digest()).decode()
        self.client.post("/line/webhook/", body, content_type="application/json", headers={"X-Line-Signature": sig})

    def test_remembered_once_a_day_and_only_in_registered_groups(self) -> None:
        self.say("Ujame")
        self.say("Ujame")
        self.say("Ustranger", group="Cother")
        self.assertEqual(list(LinePerson.objects.values_list("line_user_id", "name")), [("Ujame", "Jame")])
        self.assertEqual(sum("/member/" in u for _, u in self.calls), 1)

    def test_bind_to_the_old_member_keeps_everything_and_needs_the_accountant(self) -> None:
        self.say("Ujame")
        lp = LinePerson.objects.get()
        url = reverse("team:members")
        page = self.client.get(url)  # not logged in
        self.client.force_login(self.james.user)
        self.james.user.is_active = True
        self.james.user.save()
        self.assertEqual(self.client.post(url, {"act": "bind", "lp": lp.pk, "pk": self.james.pk}).status_code, 403)
        self.james.user.is_active = False
        self.james.user.save()
        self.client.force_login(self.top.user)
        self.assertContains(self.client.get(url), "คนในกลุ่ม LINE")
        self.client.post(url, {"act": "bind", "lp": lp.pk, "pk": ""})
        self.client.post(url, {"act": "bind", "lp": lp.pk, "pk": self.james.pk})
        self.james.refresh_from_db()
        self.james.user.refresh_from_db()
        self.assertEqual((self.james.line_user_id, self.james.user.is_active, self.james.share_pct), ("Ujame", True, 40))
        self.assertContains(self.client.get(url), "ผูกกับ เจมส์ แล้ว")
        self.client.post(url, {"act": "bind_new", "lp": lp.pk})  # already bound: nothing new
        self.assertEqual(TeamMember.objects.count(), 2)
        self.assertIsNotNone(page)

    def test_bind_new_makes_a_member_with_no_rights(self) -> None:
        self.say("Unew")
        self.client.force_login(self.top.user)
        self.client.post(reverse("team:members"), {"act": "bind_new", "lp": LinePerson.objects.get().pk})
        m = TeamMember.objects.get(line_user_id="Unew")
        self.assertEqual((m.name, m.any_perm, m.user.is_active), ("Jame", False, True))
