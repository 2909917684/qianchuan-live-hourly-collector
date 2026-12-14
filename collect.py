'''值守采集：15 分钟取数 + 整点三张图 + 回填飞书 + 3 天清理 + 多间串行。

和老程序的分工一致：
  · 每 15 分钟：千川 API 日累计快照 + 罗盘大屏常驻页只读（不重开页面）
  · 每个整点：开大屏并截图（千川大屏 / 素材表现 / 罗盘）
  · 截图只留 3 天，超期自动删

多间怎么跑：
  一个方舟登录态里串行切账户，切一个截一个，中间加随机间隔（错峰）。
  任何一间出现登录墙/验证码就立刻停整轮，不重试、不硬闯 —— 这是风控红线。

用法：
  python collect.py --once                 # 只跑一轮（调试）
  python collect.py                        # 一直值守，按 15 分钟节奏
  python collect.py --rooms room_official_sample
'''

import argparse
import atexit
import json
import random
import re
import shutil
import sys
import time
import urllib.parse
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from PIL import Image
ROOT = Path(__file__).resolve().parent
WS = ROOT.parent
sys.path.insert(0, str(WS))
sys.path.insert(0, str(ROOT))
import ec_config
import api_metrics
import compass
import events
from browser import close, launch
from material import _click_text, capture_material
import popup
import live_probe
from run_once import (FANGZHOU_URL, WALL_WORDS, OFFLINE_WORDS, _click_refresh, _dom_values, _live_room_id, _report_line, _room_status, _sheet_roi, _tip_ok, _tooltip_text, _wait_ready, _wall_hit, _copy, LABEL_MAP)
from switch_test import _find_row, _set_page_size
from ocr_engine import OcrEngine
import auto_points
from tooltip_parse import (parse_tooltip, tooltip_bbox, tip_target_minute, tip_cell_minute, _cell_offset)
from log_setup import get_logger
from live_errors import StopCycle
logger = get_logger('collect')

def _tip_cost(tip):
    '''提示框消耗：没取到返回 None；只有页面真读到 0 才返回 0.0。

    旧版一律 `tip.get("cost_5min") or 0`，把"没取到"混成"消耗为 0"，
    于是 UI 报"还没回填"、还触发无效补采。两种含义必须分开。
    '''

    raw = (tip or {}).get('cost_5min')
    if raw in (None, ''):
        return
    try:
        return float(str(raw).replace(',', ''))
    except (TypeError, ValueError):
        return

OUT = ec_config.DATA / 'out'
SNAP = OUT / 'api_snapshot'
ALERT = OUT / 'ALERT.txt'
_LEGEND_OFF = {}
_LEGEND_MODE = {'use_text': False, 'fails': 0}
_LEGEND_JS = "() => {\n  // 新版大屏的图例项是「圆点 + 文字」同一个胶囊节点（文字是子文本，\n  // 没有单独的文字叶子节点），旧版只认「没有子节点、innerText 正好是\n  // 综合成本」的叶子，改版后一个都找不到 → 图例永远点不上、流速全丢。\n  // 这里按整段文字匹配、允许有子节点，取面积最小的那个（最内层的胶囊）。\n  const norm = (s) => (s || '').replace(/\\s+/g, '');\n  const wants = ['综合成本', '综合成本(元)', '综合成本（元）'];\n  const area = (r) => r.width * r.height;\n  let best = null;\n  for (const e of document.querySelectorAll('body *')) {\n    if (!wants.includes(norm(e.innerText))) continue;\n    const r = e.getBoundingClientRect();\n    if (!(r.width > 8 && r.height > 8 && r.width < 400 && r.height < 80)) continue;\n    if (r.bottom < 0 || r.top > innerHeight * 0.6) continue;\n    const st = getComputedStyle(e);\n    if (st.visibility === 'hidden' || st.display === 'none') continue;\n    if (!best || area(r) < area(best.r)) best = {e, r};\n  }\n  if (!best) return null;\n  const r = best.r;\n  const out = {text: [r.left + r.width / 2, r.top + r.height / 2]};\n  const mid = r.top + r.height / 2;\n  const isDot = (q) => q.width >= 4 && q.height >= 4\n    && q.width <= 26 && q.height <= 26\n    && Math.abs(q.top + q.height / 2 - mid) <= 6;\n  // 新版：圆点在胶囊内部（文字只是文本节点），在胶囊里找那个小圆点\n  for (const c of best.e.querySelectorAll('*')) {\n    const q = c.getBoundingClientRect();\n    if (!isDot(q)) continue;\n    out.dot = [q.left + q.width / 2, q.top + q.height / 2];\n    break;\n  }\n  // 旧版：圆点在文字叶子旁边（同层兄弟），往上找\n  let host = best.e.parentElement;\n  for (let up = 0; up < 3 && host && !out.dot; up++, host = host.parentElement) {\n    for (const c of host.querySelectorAll('*')) {\n      if (c === best.e || best.e.contains(c)) continue;\n      const q = c.getBoundingClientRect();\n      if (!isDot(q)) continue;\n      if (q.right > r.left + 2 || q.right < r.left - 26) continue;\n      out.dot = [q.left + q.width / 2, q.top + q.height / 2];\n      break;\n    }\n  }\n  return out;\n}"
_LEGEND_CLICK_JS = "() => {\n  const norm = (s) => (s || '').replace(/\\s+/g, '');\n  const wants = ['综合成本', '综合成本(元)', '综合成本（元）'];\n  let best = null, bestArea = Infinity;\n  for (const e of document.querySelectorAll('body *')) {\n    if (!wants.includes(norm(e.innerText))) continue;\n    const r = e.getBoundingClientRect();\n    if (!(r.width > 8 && r.height > 8 && r.width < 400 && r.height < 80)) continue;\n    if (r.bottom < 0 || r.top > innerHeight * 0.6) continue;\n    if (r.width * r.height >= bestArea) continue;\n    best = e; bestArea = r.width * r.height;\n  }\n  if (!best) return false;\n  best.click();\n  return true;\n}"
_COMPASS_SESSIONS = None

def _compass_sessions(cfg):
    global _COMPASS_SESSIONS
    if _COMPASS_SESSIONS is None:
        _COMPASS_SESSIONS = compass.open_all(cfg)
    return _COMPASS_SESSIONS

def compass_shutdown():
    global _COMPASS_SESSIONS
    if _COMPASS_SESSIONS is None:
        return
    try:
        compass.close_all(_COMPASS_SESSIONS)
    except Exception:
        _COMPASS_SESSIONS = None
    else:
        _COMPASS_SESSIONS = None

atexit.register(compass_shutdown)

def retention_cleanup(days):
    '''删掉超过 N 天的采集目录。只删 out/ 下我们自己的 run_/hourly_ 目录。'''

    if days <= 0:
        return []
    cut = time.time() - days * 86400
    removed = []
    for path in OUT.iterdir():
        if not path.is_dir():
            continue
        if not path.name.startswith('run_'):
            if path.name.startswith('hourly_') or path.name.startswith('net_'):
                try:
                    if path.stat().st_mtime < cut:
                        shutil.rmtree(path, ignore_errors=True)
                        removed.append(path.name)
                except OSError:
                    continue
    return removed

def api_snapshot(room, account):
    '''存一次日累计快照，并跟上一份相减得到这 15 分钟的量。

    为什么用相减：实测评测接口只认整天（end_time 传了也被忽略，窄窗口直接 0），
    所以"这 15 分钟花了多少"只能靠两次累计差。差值不会因为接口延迟而丢数，
    只会晚一拍。
    '''

    SNAP.mkdir(parents=True, exist_ok=True)
    path = SNAP / f'{room['aavid']}.jsonl'
    now = datetime.now()
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    try:
        data = api_metrics.fetch(room['aavid'], start, now, account)
    except Exception as e:
        return {'ok': False, 'error': f'{type(e).__name__}: {e}'}
    prev = None
    if path.exists():
        for line in path.read_text(encoding='utf-8').splitlines():
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get('values'):
                prev = rec
    cur = {'at': now.strftime('%Y-%m-%d %H:%M:%S'), 'channel': data.get('channel'), 'values': data.get('values') or {}}
    with path.open('a', encoding='utf-8') as fh:
        fh.write(json.dumps(cur, ensure_ascii=False) + '\n')
    delta = {}
    if prev:
        for key, value in cur['values'].items():
            before = (prev.get('values') or {}).get(key)
            if isinstance(before, (int, float)):
                delta[key] = round(float(value) - float(before), 2)
        cur['since'] = prev.get('at')
    cur['delta'] = delta
    return {'ok': True, 'snapshot': cur}

