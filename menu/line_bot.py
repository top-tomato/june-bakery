"""Bot ของ OA ร้านในกลุ่ม LINE หุ้นส่วน (webhook ของ Messaging API)

- นักบัญชีพิมพ์ "ลงทะเบียนกลุ่ม" ในกลุ่ม = bot จำกลุ่มนี้
- ใครในกลุ่มที่ลงทะเบียนแล้วพิมพ์ "bot" (ตัวเล็กตัวใหญ่ก็ได้) = bot ตอบข้อความบรรทัดเดียว + ปุ่มลัดเหนือแป้นพิมพ์ เปิดหน้า สรุปหุ้นส่วน (LIFF /team/summary/)
- พิมพ์ "bot card" = bot ตอบเป็น card สีร้าน 3 แถว (ยอดร้าน รายรับ รายจ่าย) ไว้กดค้างแล้วปักหมุด (ประกาศ) บนสุดของกลุ่ม
- bot ออกจากกลุ่ม = ลืมกลุ่มนั้น
- ใครพิมพ์ในกลุ่มที่ลงทะเบียน = จำชื่อและรูป LINE ไว้ (LinePerson) นักบัญชีเลือกผูกเข้าทีมที่หน้าทีมงานได้ ไม่ต้องส่งลิงก์
- แชต 1:1 กับลูกค้าไม่ยุ่ง ปล่อยให้ตอบในแชต OA ตามเดิม

ต้องตั้ง LINE_CHANNEL_SECRET (เช็กลายเซ็น) และ LINE_CHANNEL_ACCESS_TOKEN (ตอบกลับ) ไม่ตั้ง = ปิด
ตอบด้วย reply token ไม่กินโควตาข้อความของ OA
"""

import base64
import hashlib
import hmac
import json
import logging
from datetime import timedelta

from django.conf import settings
from django.http import HttpRequest, HttpResponse
from django.templatetags.static import static
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from menu import richmenu
from menu.models import LineGroup, LinePerson, TeamMember

log = logging.getLogger(__name__)
REPLY_URL = "https://api.line.me/v2/bot/message/reply"
ASK = "bot"
ASK_CARD = "bot card"
REGISTER = "ลงทะเบียนกลุ่ม"


def enabled() -> bool:
    return bool(settings.LINE_CHANNEL_SECRET and settings.LINE_CHANNEL_ACCESS_TOKEN)


def signed(body: bytes, sig: str) -> bool:
    mac = hmac.new(settings.LINE_CHANNEL_SECRET.encode(), body, hashlib.sha256).digest()
    return bool(sig) and hmac.compare_digest(base64.b64encode(mac).decode(), sig)


def summary_url(at: str = "") -> str:
    return f"https://liff.line.me/{settings.LIFF_ID}/summary/" + (f"{at}/" if at else "")


# the row of small buttons above the keyboard, on every message the bot sends: each opens its own page
SHORTCUTS = [("ยอดร้าน", "pie", ""), ("รายรับ", "in", "income"), ("รายจ่าย", "rcpt", "spend")]


def _abs(path: str) -> str:
    return f"https://{settings.CANONICAL_HOST or 'junedessert.com'}{path}"


def quick_reply() -> dict:
    return {"items": [{"type": "action", "imageUrl": _abs(static(f"linebot/{icon}.png")),
                       "action": {"type": "uri", "label": label, "uri": summary_url(at)}} for label, icon, at in SHORTCUTS]}


def summary_prompt() -> dict:
    """No card: one line of text, the shortcuts (quick reply) do the opening."""
    return text("กดปุ่มข้างล่างเพื่อดูยอดร้าน รายรับ และรายจ่าย")


GREEN, CREAM, PAPER, INK, MUTED, LINE = "#3E5D58", "#FFF6E6", "#FFFBF3", "#2F4A45", "#6b7f7a", "#e6dccb"
CARD_ROWS = SHORTCUTS


def _row(label: str, icon: str, at: str) -> dict:
    return {"type": "box", "layout": "horizontal", "spacing": "md", "paddingTop": "10px", "paddingBottom": "10px",
            "alignItems": "center", "action": {"type": "uri", "label": label[:20], "uri": summary_url(at)},
            "contents": [
                {"type": "image", "url": _abs(static(f"linebot/{icon}.png")), "size": "30px", "flex": 0},
                {"type": "text", "text": label, "size": "sm", "color": INK, "flex": 1, "wrap": True},
                {"type": "text", "text": "›", "size": "lg", "color": MUTED, "flex": 0, "align": "end"}]}


