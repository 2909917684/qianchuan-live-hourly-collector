'''整点三张图：千川大屏 / 素材表现（近一小时）/ 罗盘。

为什么不用老程序那套坐标点击：老程序靠窗口截图 + OCR 找"素材表现""近一小时"
的位置，窗口一变就得重标。这里页面是 Playwright 控的，直接按文字点，元素
在不在、点没点上一目了然，点不到就明确报错，不会悄悄截一张错图。

用法：
  python material.py --room-key room_official_sample --probe     # 只打印页面上的控件
  python material.py --room-key room_official_sample             # 截图存 out/hourly_<时间>/
'''

import argparse
import json
import re
import sys
import time
import urllib.parse
from datetime import date, datetime
from io import BytesIO
from pathlib import Path
from PIL import Image
ROOT = Path(__file__).resolve().parent
WS = ROOT.parent
sys.path.insert(0, str(WS))
sys.path.insert(0, str(ROOT))
import ec_config
import link_reader
from browser import close, launch
from switch_test import _find_row, _set_page_size
from run_once import (FANGZHOU_URL, _click_refresh, _dom_values, _wait_ready)
OUT = ec_config.DATA / 'out'
WANT = ('素材表现', '整体趋势', '数据周期', '近一小时', '全屏', '整场直播')

def _texts(page):
    '''页面上所有能看到的短文字，用来判断控件叫什么、点不点得到。'''

    try:
        return page.evaluate("() => {\n                const out = [];\n                document.querySelectorAll('*').forEach(el => {\n                    if (el.children.length) return;\n                    const t = (el.innerText || '').trim();\n                    if (t && t.length <= 12) {\n                        const r = el.getBoundingClientRect();\n                        if (r.width > 0 && r.height > 0) {\n                            out.push([t, Math.round(r.x + r.width / 2),\n                                      Math.round(r.y + r.height / 2)]);\n                        }\n                    }\n                });\n                return out;\n            }")
    except Exception:
        return []

def _click_text(page, text, exact=False):
    '''按可见文字点。返回 True/False，不做"猜一个位置点一下"这种赌。'''

    try:
        loc = page.get_by_text(text, exact=exact)
        n = loc.count()
        for i in range(min(n, 4)):
            item = loc.nth(i)
            try:
                try:
                    if item.is_visible():
                        item.click(timeout=4000)
                        return True
                except Exception:
                    continue
            except Exception:
                return False
    except Exception:
        pass
    return False

def _open_board(ctx, acc, room, board_url=''):
    '''方舟点账户 -> 千川 -> 大屏。跟 run_once 走同一条链路。'''

    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    page.goto(FANGZHOU_URL, wait_until='domcontentloaded', timeout=60000)
    _set_page_size(page)
    for _ in range(40):
        if page.locator('tr[data-rowindex]').count():
            break
        time.sleep(1)
    row = _find_row(page, room['aavid'])
    if row is None:
        raise RuntimeError(f'方舟里找不到账户 {room['aavid']}')
    row.scroll_into_view_if_needed()
    time.sleep(0.4)
    with ctx.expect_page(timeout=25000) as info:
        row.locator('div.sys-text-btn').first.click()
    target = info.value
    target.wait_for_load_state('domcontentloaded', timeout=60000)
    url = board_url or room.get('qianchuan_url') or ''
    if not url:
        raise RuntimeError('room 里没有 qianchuan_url')
    try:
        target.goto(url, wait_until='domcontentloaded', timeout=45000)
    except Exception:
        target.goto(url, wait_until='commit', timeout=15000)
    state, why, _body = _wait_ready(target, 40)
    return target, state, why

def _has_text(page, words):
    try:
        body = page.inner_text('body') or ''
    except Exception:
        return False
    return any((w in body for w in words))

def _wait_all(pages, words, timeout, interval=0.3):
    '''等到所有页面都出现这些字；超时返回 False（不报错，照旧继续截）。'''

    end = time.time() + timeout
    while True:
        if all((_has_text(p, words) for p in pages)):
            return True
        if time.time() >= end:
            return False
        time.sleep(interval)

def _wait_stable(page, timeout=5.0, quiet=0.8):
    '''等页面正文不再变化（表格按新周期重画完）再返回。

    原来按固定 sleep(2.8/4.0)：网络快时白等，慢时又截到半张旧表。
    这里等到「连续 quiet 秒正文没变」，最多等 timeout 秒。
    '''

    deadline = time.time() + timeout
    last, since = '', None
    while time.time() < deadline:
        try:
            body = page.inner_text('body') or ''
        except Exception:
            body = ''
        if body and body == last:
            if since is None:
                since = time.time()
            elif time.time() - since >= quiet:
                return True
        else:
            last, since = body, None
        time.sleep(0.2)
    return False

def _wait_all_stable(pages, timeout=4.5, quiet=0.8):
    '''多页一起等稳定：总等待约等于最慢那一页，不是每页各等一遍。'''

    deadline = time.time() + timeout
    seen = {id(p): ('', None) for p in pages}
    while time.time() < deadline:
        done = True
        for p in pages:
            state = seen[id(p)]
            try:
                body = p.inner_text('body') or ''
            except Exception:
                body = ''
            if not body:
                done = False
                continue
            if body == state[0] and state[1] is not None:
                if not time.time() - state[1] < quiet:
                    continue
                done = False
            else:
                seen[id(p)] = body, time.time()
                done = False
        if done:
            return True
        time.sleep(0.2)
    return False

def capture_material_batch(targets, emit=None):
    '''多间素材表现一次截：切换 tab / 开下拉 / 选近一小时 各只等一次。

    targets=[(key, page, outdir)]；返回 {key: (path|None, steps)}。
    逐间截时每间都要等 3+1.5+4 秒，几间串起来就是十几秒；这里把这些
    固定等待合并，2 间以上能省一半左右。
    '''

    say = emit or (lambda _t: None)
    outdir_map = {key: Path(outdir) for key, _p, outdir in targets}
    steps = {key: [] for key, _p, _d in targets}
    tabbed = []
    for key, page, _d in targets:
        ok = _click_text(page, '素材表现')
        steps[key].append(f'点素材表现={ok}')
        if ok:
            tabbed.append((key, page))
    if tabbed:
        ready = _wait_all([p for _k, p in tabbed], ('整体趋势', '近一小时', '整场直播'), 3.5)
        say(f'素材表现 tab 就绪={ready}（{len(tabbed)} 间）')
        opened = []
        for key, page in tabbed:
            got = _click_text(page, '数据周期') or _click_text(page, '整场直播')
            steps[key].append(f'展开数据周期={got}')
            if got:
                opened.append((key, page))
        if opened:
            _wait_all([p for _k, p in opened], ('近一小时', '近1小时', '近 1 小时'), 1.8)
            for key, page in opened:
                picked = _click_text(page, '近一小时') or _click_text(page, '近1小时') or _click_text(page, '近 1 小时')
                steps[key].append(f'选近一小时={picked}')
            _wait_all_stable([p for _k, p in opened], timeout=4.5)
    done = {}
    for key, page in tabbed:
        try:
            import popup
            login, why = popup.login_guard(page, say)
            if login:
                raise RuntimeError(f'出现登录/扫码验证墙（登录态失效，命中：{why}）')
            got = popup.close_popups(page, say=say, skip_login_check=True) or {}
            if got.get('login'):
                raise RuntimeError(f'出现登录/扫码验证墙（登录态失效，命中：{got.get('login_reason') or '未给原因'}）')
            if got.get('closed'):
                steps[key].append(f'关弹窗={got['closed']}')
            raw = page.screenshot(full_page=True)
            outdir = outdir_map[key]
            outdir.mkdir(parents=True, exist_ok=True)
            path = outdir / '02_素材表现.png'
            path.write_bytes(raw)
            steps[key].append(f'截图={Image.open(BytesIO(raw)).size}')
            done[key] = path, steps[key]
        except Exception as e:
            steps[key].append(f'截图失败={type(e).__name__}: {e}')
            done[key] = None, steps[key]
        continue
    for key, _p, _d in targets:
        done.setdefault(key, (None, steps[key]))
    return done