def nearest_report_tick(now):
    '''离现在最近的「每小时 :07」段末（分钟数），用于写入前行号断言。'''

    base = now.replace(minute=7, second=0, microsecond=0)
    if base > now:
        base -= timedelta(hours=1)
    return int(base.hour * 60 + base.minute)

def writeback(room, values, now, dry=False, from_compass=False, trigger='mid', expect_tick=None):
    '''把累计值写回飞书表。

    trigger 是这次采集的触发类型（见 link_reader.write_report_row）：
    hourly_end=整点结束那次（计划 :07）、switch=换播那次、mid=中途轮。
    只有前两类吃归属容差，避免 20:08 的执行延迟被算到下一段。
    expect_tick 是计划段末的分钟数（hourly_end 传 :07 那一拍）：
    write_report_row 会断言选中行的结束边界必须等于它，不一致就拒绝写入。

    列名对不上就返回空（不猜列）；写失败只记录，不中断采集 ——
    数据采集比回填重要，回填失败下一轮还会再写。
    dry=True 只检查"表头能不能对上"，一个格子都不写。
    '''

    name = (room.get('sheet_account') or room.get('name') or '').strip()
    if not name:
        return '跳过：room 没配 sheet_account'
    if not from_compass:
        values = {k: v for k, v in (values or {}).items()
             if k not in ('gmv', 'refund_rate')}
    try:
        cfg = json.loads((ec_config.PROGRAM_DIR / 'app_data' / 'config.json').read_text(encoding='utf-8'))
        import link_reader
        url = (room.get('sheet_url') or cfg.get('feishu_url') or '').strip()
        if not url:
            for acc in cfg.get('accounts') or []:
                if acc.get('name') != name:
                    continue
                url = acc.get('feishu_url') or ''
                break
        if not url:
            return f'跳过：{name} 没有表链接'
        if dry:
            client = link_reader.FeishuClient(cfg.get('feishu_app_id'), cfg.get('feishu_app_secret'))
            sp = client.resolve_spreadsheet_token(url)
            sheet = link_reader.match_sheet(client.list_sheets(sp), name)
            if sheet is None:
                return f'试算：表里没有工作表「{name}」'
            rows = client.read_values(sp, sheet['id'], 'A1:R2')
            cols = link_reader._match_write_columns(rows[0] if rows else [])
            labels = [f'{label}@第{col}列' for _key, label, col in cols]
            return '试算：可写列 ' + ('、'.join(labels) if labels else '无（表头对不上）')
    except Exception as e:
        if type(e).__name__ == 'RowAssertError':
            return f'拒绝写入（行号断言）：{e}'
        return f'失败：{type(e).__name__}: {e}'
    info = link_reader.write_report_row(cfg.get('feishu_app_id'), cfg.get('feishu_app_secret'), url, name, now, values, trigger=trigger, expect_tick=expect_tick)
    if not info:
        return '没写：表里没有对得上的列或时段'
    text = f'写入 {info.get('写入')}（{info.get('列')}，{info.get('时段')}）'
    if info.get('延迟分钟'):
        text += f' 延迟 {info['延迟分钟']} 分钟（超出容差，按实际时刻归段）'
    if info.get('含换播点'):
        text += ' 含换播点'
    return text

def _live_id_of_page(page):
    try:
        query = urllib.parse.parse_qs(urllib.parse.urlparse(page.url or '').query)
        lid = (query.get('live_room_id') or [''])[0]
    except Exception:
        lid = ''
    if lid:
        return lid
    try:
        body = page.inner_text('body') or ''
    except Exception:
        return ''
    m = re.search('live_room_id[\\"\'：:\\s=]+(\\d{10,})', body)
    if m:
        return m.group(1)
    return ''

def _qc_url_with(room, live_room_id):
    '''把千川大屏 URL 里的 live_room_id 换成当前场次的（每天换场必用）。

    没存链接时用 aavid 现拼：实测 board-next 只认 live_room_id + aavid。
    '''

    url = room.get('qianchuan_url') or ''
    if not url:
        aavid = str(room.get('aavid') or '').strip()
        if aavid and live_room_id:
            return f'https://qianchuan.jinritemai.com/board-next?live_room_id={live_room_id}&aavid={aavid}'
        return url
    if not live_room_id:
        parts = urllib.parse.urlsplit(url)
        kept = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query)
             if k not in ('live_room_id', 'anchorId')]
        return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(kept), parts.fragment))
    parsed = urllib.parse.urlparse(url)
    query = urllib.parse.parse_qs(parsed.query)
    if (query.get('live_room_id') or [''])[0] == str(live_room_id):
        return url
    query['live_room_id'] = [str(live_room_id)]
    flat = {key: values[0] for key, values in query.items() if values}
    return urllib.parse.urlunparse(parsed._replace(query=urllib.parse.urlencode(flat)))

_DOM_TIP_JS = "() => {\n  const out = [];\n  const walk = (el) => {\n    if (!el.getClientRects || !el.getClientRects().length) return;\n    const st = getComputedStyle(el);\n    if (st.visibility === 'hidden' || st.display === 'none' || st.opacity === '0') return;\n    if (st.position === 'absolute' || st.position === 'fixed' || st.position === 'sticky') {\n      const t = (el.innerText || '').trim();\n      if (t && t.length < 600 &&\n          (t.includes('综合成本') || t.includes('净成交金额') || t.includes('综合ROI'))) {\n        const r = el.getBoundingClientRect();\n        if (r.width > 80 && r.height > 30 && r.width < 900 && r.height < 600 &&\n            r.right > 0 && r.bottom > 0 && r.left < innerWidth && r.top < innerHeight) {\n          out.push({text: t, x: r.left, y: r.top, w: r.width, h: r.height});\n        }\n      }\n    }\n    for (const c of el.children) walk(c);\n  };\n  walk(document.body);\n  return {sx: scrollX, sy: scrollY, items: out.slice(0, 10)};\n}"

def _dom_tip(page, hx, hy):
    '''提示框的文本和位置直接从 DOM 拿 —— 不用 OCR 认字，快且不会认错。

    ECharts 的 tooltip 是绝对定位的浮层，鼠标一停就在 DOM 里；拿不到
    （换了渲染方式）再退回截图 OCR。返回 None 表示这回没有 DOM 提示框。
    '''

    try:
        payload = page.evaluate(_DOM_TIP_JS) or {}
    except Exception:
        return
    items = payload.get('items') or []
    if not items:
        return
    sx, sy = float(payload.get('sx') or 0), float(payload.get('sy') or 0)
    def dist(it):
        return abs(it['x'] + it['w'] / 2 - hx) + abs(it['y'] + it['h'] / 2 - hy)

    for it in sorted(items, key=dist)[:3]:
        tip = parse_tooltip(it.get('text') or '')
        if tip.get('tip_range') or tip.get('cost_5min'):
            tip['bbox'] = [it['x'] + sx, it['y'] + sy, it['x'] + it['w'] + sx, it['y'] + it['h'] + sy]
            tip['source'] = 'dom'
            return tip

def _chart_rects(page):
    '''图表画布的屏幕坐标；拿它算悬停点，比 OCR 找坐标快一个量级。'''

    try:
        rects = page.evaluate("() => {\n          const out = [];\n          document.querySelectorAll('canvas').forEach(c => {\n            const r = c.getBoundingClientRect();\n            if (r.width > 300 && r.height > 120 && r.bottom > 0 && r.top < innerHeight)\n              out.push([r.left, r.top, r.width, r.height]);\n          });\n          return out;\n        }") or []
    except Exception:
        return []
    return [[float(x), float(y), float(w), float(h)] for x, y, w, h in rects]

def _crop_tooltip(engine, raw, at, bbox=None):
    '''把提示框卡片从整屏截图里裁出来（复制出去就是一张小卡片）。

    裁不出来就原样返回整屏，宁可多带背景，也不能给一张空图。
    '''

    try:
        img = Image.open(BytesIO(raw)).convert('RGB')
        left = None
        pad_l = pad_t = pad_r = pad_b = 0
        if bbox:
            pass
        try:
            l, t, r, b = (int(v) for v in bbox)
        except (TypeError, ValueError):
            l = None
        else:
            if 0 <= l < r <= img.width + 4:
                if 0 <= t < b <= img.height + 4:
                    left, top, right, bottom = l, t, r, b
                    pad_l, pad_t, pad_r, pad_b = 10, 10, 90, 18
            if left is None:
                quad = engine.recognize_boxes_quad(img)
                bb = tooltip_bbox(quad, at[0], at[1])
                if not bb:
                    return raw
                left, top, right, bottom = (int(v) for v in bb)
            left, top = max(0, left - pad_l), max(0, top - pad_t)
            right = min(img.width, right + pad_r)
            bottom = min(img.height, bottom + pad_b)
            if right - left < 90 or bottom - top < 45:
                return raw
            out = BytesIO()
            img.crop((left, top, right, bottom)).save(out, 'PNG')
    except Exception:
        return raw
    return out.getvalue()

