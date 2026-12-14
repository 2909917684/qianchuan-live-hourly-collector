'''按「排班」表生成某个直播间当天的分时表格。

排班表（直播间每日排班）结构：
    日期 | 星期 | 主播时间 | 主播时长 | 主播 | 目标gmv | ...
    100000 |      | 6:07-11:07 | 5      | 示例主播 | 100000 | ...

模板表（示例排版表 / 产品A）是一张已经写好公式的分时表。这里不重算
公式，直接往这张已有的工作表里写（不复制、不新建工作表，工作簿里的
工作表数量保持不变），只改：
  · 日期（A 列）
  · 主播（每个主播段的第一行）
  · 目标gmv（同上）
  · 时间（每行的分时段）
并把 总消耗 / 智能优惠券 / 平台补贴 / 百应大屏gmv / 直投消耗 /
直投整体GMV 这六列在生成的行里清空，留给采集回填。

「今日」以排班表里的日期为准：请求的日期排班里没有时，按表里最新的一天
生成（日志里会写明）。
'''

import re
import urllib.parse
from datetime import (date, datetime, timedelta)
import link_reader
import schedule_import
from config_manager import ConfigManager

class TodayTableError(Exception):
    '''生成失败，message 是给用户看的话。'''

    def __init__(self, message):
        super().__init__(message)
        self.message = message


class NoRoomSheet(TodayTableError):
    '''共用排班表里没有这间直播间的工作表（要走它自己的分时表兜底）。'''

BLANK_HEADERS = (('总消耗',), ('千川智能优惠卷', '千川智能优惠券', '智能优惠卷', '智能优惠券'), ('平台补贴金额', '平台补贴', '电商平台补贴金额'), ('百应大屏gmv', '百应大屏gmv金额', '用户实际支付金额'), ('直投消耗',), ('直投智能优惠券',), ('直投整体gmv', '直投整体成交gmv'), ('当前退货率', '累计退货率'))
_GMV_HEADERS = ('直投整体gmv', '用户实际支付金额', '直投整体成交gmv')
_TIME_HEADERS = ('主播时间', '开播时间', '上播时间', '时间')
_ANCHOR_HEADERS = ('主播',)
_TARGET_HEADERS = ('目标gmv',)
_DATE_HEADERS = ('日期',)
_SEG_COLORS = ('#E8F5E9', '#E3F2FD', '#FFF8E1', '#FCE4EC', '#EDE7F6', '#E0F7FA')

def _norm(text):
    return link_reader._norm_header(text)

def _client():
    cfg = ConfigManager()
    app_id = str(cfg.get('feishu_app_id') or '')
    app_secret = str(cfg.get('feishu_app_secret') or '')
    if not app_id or not app_secret:
        raise TodayTableError('还没配飞书 App ID / App Secret')
    return link_reader.FeishuClient(app_id, app_secret)

def _sheet_param(url):
    query = urllib.parse.parse_qs(urllib.parse.urlparse(str(url or '')).query)
    return (query.get('sheet') or [''])[0]

def _match_room_sheet(sheets, room):
    '''按直播间名/工作表名挑工作表；没有这间时返回 None。

    命中多张时：优先标题里没有日期后缀的原表；只有按日期复制出来的旧表时，
    取日期最新的那张，避免写进昨天那张。
    '''

    names = []
    for key in ('sheet_account', 'name', 'compass_room_name'):
        value = str(room.get(key) or '').strip()
        if value:
            names.append(value)
    flat_names = [re.sub('\\s+', '', n).lower() for n in names]
    def same(title):
        t = re.sub('\\s+', '', str(title or '')).lower()
        return bool(t) and any((t == n or t in n in t for n in flat_names))

    hits = [s for s in sheets if same(s.get('title'))]
    if not hits:
        return
    plain = [s for s in hits if not link_reader._title_day(s.get('title'))]
    if plain:
        return plain[0]
    dated = [s for s in hits if link_reader._title_day(s.get('title'))]
    if dated:
        dated.sort(key=(lambda s: link_reader._title_day(s.get('title'))))
        return dated[-1]
    return hits[0]

def _pick_sheet(sheets, url, room):
    '''挑工作表：直播间名/工作表名优先，其次链接里的 sheet=。

    排班表是一个工作簿里每个直播间一张；模板表也是。换直播间时只看
    aavid 不够，必须按名字挑对那张，不能拿产品A的表生成别人的。
    认不出时抛 NoRoomSheet，让调用方决定走不走「自己的分时表」兜底。
    '''

    got = _match_room_sheet(sheets, room)
    if got:
        return got
    sid = _sheet_param(url)
    for s in sheets:
        if not sid:
            continue
        if s.get('id') != sid:
            continue
        return s
    for s in sheets:
        if not sid:
            continue
        if str(s.get('id') or '') != sid:
            continue
        return s
    if len(sheets) == 1:
        return sheets[0]
    raise NoRoomSheet(f'链接里有多张工作表，认不出哪张是 「{room.get('sheet_account') or room.get('name') or ''}」的；把链接里的 sheet= 参数带上，或把工作表名改成和直播间一致')

