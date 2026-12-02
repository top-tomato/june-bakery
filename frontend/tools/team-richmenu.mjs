// Draws the team rich menu images (2500×843 JPEG) from menu/assets/richmenu/spec.json into the same folder.
// Run after changing the buttons in menu/richmenu.py:
//   uv run python manage.py richmenu_spec && cd frontend && npm run richmenu:team
// then bump VERSION in menu/richmenu.py so LINE gets the new pictures.
import { chromium } from '@playwright/test'
import { fileURLToPath } from 'node:url'
import { readFileSync } from 'node:fs'
import path from 'node:path'
import process from 'node:process'

const dir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../../menu/assets/richmenu')
const spec = JSON.parse(readFileSync(path.join(dir, 'spec.json'), 'utf8'))

const ICONS = {
  in: '<path d="M12 19V5M6 11l6-6 6 6"/>',
  out: '<path d="M12 5v14M6 13l6 6 6-6"/>',
  check: '<path d="M5 12l5 5 9-10"/>',
  coin: '<circle cx="12" cy="12" r="8"/><path d="M12 8v8M9.5 10h4a1.5 1.5 0 0 1 0 3h-3a1.5 1.5 0 0 0 0 3h4"/>',
  list: '<path d="M8 6h12M8 12h12M8 18h12M4 6h.01M4 12h.01M4 18h.01"/>',
  home: '<path d="M4 11l8-7 8 7v9H4z"/>',
}
const BG = { in: '#3d7a58', out: '#a5503c', plain: '#3E5D58' }

const html = (m) => `<!doctype html><html><head><meta charset="utf-8">
<link href="https://fonts.googleapis.com/css2?family=Anuphan:wght@400;600&family=Mitr:wght@500;600&display=swap" rel="stylesheet">
<style>
*{margin:0;box-sizing:border-box}
body{width:${spec.width}px;height:${spec.height}px;background:#243b37;display:flex;gap:10px;padding:0}
.b{flex:1;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:26px;color:#FFF6E6;text-align:center}
svg{width:150px;height:150px;fill:none;stroke:currentColor;stroke-width:2;stroke-linecap:round;stroke-linejoin:round}
.l{font:600 ${m.buttons.length > 3 ? 118 : 132}px/1.05 Mitr,sans-serif}
.s{font:400 62px/1 Anuphan,sans-serif;opacity:.82}
.tag{position:absolute;right:28px;top:22px;font:500 40px Mitr,sans-serif;color:#FFF6E6;opacity:.55}
</style></head><body>
${m.buttons.map((b) => `<div class="b" style="background:${BG[b.kind]}"><svg viewBox="0 0 24 24">${ICONS[b.icon]}</svg><div class="l">${b.label}</div><div class="s">${b.sub}</div></div>`).join('')}
<span class="tag">June ทีมงาน</span>
</body></html>`

const launch = process.env.CHROME_PATH ? { executablePath: process.env.CHROME_PATH } : { channel: 'chrome' }
const browser = await chromium.launch(launch)
const page = await browser.newPage({ viewport: { width: spec.width, height: spec.height } })
for (const m of spec.menus) {
  await page.setContent(html(m), { waitUntil: 'networkidle' })
  await page.evaluate(() => document.fonts.ready)
  await page.screenshot({ path: path.join(dir, `${m.key}.jpg`), type: 'jpeg', quality: 86 })
}
await browser.close()
console.log(`wrote ${spec.menus.length} images in`, dir)