OVERALL_BASE = 'https://qianchuan.jinritemai.com/overall-prom/detail'
_OVERALL_TABLES_JS = "() => {\n  const infos = [...document.querySelectorAll('table')].map(t => ({\n    heads: [...t.querySelectorAll('thead th')].map(\n      th => (th.innerText || '').trim()),\n    rows: [...t.querySelectorAll('tbody tr')].map(\n      tr => [...tr.querySelectorAll('td')].map(td => (td.innerText || '').trim()))\n  }));\n  let hi = -1;\n  for (let i = 0; i < infos.length; i++) {\n    const h = infos[i].heads;\n    if (h.length >= 3 && h.some(x => x.indexOf('整体消耗') >= 0)\n        && h.some(x => x.indexOf('整体成交金额') >= 0)\n        && h.some(x => x.trim() === '直播间画面')) { hi = i; break; }\n  }\n  if (hi < 0) return null;\n  const heads = infos[hi].heads;\n  let rows = infos[hi].rows.filter(r => r.length === heads.length);\n  for (let j = hi + 1; j < infos.length && !rows.length; j++) {\n    rows = infos[j].rows.filter(r => r.length === heads.length);\n  }\n  return {heads: heads, rows: rows};\n}"
_OVERALL_HEADS_JS = "() => {\n  return [...document.querySelectorAll('thead')].map(t =>\n    [...t.querySelectorAll('th')].map(th => (th.innerText || '').trim()));\n}"
_LIST_ROW_JS = "(kw) => {\n  const norm = s => (s || '').replace(/[\\s\\u3000]/g, '');\n  const key = norm(kw);\n  if (!key) return null;\n  for (const tr of document.querySelectorAll('tbody tr')) {\n    if (!norm(tr.innerText || '').includes(key)) continue;\n    const leaves = [...tr.querySelectorAll('*')].filter(\n      el => !el.children.length && norm(el.innerText || '').includes(key));\n    for (const el of leaves) {\n      const r = el.getBoundingClientRect();\n      if (r.width > 0 && r.height > 0) {\n        return {x: Math.round(r.left + r.width / 2),\n                y: Math.round(r.top + r.height / 2)};\n      }\n    }\n  }\n  return null;\n}"

def _list_row_pos(page, room_name):
    try:
        return page.evaluate(_LIST_ROW_JS, room_name)
    except Exception:
        return

def _save_debug_shot(page, tag):
    '''失败时把当前页面整页存下来，便于看清是列表还是卡片/加载中。'''

    try:
        import ec_config
        out = ec_config.DATA / 'out'
        out.mkdir(parents=True, exist_ok=True)
        path = out / f'{tag}_{datetime.now():%Y%m%d_%H%M%S}.png'
        page.screenshot(path=str(path), full_page=True)
        return str(path)
    except Exception:
        return ''

DATE_PICKER_JS = "() => {\n  const inputs = [...document.querySelectorAll('input')].filter(\n    i => /20\\d\\d-\\d\\d-\\d\\d/.test(i.value || ''));\n  if (!inputs.length) return null;\n  const r = inputs[0].getBoundingClientRect();\n  return {x: Math.round(r.left + r.width / 2),\n          y: Math.round(r.top + r.height / 2),\n          values: inputs.map(i => i.value || '')};\n}"
DATE_TEXTS_JS = "() => {\n  const out = [];\n  document.querySelectorAll('*').forEach(el => {\n    if (el.children.length) return;\n    const t = (el.innerText || '').trim();\n    if (!t || t.length > 18) return;\n    if (!/今日|昨日|近\\d|自定义|20\\d\\d-\\d\\d-\\d\\d|11-0\\d/.test(t)) return;\n    const r = el.getBoundingClientRect();\n    if (r.width > 0 && r.height > 0) {\n      out.push([t, Math.round(r.left), Math.round(r.top)]);\n    }\n  });\n  return out;\n}"

def probe_date_picker(page, say=None):
    '''只读探针：点开日期选择器，返回可选文字和截图（不选任何日期）。'''

    pos = page.evaluate(DATE_PICKER_JS)
    if not pos:
        return
    try:
        page.mouse.click(float(pos['x']), float(pos['y']))
        time.sleep(1.5)
        texts = page.evaluate(DATE_TEXTS_JS)
        shot = _save_debug_shot(page, 'date_picker')
        if say:
            say(f'日期选择器：{pos.get('values')}；可选={texts}')
        return {'values': pos.get('values'), 'texts': texts, 'shot': shot}
    except Exception as e:
        return {'error': f'{type(e).__name__}: {e}'}

def _date_values(page):
    try:
        pos = page.evaluate(DATE_PICKER_JS)
        return (pos or {}).get('values') or []
    except Exception:
        return []

def _click_text_right(page, text, min_x=900, timeout=6):
    '''点右侧弹窗里的同名文字（避免点到图表图例里的「昨天」）。'''

    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            continue
        except Exception:
            try:
                loc = page.get_by_text(text, exact=True)
                for i in range(min(loc.count(), 10)):
                    item = loc.nth(i)
                    try:
                        if item.is_visible():
                            bb = item.bounding_box()
                            if not bb:
                                continue
                            if bb['x'] + bb['width'] / 2 >= min_x:
                                item.click(timeout=3000)
                                return True
                    except Exception:
                        continue
            except Exception:
                pass
        time.sleep(0.4)
    return False

def _set_day(page, label, want, say=None, timeout=15):
    '''把卡片日期切到 want（YYYY-MM-DD）：点日期框 → 点「昨天/今天」。'''

    vals = _date_values(page)
    if vals:
        if all((v == want for v in vals)):
            return True
    pos = page.evaluate(DATE_PICKER_JS)
    if not pos:
        raise RuntimeError('找不到日期选择器')
    page.mouse.click(float(pos['x']), float(pos['y']))
    _wait_any(page, ('昨天', '今天', '近7天', '自定义', '20'), timeout=3)
    clicked = _click_text_right(page, label) or _click_text_when_visible(page, label, timeout=4)
    if not clicked:
        try:
            page.keyboard.press('Escape')
        except Exception:
            pass
        raise RuntimeError(f'日期选择器里点不到「{label}」')
    deadline = time.time() + timeout
    while time.time() < deadline:
        vals = _date_values(page)
        if vals:
            if all((v == want for v in vals)):
                break
        time.sleep(0.5)
    else:
        raise RuntimeError(f'日期没切到 {want}（当前 {vals}）')
    try:
        page.keyboard.press('Escape')
    except Exception:
        pass
    _wait_stable(page, timeout=4.0, quiet=0.8)
    if say:
        say(f'日期已切到 {want}')
    return True

