'''直播间录入：用无头方舟自己把「投放账户 ID / 账户名 / 千川大屏链接」找出来。

背景：以前录入直播间得先开千川助手、手抄账户 ID；现在程序能自己开方舟
（无头）按名字搜行、点进大屏，把 aavid / anchorId / live_room_id 和整条
大屏 URL 一起带回来 —— 人只要填直播间名和店铺。

两个动作分开做，避免一次点太多：
  · find_accounts(keyword)  → 只搜行，返回 [{id, name}] 候选（不点开）
  · capture_dashboard(aavid) → 点这一行的「大屏」，返回 {url, aavid, anchor_id,
    live_room_id}；URL 里没有 aavid 时用行里的 ID 兜底。
'''

import re
import time
import urllib.parse
import ec_config
from browser import close, launch
from run_once import FANGZHOU_URL
from switch_test import (SCROLL_DOWN_JS, SCROLL_TOP_JS, _set_page_size)
ID_RE = re.compile('\\b\\d{8,20}\\b')
CELL_ID_RE = re.compile('ID\\s*[:：]\\s*(\\d{8,20})')
SKIP_CELLS = ('钱包', '广告有限公司', '服务商', '代理商', '代理')
SKIP_WORDS = ('消耗', '账户', 'ID', '名称', '合计', '预算', '余额', '状态', '操作', '投放', '直播', '广告', '计划')

def _row_text(row):
    try:
        return row.inner_text() or ''
    except Exception:
        return ''

def _cells_text(row):
    try:
        pass
    except Exception:
        return []
    try:
        return [str(x or '') for x in row.locator('td').all_inner_texts()]
    except Exception:
        return []

def _parse_cell(cell):
    '''账户列形如「官方旗舰店demo-产品A（新）
ID:1000000000000001」。'''

    match = CELL_ID_RE.search(cell or '')
    if not match:
        return ('', '')
    name = (cell or '').split('ID')[0].strip().splitlines()
    return match.group(1), name[-1].strip() if name else ''

def _parse_row(text, cells=None):
    '''认出投放账户 ID 和名字。

    方舟一行里有好几个 ID（服务商、千川钱包、代理），只有「XXX\\nID:数字」
    这一列是投放账户，而且钱包/代理那几列也带 ID —— 按关键词剔除，
    再取剩下的第一列，比"取最长的数字"可靠。
    '''

    for cell in cells or []:
        if 'ID' not in cell:
            if 'ＩＤ' not in cell:
                continue
        if any((word in cell for word in SKIP_CELLS)):
            continue
        aavid, name = _parse_cell(cell)
        if aavid:
            return aavid, name
    flat = ' '.join(str(text or '').split())
    ids = ID_RE.findall(flat)
    aavid = max(ids, key=len) if ids else ''
    name = ''
    for line in (text or '').splitlines():
        line = line.strip()
        if not line or ID_RE.fullmatch(line):
            continue
        if any((word in line for word in SKIP_WORDS)) and len(line) <= 6:
            continue
        if re.search('[\\u4e00-\\u9fa5A-Za-z]', line):
            name = line
            return aavid, name
    return aavid, name

def _open_fangzhou(cfg, log):
    '''开无头方舟，停在账户列表；返回 (pw, ctx, page)。'''

    acc = ec_config.account(cfg, 'fangzhou_1')
    pw, ctx = launch(acc['profile'], headless=True, log=log)
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    page.goto(FANGZHOU_URL, wait_until='domcontentloaded', timeout=60000)
    _set_page_size(page)
    for _ in range(40):
        if page.locator('tr[data-rowindex]').count():
            break
        time.sleep(1)
    if not page.locator('tr[data-rowindex]').count():
        close(pw, ctx)
        raise RuntimeError('方舟账户列表没出来（登录态可能失效，先去直播采集页检查）')
    return pw, ctx, page

def _iter_rows(page):
    '''把列表滚一遍，把所有行 locator 交给调用方（不重复、不丢）。'''

    page.evaluate(SCROLL_TOP_JS)
    time.sleep(0.8)
    seen = 0
    for _ in range(40):
        rows = page.locator('tr[data-rowindex]')
        total = rows.count()
        for idx in range(seen, total):
            yield rows.nth(idx)
        seen = total
        if not page.evaluate(SCROLL_DOWN_JS):
            return
        time.sleep(0.5)

