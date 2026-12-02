"""ตั้ง rich menu ให้คนในทีมทุกคนใหม่ตามสิทธิ์ (ใช้หลังเปลี่ยนรูปหรือ VERSION ใน menu/richmenu.py)"""

from django.core.management.base import BaseCommand

from menu import richmenu
from menu.models import TeamMember


class Command(BaseCommand):
    help = "Link every team member's LINE to the rich menu for their permissions"

    def handle(self, *args: object, **opts: object) -> None:
        if not richmenu.enabled():
            self.stdout.write("LINE_CHANNEL_ACCESS_TOKEN / LIFF_ID not set: nothing to do")
            return
        done = sum(richmenu.sync_member(tm) for tm in TeamMember.objects.exclude(line_user_id=None).select_related("user"))
        self.stdout.write(f"synced {done} member(s)")