MODAL_CLEAR_JS = '() => {\n  const marks = [\'投放千川星选素材\', \'星选素材\', \'联盟合作达人自动投\',\n                 \'自动投\', \'新建\', \'全店托管\',\n                 \'立即升级全店托管\', \'成交金额预计提升\'];\n  const promo = /自动投|星选|新建|立即|了解|活动|福利|扶持|计划|托管/;\n  const kpi = /综合成本|净成交|整体消耗|整体成交金额|成交金额|计划消耗|消耗|优惠券|电商补贴|退款|用户支付|支付金额|GMV|ROI|实时在线/;\n  const login = /登录|扫码|验证码|安全验证|密码/;\n  const vw = window.innerWidth, vh = window.innerHeight;\n  let n = 0;\n  const safe = el => {\n    const text = el.innerText || \'\';\n    if (login.test(text)) return false;          // 登录墙不动\n    if (kpi.test(text)) return false;            // 数据面板不动（隐藏就读不到数）\n    // 带数字/货币/百分号的固定面板多半是数据卡，不隐藏\n    if (/[0-9]/.test(text) || /[%¥$￥]/.test(text)) return false;\n    if (el.querySelector(\'input[type="password"]\')) return false;\n    if (el.querySelector(\'iframe\')) return false;  // 可能装着验证/风控页\n    if (el.querySelector(\'canvas\')) return false;  // 可能是图表本体\n    if (text.replace(/\\s|\\u00a0/g, \'\').length > 30) return false;  // 正常内容不动\n    return true;\n  };\n  const hide = (el, known) => {\n    if (!el || el.style.display === \'none\') return;\n    const text = el.innerText || \'\';\n    // 登录墙永远不动\n    if (/扫码登录|重新登录|请先登录|安全验证|验证码|密码/.test(text)) return;\n    if (!known) {\n      if (login.test(text) || kpi.test(text)) return;\n      if (!safe(el)) return;\n    }\n    el.style.display = \'none\';\n    n++;\n  };\n  document.querySelectorAll(\'*\').forEach(el => {\n    let st;\n    try { st = getComputedStyle(el); } catch (e) { return; }\n    if (st.position !== \'fixed\') return;\n    const r = el.getBoundingClientRect();\n    const area = r.width * r.height;\n    const text = el.innerText || \'\';\n    if (marks.some(w => text.includes(w)) && area > vw * vh * 0.04) {\n      // 已登记的推广弹窗：文案带「提升6%」这种数字也照样隐藏\n      hide(el, true);\n      return;\n    }\n    if (/mask|overlay/i.test(String(el.className))\n        && area > vw * vh * 0.5) {\n      hide(el);\n      return;\n    }\n    if (area > vw * vh * 0.15 && promo.test(text)) {\n      hide(el);\n    }\n  });\n  return n;\n}'

def _close_blocking_modal(page, say=None):
    '''关遮挡弹窗：先按清单关一遍，再按老的关键词规则兜底（都受总开关控制）。'''

    try:
        page.keyboard.press('Escape')
    except Exception:
        pass
    time.sleep(0.4)
    import popup
    login, why = popup.login_guard(page, say)
    if login:
        raise RuntimeError(f'千川页面出现登录/扫码验证墙（登录态失效，命中：{why}），本次素材表现停止采集')
    got = popup.close_popups(page, say=say, skip_login_check=True) or {}
    if got.get('login'):
        raise RuntimeError(f'千川页面出现登录/扫码验证墙（登录态失效，命中：{got.get('login_reason') or '未给原因'}），本次素材表现停止采集')
    n_pop = int(got.get('closed') or 0)
    hidden = 0
    if popup.auto_close_enabled():
        try:
            hidden = page.evaluate(MODAL_CLEAR_JS)
        except Exception:
            hidden = 0
    if (hidden or n_pop) and say:
        say(f'已关闭遮挡弹窗 {int(hidden or 0) + n_pop} 个')
    time.sleep(0.4)

def overall_url(aavid, start_day=None, end_day=None):
    '''千川乘方 推直播间 的链接（后面再按场次进「素材→直播间画面」）。

    aavid 换掉就能进别的直播间；dateRange 过零点时从开播那天拉到今天。
    不要再带 overallPromViewTab=product 这类 hash 参数：带上会落到
    「推商品」视图，推直播间那一块一直转「加载中」。
    '''

    aavid = str(aavid or '').strip()
    end_day = end_day or date.today()
    start_day = start_day or end_day
    if isinstance(start_day, date):
        start_day = start_day.strftime('%Y-%m-%d')
    if isinstance(end_day, date):
        end_day = end_day.strftime('%Y-%m-%d')
    query = urllib.parse.urlencode({'aavid': aavid, 'campaignType': '1', 'dateRange': f'{start_day},{end_day}', 'uniTab': 'ad'})
    return f'{OVERALL_BASE}?{query}'

DETAIL_BASE = 'https://qianchuan.jinritemai.com/overall-prom/detail'

def detail_url(aavid, ad_id):
    '''计划详情页（数据/素材 tab）的直连地址，不再从列表点行。

    adId 就是列表里的计划ID（tr[data-row-key]）。
    '''

    aavid = str(aavid or '').strip()
    ad_id = str(ad_id or '').strip()
    query = urllib.parse.urlencode({'aavid': aavid, 'adId': ad_id, 'campaignType': '1'})
    return f'{DETAIL_BASE}?{query}#?marGoal=2&uniVideoTab=1&adDetailTab=data'

_LIST_ROWS_JS = "() => {\n  const out = [];\n  document.querySelectorAll('tbody tr[data-row-key]').forEach(tr => {\n    const id = String(tr.getAttribute('data-row-key') || '');\n    if (!/^\\d{8,}$/.test(id)) return;\n    const cells = [...tr.querySelectorAll('td')].map(\n      td => (td.innerText || '').replace(/\\s+/g, ' ').trim());\n    out.push({ad_id: id, name: cells[0] || '',\n              text: (tr.innerText || '').replace(/\\s+/g, ' ').trim()});\n  });\n  return out;\n}"

def list_plans(page, timeout=25):
    '''读「推直播间」列表里每行的计划ID（adId 的唯一来源）。'''

    deadline = time.time() + timeout
    last = []
    while time.time() < deadline:
        try:
            last = page.evaluate(_LIST_ROWS_JS) or []
        except Exception:
            last = []
        if last:
            return last
        time.sleep(0.8)
    return last

def _name_key(text):
    return re.sub('[^0-9a-zA-Z\\u4e00-\\u9fff]', '', str(text or '')).lower()