def _cell_date(value):
    '''单元格 -> date。支持 Excel 序列号（100000）和 11.02 / 2026-11-02。'''

    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, (int, float)) and value > 40000:
        return date(1899, 12, 30) + timedelta(days=int(value))
    text = str(value or '').strip()
    if not text:
        return
    try:
        return schedule_import.parse_date(text)
    except Exception:
        return

def _date_serial(day):
    return (day - date(1899, 12, 30)).days

def _number(value):
    text = str(value or '').replace(',', '').strip()
    if not text:
        return
    try:
        f = float(text)
    except ValueError:
        return
    if f == int(f):
        return int(f)
    return f

def _fmt_clock(minutes):
    minutes = int(minutes)
    return f'{minutes // 60}:{minutes % 60:02d}'

def _fmt_pad(minutes):
    '''凌晨段按模板写法补零：01:07 / 02:07。'''

    minutes = int(minutes) % 1440
    return f'{minutes // 60:02d}:{minutes % 60:02d}'

def _fmt_range(start, end):
    '''分时段文本。跨零点按模板的写法：24:07-01:07、01:07-02:07。'''

    if start >= 1440 and end >= 1440:
        if start < 1500:
            left = f'{start // 60}:{start % 60:02d}'
        else:
            left = _fmt_pad(start)
        right = _fmt_pad(end)
    elif end >= 1440 and start < 1440:
        left = _fmt_clock(start)
        right = f'{end // 60}:{end % 60:02d}'
    else:
        left, right = _fmt_clock(start), _fmt_clock(end)
    return f'{left}-{right}'

def _parse_range(text):
    """'6:07-11:07' -> (367, 667)；跨零点结束自动 +1440。"""

    raw = str(text or '').strip().replace('：', ':')
    if '-' not in raw and '~' not in raw:
        return
    left, right = re.split('[-~]', raw, 1)
    try:
        h1, m1 = (int(x) for x in left.strip().split(':'))
        h2, m2 = (int(x) for x in right.strip().split(':'))
    except Exception:
        return
    start, end = h1 * 60 + m1, h2 * 60 + m2
    if end <= start:
        end += 1440
    return start, end

def _find_col(headers, names, bad=()):
    norm = [_norm(h) for h in headers]
    wants = [_norm(n) for n in names]
    for want in wants:
        for i, h in enumerate(norm):
            if h == want:
                if any((b in h for b in bad)):
                    continue
                return i + 1
    for want in wants:
        for i, h in enumerate(norm):
            h = norm[i]
            if not h:
                continue
            if want in h:
                if any((b in h for b in bad)):
                    continue
                return i + 1

def _find_cols(headers, names, bad=()):
    '''同一表头可能在模板里出现两次（如 19/29 都是「直投消耗」），全部返回。'''

    norm = [_norm(h) for h in headers]
    wants = [_norm(n) for n in names]
    exact = [i + 1 for i, h in enumerate(norm)
         if h
         if h in wants
         if not any((b in h for b in bad))]
    if exact:
        return exact
    got = []
    for want in wants:
        for i, h in enumerate(norm):
            if not h:
                continue
            if want in h:
                if any((b in h for b in bad)):
                    continue
                if i + 1 not in got:
                    got.append(i + 1)
    return got

def _header_row(rows, keys):
    '''找表头行（0 基）。keys 是必须在同一行出现的表头。'''

    wants = [_norm(k) for k in keys]
    for i, row in enumerate(rows or []):
        norm = [_norm(h) for h in row or []]
        if not all((any((w == h for h in norm)) for w in wants)):
            continue
        return i

def _sheet_anchors(rows):
    '''一张排班工作表 → (主播段列表, 表头行原文)。

    表头行、列位置、时间区间、日期解析全在这里；「今日表格」和「生成排班」
    都调这一个函数，避免两条路径认表规则不一致。
    '''

    if not rows:
        return [], None
    hr = _header_row(rows, ('主播', '目标gmv'))
    if hr is None:
        hr = _header_row(rows, ('主播', '时间'))
    if hr is None:
        return [], None
    heads = rows[hr] or []
    tcol = _find_col(heads, _TIME_HEADERS)
    acol = _find_col(heads, _ANCHOR_HEADERS)
    gcol = _find_col(heads, _TARGET_HEADERS)
    dcol = _find_col(heads, _DATE_HEADERS) or 1
    if tcol is None or acol is None:
        return [], heads
    items = []
    last_day = None
    last_anchor = ''
    for i in range(hr + 1, len(rows)):
        row = rows[i] or []
        raw_day = row[dcol - 1] if len(row) >= dcol else None
        got_day = _cell_date(raw_day)
        if got_day:
            if last_day and got_day != last_day:
                last_anchor = ''
            last_day = got_day
        rng = _parse_range(row[tcol - 1] if len(row) >= tcol else '')
        raw_name = row[acol - 1] if len(row) >= acol else ''
        name = str(raw_name if raw_name is not None else '').strip()
        if name.lower() in ('none', 'nan'):
            name = ''
        if name:
            last_anchor = name
        else:
            name = last_anchor
        if not rng and not name:
            text = str(raw_day or '').strip()
            if text and _cell_date(text) is None:
                return items, heads
            continue
        if not rng or not name:
            continue
        target = _number(row[gcol - 1]) if gcol and len(row) >= gcol else None
        items.append({'day': last_day, 'anchor': name, 'start': rng[0], 'end': rng[1], 'target': target})
        continue
    return items, heads