def summary_card() -> dict:
    """For pinning: the shop's green/cream card, each row opens the summary page at its section (mock/bot-card-design.html A)."""
    rows: list[dict] = []
    for i, r in enumerate(CARD_ROWS):
        if i:
            rows.append({"type": "separator", "color": LINE})
        rows.append(_row(*r))
    rows.append({"type": "text", "text": "ดูอย่างเดียว · อัปเดตทุกครั้งที่เปิด", "size": "xxs", "color": MUTED,
                 "align": "center", "margin": "md"})
    logo = {"type": "box", "layout": "vertical", "width": "40px", "height": "40px", "cornerRadius": "20px",
            "backgroundColor": CREAM, "justifyContent": "center", "flex": 0,
            "contents": [{"type": "text", "text": "June", "size": "xs", "weight": "bold", "color": GREEN, "align": "center"}]}
    head = {"type": "box", "layout": "horizontal", "backgroundColor": GREEN, "paddingAll": "16px", "alignItems": "center",
            "contents": [{"type": "box", "layout": "vertical", "flex": 1, "contents": [
                {"type": "text", "text": "JUNE BAKERY · หุ้นส่วน", "size": "xxs", "color": CREAM},
                {"type": "text", "text": "สรุปร้าน", "size": "xl", "weight": "bold", "color": CREAM}]}, logo]}
    return {"type": "flex", "altText": "สรุปร้าน: ยอดร้าน รายรับ รายจ่าย",
            "contents": {"type": "bubble", "size": "kilo", "header": head,
                         "body": {"type": "box", "layout": "vertical", "backgroundColor": PAPER, "paddingAll": "14px",
                                  "paddingTop": "6px", "contents": rows}}}


def text(t: str) -> dict:
    return {"type": "text", "text": t}


def reply(token: str, *messages: dict) -> None:
    msgs = [dict(m) for m in messages]
    msgs[-1]["quickReply"] = quick_reply()
    body = json.dumps({"replyToken": token, "messages": msgs}).encode()
    try:
        richmenu._call("POST", REPLY_URL, body)
    except richmenu.LineError as e:  # a missed reply must not make LINE retry the whole webhook
        log.warning("line reply failed: %s", e)


def remember(gid: str, uid: str) -> None:
    """Note who wrote in the group; ask LINE for their name and picture at most once a day."""
    if not uid.startswith("U"):
        return
    now = timezone.now()
    p, _ = LinePerson.objects.get_or_create(line_user_id=uid)
    p.seen_at = now
    if not p.fetched_at or now - p.fetched_at > timedelta(days=1):
        try:
            prof = richmenu._call("GET", f"https://api.line.me/v2/bot/group/{gid}/member/{uid}")
            p.name, p.picture = str(prof.get("displayName", ""))[:100], str(prof.get("pictureUrl", ""))[:500]
        except richmenu.LineError as e:
            log.warning("line profile: %s", e)
        p.fetched_at = now
    p.save()


def in_group(uid: str) -> bool:
    """Is this LINE user in one of the registered partner groups right now? (asks LINE; a 404 = not a member)"""
    if not enabled() or not uid.startswith("U"):
        return False
    for gid in LineGroup.objects.values_list("group_id", flat=True):
        try:
            richmenu._call("GET", f"https://api.line.me/v2/bot/group/{gid}/member/{uid}")
            return True
        except richmenu.LineError:
            continue
    return False


def handle(ev: dict) -> None:
    src = ev.get("source") or {}
    gid = src.get("groupId")
    if not gid:
        return  # 1:1 chats and multi-person rooms: leave them to the OA chat
    if ev.get("type") == "leave":
        LineGroup.objects.filter(group_id=gid).delete()
        return
    if ev.get("type") != "message":
        return
    msg = ev["message"] if isinstance(ev.get("message"), dict) else {}
    said = (msg.get("text") or "").strip() if msg.get("type") == "text" else ""
    uid = src.get("userId") or ""
    if said == REGISTER:
        tm = TeamMember.objects.filter(line_user_id=uid or "-", is_accountant=True, user__is_active=True).first()
        if not tm:
            return  # only the accountant can; stay quiet for everyone else
        LineGroup.objects.get_or_create(group_id=gid, defaults={"by": tm})
        if ev.get("replyToken"):
            reply(ev["replyToken"], text(f'ลงทะเบียนกลุ่มแล้ว พิมพ์ "{ASK}" เมื่ออยากดูยอดร้าน'))
    if not LineGroup.objects.filter(group_id=gid).exists():
        return
    remember(gid, uid)  # any message, sticker or photo counts
    asked = " ".join(said.lower().split())
    if asked == ASK and ev.get("replyToken"):
        reply(ev["replyToken"], summary_prompt())
    elif asked == ASK_CARD and ev.get("replyToken"):
        reply(ev["replyToken"], summary_card())


@csrf_exempt
@require_POST
def webhook(request: HttpRequest) -> HttpResponse:
    if not enabled():
        return HttpResponse(status=503)
    if not signed(request.body, request.headers.get("X-Line-Signature", "")):
        return HttpResponse(status=403)
    try:
        events = json.loads(request.body).get("events") or []
    except (ValueError, AttributeError):
        return HttpResponse(status=400)
    for ev in events:
        if isinstance(ev, dict):
            handle(ev)
    return HttpResponse("ok")