def find_plan_id(plans, room_name):
    '''按直播间名在列表行里找计划ID；找不到返回空串。'''

    want = _name_key(room_name)
    best, best_len = '', 1000000
    for plan in plans or []:
        name = _name_key(plan.get('name') or plan.get('text') or '')
        if not name or not plan.get('ad_id'):
            continue
        if not want:
            continue
        if want in name or name in want:
            diff = abs(len(name) - len(want))
            if not diff < best_len:
                continue
            best, best_len = str(plan['ad_id']), diff
    return best

_DATE_INPUTS_JS = "() => {\n  const a = [...document.querySelectorAll('input')].filter(\n    i => /20\\d\\d-\\d\\d-\\d\\d/.test(i.value || '')\n         && i.getBoundingClientRect().width > 0);\n  return a.slice(0, 2).map(i => {\n    const r = i.getBoundingClientRect();\n    return {x: Math.round(r.left + r.width / 2),\n            y: Math.round(r.top + r.height / 2),\n            v: i.value || '', ph: i.placeholder || ''};\n  });\n}"

def date_inputs(page):
    try:
        return page.evaluate(_DATE_INPUTS_JS) or []
    except Exception:
        return []

def set_date_range(page, start, end, say=None, timeout=18):
    '''用页面右上角的日期区间控件设 [start, end]，并回读控件确认。

    实测操作序列：点开始日期框 → Ctrl+A → 输入 YYYY-MM-DD → 回车；
    再点结束日期框 → Ctrl+A → 输入 → 回车 → Escape 收面板。
    回读两个输入框的值，不等于期望就抛 RuntimeError（调用方不写表）。
    '''

    want = [str(start), str(end)]
    pos = date_inputs(page)
    if len(pos) < 2:
        raise RuntimeError('找不到日期区间控件（页面上没有两个日期输入框）')
    cur = [p.get('v') or '' for p in pos[:2]]
    if cur == want:
        return {'ok': True, 'readback': cur, 'changed': False}
    for idx, val in (0, want[0]), (1, want[1]):
        page.mouse.click(float(pos[idx]['x']), float(pos[idx]['y']))
        time.sleep(0.9)
        page.keyboard.press('Control+A')
        page.keyboard.type(val)
        time.sleep(0.4)
        page.keyboard.press('Enter')
        time.sleep(1.3)
    try:
        page.keyboard.press('Escape')
    except Exception:
        pass
    deadline = time.time() + timeout
    readback = []
    while time.time() < deadline:
        readback = [p.get('v') or '' for p in date_inputs(page)[:2]]
        if readback == want:
            break
        time.sleep(0.5)
    if readback != want:
        raise RuntimeError(f'日期区间没生效：控件回读 {readback}，期望 {want}')
    _wait_stable(page, timeout=6.0, quiet=1.0)
    if say:
        say(f'日期区间已设置：{want[0]} ~ {want[1]}（控件回读 {readback}）')
    return {'ok': True, 'readback': readback, 'changed': True}

def _header_index(heads, aliases):
    '''按列名别名找列（0 基）；跳过占比/率/ROI/订单。'''

    hit = link_reader.find_header_col(heads, aliases, bad_words=('占比', '率', 'roi', '订单'))
    if hit:
        return hit - 1

def read_direct_detail(page, room_name, start, end, log=None):
    '''直连详情页：素材→直播间画面，按日期区间读综合成本/整体成交金额。

    返回 {"ok","cost","gmv","cost_text","gmv_text","date_range",
          "date_readback","heads","row","steps"}；读不到返回 ok=False。
    '''

    say = log or (lambda _t: None)
    steps = []
    if not _wait_any(page, ('推直播间', '千川乘方'), timeout=30):
        return {'ok': False, 'branch': '乘方页没加载出来', 'error': '页面没加载出来（没有「千川乘方」字样）', 'steps': steps}
    _close_blocking_modal(page, say)
    tab = _click_text_when_visible(page, '素材', timeout=15)
    steps.append(f'点素材 tab={tab}')
    if not tab:
        steps.append(f'页面截图={_save_debug_shot(page, 'direct_no_tab')}')
    sub = _click_text_when_visible(page, '直播间画面', timeout=12)
    steps.append(f'点直播间画面={sub}')
    if not sub:
        steps.append(f'页面截图={_save_debug_shot(page, 'direct_no_live_tab')}')
    _wait_any(page, ('整体成交金额', '综合成本'), timeout=12)
    heads = _overall_heads(page)
    if heads and _find_head(heads, '整体成交金额') is None:
        added = _add_column(page, '整体成交金额', say)
        steps.append(f'补勾整体成交金额列={added}')
        _wait_any(page, ('整体成交金额',), timeout=10)
    try:
        rng = set_date_range(page, start, end, say)
    except Exception as e:
        p
        p = False
        return {'ok': None, 'branch': None, 'error': None, 'date_readback': '日期区间未生效', 'steps': steps}
    steps.append(f'日期控件回读={rng['readback']}')
    try:
        one = _read_material_row(page, room_name)
    except Exception as e:
        msg = f'{type(e).__name__}: {e}'
        branch = '登录墙' if '登录' in msg else '读取表格失败' if '表' in msg or '单元格' in msg else '读取表格异常'
        return {'ok': False, 'branch': branch, 'error': msg, 'steps': steps}
    idx = _header_index(one['heads'], ('综合成本',))
    comp = _first_amount(one['row'][idx]) if idx is not None and len(one['row']) > idx else None
    cost = comp if comp is not None else one['cost']
    steps.append(f'综合成本列={'第' + str(idx + 1) + '列' if idx is not None else '无'}；整体消耗 {one['cost']:,.2f}、整体成交金额 {one['gmv']:,.2f}')
    return {'ok': True, 'cost': cost, 'gmv': one['gmv'], 'cost_text': one['row'][idx] if idx is not None and len(one['row']) > idx else one['cost_text'], 'gmv_text': one['gmv_text'], 'overall_cost': one['cost'], 'date_range': f'{rng['readback'][0]}~{rng['readback'][1]}', 'date_readback': rng['readback'], 'heads': one['heads'], 'row': one['row'], 'steps': steps}

def _hdr(text):
    return re.sub('[\\s（）()]', '', str(text or '')).lower()

def _first_amount(text):
    """单元格里取主数值：'17,291.83
较前一日 ↓337.85' 只认第一行。

    大额会写成 '1.67万'，按万/亿换算；'-' / 空 视为没数（返回 None）。
    """

    s = str(text or '').strip()
    if not s or s in ('-', '--'):
        return
    head = re.split('\\n|较前|同比|环比', s, 1)[0]
    m = re.search('[-+]?[\\d,，]+(?:\\.\\d+)?\\s*(?:万|亿)?', head)
    if not m:
        return
    token = m.group(0).replace(',', '').replace('，', '').strip()
    mult = 1.0
    if token.endswith('万'):
        mult, token = 10000.0, token[:-1]
    elif token.endswith('亿'):
        mult, token = 100000000.0, token[:-1]
    try:
        return round(float(token) * mult, 2)
    except ValueError:
        return

