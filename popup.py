'''关掉挡住图表的弹窗 / 浮层。

千川大屏、千川乘方会不定时弹推广弹窗（星选素材、联盟自动投、官方专属扶持…），
文案和样式一直在变。这里按「挡没挡住图表」判断，再按可枚举的弹窗清单处理：

  取图表画布上的几个点，看 elementFromPoint 命中的是不是画布本身；
  命中的是别的元素，就顺着父级找到那个盖住图表的浮层，再按清单匹配类型，
  匹配上了才点关闭按钮（Python 真实鼠标点，点完复核元素是否真的消失），
  清单里没有的一律只记日志、绝不动手。

清单（POPUP_TYPES）就是「哪些弹窗可以自动关」的唯一出处：
  · any     —— 提示文案里包含任意一个词就认定是这类弹窗
  · cls     —— 容器类名正则
  · action  —— click 点关闭按钮 / hide 直接隐藏
  · auto    —— False 表示只记录、留人工确认（怕误伤的正常面板都在这一类）

红线（宁可不关也不能误伤）：
  1. 登录墙 / 扫码 / 验证码 / 密码框：识别出来就返回 login=True，上层停止采集
     并报「登录态失效」，绝不当弹窗隐藏；
  2. 含 KPI（综合成本、净成交、整体消耗、退款…）的容器：一律不碰，
     隐藏掉会让后面读 DOM 直接读空；
  3. 清单里没有的浮层：只记录，不点不隐藏。
'''

import json
import re
import time
import ec_config
POPUP_TYPES = [{'key': 'qc_campaign', 'name': '千川大屏-官方专属扶持推广卡', 'where': '千川直播大屏', 'any': ('官方专属扶持', '立即报名领券'), 'action': 'click', 'auto': True}, {'key': 'qc_dual_commission', 'name': '千川大屏-设置公开双佣金/引爆商家达合作增量', 'where': '千川直播大屏', 'any': ('设置公开双佣金', '引爆商家达合作增量'), 'action': 'click', 'auto': True, 'close_sel': ('[class*=close]', '[aria-label*=关闭]', '[title*=关闭]', '[class*=Close]', '[class*=icon-close]', '[class*=cross]', '.byted-modal-close', '.auxo-modal-close'), 'close_txt': ('关闭', '我知道了', '暂不', '以后再说', '跳过')}, {'key': 'qc_xingxuan', 'name': '千川-星选素材推广弹窗', 'where': '千川乘方/大屏', 'any': ('投放千川星选素材', '星选素材'), 'action': 'click', 'auto': True}, {'key': 'qc_auto_invest', 'name': '千川-联盟合作达人自动投推广弹窗', 'where': '千川乘方', 'any': ('联盟合作达人自动投', '自动投'), 'action': 'click', 'auto': True}, {'key': 'guide_tips', 'name': '新手引导/功能提示(guide/tips)', 'where': '千川', 'cls': 'guide|tips', 'action': 'click', 'auto': False, 'note': '怕和 KPI 面板混淆，默认只记录不动作，需要人工确认后再开'}, {'key': 'generic_modal', 'name': '通用模态框(modal/dialog，带关闭按钮)', 'where': '任意页面', 'cls': 'modal|dialog', 'action': 'click', 'auto': True}, {'key': 'blank_mask', 'name': '无文字全屏遮罩(mask/overlay)', 'where': '任意页面', 'cls': 'mask|overlay', 'action': 'hide', 'auto': True}, {'key': 'login_wall', 'name': '登录/扫码/验证码墙', 'where': '任意页面', 'action': 'abort', 'auto': False, 'note': '登录态失效，只识别并停止采集，绝不关闭'}]
LOGIN_RE = re.compile('扫码登录|重新登录|请先登录|登录已过期|登录后查看|安全验证|验证码|sign ?in|log ?in', re.I)
LOGIN_CLS_RE = re.compile('login|passport|sso|oauth|captcha', re.I)
KPI_RE = re.compile('综合成本|净成交|整体消耗|优惠券|电商补贴|退款|用户支付|支付金额|GMV|ROI|实时在线', re.I)

def _auto_close_enabled():
    '''总开关：config.json 里写 "popup_auto_close": false 就只记录不动手。'''

    try:
        with open(ec_config.CONFIG_PATH, 'r', encoding='utf-8') as f:
            cfg = json.load(f)
    except Exception:
        return True
    return bool(cfg.get('popup_auto_close', True))

def auto_close_enabled():
    '''对外暴露的总开关（material 的旧兜底也要受它控制）。'''

    return _auto_close_enabled()

