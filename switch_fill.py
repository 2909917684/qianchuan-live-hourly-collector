'''换播回填：把千川「素材→直播间画面」的整体消耗/整体成交金额写进飞书表。

为什么是「外面那个 overall-prom 页」而不是深色直播大屏的「素材表现」：
两块页面的「整体消耗/整体成交金额」不是一个口径（实测同一时刻差好几百），
用户明确要外面这个（千川乘方 素材 → 直播间画面）。

落表位置：该主播这一段的最后一行（换播点那一行，比如 10:13-11:07 的 11:07），
列按表头名字找：
  · 直投消耗
  · 直投整体GMV（有的表叫「用户实际支付金额」，用户确认是同一个东西）
'''

import re
import link_reader
from config_manager import ConfigManager
COST_HEADERS = ('直投消耗', '直投总消耗')
GMV_HEADERS = ('直投整体gmv', '直投gmv', '用户实际支付金额', '直投整体成交gmv', '直投整体成交金额', '直投成交金额', '直投成交gmv')
_TIME_HEADERS = ('时间', '时间段', '时段')
_ANCHOR_HEADERS = ('主播', '主播名')
_BAD_WORDS = ('单主播', '占比', '率', 'roi', '成本', '订单')
COST_POS = 19
GMV_POS = 20

def _norm(text):
    return link_reader._norm_header(text)

def _find_col(headers, names, bad_words=_BAD_WORDS, position=None, ok=None):
    '''统一走 link_reader.find_header_col（别名 + 归一化 + 位置兜底）。'''

    return link_reader.find_header_col(headers, names, bad_words=bad_words, position=position, position_ok=ok)

def _room_url(room):
    old = ConfigManager()
    return str(room.get('sheet_url') or old.get('feishu_url') or '').strip()

def _sheet_of_room(client, url, room):
    sp = client.resolve_spreadsheet_token(url)
    name = str(room.get('sheet_account') or room.get('name') or '').strip()
    if not name:
        raise RuntimeError('这间没配工作表名（sheet_account）')
    sheet = link_reader.match_sheet(client.list_sheets(sp), name)
    if sheet is None:
        raise RuntimeError(f'飞书表里找不到工作表「{name}」')
    return sp, sheet

def locate(room, switch_minute, prev_anchor):
    '''找到换播点那一行 +「直投消耗 / 直投整体GMV」两列。

    switch_minute 是距 0 点的分钟数（可 >=1440）；跨零点按 1440 取余比。
    prev_anchor 是上一任主播名字，用来防止同分钟有多段时写错行。
    '''

    cfg = ConfigManager()
    app_id = str(cfg.get('feishu_app_id') or '')
    app_secret = str(cfg.get('feishu_app_secret') or '')
    if not app_id or not app_secret:
        return {'ok': False, 'error': '还没配飞书 App ID / Secret'}
    url = _room_url(room)
    if not url:
        return {'ok': False, 'error': '这间没配飞书表链接'}
    client = link_reader.FeishuClient(app_id, app_secret)
    try:
        sp, sheet = _sheet_of_room(client, url, room)
    except link_reader.FeishuError as e:
        return {'ok': False, 'error': e.message}
    except Exception as e:
        return {'ok': False, 'error': f'{type(e).__name__}: {e}'}
    rows = client.read_values(sp, sheet['id'], 'A1:AZ120')
    if not rows:
        return {'ok': False, 'error': '工作表是空的'}
    headers = list(rows[0] or [])
    time_col = _find_col(headers, _TIME_HEADERS)
    anchor_col = _find_col(headers, _ANCHOR_HEADERS)
    cost_col = _find_col(headers, COST_HEADERS, position=COST_POS, ok=(lambda h: '消耗' in h and '直投' in h))
    gmv_col = _find_col(headers, GMV_HEADERS, position=GMV_POS, ok=(lambda h: ('gmv' in h or '成交' in h or '支付' in h) and '直投' in h))
    if cost_col is not None and gmv_col is None and cost_col < len(headers):
        h = _norm(headers[cost_col])
        if h and ('gmv' in h or '成交' in h or '支付' in h):
            gmv_col = cost_col + 1
    if gmv_col is not None and cost_col is None and gmv_col >= 2:
        h = _norm(headers[gmv_col - 2])
        if h and '消耗' in h and '直投' in h:
            cost_col = gmv_col - 1
    missing = []
    if time_col is None:
        missing.append('时间')
    if cost_col is None:
        missing.append('直投消耗')
    if gmv_col is None:
        missing.append('直投整体GMV/用户实际支付金额')
    if missing:
        return {'ok': False, 'error': '表头缺列：' + '、'.join(missing) + '（现有表头：' + '、'.join((str(h) for h in headers if h)) + '）'}
    tick = int(switch_minute) % 1440
    last_anchor = str(prev_anchor or '').strip()
    found = None
    for i in range(1, len(rows)):
        row = rows[i]
        rng = link_reader._parse_time_range(link_reader._cell(rows, i, time_col))
        if rng is None:
            continue
        if rng[1] // 60 % 1440 != tick:
            continue
        anchor = str(link_reader._cell(rows, i, anchor_col) or '').strip()
        if not anchor:
            for j in range(i - 1, 0, -1):
                prev = str(link_reader._cell(rows, j, anchor_col) or '').strip()
                if not prev:
                    continue
                anchor = prev
                break
        if last_anchor and anchor:
            if anchor != last_anchor:
                continue
        found = i, anchor
    if found is None:
        return {'ok': False, 'error': f'表里没找到结束于 {tick // 60}:{tick % 60:02d}、主播是「{prev_anchor}」的那一行'}
    i, anchor = found
    return {'ok': True, 'client': client, 'sp': sp, 'sheet': sheet, 'row': i + 1, 'anchor': anchor, 'time_text': str(link_reader._cell(rows, i, time_col) or ''), 'cost_col': cost_col, 'gmv_col': gmv_col}

def _col_letter(n):
    return link_reader._col_letter(n)

def write_direct(info, cost, gmv):
    '''把两个数写进定位好的那一行；两个列分开写，中间列一个字不动。'''

    client = info['client']
    sp = info['sp']
    sid = info['sheet']['id']
    row = info['row']
    spans = []
    for col, value, label in (info['cost_col'], cost, '直投消耗'), (info['gmv_col'], gmv, '直投整体GMV'):
        if value is not None:
            cell = f'{_col_letter(col)}{row}'
            client.write_values(sp, f'{sid}!{cell}:{cell}', [[value]])
            spans.append(f'{label}@{cell}')
    if not spans:
        return ''
    return f'{info['time_text']} 第{row}行：' + '、'.join(spans)

