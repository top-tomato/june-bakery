"""Bot ของ OA ร้านในกลุ่ม LINE หุ้นส่วน (webhook ของ Messaging API)

- นักบัญชีพิมพ์ "ลงทะเบียนกลุ่ม" ในกลุ่ม = bot จำกลุ่มนี้
- ใครในกลุ่มที่ลงทะเบียนแล้วพิมพ์ "bot" (ตัวเล็กตัวใหญ่ก็ได้) = bot ตอบปุ่มเดียว เปิดหน้า สรุปหุ้นส่วน (LIFF /team/summary/)
- bot ออกจากกลุ่ม = ลืมกลุ่มนั้น
- แชต 1:1 กับลูกค้าไม่ยุ่ง ปล่อยให้ตอบในแชต OA ตามเดิม

ต้องตั้ง LINE_CHANNEL_SECRET (เช็กลายเซ็น) และ LINE_CHANNEL_ACCESS_TOKEN (ตอบกลับ) ไม่ตั้ง = ปิด
ตอบด้วย reply token ไม่กินโควตาข้อความของ OA
"""

import base64
import hashlib
import hmac
import json
import logging

from django.conf import settings
from django.templatetags.static import static
from django.http import HttpRequest, HttpResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from menu import richmenu
from menu.models import LineGroup, TeamMember

log = logging.getLogger(__name__)
REPLY_URL = "https://api.line.me/v2/bot/message/reply"
ASK = "bot"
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


def summary_button() -> dict:
    return {
        "type": "template",
        "altText": "เปิดดูยอดร้าน",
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


def handle(ev: dict) -> None:
    src = ev.get("source") or {}
    gid = src.get("groupId")
    if not gid:
        return  # 1:1 chats and multi-person rooms: leave them to the OA chat
    if ev.get("type") == "leave":
        LineGroup.objects.filter(group_id=gid).delete()
        return
    msg = ev.get("message") or {}
    if ev.get("type") != "message" or msg.get("type") != "text" or not ev.get("replyToken"):
        return
    said = (msg.get("text") or "").strip()
    if said == REGISTER:
        tm = TeamMember.objects.filter(line_user_id=src.get("userId") or "-", is_accountant=True, user__is_active=True).first()
        if not tm:
            return  # only the accountant can; stay quiet for everyone else
        LineGroup.objects.get_or_create(group_id=gid, defaults={"by": tm})
        reply(ev["replyToken"], text(f'ลงทะเบียนกลุ่มแล้ว พิมพ์ "{ASK}" เมื่ออยากดูยอดร้าน'))
    elif said.lower() == ASK and LineGroup.objects.filter(group_id=gid).exists():
        reply(ev["replyToken"], summary_button())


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