def read_all_rooms(url, log=None):
    '''读排班表里的所有直播间（一张工作表 = 一间）。

    返回 (rooms, empty)：rooms 里每项是
    {title, header, dates, anchors}；empty 是没有排班数据被跳过的工作表名。
    '''

    say = log or (lambda _t: None)
    client = _client()
    sp = client.resolve_spreadsheet_token(url)
    sheets = client.list_sheets(sp)
    rooms, empty = [], []
    for sheet in sheets:
        title = sheet.get('title') or ''
        rows = client.read_values(sp, sheet['id'], 'A1:AZ80')
        items, heads = _sheet_anchors(rows or [])
        if not heads or not items:
            empty.append(title)
            continue
        rooms.append({'title': title, 'header': heads, 'dates': sorted({it['day'] for it in items if it['day']}), 'anchors': items})
        say(f'排班表「{title}」：{len(items)} 个主播段')
    return rooms, empty

def _read_schedule(client, url, room, day, log):
    '''读排班表里这个直播间、这一天的每个主播段。'''

    sp = client.resolve_spreadsheet_token(url)
    sheets = client.list_sheets(sp)
    sheet = _pick_sheet(sheets, url, room)
    rows = client.read_values(sp, sheet['id'], 'A1:AZ80')
    if not rows:
        raise TodayTableError('排班表是空的')
    items, heads = _sheet_anchors(rows)
    if heads is None:
        raise TodayTableError(f'排班表里找不到「主播 / 主播时间 / 目标gmv」表头；工作表「{sheet.get('title')}」的表头是：' + '、'.join((str(h) for h in rows[0] or [] if h)))
    if not items:
        raise TodayTableError(f'排班表「{sheet.get('title')}」里没读到主播时段')
    dates = {it['day'] for it in items if it['day']}
    if not dates:
        picked_day = day
        anchors = list(items)
    else:
        picked_day = day if day in dates else max(dates)
        if picked_day != day:
            log(f'排班里没有 {day:%Y-%m-%d}，表里最新是 {picked_day:%Y-%m-%d}，按最新这一天生成')
        anchors = [it for it in items if it['day'] == picked_day]
    if not anchors:
        raise TodayTableError(f'排班表里 {picked_day:%Y-%m-%d} 没有主播时段')
    return sheet, anchors, picked_day

def _read_own_schedule(client, room, day, log):
    '''共用排班表里没有这间的工作表时，读它自己的分时表、只取这一天的行。

    分时表是程序自己写的那本（room.sheet_url，没配就用 feishu_url），
    里面一行一个时段、带日期。这里只认 `day` 这一天的行，不拿昨天/最新
    一天顶上来 —— today 的时段必须来自 today。
    '''

    name = str(room.get('sheet_account') or room.get('name') or '').strip()
    own_url = str(room.get('sheet_url') or '').strip()
    if not own_url:
        own_url = str(ConfigManager().get('feishu_url', '') or '').strip()
    if not own_url:
        raise TodayTableError(f'排班里没有「{name}」的工作表，也没有分时表（这间没配置自己的分时表链接），本轮不生成')
    sp = client.resolve_spreadsheet_token(own_url)
    sheets = client.list_sheets(sp)
    sheet = _match_room_sheet(sheets, room)
    if not sheet:
        raise TodayTableError(f'排班里没有「{name}」的工作表，也没有分时表（自己的分时表里没有「{name}」这张），本轮不生成')
    rows = client.read_values(sp, sheet['id'], 'A1:AZ80')
    items, heads = _sheet_anchors(rows or [])
    if heads is None:
        raise TodayTableError(f'排班里没有「{name}」的工作表；自己的分时表「{sheet.get('title')}」里也找不到「日期 / 主播时间 / 主播」表头')
    anchors = [it for it in items if it.get('day') == day]
    if not anchors:
        days = sorted({it['day'] for it in items if it.get('day')})
        tail = '、'.join((d.strftime('%m.%d') for d in days[-3:])) if days else '没有可解析的日期'
        raise TodayTableError(f'排班里没有「{name}」的工作表；自己的分时表「{sheet.get('title')}」里也没有 {day:%Y-%m-%d} 的时段（表里是 {tail}），本轮不生成')
    log(f'共用排班表里没有「{name}」的工作表，改用这间自己的分时表「{sheet.get('title')}」，只取 {day:%Y-%m-%d} 的时段')
    return sheet, anchors, day

def _segments(anchors):
    '''每个主播段按 1 小时切行（跨零点用 24:xx / 01:xx 写法）。'''

    out = []
    for item in anchors:
        cur, end = item['start'], item['end']
        while cur < end:
            seg_end = min(cur + 60, end)
            out.append({'anchor': item['anchor'], 'target': item['target'], 'start': cur, 'end': seg_end})
            cur = seg_end
    return out

