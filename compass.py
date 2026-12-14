'''罗盘采集：一个登录态，按场次切店铺，从直播概览点「大屏」取数并截图。

常驻页面（2026-10-28）：
  整点把每间的大屏页开成独立标签页后一直留着，之后各轮次复用同一张页；
  每次读数前先连刷两次（refresh_screen）—— 大屏在后台标签页里不会自己
  更新，不刷就会一直读到上一批数字。整点截图也放在刷新之后。

为什么改了架构（2026-10-28 用户确认）：
  同一个号就能在护肤 / 官方旗舰店 / 美妆三个店之间切，不需要三个登录态。
  切换是平台的正常操作，不存在串店问题；真正要防的是「切没切成功」——
  所以每次截大屏前都读一次右上角店名，跟目标店对不上就停，绝不将就。

风控上必须守的几条：
  · 每轮最多一次，全天可访问（排班表里有凌晨段），每天有上限
  · 进入前随机等 15~60 秒，不对齐整点
  · 只读页面 + 截图，不点导出/下载，不走内部接口
  · 大屏从直播概览的「大屏」按钮进（跟真人操作一致），不做深链直跳
  · 登录墙/验证码 → 当天封盘，不自动重试

关程序时一定调 close_all()：浏览器要退干净，不能留后台 Chrome。
'''

import atexit
import json
import random
import re
import sys
import time
import urllib.parse
from datetime import datetime
from pathlib import Path
ROOT = Path(__file__).resolve().parent
WS = ROOT.parent
sys.path.insert(0, str(WS))
sys.path.insert(0, str(ROOT))
import ec_config
import popup
from browser import (PROFILE_ROOT, close as close_ctx, launch)
from log_setup import get_logger
from live_errors import StopCycle
logger = get_logger('compass')
OUT = ec_config.DATA / 'out'
STATE = OUT / 'compass_state.json'
WALL_WORDS = ('扫码登录', '请重新登录', '登录状态已过期', '登录后查看', '手机号登录', '验证码登录')
CAPTCHA_WORDS = ('请完成下列验证', '拖动滑块', '请拖动滑块', '验证后继续')
OK_WORDS = ('直播间用户支付金额', '直播间成交金额', '直播大屏')
DENY_WORDS = ('无权访问', '不支持访问直播大屏', '无权限访问')
BUSINESS = (0, 1440)
DAILY_CAP = 20
BLOCK_TTL = 1800
SHOP_MODAL = '#ecom-login-account-modal'
SHOP_TRIGGER_SELS = ('div[class*=userSection]', 'div[class*=userInfo]', 'div[class*=shopName]', 'div[class*=accountInfo]', 'div[class*=headerRight]')
SHOP_MODAL_SELS = SHOP_MODAL, '[class*=accountModal]', '[class*=account-modal]', '[class*=shopModal]', '[class*=shop-modal]'
VIEW_MENU_JS = "\n() => {\n  const norm = s => String(s || '').replace(/[\\s\\u3000]/g, '');\n  const vis = el => {\n    const st = getComputedStyle(el);\n    if (st.display === 'none' || st.visibility === 'hidden') return false;\n    if (Number(st.opacity) === 0) return false;\n    const r = el.getBoundingClientRect();\n    return r.width > 4 && r.height > 4 && r.bottom > 0 && r.top < innerHeight;\n  };\n  // 重试时先清掉上一轮的标记，别让 locator 命中已经收起来的旧节点\n  document.querySelectorAll('[data-trae-viewmenu]').forEach(\n    el => el.removeAttribute('data-trae-viewmenu'));\n  let best = null;\n  for (const el of document.querySelectorAll('body *')) {\n    if (!vis(el)) continue;\n    if (norm(el.textContent) !== '切换数据视角') continue;\n    const r = el.getBoundingClientRect();\n    const area = r.width * r.height;\n    if (!best || area < best.area) best = {el: el, r: r, area: area};\n  }\n  if (!best) return null;\n  best.el.setAttribute('data-trae-viewmenu', '1');\n  return {x: Math.round(best.r.left + best.r.width / 2),\n          y: Math.round(best.r.top + best.r.height / 2)};\n}"
SHOP_TRIGGER_JS = "\n(cur) => {\n  const norm = s => String(s || '').replace(/[\\s\\u3000]/g, '');\n  const vis = el => {\n    const st = getComputedStyle(el);\n    if (st.display === 'none' || st.visibility === 'hidden') return false;\n    if (Number(st.opacity) === 0) return false;\n    const r = el.getBoundingClientRect();\n    return r.width > 4 && r.height > 4;\n  };\n  const want = norm(cur);\n  const vw = innerWidth;\n  let best = null;\n  for (const el of document.querySelectorAll('body *')) {\n    if (!vis(el)) continue;\n    const r = el.getBoundingClientRect();\n    if (r.left < vw * 0.55 || r.top > 160) continue;\n    if (r.width > 500 || r.height > 100) continue;\n    const t = norm(el.textContent);\n    if (!t || t.length > 60) continue;\n    let score = 0;\n    if (want && t.includes(want)) score += 10;\n    else if (/旗舰|专营|专卖|店/.test(t)) score += 6;\n    else continue;\n    score += (r.left / vw) * 2 - r.top / 100;\n    if (!best || score > best.score) {\n      best = {el: el, r: r, score: score};\n    }\n  }\n  if (!best) return null;\n  best.el.setAttribute('data-trae-shoptrigger', '1');\n  return {x: Math.round(best.r.left), y: Math.round(best.r.top),\n          width: Math.round(best.r.width), height: Math.round(best.r.height)};\n}"
SHOP_MODAL_JS = "\n() => {\n  const norm = s => String(s || '').replace(/[\\s\\u3000]/g, '');\n  const vis = el => {\n    const st = getComputedStyle(el);\n    if (st.display === 'none' || st.visibility === 'hidden') return false;\n    if (Number(st.opacity) === 0) return false;\n    const r = el.getBoundingClientRect();\n    return r.width > 8 && r.height > 8 && r.bottom > 0 && r.top < innerHeight;\n  };\n  const old = document.querySelector('#ecom-login-account-modal');\n  if (old && vis(old)) {\n    old.setAttribute('data-trae-shopmodal', '1');\n    return true;\n  }\n  let best = null;\n  for (const el of document.querySelectorAll('body *')) {\n    if (!vis(el)) continue;\n    const st = getComputedStyle(el);\n    if (st.position !== 'fixed' && st.position !== 'absolute') continue;\n    const t = norm(el.innerText || el.textContent || '');\n    if (!t.includes('请选择店铺') || t.length > 3000) continue;\n    const r = el.getBoundingClientRect();\n    const area = r.width * r.height;\n    if (!best || area < best.area) best = {el: el, area: area};\n  }\n  if (!best) return false;\n  best.el.setAttribute('data-trae-shopmodal', '1');\n  return true;\n}"
SHOP_MODAL_SNAPSHOT_JS = '\n() => {\n  const norm = s => String(s || \'\').replace(/[\\s\\u3000]/g, \'\');\n  const vis = el => {\n    const st = getComputedStyle(el);\n    if (st.display === \'none\' || st.visibility === \'hidden\') return false;\n    if (Number(st.opacity) === 0) return false;\n    const r = el.getBoundingClientRect();\n    return r.width > 8 && r.height > 8 && r.bottom > 0 && r.top < innerHeight;\n  };\n  const titleOk = t => String(t || \'\').includes(\'请选择店铺\');\n  // ① 老弹窗：根节点高度是 0，is_visible 恒 false，只能看子节点有没有真画出来\n  const old = document.querySelector(\'#ecom-login-account-modal\');\n  if (old) {\n    for (const c of old.querySelectorAll(\'*\')) {\n      const r = c.getBoundingClientRect();\n      if (r.width > 100 && r.height > 16 && r.bottom > 0 && r.top < innerHeight) {\n        if (titleOk(old.textContent)) {\n          return [old.textContent || \'\', true, \'#ecom-login-account-modal\'];\n        }\n        break;\n      }\n    }\n  }\n  // ② 老选择器兜底：同样要求标题在、节点有尺寸\n  for (const sel of [\'[class*=accountModal]\', \'[class*=account-modal]\',\n                     \'[class*=shopModal]\', \'[class*=shop-modal]\']) {\n    for (const el of document.querySelectorAll(sel)) {\n      if (!vis(el) || !titleOk(el.textContent)) continue;\n      el.setAttribute(\'data-trae-shopmodal\', \'1\');\n      return [el.textContent || \'\', true, "[data-trae-shopmodal=\'1\']"];\n    }\n  }\n  // ③ 语义兜底：整页扫一次，取面积最小的可见浮层（账号下拉里也有这四个字）\n  let best = null;\n  for (const el of document.querySelectorAll(\'body *\')) {\n    if (!vis(el)) continue;\n    const st = getComputedStyle(el);\n    if (st.position !== \'fixed\' && st.position !== \'absolute\') continue;\n    const t = norm(el.innerText || el.textContent || \'\');\n    if (!titleOk(t) || t.length > 3000) continue;\n    const r = el.getBoundingClientRect();\n    const area = r.width * r.height;\n    if (!best || area < best.area) best = {el: el, area: area};\n  }\n  if (!best) return [\'\', false, \'\'];\n  best.el.setAttribute(\'data-trae-shopmodal\', \'1\');\n  return [best.el.textContent || \'\', true, "[data-trae-shopmodal=\'1\']"];\n}'
MODAL_SHOP_JS = "\n(el, target) => {\n  const norm = s => (s || '').replace(/[\\s\\u3000]/g, '').toLowerCase();\n  const leaves = Array.from(el.querySelectorAll('*')).filter(\n    n => !n.children.length && norm(n.textContent));\n  let hit = leaves.find(n => norm(n.textContent) === target);\n  if (!hit) {\n    hit = leaves.find(n => {\n      const t = norm(n.textContent);\n      return t.includes(target) && t.length <= target.length + 12;\n    });\n  }\n  if (!hit) return null;\n  const r = hit.getBoundingClientRect();\n  return {x: Math.round(r.x + r.width / 2), y: Math.round(r.y + r.height / 2)};\n}\n"
PAY_LABELS = ('直播间用户支付金额',)
REFUND_AMT_LABEL = '退款金额'
REFUND_LABELS = ('退款金额占比',)
REFRESH_GAP = 2.0

def _load(path, default):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except Exception:
        return default

def _save(path, data):
    OUT.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')

def _state():
    data = _load(STATE, {})
    today = datetime.now().strftime('%Y-%m-%d')
    if data.get('date') != today:
        data = {'date': today, 'count': 0, 'blocked': False, 'blocked_at': '', 'blocked_reason': ''}
        return data
    if data.get('blocked') and not data.get('blocked_evidence'):
        hist = list(data.get('history') or [])
        hist.append({'blocked_at': data.get('blocked_at', ''), 'reason': data.get('blocked_reason', ''), 'evidence': {}, 'unblocked_at': _now_text(), 'unblocked_by': 'legacy'})
        data['history'] = hist[-20:]
        data.update({'blocked': False, 'blocked_at': '', 'blocked_reason': '', 'blocked_evidence': {}, 'unblocked_at': _now_text(), 'unblocked_by': 'legacy'})
        _save(STATE, data)
    return data

def _now_text():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')

def _block_age(st):
    '''封盘已经过去多少秒；blocked_at 读不出来返回 None。'''

    try:
        t = datetime.strptime(str(st.get('blocked_at') or ''), '%Y-%m-%d %H:%M:%S')
    except ValueError:
        return
    return max(0, int((datetime.now() - t).total_seconds()))

def allowed_now():
    '''能不能访问：业务时段 + 当天没封盘 + 没超次数。返回 (bool, 原因)。

    封盘语义（2026-11-08 改）：
      · 封盘 30 分钟内：硬拦；
      · 超过 30 分钟：放行一次复核（真墙会重新写 blocked_at 和新证据）；
      · 用户重新登录 / 点「解除封盘」：clear_block() 立即清掉。
    '''

    now = datetime.now()
    minutes = now.hour * 60 + now.minute
    if not BUSINESS[0] <= minutes <= BUSINESS[1]:
        return False, f'不在业务时段（{BUSINESS[0] // 60}:{BUSINESS[0] % 60:02d}~{BUSINESS[1] // 60}:{BUSINESS[1] % 60:02d}）'
    st = _state()
    if st.get('blocked'):
        age = _block_age(st)
        if age is None or age >= BLOCK_TTL:
            clear_block('ttl')
            return True, f'封盘已过期（{(age or 0) // 60} 分钟前），本轮自动解除并复核'
        return False, f'今天已封盘：{st.get('blocked_reason')}'
    if st.get('count', 0) >= DAILY_CAP:
        return False, f'今天已访问 {st['count']} 次，达到上限 {DAILY_CAP}'
    return (True, '')

def _block_evidence(reason, page=None):
    '''落一份封盘证据：截图 + URL + 标题。截图失败也必须留 URL/标题。'''

    ev = {'reason': str(reason or ''), 'at': _now_text(), 'url': '', 'title': '', 'shot': ''}
    if page is None:
        return ev
    try:
        ev['url'] = str(getattr(page, 'url', '') or '')
    except Exception as e:
        logger.debug('封盘证据读取 URL 失败：%s', e)
    try:
        ev['title'] = str(page.title() or '')
    except Exception as e:
        logger.debug('封盘证据读取标题失败：%s', e)
    try:
        OUT.mkdir(parents=True, exist_ok=True)
        shot = OUT / ('blocked_' + datetime.now().strftime('%Y%m%d_%H%M%S') + '.png')
        page.screenshot(path=str(shot))
        ev['shot'] = str(shot)
    except Exception as e:
        logger.warning('封盘证据截图失败（仅保留 URL/标题）：%s', e)
    return ev

def _mark_blocked(reason, page=None):
    st = _state()
    ev = _block_evidence(reason, page)
    st.update({'blocked': True, 'blocked_at': ev['at'], 'blocked_reason': reason, 'blocked_evidence': ev})
    _save(STATE, st)
    return ev

def clear_block(by='user'):
    '''解除今天的封盘。用户重新登录 / 点「解除封盘」时调用。

    老的封盘记录不删，追加进 history（原因、证据、时刻、谁解除的），
    方便下次回看"是不是又被误判锁了一整天"。返回是否真的清掉了。
    '''

    st = _state()
    if not st.get('blocked'):
        return False
    hist = list(st.get('history') or [])
    hist.append({'blocked_at': st.get('blocked_at', ''), 'reason': st.get('blocked_reason', ''), 'evidence': st.get('blocked_evidence') or {}, 'unblocked_at': _now_text(), 'unblocked_by': str(by or 'user')})
    st['history'] = hist[-20:]
    st.update({'blocked': False, 'blocked_at': '', 'blocked_reason': '', 'blocked_evidence': {}, 'unblocked_at': _now_text(), 'unblocked_by': str(by or 'user')})
    _save(STATE, st)
    return True