def _match_type(item):
    '''按清单给命中的浮层归类；不认识的返回 None（只记录）。'''

    text = item.get('text') or ''
    cls = item.get('cls') or ''
    if item.get('login') or LOGIN_RE.search(text) or LOGIN_CLS_RE.search(cls):
        return next((t for t in POPUP_TYPES if t['key'] == 'login_wall'))
    if item.get('kpi') or KPI_RE.search(text):
        return
    for t in POPUP_TYPES:
        if t['key'] == 'login_wall':
            continue
        if t.get('any'):
            if any((w in text for w in t['any'])):
                return t
        if not t.get('cls'):
            continue
        if not re.search(t['cls'], cls, re.I):
            continue
        return t

SCAN_JS = '(arg) => {\n  const pts = (arg && arg.points) || [];\n  const vw = innerWidth, vh = innerHeight;\n\n  // 图表本体：所有能看到的画布都算（大屏图表常放在 absolute/overlay 容器里，\n  // 按祖先类名排除会误杀真图表）。弹窗自己带的 canvas 由 HIDE_JS 的 canvas\n  // 守卫兜底，不会因此把图表容器隐藏掉。\n  const all = [];\n  document.querySelectorAll(\'canvas\').forEach(c => {\n    const r = c.getBoundingClientRect();\n    if (r.width > 200 && r.height > 80\n        && r.bottom > 0 && r.top < vh && r.right > 0 && r.left < vw) {\n      all.push({el: c, r: r, area: r.width * r.height});\n    }\n  });\n  const canvases = [];\n  const chartEls = new Set();\n  for (const it of all) {\n    canvases.push({left: it.r.left, top: it.r.top,\n                   right: it.r.right, bottom: it.r.bottom});\n    chartEls.add(it.el);\n  }\n  if (!canvases.length) return {items: [], skipped: [], login: false};\n\n  const hasChartCanvas = el => {\n    for (const c of el.querySelectorAll(\'canvas\')) {\n      if (chartEls.has(c)) return true;\n    }\n    return false;\n  };\n\n  // 目标点：调用方给的优先，没给就按画布采样（中间 + 两侧）\n  const probes = pts.slice();\n  if (!probes.length) {\n    for (const r of canvases) {\n      for (const fx of [0.5, 0.2, 0.8]) {\n        probes.push([r.left + (r.right - r.left) * fx,\n                     r.top + (r.bottom - r.top) * 0.5]);\n      }\n    }\n  }\n\n  const closeMeta = /close|关闭|icon-close|cross|guanbi/i;\n  const closeTxt = [\'×\', \'✕\', \'╳\', \'x\', \'X\', \'关闭\', \'我知道了\', \'跳过\', \'暂不\',\n                    \'取消\', \'以后再说\', \'不再提示\', \'No thanks\'];\n  const loginRe = /扫码登录|重新登录|请先登录|登录已过期|登录后查看|安全验证|验证码|sign ?in|log ?in/i;\n  const kpiRe = /综合成本|净成交|整体消耗|优惠券|电商补贴|退款|用户支付|支付金额|GMV|ROI|实时在线/i;\n\n  const flat = s => String(s || \'\').replace(/[\\s\\u00a0]/g, \'\');\n  const visible = el => {\n    const st = getComputedStyle(el);\n    if (st.display === \'none\' || st.visibility === \'hidden\') return false;\n    if (Number(st.opacity) === 0) return false;\n    const r = el.getBoundingClientRect();\n    return r.width > 8 && r.height > 8;\n  };\n  const textOf = el => {\n    let t = \'\';\n    try { t = el.innerText || \'\'; } catch (e) { t = \'\'; }\n    if (t.length < 40 && el.shadowRoot) {\n      try { t += \' \' + (el.shadowRoot.textContent || \'\'); } catch (e) {}\n    }\n    return t;\n  };\n\n  const out = {items: [], skipped: []};\n  const seen = new Set();\n  let seq = 0;\n  for (const p of probes) {\n    const x = p[0], y = p[1];\n    const inside = canvases.some(r => x >= r.left + 2 && x <= r.right - 2\n                                  && y >= r.top + 2 && y <= r.bottom - 2);\n    if (!inside) continue;\n    const hit = document.elementFromPoint(x, y);\n    if (!hit) continue;\n    // 只有「图表本体」的 canvas 才算没被挡；弹窗自带 canvas 是遮挡物\n    if (hit.tagName === \'CANVAS\' && chartEls.has(hit)) continue;\n    if (hit.tagName === \'IFRAME\') {\n      out.skipped.push(\'iframe\');                    // iframe 里的弹窗关不掉\n      continue;\n    }\n\n    // 向上找最外层的浮层容器；含图表 canvas 的容器是大屏本体，不能动\n    let box = null, cur = hit;\n    while (cur && cur !== document.body && cur !== document.documentElement) {\n      const st = getComputedStyle(cur);\n      if (st.position === \'fixed\' || st.position === \'absolute\') {\n        const r = cur.getBoundingClientRect();\n        if (r.width * r.height > vw * vh * 0.02 && !hasChartCanvas(cur)) {\n          box = cur;\n        }\n      }\n      cur = cur.parentElement;\n    }\n    if (!box && getComputedStyle(hit).position === \'fixed\'\n        && !hasChartCanvas(hit)) {\n      box = hit;\n    }\n    if (!box || seen.has(box)) continue;             // 普通内容区，不是浮层\n    seen.add(box);\n\n    // 关闭控件：小体积、文案/属性像关闭，优先右上角\n    let btn = null, bestScore = -Infinity;\n    const scope = box.shadowRoot || box;\n    for (const c of scope.querySelectorAll(\n        \'button, [role="button"], a, span, div, i, svg\')) {\n      if (!visible(c)) continue;\n      const cr = c.getBoundingClientRect();\n      if (cr.width > 140 || cr.height > 64) continue;\n      const meta = (c.getAttribute(\'aria-label\') || \'\') + \' \'\n                 + (c.getAttribute(\'title\') || \'\') + \' \'\n                 + String(c.className || \'\') + \' \' + String(c.id || \'\');\n      const t = flat(c.textContent);\n      if (!(closeMeta.test(meta) || closeTxt.includes(t))) continue;\n      const score = -cr.top + cr.left * 0.15;\n      if (score > bestScore) { bestScore = score; btn = c; }\n    }\n\n    const pid = \'p\' + (++seq);\n    box.setAttribute(\'data-trae-popup\', pid);\n    const text = textOf(box);\n    const cls = String(box.className || \'\') + \' \' + String(box.id || \'\');\n    let close = null;\n    if (btn) {\n      const cr = btn.getBoundingClientRect();\n      close = [cr.left + cr.width / 2, cr.top + cr.height / 2];\n    }\n    out.items.push({\n      id: pid,\n      text: flat(text).slice(0, 120),\n      cls: cls,\n      login: loginRe.test(text.slice(0, 3000))\n             || !!box.querySelector(\'input[type="password"]\'),\n      kpi: kpiRe.test(text.slice(0, 3000)),\n      iframe: !!box.querySelector(\'iframe\'),\n      close: close,\n    });\n  }\n  return out;\n}'
ALIVE_JS = '(pid) => {\n  const el = document.querySelector(\'[data-trae-popup="\' + pid + \'"]\');\n  if (!el || !el.isConnected) return false;\n  const st = getComputedStyle(el);\n  if (st.display === \'none\' || st.visibility === \'hidden\') return false;\n  const r = el.getBoundingClientRect();\n  return r.width > 8 && r.height > 8;\n}'
CLOSE_POS_JS = '(arg) => {\n  const el = document.querySelector(\'[data-trae-popup="\' + arg.pid + \'"]\');\n  if (!el) return null;\n  const flat = s => String(s || \'\').replace(/[\\s\\u00a0]/g, \'\');\n  const visible = n => {\n    const st = getComputedStyle(n);\n    if (st.display === \'none\' || st.visibility === \'hidden\') return false;\n    const r = n.getBoundingClientRect();\n    return r.width > 4 && r.height > 4;\n  };\n  const sels = arg.selectors || [];\n  for (const sel of sels) {\n    let nodes = [];\n    try { nodes = [...el.querySelectorAll(sel)]; } catch (e) { nodes = []; }\n    for (const n of nodes) {\n      if (!visible(n)) continue;\n      const r = n.getBoundingClientRect();\n      if (r.width > 140 || r.height > 64) continue;\n      return [r.left + r.width / 2, r.top + r.height / 2];\n    }\n  }\n  const txts = arg.texts || [];\n  for (const n of el.querySelectorAll(\'button, [role="button"], a, span, div\')) {\n    if (!visible(n)) continue;\n    const t = flat(n.textContent);\n    if (!txts.includes(t)) continue;\n    if (n.children.length) continue;            // 只认叶子节点，别点到整块卡片\n    const r = n.getBoundingClientRect();\n    if (r.width > 140 || r.height > 64) continue;\n    return [r.left + r.width / 2, r.top + r.height / 2];\n  }\n  return null;\n}'
HIDE_JS = '(pid) => {\n  const el = document.querySelector(\'[data-trae-popup="\' + pid + \'"]\');\n  if (!el || !el.isConnected) return false;\n  const loginRe = /登录|扫码|验证码|安全验证|密码|sign ?in|log ?in/i;\n  const kpiRe = /综合成本|净成交|整体消耗|优惠券|电商补贴|退款|用户支付|支付金额|GMV|ROI|实时在线/i;\n  let text = \'\';\n  try { text = (el.innerText || \'\').slice(0, 3000); } catch (e) {}\n  if (loginRe.test(text)) return false;\n  if (kpiRe.test(text)) return false;\n  if (el.querySelector(\'input[type="password"]\')) return false;\n  // 含 iframe 的浮层可能装着验证/风控页，隐藏遮罩就会露出旧数\n  if (el.querySelector(\'iframe\')) return false;\n  // 含画布的容器可能是图表本体（大屏外层就叫 overlay/mask），不许隐藏\n  if (el.querySelector(\'canvas\')) return false;\n  el.style.display = \'none\';\n  return true;\n}'
MASK_JS = '() => {\n  const vw = innerWidth, vh = innerHeight;\n  const loginRe = /登录|扫码|验证码|安全验证|密码|sign ?in|log ?in/i;\n  let n = 0;\n  // 页面里有登录 iframe 时，遮罩不敢动：隐藏了可能露出登录前的旧画面\n  for (const f of document.querySelectorAll(\'iframe\')) {\n    if (/login|passport|sso|oauth/i.test(String(f.src || \'\'))) return 0;\n  }\n  document.querySelectorAll(\'body *\').forEach(el => {\n    if (el.querySelector(\'canvas\')) return;\n    const st = getComputedStyle(el);\n    if (st.position !== \'fixed\') return;\n    if (st.display === \'none\' || st.visibility === \'hidden\' || Number(st.opacity) === 0) return;\n    const cls = String(el.className || \'\');\n    if (!/mask|overlay/i.test(cls)) return;\n    const r = el.getBoundingClientRect();\n    if (r.width * r.height < vw * vh * 0.5) return;\n    let text = \'\';\n    try { text = (el.innerText || \'\').slice(0, 2000); } catch (e) {}\n    if (loginRe.test(text)) return;\n    if (el.querySelector(\'input[type="password"]\')) return;\n    // 遮罩里包着 iframe（验证/风控/登录页）：不动\n    if (el.querySelector(\'iframe\')) return;\n    // 有实际文字内容的遮罩可能是页面主体，不动\n    if (text.replace(/[\\s\\u00a0]/g, \'\').length > 30) return;\n    el.style.display = \'none\';\n    n++;\n  });\n  return n;\n}'
LOGIN_PAGE_JS = '() => {\n  const vis = el => {\n    const st = getComputedStyle(el);\n    if (st.display === \'none\' || st.visibility === \'hidden\') return false;\n    if (Number(st.opacity) === 0) return false;\n    const r = el.getBoundingClientRect();\n    return r.width > 4 && r.height > 4;\n  };\n  for (const inp of document.querySelectorAll(\'input[type="password"]\')) {\n    if (vis(inp)) return true;                 // 只有看得见的密码框才算登录墙\n  }\n  for (const f of document.querySelectorAll(\'iframe\')) {\n    const isLoginSrc = /login|passport|sso|oauth|verify|captcha|auth|account|risk|security/i\n        .test(String(f.src || \'\'));\n    if (!isLoginSrc) continue;\n    if (vis(f)) return true;\n    // 懒加载/零尺寸的登录 iframe：只要页面上有全屏遮罩，也按登录墙处理，\n    // 避免遮罩被隐藏后读到登录前的旧画面\n    const r = f.getBoundingClientRect();\n    if (r.width <= 4 || r.height <= 4) {\n      // 零尺寸懒加载的登录 iframe 只有在「真遮罩」后面才算登录墙：\n      // 遮罩 = 全屏 fixed 且类名 mask/overlay，或半透明背景；\n      // 普通 fixed 全屏 app 根不算，否则正常页面会被误判成登录失效。\n      for (const el of document.querySelectorAll(\'body *\')) {\n        const st = getComputedStyle(el);\n        if (st.position !== \'fixed\') continue;\n        const er = el.getBoundingClientRect();\n        if (er.width * er.height < innerWidth * innerHeight * 0.5) continue;\n        const cls = String(el.className || \'\');\n        if (/mask|overlay/i.test(cls)) return true;\n        const bg = String(st.backgroundColor || \'\');\n        const m = bg.match(/rgba?\\(([^)]+)\\)/);\n        if (m) {\n          const p = m[1].split(\',\').map(x => parseFloat(x));\n          if (p.length === 4 && p[3] < 0.95) return true;\n        }\n      }\n    }\n  }\n  const W = /扫码登录|重新登录|请先登录|登录已过期|登录后查看|安全验证|验证码|sign ?in|log ?in/i;\n  let t = \'\';\n  try { t = (document.body.innerText || \'\').slice(0, 20000); } catch (e) {}\n  return W.test(t);\n}'