def _template_rows(client, sp, sheet_id):
    '''读模板：返回值/公式两套，找表头行、数据行数、时间列、主播分段。'''

    values = client.read_values(sp, sheet_id, 'A1:AZ80')
    formulas = client.read_values(sp, sheet_id, 'A1:AZ80', value_render_option='Formula')
    if not values:
        raise TodayTableError('模板表是空的')
    hr = _header_row(values, ('主播', '时间'))
    if hr is None:
        raise TodayTableError('模板表里找不到「主播 / 时间」表头；表头是：' + '、'.join((str(h) for h in values[0] or [] if h)))
    heads = values[hr] or []
    tcol = _find_col(heads, ('时间',))
    if tcol is None:
        raise TodayTableError('模板表缺「时间」列')
    start_row = hr + 1
    anchor_col = _find_col(heads, _ANCHOR_HEADERS)
    date_col = _find_col(heads, _DATE_HEADERS) or 1
    def next_block(i):
        '''表可能是「一天一块」往上插的：日期列又出现日子就是下一块的开始。'''

        if i == start_row:
            return False
        row = values[i] or []
        return bool(_cell_date(row[date_col - 1] if len(row) >= date_col else None))

    cap = 0
    for i in range(start_row, len(values)):
        row = values[i] or []
        if next_block(i):
            break
        if _parse_range(row[tcol - 1] if len(row) >= tcol else ''):
            cap += 1
        else:
            break
    formula_cap = 0
    for i in range(start_row, len(formulas)):
        if next_block(i):
            break
        frow = formulas[i] or []
        if any((isinstance(c, str) and c.startswith('=') for c in frow)):
            formula_cap += 1
        else:
            break
    cap = max(cap, formula_cap)
    if cap <= 0:
        raise TodayTableError('模板表里没有可用的分时段行（时间列为空）')
    return {'header_row': hr, 'start_row': start_row, 'cap': cap, 'values': values, 'formulas': formulas, 'head': heads, 'time_col': tcol, 'date_col': date_col, 'segments': _segments_of_block(start_row + 1, cap, values, anchor_col)}

def _shift_rows(matrix, at_row, count):
    '''把矩阵整体下移 count 行（在 1 基第 at_row 行前插入 count 个空行）。

    飞书插行后旧公式的引用会自己跟着走（=A3*2 变成 =A5*2），这里在内存里
    同样平移：行号 >= at_row 的引用 +count，表头那行不动。
    '''

    width = max((len(r or []) for r in matrix), default=0)
    blank = [[None] * width for _ in range(count)]
    def bump(cell):
        if not (isinstance(cell, str) and cell.startswith('=')):
            return cell
        return _REF_RE.sub((lambda m: f'{m.group(1)}{m.group(2)}{m.group(3)}{int(m.group(4)) + count}' if int(m.group(4)) >= at_row else m.group(0)), cell)

    below = [[bump(cell) for cell in row or []] for row in matrix[at_row - 1:]]
    return list(matrix[:at_row - 1]) + blank + below

_REF_RE = re.compile('(\\$?)([A-Z]{1,3})(\\$?)(\\d+)')

def _segments_of_block(start_row, cap, values, anchor_col):
    '''模板数据区按「主播」列切段，返回 [(起行, 止行)]（1 基行号）。

    模板的公式只按「自己那套分段」写的：D/I/J/W/X 这些列引用的是
    「本段第一行 / 上一段最后一行 / 本段最后一行」，分段一变公式就得重排。
    '''

    starts = [start_row]
    if anchor_col:
        for i in range(1, cap):
            r = start_row + i
            row = values[r - 1] if r - 1 < len(values) else []
            cell = row[anchor_col - 1] if len(row) >= anchor_col else None
            if str(cell if cell is not None else '').strip():
                starts.append(r)
    out = []
    for idx, s in enumerate(starts):
        e = starts[idx + 1] - 1 if idx + 1 < len(starts) else start_row + cap - 1
        out.append((s, e))
    return out

def _hour_blocks(segs, start_row):
    '''本次排班按主播切成 [(起行, 止行)]（1 基行号），跟 segs 一一对应。'''

    blocks = []
    last = None
    for idx, s in enumerate(segs):
        if s['anchor'] == last:
            continue
        if blocks:
            blocks[-1] = blocks[-1][0], start_row + idx - 1
        blocks.append((start_row + idx, None))
        last = s['anchor']
    if blocks:
        blocks[-1] = blocks[-1][0], start_row + len(segs) - 1
    return blocks

def _block_at(blocks, row):
    for idx, (s, e) in enumerate(blocks):
        if s <= row <= e:
            return row
    return len(blocks) - 1, blocks[-1]

def _cell(matrix, row, col):
    if row - 1 < 0 or row - 1 >= len(matrix):
        return
    r = matrix[row - 1] or []
    if len(r) >= col:
        return r[col - 1]

def _formula_columns(formulas, start_row, cap):
    '''数据区里带公式的列（1 基列号）。只有这些列会重排/往下补。'''

    cols = []
    for i in range(start_row, start_row + cap):
        for j, cell in enumerate(formulas[i - 1] if i - 1 < len(formulas) else []):
            if not isinstance(cell, str):
                continue
            if not cell.startswith('='):
                continue
            if j + 1 not in cols:
                cols.append(j + 1)
    return sorted(cols)

