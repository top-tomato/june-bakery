"""rich menu แยกตามคนในทีม (LINE Messaging API)

ปุ่มมาจากสิทธิ์ของคนนั้น (buttons_for) ชุดสิทธิ์มี 15 แบบ รูปวาดไว้ล่วงหน้าที่ menu/assets/richmenu/<key>.jpg
(เซิร์ฟเวอร์ไม่มีฟอนต์ไทย · วาดใหม่: `uv run python manage.py richmenu_spec` แล้ว `cd frontend && npm run richmenu:team`)
rich menu แต่ละแบบสร้างใน LINE ครั้งเดียวแล้วจำ id ไว้ (TeamRichMenu) · ผูกให้คนนั้นด้วย link per user
ซึ่ง LINE ให้ชนะเมนูที่ตั้งใน OA Manager · เอาสิทธิ์ออกหมด = unlink กลับไปเห็นเมนูร้านปกติ
ไม่มี LINE_CHANNEL_ACCESS_TOKEN = ไม่ทำอะไร

ปิดอยู่ (PER_PERSON = False, 3 ธ.ค. 2569): ทุกคนใช้เมนูหลักของร้านที่ตั้งใน OA Manager · sync_member จึงแค่ถอดเมนูเฉพาะคนที่ค้างอยู่
เปิดกลับ = ตั้ง PER_PERSON = True แล้วกดปุ่มในหน้าทีมงาน
"""

import json
import logging
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from itertools import combinations
from pathlib import Path

from django.conf import settings

log = logging.getLogger(__name__)

ASSETS = Path(__file__).parent / "assets" / "richmenu"
PER_PERSON = False  # the owner chose one shop menu for everyone
VERSION = "1"  # bump when buttons or images change: every menu is created again in LINE
WIDTH, HEIGHT = 2500, 843
ORDER = ["can_income", "can_expense", "is_partner", "is_accountant"]
SHORT = {"can_income": "in", "can_expense": "out", "is_partner": "partner", "is_accountant": "acct"}
API = "https://api.line.me/v2/bot"
DATA_API = "https://api-data.line.me/v2/bot"


@dataclass
class Button:
    label: str
    sub: str
    icon: str
    kind: str  # in / out / plain (colour)
    path: str  # under /team/


def buttons_for(perms: set[str]) -> list[Button]:
    """Up to 4 buttons: the actions a person does most first, then a way home."""
    b: list[Button] = []
    if "can_income" in perms:
        b.append(Button("+ รายรับ", "จดออเดอร์", "in", "in", "income/"))
    if "can_expense" in perms:
        b.append(Button("+ รายจ่าย", "ถ่ายใบเสร็จ", "out", "out", "expense/"))
    if "is_accountant" in perms:
        b.append(Button("บัญชี", "ตรวจ · ปิดยอด", "check", "plain", "review/"))
    if "is_partner" in perms:
        b.append(Button("ร้านเดือนนี้", "เงินของฉัน", "coin", "plain", "shop/"))
    if "can_income" in perms and len(b) < 4:
        b.append(Button("ต้องเตรียม", "ออเดอร์วันนี้", "list", "plain", "prep/"))
    if len(b) < 4:
        b.append(Button("หน้าหลัก", "หลังร้าน", "home", "plain", ""))
    return b[:4]


def key_for(perms: set[str]) -> str:
    return "-".join(SHORT[p] for p in ORDER if p in perms)


def perms_of(tm) -> set[str]:  # noqa: ANN001
    return {p for p in ORDER if getattr(tm, p)}


def all_specs() -> list[dict]:
    out = []
    for n in range(1, len(ORDER) + 1):
        for combo in combinations(ORDER, n):
            perms = set(combo)
            out.append({"key": key_for(perms), "buttons": [asdict(x) for x in buttons_for(perms)]})
    return out


def image_path(key: str) -> Path:
    return ASSETS / f"{key}.jpg"


# ---------------------------------------------------------------- LINE API


class LineError(Exception):
    pass


def enabled() -> bool:
    return bool(getattr(settings, "LINE_CHANNEL_ACCESS_TOKEN", "") and settings.LIFF_ID)


def _call(method: str, url: str, body: bytes | None = None, ctype: str = "application/json") -> dict:
    req = urllib.request.Request(url, data=body, method=method, headers={"Authorization": f"Bearer {settings.LINE_CHANNEL_ACCESS_TOKEN}"})
    if body is not None:
        req.add_header("Content-Type", ctype)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:  # noqa: S310 fixed https LINE URLs
            raw = r.read()
    except urllib.error.HTTPError as e:
        raise LineError(f"{method} {url.split('/v2/bot')[-1]} -> {e.code} {e.read()[:200]!r}") from e
    except (urllib.error.URLError, TimeoutError) as e:
        raise LineError(str(e)) from e
    return json.loads(raw) if raw else {}


def menu_body(key: str, buttons: list[Button]) -> dict:
    w = WIDTH // len(buttons)
    areas = []
    for i, b in enumerate(buttons):
        x = i * w
        areas.append({
            "bounds": {"x": x, "y": 0, "width": (WIDTH - x) if i == len(buttons) - 1 else w, "height": HEIGHT},
            "action": {"type": "uri", "label": b.label[:20], "uri": f"https://liff.line.me/{settings.LIFF_ID}/{b.path}"},
        })
    return {"size": {"width": WIDTH, "height": HEIGHT}, "selected": True, "name": f"team-{key}-v{VERSION}"[:300],
            "chatBarText": "เมนูทีมงาน", "areas": areas}


def ensure_menu(perms: set[str]) -> str:
    """LINE rich menu id for this set of permissions (created and cached the first time)."""
    from menu.models import TeamRichMenu

    key = key_for(perms)
    row = TeamRichMenu.objects.filter(key=key, version=VERSION).first()
    if row:
        return row.rich_menu_id
    img = image_path(key)
    if not img.is_file():
        raise LineError(f"missing image {img.name}")
    rid = _call("POST", f"{API}/richmenu", json.dumps(menu_body(key, buttons_for(perms))).encode())["richMenuId"]
    _call("POST", f"{DATA_API}/richmenu/{rid}/content", img.read_bytes(), "image/jpeg")
    TeamRichMenu.objects.update_or_create(key=key, defaults={"rich_menu_id": rid, "version": VERSION})
    return rid


def sync_member(tm) -> bool:  # noqa: ANN001
    """Give this person the menu for their permissions, or the shop's normal menu if they have none. Never raises."""
    if not enabled() or not tm.line_user_id:
        return False
    try:
        perms = perms_of(tm)
        if PER_PERSON and perms and tm.user.is_active:
            _call("POST", f"{API}/user/{tm.line_user_id}/richmenu/{ensure_menu(perms)}")
        else:
            _call("DELETE", f"{API}/user/{tm.line_user_id}/richmenu")
        return True
    except (LineError, KeyError) as e:
        log.warning("rich menu for %s: %s", tm.pk, e)
        return False


def unlink(line_user_id: str) -> None:
    if enabled() and line_user_id:
        try:
            _call("DELETE", f"{API}/user/{line_user_id}/richmenu")
        except LineError as e:
            log.warning("unlink rich menu: %s", e)