def _page_is_login(page):
    '''页面上有登录墙/验证码就返回 True（整页一律不动）。'''

    try:
        return bool(page.evaluate(LOGIN_PAGE_JS))
    except Exception:
        return False

LOGIN_REASON_JS = '() => {\n  const vis = el => {\n    const st = getComputedStyle(el);\n    if (st.display === \'none\' || st.visibility === \'hidden\') return false;\n    if (Number(st.opacity) === 0) return false;\n    const r = el.getBoundingClientRect();\n    return r.width > 4 && r.height > 4;\n  };\n  for (const inp of document.querySelectorAll(\'input[type="password"]\')) {\n    if (vis(inp)) return \'可见密码框\';\n  }\n  for (const f of document.querySelectorAll(\'iframe\')) {\n    const src = String(f.src || \'\');\n    const hit = /login|passport|sso|oauth|signin|sign_in/i.test(src);\n    if (!hit) continue;\n    if (vis(f)) return \'登录iframe(\' + src.slice(0, 80) + \')\';\n  }\n  // 正文只认「登录」强特征；「安全验证 / 验证码」是临时验证浮层，另行处理。\n  const W = /扫码登录|重新登录|请先登录|登录已过期|登录后查看|sign ?in|log ?in/i;\n  let t = \'\';\n  try { t = (document.body.innerText || \'\').slice(0, 20000); } catch (e) {}\n  const m = t.match(W);\n  if (m) return \'正文含「\' + m[0] + \'」\';\n  return \'\';\n}'
QR_JS = '() => {\n  const vis = el => {\n    const st = getComputedStyle(el);\n    if (st.display === \'none\' || st.visibility === \'hidden\') return false;\n    if (Number(st.opacity) === 0) return false;\n    const r = el.getBoundingClientRect();\n    return r.width > 40 && r.height > 40;\n  };\n  for (const el of document.querySelectorAll(\n      \'img[src*=qr i], canvas[class*=qr i], [class*=qrcode i], [class*=qr-code i]\')) {\n    if (vis(el)) return \'可见登录二维码\';\n  }\n  for (const el of document.querySelectorAll(\n      \'input[type="tel"], input[placeholder*="手机号"], input[placeholder*="手机"]\')) {\n    if (vis(el)) return \'手机号登录框\';\n  }\n  return \'\';\n}'
IDENTITY_PAGE_JS = '() => {\n  const vis = el => {\n    const st = getComputedStyle(el);\n    if (st.display === \'none\' || st.visibility === \'hidden\') return false;\n    if (Number(st.opacity) === 0) return false;\n    const r = el.getBoundingClientRect();\n    return r.width > 4 && r.height > 4;\n  };\n  for (const inp of document.querySelectorAll(\'input[type="password"]\')) {\n    if (vis(inp)) return false;\n  }\n  for (const el of document.querySelectorAll(\n      \'img[src*=qr i], [class*=qrcode i], [class*=qr-code i]\')) {\n    if (vis(el)) return false;\n  }\n  let t = \'\';\n  try { t = (document.body.innerText || \'\').slice(0, 20000); } catch (e) {}\n  if (/请选择您的身份|选择您的身份|请选择身份/.test(t)) return true;\n  return t.includes(\'达人\') && t.includes(\'商家\') && t.includes(\'机构\');\n}'