def _shape(formula):
    '''公式的「形状」：把行号抹成 #，用来比较几段的写法是不是同一套。'''

    return _REF_RE.sub((lambda m: f'{m.group(1)}{m.group(2)}{m.group(3)}#'), formula)

def _proto_cell(formulas, segs, pool, off, col):
    '''挑模板代表格：同段内同偏移；几段写法不一致时取出现最多的那一种。'''

    counts, first = {}, {}
    for idx in pool:
        ts, te = segs[idx]
        tr = min(ts + off, te)
        cell = _cell(formulas, tr, col)
        if not (isinstance(cell, str) and cell.startswith('=')):
            continue
        key = _shape(cell)
        counts[key] = counts.get(key, 0) + 1
        first.setdefault(key, (tr, (ts, te), cell))
    if not counts:
        return
    best, best_n = None, 0
    for key in counts:
        if counts[key] > best_n:
            best, best_n = key, counts[key]
    return first[best]

def _retarget(formula, old_row, old_seg, new_row, new_seg):
    '''把模板公式换到新分段/新行上：行号跟着段首、段尾、上一行一起平移。'''

    old_s, old_e = old_seg
    new_s, new_e = new_seg
    table = {old_e: new_e, old_s: new_s, old_row: new_row}
    table.setdefault(old_row - 1, new_row - 1)
    table.setdefault(old_s - 1, new_s - 1)
    def repl(m):
        if m.group(3):
            return m.group(0)
        row = int(m.group(4))
        if row not in table:
            return m.group(0)
        return f'{m.group(1)}{m.group(2)}{table[row]}'

    return _REF_RE.sub(repl, formula)

def _segment_merge_cols(client, sp, sheet_id, info):
    '''模板里「按主播段合并」的列（1 基列号）：表头以下、纵向多行的合并块。

    日期列那种盖住整张表的合并不算 —— 写日期本来就只写左上角。
    '''

    try:
        merges = (client.sheet_merges(sp) or {}).get(sheet_id) or []
    except (AttributeError, link_reader.FeishuError):
        return []
    cols = []
    for m in merges:
        if m['cols'] != 1 or m['rows'] < 2:
            continue
        if m['row'] < info['start_row']:
            continue
        if m['rows'] >= info['cap']:
            continue
        if m['col'] + 1 not in cols:
            cols.append(m['col'] + 1)
    return cols

def _unmerge_segments(client, sp, sheet_id, info, cols, say):
    if not cols:
        return
    try:
        merges = (client.sheet_merges(sp) or {}).get(sheet_id) or []
    except (AttributeError, link_reader.FeishuError):
        return
    for m in merges:
        if m['cols'] != 1 or m['rows'] < 2:
            continue
        if m['row'] < info['start_row'] or m['col'] + 1 not in cols:
            continue
        if m['rows'] >= info['cap']:
            continue
        letter = link_reader._col_letter(m['col'] + 1)
        rng = f'{sheet_id}!{letter}{m['row'] + 1}:{letter}{m['row'] + m['rows']}'
        try:
            client.unmerge_cells(sp, rng)
        except link_reader.FeishuError as exc:
            say(f'  取消合并 {rng} 失败（不影响数值）：{exc}')
            continue
        except AttributeError:
            return

def _merge_segments(client, sp, sheet_id, cols, blocks, say):
    if not cols:
        return
    for col in cols:
        letter = link_reader._col_letter(col)
        for s, e in blocks:
            if e <= s:
                continue
            try:
                client.merge_cells(sp, f'{sheet_id}!{letter}{s}:{letter}{e}')
            except link_reader.FeishuError as exc:
                say(f'  合并 {letter}{s}:{letter}{e} 失败（不影响数值）：{exc}')
                continue
            except AttributeError:
                return

def _paint_segments(client, sp, sheet_id, blocks, width, say):
    '''每个主播段换一种底色，不然整块一个颜色看不出换人。'''

    last = link_reader._col_letter(max(int(width or 0), 1))
    for i, (a, b) in enumerate(blocks):
        color = _SEG_COLORS[i % len(_SEG_COLORS)]
        try:
            client.set_background(sp, [f'{sheet_id}!A{a}:{last}{b}'], color)
        except link_reader.FeishuError as exc:
            say(f'  上底色失败（不影响数值）：{exc}')
            return
        except AttributeError:
            return

def _is_text_formula(value):
    '''单元格里是不是「写着 = 开头、但其实是纯文本」的死公式。

    往飞书 values 接口写字符串 "=A1*2" 只会存成一句话，永远不计算；
    真公式必须写 {"type": "formula", "text": "=A1*2"}。这里用来认出
    之前被写坏的那种单元格，下次生成时重写成真公式。
    '''

    return isinstance(value, str) and value.lstrip().startswith('=')

def _has_dead_formulas(info):
    '''模板数据区里有没有纯文本死公式。'''

    start = info['start_row'] + 1
    for row in range(start, start + info['cap']):
        cells = info['values'][row - 1] if row - 1 < len(info['values']) else []
        if any((_is_text_formula(cell) for cell in cells)):
            return True
    return False