def block_state():
    '''给接口/前端看的封盘状态（含原因、证据、是否过期）。'''

    st = _state()
    age = _block_age(st)
    ev = st.get('blocked_evidence') or {}
    blocked = bool(st.get('blocked'))
    return {'blocked': blocked, 'blocked_at': st.get('blocked_at', ''), 'blocked_reason': st.get('blocked_reason', ''), 'evidence': {'url': ev.get('url', ''), 'title': ev.get('title', ''), 'shot': ev.get('shot', '')}, 'blocked_minutes': age // 60 if age is not None else None, 'expired': bool(blocked and age is not None and age >= BLOCK_TTL), 'count': int(st.get('count', 0) or 0), 'unblocked_at': st.get('unblocked_at', ''), 'unblocked_by': st.get('unblocked_by', '')}

def _bump_count():
    st = _state()
    st['count'] = int(st.get('count', 0)) + 1
    st['last'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    _save(STATE, st)
    return st['count']

def shop_of_store(cfg, store_key):
    '''店铺 key → 罗盘右上角显示的店名。'''

    for item in cfg.get('stores') or []:
        if item.get('key') != store_key:
            continue
        return item.get('compass_shop') or item.get('name') or ''
    return ''

_UNIT_MULT = {'万': 10000.0, '亿': 100000000.0, '千': 1000.0}
_UNIT_ONLY = {'元', '(元)', '（元）', '¥', '％', '￥', '$', '%'}
_LABEL_TAIL_RE = re.compile('^[（(]?[元个次人件%％][）)]?$')
_PLACEHOLDER_VALUES = {'—', '无', '－', '——', '暂无', '暂无数据', '--', '…', '-'}

def _clean_line(text):
    return (text or '').replace('　', ' ').strip()

def _number_from(text, percent=False):
    '''从一段文本里抠一个数；percent=True 时只认带 % 的百分数。

    返回去掉 % / 换算万、亿之后的 float；认不到返回 None。
    '''

    s = _clean_line(text).replace('￥', '').replace('¥', '').replace('$', '').replace(' ', '').replace('，', ',')
    if percent:
        m = re.search('[-+]?\\d+(?:\\.\\d+)?[%％]', s)
        if not m:
            return
        return float(m.group(0).replace('%', '').replace('％', ''))
    if re.search('[%％]', s) and not re.search('[￥¥$]|万|亿|千|元', s):
        return
    m = re.search('[-+]?\\d[\\d,]*(?:\\.\\d+)?(?:万|亿|千)?', s)
    if not m:
        return
    tok = m.group(0).replace(',', '')
    mult = 1.0
    for unit, k in _UNIT_MULT.items():
        if not tok.endswith(unit):
            continue
        tok = tok[:-len(unit)]
        mult = k
        break
    try:
        return round(float(tok) * mult, 2)
    except ValueError:
        return

def _value_after(lines, idx, percent=False):
    '''标签在第 idx 行；往后取数值（支持单位行、拆开的小数/百分号）。'''

    n = len(lines)
    for j in range(idx + 1, min(idx + 6, n)):
        raw = _clean_line(lines[j])
        if not raw:
            continue
        plain = raw.replace(' ', '')
        if plain in _UNIT_ONLY:
            continue
        if not re.search('\\d', raw):
            if any(('一' <= ch <= '鿿' for ch in raw)):
                return
            continue
        parts = [raw]
        k = j + 1
        while k < min(j + 4, n):
            nxt = _clean_line(lines[k]).replace(' ', '')
            if re.fullmatch('[.,]\\d+', nxt):
                parts[-1] = parts[-1].rstrip(',.') + nxt.replace('，', '.')
                k += 1
                continue
            if nxt in ('%', '％') and percent:
                parts[-1] = parts[-1] + '%'
                k += 1
                continue
            if nxt not in _UNIT_MULT:
                break
            parts[-1] = parts[-1] + nxt
            k += 1
        val = _number_from(''.join(parts), percent=percent)
        if val is None:
            continue
        return val

def _label_hit(plain, lbl, exact):
    '''这一行是不是那个标签（exact 时还要求整词，允许挂一个单位后缀）。'''

    if exact:
        return plain == lbl or plain.startswith(lbl) and _LABEL_TAIL_RE.match(plain[len(lbl):])
    return lbl in plain

def _metric_value(body, labels, percent=False, exact=False, exclude=()):
    '''按标签取一个指标值。

    exact=True 时标签必须整行等于 labels（允许后面挂「(元)」这类单位），
    用来防「退款金额」撞上「退款金额占比」；exclude 里的词一律跳过。
    '''

    labels = tuple(labels)
    lines = [_clean_line(x) for x in (body or '').splitlines()]
    lines = [x for x in lines if x]
    for i, line in enumerate(lines):
        plain = line.replace(' ', '')
        for lbl in labels:
            if _label_hit(plain, lbl, exact):
                if any((ex in plain for ex in exclude)):
                    continue
                tail = plain.split(lbl, 1)[1].lstrip(':：')
                if tail and re.search('\\d', tail):
                    val = _number_from(tail, percent=percent)
                    if val is not None:
                        return val
                val = _value_after(lines, i, percent=percent)
                if val is None:
                    continue
                return val

def _metric_empty(body, labels, exact=False, exclude=()):
    '''标签在页面上、但值是「-」这类占位符时返回 True。

    必须和「标签找不到」分开：标签找不到才是大屏改版/指标被轮换，要报错；
    占位符只说明这项本场还没发生（新场次没有退款），按 0 记就行。
    '''

    labels = tuple(labels)
    lines = [_clean_line(x) for x in (body or '').splitlines()]
    lines = [x for x in lines if x]
    for i, line in enumerate(lines):
        plain = line.replace(' ', '')
        for lbl in labels:
            if _label_hit(plain, lbl, exact):
                if any((ex in plain for ex in exclude)):
                    continue
                tail = plain.split(lbl, 1)[1].lstrip(':：')
                if tail and re.search('\\d', tail):
                    return False
                for j in range(i + 1, min(i + 6, len(lines))):
                    raw = _clean_line(lines[j]).replace(' ', '')
                    if not raw or raw in _UNIT_ONLY:
                        continue
                    return raw in _PLACEHOLDER_VALUES
                return False
    return False

def _num_after(body, labels):
    '''标签下一行（最多 5 行内）第一个数。金额用（支持万/亿）。'''

    return _metric_value(body, labels, percent=False)

def _percent_after(body, labels):
    '''标签后的百分数，原样带 % 返回（表那边会自己换算成小数）。'''

    val = _metric_value(body, labels, percent=True)
    if val is not None:
        return f'{val:g}%'

def _num_exact(body, label):
    '''标签必须整行等于 label（「退款金额」不能撞上「退款金额占比」）。'''

    return _metric_value(body, (label,), percent=False, exact=True, exclude=('占比', '率'))

KPI_VALUE_JS = "\n(arg) => {\n  const norm = s => String(s || '').replace(/[\\s\\u3000]/g, '');\n  const vis = el => {\n    const st = getComputedStyle(el);\n    if (st.display === 'none' || st.visibility === 'hidden') return false;\n    if (Number(st.opacity) === 0) return false;\n    const r = el.getBoundingClientRect();\n    return r.width > 4 && r.height > 4;\n  };\n  const leaves = Array.from(document.querySelectorAll('body *')).filter(\n    el => !el.children.length && vis(el) && norm(el.textContent));\n  const exactTail = /^[（(]?[元个次人件%％][）)]?$/;\n  const out = {};\n  for (const key of arg.keys) {\n    const spec = arg.labels[key] || {};\n    const words = spec.words || [];\n    const exclude = spec.exclude || [];\n    let lab = null;\n    for (const el of leaves) {\n      const t = norm(el.textContent);\n      if (!t || exclude.some(x => t.includes(x))) continue;\n      const hit = words.some(w => {\n        if (t === w) return true;\n        if (!spec.exact) return t.includes(w);\n        return t.startsWith(w) && exactTail.test(t.slice(w.length));\n      });\n      if (!hit) continue;\n      const r = el.getBoundingClientRect();\n      if (r.top > innerHeight * 0.45) continue;\n      lab = el;\n      break;\n    }\n    if (!lab) continue;\n    let rest = '';\n    let box = lab;\n    for (let i = 0; i < 4 && box.parentElement; i++) {\n      box = box.parentElement;\n      const r = box.getBoundingClientRect();\n      if (r.width > 480 || r.height > 150) break;\n      let t = '';\n      try { t = box.innerText || box.textContent || ''; } catch (e) { t = ''; }\n      const labText = norm(lab.textContent);\n      rest = norm(t).split(labText).join('');\n      if (/\\d/.test(rest)) break;\n      rest = '';\n    }\n    if (!rest) {\n      const lr = lab.getBoundingClientRect();\n      let best = null;\n      for (const n of leaves) {\n        if (n === lab || lab.contains(n) || n.contains(lab)) continue;\n        if (!/\\d/.test(n.textContent)) continue;\n        const nr = n.getBoundingClientRect();\n        if (nr.top < lr.bottom - 6 || nr.top > lr.bottom + 90) continue;\n        const cx = nr.left + nr.width / 2;\n        const lcx = lr.left + lr.width / 2;\n        if (Math.abs(cx - lcx) > 100) continue;\n        const score = Math.abs(cx - lcx) + Math.abs(nr.top - lr.bottom);\n        if (!best || score < best.score) best = {t: n.textContent, score: score};\n      }\n      if (best) rest = best.t;\n    }\n    if (rest) out[key] = rest;\n  }\n  return out;\n}"
_NUM_TOKEN_RE = re.compile('[￥¥$]?\\s*[-+]?\\d[\\d,，]*(?:\\.\\d+)?\\s*(?:万|亿|千)?\\s*(?:%|％)?')
_KPI_SPECS = {'pay_amount': {'words': ['直播间用户支付金额'], 'exclude': [], 'percent': False}, 'refund_amount': {'words': ['退款金额'], 'exclude': ['占比', '率'], 'exact': True, 'percent': False}, 'refund_rate': {'words': ['退款金额占比'], 'exclude': [], 'percent': True}}

def _dom_metrics(page):
    '''正文按行认不到时，用 DOM 结构兜底读罗盘顶部 KPI。

    只接受「标签所在的小卡片里恰好一个数字 token」，多 token（整行/整卡
    拍平）一律丢弃，宁可缺项也不写错数。
    '''

    try:
        pass
    except Exception:
        return {}
    try:
        raw = page.evaluate(KPI_VALUE_JS, {'keys': list(_KPI_SPECS), 'labels': {k: {kk: vv for kk, vv in v.items()
             if kk != 'percent'} for k, v in _KPI_SPECS.items()}})
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    out = {}
    for key, spec in _KPI_SPECS.items():
        text = raw.get(key) or ''
        tokens = [m.group(0) for m in _NUM_TOKEN_RE.finditer(text)
             if re.search('\\d', m.group(0))]
        if len(tokens) != 1:
            continue
        val = _number_from(tokens[0], percent=spec['percent'])
        if val is not None:
            out[key] = val
    return out

class Session:
    '''一个罗盘登录 = 一个浏览器 + 一个标签页。'''

    def __init__(self, account, profile):
        self.key = account['key']
        self.label = account.get('label') or self.key
        self.url = account.get('entry_url') or account.get('login_url')
        self.profile = profile
        self.pw = self.ctx = self.page = None
        self.room_pages = {}
        self.page_shops = {}
        self.shop = ''

    def open(self, url=None):
        target = url or self.url
        if self.ctx is None:
            self.pw, self.ctx = launch(self.profile, headless=True)
            self.page = self.ctx.pages[0] if self.ctx.pages else self.ctx.new_page()
            _register(self)
            self.page.goto(target, wait_until='domcontentloaded', timeout=60000)
        else:
            self.page.goto(target, wait_until='domcontentloaded', timeout=60000)
        time.sleep(4)
        return self

    def body(self):
        try:
            return self.page.inner_text('body') or ''
        except Exception:
            return ''

    def close(self):
        if self.pw is not None and self.ctx is not None:
            try:
                close_ctx(self.pw, self.ctx)
            except Exception:
                pass
        self.pw = self.ctx = self.page = None
        self.room_pages.clear()
        self.page_shops.clear()


def open_all(cfg):
    '''按配置建 Session（不启动浏览器，等真正要取数时再开）。'''

    return [Session(acc, acc.get('profile') or acc['key']) for acc in cfg.get('compass_accounts') or []]

_OPEN = []

def _register(session):
    if session not in _OPEN:
        _OPEN.append(session)

def _close_registered():
    '''进程退出兜底：把还开着的浏览器都关掉，不留后台 Chrome。'''

    for s in list(_OPEN):
        try:
            s.close()
        except Exception:
            continue
    _OPEN.clear()

atexit.register(_close_registered)

def current_shop(session):
    '''右上角显示的店名。这是判断「切没切成功」的唯一依据。'''

    try:
        return session.page.locator('div[class*=userSection]').first.inner_text().strip()
    except Exception:
        return ''

def _norm(s):
    '''店名比对用：去掉空白、统一小写。

    配置里写的是「示例品牌 官方旗舰店」，罗盘弹窗里可能是
    「示例品牌官方旗舰店」——差一个空格，精确匹配就会切店失败。
    '''

    return re.sub('[\\s\\u3000]', '', s or '').lower()

def _human_move(page, x, y):
    '''把鼠标分段挪到 (x, y)，停下再按。

    风控的行为模型看 mousemove 有没有轨迹：locator.click()/mouse.click()
    都是一个点直接落在按钮上，一眼是脚本。这里从页面左上方随机起点分
    15~25 步挪过去，停 0.2~0.5 秒再点。事件走 CDP 派发给页面，
    是浏览器内部的合成鼠标，不会动系统光标、不抢桌面焦点。
    '''

    try:
        page.mouse.move(random.randint(40, 220), random.randint(30, 160))
        page.mouse.move(int(x), int(y), steps=random.randint(15, 25))
        time.sleep(random.uniform(0.2, 0.5))
        return True
    except Exception:
        return False

def _human_click_xy(page, x, y):
    '''走轨迹点坐标；挪不动就返回 False，由调用方退回落点击。'''

    if not _human_move(page, x, y):
        return False
    try:
        page.mouse.click(int(x), int(y))
        time.sleep(random.uniform(0.1, 0.25))
        return True
    except Exception:
        return False

def _overview(session):
    '''确保当前在直播概览页（店铺切换只在这里做）。

    只看「包含 /shop/live-overview」不够：点开某间大屏后 URL 仍然带这一段，
    但页面已经不是概览页，右上角店名菜单也没了；切店前必须退回概览根路径。
    '''

    if session.page is None:
        session.open()
        return
    page_path = (session.page.url or '').split('?', 1)[0].split('#', 1)[0].rstrip('/')
    target_path = (session.url or '').split('?', 1)[0].split('#', 1)[0].rstrip('/')
    if page_path != target_path:
        session.open(session.url)
        return
    has_entry = True
    for _ in range(3):
        try:
            has_entry = session.page.locator('div[class*=userSection]').count() > 0
        except Exception:
            has_entry = True
        if has_entry:
            break
        time.sleep(0.7)
    if not has_entry:
        session.open(session.url)

def _on_overview(session):
    '''当前页路径是不是账号入口那个直播概览路径（/shop/live-overview）。'''

    try:
        cur = (session.page.url or '').split('?', 1)[0].split('#', 1)[0].rstrip('/')
        want = (session.url or '').split('?', 1)[0].split('#', 1)[0].rstrip('/')
        return cur == want
    except Exception:
        return False

def _shop_trigger_box(page, session):
    '''右上角店名入口的 bbox；老类名找不到再按右上角语义兜底。

    返回 {x,y,width,height} 或 None。不直接用 _human_move：它的起点在
    页面左上角，划过来会把「悬停才显示」的菜单提前收掉。
    '''

    for sel in SHOP_TRIGGER_SELS:
        try:
            loc = page.locator(sel)
            if loc.count():
                box = loc.first.bounding_box()
                if box and box['width'] > 10 and box['height'] > 6:
                    return box
        except Exception as e:
            logger.debug('店名入口选择器探测失败 sel=%s: %s', sel, e)
            continue
    try:
        pos = page.evaluate(SHOP_TRIGGER_JS, current_shop(session))
    except Exception as e:
        logger.debug('店名入口 JS 定位失败：%s', e)
        pos = None
    return pos or None

def _wait_view_menu(page, timeout=2.5):
    '''等「切换数据视角」菜单项可见并标记，返回中心坐标；超时 None。'''

    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            pos = page.evaluate(VIEW_MENU_JS)
        except Exception:
            pos = None
        if pos:
            return pos
        time.sleep(0.25)

MENU_TEXT_JS = "\n() => {\n  for (const el of document.querySelectorAll('[class*=ecom-dropdown]')) {\n    const st = getComputedStyle(el);\n    if (st.display === 'none' || st.visibility === 'hidden') continue;\n    if (Number(st.opacity) === 0) continue;\n    const r = el.getBoundingClientRect();\n    if (r.width < 100 || r.height < 40) continue;\n    const t = (el.innerText || '').replace(/[\\s\\u3000]+/g, ' ').trim();\n    if (t) return t.slice(0, 200);\n  }\n  return '';\n}"

def _menu_identity(text):
    '''右上角菜单文字 → 登录身份：master / sub / unknown（纯函数，便于回归）。

    正常主账号菜单里有「切换数据视角」；2026-11-13 取证到的子账号菜单只有
    「店名 / 申请组织权限 / 退出登录」，罗盘不给它下发切换入口。
    '''

    text = str(text or '')
    if not text:
        return 'unknown'
    if '切换数据视角' in text:
        return 'master'
    if '退出登录' in text or '申请组织权限' in text:
        return 'sub'
    return 'unknown'

def _menu_permission_hint(page):
    '''菜单已展开但没有「切换数据视角」时，判断是不是账号权限问题。

    2026-11-13 取证：罗盘右上角菜单正常展开（触发器带 ecom-dropdown-open、
    浮层 288×113），但内容只有「店名 / 申请组织权限 / 退出登录」——
    这个登录态是子账号（get_login_info 返回 is_master=false），
    罗盘不给它下发「切换数据视角」。以前这种情况被误报成「菜单打不开」，
    白白在悬停/点击/时序上试了几十次。返回非空字符串就说明是权限问题。
    '''

    try:
        text = page.evaluate(MENU_TEXT_JS) or ''
    except Exception:
        return ''
    if _menu_identity(text) != 'sub':
        return ''
    return f'右上角菜单已展开，但里面没有「切换数据视角」（当前菜单只有：{text}）。当前登录的是子账号，罗盘不提供切换店铺入口；可用扫码时保存的主账号登录态自动恢复，恢复不了请用主账号重新扫码登录后再采集'

MASTER_RESTORE_GAP = 180
BACKUP_REFRESH_GAP = 21600

def _storage_backup_path(profile):
    '''扫码登录时保存的主账号登录态备份（与 login.py 的 _save_backup 同一路径）。'''

    return PROFILE_ROOT / f'{profile}_storage.json'

def _refresh_storage_backup(session):
    '''确认当前是主账号时刷新登录态备份（6 小时内只写一次）。

    为什么要写：login.py 只在扫码那一刻存备份，之后平台若把身份换成子账号，
    备份越新越可能还带着可用的主账号会话。失败只记日志，不影响采集。
    '''

    now = time.time()
    if now - getattr(session, 'backup_at', 0) < BACKUP_REFRESH_GAP:
        return
    session.backup_at = now
    path = _storage_backup_path(session.profile)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        session.ctx.storage_state(path=str(path))
        logger.info('罗盘主账号登录态备份已刷新：%s', path)
        return
    except Exception as e:
        logger.warning('刷新罗盘登录态备份失败：%s: %s', type(e).__name__, e)

def _menu_text_after_hover(page, session, wait=1.2):
    '''悬停右上角店名入口，返回展开后的菜单文字；没展开返回空串。

    只悬停不点击：点击入口有概率把页面点进 /login（2026-11-08 16:48 实锤），
    复核身份不值得冒这个险。
    '''

    try:
        box = _shop_trigger_box(page, session)
        if not box:
            return ''
        cx = box['x'] + box['width'] / 2
        cy = box['y'] + box['height'] / 2
        page.mouse.move(20, 20)
        page.mouse.move(cx, cy, steps=6)
        time.sleep(wait)
        return str(page.evaluate(MENU_TEXT_JS) or '')
    except Exception:
        return ''

def _restore_master_login(session, say=None):
    '''罗盘身份掉成子账号时，用扫码时保存的主账号登录态恢复一次。

    login.py 扫码成功后会把主账号 ctx.storage_state() 存到
    app_data/profiles/<profile>_storage.json，但以前没有任何地方用回来；
    切店之后平台把身份换成店铺子账号，就再也切不了店。这里把 cookie 和
    localStorage 回灌进去、重开概览，再复核菜单里有没有「切换数据视角」。

    返回 True 表示已恢复并通过复核；False 表示没恢复（调用方抛明确错误）。
    同一会话 MASTER_RESTORE_GAP 秒内只试一次，避免反复整页重载。
    '''

    say = say or (lambda _t: None)
    now = time.time()
    if now - getattr(session, 'master_restore_at', 0) < MASTER_RESTORE_GAP:
        return False
    session.master_restore_at = now
    path = _storage_backup_path(session.profile)
    if not path.is_file():
        say(f'罗盘：没有主账号登录态备份（{path.name}），请用主账号重新扫码登录')
        return False
    try:
        state = json.loads(path.read_text(encoding='utf-8'))
    except Exception as e:
        say(f'罗盘：主账号登录态备份读不了 {type(e).__name__}: {e}；请用主账号重新扫码登录')
        return False
    cookies = [c for c in state.get('cookies') or []
         if isinstance(c, dict)]
    if not cookies:
        say('罗盘：主账号登录态备份里没有 cookie，请用主账号重新扫码登录')
        return False
    try:
        session.ctx.clear_cookies()
        session.ctx.add_cookies(cookies)
    except Exception as e:
        say(f'罗盘：回灌主账号 cookie 失败 {type(e).__name__}: {e}；请用主账号重新扫码登录')
        return False
    page = session.page
    for origin in state.get('origins') or []:
        url = str(origin.get('origin') or '')
        items = origin.get('localStorage') or []
        if not url or not items:
            continue
        try:
            page.goto(url, wait_until='domcontentloaded', timeout=30000)
            page.evaluate('(items) => { for (const it of items) { try { localStorage.setItem(it.name, it.value); } catch (e) {} } }', items)
        except Exception as e:
            logger.debug('回灌 localStorage 失败 %s: %s', url, e)
            continue
    try:
        page.goto(session.url, wait_until='domcontentloaded', timeout=60000)
        time.sleep(4)
    except Exception as e:
        say(f'罗盘：恢复后打开概览失败 {type(e).__name__}: {e}')
        return False
    text = _menu_text_after_hover(page, session)
    if _menu_identity(text) == 'master':
        say('罗盘：已用备份恢复主账号登录态（复核到「切换数据视角」）')
        logger.warning('罗盘身份掉成子账号，已用登录态备份恢复成功')
        return True
    say('罗盘：回灌主账号登录态后仍没看到「切换数据视角」' + (f'（当前菜单：{text}）' if text else '（菜单没展开，无法确认）') + '，请用主账号重新扫码登录')
    logger.error('罗盘身份恢复失败：菜单=%s', text or '-')
    return False

def _click_view_menu(page, pos):
    '''点「切换数据视角」：优先元素点击，坐标点击兜底。

    坐标点击在菜单展开动画/React 重渲染时会落到别的行上（2026-11-25
    17:07/17:08 连续 4 次「菜单点开了但弹窗未渲染」就是点空）。改成
    locator 点击后 Playwright 会等元素稳定、自动滚动到可点位置。
    '''

    try:
        loc = page.locator('[data-trae-viewmenu="1"]').first
        if loc.count():
            loc.click(timeout=3000)
            return
    except Exception:
        pass
    try:
        page.mouse.move(pos['x'], pos['y'], steps=8)
        time.sleep(random.uniform(0.15, 0.3))
        page.mouse.click(pos['x'], pos['y'])
    except Exception as e:
        raise RuntimeError(f'点「切换数据视角」失败：{type(e).__name__}: {e}')

def _open_view_menu(page, session, say=None, click_fallback=True):
    '''打开右上角店名菜单并点「切换数据视角」；失败抛带原因的 RuntimeError。

    click_fallback=False 时只走「悬停展开」，不再点店名入口：重试路径上
    连点入口本身可能把页面点走（2026-11-08 16:48 / 18:38 两次点进 /login）。
    '''

    say = say or (lambda _t: None)
    deadline = time.time() + 10
    box = None
    while time.time() < deadline:
        box = _shop_trigger_box(page, session)
        if box:
            break
        time.sleep(0.6)
    if not box:
        raise RuntimeError('右上角没找到店名入口')
    cx = box['x'] + box['width'] / 2
    cy = box['y'] + box['height'] / 2
    try:
        page.mouse.move(cx, cy, steps=6)
        time.sleep(0.4)
    except Exception:
        pass
    pos = _wait_view_menu(page, 2.0)
    if not pos:
        if click_fallback:
            try:
                page.mouse.click(cx, cy)
                time.sleep(0.4)
            except Exception:
                pass
            pos = _wait_view_menu(page, 3.0)
    if not pos:
        try:
            info = _wait_overview_ready(page, timeout=3)
        except Exception:
            info = None
        if info is not None and info.get('stable'):
            try:
                page.mouse.move(20, 20)
            except Exception:
                pass
            time.sleep(0.4)
            try:
                page.mouse.move(cx, cy, steps=6)
                time.sleep(0.4)
            except Exception:
                pass
            pos = _wait_view_menu(page, 2.5)
            if not pos:
                if click_fallback:
                    try:
                        page.mouse.click(cx, cy)
                        time.sleep(0.4)
                    except Exception:
                        pass
                    pos = _wait_view_menu(page, 3.0)
    if not pos:
        try:
            page.mouse.move(20, 20)
            time.sleep(0.3)
            page.mouse.move(cx, cy, steps=6)
            time.sleep(1.2)
        except Exception:
            pass
        hint = _menu_permission_hint(page)
        if hint:
            say(hint)
            if _restore_master_login(session, say):
                return _open_view_menu(page, session, say, click_fallback=click_fallback)
            raise RuntimeError(hint)
        raise RuntimeError('「切换数据视角」没出来')
    _refresh_storage_backup(session)
    _click_view_menu(page, pos)
    say('罗盘：已点开「切换数据视角」菜单')

SHOP_MODAL_STATE_JS = "\n() => {\n  const m = document.querySelector('#ecom-login-account-modal');\n  if (!m) return ['', false];\n  const t = m.textContent || '';\n  let shown = false;\n  for (const c of m.querySelectorAll('*')) {\n    const r = c.getBoundingClientRect();\n    if (r.width > 100 && r.height > 16 && r.bottom > 0 && r.top < innerHeight) {\n      shown = true;\n      break;\n    }\n  }\n  return [t, shown];\n}"

def _shop_modal_state(page):
    """店铺选择弹窗现在真的开着吗：返回 (正文, True)；没开返回 ('', False)。"""

    try:
        state = page.evaluate(SHOP_MODAL_STATE_JS) or ['', False]
        text, shown = str(state[0] or ''), bool(state[1])
    except Exception:
        return ('', False)
    if not shown or '请选择店铺' not in text:
        return ('', False)
    return text, True

def _find_shop_modal(page, timeout=8):
    '''等店铺选择弹窗出现；每轮只做一次 DOM 快照。返回 locator/None。

    判据没变（标题「请选择店铺」+ 子节点真有尺寸），变的是每轮的开销：
    以前一轮要 1 次 evaluate + 5 个选择器的 count/is_visible（10 次往返）
    + 1 次整页扫描；现在整轮只有 1 次 evaluate，弹窗没出来的空等里
    不再反复做无用的定位查询。
    '''

    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            state = page.evaluate(SHOP_MODAL_SNAPSHOT_JS) or ['', False, '']
            shown, sel = bool(state[1]), str(state[2] or '')
        except Exception:
            shown, sel = False, ''
        if shown and sel:
            return page.locator(sel).first
        time.sleep(0.4)

def _dismiss_shop_modal(page):
    '''收掉卡住的店铺选择弹窗，返回是否点到关闭控件。

    2026-11-05 01:5x DOM 取证：这个弹窗**不响应 Escape** —— 按 Escape 只把
    右上角下拉收起来（.ecom-dropdown 变成 ecom-dropdown-hidden），
    #ecom-login-account-modal 和它的全屏遮罩（.auxo-modal-wrap 1920×1080）
    还留在页面上。此时再悬停店名，鼠标事件全被遮罩吃掉，菜单永远不出现，
    这正是「右上角店名菜单未展开（「切换数据视角」没出来）」的真实原因。
    弹窗自己的关闭控件是 #ecom-login-account-modal 里的 [class*=close]
    （实测 style_close__1fgAe，32×32）；点掉后节点从 DOM 移除，再悬停
    入口 3.5s 内菜单就出来了（同次取证已验证）。
    '''

    try:
        if not page.locator(SHOP_MODAL).count():
            return False
    except Exception:
        return False
    for sel in f'{SHOP_MODAL} [class*=close]', f'{SHOP_MODAL} .auxo-modal-close':
        try:
            loc = page.locator(sel).first
            if loc.count() and loc.is_visible():
                loc.click(timeout=2000)
                time.sleep(0.8)
                return True
        except Exception:
            continue
    return False

def _open_shop_selector(page, session, say, shop, tries=2, wait_each=6):
    '''打开「切换数据视角」并等出店铺选择弹窗，最多试 tries 次。

    以前一次就干等 20s，等不到再重开一次等 12s —— 22:37 那轮两次全白等，
    罗盘整块多花 5 分钟。改成「短等 + 立刻重开」：点菜单这一步偶尔会被
    悬停菜单收起吃掉，6 秒没弹窗就收掉遮罩重来一次，比一直干等更稳。
    返回 (modal, 最后失败原因)；modal 为 None 时原因非空。
    '''

    say = say or (lambda _t: None)
    last = '店铺选择弹窗没出来'
    for i in range(1, tries + 1):
        try:
            _open_view_menu(page, session, say, click_fallback=i == 1)
        except Exception as e:
            last = str(e) or type(e).__name__
            say(f'罗盘：{last}（第 {i}/{tries} 次）')
            if '没有「切换数据视角」' in last:
                pass
        else:
            modal = _find_shop_modal(page, timeout=wait_each)
            if modal is not None:
                if i > 1:
                    say(f'罗盘：第 {i} 次打开「切换数据视角」后，店铺弹窗出来了')
                return modal, ''
            last = f'店铺选择弹窗没出来（菜单点开了但弹窗未渲染，第 {i}/{tries} 次）'
            hit = _captcha_hit(page)
            if hit:
                _stop_on_captcha(page, shop, say, f'第 {i} 次等店铺弹窗时', hit)
            try:
                again = page.evaluate(VIEW_MENU_JS)
            except Exception:
                again = None
            if again:
                try:
                    _click_view_menu(page, again)
                except Exception as e:
                    last = str(e) or type(e).__name__
                else:
                    modal = _find_shop_modal(page, timeout=4)
                    if modal is not None:
                        say('罗盘：再点一次「切换数据视角」后，店铺弹窗出来了')
                        return modal, ''
            say(f'罗盘：{last}，收掉遮罩重开菜单再试')
        if not _dismiss_shop_modal(page):
            try:
                page.keyboard.press('Escape')
                time.sleep(0.4)
            except Exception:
                pass
        if not i < tries:
            continue
        try:
            page.mouse.move(20, 20)
        except Exception:
            pass
        time.sleep(random.uniform(0.5, 1.0))
        continue
    return None, last

MODAL_ROW_JS = "\n(el, target) => {\n  const norm = s => String(s || '').replace(/[\\s\\u3000]/g, '').toLowerCase();\n  const inView = r => r.width > 100 && r.height >= 20 && r.height < 180\n      && r.bottom > 60 && r.top < innerHeight - 20;\n  const rowOf = n => {\n    let row = n;\n    for (let i = 0; i < 6 && row; i++, row = row.parentElement) {\n      const r = row.getBoundingClientRect();\n      if (r.width > 200 && r.height >= 24 && r.height < 160) return row;\n    }\n    return n;\n  };\n  let node = null;\n  const leaves = Array.from(el.querySelectorAll('*')).filter(\n    n => !n.children.length && norm(n.textContent));\n  const exact = leaves.filter(n => norm(n.textContent) === target);\n  const loose = leaves.filter(n => {\n    const t = norm(n.textContent);\n    return t.includes(target) && t.length <= target.length + 12;\n  });\n  for (const n of exact.concat(loose)) {\n    const row = rowOf(n);\n    if (inView(row.getBoundingClientRect())) { node = row; break; }\n  }\n  // 店名被拆成多个节点时，按整行文字找：取面积最小的那个可见行\n  if (!node) {\n    let best = null;\n    for (const n of el.querySelectorAll('div, li, a, section')) {\n      const t = norm(n.innerText || n.textContent || '');\n      if (!t.includes(target)) continue;\n      const r = n.getBoundingClientRect();\n      if (r.width < 200 || r.height < 24 || r.height > 160) continue;\n      if (r.bottom <= 60 || r.top >= innerHeight - 20) continue;\n      const area = r.width * r.height;\n      if (!best || area < best.area) best = {n: n, area: area};\n    }\n    if (best) node = best.n;\n  }\n  if (!node) return null;\n  const r = node.getBoundingClientRect();\n  const x = Math.round(r.left + r.width / 2);\n  const y = Math.round(r.top + r.height / 2);\n  const top = document.elementFromPoint(x, y);\n  let inside = false;\n  for (let n2 = top, i = 0; i < 10 && n2; i++, n2 = n2.parentElement) {\n    if (n2 === node) { inside = true; break; }\n  }\n  return {\n    x: x, y: y, w: Math.round(r.width), h: Math.round(r.height),\n    inside: inside,\n    hit: top ? ((top.tagName || '') + '.'\n                + String(top.className || '').slice(0, 60)) : '',\n  };\n}"
MODAL_ROW_CLICK_JS = "\n(el, target) => {\n  const norm = s => String(s || '').replace(/[\\s\\u3000]/g, '').toLowerCase();\n  const leaves = Array.from(el.querySelectorAll('*'))\n    .filter(n => !n.children.length && norm(n.textContent));\n  const hit = leaves.find(n => norm(n.textContent) === target);\n  if (!hit) return false;\n  let row = hit;\n  for (let i = 0; i < 6 && row; i++, row = row.parentElement) {\n    const r = row.getBoundingClientRect();\n    if (r.width > 200 && r.height >= 24 && r.height < 160) break;\n  }\n  (row || hit).click();\n  return true;\n}"

def _shop_row_probe(modal, shop):
    '''弹窗里目标店那一行的可点信息；找不到返回 None。'''

    try:
        return modal.evaluate(MODAL_ROW_JS, _norm(shop))
    except Exception:
        return

def _wait_click_landed(page, url_before, timeout=4.5):
    '''点完店铺条目后等「页面跳走 / 弹窗收起」，最多 timeout 秒。

    20:22 取证：点了以后页面要 3~5 秒才整页跳到 /shop（核心数据），
    原来只等 1.3 秒就判没生效，补点全打在跳转中的页面上。
    '''

    deadline = time.time() + max(1.0, timeout)
    while time.time() < deadline:
        time.sleep(0.4)
        try:
            if page.url != url_before or not _shop_modal_alive(page):
                return True
        except Exception:
            return True
    return False

def _pick_shop(page, modal, shop, timeout=10, say=None):
    '''点店铺弹窗里目标店那一行；点完必须看到弹窗关闭或页面跳走才算点上。

    2026-11-06 取证（21:33 / 22:49 / 22:50）：旧实现点「店名文字中心」，
    弹窗不关、店名不变，等于白点；而且点完直接 return True 往下走，外层
    只能干等 30 秒再重试。现在：
      · 列表稳定（停 0.6s 后两次坐标差 < 3px）才点，避免点还在重画的行；
      · 点整行卡片（不是文字节点）；
      · 点完 1.3s 内弹窗还开、页面还没跳 → 换行右侧再点一下；
      · 两下都不行 → DOM 直点兜底；再不行返回 False，交给外层重开弹窗。
    '''

    say = say or (lambda _t: None)
    deadline = time.time() + max(4, timeout)
    tries = 0
    while time.time() < deadline:
        info = _shop_row_probe(modal, shop)
        if not info:
            time.sleep(0.45)
            continue
        if not info.get('inside'):
            say(f'罗盘：店铺条目「{shop}」的点击点被挡住（上层：{info.get('hit') or '?'}），等一下再点')
            time.sleep(0.45)
            continue
        time.sleep(0.6)
        info2 = _shop_row_probe(modal, shop)
        if not info2:
            continue
        if abs(info2['x'] - info['x']) > 3 or abs(info2['y'] - info['y']) > 3:
            say(f'罗盘：店铺列表还在动（{info['x']},{info['y']} → {info2['x']},{info2['y']}），等它稳住再点')
            continue
        if 'auxo-spin' in str(info2.get('hit') or ''):
            say('罗盘：店铺列表还在加载（点击点被 spinner 盖住），等它转完再点')
            time.sleep(0.45)
            continue
        n = tries + 1
        url_before = page.url
        if n == 1:
            x, y = info2['x'], info2['y']
        else:
            x = info2['x'] + max(0, int(info2['w'] // 2) - 28)
            y = info2['y']
        if not _human_click_xy(page, x, y):
            say(f'罗盘：店铺条目「{shop}」坐标点击失败（{x},{y}）')
            time.sleep(0.5)
            continue
        tries = n
        say(f'罗盘：已点店铺条目「{shop}」（第 {tries} 下，{'行中心' if tries == 1 else '行右侧'} {x},{y}，行 {info2['w']}×{info2['h']}）')
        if _wait_click_landed(page, url_before):
            return True
        say(f'罗盘：第 {tries} 下点了「{shop}」但店铺弹窗没关（这次点击没生效）')
        if tries >= 2:
            try:
                ok = bool(modal.evaluate(MODAL_ROW_CLICK_JS, _norm(shop)))
            except Exception:
                ok = False
            if ok:
                say(f'罗盘：坐标点两次没反应，改用 DOM 直点「{shop}」')
                if _wait_click_landed(page, url_before):
                    return True
            return False
        time.sleep(0.4)
    return False

OVERVIEW_READY_JS = "\n() => {\n  const txt = (document.body && document.body.innerText) || '';\n  const empty = /暂无直播|暂无数据|没有正在直播/.test(txt);\n  let btns = 0;\n  for (const el of document.querySelectorAll('button, span, div')) {\n    if (el.children.length) continue;\n    if ((el.innerText || '').trim() === '大屏') btns++;\n  }\n  // 已经有卡片就不再拿「加载中」当未就绪：页面上别处的加载字样会把\n  // 正常页面永远判成「没画完」（21:33 那轮就是这么误判的）。\n  const loading = !btns && /加载中|正在加载|Loading\\.\\.\\./i.test(txt);\n  const shopEntry = !!document.querySelector('div[class*=userSection]');\n  return {btns: btns, empty: empty, loading: loading, shopEntry: shopEntry};\n}"

def _wait_overview_ready(page, timeout=10, names=None, names_grace=5):
    '''等概览卡片区重画完；返回探测结果，超时 None。

    判定（切店成功必须能核验）：没有「加载中」、已经出现大屏按钮或空态、
    连续两次探测数量一致。names 是这一组直播间的名字：给了就顺带等目标卡
    出现（最多 names_grace 秒），等不到也返回（只多带 hits 给调用方记日志，
    这属于「这间在不在这个店」的判定，不该把整组切店卡死）。
    '''

    start = time.time()
    deadline = start + max(0, timeout)
    prev, last = None, None
    while True:
        try:
            info = dict(page.evaluate(OVERVIEW_READY_JS))
        except Exception:
            info = None
        if info:
            hit = _captcha_hit(page)
            if hit:
                info['captcha'] = hit
                info['stable'] = False
                return info
            info['hits'] = [n for n in names or []
                 if _card_state(page, [n]) in ('btn', 'text')]
            sig = info.get('btns'), info.get('empty')
            ready = not info.get('loading') and (info.get('btns') or info.get('empty'))
            if ready and sig == prev:
                if names and not info['hits'] and time.time() - start < names_grace:
                    pass
                else:
                    info['stable'] = True
                    return info
            prev = sig if ready else None
            last = info
        else:
            prev = None
        if time.time() >= deadline:
            if last:
                last['stable'] = False
            return last
        time.sleep(0.6)

def _shop_modal_alive(page):
    '''店铺选择弹窗还开着 → 说明这次点击没生效。

    不能用 is_visible()：老弹窗根节点高度 0，恒 False（2026-11-06 22:50
    取证：弹窗明明开着却被判死，「点了没生效」的快速重试因此从未触发，
    每次都白等满 30 秒）。改成和 _find_shop_modal 同一套判据。
    '''

    return bool(_shop_modal_state(page)[1])

def _dump_switch_evidence(page, shop, attempt, reason, clicks=0):
    '''切店失败留证据：截图 + DOM 摘要（弹窗/遮罩/卡片数/店名/URL）。

    只写 out/switch_fail/，返回目录路径；任何异常都吞掉，绝不因为
    留证据把采集本身搞挂。
    '''

    try:
        root = ec_config.DATA / 'out' / 'switch_fail'
        root.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        safe = re.sub('[^\\w\\u4e00-\\u9fa5]+', '_', shop or '未知')[:40]
        tag = f'第{attempt}次' if isinstance(attempt, int) else str(attempt)
        base = root / f'{stamp}_{tag}_{safe}'
        info = {}
        try:
            info = page.evaluate("\n            () => {\n              const txt = el => (el && (el.textContent || '')) || '';\n              const modal = document.querySelector('#ecom-login-account-modal');\n              const big = (el) => {\n                const r = el.getBoundingClientRect();\n                return r.width > 100 && r.height > 100;\n              };\n              return {\n                url: location.href,\n                title: (document.title || '').slice(0, 80),\n                shop: txt(document.querySelector('div[class*=userSection]'))\n                      .replace(/[\\s\\u3000]+/g, ' ').trim().slice(0, 60),\n                modalExists: !!modal,\n                modalText: modal ? txt(modal).replace(/[\\s\\u3000]+/g, ' ')\n                                   .trim().slice(0, 120) : '',\n                masks: Array.from(document.querySelectorAll(\n                  '[class*=auxo-modal-wrap], [class*=mask], [class*=overlay]'))\n                  .filter(big).length,\n                screens: Array.from(document.querySelectorAll('button, span, div'))\n                  .filter(e => !e.children.length\n                               && (e.innerText || '').trim() === '大屏').length,\n                captcha: (function () {\n                  const t = (document.body && document.body.innerText) || '';\n                  const words = ['请完成下列验证', '拖动滑块', '请拖动滑块', '验证后继续'];\n                  for (const w of words) if (t.includes(w)) return w;\n                  return '';\n                })(),\n              };\n            }") or {}
        except Exception:
            info = {}
        else:
            info['原因'] = reason
            info['目标店铺'] = shop
            info['点击次数'] = clicks
    except Exception:
        return ''
    try:
        state = page.evaluate(SHOP_MODAL_STATE_JS) or ['', False]
        info['modalShown'] = bool(state[1])
    except Exception:
        pass
    try:
        probe = page.evaluate("\n            (target) => {\n              const modal = document.querySelector('#ecom-login-account-modal');\n              if (!modal) return null;\n              const norm = s => String(s || '')\n                    .replace(/[\\s\\u3000]/g, '').toLowerCase();\n              const leaves = Array.from(modal.querySelectorAll('*'))\n                .filter(n => !n.children.length && norm(n.textContent));\n              const hits = leaves.filter(n => {\n                const t = norm(n.textContent);\n                return t === target || (t.includes(target)\n                                        && t.length <= target.length + 12);\n              });\n              const out = [];\n              for (const n of hits.slice(0, 4)) {\n                const r = n.getBoundingClientRect();\n                const x = Math.round(r.left + r.width / 2);\n                const y = Math.round(r.top + r.height / 2);\n                const top = document.elementFromPoint(x, y);\n                out.push({\n                  x: x, y: y,\n                  w: Math.round(r.width), h: Math.round(r.height),\n                  hit: top ? ((top.tagName || '') + '.'\n                              + String(top.className || '').slice(0, 60)) : '',\n                  inModal: !!(top && modal.contains(top)),\n                });\n              }\n              return {found: hits.length, rows: out};\n            }", _norm(shop))
        if probe:
            info['targetProbe'] = probe
    except Exception:
        pass
    base.with_suffix('.txt').write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding='utf-8')
    try:
        try:
            page.screenshot(path=str(base.with_suffix('.png')), timeout=8000)
        except Exception:
            pass
    except Exception:
        return ''
    return str(base.parent)

CAPTCHA_JS = "\n() => {\n  const t = (document.body && document.body.innerText) || '';\n  for (const w of ['请完成下列验证', '拖动滑块', '请拖动滑块', '验证后继续']) {\n    if (t.includes(w)) return w;\n  }\n  for (const el of document.querySelectorAll(\n      '[class*=captcha], [id*=captcha], [class*=slide-verify], [class*=slider-verify]')) {\n    const r = el.getBoundingClientRect();\n    if (r.width > 200 && r.height > 60) {\n      return '验证码浮层（' + String(el.className || el.id || '').slice(0, 60) + '）';\n    }\n  }\n  return '';\n}"

def _captcha_hit(page):
    '''页面是否出现滑块/验证码墙；返回命中说明（空串＝没看到）。

    主文档先查；有些验证码是塞在 iframe 里的，再逐个 frame 扫一遍正文。
    '''

    try:
        hit = str(page.evaluate(CAPTCHA_JS) or '')
    except Exception:
        hit = ''
    if hit:
        return hit
    try:
        for frame in page.frames:
            try:
                if frame == page.main_frame:
                    continue
            except Exception:
                continue
            try:
                text = frame.evaluate("() => (document.body && document.body.innerText) || ''")
            except Exception:
                continue
            for word in CAPTCHA_WORDS:
                if word in (text or ''):
                    return f'{word}（iframe）'
    except Exception:
        pass
    return ''

def _is_stop_cycle(e):
    return isinstance(e, StopCycle)

def _stop_on_captcha(page, shop, say, where, hit=''):
    '''罗盘出现验证码/滑块：留证据、写明确日志，然后停整轮。

    这是风控墙，不是「切店铺没切成」：绝不能重试点店（越点风控越紧），
    也不能用「登录态失效」一句带过。停整轮由 StopCycle 统一处理
    （web_app 会写 ALERT.txt），其它采集逻辑不受影响。
    '''

    say = say or (lambda _t: None)
    hit = hit or _captcha_hit(page) or '验证码'
    reason = f'{where}出现验证码/滑块（命中：{hit}）'
    ev = _dump_switch_evidence(page, shop, '验证码', reason)
    say(f'罗盘{reason} → 本轮停止（不重试、不硬闯）' + (f'；证据：{ev}' if ev else ''))
    logger.error('罗盘%s → 本轮停止（证据：%s）', reason, ev or '-')
    raise StopCycle(f'罗盘{reason}')

LOGIN_URL_RE = re.compile('/(login|passport|sso|signin|sign_in)(?:[/?#]|$)', re.I)

def _login_url_hit(page):
    '''当前页是不是登录页；是则返回 URL 头（取证用），否则空串。'''

    try:
        url = str(getattr(page, 'url', '') or '')
    except Exception:
        return ''
    head = url.split('?', 1)[0]
    if LOGIN_URL_RE.search(head):
        return head[:140]
    return ''

def _guard_login(page, shop, say, where, session=None):
    '''页面停在登录页 URL 时先分两类，别一律当「登录态失效」。

    B3（2026-11-08）：只有真出现二维码/密码框/手机号登录才算墙；
    罗盘切店连续点击会停到 /login 的「请选择您的身份」页 —— 那是页面
    被点走了，按页面异常处理：回直播概览重试一次，还不行就结束本轮，
    不写 blocked、不报登录态失效。
    '''

    head = _login_url_hit(page)
    if not head:
        return
    import popup
    say = say or (lambda _t: None)
    wall = popup.login_reason(page)
    if not wall:
        reason = f'{where}页面进到了身份选择页（{head}）'
        ev = _dump_switch_evidence(page, shop, '身份选择页', reason)
        say(f'罗盘{reason}，疑似店铺切换把页面点走；回概览重试一次' + (f'；证据：{ev}' if ev else ''))
        if session is not None:
            try:
                session.open(session.url)
                time.sleep(2)
            except Exception as e:
                say(f'罗盘：回概览失败 {type(e).__name__}: {e}')
        if not _login_url_hit(page):
            return
        raise RuntimeError(f'{reason}；回概览后仍在登录页，本轮结束（不封盘）')
    reason = f'{where}罗盘已停在登录页（{head}）：{wall}'
    ev = _dump_switch_evidence(page, shop, '登录页', reason)
    say(f'罗盘{reason}，需要重新扫码登录' + (f'；证据：{ev}' if ev else ''))
    logger.error('罗盘%s（证据：%s）', reason, ev or '-')
    raise StopCycle(f'罗盘{reason}')

STOP_CHECK = None

class Stopped(Exception):
    '''收到值守停止指令：中止当前采集。'''

def stop_requested():
    try:
        return bool(STOP_CHECK and STOP_CHECK())
    except Exception:
        return False

def switch_shop(session, shop, timeout=30, say=None, expect_names=None):
    '''切到指定店铺。切不过去就抛错，不做任何降级猜测。

    切店成功必须有可核验的确认（2026-11-06 修「切店不稳」）：
      ① 右上角店名 == 目标店；
      ② 概览卡片区真的重画完（不是旧列表、不是加载中）；
      ③ expect_names 里给了目标直播间名时，顺手看卡有没有出现，只记日志。
    确认不到就判这次没切成、重试，绝不拿「店名对了」当成功往下走 ——
    否则紧接着找卡就是「概览里没有这张卡」（21:33 那轮两间正是丢在这）。
    '''

    if not shop:
        raise RuntimeError('没配置目标店铺名')
    names = [n for n in expect_names or [] if n]
    _overview(session)
    page = session.page
    say = say or (lambda _t: None)
    hit = _captcha_hit(page)
    if hit:
        _stop_on_captcha(page, shop, say, '切店铺前', hit)
    _guard_login(page, shop, say, '切店铺前')
    if _norm(current_shop(session)) == _norm(shop):
        info = _wait_overview_ready(page, timeout=6, names=names)
        if info is not None and info.get('captcha'):
            _stop_on_captcha(page, shop, say, '校验概览时', info['captcha'])
        if info is not None and info.get('stable'):
            say(f'罗盘已在目标店铺 {shop}（校验：店名一致、概览 {info.get('btns')} 张卡）')
            return shop
        try:
            page.reload(wait_until='domcontentloaded', timeout=45000)
        except Exception as e:
            say(f'罗盘：概览重载失败 {type(e).__name__}: {e}')
        info = _wait_overview_ready(page, timeout=10, names=names)
        if info is not None and info.get('captcha'):
            _stop_on_captcha(page, shop, say, '重载后校验概览时', info['captcha'])
        if info is not None and info.get('stable'):
            say(f'罗盘已在目标店铺 {shop}（重载后校验通过）')
            return shop
        raise RuntimeError('店名已是目标店，但概览卡片没重画完（不敢默认成功）')
    last = '未知原因'
    clicks = 0
    for attempt in (1, 2):
        if stop_requested():
            raise Stopped('值守已停止')
        try:
            info = _wait_overview_ready(page, timeout=4)
            if info is not None and info.get('captcha'):
                _stop_on_captcha(page, shop, say, f'第 {attempt} 次切店铺前等概览时', info['captcha'])
            if info is None:
                say(f'罗盘：第 {attempt} 次切店铺前概览没画出来（等待超时）')
        except Exception:
            pass
        hit = _captcha_hit(page)
        if hit:
            _stop_on_captcha(page, shop, say, f'第 {attempt} 次切店铺时', hit)
        _guard_login(page, shop, say, f'第 {attempt} 次切店铺时', session=session)
        try:
            modal, why = _open_shop_selector(page, session, say, shop, tries=2, wait_each=6 if attempt == 1 else 10)
            if modal is None:
                last = why
            elif not _pick_shop(page, modal, shop, say=say):
                clicks += 1
                hit = _captcha_hit(page)
                if hit:
                    _stop_on_captcha(page, shop, say, f'第 {attempt} 次点店铺条目时', hit)
                last = f'店铺弹窗里点了「{shop}」但没生效（弹窗没关、页面没跳）'
            else:
                last = f'点了「{shop}」但店名没切过来'
                clicked_at = time.time()
                deadline = clicked_at + timeout
                while time.time() < deadline:
                    if stop_requested():
                        raise Stopped('值守已停止')
                    time.sleep(0.8)
                    if _norm(current_shop(session)) != _norm(shop):
                        if time.time() - clicked_at >= 4 and _shop_modal_alive(page):
                            last = f'点了「{shop}」但店铺弹窗没关（这次点击没生效）'
                        else:
                            continue
                    elif not _on_overview(session):
                        say('罗盘：切店后落在店铺首页，回到直播概览再校验…')
                        session.open(session.url)
                        if stop_requested():
                            raise Stopped('值守已停止')
                        hit = _captcha_hit(page)
                        if hit:
                            _stop_on_captcha(page, shop, say, '回到直播概览时', hit)
                        back = ''
                        for _ in range(12):
                            back = current_shop(session)
                            if back:
                                break
                            time.sleep(0.5)
                        if _norm(back) != _norm(shop):
                            last = f'回到直播概览后店名变成了 {back or '未知'}（不是 {shop}）'
                        else:
                            say(f'罗盘：已回到直播概览（店名仍为 {back}）')
                    else:
                        info = _wait_overview_ready(page, timeout=10, names=names)
                        if info is not None and info.get('captcha'):
                            _stop_on_captcha(page, shop, say, '点完店铺后校验概览时', info['captcha'])
                        if info is None or not info.get('stable'):
                            last = '店名已切到目标店，但概览卡片列表没重画完（不敢默认成功）'
                        else:
                            hits = info.get('hits') or []
                            say(f'罗盘店铺已切换 → {shop}（校验：店名一致、概览 {info.get('btns')} 张卡' + (f'、已看到目标卡 {len(hits)} 张' if hits else '') + '）')
                            return shop
                            hit = _captcha_hit(page)
                            if not hit:
                                break
                            _stop_on_captcha(page, shop, say, f'第 {attempt} 次等店名切换时', hit)
                            if current_shop(session):
                                break
                            last = f'点了「{shop}」但 30 秒内店名没变（当前 {'未知'}）'
        except Exception as e:
            if isinstance(e, Stopped) or _is_stop_cycle(e):
                raise
            last = f'{type(e).__name__}: {e}'
        say(f'罗盘切店铺第 {attempt}/2 次没成功：{last}（本轮已点击 {clicks} 次）')
        ev = _dump_switch_evidence(page, shop, attempt, last, clicks=clicks)
        if ev:
            say(f'罗盘切店铺证据已存：{ev}')
        if attempt >= 2 or '没有「切换数据视角」' in last:
            break
        try:
            session.open(session.url)
            time.sleep(2)
            _overview(session)
        except Exception as e:
            last = f'{last}；回概览失败：{type(e).__name__}: {e}'
        _guard_login(page, shop, say, '回概览后', session=session)
        continue
    raise RuntimeError(f'切店铺失败（共点击 {clicks} 次）：{last}')

CARD_BTN_JS = "\n(kw) => {\n  const norm = s => (s || '').replace(/[\\s\\u3000]/g, '').toLowerCase();\n  const key = norm(kw);\n  if (!key) return null;\n  const leaf = Array.from(document.querySelectorAll('*')).find(\n    el => !el.children.length && norm(el.textContent).includes(key));\n  if (!leaf) return null;\n  let box = leaf;\n  for (let i = 0; i < 6 && box; i++) {\n    const btn = Array.from(box.querySelectorAll('button, span, div'))\n      .find(b => (b.innerText || '').trim() === '大屏');\n    if (btn) {\n      const r = btn.getBoundingClientRect();\n      return {x: Math.round(r.x + r.width / 2),\n              y: Math.round(r.y + r.height / 2)};\n    }\n    box = box.parentElement;\n  }\n  return null;\n}\n"
CARD_STATE_JS = "\n(kw) => {\n  const norm = s => (s || '').replace(/[\\s\\u3000]/g, '').toLowerCase();\n  const key = norm(kw);\n  if (!key) return {text: false, btn: false};\n  const leaves = Array.from(document.querySelectorAll('*')).filter(\n    el => !el.children.length && norm(el.textContent).includes(key));\n  for (const el of leaves) {\n    let box = el;\n    for (let i = 0; i < 6 && box; i++) {\n      if (Array.from(box.querySelectorAll('button, span, div'))\n          .some(b => (b.innerText || '').trim() === '大屏'))\n        return {text: true, btn: true};\n      box = box.parentElement;\n    }\n  }\n  return {text: leaves.length > 0, btn: false};\n}\n"
CARD_BTN_JS_STRICT = "\n(kw) => {\n  const norm = s => (s || '').replace(/[\\s\\u3000]/g, '').toLowerCase();\n  const topBtns = box => Array.from(box.querySelectorAll('button, span, div'))\n    .filter(b => (b.innerText || '').trim() === '大屏')\n    .filter(b => {\n      const p = b.parentElement;\n      return !(p && (p.innerText || '').trim() === '大屏');\n    });\n  const key = norm(kw);\n  if (!key) return null;\n  // 先认「标题完全等于关键字」的卡：产品B换到护肤店后，场次名就叫\n  // 「示例品牌护肤旗舰店」，而产品A那张卡是「示例品牌护肤旗舰店产品A\n  // 直播间」——包含匹配会同时命中两张，严格取卡就永远打不开（2026-11-26）。\n  const titles = Array.from(document.querySelectorAll(\n      '[class*=nickname], [class*=roomName], [class*=authorName]'))\n    .filter(el => norm((el.innerText || '').split('\\\\n')[0]) === key);\n  if (titles.length) {\n    const cards = [];\n    for (const el of titles) {\n      let box = el;\n      for (let i = 0; i < 8 && box; i++) {\n        const bs = topBtns(box);\n        if (bs.length) {\n          if (bs.length === 1) cards.push(bs[0]);\n          break;\n        }\n        box = box.parentElement;\n      }\n    }\n    const uniq = Array.from(new Set(cards));\n    if (uniq.length !== 1) return null;\n    const r = uniq[0].getBoundingClientRect();\n    if (!r.width || !r.height) return null;\n    return {x: Math.round(r.x + r.width / 2),\n            y: Math.round(r.y + r.height / 2)};\n  }\n  const leaves = Array.from(document.querySelectorAll('*')).filter(\n    el => !el.children.length && norm(el.textContent).includes(key));\n  const cards = [];\n  for (const leaf of leaves) {\n    let box = leaf;\n    for (let i = 0; i < 8 && box; i++) {\n      const bs = topBtns(box);\n      if (bs.length) {\n        if (bs.length === 1) cards.push(bs[0]);\n        break;              // 第一层含「大屏」的容器就不是单卡：这条路不要\n      }\n      box = box.parentElement;\n    }\n  }\n  const uniq = Array.from(new Set(cards));\n  if (uniq.length !== 1) return null;\n  const r = uniq[0].getBoundingClientRect();\n  if (!r.width || !r.height) return null;\n  return {x: Math.round(r.x + r.width / 2),\n          y: Math.round(r.y + r.height / 2)};\n}\n"
CARD_STATE_JS_STRICT = "\n(kw) => {\n  const norm = s => (s || '').replace(/[\\s\\u3000]/g, '').toLowerCase();\n  const topBtns = box => Array.from(box.querySelectorAll('button, span, div'))\n    .filter(b => (b.innerText || '').trim() === '大屏')\n    .filter(b => {\n      const p = b.parentElement;\n      return !(p && (p.innerText || '').trim() === '大屏');\n    });\n  const key = norm(kw);\n  if (!key) return {text: false, btn: false, multi: false};\n  // 标题完全相等的卡优先（产品B在护肤店的场次名就叫「示例品牌护肤旗舰店」，\n  // 包含匹配会连「…产品A直播间」一起算进去 → 误报 multi）\n  const titles = Array.from(document.querySelectorAll(\n      '[class*=nickname], [class*=roomName], [class*=authorName]'))\n    .filter(el => norm((el.innerText || '').split('\\\\n')[0]) === key);\n  if (titles.length) {\n    const cards = [];\n    for (const el of titles) {\n      let box = el;\n      for (let i = 0; i < 8 && box; i++) {\n        const bs = topBtns(box);\n        if (bs.length) {\n          if (bs.length === 1) cards.push(bs[0]);\n          break;\n        }\n        box = box.parentElement;\n      }\n    }\n    const uniq = Array.from(new Set(cards));\n    return {text: true, btn: uniq.length === 1, multi: uniq.length > 1};\n  }\n  const leaves = Array.from(document.querySelectorAll('*')).filter(\n    el => !el.children.length && norm(el.textContent).includes(key));\n  if (!leaves.length) return {text: false, btn: false, multi: false};\n  const cards = [];\n  for (const leaf of leaves) {\n    let box = leaf;\n    for (let i = 0; i < 8 && box; i++) {\n      const bs = topBtns(box);\n      if (bs.length) {\n        if (bs.length === 1) cards.push(bs[0]);\n        break;\n      }\n      box = box.parentElement;\n    }\n  }\n  const uniq = Array.from(new Set(cards));\n  return {text: true, btn: uniq.length === 1, multi: uniq.length > 1};\n}\n"
STRICT_CARD_KEYS = ('room_skincare_demo_产品B官方直播间',)

def _strict_card(room):
    return str((room or {}).get('key') or '') in STRICT_CARD_KEYS

def _room_names(room):
    '''一间在概览里可能对得上的名字：罗盘名 → 直播间名 → 工作表商品词。'''

    names = []
    for name in room.get('compass_room_name') or '', room.get('name') or '', room.get('sheet_account') or '':
        name = (name or '').strip()
        if not name:
            continue
        if name not in names:
            names.append(name)
    return names

PAGER_JS = "\n() => {\n  const box = document.querySelector('div[class*=paginationContainer]');\n  if (!box) return null;\n  const m = (box.innerText || '').replace(/[\\s\\u3000]/g, '').match(/(\\d+)\\/(\\d+)/);\n  if (!m) return null;\n  const page = parseInt(m[1]), total = parseInt(m[2]);\n  const spans = Array.from(box.querySelectorAll('span')).filter(\n    s => s.querySelector('svg'));\n  const usable = spans.filter(\n    s => !/disabled/i.test(String((s.className && s.className.baseVal) ||\n                                  s.className || '')));\n  const at = far => {\n    const el = far === 'first' ? usable[0] : usable[usable.length - 1];\n    if (!el) return null;\n    el.scrollIntoView({block: 'nearest', inline: 'nearest'});\n    const r = el.getBoundingClientRect();\n    if (!r.width || !r.height) return null;\n    return {x: Math.round(r.x + r.width / 2),\n            y: Math.round(r.y + r.height / 2)};\n  };\n  let prev = null, next = null;\n  if (usable.length >= 2) {\n    prev = at('first');\n    next = at('last');\n  } else if (usable.length === 1) {\n    // 只剩一个箭头时按页码判断它是哪一个：首页时它只能是「下一页」\n    if (page <= 1) next = at('first');\n    else if (page >= total) prev = at('first');\n    else next = at('first');\n  }\n  return {page: page, total: total, prev: prev, next: next};\n}\n"

def _pager_info(page):
    try:
        return page.evaluate(PAGER_JS) or None
    except Exception:
        return

def _turn(page, pos, delta, timeout=6):
    '''点一下分页箭头，等页码真的变了；没变返回 False。'''

    info = _pager_info(page)
    cur = int((info or {}).get('page') or 1)
    if not pos:
        return False
    try:
        if not _human_click_xy(page, pos['x'], pos['y']):
            page.mouse.click(pos['x'], pos['y'])
    except Exception:
        return False
    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(0.6)
        now = _pager_info(page)
        if now:
            if int(now.get('page') or 0) == cur + delta:
                time.sleep(1)
                return True
    return False

def _next_page(page):
    '''翻到下一页；已经是最后一页返回 None，翻成功返回新页码。'''

    info = _pager_info(page)
    if not info:
        return
    cur, total = int(info.get('page') or 1), int(info.get('total') or 1)
    if cur >= total or not info.get('next'):
        return
    if not _turn(page, info['next'], 1):
        return
    return cur + 1

def _first_page(page, tries=8):
    '''翻回第 1 页：概览会记住上次停在哪页，找卡必须从第 1 页起逐页来。'''

    for _ in range(tries):
        info = _pager_info(page)
        if info:
            if int(info.get('page') or 1) <= 1:
                return True
        if _turn(page, info.get('prev'), -1):
            continue
        return False
    return False

def _card_state(page, names, strict=False):
    '''这张概览里有没有名字、有没有「大屏」按钮。

    返回 "text"（有名字没大屏）/ "btn"（应该有按钮但没点开）/
    "multi"（同名卡不止一张，无法唯一定位）/ ""（没这张卡）。
    strict=True 时按严格口径判（只认这张卡自己的按钮），只给产品B用。
    '''

    js = CARD_STATE_JS_STRICT if strict else CARD_STATE_JS
    seen_text = False
    seen_multi = False
    for name in names:
        try:
            got = page.evaluate(js, name) or {}
        except Exception:
            got = {}
        if got.get('btn'):
            return 'btn'
        if got.get('text'):
            seen_text = True
        if got.get('multi'):
            seen_multi = True
    if seen_multi:
        return 'multi'
    return 'text' if seen_text else ''

def _missing_msg(shop, room, state, strict=False):
    name = room.get('compass_room_name') or room.get('name') or room.get('key') or ''
    where = shop or '配置的店铺'
    if state == 'multi':
        return f'{where}的直播概览里有不止一张「{name}」的卡：无法唯一定位到本间的大屏，为避免点到别间，本轮不打开'
    if state == 'text':
        return f'{where}的直播概览里有「{name}」这张卡，但卡上没有「大屏」按钮：这间还没开播或已经下播'
    if state == 'btn':
        if strict:
            return f'{where}的直播概览里有「{name}」这张卡，也有「大屏」按钮，但没能唯一定位到这张卡自己的按钮（可能页面卡住或按钮只属于同店的其它卡）；为避免点到别间的大屏，本轮不打开'
        return f'{where}的直播概览里有「{name}」这张卡，也有「大屏」按钮，但没点开：页面卡住了，下一轮再试'
    return f'{where}的直播概览里没有「{name}」这张卡：罗盘直播间名要跟概览上的原文一致（店铺也要选对）'

def _screen_denied(page):
    try:
        body = page.inner_text('body') or ''
    except Exception:
        body = ''
    return any((w in body for w in DENY_WORDS))

def _wait_screen(page, timeout=15):
    '''大屏出数就返回（最多等 timeout 秒）；没权限也立刻返回。

    原来固定 sleep(6)：3 间并联时每间白等 6 秒；改成出数即走，
    网络快的时候一间只要 2~3 秒，慢的时候也不比原来差。
    '''

    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            body = page.inner_text('body') or ''
        except Exception:
            body = ''
        if any((w in body for w in OK_WORDS)):
            return True
        if any((w in body for w in DENY_WORDS)):
            return False
        time.sleep(0.5)
    return False

def refresh_screen(page, timeout=15, amount_wait=8.0):
    '''读之前把大屏连刷两次（中间隔 REFRESH_GAP 秒），返回刷没刷成。

    只刷同一张页：不跳转、不切店、不开新页。刷成功后等 KPI 出数再返回 ——
    页面骨架先出来、数字后到，不等这一步就会读到一排 "-"。
    大屏提示无权访问时立刻返回 True，交给 _read_page 自愈（切回店铺重载），
    不在这里白等数字。刷不动（页面被关 / 网络断）返回 False，调用方丢掉
    这张缓存页，下次整点重开一张（新开的页本身就是最新数据）。
    '''

    if not _page_alive(page):
        return False
    for attempt in (1, 2):
        if attempt == 2:
            time.sleep(REFRESH_GAP)
        try:
            page.reload(wait_until='domcontentloaded', timeout=45000)
        except Exception:
            return False
        if attempt == 1:
            continue
        deadline = time.time() + timeout
        ok_at = 0.0
        while True:
            try:
                body = page.inner_text('body') or ''
            except Exception:
                body = ''
            if any((w in body for w in DENY_WORDS)):
                return True
            if any((w in body for w in OK_WORDS)):
                if not ok_at:
                    ok_at = time.time()
                if _num_after(body, PAY_LABELS) is not None:
                    return True
            now = time.time()
            if ok_at:
                if now - ok_at >= amount_wait:
                    return True
                    if now >= deadline:
                        return True
            time.sleep(0.5)

def _open_card(page, kw, strict=False):
    '''点概览里标题含 kw 的那张卡的「大屏」，新标签页返回；点不开给 None。

    strict=True（产品B）只认这张卡自己的按钮，找不到/有多张同名卡就
    返回 None —— 绝不点成整排容器里的第一张卡（那会串到别间）。
    '''

    kw = (kw or '').strip()
    if not kw:
        return
    try:
        pos = page.evaluate(CARD_BTN_JS_STRICT if strict else CARD_BTN_JS, kw)
    except Exception:
        pos = None
    if not pos:
        return
    try:
        with page.context.expect_page(timeout=8000) as info:
            if not _human_click_xy(page, pos['x'], pos['y']):
                page.mouse.click(pos['x'], pos['y'])
        target = info.value
        target.wait_for_load_state('domcontentloaded', timeout=60000)
        _wait_screen(target)
    except Exception:
        return
    return target

def _card_hits(page, kw):
    '''概览里标题含 kw 的卡片数；只有 1 张才敢用它兜底，别点错场次。'''

    try:
        return int(page.evaluate("\n          (kw) => {\n            const norm = s => (s || '').replace(/[\\s\\u3000]/g, '').toLowerCase();\n            const key = norm(kw);\n            if (!key) return 0;\n            const leaves = Array.from(document.querySelectorAll('*')).filter(\n              el => !el.children.length && norm(el.textContent).includes(key));\n            return leaves.filter(el => {\n              let box = el;\n              for (let i = 0; i < 6 && box; i++) {\n                if (Array.from(box.querySelectorAll('button, span, div'))\n                    .some(b => (b.innerText || '').trim() === '大屏')) return true;\n                box = box.parentElement;\n              }\n              return false;\n            }).length;\n          }", kw) or 0)
    except Exception:
        return 0

OVERVIEW_PAY_JS = "\n(names) => {\n  const norm = s => String(s || '').replace(/[\\s\\u3000]/g, '');\n  const keys = (names || []).map(norm).filter(k => k.length >= 6);\n  if (!keys.length) return null;\n  // 一张卡里只算它自己的「大屏」按钮：同名容器会同时装下几张卡。\n  const btnCount = box => {\n    const all = Array.from(box.querySelectorAll('button, span, div'))\n      .filter(b => (b.innerText || '').trim() === '大屏');\n    return all.filter(b => {\n      const p = b.parentElement;\n      return !(p && (p.innerText || '').trim() === '大屏');\n    }).length;\n  };\n  const hits = [];\n  for (const el of document.querySelectorAll('div')) {\n    const r = el.getBoundingClientRect();\n    if (!r.width || !r.height) continue;\n    if (r.width < 240 || r.width > 900) continue;\n    if (r.height < 90 || r.height > 320) continue;\n    const t = norm(el.innerText || '');\n    if (t.length < 12 || t.length > 600) continue;\n    let score = 0;\n    for (const k of keys) if (t.includes(k)) score = Math.max(score, k.length);\n    if (!score) continue;\n    if (btnCount(el) !== 1) continue;\n    hits.push({el: el, score: score, area: r.width * r.height});\n  }\n  if (!hits.length) return null;\n  // 名字匹配得越长越优先；一样长取面积最小的（最内层那张卡）\n  hits.sort((a, b) => (b.score - a.score) || (a.area - b.area));\n  const card = hits[0].el;\n  let label = null;\n  for (const el of card.querySelectorAll('*')) {\n    const t = norm(el.innerText || el.textContent || '');\n    // 只要标签本身是「用户支付金额」；「千次观看用户支付金额」不以它开头，撞不上\n    if (!t.startsWith('用户支付金额') || t.length > 10) continue;\n    if (label\n        && (el.innerText || '').length >= (label.innerText || '').length) {\n      continue;\n    }\n    label = el;\n  }\n  if (!label) return null;\n  let box = label;\n  for (let i = 0; i < 3 && box.parentElement; i++) {\n    box = box.parentElement;\n    const t = (box.innerText || '').replace(/\\s+/g, ' ').trim();\n    if (t.length > 40) continue;\n    const rest = t.split('用户支付金额').join('').trim();\n    if (/\\d/.test(rest)) return {text: rest};\n  }\n  return null;\n}"

def _overview_keys(room):
    '''概览卡片上认这间用的名字：全名 + 前 10 字（卡片标题会被截成「…」）。'''

    keys = []
    for name in _room_names(room):
        name = re.sub('[\\s\\u3000]', '', name or '')
        if len(name) < 6:
            continue
        for key in name, name[:10]:
            if key not in keys:
                keys.append(key)
    return keys

def _overview_pay_text(page, keys, tries=3, gap=0.8):
    for i in range(tries):
        try:
            got = page.evaluate(OVERVIEW_PAY_JS, keys)
        except Exception:
            got = None
        if got:
            return got
        if i + 1 < tries:
            time.sleep(gap)

def overview_pay_amount(session, room, shop='', emit=None):
    '''直播概览卡片上的「用户支付金额」（大屏读不到 GMV 时兜底）。

    返回 float 或 None。切店/翻页都在这里做，找不到就老实返回 None，
    绝不拿别的卡片的数字顶上。验证码墙/停止指令照常往上抛（风控红线）。
    '''

    say = emit or (lambda _t: None)
    label = room.get('name') or room.get('key') or ''
    try:
        keys = _overview_keys(room)
        if not keys or session.page is None:
            return
        _overview(session)
        switched = False
        if shop and _norm(current_shop(session)) != _norm(shop):
            switch_shop(session, shop, say=say)
            session.shop = shop
            switched = True
        if not switched:
            pass
        try:
            session.page.reload(wait_until='domcontentloaded', timeout=45000)
        except Exception as e:
            say(f'[{label}] 概览页重载失败：{type(e).__name__}: {e}')
        else:
            info = _wait_overview_ready(session.page, timeout=15)
            if info and info.get('captcha'):
                _stop_on_captcha(session.page, shop or session.shop, say, '概览卡片兜底前', info['captcha'])
            _first_page(session.page)
            for _ in range(3):
                got = _overview_pay_text(session.page, keys)
                if got:
                    amount = _number_from(got.get('text') or '')
                    if amount is not None:
                        say(f'[{label}] 大屏没出 GMV，用概览卡片「用户支付金额」兜底：{got.get('text')}')
                        return amount
                if _next_page(session.page) is None:
                    pass
    except Exception as e:
        if isinstance(e, Stopped) or _is_stop_cycle(e):
            raise
        say(f'[{label}] 概览卡片兜底失败：{type(e).__name__}: {e}')
    try:
        return
    except Exception as e:
        if isinstance(e, Stopped) or _is_stop_cycle(e):
            raise
        say(f'[{label}] 概览卡片兜底失败：{type(e).__name__}: {e}')

def _accept(session, room, name, shop):
    '''按 name 点开大屏；是废页（无权访问）就关掉，绝不缓存。'''

    target = _open_card(session.page, name, strict=_strict_card(room))
    if target is None:
        return
    if _screen_denied(target):
        try:
            target.close()
        except Exception:
            pass
        return
    try:
        import live_probe
        live_probe.attach(target, room.get('key'))
    except Exception:
        pass
    key = room['key']
    session.room_pages[key] = target
    session.page_shops[key] = shop or session.shop
    return target

def _from_overview(session, room, shop=''):
    '''在「当前店铺的直播概览页」里点这间的大屏；找不到返回 None。

    不做切店 —— 切店由调用方按店铺分组统一做，这是并联提速的关键：
    同店 3 间只需要切 1 次店，不是每间切 1 次。
    '''

    page = session.page
    if page is None:
        return
    for name in room.get('compass_room_name') or '', room.get('name') or '':
        if not name:
            continue
        target = _accept(session, room, name, shop)
        if target is None:
            continue
        return target
    token = (room.get('sheet_account') or '').strip()
    if token and not _strict_card(room) and _card_hits(page, token) == 1:
        target = _accept(session, room, token, shop)
        if target is not None:
            return target

def _url_live_id(url):
    '''URL 里的 live_room_id（没有返回空串）。'''

    from urllib.parse import parse_qs, urlparse
    query = parse_qs(urlparse(str(url or '')).query)
    return (query.get('live_room_id') or [''])[0]

def _open_by_url(session, room):
    '''配置里存了大屏直达链接时用；没有给 None。

    方案 3（2026-11-04）：链接里带 live_room_id 的一律不打开。
    配置里的直达链接存的是**上一场**的场次号，直接打开只会落到历史场次
    （用户实测 10-28 的 02:00 截图就是这么来的）。当前场次号必须从页面
    （直播概览点开的大屏 / 正文）取，页面取不到再走千川 API 兜底，
    绝不能拿旧链接凑数，也不能静默把旧场次当当前场次采集。
    '''

    url = (room.get('compass_url') or '').strip()
    if not url:
        return
    if _url_live_id(url):
        return
    target = session.page.context.new_page()
    target.goto(url, wait_until='domcontentloaded', timeout=60000)
    _wait_screen(target)
    if _screen_denied(target):
        try:
            target.close()
        except Exception:
            pass
        return
    try:
        import live_probe
        live_probe.attach(target, room.get('key'))
    except Exception:
        pass
    session.room_pages[room['key']] = target
    session.page_shops[room['key']] = session.shop
    return target

def _find_on_pages(session, room, shop):
    '''从第 1 页起逐页翻着找这间的大屏。

    返回 (大屏页 或 None, 见到过这张卡的状态)：
    概览一页只给 6 张卡，靠后的场次在第 2 页 —— 只搜当前页会把
    本来开着的场次误判成「没有这间」。
    '''

    page = session.page
    if page is None:
        return (None, '')
    _first_page(page)
    seen = ''
    strict = _strict_card(room)
    while True:
        state = _card_state(page, _room_names(room), strict=strict)
        if state == 'btn':
            seen = 'btn'
        elif state == 'multi' and not seen:
            seen = 'multi'
        elif state == 'text' and not seen:
            seen = 'text'
        target = _from_overview(session, room, shop)
        if target is not None:
            return target, 'btn'
        if _next_page(page) is None:
            return None, seen

def open_screen(session, shop, room):
    '''切店 → 直播概览里点这间的「大屏」，返回 (进入方式, 大屏页)。

    大屏开在新标签页里、概览页不关：概览页留给下一间切店用，
    大屏页留给 15 分钟轮次读 DOM —— 这样整点开一次，之后不再重开页面。

    只在配置的那家店里找，不再跨店兜底（实测切店会把别的店已经开着的
    大屏页打成「当前账号类型不支持访问直播大屏」，而且别的店的同名卡
    本来就是另一间，翻过去只会采错店、采错数据）。
    '''

    page = room_page(session, room)
    if page is not None:
        return '复用已开的大屏', page
    switch_shop(session, shop, expect_names=_room_names(room))
    session.shop = shop
    _overview(session)
    target, state = _find_on_pages(session, room, shop)
    if target is not None:
        return '直播概览-大屏', target
    target = _open_by_url(session, room)
    if target is not None:
        return '直达链接', target
    stale = _url_live_id(room.get('compass_url') or '')
    hint = ''
    if stale:
        hint = f'；配置里的直达链接带的是历史场次 live_room_id={stale}，为避免把旧场次当当前场次，未打开'
    raise RuntimeError(_missing_msg(shop, room, state, strict=_strict_card(room)) + hint)

def open_screens(session, cfg, rooms, emit=None):
    '''多间一次开：同店只切一次店，切完把同店的几间连着点开。

    返回 ({key: page}, {key: 错误})。已经开着的大屏页直接复用。

    为什么要按店分组：切一次店要 8~12 秒（点店名 → 弹窗 → 选店 → 等概览
    重画），3 间分散在 3 个店时省不掉，但同店两间就从 2 次变 1 次；
    而且切完店以后同店的几间点开只是多开一个标签页，很快。

    店铺以配置为准，不在别的店里翻同名卡 —— 见 open_screen 的说明。
    '''

    say = emit or (lambda _t: None)
    out, errors = {}, {}
    todo = []
    for room in rooms:
        page = room_page(session, room)
        if page is not None:
            out[room['key']] = page
        else:
            todo.append(room)
    if not todo:
        return out, errors
    groups = []
    for room in todo:
        shop = shop_of_store(cfg, room.get('store'))
        for name, items in groups:
            if name != shop:
                continue
            items.append(room)
            break
        else:
            groups.append((shop, [room]))
    try:
        cur = current_shop(session)
    except Exception:
        cur = ''
    if cur:
        groups.sort(key=(lambda g: 0 if _norm(g[0]) == _norm(cur) else 1))
    left, miss = [], {}
    stopped = False
    for shop, items in groups:
        if not stopped and stop_requested():
            stopped = True
            say('值守已停止：不再打开剩余店铺的大屏')
        if stopped:
            for room in items:
                errors.setdefault(room['key'], '值守已停止')
            continue
        try:
            if _norm(current_shop(session)) != _norm(shop):
                say(f'罗盘切店铺 → {shop or '未知'}…')
            names = []
            for room in items:
                names.extend(_room_names(room))
            switch_shop(session, shop, say=say, expect_names=names)
            session.shop = shop
            _overview(session)
        except Exception as e:
            if isinstance(e, Stopped) or _is_stop_cycle(e):
                raise
            say(f'切店铺 {shop} 失败：{type(e).__name__}: {e}')
            for room in items:
                left.append(room)
                errors[room['key']] = f'{type(e).__name__}: {e}'
        _first_page(session.page)
        pending = []
        for room in items:
            target = _from_overview(session, room, shop)
            if target is not None:
                out[room['key']] = target
            else:
                pending.append(room)
        seen = {}
        while pending:
            for room in pending:
                state = _card_state(session.page, _room_names(room), strict=_strict_card(room))
                if state == 'btn':
                    seen[room['key']] = 'btn'
                elif state == 'multi':
                    seen.setdefault(room['key'], 'multi')
                else:
                    if state != 'text':
                        continue
                    if room['key'] in seen:
                        continue
                    seen[room['key']] = 'text'
            if _next_page(session.page) is None:
                break
            still = []
            for room in pending:
                target = _from_overview(session, room, shop)
                if target is not None:
                    out[room['key']] = target
                else:
                    still.append(room)
            pending = still
        for room in pending:
            left.append(room)
            miss[room['key']] = shop, seen.get(room['key'], '')
        continue
    for room in left:
        if stop_requested():
            errors.setdefault(room['key'], '值守已停止')
            continue
        target = _open_by_url(session, room)
        if target is not None:
            out[room['key']] = target
            errors.pop(room['key'], None)
            continue
        if room['key'] not in errors:
            shop, state = miss.get(room['key'], ('', ''))
            errors[room['key']] = _missing_msg(shop, room, state, strict=_strict_card(room))
    return out, errors

def _read_page(session, page, retry=True, shop='', room=None):
    '''读大屏页上的 GMV / 退款金额 / 退款金额占比。

    只做本地 DOM 读取，不刷新、不跳转 —— 这是 15 分钟轮次零请求的基础。
    真碰上「大屏数据没出来」（页面偶发白屏）才重载一次再读；仍读不到就
    报错，绝不拿上一轮的旧数顶上。
    shop 是这张页面点开时所在的店；不给才退回会话当前店。
    room 给了才启用兜底：大屏只剩「—」、读不到 GMV 时，去直播概览卡片上
    取「用户支付金额」（跟百应大屏 GMV 同口径，2026-11-11 用户确认）。

    实测：账号切到别的店以后，这张页会显示「当前账号类型不支持访问
    直播大屏」，切回原店也不会自己恢复，只有刷新才恢复。所以见到这种
    情况先切回这张页所属的店、再刷新一次重读 —— 一轮只自愈一次。
    '''

    healed = False
    for attempt in (0, 1):
        try:
            body = page.inner_text('body') or ''
        except Exception:
            body = ''
        wall = popup.login_reason(page)
        if wall:
            _mark_blocked(f'{session.label} 登录墙：{wall}', page=page)
            raise RuntimeError('罗盘登录墙')
        if any((w in body for w in WALL_WORDS)):
            try:
                import events
                events.record('wall_text_only', room=str(session.label), url=str(getattr(page, 'url', ''))[:300], hit='、'.join((w for w in WALL_WORDS if w in body)))
            except Exception:
                pass
        if any((w in body for w in DENY_WORDS)):
            if retry:
                if not healed:
                    if _page_alive(page):
                        healed = True
                        if shop and _norm(getattr(session, 'shop', '')) != _norm(shop):
                            try:
                                switch_shop(session, shop)
                                session.shop = shop
                            except Exception as e:
                                if isinstance(e, Stopped) or _is_stop_cycle(e):
                                    raise
                        try:
                            page.reload(wait_until='domcontentloaded', timeout=45000)
                        except Exception:
                            raise RuntimeError(f'这间不属于 {shop or session.shop}（大屏提示无权访问，重载也没打开）')
                        _wait_screen(page, 12)
                        continue
            raise RuntimeError(f'这间不属于 {shop or session.shop or '目标店铺'}（大屏提示无权访问）')
        if any((w in body for w in OK_WORDS)):
            data = {'pay_amount': _num_after(body, PAY_LABELS), 'refund_amount': _num_exact(body, REFUND_AMT_LABEL), 'refund_rate': _percent_after(body, REFUND_LABELS)}
            dom = _dom_metrics(page)
            if dom.get('pay_amount') is not None:
                data['pay_amount'] = dom['pay_amount']
            empty = []
            if data['refund_amount'] is None:
                if _metric_empty(body, (REFUND_AMT_LABEL,), exact=True, exclude=('占比', '率')):
                    data['refund_amount'] = 0.0
                    empty.append('退款金额')
            if data['refund_rate'] is None and _metric_empty(body, REFUND_LABELS):
                data['refund_rate'] = '0%'
                empty.append('退款金额占比')
            if empty:
                data['empty_note'] = '、'.join(empty)
            if any((v is None for v in data.values())):
                if data['pay_amount'] is None and dom.get('pay_amount') is not None:
                    data['pay_amount'] = dom['pay_amount']
                if data['refund_amount'] is None and dom.get('refund_amount') is not None:
                    data['refund_amount'] = dom['refund_amount']
                if data['refund_rate'] is None and dom.get('refund_rate') is not None:
                    data['refund_rate'] = f'{dom['refund_rate']:g}%'
            if data['pay_amount'] is None and room is not None:
                amount = overview_pay_amount(session, room, shop=shop or getattr(session, 'shop', ''))
                if amount is not None:
                    data['pay_amount'] = amount
                    data['pay_src'] = '概览卡片'
            return data
        if not retry or attempt or not _page_alive(page):
            if attempt:
                raise RuntimeError('大屏数据没出来' + '（已重载一次仍未出数）')
            raise None(None + '')
        try:
            page.reload(wait_until='domcontentloaded', timeout=45000)
        except Exception:
            raise RuntimeError('大屏数据没出来（重载失败）')
        _wait_screen(page, 12)
        continue
    raise RuntimeError('大屏数据没出来（已重载一次仍未出数）')

def _page_alive(page):
    try:
        return page is not None and not page.is_closed()
    except Exception:
        return False

def room_page(session, room):
    '''取这间已经开着的大屏页；没开或已关就返回 None。'''

    page = session.room_pages.get(room.get('key'))
    if _page_alive(page):
        return page

def has_pages(sessions, rooms):
    by_key = {s.key: s for s in sessions}
    for room in rooms:
        s = by_key.get(room.get('compass_key')) or (sessions[0] if sessions else None)
        if s is None or room_page(s, room) is None:
            return False
    return True

def read_all(cfg, sessions, rooms):
    '''15 分钟轮次：只复用已经开着的大屏页，不开新页、不截图。

    读之前先连刷两次（refresh_screen）：常驻大屏在后台标签页里不会自己
    更新，不刷就会一直读到上一批数字（GMV 连续几轮一模一样）。刷不动的
    页丢掉缓存，下一轮由 capture_all 重开一张。
    '''

    if not sessions:
        return [{'room': r.get('key'), 'ok': False, 'why': '没有罗盘登录态'} for r in rooms]
    by_key = {s.key: s for s in sessions}
    results = []
    for room in rooms:
        s = by_key.get(room.get('compass_key')) or sessions[0]
        page = room_page(s, room)
        if page is None:
            results.append({'room': room.get('key'), 'ok': False, 'why': '大屏页还没打开（等整点或首轮开页面）'})
            continue
        if not refresh_screen(page):
            s.room_pages.pop(room.get('key'), None)
            s.page_shops.pop(room.get('key'), None)
            results.append({'room': room.get('key'), 'ok': False, 'why': '大屏刷新失败，已丢弃缓存页（下轮重开）'})
            continue
        where = getattr(s, 'page_shops', {}).get(room.get('key'), '')
        try:
            data = _read_page(s, page, shop=where, room=room)
            results.append({'room': room.get('key'), 'ok': True, 'shop': where or s.shop, 'how': '常驻页面', **data})
        except Exception as e:
            if '登录墙' in str(e):
                results.append({'room': room.get('key'), 'ok': False, 'why': '登录墙，已当天封盘'})
        continue
    return results

def _fallback_item(session, room, reason, shop=''):
    '''大屏整轮读失败时，用概览卡片上的支付金额兜一层。

    只兜 GMV（退款金额/退款率概览卡片上没有）；兜不到返回 None，
    由调用方照老样子记失败。验证码墙/停止指令照常往上抛。
    '''

    amount = overview_pay_amount(session, room, shop=shop or session.shop)
    if amount is None:
        return
    return {'room': room.get('key'), 'ok': True, 'shop': shop or session.shop, 'how': '概览卡片兜底', 'pay_amount': amount, 'refund_amount': None, 'refund_rate': None, 'pay_src': '概览卡片', 'fallback_reason': reason}

def capture_all(cfg, sessions, rooms, outdir=None, shots=True):
    '''整点（或首轮）：把每间的大屏页准备好，读一次数，整点再截图。

    · 页面已经开着就复用：先连刷两次取最新数（不重开、不切店）
    · 有房间还没开页才走业务时段检查 + 随机等待 + 当天计数
    · shots=False 用于首轮补开页面（15 分钟轮次需要页面常驻）
    '''

    if not sessions:
        return [{'room': r.get('key'), 'ok': False, 'why': '没有罗盘登录态'} for r in rooms]
    by_key = {s.key: s for s in sessions}
    missing = []
    for room in rooms:
        s = by_key.get(room.get('compass_key')) or sessions[0]
        if room_page(s, room) is None:
            missing.append(room)
    if missing:
        ok, why = allowed_now()
        if not ok:
            return [{'room': r.get('key'), 'ok': False, 'why': why} for r in rooms]
        time.sleep(random.uniform(15, 60))
        _bump_count()
    if shots and outdir is not None:
        outdir.mkdir(parents=True, exist_ok=True)
    results = []
    for i, room in enumerate(rooms):
        s = by_key.get(room.get('compass_key')) or sessions[0]
        try:
            page = room_page(s, room)
            if page is not None and not refresh_screen(page):
                s.room_pages.pop(room.get('key'), None)
                s.page_shops.pop(room.get('key'), None)
                page = None
            if page is not None:
                how = '复用已开大屏'
            else:
                if i:
                    time.sleep(random.uniform(8, 20))
                shop = shop_of_store(cfg, room.get('store'))
                how, page = open_screen(s, shop, room)
            where = getattr(s, 'page_shops', {}).get(room.get('key'), '')
            try:
                data = _read_page(s, page, shop=where, room=room)
            except Exception as e:
                if '登录墙' in str(e):
                    results.append({'room': room.get('key'), 'ok': False, 'why': '登录墙，已当天封盘'})
            else:
                item = {'room': room.get('key'), 'ok': True, 'shop': where or s.shop, 'how': how, **data}
                if shots and outdir is not None:
                    path = outdir / f'罗盘_{room['key']}.png'
                    path.write_bytes(page.screenshot(full_page=True))
                    item['path'] = str(path)
                results.append(item)
        except Exception as e:
            results.append({'room': room.get('key'), 'ok': False, 'why': f'{type(e).__name__}: {e}'})
        continue
    return results

DETAIL_BASE = 'https://compass.jinritemai.com/shop/live-detail'

def detail_url(live_room_id):
    query = urllib.parse.urlencode({'live_room_id': str(live_room_id), 'from_page': '/shop/live-overview'})
    return f'{DETAIL_BASE}?{query}'

FUNNEL_CLIP_JS = "() => {\n  const want = ['成交转化漏斗', '互动转化漏斗'];\n  const leaves = [...document.querySelectorAll('*')].filter(\n    el => !el.children.length && want.includes((el.innerText || '').trim()));\n  if (leaves.length < 2) return null;\n  const other = el => leaves.find(x => x !== el);\n  const panel = el => {\n    let q = el;\n    for (let i = 0; i < 10 && q; i++, q = q.parentElement) {\n      if (q.contains(other(el))) return null;\n      const r = q.getBoundingClientRect();\n      if (r.width >= 500 && r.height >= 220) return q;\n    }\n    return null;\n  };\n  const a = panel(leaves[0]), b = panel(leaves[1]);\n  if (!a || !b) return null;\n  const ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect();\n  const docW = Math.max(document.documentElement.scrollWidth,\n                        document.body.scrollWidth);\n  const docH = Math.max(document.documentElement.scrollHeight,\n                        document.body.scrollHeight);\n  const left = Math.max(0, Math.min(ra.left, rb.left) + window.scrollX - 8);\n  const top = Math.max(0, Math.min(ra.top, rb.top) + window.scrollY - 8);\n  const right = Math.min(docW, Math.max(ra.right, rb.right) + window.scrollX + 8);\n  const bottom = Math.min(docH, Math.max(ra.bottom, rb.bottom) + window.scrollY + 8);\n  const width = Math.round(right - left), height = Math.round(bottom - top);\n  if (width < 300 || height < 150 || height > 1600) return null;\n  return {x: Math.round(left), y: Math.round(top),\n          width: width, height: height};\n}"

def _non_white_ratio(path):
    '''截图是不是空白页（罗盘偶尔会截到还没画完的白屏）。'''

    try:
        from PIL import Image
        im = Image.open(path).convert('RGB')
        im = im.resize((max(1, im.width // 10), max(1, im.height // 10)))
        total = im.width * im.height
        lit = 0
        for r, g, b in im.getdata():
            if r > 244 and g > 244:
                if b > 244:
                    continue
            lit += 1
        return lit / max(1, total)
    except Exception:
        return 1.0

def _safe_name(text):
    return re.sub('[\\\\/:*?"<>|\\s]+', '_', str(text or '').strip()) or 'room'

def _wait_detail(page, session, timeout=35):
    '''等详情页「核心数据」出来；登录墙 / 无权访问直接抛错。返回正文。'''

    deadline = time.time() + timeout
    body = ''
    while time.time() < deadline:
        time.sleep(1)
        try:
            body = page.inner_text('body') or ''
        except Exception:
            body = ''
        wall = popup.login_reason(page)
        if wall:
            _mark_blocked(f'{session.label} 直播详情登录墙：{wall}', page=page)
            raise RuntimeError('罗盘登录墙（直播详情）')
        if not any((w in body for w in WALL_WORDS)):
            if '/login' in (page.url or ''):
                try:
                    import events
                    events.record('wall_text_only', room=str(session.label), url=str(getattr(page, 'url', ''))[:300], hit='直播详情：文案/URL 像登录页，无登录控件')
                except Exception:
                    pass
        if any((w in body for w in DENY_WORDS)):
            raise RuntimeError('直播详情提示无权访问（店铺视角不对或场次已结束）')
        if '核心数据' in body:
            return body
    raise RuntimeError('直播详情页没加载出来（没有「核心数据」）')

def _wait_detail_funnels(page, timeout=10):
    '''等两张漏斗画出来（截图前用）。'''

    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            body = page.inner_text('body') or ''
        except Exception:
            body = ''
        if all((w in body for w in ('成交转化漏斗', '互动转化漏斗'))):
            return True
        time.sleep(0.5)
    return False

def _wait_stable_body(page, timeout=6.0, quiet=1.0):
    '''等详情页正文连续 quiet 秒不再变化（数据重画完），最多 timeout 秒。

    原来固定 sleep(random.uniform(3, 6))：网络快时白等 6 秒，换播链路
    84 秒里有很大一块耗在这里；改成条件等待，画面稳定就走。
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

HIDE_OVERLAYS_JS = "() => {\n  const marks = ['影响流量核心指标已上线', '智投星'];\n  let n = 0;\n  const leaves = [...document.querySelectorAll('*')].filter(\n    el => !el.children.length &&\n          marks.some(w => (el.innerText || '').includes(w)));\n  for (const el of leaves) {\n    let p = el;\n    for (let i = 0; i < 12 && p; i++, p = p.parentElement) {\n      let st;\n      try { st = getComputedStyle(p); } catch (e) { break; }\n      const r = p.getBoundingClientRect();\n      const small = r.width < 600 && r.height < 420;\n      if (st.position === 'fixed' || st.position === 'sticky'\n          || (st.position === 'absolute' && small)) {\n        if (p.style.display !== 'none') {\n          p.style.display = 'none';\n          n++;\n        }\n        break;\n      }\n    }\n  }\n  return n;\n}"

def _click_visible_text(page, text, exact=True):
    try:
        loc = page.get_by_text(text, exact=exact)
        for i in range(min(loc.count(), 8)):
            item = loc.nth(i)
            try:
                try:
                    if item.is_visible():
                        item.click(timeout=3000)
                        return True
                except Exception:
                    continue
            except Exception:
                return False
    except Exception:
        pass
    return False

def _clear_overlays(page, say):
    '''点掉「我知道了」，再隐藏仍会遮挡的固定浮层。'''

    clicked = _click_visible_text(page, '我知道了', exact=True)
    if clicked:
        say('已关闭详情页提示浮层')
    hidden = page.evaluate(HIDE_OVERLAYS_JS)
    if hidden:
        say(f'已隐藏遮挡浮层 {hidden} 个')

def capture_live_detail(session, cfg, room, live_room_id, outdir, stamp, emit=None):
    '''开这场的直播详情页，截整页 + 两张转化漏斗。

    截前必刷：罗盘页面在后台标签页里不会自己更新，跟大屏一样连刷两次、
    中间隔 REFRESH_GAP，刷完再等 3~6 秒，避免截到上一批数据。

    返回 {"paths": [整页图, 漏斗图或只有整页], "warnings": [...]}；
    详情页没开出来 / 不是这场 / 截图空白 直接抛错，由调用方写日志+发飞书告警。
    '''

    say = emit or (lambda *_: None)
    live = str(live_room_id or '').strip()
    if not live:
        raise RuntimeError('没有当前场次号（live_room_id），截不了直播详情')
    room_names = [n for n in (room.get('compass_room_name') or '', room.get('name') or '')
         if n.strip()]
    if not room_names:
        raise RuntimeError('直播间没有名字，没法核对详情页是不是这场')
    shop = shop_of_store(cfg, room.get('store'))
    switch_shop(session, shop)
    session.shop = shop
    url = detail_url(live)
    outdir = Path(outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    page = session.page.context.new_page()
    try:
        say(f'打开直播详情：{url}')
        page.goto(url, wait_until='domcontentloaded', timeout=60000)
        _wait_detail(page, session)
        for attempt in (1, 2):
            if attempt == 2:
                time.sleep(REFRESH_GAP)
            try:
                page.reload(wait_until='domcontentloaded', timeout=45000)
            except Exception as e:
                raise RuntimeError(f'直播详情刷新失败：{type(e).__name__}: {e}') from e
            _wait_detail(page, session, timeout=25)
        _wait_stable_body(page, timeout=6.0, quiet=1.0)
        body = page.inner_text('body') or ''
        want = [_norm(n) for n in room_names]
        got = _norm(body)
        if not any((w in got for w in want)):
            raise RuntimeError(f'详情页不是「{room_names[0]}」这场（场次号 {live}）')
        _wait_detail_funnels(page, timeout=10)
        _clear_overlays(page, say)
        _wait_stable_body(page, timeout=1.5, quiet=0.4)
        base = f'{_safe_name(room.get('sheet_account') or room.get('name'))}_{stamp}'
        p1 = outdir / f'{base}_换播详情.png'
        page.screenshot(path=str(p1), full_page=True)
        if _non_white_ratio(p1) < 0.01:
            raise RuntimeError('直播详情截图是空白页')
        paths, warnings = [str(p1)], []
        clip = page.evaluate(FUNNEL_CLIP_JS)
        if clip:
            p2 = outdir / f'{base}_换播漏斗.png'
        else:
            warnings.append('没找到「成交转化漏斗 / 互动转化漏斗」区域，第二张没截')
    finally:
        try:
            page.close()
        except Exception:
            try:
                page.close()
            except Exception as e:
                warnings.append(f'漏斗裁剪失败：{type(e).__name__}: {e}')
    say(f'直播详情截图完成：{len(paths)} 张（{outdir}）')
    try:
        page.close()
    except Exception:
        return
    return {'paths': paths, 'warnings': warnings}

def close_all(sessions):
    for s in sessions:
        s.close()