def login_reason(page):
    '''返回登录墙命中的具体原因；没有返回空串。

    判定顺序（2026-11-08 改）：URL 只是「可疑」，必须页面真的有二维码、
    密码框、手机号登录框或强登录文案才算墙。单纯跳到 /login 的
    「请选择您的身份」页不算墙 —— 那是切店把页面点走了，按页面异常处理。
    captcha/verify 不算登录墙，它们走 verify_reason（临时验证浮层）。
    '''

    try:
        url = str(getattr(page, 'url', '') or '')
    except Exception:
        url = ''
    head = url.split('?', 1)[0]
    m = re.search('login|passport|sso|oauth|signin|sign_in', head, re.I)
    try:
        dom = str(page.evaluate(LOGIN_REASON_JS) or '')
    except Exception:
        dom = ''
    if m:
        if dom:
            return f'{dom}（页面URL含「{m.group(0)}」）'
        try:
            qr = str(page.evaluate(QR_JS) or '')
        except Exception:
            qr = ''
        if qr:
            return f'{qr}（页面URL含「{m.group(0)}」）'
        return ''
    return dom

VERIFY_REASON_JS = "() => {\n  const vis = el => {\n    const st = getComputedStyle(el);\n    if (st.display === 'none' || st.visibility === 'hidden') return false;\n    if (Number(st.opacity) === 0) return false;\n    const r = el.getBoundingClientRect();\n    return r.width > 4 && r.height > 4;\n  };\n  for (const f of document.querySelectorAll('iframe')) {\n    const src = String(f.src || '');\n    if (/verify|captcha/i.test(src) && vis(f))\n      return '验证iframe(' + src.slice(0, 80) + ')';\n  }\n  for (const el of document.querySelectorAll('body *')) {\n    const st = getComputedStyle(el);\n    if (st.position !== 'fixed') continue;\n    if (st.display === 'none' || st.visibility === 'hidden') continue;\n    if (Number(st.opacity) === 0) continue;\n    const r = el.getBoundingClientRect();\n    if (r.width * r.height < innerWidth * innerHeight * 0.25) continue;\n    const cls = (String(el.className || '') + ' '\n               + String(el.id || '')).trim();\n    if (!/mask|overlay|modal/i.test(cls)) continue;\n    let t = '';\n    try { t = (el.innerText || '').slice(0, 500); } catch (e) {}\n    if (/安全验证|验证码|verify|captcha/i.test(t))\n      return '临时验证浮层(' + cls.slice(0, 60) + ')';\n  }\n  return '';\n}"