def _grow_rows(client, sp, sheet_id, info, n, say):
    '''模板行数不够时往下插行：新行继承上一行样式（底色、30.0万 这种格式）。'''

    extra = n - info['cap']
    if extra <= 0:
        return
    end = info['start_row'] + info['cap']
    try:
        client.insert_rows(sp, sheet_id, end + 1, extra)
    except AttributeError:
        say(f'模板只有 {info['cap']} 行，这次要 {n} 行；当前飞书客户端不支持插行，新行没有模板样式')
    except link_reader.FeishuError as exc:
        say(f'插入 {extra} 行失败（新行没有模板样式，数值照常）：{exc}')
    say(f'模板只有 {info['cap']} 行，在第 {end} 行后插入 {extra} 行（继承样式）')
    _extend_block_merges(client, sp, sheet_id, info, n, say)

def _extend_block_merges(client, sp, sheet_id, info, n, say):
    '''整块合并（日期列那种盖住所有数据行的）跟着扩到新行数。'''

    try:
        merges = (client.sheet_merges(sp) or {}).get(sheet_id) or []
    except (AttributeError, link_reader.FeishuError):
        return
    start = info['start_row'] + 1
    for m in merges:
        if m['cols'] == 1:
            if m['rows'] < info['cap'] or m['row'] + 1 != start:
                continue
            if m['rows'] == n:
                continue
            letter = link_reader._col_letter(m['col'] + 1)
            old = f'{sheet_id}!{letter}{start}:{letter}{start + m['rows'] - 1}'
            new = f'{sheet_id}!{letter}{start}:{letter}{start + n - 1}'
            try:
                client.unmerge_cells(sp, old)
                client.merge_cells(sp, new)
            except link_reader.FeishuError as exc:
                say(f'  扩展合并 {new} 失败（不影响数值）：{exc}')
                continue

def _fill_block(client, sp, sheet_id, start, blocks, old_segs, formulas, values, say):
    '''按 blocks 的分段，把 old_segs 里的公式原型重排到 [start, ...) 这块里。

    模板的公式是按它自己那套分段写的（每个主播几行、D/I/J/W/X 引用的是
    本段首行、上一段末行、本段末行），所以行数或分段一变，公式必须跟着
    改 —— 等价于手工「把公式往下拉 + 调分段」，这里自动做掉。
    '''

    n = blocks[-1][1] - start + 1
    first, last = old_segs[0][0], old_segs[-1][1]
    cols = _formula_columns(formulas, first, last - first + 1)
    if not cols:
        say('模板里没有公式，只写排班')
        return n
    wrote = 0
    for col in cols:
        letter = link_reader._col_letter(col)
        run = []
        for row in range(start, start + n):
            seg_idx, new_seg = _block_at(blocks, row)
            off = row - new_seg[0]
            pool = [0] if seg_idx == 0 or len(old_segs) == 1 else list(range(1, len(old_segs)))
            proto = _proto_cell(formulas, old_segs, pool, off, col)
            cur = _cell(formulas, row, col)
            dead = _is_text_formula(_cell(values, row, col))
            if proto:
                old_row, old_seg, text = proto
                want = _retarget(text, old_row, old_seg, row, new_seg)
                changed = cur != want or dead
                payload = [{'type': 'formula', 'text': want}]
            else:
                changed = cur is not None or dead
                payload = [None]
            if changed:
                run.append((row, payload))
            else:
                if not run:
                    continue
                wrote += _write_run(client, sp, sheet_id, letter, run)
                run = []
        if not run:
            continue
        wrote += _write_run(client, sp, sheet_id, letter, run)
        continue
    say(f'公式：按 {len(blocks)} 段排 {n} 行（改了 {wrote} 格）')
    return n

def _relayout_rows(client, sp, sheet_id, info, blocks, say):
    '''写回原位置：把这一块的公式按本次分段重排，行数不够时往下补齐。'''

    start = info['start_row'] + 1
    n = blocks[-1][1] - start + 1
    old_segs = info['segments'] or [(start, start + info['cap'] - 1)]
    if not _formula_columns(info['formulas'], start, info['cap']):
        say(f'模板里没有公式，只按 {n} 行补空行')
        return n
    if n > info['cap']:
        _grow_rows(client, sp, sheet_id, info, n, say)
    merge_cols = _segment_merge_cols(client, sp, sheet_id, info)
    _unmerge_segments(client, sp, sheet_id, info, merge_cols, say)
    _fill_block(client, sp, sheet_id, start, blocks, old_segs, info['formulas'], info['values'], say)
    _merge_segments(client, sp, sheet_id, merge_cols, blocks, say)
    return n

def _insert_day_block(client, sp, sheet_id, info, start, blocks, date_col, say):
    '''在表头下面向上插入一块新的一天，旧数据整体往下保留。

    插行后飞书会自己把旧块的公式和合并整体下移（实测），所以这里只需要：
    插 n 行 → 拿旧块当原型补新块的公式 → 合并新块（日期列 + 分段列）。
    '''

    n = blocks[-1][1] - start + 1
    old_cap = info['cap']
    old_segs = info['segments'] or [(start, start + old_cap - 1)]
    seg_cols = _segment_merge_cols(client, sp, sheet_id, info)
    client.insert_rows(sp, sheet_id, start, n, inherit_style='AFTER')
    _fill_block(client, sp, sheet_id, start, blocks, [(a + n, b + n) for a, b in old_segs], _shift_rows(info['formulas'], start, n), _shift_rows(info['values'], start, n), say)
    letter = link_reader._col_letter(date_col)
    try:
        client.merge_cells(sp, f'{sheet_id}!{letter}{start}:{letter}{start + n - 1}')
    except link_reader.FeishuError as exc:
        say(f'  合并日期列失败（不影响数值）：{exc}')
    except AttributeError:
        pass
    while True:
        _merge_segments(client, sp, sheet_id, seg_cols, blocks, say)
        return n