def _fill_board(result, target, state, why, body, say=None):
    '''把一次「看页面」的结果写进 result，返回能不能取数。'''

    result.update({'state': state, 'why': why, 'room_name': _room_name(body), 'room_status': _room_status(body), 'session_start': _session_start(body), 'live_room_id': _live_room_id(target, body)})
    if state == 'wall':
        login, reason = popup.login_guard(target, say)
        if login:
            raise StopCycle(f'{result['room']} 出现登录墙：{why}（命中：{reason}）')
        state, why, body = _wait_ready(target, 15)
        result.update({'state': state, 'why': why, 'room_name': _room_name(body), 'room_status': _room_status(body), 'session_start': _session_start(body), 'live_room_id': _live_room_id(target, body), 'login_recheck': '首判登录墙，复核后恢复'})
    want = ''
    try:
        query = urllib.parse.parse_qs(urllib.parse.urlparse(target.url or '').query)
        want = str((query.get('live_room_id') or [''])[0] or '').strip()
    except Exception:
        want = ''
    ev = live_probe.verdict(want) if want else None
    if ev:
        result['live_evidence'] = live_probe.brief(ev)
    room_status, ended_for = result.get('room_status') or ('', '')
    page_says_off = state == 'offline' or state == 'ok' and room_status == '已结束'
    tag = result.get('room_name') or result.get('room') or '?'
    if ev and ev['room_id'] == want:
        if ev['state'] == 'live' and page_says_off:
            result.update({'state': 'ok', 'why': '接口证据：直播中', 'room_status': ('直播中', ''), 'api_live_override': True})
            if say:
                say(f'[{tag}] 接口证据：直播中（server_cur_ts={ev['server_cur_ts']}；页面判：{why}）')
            return True
        if ev['state'] == 'ended' and state == 'ok' and room_status == '直播中':
            mark = f'live_status=4，live_end_time={ev['live_end_time'] or '空'}，server_cur_ts={ev['server_cur_ts']}'
            if live_probe.conflicted(want):
                result['error'] = f'接口证据：已结束（{mark}），上一轮已标冲突，本轮按不在播处理'
                result['fatal'] = True
                result['live_conflict'] = mark
                if say:
                    say(f'[{tag}] {result['error']}')
                return False
            result['live_conflict'] = mark
            live_probe.mark_conflict(want, ev)
            if say:
                say(f'[{tag}] 接口与页面冲突：页面「直播中」，{mark}；本轮照常采，下一轮按不在播处理')
        elif ev['state'] == 'live':
            live_probe.clear_conflict(want)
    if state == 'nodata':
        result['state'] = 'nodata'
        result['no_data'] = True
        result['error'] = '本场无投放数据（未投流/换户）'
        return False
    if state != 'ok':
        return False
    if room_status == '已结束':
        result['error'] = f'千川大屏是已结束场次（{ended_for}），不是当前直播；URL 里的场次过期了'
        result['fatal'] = True
        return False
    return True

def _verify_board(target, result, wait=40):
    '''确认大屏是「当前在播场次」，状态写进 result；返回能不能取数。

    加载超时先重载一次再等一轮（页面偶发白屏很常见），仍失败才判这间失败；
    登录墙/已结束不重试（重试就是往风控上撞）。
    '''

    state, why, body = _wait_ready(target, wait)
    if state == 'timeout':
        try:
            target.reload(wait_until='domcontentloaded', timeout=30000)
            state, why, body = _wait_ready(target, max(15, int(wait * 0.5)))
            if state != 'timeout':
                result['reloaded'] = True
        except Exception:
            pass
        if state == 'timeout' and _board_no_data(body):
            state = 'nodata'
            why = '大屏已打开，本场无投放数据（未投流/换户）'
    return _fill_board(result, target, state, why, body)

def _peek_board(target):
    '''看一次页面，不等 —— 多间一起轮询用。返回 (状态, 说明, 正文)。'''

    try:
        if target.is_closed():
            return ('closed', '页面被关掉了', '')
    except Exception:
        return ('closed', '页面被关掉了', '')
    try:
        body = target.inner_text('body') or ''
        url = target.url or ''
    except Exception:
        return ('wait', '页面暂时读不到', '')
    reason = _wall_hit(target, body, url)
    if reason:
        return 'wall', f'登录墙/登录态失效（{reason}）', body
    values = _dom_values(body)
    if values.get('cost') and values['cost'] not in ('-', '--'):
        return 'ok', f'读到 {len(values)} 个指标', body
    if any((w in body for w in OFFLINE_WORDS)) or '已结束' in body:
        status = _room_status(body)
        if status[0] == '已结束':
            return 'offline', f'直播间{status[0]}{status[1]}', body
    return 'wait', '还没出数', body

def _board_no_data(body):
    '''大屏已经打开、但本场没有投放数据（换户/没投流）：KPI 全是「-」。

    2026-12-09 产品C产品A膜换户后，旧 aavid 打开的大屏只有「-」，等不到数字
    就一直按 timeout 处理，还把整轮浏览器重开，连累同轮的产品B。这种页面
    是「开着的、只是没数」，单独判成一类，快速跳过、不重开浏览器。
    只在等待到点后调用（刚加载的几秒内 KPI 本来也是「-」）。
    '''

    body = str(body or '')
    if '综合成本' not in body:
        return False
    if not any((w in body for w in ('刷新数据', '整体成交订单数', '实时在线人数'))):
        return False
    cost = str((_dom_values(body) or {}).get('cost') or '').strip()
    return cost in ('', '-', '--')

def wait_boards(pages, wait=30, emit=None, retry_wait=15):
    '''多张千川大屏一起等出数：轮着看，谁好了先记下。

    原来是一间一间 _verify_board，每间各等一遍，3 间就是三段叠加；
    轮询的话总等待约等于「最慢的那一间」，3 间能省 20~40 秒。
    到点还没出数的，重载一次再等 retry_wait 秒（偶发白屏是常态）；
    仍没数才算这间失败 —— 其余几间照采，绝不拿上一轮的旧数顶上。
    返回 {key: (状态, 说明, 正文)}。
    '''

    say = emit or (lambda _t: None)
    pending = {key: page for key, page in pages if page is not None}
    done = {}
    started = time.time()
    def _poll(deadline):
        while pending and time.time() < deadline:
            for key in list(pending):
                state, why, body = _peek_board(pending[key])
                if state != 'wait':
                    done[key] = state, why, body
                    pending.pop(key)
            if pending:
                time.sleep(0.6)
            return

    _poll(started + max(4, wait))
    if pending:
        for key in list(pending):
            page = pending[key]
            try:
                if page.is_closed():
                    done[key] = ('closed', '页面已关闭', '')
                    pending.pop(key)
                    continue
            except Exception as e:
                done[key] = 'timeout', f'重载失败：{type(e).__name__}', ''
                pending.pop(key)
                try:
                    say(f'[{key}] 大屏没出数，重载一次再等 {retry_wait}s')
                    page.reload(wait_until='domcontentloaded', timeout=30000)
                except Exception as e:
                    done[key] = 'timeout', f'重载失败：{type(e).__name__}', ''
                    pending.pop(key)
                continue
        if pending:
            _poll(time.time() + max(6, retry_wait))
    for key in list(pending):
        body = ''
        try:
            body = pending[key].inner_text('body') or ''
        except Exception:
            body = ''
        if _board_no_data(body):
            done[key] = 'nodata', '大屏已打开，本场无投放数据（未投流/换户）', body
        else:
            done[key] = 'timeout', f'{wait}+{retry_wait}s 内没等到数字', ''
    if emit and pages:
        say(f'等大屏出数：{len(done)} 间，用时 {time.time() - started:.1f}s')
    return done

def _list_diag(page):
    '''方舟列表页的现场：URL、行数、前 3 行文本（截断）。

    只用于「找不到行」时把证据带进 error：「视图被筛 / 翻页翻走 / 页面被
    带偏成另一张表」表现都是行不在，不带上这几项就永远分不清是哪一种。
    '''

    try:
        url = str(page.url or '')[:120]
    except Exception:
        url = ''
    try:
        rows = page.locator('tr[data-rowindex]')
        total = rows.count()
    except Exception as e:
        return f'；列表页诊断失败（url={url}，{type(e).__name__}）'
    heads = []
    for idx in range(min(3, total)):
        try:
            text = rows.nth(idx).inner_text(timeout=2000) or ''
        except Exception:
            continue
        heads.append(' '.join(text.split())[:40])
    tail = ' | '.join(heads) if heads else '空'
    return f'；列表页 url={url}，行数={total}，前3行={tail}'