def verify_reason(page):
    '''临时验证浮层（验证码/安全验证）描述；没有返回空串。不判登录墙。'''

    try:
        url = str(getattr(page, 'url', '') or '')
    except Exception:
        url = ''
    head = url.split('?', 1)[0]
    m = re.search('verify|captcha', head, re.I)
    if m:
        return f'页面URL含「{m.group(0)}」（{head[:120]}）'
    try:
        return str(page.evaluate(VERIFY_REASON_JS) or '')
    except Exception:
        return ''

WALL_DEBUG_JS = "() => {\n  const out = {url: location.href, iframes: [], overlays: []};\n  const vis = el => {\n    const st = getComputedStyle(el);\n    if (st.display === 'none' || st.visibility === 'hidden') return false;\n    if (Number(st.opacity) === 0) return false;\n    const r = el.getBoundingClientRect();\n    return r.width > 4 && r.height > 4;\n  };\n  for (const f of document.querySelectorAll('iframe')) {\n    const st = getComputedStyle(f);\n    const r = f.getBoundingClientRect();\n    out.iframes.push({\n      src: String(f.src || '').slice(0, 200),\n      w: Math.round(r.width), h: Math.round(r.height),\n      display: st.display, visibility: st.visibility, opacity: st.opacity,\n      visible: vis(f),\n    });\n  }\n  for (const el of document.querySelectorAll('body *')) {\n    const st = getComputedStyle(el);\n    if (st.position !== 'fixed') continue;\n    const r = el.getBoundingClientRect();\n    if (r.width * r.height < innerWidth * innerHeight * 0.5) continue;\n    out.overlays.push({\n      cls: String(el.className || '').slice(0, 120),\n      id: String(el.id || '').slice(0, 80),\n      bg: String(st.backgroundColor || ''),\n      opacity: st.opacity, display: st.display, visibility: st.visibility,\n    });\n  }\n  return out;\n}"