def _find_head(heads, base):
    '''表头里找 base（整体消耗 / 整体成交金额），跳过占比、率、ROI。

    统一走 link_reader.find_header_col：空格/括号/大小写/全半角都归一，
    「整体成交金额」也认「整体成交GMV / 整体成交额」这些别写法。
    '''

    aliases = {'整体消耗': ('整体消耗', '整体消耗金额', '整体消耗(元)'), '整体成交金额': ('整体成交金额', '整体成交gmv', '整体成交额', '整体成交金额(元)')}.get(base, (base,))
    hit = link_reader.find_header_col(heads, aliases, bad_words=('占比', '率', 'roi', '订单', '成本'))
    if hit:
        return hit - 1

def _bbox(el):
    try:
        return el.bounding_box()
    except Exception:
        return

def _click_text_top(page, text, exact=True):
    '''点最靠上的同名元素（顶部 tab 不会被表头/表格行抢走）。'''

    best = None
    try:
        loc = page.get_by_text(text, exact=exact)
        for i in range(min(loc.count(), 12)):
            item = loc.nth(i)
            try:
                if item.is_visible():
                    bb = _bbox(item)
                    if bb:
                        if best is None or bb['y'] < best[0]:
                            best = bb['y'], item
            except Exception:
                continue
    except Exception:
        pass
    if best is None:
        return False
    try:
        best[1].click(timeout=4000)
    except Exception:
        return False
    return True

def _click_text_when_visible(page, text, timeout=12):
    '''等某个按钮/标签真的画出来再点（场次卡片是异步渲染的）。

    卡片的「素材」标签要等卡片出来才有；只等 body 里出现「计划ID」
    就提前点，会点空，后面读到「数据」标签那张总表（口径不对）。
    '''

    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            continue
        except Exception:
            try:
                loc = page.get_by_text(text, exact=True)
                for i in range(min(loc.count(), 8)):
                    item = loc.nth(i)
                    try:
                        if item.is_visible():
                            bb = item.bounding_box()
                            if bb and bb['width'] > 0 and bb['height'] > 0:
                                item.click(timeout=4000)
                                return True
                    except Exception:
                        continue
            except Exception:
                pass
        time.sleep(0.4)
    return False