def find_accounts(keyword, limit=10, log=None):
    '''按名字/ID 搜方舟账户行，返回 [{id, name}]（最多 limit 条）。'''

    emit = log or print
    cfg = ec_config.load()
    kw = str(keyword or '').strip()
    if not kw:
        raise ValueError('先填直播间名或账户 ID 的关键字')
    pw = ctx = None
    try:
        pw, ctx, page = _open_fangzhou(cfg, emit)
        time.sleep(2.0)
        for attempt in range(2):
            out, seen = [], set()
            for row in _iter_rows(page):
                text = _row_text(row)
                if kw.lower() not in text.lower():
                    continue
                aavid, name = _parse_row(text, _cells_text(row))
                if not aavid or aavid in seen:
                    continue
                seen.add(aavid)
                out.append({'id': aavid, 'name': name})
                if len(out) >= limit:
                    break
            if out or attempt:
                out
                try:
                    if pw is not None:
                        close(pw, ctx)
                        return
                except Exception:
                    pass
                return
            emit('第一遍没匹配到，等 3 秒再扫一遍…')
            time.sleep(3.0)
    finally:
        try:
            if pw is not None:
                close(pw, ctx)
        except Exception:
            pass
    return []

def list_all_accounts(limit=500, log=None):
    '''把方舟账户列表整表扫一遍，返回全部 [{id, name}]。

    「自动同步直播间」用：罗盘列出了在播场次，拿场次名来这里面找对应的
    投放账户，不用再一个个手搜。
    '''

    emit = log or print
    cfg = ec_config.load()
    pw = ctx = None
    out, seen = [], set()
    try:
        pw, ctx, page = _open_fangzhou(cfg, emit)
        time.sleep(2.0)
        page.evaluate(SCROLL_TOP_JS)
        time.sleep(0.8)
        for _ in range(40):
            rows = page.locator('tr[data-rowindex]')
            for idx in range(rows.count()):
                row = rows.nth(idx)
                aavid, name = _parse_row(_row_text(row), _cells_text(row))
                if not aavid or aavid in seen:
                    continue
                seen.add(aavid)
                out.append({'id': aavid, 'name': name})
                if len(out) >= limit:
                    break
            if len(out) >= limit or not page.evaluate(SCROLL_DOWN_JS):
                break
            time.sleep(0.4)
        emit(f'方舟账户列表：{len(out)} 个投放账户')
    finally:
        try:
            if pw is not None:
                close(pw, ctx)
        except Exception:
            pass
    return out

def capture_dashboard(aavid, log=None):
    '''点开这个账户的千川大屏，带回整条 URL 与三个 ID。'''

    emit = log or print
    cfg = ec_config.load()
    target_id = str(aavid or '').strip()
    if not target_id.isdigit():
        raise ValueError('账户 ID 必须是纯数字')
    pw = ctx = None
    try:
        try:
            pw, ctx, page = _open_fangzhou(cfg, emit)
            row = None
            for item in _iter_rows(page):
                if target_id not in _row_text(item):
                    continue
                row = item
                break
            if row is None:
                raise RuntimeError(f'方舟列表里没找到账户 {target_id}')
            row.scroll_into_view_if_needed()
            time.sleep(0.4)
            with page.context.expect_page(timeout=25000) as info:
                row.locator('div.sys-text-btn').first.click()
        finally:
            target = info.value
            target.wait_for_load_state('domcontentloaded', timeout=60000)
            time.sleep(2.0)
            url = target.url or ''
            query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
            url_aavid = (query.get('aavid') or [''])[0]
            anchor_id = (query.get('anchorId') or [''])[0]
            live_room_id = (query.get('live_room_id') or [''])[0]
            is_board = '/board-next' in url or 'board' in url.lower()
    finally:
        try:
            if pw is not None:
                close(pw, ctx)
        except Exception:
            pass
    return {'url': url, 'aavid': target_id, 'url_aavid': url_aavid, 'anchor_id': anchor_id, 'live_room_id': live_room_id, 'is_board': is_board, 'url_has_aavid': target_id in url}