def wall_debug(page):
    '''墙命中取证明细（URL/iframe/遮罩候选）；失败返回空 dict。'''

    try:
        return page.evaluate(WALL_DEBUG_JS) or {}
    except Exception:
        return {}

def _record_wall(page, reason):
    '''把墙命中现场写进 events，便于下次抓现行（不抛异常）。

    file:// / data: / about: 是离线测试页面，不是真实业务页，不写 events ——
    否则测试会把假的“登录墙”混进用户看到的记录里。
    '''

    try:
        url = str(getattr(page, 'url', '') or '')
        if url.startswith(('file:', 'data:', 'about:')):
            return
        import events
        dbg = wall_debug(page)
        events.record('login_wall', reason=str(reason)[:300], url=str(dbg.get('url') or '')[:300], iframes=dbg.get('iframes'), overlays=dbg.get('overlays'))
        return
    except Exception:
        return

OVERLAY_JS = "() => {\n  const vis = el => {\n    const st = getComputedStyle(el);\n    if (st.display === 'none' || st.visibility === 'hidden') return false;\n    if (Number(st.opacity) === 0) return false;\n    const r = el.getBoundingClientRect();\n    return r.width * r.height >= innerWidth * innerHeight * 0.5;\n  };\n  for (const el of document.querySelectorAll('body *')) {\n    const st = getComputedStyle(el);\n    if (st.position !== 'fixed' || !vis(el)) continue;\n    const cls = String(el.className || '');\n    const bg = String(st.backgroundColor || '');\n    const m = bg.match(/rgba?\\(([^)]+)\\)/);\n    const p = m ? m[1].split(',').map(x => parseFloat(x)) : [];\n    const semi = p.length === 4 && p[3] > 0 && p[3] < 0.95;\n    if (/mask|overlay/i.test(cls)) {\n      return '全屏遮罩' + (cls ? '(' + cls.slice(0, 40) + ')' : '');\n    }\n    if (semi) return '全屏半透明遮罩';\n  }\n  return '';\n}"

