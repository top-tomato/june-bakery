"""Bot ของ OA ร้านในกลุ่ม LINE หุ้นส่วน (webhook ของ Messaging API)

- นักบัญชีพิมพ์ "ลงทะเบียนกลุ่ม" ในกลุ่ม = bot จำกลุ่มนี้
- ใครในกลุ่มที่ลงทะเบียนแล้วพิมพ์ "bot" (ตัวเล็กตัวใหญ่ก็ได้) = bot ตอบข้อความบรรทัดเดียว + ปุ่มลัดเหนือแป้นพิมพ์ เปิดหน้า สรุปหุ้นส่วน (LIFF /team/summary/)
- พิมพ์ "bot card" = bot ตอบเป็น card ปุ่ม "เปิดดูยอดร้าน" ไว้กดค้างแล้วปักหมุด (ประกาศ) บนสุดของกลุ่ม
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
    return f"https://liff.line.me/{settings.LIFF_ID}/summary/" + (f"?at={at}" if at else "")


# the row of small buttons above the keyboard, on every message the bot sends: each opens the page at its section
SHORTCUTS = [("ยอดร้าน", "pie", ""), ("รายจ่าย", "rcpt", "spend"), ("โอนให้กัน", "swap", "moves")]


def _abs(path: str) -> str:
    return f"https://{settings.CANONICAL_HOST or 'junedessert.com'}{path}"


def quick_reply() -> dict:
    return {"items": [{"type": "action", "imageUrl": _abs(static(f"linebot/{icon}.png")),
                       "action": {"type": "uri", "label": label, "uri": summary_url(at)}} for label, icon, at in SHORTCUTS]}


def summary_prompt() -> dict:
    """No card: one line of text, the shortcuts (quick reply) do the opening."""
    return text("กดปุ่มข้างล่างเพื่อดูยอดร้าน รายจ่าย และสลิป")


def summary_card() -> dict:
    """For pinning: a card with one button that opens the summary page."""
    return {
        "type": "template",
        "altText": "ดูยอดร้าน รายจ่าย และสลิปทั้งหมด",
        "template": {"type": "buttons", "text": "ดูยอดร้าน รายจ่าย และสลิปทั้งหมด",
                     "actions": [{"type": "uri", "label": "เปิดดูยอดร้าน", "uri": summary_url()}]},
    }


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
