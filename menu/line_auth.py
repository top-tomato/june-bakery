"""ล็อกอินหน้าทีมงานด้วย LINE (LIFF)

หน้าเว็บใน LINE ขอ ID token จาก LIFF แล้วส่งมาที่เซิร์ฟเวอร์ เซิร์ฟเวอร์ถาม LINE ว่า token จริงไหมและออกให้ช่อง LINE Login ของร้าน
(LINE_LOGIN_CHANNEL_ID) ถ้าจริงจะได้ LINE user id (sub) มาเทียบกับ TeamMember.line_user_id ไม่ต้องใช้ channel secret
ยังไม่ตั้ง LIFF_ID / LINE_LOGIN_CHANNEL_ID = ปิดทางนี้ ใช้ล็อกอินด้วยรหัสผ่านของหลังร้านแทน
"""

import json
import urllib.error
import urllib.parse
import urllib.request

from django.conf import settings

VERIFY_URL = "https://api.line.me/oauth2/v2.1/verify"


def enabled() -> bool:
    return bool(settings.LIFF_ID and settings.LINE_LOGIN_CHANNEL_ID)


def verify_id_token(id_token: str) -> str | None:
    """LINE user id for a genuine ID token issued to our LINE Login channel, else None."""
    return (id_token_claims(id_token) or {}).get("sub")


def id_token_claims(id_token: str) -> dict | None:
    """The verified ID token (sub, name, picture), else None."""
    if not enabled() or not id_token:
        return None
    body = urllib.parse.urlencode({"id_token": id_token, "client_id": settings.LINE_LOGIN_CHANNEL_ID}).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(VERIFY_URL, data=body), timeout=8) as r:  # noqa: S310 fixed https URL
            data = json.load(r)
    except (urllib.error.URLError, TimeoutError, ValueError):
        return None
    sub = data.get("sub") if isinstance(data, dict) else None
    return data if isinstance(sub, str) and sub.startswith("U") else None