def _on_list_page(page):
    '''这张页是不是还停在方舟列表。'''

    try:
        return 'agent.oceanengine.com' in (page.url or '')
    except Exception:
        return False

def _row_count(page):
    '''方舟列表当前渲染出来的数据行数（页面还没画出来时是 0）。'''

    try:
        return page.locator('tr[data-rowindex]').count()
    except Exception:
        return 0

def _wait_rows(page, timeout=20):
    '''等方舟列表真的渲染出行：刚启动/刚 reload 时表是空的，直接找行必失败。'''

    deadline = time.time() + max(1, timeout)
    while time.time() < deadline:
        if _row_count(page):
            return True
        time.sleep(0.5)
    return False

def refresh_qianchuan_sso(context, aavid, say=None):
    '''直开千川大屏落到开户页（千川 SSO 过期）时，回方舟列表点一次账户。

    方舟（agent.oceanengine.com）的登录态通常还在，点一下账户名就会新开
    一个带 SSO 的千川标签（qianchuan.jinritemai.com/?aavid=...）。拿到
    新 cookie 后原来的大屏 URL 就能打开。成功返回 True。
    '''

    aavid = str(aavid or '').strip()
    if not aavid:
        return False
    page = None
    tab = None
    try:
        page = context.new_page()
        page.goto(FANGZHOU_URL, wait_until='domcontentloaded', timeout=45000)
        time.sleep(4)
        tab, why = _click_account(page, aavid, timeout_ms=20000)
        if tab is None:
            say and say(f'千川 SSO 刷新失败：{why}')
            for p in tab, page:
                try:
                    if p is not None:
                        p.close()
                except Exception:
                    continue
            return False
    except Exception as e:
        say and say(f'千川 SSO 刷新失败：{type(e).__name__}: {e}')
    try:
        time.sleep(6)
        say and say(f'千川 SSO 已刷新（{aavid}）')
    except Exception as e:
        say and say(f'千川 SSO 刷新失败：{type(e).__name__}: {e}')
    for p in tab, page:
        try:
            if p is not None:
                p.close()
        except Exception:
            continue
    return True

def _click_account(page, aavid, timeout_ms=12000):
    '''点方舟这一行的账户名，返回新标签页；点不出来返回 (None, 原因)。

    列表会异步重渲染，行句柄可能失效（not attached to the DOM），所以这里
    只负责「重新找行 → 点一次」，重不重试交给 open_board。
    '''

    row = _find_row(page, aavid)
    if row is None:
        return (None, '方舟里找不到这行（可能被别的公司/权限挡住）')
    try:
        row.scroll_into_view_if_needed(timeout=8000)
    except Exception:
        pass
    time.sleep(0.4)
    clicked = False
    try:
        with page.context.expect_page(timeout=timeout_ms) as info:
            row.locator('div.sys-text-btn').first.click(timeout=8000)
            clicked = True
    except Exception as e:
        if not clicked:
            return None, f'账户按钮点不动（{type(e).__name__}）'
        return None, f'点了账户 {timeout_ms // 1000}s 内没弹出新标签'
    return info.value, ''

def open_board(page, room, wait=40, prewarm=False):
    '''方舟列表里点这间的账户 → 新标签进千川大屏。

    prewarm=True 只把页面丢进后台加载、不等出数（「准点截图」提前开页用），
    之后 capture_room(target=...) 会再确认一次状态。
    点账户最多试两次（列表重渲染 → 行句柄失效、列表被同页跳转带走，
    都是重找行再点一次就好）；两次都点不出新标签时，同一个登录态里直接
    开一张大屏页兜底 —— 15 分钟轮本来就是直达链接，比整间放弃强。
    返回 (result, target, ready)。
    '''

    result = {'room': room['key'], 'aavid': room['aavid'], 'at': datetime.now().strftime('%Y-%m-%d %H:%M:%S')}
    target, why = None, ''
    for attempt in (1, 2):
        if attempt == 2:
            try:
                if not _on_list_page(page):
                    page.goto(FANGZHOU_URL, wait_until='domcontentloaded', timeout=60000)
                    _set_page_size(page)
                elif not _row_count(page):
                    page.reload(wait_until='domcontentloaded', timeout=60000)
                _wait_rows(page, 20)
            except Exception:
                pass
            time.sleep(0.8)
        try:
            target, why = _click_account(page, room['aavid'])
        except Exception as e:
            target, why = None, f'{type(e).__name__}: {e}'
        if target is not None:
            break
    url = room.get('qianchuan_url') or ''
    if target is None:
        if why.startswith('方舟里找不到'):
            why += _list_diag(page)
        if not url:
            result['error'] = f'点账户失败：{why}'
            return result, None, False
        result['fallback'] = f'点账户失败（{why}），已直接打开大屏链接'
        target = page.context.new_page()
    if prewarm:
        try:
            target.goto(url, wait_until='commit', timeout=15000)
        except Exception as first:
            try:
                time.sleep(0.5)
                target.goto(url, wait_until='commit', timeout=25000)
                result['fallback'] = (str(result.get('fallback') or '') + '；直达链接首次 15 秒没提交，延长超时重试成功').strip('；')
            except Exception as e:
                first_err = f'大屏打不开：{type(first).__name__} 后重试仍失败 {type(e).__name__}: {e}'
                try:
                    target.close()
                except Exception:
                    pass
                tgt, why2 = None, ''
                for attempt in (1, 2):
                    try:
                        tgt, why2 = _click_account(page, room['aavid'])
                    except Exception as e2:
                        tgt, why2 = None, f'{type(e2).__name__}: {e2}'
                    if tgt is not None:
                        break
                    if attempt != 1:
                        continue
                    try:
                        if not _on_list_page(page):
                            page.goto(FANGZHOU_URL, wait_until='domcontentloaded', timeout=60000)
                            _set_page_size(page)
                        elif not _row_count(page):
                            page.reload(wait_until='domcontentloaded', timeout=60000)
                        _wait_rows(page, 20)
                    except Exception:
                        pass
                    time.sleep(0.8)
                if tgt is not None:
                    result['fallback'] = (str(result.get('fallback') or '') + '；直达链接两次都没提交，已改走方舟点账户').strip('；')
            tgt, why2 = None, ''
            for attempt in (1, 2):
                try:
                    tgt, why2 = _click_account(page, room['aavid'])
                except Exception as e2:
                    tgt, why2 = None, f'{type(e2).__name__}: {e2}'
                if tgt is not None:
                    break
                if attempt != 1:
                    pass
                try:
                    if not _on_list_page(page):
                        page.goto(FANGZHOU_URL, wait_until='domcontentloaded', timeout=60000)
                        _set_page_size(page)
                    elif not _row_count(page):
                        page.reload(wait_until='domcontentloaded', timeout=60000)
                    _wait_rows(page, 20)
                except Exception:
                    pass
                time.sleep(0.8)
            if tgt is not None:
                result['fallback'] = (str(result.get('fallback') or '') + '；直达链接两次都没提交，已改走方舟点账户').strip('；')
                e = None
                del e
        return result, target, True
    target.wait_for_load_state('domcontentloaded', timeout=60000)
    time.sleep(1.5)
    try:
        target.goto(url, wait_until='domcontentloaded', timeout=45000)
    except Exception:
        try:
            target.goto(url, wait_until='commit', timeout=15000)
        except Exception:
            result['error'] = '大屏打不开'
            return result, target, False
    return result, target, _verify_board(target, result, wait)