def mask_reason(page):
    '''全屏遮罩描述；没有返回空串。仅作独立信号，不单独判登录。'''

    try:
        return str(page.evaluate(OVERLAY_JS) or '')
    except Exception:
        return ''

def _fallback_say(text):
    '''没有日志回调时把复核/判定写进 events（不许无记录地中止）。'''

    try:
        import events
        events.record('login_check', text=str(text)[:300])
        return
    except Exception:
        return

def login_guard(page, say=None, wait_secs=2.5, verify_wait=3.0):
    '''登录墙「先复核再停」：命中先 reload 一次重判，仍命中才返回 True。

    临时验证浮层（verify/captcha）不判登录墙：先等 verify_wait 秒再判一次，
    消失就继续；仍在才按「临时验证浮层未消失」停这一轮（原因前缀可区分）。
    复核与最终判定都会写日志（say 或 events），不允许无原因中止。
    '''

    say = say or _fallback_say
    vreason = verify_reason(page)
    if vreason:
        say(f'疑似临时验证浮层（{vreason}），等待 {verify_wait:.1f}s 后复核一次…')
        time.sleep(max(0.0, float(verify_wait)))
        vreason2 = verify_reason(page)
        if not vreason2:
            say('临时验证浮层已消失（按等待处理，不判登录墙），继续采集')
        else:
            _record_wall(page, vreason2)
            say(f'临时验证浮层仍在（{vreason2}），本轮停止（不判登录墙）')
            return True, '临时验证浮层未消失：' + vreason2
    reason = login_reason(page)
    if not reason:
        return (False, '')
    say(f'疑似登录墙（{reason}），reload 复核一次，等 {wait_secs:.1f}s 重判…')
    try:
        page.reload(wait_until='domcontentloaded', timeout=30000)
    except Exception as e:
        say(f'复核 reload 失败（{type(e).__name__}: {e}），按登录墙处理')
        _record_wall(page, reason)
        return True, reason
    time.sleep(max(0.0, float(wait_secs)))
    reason2 = login_reason(page)
    if reason2:
        _record_wall(page, reason2)
        say(f'复核后仍是登录墙（{reason2}），确认登录态失效，停止本轮')
        return True, reason2
    say('复核后登录墙已消失（首判为误判），继续采集')
    deadline = time.time() + 8
    while time.time() < deadline:
        try:
            text = page.inner_text('body') or ''
        except Exception:
            text = ''
        if len(text.strip()) >= 80:
            return (False, '')
        time.sleep(0.4)
    return (False, '')