def _wait_any(page, words, timeout=20, interval=0.5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            body = page.inner_text('body') or ''
        except Exception:
            body = ''
        if any((w in body for w in words)):
            return True
        time.sleep(interval)
    return False

def _overall_heads(page):
    '''素材表格当前显示的表头（认「直播间画面」那一组，缺列也算认出来）。

    以前还要求表头里已经有「整体消耗/整体成交金额」才认，结果账号默认
    不显示这两列时一直返回空 —— 后面「补勾列」的分支永远走不到，只能
    报「找不到整体消耗/整体成交金额」。现在只要表头里有「直播间画面」
    这一列就当是素材表，缺的列再走自定义列补勾。
    '''

    try:
        heads_list = page.evaluate(_OVERALL_HEADS_JS) or []
    except Exception:
        return []
    best = []
    for heads in heads_list:
        if len(heads) < 3:
            continue
        norm = [_hdr(h) for h in heads]
        if '直播间画面' not in norm:
            continue
        if len(heads) > len(best):
            best = heads
    return best

def _overall_table(page):
    '''返回 (heads, rows, cost_i, gmv_i)；没这张表返回 None。'''

    try:
        got = page.evaluate(_OVERALL_TABLES_JS)
    except Exception:
        return
    if not got:
        return
    heads = got.get('heads') or []
    cost_i = _find_head(heads, '整体消耗')
    gmv_i = _find_head(heads, '整体成交金额')
    if cost_i is None or gmv_i is None:
        return
    return heads, got.get('rows') or [], cost_i, gmv_i

def _open_column_panel(page):
    '''点「完整素材分析」左边那个「选择列」小图标。

    图标没有文字，只能按位置找：同一行、在「完整素材分析」左侧最近的
    一个小按钮。找不到就返回 False。
    '''

    payload = page.evaluate("() => {\n      const want = '完整素材分析';\n      const nodes = [...document.querySelectorAll('*')].filter(\n        e => !e.children.length && (e.innerText || '').trim().startsWith(want));\n      if (!nodes.length) return null;\n      const el = nodes[0];\n      const er = el.getBoundingClientRect();\n      let p = el;\n      for (let up = 0; up < 5 && p; up++, p = p.parentElement) {\n        const kids = [...p.querySelectorAll('button, [class*=btn], [class*=icon], [role=button]')]\n          .filter(k => {\n            const r = k.getBoundingClientRect();\n            return r.width > 0 && r.height > 0 && r.width < 80 &&\n                   r.right <= er.left + 4 &&\n                   Math.abs((r.top + r.height / 2) - (er.top + er.height / 2)) < 30;\n          });\n        if (kids.length) {\n          const k = kids[kids.length - 1];\n          const r = k.getBoundingClientRect();\n          return [r.left + r.width / 2, r.top + r.height / 2];\n        }\n      }\n      return null;\n    }")
    if not payload:
        return False
    try:
        page.mouse.click(float(payload[0]), float(payload[1]))
        return True
    except Exception:
        return False

def _click_text_bottom(page, text, exact=True):
    '''点最靠下的同名元素（「确定」在弹窗右下角）。'''

    best = None
    try:
        loc = page.get_by_text(text, exact=exact)
        for i in range(min(loc.count(), 12)):
            item = loc.nth(i)
            try:
                if item.is_visible():
                    bb = _bbox(item)
                    if bb:
                        if best is None or bb['y'] > best[0]:
                            best = bb['y'], item
            except Exception:
                continue
    except Exception:
        pass
    if best is None:
        return False
    try:
        best[1].click(timeout=4000)
    except Exception:
        return False
    return True

def _column_checked(page, label):
    '''「自定义列」弹窗里，label 这一项的复选框是否已勾上。

    返回 True/False；找不到这一项返回 None（页面结构认不出来时不瞎猜）。
    '''

    try:
        return page.evaluate('(label) => {\n          const vis = el => {\n            const r = el.getBoundingClientRect();\n            return r.width > 0 && r.height > 0 && r.left < window.innerWidth * 0.8;\n          };\n          const nodes = [...document.querySelectorAll(\'*\')].filter(\n            e => !e.children.length && (e.innerText || \'\').trim() === label && vis(e));\n          for (const el of nodes) {\n            let p = el;\n            for (let up = 0; up < 4 && p; up++, p = p.parentElement) {\n              const box = p.querySelector && p.querySelector(\'input[type="checkbox"]\');\n              if (box) return !!box.checked;\n              const cls = String(p.className || \'\');\n              if (/checkbox/i.test(cls)) return /checked/i.test(cls);\n            }\n          }\n          return null;\n        }', label)
    except Exception:
        return

def _click_column_label(page, label):
    '''点「自定义列」弹窗中间列表里的 label（避开右侧「已添加」列表）。'''

    try:
        pos = page.evaluate('(label) => {\n          const vis = el => {\n            const r = el.getBoundingClientRect();\n            return r.width > 0 && r.height > 0 && r.left < window.innerWidth * 0.8;\n          };\n          const nodes = [...document.querySelectorAll(\'*\')].filter(\n            e => !e.children.length && (e.innerText || \'\').trim() === label && vis(e));\n          for (const el of nodes) {\n            let p = el;\n            for (let up = 0; up < 4 && p; up++, p = p.parentElement) {\n              if (p.querySelector && p.querySelector(\'input[type="checkbox"]\')) {\n                const r = el.getBoundingClientRect();\n                return [r.left + Math.min(12, r.width / 2),\n                        r.top + r.height / 2];\n              }\n            }\n          }\n          return null;\n        }', label)
        if not pos:
            return False
        page.mouse.click(float(pos[0]), float(pos[1]))
        return True
    except Exception:
        return False

def _add_column(page, label, log):
    '''选择列 → 自定义列 → 勾上 label → 确定（按账号持久化，只需勾一次）。

    弹窗结构（2026-11 实测）：右侧「完整素材分析」左边两个小图标，右边那个
    是列设置；点开后菜单最下面是「自定义列」；弹窗里左中右三栏，中间按
    「乘方效果/净成交效果…」分组、每项带复选框，右边是已添加列表。
    '''

    if not _open_column_panel(page):
        log('打不开列设置：没点到「完整素材分析」左边的图标')
        return False
    if not _wait_any(page, ('自定义列',), timeout=4):
        log('列设置下拉里没出现「自定义列」')
        try:
            page.keyboard.press('Escape')
        except Exception:
            pass
        return False
    if not _click_text_top(page, '自定义列', exact=True):
        if not _click_text_top(page, '自定义列', exact=False):
            try:
                page.keyboard.press('Escape')
            except Exception:
                pass
            return False
    if not _wait_any(page, ('已添加', '请搜索'), timeout=5):
        log('「自定义列」弹窗没打开')
        try:
            page.keyboard.press('Escape')
        except Exception:
            pass
        return False
    try:
        box = page.get_by_placeholder('请搜索').first
        box.click(timeout=2000)
        box.fill(label, timeout=2000)
        time.sleep(0.6)
    except Exception:
        pass
    checked = _column_checked(page, label)
    if checked is True:
        log(f'「{label}」在自定义列里已经是勾上的')
    else:
        if not _click_column_label(page, label):
            if not _click_text_top(page, label, exact=True):
                log(f'「自定义列」里找不到「{label}」')
                try:
                    page.keyboard.press('Escape')
                except Exception:
                    pass
                return False
        time.sleep(0.5)
        if _column_checked(page, label) is False:
            log(f'点了「{label}」但复选框没勾上')
            try:
                page.keyboard.press('Escape')
            except Exception:
                pass
            return False
    if not _click_text_bottom(page, '确定', exact=True):
        log('「自定义列」的「确定」没点到')
        try:
            page.keyboard.press('Escape')
        except Exception:
            pass
        return False
    log(f'已在「自定义列」里勾上{label}并保存')
    _wait_stable(page, timeout=4.0, quiet=0.8)
    return True

def _wait_rows(page, timeout=25, interval=1.0):
    '''等素材表真的画出数据行（骨架屏阶段 tbody 是空的）。

    日期控件改完、切完「直播间画面」后，表头和行是分两次异步渲染的；
    行没出来就读会得到「表里没有数据行」，白失败一次。
    '''

    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            got = _overall_table(page)
        except Exception:
            got = None
        if got and got[1]:
            return True
        time.sleep(interval)
    return False

def _read_material_row(page, room_name):
    '''读当前日期下「直播间画面」那一行的两个数；读不到抛 RuntimeError。'''

    got = None
    for attempt in range(3):
        got = _overall_table(page)
        if got is not None and got[1]:
            break
        if attempt < 2:
            _wait_rows(page, timeout=6, interval=1.0)
    if got is None:
        raise RuntimeError('没找到同时有「整体消耗」「整体成交金额」的表')
    heads, rows, cost_i, gmv_i = got
    want = re.sub('\\s+', '', room_name or '')
    cands = [r for r in rows
         if want
         if want in re.sub('\\s+', '', ''.join(r))]
    if not cands:
        if len(rows) == 1:
            cands = rows
    if not cands:
        cands = rows[:1]
    if not cands:
        raise RuntimeError('表里没有数据行')
    row = cands[0]
    cost = _first_amount(row[cost_i]) if len(row) > cost_i else None
    gmv = _first_amount(row[gmv_i]) if len(row) > gmv_i else None
    if cost is None or gmv is None:
        raise RuntimeError(f'单元格没读出数（消费格 {row[cost_i] if len(row) > cost_i else ''!r} / 成交格 {row[gmv_i] if len(row) > gmv_i else ''!r}）')
    return {'cost': cost, 'gmv': gmv, 'cost_text': row[cost_i], 'gmv_text': row[gmv_i], 'heads': heads, 'rows': rows, 'row': row, 'cost_i': cost_i, 'gmv_i': gmv_i}

def read_overall(page, room_name, log=None, debug=False, days=None, span=None):
    '''千川乘方「素材→直播间画面」一行：整体消耗 / 整体成交金额。

    返回 {"ok","cost","gmv","steps"}；读不到就 ok=False，绝不填 0 或猜数。

    路径（用户确认过的界面）：千川乘方 → 推直播间 → 点这场直播间 → 素材
    tab → 直播间画面 → 表里的「整体消耗(元) / 整体成交金额(元)」。

    span=(开始日, 结束日)：传了就先按整场区间同步日期控件并回读，读到的是
    整场累计；跨零点时页面会退回「今天」，所以必须重新设一次。设不进去再
    退回 days（昨天/今天各读一次相加）。
    '''

    say = log or (lambda _t: None)
    steps = []
    if not _wait_any(page, ('推直播间', '千川乘方'), timeout=30):
        return {'ok': False, 'branch': '乘方页没加载出来', 'error': '页面没加载出来（没有「千川乘方」字样）', 'steps': steps}
    try:
        page.evaluate('() => window.scrollTo(0, 0)')
    except Exception:
        pass
    tabbed = _click_text_when_visible(page, '推直播间', timeout=20)
    steps.append(f'点推直播间={tabbed}')
    pos = None
    for attempt in (1, 2):
        deadline = time.time() + (20 if attempt == 1 else 12)
        while time.time() < deadline and pos is None:
            pos = _list_row_pos(page, room_name)
            if pos is None:
                time.sleep(0.6)
            if not time.time() < deadline:
                break
        if pos is not None:
            break
        if attempt != 1:
            continue
        if room_name:
            again = _click_text_top(page, '推直播间', exact=True)
            steps.append(f'再点推直播间={again}')
    steps.append(f'列表里找到场次={bool(pos)}')
    if not pos:
        return {'ok': False, 'branch': '推直播间列表没找到场次', 'error': f'推直播间列表里没找到「{room_name}」', 'steps': steps}
    try:
        page.evaluate('(y) => window.scrollTo(0, Math.max(0, y - 320))', float(pos['y']))
        time.sleep(0.5)
        again = _list_row_pos(page, room_name)
        if again:
            pos = again
    except Exception:
        pass
    _close_blocking_modal(page, say)
    opened = False
    try:
        page.mouse.click(float(pos['x']), float(pos['y']))
        opened = True
    except Exception:
        pass
    steps.append(f'点场次「{room_name}」={opened}')
    if not opened:
        return {'ok': False, 'branch': '列表里点不到场次', 'error': f'列表里点不到场次「{room_name}」', 'steps': steps}
    _close_blocking_modal(page, say)
    tab = _click_text_when_visible(page, '素材', timeout=15)
    if not tab:
        _close_blocking_modal(page, say)
        retry = _list_row_pos(page, room_name)
        if retry:
            try:
                page.mouse.click(float(retry['x']), float(retry['y']))
                time.sleep(1.5)
                _close_blocking_modal(page, say)
            except Exception:
                pass
        tab = _click_text_when_visible(page, '素材', timeout=10)
    steps.append(f'点素材 tab={tab}')
    if not tab:
        dbg = _save_debug_shot(page, 'switch_read_no_tab')
        steps.append(f'页面截图={dbg}')
    sub = _click_text_when_visible(page, '直播间画面', timeout=12)
    steps.append(f'点直播间画面={sub}')
    if not sub:
        dbg = _save_debug_shot(page, 'switch_read_no_live_tab')
        steps.append(f'页面截图={dbg}')
    _wait_any(page, ('整体成交金额',), timeout=10)
    heads = _overall_heads(page)
    if not heads:
        _wait_any(page, ('直播间画面', '整体成交金额', '综合成本'), timeout=8)
        heads = _overall_heads(page)
    for col in ('整体消耗', '整体成交金额'):
        if not heads:
            break
        if _find_head(heads, col) is None:
            added = _add_column(page, col, say)
            steps.append(f'补勾{col}列={added}')
            if added:
                _wait_any(page, (col,), timeout=10)
                heads = _overall_heads(page)
    _wait_rows(page, timeout=25)
    try:
        out = None
        if span:
            pass
        try:
            rng = set_date_range(page, span[0], span[1], say)
            _wait_rows(page, timeout=20)
            one = _read_material_row(page, room_name)
            steps.append(f'整场区间 {span[0]}~{span[1]}：整体消耗 {one['cost']:,.2f} / 整体成交金额 {one['gmv']:,.2f}')
            out = {'ok': True, 'cost': one['cost'], 'gmv': one['gmv'], 'cost_text': one['cost_text'], 'gmv_text': one['gmv_text'], 'heads': one['heads'], 'rows': one['rows'], 'row': one['row'], 'days': [one], 'date_range': f'{rng['readback'][0]}~{rng['readback'][1]}', 'date_readback': rng['readback'], 'steps': steps}
        except Exception as e:
            steps.append(f'整场日期区间 {span[0]}~{span[1]} 没设成（{type(e).__name__}: {e}），改按天读')
            try:
                page.keyboard.press('Escape')
            except Exception:
                pass
        else:
            if out is None:
                if days:
                    parts, total_cost, total_gmv = [], 0.0, 0.0
                    for label, want in days:
                        _set_day(page, label, want, say)
                        one = _read_material_row(page, room_name)
                        one['day'] = want
                        parts.append(one)
                        total_cost += one['cost']
                        total_gmv += one['gmv']
                        steps.append(f'{label} {want}：整体消耗 {one['cost']:,.2f} / 整体成交金额 {one['gmv']:,.2f}')
                    out = {'ok': True, 'cost': round(total_cost, 2), 'gmv': round(total_gmv, 2), 'days': parts, 'date_range': f'{days[0][1]}~{days[-1][1]}', 'steps': steps}
                elif out is None:
                    one = _read_material_row(page, room_name)
                    steps.append(f'表头 {len(one['heads'])} 列：整体消耗=第{one['cost_i'] + 1}列、整体成交金额=第{one['gmv_i'] + 1}列')
                    out = {'ok': True, 'cost': one['cost'], 'gmv': one['gmv'], 'cost_text': one['cost_text'], 'gmv_text': one['gmv_text'], 'heads': one['heads'], 'rows': one['rows'], 'row': one['row'], 'steps': steps}
    except Exception as e:
        msg = f'{type(e).__name__}: {e}'
        if '登录' in msg:
            branch = '登录墙'
        elif '日期' in msg:
            branch = '日期切换失败'
        elif '表' in msg or '单元格' in msg:
            branch = '读取表格失败'
        else:
            branch = '读取表格异常'
        return {'ok': False, 'branch': branch, 'error': msg, 'steps': steps}
    if debug:
        out['date_picker'] = probe_date_picker(page, say)
    return out

_DATA_ROW_JS = "() => {\n  for (const t of document.querySelectorAll('table')) {\n    const heads = [...t.querySelectorAll('thead th')].map(\n      th => (th.innerText || '').trim());\n    if (!heads.some(h => h.indexOf('综合成本') >= 0)\n        || !heads.some(h => h.indexOf('净成交金额') >= 0)) continue;\n    const rows = [...t.querySelectorAll('tbody tr')].map(\n      tr => [...tr.querySelectorAll('td')].map(td => (td.innerText || '').trim()));\n    if (rows.length) return {heads: heads, rows: rows};\n  }\n  return null;\n}"

def read_overall_data_tab(page, log=None):
    '''只读：新版「数据」tab 的详细数据行（不切素材、不写表、不填 0）。

    返回 {"ok","fields","heads","row","cost","overall_cost","roi","gmv",
          "orders","refund","coupon","subsidy","steps"}；读不到就 ok=False。
    '''

    say = log or (lambda _t: None)
    steps = []
    if not _wait_any(page, ('推直播间', '千川乘方'), timeout=30):
        return {'ok': False, 'branch': '乘方页没加载出来', 'steps': steps}
    _close_blocking_modal(page, say)
    clicked = _click_text_when_visible(page, '数据', timeout=10)
    steps.append(f'点数据 tab={clicked}')
    _wait_any(page, ('详细数据', '整体消耗'), timeout=10)
    try:
        got = page.evaluate(_DATA_ROW_JS)
    except Exception as e:
        return {'ok': False, 'branch': '读取表格异常', 'error': f'{type(e).__name__}: {e}', 'steps': steps}
    if not got:
        return {'ok': False, 'branch': '数据 tab 没找到详细数据表', 'error': '没找到含「综合成本」「净成交金额」的表', 'steps': steps}
    heads = got.get('heads') or []
    row = (got.get('rows') or [[]])[0]
    fields = {h: row[i] if i < len(row) else '' for i, h in enumerate(heads)}
    def _amt(*names):
        for name in names:
            for h, v in fields.items():
                if not name in h:
                    continue
                val = _first_amount(v)
                if val is None:
                    continue
                return val

    steps.append(f'详细数据表 {len(heads)} 列')
    return {'ok': True, 'heads': heads, 'rows': got.get('rows'), 'row': row, 'fields': fields, 'cost': _amt('综合成本'), 'overall_cost': _amt('整体消耗'), 'roi': _amt('综合营销ROI'), 'gmv': _amt('净成交金额'), 'orders': _amt('净成交订单数'), 'refund': _amt('退款率'), 'coupon': _amt('智能优惠券'), 'subsidy': _amt('补贴'), 'steps': steps}

_BOARD_OVERALL_JS = "() => {\n  const norm = s => (s || '').replace(/[\\s\\u3000]/g, '');\n  const key = norm(kw);\n  const ths = [...document.querySelectorAll('thead th')]\n    .filter(th => th.getBoundingClientRect().width > 0);\n  const want = (w, bad) => {\n    let best = null;\n    for (const th of ths) {\n      const t = norm(th.innerText || '');\n      if (!t || t.indexOf(w) < 0) continue;\n      if (bad && t.indexOf(bad) >= 0) continue;\n      if (!best || t.length < norm(best.innerText || '').length) best = th;\n    }\n    return best;\n  };\n  const thCost = want('整体消耗', '占比');\n  const thGmv = want('整体成交金额', '占比');\n  if (!thCost || !thGmv) {\n    return {error: '表头里没有「整体消耗 / 整体成交金额」两列'};\n  }\n  const mid = el => {\n    const r = el.getBoundingClientRect();\n    return r.left + r.width / 2;\n  };\n  const pick = (tds, x) => {\n    let best = null;\n    let bestD = 1e9;\n    for (const td of tds) {\n      const d = Math.abs(mid(td) - x);\n      if (d < bestD) { bestD = d; best = td; }\n    }\n    return best;\n  };\n  for (const tr of document.querySelectorAll('tbody tr[data-row-key]')) {\n    if (!key || !norm(tr.innerText || '').includes(key)) continue;\n    const tds = [...tr.querySelectorAll('td')]\n      .filter(td => td.getBoundingClientRect().width > 0);\n    if (!tds.length) continue;\n    const c = pick(tds, mid(thCost));\n    const g = pick(tds, mid(thGmv));\n    return {\n      cost: (c ? c.innerText : '').trim(),\n      gmv: (g ? g.innerText : '').trim(),\n      row: (tr.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 240)\n    };\n  }\n  return {error: '推直播间列表里没找到「' + kw + '」'};\n}"

def read_overall_list(page, room_name, log=None, timeout=30):
    '''在千川乘方「推直播间」列表里直接读这一场的整体消耗/整体成交金额。

    这张列表每一行就是一场直播间的推广计划，行里自带「整体消耗(元)」
    「整体成交金额(元)」两列 —— 和点进卡片「素材 → 直播间画面」看到的是
    同一组数（那行就是这个计划自己的数），但不用点「素材」、不用穿过
    2026-11 新弹出的「千川星选素材投放」引导弹窗，稳得多。

    日期区间由调用方在链接里带着（开播那天 ~ 今天），过零点下播也读整场累计。
    表头和表体是两张分开渲染的 table，列的左右位置对得上，所以按 x 坐标对齐取格。
    读不到就 ok=False，绝不填 0 或猜数。
    '''

    steps = []
    last = None
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            last = page.evaluate(_LIST_OVERALL_JS, room_name or '')
        except Exception as e:
            last = {'error': f'{type(e).__name__}: {e}'}
        if last and not last.get('error'):
            break
        time.sleep(0.8)
    if not last or last.get('error'):
        dbg = _save_debug_shot(page, 'switch_read_list')
        steps.append(f'页面截图={dbg}')
        return {'ok': False, 'branch': '读取列表行失败', 'error': (last or {}).get('error') or '列表行没读出来', 'steps': steps}
    cost = _first_amount(last.get('cost'))
    gmv = _first_amount(last.get('gmv'))
    if cost is None or gmv is None:
        return {'ok': False, 'branch': '单元格没读出数', 'error': f'消耗格 {last.get('cost')!r} / 成交格 {last.get('gmv')!r}', 'steps': steps}
    steps.append(f'列表行：整体消耗 {cost:,.2f} / 整体成交金额 {gmv:,.2f}')
    return {'ok': True, 'cost': cost, 'gmv': gmv, 'cost_text': last.get('cost'), 'gmv_text': last.get('gmv'), 'row': last.get('row'), 'steps': steps}

def capture_material(page, outdir, say=None):
    '''点「素材表现」→ 数据周期「近一小时」→ 截图。

    等待全部改成条件等待（+ 超时上限），不再固定 sleep：
    点 tab 后等「整体趋势/近一小时/整场直播」出现；展开下拉等预设项出现；
    选完等表格正文连续 0.6 秒不再变化。
    '''

    steps = []
    ok = _click_text(page, '素材表现')
    steps.append(f'点素材表现={ok}')
    if not ok:
        return None, steps
    _wait_all([page], ('整体趋势', '近一小时', '整场直播'), 4.0)
    opened = _click_text(page, '数据周期') or _click_text(page, '整场直播')
    steps.append(f'展开数据周期={opened}')
    if opened:
        _wait_all([page], ('近一小时', '近1小时', '近 1 小时'), 2.5)
        picked = _click_text(page, '近一小时') or _click_text(page, '近1小时') or _click_text(page, '近 1 小时')
        steps.append(f'选近一小时={picked}')
        if picked:
            _wait_stable(page, timeout=4.5, quiet=0.8)
    import popup
    login, why = popup.login_guard(page, say)
    if login:
        raise RuntimeError(f'千川乘方出现登录/扫码验证墙（登录态失效，命中：{why}），本次素材表现停止采集')
    got = popup.close_popups(page, say=say, skip_login_check=True) or {}
    if got.get('login'):
        raise RuntimeError(f'千川乘方出现登录/扫码验证墙（登录态失效，命中：{got.get('login_reason') or '未给原因'}），本次素材表现停止采集')
    if got.get('closed'):
        steps.append(f'关弹窗={got['closed']}')
    raw = page.screenshot(full_page=True)
    path = outdir / '02_素材表现.png'
    path.write_bytes(raw)
    steps.append(f'截图={Image.open(BytesIO(raw)).size}')
    return path, steps

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--room-key', default='room_official_sample')
    parser.add_argument('--account', default='fangzhou_1')
    parser.add_argument('--probe', action='store_true')
    parser.add_argument('--board-url', default='')
    parser.add_argument('--outdir', default='')
    args = parser.parse_args()
    cfg = ec_config.load()
    room = next((r for r in cfg['rooms'] if r['key'] == args.room_key))
    acc = ec_config.account(cfg, args.account)
    outdir = Path(args.outdir) if args.outdir else OUT / f'hourly_{datetime.now():%Y%m%d_%H%M%S}'
    outdir.mkdir(parents=True, exist_ok=True)
    pw, ctx = launch(acc['profile'], headless=True)
    try:
        page, state, why = _open_board(ctx, acc, room, args.board_url)
        print(f'大屏 state={state}（{why}）')
        if state != 'ok':
            print('大屏没数据，先不截素材表现')
            close(pw, ctx)
            return 1
    finally:
        close(pw, ctx)
    try:
        page.screenshot(full_page=True)
        (outdir / '01_大屏.png').write_bytes(page.screenshot(full_page=True))
        if args.probe:
            found = [(t, x, y) for t, x, y in _texts(page)
                 if any((w in t for w in WANT))]
            print('页面上找到的控件：')
            for t, x, y in found:
                print(f'  {t!r} @ ({x},{y})')
            btn = _texts(page)
            print(f'全部短文字 {len(btn)} 条，前 40：', [t for t, _x, _y in btn[:40]])
            close(pw, ctx)
            return 0
    finally:
        close(pw, ctx)
    try:
        path, steps = capture_material(page, outdir)
        for s in steps:
            print(' ', s)
        print('素材表现图：', path)
    finally:
        close(pw, ctx)
    return 0 if path else 1

if __name__ == '__main__':
    sys.exit(main())
