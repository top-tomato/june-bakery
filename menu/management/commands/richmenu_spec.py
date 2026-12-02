"""เขียน menu/assets/richmenu/spec.json (ปุ่มของ rich menu ทีมงานทุกชุดสิทธิ์) ให้ frontend/tools/team-richmenu.mjs วาดรูป"""

import json

from django.core.management.base import BaseCommand

from menu import richmenu


class Command(BaseCommand):
    help = "Write the team rich menu button spec for the image renderer"

    def handle(self, *args: object, **opts: object) -> None:
        path = richmenu.ASSETS / "spec.json"
        path.write_text(json.dumps({"width": richmenu.WIDTH, "height": richmenu.HEIGHT, "menus": richmenu.all_specs()}, ensure_ascii=False, indent=1))
        self.stdout.write(f"wrote {path} ({len(richmenu.all_specs())} menus)")