def capture_room(page, room, engine, extra, args, outdir=None, stamp=None, save_shots=False, hourly=False, target=None, opened=None, verified=False, preraw=None, at_time=None, shot_needed=True, say=None, refreshed=False):
    '''切到这一间：截图 → 取数 → 复制汇报 → 回填。

    节奏（用户定的）：
      每 15 分钟 —— 千川大屏截图 + 填表 + 一键复制（流速/小时投产/单人投产）
      每小时     —— 在上面之外再补素材表现（近一小时）截图，罗盘另算
    所以 extra=False 也照样截图，只是不点素材表现。

    target/opened 不为空表示页面已经开好（准点截图或复用的标签页）：
    这里只确认状态、刷新、取数，不再点方舟列表。verified=True 表示调用方
    刚确认过状态；preraw 是已经截好的整屏图（多间一起截图时用，保证同一刻）；
    at_time 冻结「这一轮的画面时刻」，决定 5 分钟提示框停在哪一格。

    shot_needed=False 用于 15 分钟轮：调用方已经点过「刷新数据」并等过 DOM
    更新，这里只读 DOM、不存整屏图；读完提示框照样截一张，只用来裁小卡片
    （网页「复制5分钟流速」任何一轮都要有图）。

    save_shots=True 时把截图按老采集的文件名（<stamp>_千川.png /
    _提示框.png / _素材表现.png）另存到 outdir —— 「复制大屏截图」那几个
    按钮就是按这个命名认图的。
    '''

    if target is None:
        result, target, ready = open_board(page, room)
    else:
        result = dict(opened or {'room': room['key'], 'aavid': room['aavid'], 'at': datetime.now().strftime('%Y-%m-%d %H:%M:%S')})
        ready = True if verified else _verify_board(target, result, 20)
    if not ready:
        return result, target
    _pop_notes = []
    _say = say or (lambda _t: None)
    def _close_popups(pts=()):
        '''关弹窗并记账；登录墙先 reload 复核，仍命中才停这一轮。

        抛错必须带命中原因（密码框 / 登录 iframe / 正文词），
        否则事后只看到「登录态失效」却不知道是哪一条触发的。
        '''

        login, why = popup.login_guard(target, _say)
        if login:
            result['login_reason'] = why
            if why.startswith('临时验证浮层'):
                result['verify_wall'] = why
                raise StopCycle(f'{result.get('room') or room.get('key')} 出现临时验证浮层（等待后仍未消失，命中：{why}），本轮停止采集')
            raise StopCycle(f'{result.get('room') or room.get('key')} 千川大屏出现登录/扫码验证墙（登录态失效，命中：{why}），本轮停止采集')
        got = popup.close_popups(target, points=pts, notes=_pop_notes, say=_say, skip_login_check=True)
        if got.get('closed'):
            result['popup_closed'] = result.get('popup_closed', 0) + got['closed']
        if got.get('unknown'):
            result['popup_unknown'] = got['unknown']
        if _pop_notes:
            result['popup_notes'] = list(_pop_notes)
        if got.get('login'):
            why2 = got.get('login_reason') or '未给原因'
            result['login_reason'] = why2
            raise StopCycle(f'{result.get('room') or room.get('key')} 千川大屏出现登录/扫码验证墙（登录态失效，命中：{why2}），本轮停止采集')
        return got

    deferred_shot = False
    if preraw is None:
        if shot_needed:
            if not refreshed:
                _click_refresh(target)
                time.sleep(4.0)
            _close_popups()
            raw = None
            deferred_shot = True
        else:
            raw = None
    else:
        raw = preraw
    img = Image.open(BytesIO(raw)).convert('RGB') if raw else None
    _close_popups()
    try:
        target.mouse.move(2, 2)
    except Exception:
        pass
    time.sleep(0.6)
    body = target.inner_text('body') or ''
    values = _dom_values(body)
    result['values'] = values
    if img is not None:
        result['size'] = list(img.size)
    try:
        page_w, page_h = (int(v) for v in target.evaluate('() => [innerWidth, innerHeight]'))
    except Exception:
        page_w = img.width if img is not None else 1920
        page_h = img.height if img is not None else 1080
    def _chart_cands(image):
        '''只 OCR 图表区域（KPI 下面那一大块），比整屏快，坐标再补回来。'''

        top = int(image.height * 0.28)
        band = image.crop((0, top, image.width, image.height))
        boxes = engine.recognize_boxes(band, detail=True)
        plain = [(t, cx, cy + top) for t, cx, cy, _l, _r in boxes]
        return auto_points.detect_hover(image, plain, image.width, image.height)

    def _rect_cands():
        '''优先用画布的 DOM 坐标算悬停点：不用 OCR，秒出。'''

        rects = _chart_rects(target)
        if not rects:
            return []
        x, y, w, h = max(rects, key=(lambda r: r[2] * r[3]))
        if w < 300 or h < 120:
            return []
        out = []
        for fx in (0.97, 0.9, 0.82):
            for fy in (0.35, 0.55, 0.75):
                out.append((int(x + w * fx), int(y + h * fy)))
        return out

    now = at_time or datetime.now()
    target_min = tip_target_minute(now)
    def _dom_probe(hx, hy):
        '''只读 DOM 的轻量探针：校准悬停点用，不截图（截图最费时间）。'''

        target.mouse.move(hx, hy)
        tip = {}
        for _ in range(6):
            time.sleep(0.25)
            tip = _dom_tip(target, hx, hy) or {}
            if tip.get('tip_range'):
                break
        return tip

    _calib = {'has_cost': None, 'point': None, 'slope': 0}
    def _cands_for(target_minute):
        '''按「提示框要停在哪一格」算悬停点，而不是拍脑袋给几个固定比例。

        提示框那一格 = 采集时刻往前 10 分钟（见 tooltip_parse）。先在图表
        两个位置各悬一次，读出各自是哪一格，就能算出「每格多少像素」，
        再反推目标格该点在哪 —— 通常一次就对准，最多再校正一次。
        '''

        rect = None
        rects = _chart_rects(target)
        if rects:
            rect = max(rects, key=(lambda r: r[2] * r[3]))
        if not rect or rect[2] < 300:
            if _rect_cands():
                if img is not None:
                    return _chart_cands(img)
            return []
        x0, y0, w, h = rect
        py = int(y0 + h * 0.55)
        probes = [(int(x0 + w * 0.92), py), (int(x0 + w * 0.8), py), (int(x0 + w * 0.45), py)]
        cells = []
        for px, _py in probes:
            tip = _dom_probe(px, _py)
            if tip and _calib['has_cost'] is None:
                _calib['has_cost'] = bool(tip.get('has_cost'))
                _calib['point'] = px, _py
            cell = tip_cell_minute(tip) if tip.get('tip_range') else None
            if cell is not None:
                cells.append((px, cell))
        out = []
        pair = None
        if len(cells) >= 2:
            x1, c1 = cells[0]
            for x2, c2 in cells[1:]:
                if c2 == c1:
                    continue
                pair = x1, c1, x2, c2
                break
        if pair:
            x1, c1, x2, c2 = pair
            span = _cell_offset(c2, c1)
            slope = (x1 - x2) / float(span) if span else 0
            if 0 < abs(slope) < 60:
                _calib['slope'] = slope
                delta = _cell_offset(c1, target_minute)
                x_t = x1 + delta * slope
                lo, hi = int(x0 + 8), int(x0 + w - 8)
                xt = int(min(max(x_t, lo), hi))
                out.extend([(xt, py), (int(min(max(x_t + slope, lo), hi)), py), (int(min(max(x_t - slope, lo), hi)), py)])
        out.extend(probes)
        return out

    def _hover_probe(hx, hy):
        '''悬停读提示框：DOM 优先，读不到才认字（只截鼠标附近这一小块）。

        探针本身不整屏截图 —— 悬停点要换好几处，每处都截就等于白等几张图；
        整点存档只在最后读数那个位置截一张（见下面 final_at）。
        '''

        hy = int(min(max(5, hy), page_h - 5))
        def _read(x, y, tries=6):
            target.mouse.move(x, y)
            got = None
            for _ in range(tries):
                time.sleep(0.25)
                got = _dom_tip(target, x, y)
                if not got:
                    continue
                if not got.get('cost_5min'):
                    continue
                if got.get('roi_5min'):
                    break
            return got

        tip = _read(hx, hy)
        if not (tip or {}).get('cost_5min'):
            for dy in (80, -80):
                ny = int(min(max(5, hy + dy), page_h - 5))
                got = _read(hx, ny, tries=4)
                if not (got or {}).get('cost_5min'):
                    continue
                tip, hy = got, ny
                break
        if tip is not None:
            return None, tip
        if not _chart_rects(target):
            return None, {}
        if _close_popups([(hx, hy)])['closed']:
            got = _read(hx, hy, tries=4)
            if (got or {}).get('cost_5min'):
                return None, got
        left, top = max(0, hx - 660), max(0, hy - 240)
        right, bottom = min(page_w, hx + 480), min(page_h, hy + 240)
        try:
            crop = Image.open(BytesIO(target.screenshot(clip={'x': left, 'y': top, 'width': right - left, 'height': bottom - top}))).convert('RGB')
        except Exception:
            return None, {}
        boxes = engine.recognize_boxes(crop, detail=True)
        text = _tooltip_text(boxes, hx - left, hy - top, rx=660, ry=240)
        tip = parse_tooltip(text)
        tip['source'] = 'ocr'
        return None, tip

    probe_cache = {}
    def _probe(hx, hy):
        key = int(hx), int(hy)
        if key in probe_cache:
            return probe_cache[key]
        result = _hover_probe(hx, hy)
        probe_cache[key] = result
        return result

    _t0 = time.time()
    cands = _cands_for(target_min)
    def _click_cost_legend(use_text=False):
        rect = None
        rects = _chart_rects(target)
        if rects:
            rect = max(rects, key=(lambda r: r[2] * r[3]))
        want = 'text' if use_text else 'dot'
        def _click_at(pt):
            target.mouse.click(int(pt[0]), int(pt[1]))
            time.sleep(0.5)
            return True

        try:
            pts = target.evaluate(_LEGEND_JS) or {}
        except Exception:
            pts = {}
        for name in ('dot', 'text'):
            pt = pts.get(name)
            if not pt:
                continue
            if rect:
                _LEGEND_OFF[name] = float(pt[0]) - rect[0], float(pt[1]) - rect[1]
        if pts.get(want):
            return _click_at(pts[want])
        if rect and _LEGEND_OFF.get(want):
            off = _LEGEND_OFF[want]
            return _click_at((rect[0] + off[0], rect[1] + off[1]))
        if pts.get('text'):
            return _click_at(pts['text'])
        try:
            if target.evaluate(_LEGEND_CLICK_JS):
                time.sleep(0.5)
                return True
        except Exception:
            pass
        try:
            loc = target.get_by_text('综合成本', exact=True)
            for i in range(min(loc.count(), 3)):
                item = loc.nth(i)
                try:
                    try:
                        if item.is_visible():
                            item.click(timeout=3000)
                            time.sleep(0.5)
                            return True
                    except Exception:
                        continue
                except Exception:
                    return False
        except Exception:
            pass
        return False

    result['cost_legend'] = 'already'
    _t_legend0 = time.time()
    if cands:
        has = _calib.get('has_cost')
        chk = _calib.get('point') or cands[0]
        if has is False:
            result['cost_legend'] = 'failed'
            for attempt in range(3):
                if not _click_cost_legend(use_text=attempt == 1):
                    break
                probe_cache.clear()
                if not _dom_probe(*chk).get('has_cost'):
                    continue
                result['cost_legend'] = 'toggled'
                result['cost_legend_tries'] = attempt + 1
                break
            if result['cost_legend'] == 'failed':
                time.sleep(1.0)
                probe_cache.clear()
                if _dom_probe(*chk).get('has_cost'):
                    result['cost_legend'] = 'toggled'
                    result['cost_legend_tries'] = 3
                else:
                    _LEGEND_OFF.clear()
    if result['cost_legend'] == 'toggled':
        time.sleep(0.3)
    if deferred_shot:
        try:
            target.mouse.move(2, 2)
        except Exception:
            pass
        time.sleep(0.5)
        raw = target.screenshot(full_page=True)
        img = Image.open(BytesIO(raw)).convert('RGB')
        result['size'] = list(img.size)
    fresh = None
    no_cost = None
    stale = None
    best = None
    target_at = None
    final_at = None
    _t_tip0 = time.time()
    tip_raw = None
    tip_full = None
    tip_cropped = False
    for cx, cy in cands[:6]:
        _shot, tip = _probe(cx, cy)
        cell0 = tip_cell_minute(tip) if tip else None
        if cell0 is not None and _cell_offset(cell0, target_min) == 0:
            target_at = target_at or [cx, cy]
        if not _tip_ok(tip):
            continue
        cost = _tip_cost(tip)
        if cost is None:
            no_cost = no_cost or {'tip': tip, 'at': [cx, cy]}
            continue
        if cost <= 0:
            fresh = fresh or {'tip': tip, 'at': [cx, cy]}
            continue
        cell = tip_cell_minute(tip)
        offset = _cell_offset(cell, target_min) if cell is not None else 99
        if abs(offset) > 6:
            stale = stale or {'tip': tip, 'offset': offset, 'at': [cx, cy]}
            continue
        if best is None or abs(offset) < best[0]:
            best = abs(offset), offset, tip, [cx, cy]
        if offset == 0:
            break
    if best:
        _abs, offset, tip, at = best
        slope = _calib.get('slope') or 0
        for _step in range(2):
            if offset == 0 or not slope:
                break
            nx = int(min(max(5, at[0] + offset * slope), page_w - 5))
            if abs(nx - at[0]) < 2:
                break
            _shot2, tip2 = _hover_probe(nx, at[1])
            if _tip_ok(tip2):
                if float(tip2.get('cost_5min') or 0) <= 0:
                    break
            cell2 = tip_cell_minute(tip2)
            off2 = _cell_offset(cell2, target_min) if cell2 is not None else 99
            if abs(off2) > abs(offset):
                break
            offset, tip, at = off2, tip2, [nx, at[1]]
        final_at = at
        result['tip'] = tip
        result['hourly_flow'] = round(float(tip.get('cost_5min') or 0) * 12, 2)
        result['tip_at'] = at
        result['tip_cell_offset'] = offset
        result['tip_source'] = tip.get('source') or 'ocr'
        if offset:
            cells = abs(offset) // 5
            result['tip_note'] = f'提示框停在 {tip.get('tip_range')}，期望 {target_min // 60:02d}:{target_min % 60:02d} 那格（偏 {abs(offset)} 分钟，约 {cells} 格）'
    elif fresh:
        for dx in (-60, -120, -180, -240, 120, 180, 240):
            px, py = fresh['at']
            at = min(max(5, px + dx), page_w - 5), py
            _shot, tip = _hover_probe(*at)
            try:
                cost = float(tip.get('cost_5min') or 0)
            except ValueError:
                cost = 0.0
            if not _tip_ok(tip):
                continue
            if not cost > 0:
                continue
            cell = tip_cell_minute(tip)
            offset = _cell_offset(cell, target_min) if cell is not None else 99
            if abs(offset) > 6:
                stale = stale or {'tip': tip, 'offset': offset, 'at': list(at)}
                continue
            result['tip'] = tip
            result['hourly_flow'] = round(cost * 12, 2)
            result['hourly_source'] = f'退 {-dx}px'
            result['tip_cell_offset'] = offset
            result['tip_source'] = tip.get('source') or 'ocr'
            final_at = list(at)
            break
        if not result.get('hourly_flow'):
            result['tip'] = fresh['tip']
            result['hourly_source'] = '未回填，flow 不可用'
            final_at = list(fresh['at'])
    if not result.get('hourly_flow'):
        if stale:
            px_st, py_st = stale.get('at') or cands[0]
            cell_st = tip_cell_minute(stale['tip'])
            slope = _calib.get('slope') or 0
            _rects0 = _chart_rects(target)
            rect0 = max(_rects0, key=(lambda r: r[2] * r[3])) if _rects0 else None
            lo_st = int(rect0[0] + 8) if rect0 else 5
            hi_st = int(rect0[0] + rect0[2] - 8) if rect0 else page_w - 5
            if cell_st is not None and not slope:
                rects = _chart_rects(target)
                rect = max(rects, key=(lambda r: r[2] * r[3])) if rects else None
                pairs = []
                if rect:
                    for fx in (0.02, 0.98, 0.35, 0.65):
                        qx = int(min(max(5, rect[0] + rect[2] * fx), page_w - 5))
                        if abs(qx - px_st) < 2:
                            continue
                        _sh, t2 = _hover_probe(qx, py_st)
                        c2 = tip_cell_minute(t2) if _tip_ok(t2) else None
                        if c2 is not None:
                            pairs.append((qx, c2))
                        if not len(pairs) >= 2:
                            continue
                        if pairs[0][1] != pairs[-1][1]:
                            break
                for i in range(len(pairs) - 1):
                    if pairs[i][1] == pairs[i + 1][1]:
                        continue
                    span = _cell_offset(pairs[i + 1][1], pairs[i][1])
                    if not span:
                        continue
                    per = (pairs[i][0] - pairs[i + 1][0]) / float(span)
                    if 0 < abs(per):
                        if not abs(per) < 60:
                            continue
                    slope = per
                    _calib['slope'] = per
                    break
            for _step in range(4):
                if cell_st is None or not slope:
                    break
                want = _cell_offset(cell_st, target_min)
                if want == 0:
                    break
                nx = int(min(max(lo_st, px_st + want * slope), hi_st))
                if abs(nx - px_st) < 2:
                    break
                _shot3, tip3 = _hover_probe(nx, py_st)
                cell3 = tip_cell_minute(tip3) if _tip_ok(tip3) else None
                if cell3 is None:
                    break
                if cell3 == cell_st:
                    break
                if cell3 != cell_st:
                    span = _cell_offset(cell_st, cell3)
                    if span:
                        per_cell = (nx - px_st) / float(span)
                        if 0 < abs(per_cell) < 60:
                            slope = per_cell
                            _calib['slope'] = per_cell
                px_st, cell_st = nx, cell3
                off3 = _cell_offset(cell3, target_min)
                if not abs(off3) <= 1:
                    continue
                if float(tip3.get('cost_5min') or 0) <= 0:
                    break
                result['tip'] = tip3
                result['hourly_flow'] = round(float(tip3.get('cost_5min') or 0) * 12, 2)
                result['hourly_source'] = '按格宽挪'
                result['tip_cell_offset'] = off3
                result['tip_source'] = tip3.get('source') or 'ocr'
                final_at = nx, py_st
                stale = None
                break
    if not result.get('hourly_flow'):
        if target_at:
            for wait_s in (5, 10):
                time.sleep(wait_s)
                try:
                    target.mouse.move(int(target_at[0] + 6), int(target_at[1]))
                except Exception:
                    pass
                time.sleep(0.2)
                _shot_w, tip_w = _hover_probe(*target_at)
                try:
                    cost_w = float((tip_w or {}).get('cost_5min') or 0)
                except ValueError:
                    cost_w = 0.0
                cell_w = tip_cell_minute(tip_w) if _tip_ok(tip_w) else None
                if not cost_w > 0:
                    continue
                if cell_w is None:
                    continue
                if _cell_offset(cell_w, target_min) != 0:
                    continue
                result['tip'] = tip_w
                result['hourly_flow'] = round(cost_w * 12, 2)
                result['hourly_source'] = '等回填后重读'
                result['tip_cell_offset'] = 0
                result['tip_source'] = tip_w.get('source') or 'ocr'
                final_at = list(target_at)
                break
    if not result.get('hourly_flow'):
        if no_cost and result.get('tip') is None:
            result['tip'] = no_cost['tip']
            result['tip_missing'] = ['cost_5min']
            result['tip_source'] = no_cost['tip'].get('source') or 'ocr'
            final_at = list(no_cost['at'])
            result['tip_error'] = '本轮提示框未展示消耗，流速未取到'
        elif target_at:
            if fresh:
                result['tip_error'] = '5分钟流速没采到：目标那一格等待回填超时（两次重读共 15 秒，页面仍显示消耗 0）'
            else:
                result['tip_error'] = '5分钟流速没采到：目标那一格等待回填超时（读数未通过校验，提示框可能还没画全）'
        elif stale:
            off = int(stale['offset'])
            cells = abs(off) // 5
            want = f'{target_min // 60:02d}:{target_min % 60:02d}'
            if off < 0:
                result['tip_error'] = f'5分钟流速没采到：提示框停在比目标更晚的一格（{abs(off)} 分钟 / {cells} 格之后，目标 {want}），不是旧场次'
            else:
                result['tip_error'] = f'5分钟流速没采到：提示框停在比目标更早的一格（偏 {abs(off)} 分钟 / {cells} 格，疑似旧场次）'
        else:
            result['tip_error'] = '5分钟流速没采到：' + ('提示框这一格还没回填' if result.get('tip') else '没读到提示框')
    shot_at = final_at
    if shot_at is None and cands:
        shot_at = cands[0]
    shot = None
    if shot_at is not None:
        try:
            target.mouse.move(int(shot_at[0]), int(shot_at[1]))
        except Exception:
            pass
        tip = result.get('tip') or {}
        bbox = tip.get('bbox')
        tipped = tip.get('source') != 'dom'
        if tip.get('source') == 'dom':
            for _ in range(6):
                time.sleep(0.2)
                got = _dom_tip(target, shot_at[0], shot_at[1])
                if not got:
                    continue
                bbox = got.get('bbox') or bbox
                tipped = True
                break
            else:
                time.sleep(0.35)
        try:
            shot = target.screenshot()
        except Exception:
            shot = None
        if shot is not None:
            tip_raw = _crop_tooltip(engine, shot, shot_at, bbox if tipped else None)
            tip_cropped = tip_raw is not shot
            if shot_needed:
                tip_full = shot
                raw = shot
    _t_sheet = time.time()
    sheet, note = _sheet_roi(room, datetime.now())
    result['timing'] = {'calib': round(_t_legend0 - _t0, 1), 'legend': round(_t_tip0 - _t_legend0, 1), 'tip': round(_t_sheet - _t_tip0, 1), 'sheet': round(time.time() - _t_sheet, 1)}
    result['sheet_note'] = note
    result['sheet_roi'] = {'单小时Roi': sheet.get('单小时Roi'), '单人总roi': sheet.get('单人总roi'), '时段': sheet.get('时段') or ''}
    result['report_line'] = _report_line(result.get('hourly_flow'), sheet.get('单小时Roi'), sheet.get('单人总roi'))
    shots = {}
    if not result.get('hourly_flow') and outdir is not None:
        if stamp:
            if shot is None:
                try:
                    shot = target.screenshot()
                except Exception:
                    shot = None
            if shot is not None:
                try:
                    outdir.mkdir(parents=True, exist_ok=True)
                    fail_path = outdir / f'{stamp}_流速失败_整屏.png'
                    fail_path.write_bytes(shot)
                    shots['流速失败'] = str(fail_path)
                except Exception as e:
                    result['shot_error'] = f'{type(e).__name__}: {e}'
    if tip_raw:
        if (tip_cropped or shot_needed) and outdir is not None and stamp:
            try:
                outdir.mkdir(parents=True, exist_ok=True)
                tip_path = outdir / f'{stamp}_提示框.png'
                tip_path.write_bytes(tip_raw)
                shots['提示框'] = str(tip_path)
            except Exception as e:
                result['shot_error'] = f'{type(e).__name__}: {e}'
    if not shots.get('提示框'):
        if result.get('tip') and outdir is not None and stamp:
            result.setdefault('shot_error', '提示框截图没生成（页面截图失败或提示框未画出）')
    if (hourly or save_shots) and raw is not None:
        tag = 'hourly' if hourly else 'room'
        day = OUT / f'{tag}_{datetime.now():%Y%m%d_%H%M%S}'
        day.mkdir(parents=True, exist_ok=True)
        (day / '01_大屏.png').write_bytes(raw)
        if result.get('tip'):
            (day / '03_提示框.txt').write_text(json.dumps(result['tip'], ensure_ascii=False), encoding='utf-8')
        if extra:
            mpage = None
            try:
                mpage = target.context.new_page()
                mpage.goto(target.url, wait_until='domcontentloaded', timeout=45000)
                time.sleep(1.5)
                path, steps = capture_material(mpage, day, say=_say)
                result['material'] = str(path) if path else ''
                result['material_steps'] = steps
                if not path:
                    fail = next((s for s in steps if '失败' in str(s)), '')
                    result['material_error'] = fail.replace('截图失败=', '') or '素材表现截图没有生成（原因未记录）'
            except Exception as e:
                result['material_error'] = f'{type(e).__name__}: {e}'
            if mpage is not None:
                try:
                    mpage.close()
                except Exception:
                    pass
        result['dir'] = str(day)
        if save_shots and outdir is not None and stamp:
            try:
                outdir.mkdir(parents=True, exist_ok=True)
                (outdir / f'{stamp}_千川.png').write_bytes(raw)
                shots['千川'] = str(outdir / f'{stamp}_千川.png')
                if tip_full:
                    (outdir / f'{stamp}_提示框_整屏.png').write_bytes(tip_full)
                material = result.get('material') or ''
                if material and Path(material).is_file():
                    target_png = outdir / f'{stamp}_素材表现.png'
                    shutil.copyfile(material, target_png)
                    shots['素材表现'] = str(target_png)
            except Exception as e:
                result['shot_error'] = f'{type(e).__name__}: {e}'
    result['shots'] = shots
    if getattr(args, 'no_writeback', False):
        result['writeback'] = '跳过（--no-writeback）'
        return result, target
    trig = 'hourly_end' if hourly else 'mid'
    result['writeback'] = writeback(room, values, datetime.now(), dry=getattr(args, 'writeback_dry', False), trigger=trig, expect_tick=nearest_report_tick(datetime.now()) if hourly else None)
    return result, target