def _write_run(client, sp, sheet_id, letter, run):
    r1, r2 = run[0][0], run[-1][0]
    client.write_values(sp, f'{sheet_id}!{letter}{r1}:{letter}{r2}', [v for _, v in run])
    return len(run)

def _with_sheet(url, sheet_id):
    parts = urllib.parse.urlsplit(str(url))
    query = urllib.parse.parse_qs(parts.query, keep_blank_values=True)
    query['sheet'] = [sheet_id]
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(query, doseq=True), parts.fragment))

def _clear_range(client, sp, sheet_id, rng, rows, cols):
    '''清一块。飞书接受 null 就写 null；不接受退回空字符串。'''

    values = [[None] * cols for _ in range(rows)]
    try:
        client.write_values(sp, f'{sheet_id}!{rng}', values)
    except link_reader.FeishuError:
        _
        _ = client.write_values
        None(None, client, sp)

def generate(schedule_url, template_url, room, day, log=None, anchors=None):
    '''把排班写进模板工作簿里已有的那张工作表，返回 {ok, sheet_title, ...}。

    room 是直播间配置 dict（至少有 name / sheet_account）；
    day 是 date；排班里没有这一天时按表里最新的一天生成。
    anchors 由调用方直接给（在线填入的排班），给了就不读飞书排班表。
    '''

    say = log or (lambda _t: None)
    if not str(template_url or '').strip():
        raise TodayTableError('先填模板链接')
    day = day or date.today()
    client = _client()
    if anchors:
        picked_day = day
        sched_title = '在线填入排班'
        say(f'① 用在线填入的排班：{len(anchors)} 个主播段（{picked_day:%Y-%m-%d}）')
    else:
        if not str(schedule_url or '').strip():
            raise TodayTableError('先填排班链接')
        say('① 读排班表…')
        try:
            sched_sheet, anchors, picked_day = _read_schedule(client, schedule_url, room, day, say)
        except NoRoomSheet:
            name = room.get('sheet_account') or room.get('name') or ''
            say(f'共用排班表里没有「{name}」的工作表，改用它自己的分时表兜底…')
            sched_sheet, anchors, picked_day = _read_own_schedule(client, room, day, say)
        sched_title = sched_sheet.get('title')
    segs = _segments(anchors)
    say(f'排班：{sched_title} {picked_day:%Y-%m-%d}，{len(anchors)} 个主播、{len(segs)} 行')
    say('② 读模板表…')
    tpl_sp = client.resolve_spreadsheet_token(template_url)
    tpl_sheets = client.list_sheets(tpl_sp)
    tpl = _pick_sheet(tpl_sheets, template_url, room)
    info = _template_rows(client, tpl_sp, tpl['id'])
    n = len(segs)
    start = info['start_row'] + 1
    blocks = _hour_blocks(segs, start)
    heads = info['head']
    date_col = info['date_col']
    anchor_col = _find_col(heads, _ANCHOR_HEADERS) or 2
    target_col = _find_col(heads, _TARGET_HEADERS) or 3
    time_col = info['time_col']
    sheet_id, sheet_title = tpl['id'], tpl.get('title') or ''
    top_day = None
    for i in range(info['start_row'], min(len(info['values']), info['start_row'] + info['cap'])):
        row = info['values'][i] or []
        got = _cell_date(row[date_col - 1] if len(row) >= date_col else None)
        if not got:
            continue
        top_day = got
        break
    inserted = bool(top_day and top_day != picked_day)
    laid_out = False
    if inserted:
        say(f'模板：「{sheet_title}」顶层是 {top_day:%m.%d} 的，本次生成 {picked_day:%m.%d} 的 {n} 行')
        say(f'③ 在「{sheet_title}」第 {start} 行向上插入 {n} 行（旧数据整体往下保留）…')
        _insert_day_block(client, tpl_sp, sheet_id, info, start, blocks, date_col, say)
        info['cap'] = n
    else:
        say(f'模板：{tpl.get('title')}，现有 {info['cap']} 行公式')
        broken = _has_dead_formulas(info)
        laid_out = blocks != info['segments'] or n > info['cap'] or broken
        if laid_out:
            why = []
            if n > info['cap']:
                why.append(f'本次要 {n} 行，模板只有 {info['cap']} 行')
            if blocks != info['segments']:
                why.append('主播分段和模板原来的不一样')
            if broken:
                why.append('有公式被存成了纯文本，重写成真公式')
            say('重排模板公式（' + '；'.join(why) + '）…')
            _relayout_rows(client, tpl_sp, sheet_id, info, blocks, say)
            info['cap'] = max(info['cap'], n)
        elif n < info['cap']:
            say(f'提示：模板有 {info['cap']} 行，本次只用到 {n} 行，多出来的行会清掉排班和时间（公式保留）')
        say(f'③ 写入原有工作表「{sheet_title}」（不新建工作表）…')
    old_days = set()
    for i in range(info['start_row'], min(len(info['values']), info['start_row'] + info['cap'])):
        row = info['values'][i] or []
        got = _cell_date(row[date_col - 1] if len(row) >= date_col else None)
        if got:
            old_days.add(got)
    stale = sorted((d for d in old_days if d != picked_day))
    if stale and not inserted:
        say('注意：这张表原来是 ' + '、'.join((d.strftime('%m.%d') for d in stale)) + f' 的数据，本次按 {picked_day:%m.%d} 覆盖写入（不新建工作表）')
    say('④ 写日期/主播/目标gmv/时间…')
    if laid_out:
        for col in anchor_col, target_col:
            letter = link_reader._col_letter(col)
            _clear_range(client, tpl_sp, sheet_id, f'{letter}{start}:{letter}{start + n - 1}', n, 1)
    client.write_values(tpl_sp, f'{sheet_id}!{link_reader._col_letter(date_col)}{start}:{link_reader._col_letter(date_col)}{start}', [[_date_serial(picked_day)]])
    client.write_values(tpl_sp, f'{sheet_id}!{link_reader._col_letter(time_col)}{start}:{link_reader._col_letter(time_col)}{start + n - 1}', [[_fmt_range(s['start'], s['end'])] for s in segs])
    block_rows = []
    last_anchor = None
    for idx, s in enumerate(segs):
        if s['anchor'] != last_anchor:
            block_rows.append(start + idx)
            last_anchor = s['anchor']
    for idx, s in enumerate(segs):
        if start + idx in block_rows:
            r = start + idx
            client.write_values(tpl_sp, f'{sheet_id}!{link_reader._col_letter(anchor_col)}{r}:{link_reader._col_letter(anchor_col)}{r}', [[s['anchor']]])
            if s['target'] is not None:
                client.write_values(tpl_sp, f'{sheet_id}!{link_reader._col_letter(target_col)}{r}:{link_reader._col_letter(target_col)}{r}', [[s['target']]])
    say('每个主播段上不同底色…')
    _paint_segments(client, tpl_sp, sheet_id, blocks, len(heads or []), say)
    say('⑤ 清空新表的数据列（整张表的所有数据行）…')
    formula_cells = info['formulas']
    cleared = []
    for aliases in BLANK_HEADERS:
        label = aliases[0]
        cols = _find_cols(heads, aliases, bad=('占比', 'roi', '单主播'))
        if not cols:
            say(f'  {label}：模板里没有这一列，跳过')
            continue
        has_formula = False
        for col in cols:
            for i in range(info['start_row'], info['start_row'] + info['cap']):
                rowf = formula_cells[i] if i < len(formula_cells) else []
                cell = rowf[col - 1] if len(rowf) >= col else None
                if not isinstance(cell, str):
                    continue
                if not cell.startswith('='):
                    continue
                has_formula = True
                break
            if has_formula:
                break
        if has_formula:
            say(f'  {label}：这列是公式，保留不删')
            continue
        r1 = start + info['cap'] - 1
        for col in cols:
            rng = f'{link_reader._col_letter(col)}{start}:{link_reader._col_letter(col)}{r1}'
            _clear_range(client, tpl_sp, sheet_id, rng, info['cap'], 1)
        cleared.append(label)
        continue
    say('清空：' + ('、'.join(cleared) if cleared else '无'))
    extra = info['cap'] - n
    if extra > 0:
        say('⑥ 清多余行的排班信息…')
        r0 = start + n
        r1 = start + info['cap'] - 1
        for col in date_col, anchor_col, target_col, time_col:
            _clear_range(client, tpl_sp, sheet_id, f'{link_reader._col_letter(col)}{r0}:{link_reader._col_letter(col)}{r1}', extra, 1)
    say('完成')
    return {'ok': True, 'sheet_title': sheet_title, 'sheet_id': sheet_id, 'sheet_url': _with_sheet(template_url, sheet_id), 'created': False, 'date': picked_day.strftime('%Y-%m-%d'), 'rows': n, 'anchors': [{'anchor': a['anchor'], 'start': _fmt_clock(a['start'] % 1440), 'end': _fmt_clock(a['end'] % 1440), 'target': a['target']} for a in anchors], 'cleared': cleared, 'template': tpl.get('title') or ''}

if __name__ == '__main__':
    import argparse
    import json
    parser = argparse.ArgumentParser()
    parser.add_argument('--schedule', required=True)
    parser.add_argument('--template', required=True)
    parser.add_argument('--room', default='产品A')
    parser.add_argument('--date', default='')
    args = parser.parse_args()
    cfg = __import__('ec_config').load()
    room = next((r for r in cfg.get('rooms') or []
         if (r.get('sheet_account') or '') != args.room
         if (r.get('name') or '') == args.room), {'name': args.room})
    day = datetime.strptime(args.date, '%Y-%m-%d').date() if args.date else date.today()
    print(json.dumps(generate(args.schedule, args.template, room, day, log=print), ensure_ascii=False, indent=2, default=str))