def close_popups(page, points=(), rounds=3, say=None, notes=None, skip_login_check=False):
    '''关掉挡住图表的弹窗 / 浮层。

    返回 dict:
      closed  —— 这轮真正关掉 / 隐藏掉的个数
      login   —— 识别到登录墙（上层应停止采集并报「登录态失效」）
      login_reason —— 命中登录墙的具体原因（密码框/登录 iframe/正文词）
      unknown —— 清单里没收录的弹窗名称（只记录，没动手）
      notes   —— 跳过的原因（iframe / kpi / 清单未收录 / 总开关关闭）

    points 是准备悬停的坐标（可空：空了就按画布采样点自己找）。
    关闭按钮用真实鼠标点（DOM .click() 不是受信任事件，千川的关闭按钮
    多半不认），点完复核元素是否真的消失；没消失就再点一次，仍不行才隐藏
    （仅限清单里允许 hide 的类型），并记账。

    登录墙走「先复核再停」：命中先 reload 一次重判（popup.login_guard），
    复核后还在才算登录失效；skip_login_check=True 表示调用方刚复核过。
    '''

    note = notes if notes is not None else []
    out = {'closed': 0, 'login': False, 'login_reason': '', 'unknown': [], 'notes': note}
    if not _auto_close_enabled():
        if '总开关关闭' not in note:
            note.append('总开关关闭')
        return out
    if not skip_login_check:
        login, why = login_guard(page, say)
        if login:
            out['login'] = True
            out['login_reason'] = why
            if '登录/扫码/验证码墙' not in note:
                note.append(f'登录/扫码/验证码墙（{why}）')
            return out
    for _ in range(max(1, int(rounds))):
        try:
            pass
        except Exception:
            break
        try:
            scan = page.evaluate(SCAN_JS, {'points': [[float(x), float(y)] for x, y in points]}) or {}
        except Exception:
            break
        items = scan.get('items') or []
        for k in scan.get('skipped') or []:
            if k not in note:
                note.append(k)
        if not items:
            break
        progressed = False
        for item in items:
            pid = item.get('id')
            typ = _match_type(item)
            if typ and typ['action'] == 'abort':
                out['login'] = True
                out['login_reason'] = item.get('text') or typ['name']
                if typ['name'] not in note:
                    note.append(typ['name'])
                return out
            if typ is None:
                if item.get('kpi'):
                    if 'kpi' not in note:
                        note.append('kpi')
                    continue
            if typ is None:
                label = (item.get('text') or item.get('cls') or '')[:24]
                if label and label not in out['unknown']:
                    out['unknown'].append(label)
                continue
            if typ['key'] == 'generic_modal' and item.get('iframe'):
                if '含 iframe 的模态框未处理' not in note:
                    note.append('含 iframe 的模态框未处理')
                continue
            if not typ.get('auto', False):
                if typ['name'] not in note:
                    note.append(typ['name'])
                continue
            if typ['action'] == 'click':
                pos = item.get('close')
                if typ.get('close_sel') or typ.get('close_txt'):
                    try:
                        listed = page.evaluate(CLOSE_POS_JS, {'pid': pid, 'selectors': list(typ.get('close_sel') or ()), 'texts': list(typ.get('close_txt') or ())})
                    except Exception:
                        listed = None
                    if listed:
                        pos = listed
                if not pos:
                    continue
            closed = False
            for _try in (0, 1):
                try:
                    page.mouse.click(float(pos[0]), float(pos[1]))
                except Exception:
                    break
                time.sleep(0.3)
                try:
                    alive = bool(page.evaluate(ALIVE_JS, pid))
                except Exception:
                    alive = False
                if alive:
                    continue
                closed = True
                break
            if closed:
                out['closed'] += 1
                progressed = True
            else:
                msg = f'{typ['name']}：点了关闭按钮没关掉'
                if msg not in note:
                    note.append(msg)
            continue
            if typ['action'] != 'hide':
                continue
            try:
                hidden = bool(page.evaluate(HIDE_JS, pid))
            except Exception:
                hidden = False
            if not hidden:
                continue
            out['closed'] += 1
            progressed = True
            continue
        if not progressed:
            break
        time.sleep(0.3)
        continue
    login, why = login_guard(page, say)
    if login:
        out['login'] = True
        out['login_reason'] = why
        if '登录/扫码/验证码墙' not in note:
            note.append(f'登录/扫码/验证码墙（{why}）')
        return out
    try:
        n_mask = int(page.evaluate(MASK_JS) or 0)
    except Exception:
        n_mask = 0
    out['closed'] += n_mask
    if out['closed'] and say:
        try:
            say(f'已关闭遮挡弹窗/浮层 {out['closed']} 个')
        except Exception:
            pass
    if out['unknown'] and say:
        try:
            say('清单未收录的弹窗（未处理）：' + '、'.join(out['unknown']))
        except Exception:
            pass
        return out
    return out