def _room_name(body):
    for line in (body or '').splitlines():
        line = line.strip()
        if not line:
            continue
        if '直播间' in line:
            return line[:60]
    return ''

def _session_start(body):
    '''大屏上的「开播时间」—— 用来判断这一场是不是跨了零点。

    千川开放接口是「当日累计」，跨零点的场次它只从 0 点算，而大屏/罗盘是
    「场次累计」；过了零点还拿接口去比对只会制造假告警，所以这一天之后
    不再读接口，只认页面/截图。
    '''

    m = re.search('开播时间[:：]\\s*(\\d{4}-\\d{1,2}-\\d{1,2})\\s+(\\d{1,2}:\\d{2}(?::\\d{2})?)', body or '')
    if not m:
        return ''
    date, clock = m.group(1), m.group(2)
    try:
        y, mo, d = (int(x) for x in date.split('-'))
        hh, mm, *ss = (int(x) for x in clock.split(':'))
        return datetime(y, mo, d, hh, mm, ss[0] if ss else 0).strftime('%Y-%m-%d %H:%M:%S')
    except Exception:
        return ''

def _compass_writeback(items, rooms, args, trigger='mid'):
    '''罗盘只回填它有的三列：GMV / 退款金额 / 退款金额占比。

    trigger 跟同轮千川一致（hourly_end/mid），保证一次采集只落一段。
    '''

    if not isinstance(items, list):
        return
    by_key = {r['key']: r for r in rooms}
    for item in items:
        if item.get('ok'):
            room = by_key.get(item.get('room'))
            if room is not None:
                picked = {k: item[k] for k in ('pay_amount', 'refund_amount', 'refund_rate')
                     if item.get(k) is not None}
                if not picked:
                    continue
                if getattr(args, 'no_writeback', False):
                    item['writeback'] = '跳过（--no-writeback）'
                    continue
                item['writeback'] = writeback(room, picked, datetime.now(), dry=getattr(args, 'writeback_dry', False), from_compass=True, trigger=trigger, expect_tick=nearest_report_tick(datetime.now()) if trigger == 'hourly_end' else None)

def run_cycle(cfg, rooms, args):
    started = datetime.now()
    report = {'at': started.strftime('%Y-%m-%d %H:%M:%S'), 'rooms': []}
    if getattr(args, 'no_cleanup', False):
        report['retention_removed'] = '跳过（--no-cleanup）'
    else:
        removed = retention_cleanup(int(cfg.get('retention_days', 3)))
        if removed:
            report['retention_removed'] = removed
    hourly = started.minute < 15
    logger.info('开始一轮值守：%d 间，%s', len(rooms), '整点轮（带截图）' if hourly else '15 分钟轮')
    acc = ec_config.account(cfg, args.account)
    engine = OcrEngine()
    sessions = [] if getattr(args, 'no_compass', False) else _compass_sessions(cfg)
    live_ids = {}
    if sessions:
        by_key = {s.key: s for s in sessions}
        for room in rooms:
            sess = by_key.get(room.get('compass_key')) or sessions[0]
            page_c = compass.room_page(sess, room)
            if page_c is not None:
                lid = _live_id_of_page(page_c)
                if lid:
                    live_ids[room['key']] = lid
    for room in rooms:
        snap = api_snapshot(room, args.account)
        report.setdefault('api', {})[room['aavid']] = snap
        if not isinstance(snap, dict):
            continue
        events.record('api', mode='值守', room=room.get('key'), room_name=room.get('name') or '', ok=bool(snap.get('ok')), error=str(snap.get('error') or '')[:200])
    pw, ctx = launch(acc['profile'], headless=True)
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    try:
        target.close()
    finally:
        close(pw, ctx)
        try:
            page.goto(FANGZHOU_URL, wait_until='domcontentloaded', timeout=60000)
            _set_page_size(page)
            for _ in range(40):
                if page.locator('tr[data-rowindex]').count():
                    break
                time.sleep(1)
            if not page.locator('tr[data-rowindex]').count():
                raise StopCycle('方舟账户列表没出来（登录态可能失效）')
            hourly_dir = None
            if hourly:
                hourly_dir = OUT / f'hourly_{started:%Y%m%d_%H%M%S}'
                hourly_dir.mkdir(parents=True, exist_ok=True)
            for room in rooms:
                t0 = time.time()
                room_run = room
                lid = live_ids.get(room.get('key'))
                if lid:
                    room_run = dict(room, live_room_id=lid, qianchuan_url=_qc_url_with(room, lid))
                else:
                    result = {'room': room['key'], 'error': '罗盘没给出当前场次号（live_room_id），本轮不采千川（避免读到旧场次/空壳）', 'fatal': True}
                    result['seconds'] = round(time.time() - t0, 1)
                    report['rooms'].append(result)
                    events.record('room', mode='值守', room=room.get('key'), room_name=room.get('name') or '', ok=False, state='fail', values=0, error='没有当前场次号（live_room_id）')
                    continue
                try:
                    result, target = capture_room(page, room_run, engine, hourly, args, outdir=hourly_dir, hourly=hourly)
                except StopCycle:
                    raise
                except Exception as e:
                    result = {'room': room['key'], 'error': f'{type(e).__name__}: {e}'}
                    target = None
                result['seconds'] = round(time.time() - t0, 1)
                report['rooms'].append(result)
                ok = not result.get('error') and result.get('state', 'ok') == 'ok'
                if not ok:
                    logger.warning('房间采集失败 %s：%s', room.get('key'), str(result.get('error') or result.get('why') or '')[:300])
                events.record('room', mode='值守', room=room.get('key'), room_name=result.get('room_name') or room.get('name') or '', ok=ok, partial=bool(result.get('values')) and not ok, seconds=result['seconds'], state=result.get('state') or '', values=len(result.get('values') or {}), error=str(result.get('error') or result.get('why') or '')[:300])
                if target is not None:
                    pass
                time.sleep(random.uniform(3.0, 8.0))
                continue
        except Exception:
            pass
        finally:
            close(pw, ctx)
    items = None
    if getattr(args, 'no_compass', False):
        report['compass'] = '跳过（--no-compass）'
    elif hourly:
        if hourly_dir is not None:
            report['hourly_dir'] = str(hourly_dir)
        items = compass.capture_all(cfg, sessions, rooms, hourly_dir)
        report['compass'] = items
        _compass_writeback(items, rooms, args, trigger='hourly_end')
    else:
        if compass.has_pages(sessions, rooms):
            items = compass.read_all(cfg, sessions, rooms)
            report['compass_mode'] = '15 分钟复用常驻页面（每轮刷新两次）'
        else:
            items = compass.capture_all(cfg, sessions, rooms, None, shots=False)
            report['compass_mode'] = '首轮开大屏（无截图）'
        report['compass'] = items
        _compass_writeback(items, rooms, args)
    if isinstance(items, list):
        names = {r.get('key'): r.get('name') for r in rooms}
        for item in items:
            key = item.get('room')
            if not item.get('ok'):
                logger.warning('罗盘读数失败 %s：%s', names.get(key) or key, str(item.get('why') or '')[:200])
            events.record('compass', mode='值守', room=key, room_name=names.get(key) or key or '', ok=bool(item.get('ok')), values=1 if item.get('pay_amount') is not None else 0, error=str(item.get('why') or '')[:200])
    close(pw, ctx)
    return report

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--account', default='fangzhou_1')
    parser.add_argument('--rooms', nargs='*', default=[])
    parser.add_argument('--group', default='', help='按组采：组里配了哪几间就采哪几间')
    parser.add_argument('--once', action='store_true')
    parser.add_argument('--interval', type=int, default=900)
    parser.add_argument('--no-writeback', action='store_true', help='本轮不回填飞书（只采不发）')
    parser.add_argument('--writeback-dry', action='store_true', help='只检查飞书表头能不能对上，不写任何格子')
    parser.add_argument('--no-cleanup', action='store_true', help='本轮不删旧截图目录')
    parser.add_argument('--no-compass', action='store_true', help='本轮不碰罗盘（先把千川跑稳）')
    args = parser.parse_args()
    cfg = ec_config.load()
    if args.group:
        group = next((g for g in cfg.get('groups') or []
             if g.get('key') == args.group), None)
        if group is None:
            print(f'没有这个组：{args.group}')
            return 2
        keys = group.get('rooms') or []
        print(f'组：{group.get('name')}（{len(keys)} 间，排班表：{group.get('sheet_account') or '未配'}）')
    else:
        keys = args.rooms or [r['key'] for r in cfg.get('rooms') or []]
    rooms = [r for r in cfg.get('rooms') or [] if r['key'] in keys]
    if not rooms:
        print('没有要采的 room')
        return 2
    try:
        while True:
            try:
                report = run_cycle(cfg, rooms, args)
            except StopCycle as e:
                ALERT.write_text(f'{datetime.now():%Y-%m-%d %H:%M:%S} {e}\n', encoding='utf-8')
                logger.error('[停] %s（已写 %s）', e, ALERT)
                print(f'[停] {e}（已写 {ALERT}）')
                try:
                    pass
                finally:
                    compass_shutdown()
                return 1
            OUT.mkdir(parents=True, exist_ok=True)
            path = OUT / f'cycle_{datetime.now():%Y%m%d_%H%M%S}.json'
            path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
            for room in report['rooms']:
                print(f'  {room.get('room')}: {room.get('values') or room.get('error')}  {room.get('seconds')}s  {room.get('writeback', '')}')
            print(f'本轮完成：{path}')
            if args.once:
                compass_shutdown()
                return 0
            now = datetime.now()
            nxt = now.replace(second=0, microsecond=0) + timedelta(minutes=15 - now.minute % 15)
            wait = (nxt - datetime.now()).total_seconds() + random.uniform(15, 60)
            print(f'等 {wait / 60:.1f} 分钟后跑下一轮')
            time.sleep(max(30, wait))
    finally:
        compass_shutdown()

if __name__ == '__main__':
    sys.exit(main())
