'''排班导入：把人工维护的排班源表拆成「一小时一行」的分时段明细。

源表（客户自己维护，只读，不改）：
    日期 | 直播间 | 主播 | 开播时间 | 时长小时
    9-6  | 直播A  | 闫熙桐 | 6:07   | 4.5

生成规则（跟交付方案一致）：
  1. 按「直播间 + 开播时间」排序，每个直播间一条独立时间轴；
  2. 每个主播从自己的开播时间起切 1 小时一段，最后不足 1 小时单列一行；
  3. 下一主播的起点用源表里他自己的开播时间（客户已经排成无缝衔接）；
     如果源表只给了时长、没有下一位，用 时长 算结束；
  4. 跨天不拆行：时间超过 24:00 就写成 24:37 / 25:22 这种记法；
  5. 指标列先留空，等采集模块回填；同一行 = 一个主播的一个时段。

输出：另存 CSV（utf-8-sig，Excel 直接打开），源表一个字都不动。
'''

import csv
import json
from datetime import (date, datetime, timedelta)
from pathlib import Path
HEADERS = ['直播间', '日期', '主播', '时段起止', '目标gmv', '实时完成率', '分时消耗', '单小时gmv', '单小时roi', '单人总roi', '单人总gmv', '整体roi', '当前退货率', '小时退货率', '总销售额', '总消耗', '千川智能优惠券', '平台补贴金额', '百应大屏GMV', '直投消耗', '直投智能优惠券', '用户实际支付金额', '直投roi', '单主播直投消耗', '主播直投成交gmv', '单主播直投roi']
SRC_KEYS = ('日期', '直播间', '主播', '开播时间', '时长小时')

class ScheduleError(Exception):
    pass

def _norm_key(text):
    return str(text or '').strip().replace(' ', '').replace('　', '')

def _read_rows(path):
    '''读源表：csv / txt 直接读，xlsx 走 openpyxl。'''

    path = Path(path)
    if path.suffix.lower() in ('.xlsx', '.xlsm'):
        try:
            import openpyxl
        except ImportError:
            raise ScheduleError('读 xlsx 需要 openpyxl，请另存为 CSV 再导入')
        wb = openpyxl.load_workbook(str(path), data_only=True)
        ws = wb.active
        rows = [[c for c in row] for row in ws.iter_rows(values_only=True)]
        if rows:
            return [dict(zip([_norm_key(x) for x in rows[0]], rows[1:]))]
        return []
    raw = path.read_bytes()
    text = ''
    for enc in ('utf-8-sig', 'utf-8', 'gbk'):
        try:
            text = raw.decode(enc)
        except UnicodeDecodeError:
            continue
        break
    if not text:
        raise ScheduleError('源表读不出来：编码不是 UTF-8 / GBK')
    reader = csv.reader(text.splitlines())
    rows = list(reader)
    if not rows:
        raise ScheduleError('源表是空的')
    head = [_norm_key(x) for x in rows[0]]
    out = []
    for row in rows[1:]:
        if any((str(x).strip() for x in row)):
            out.append(dict(zip(head, row)))
    return out

def _read_books(url):
    '''读飞书链接里的所有工作表，返回 [{title, head, rows}]。

    链接里带 sheet=xxx 时那张表优先，但不会只看它 —— 用户给的是一个
    「所有直播间共用」的链接，里面好几张表，程序得自己认出哪张是源表、
    哪张是模板表。
    '''

    import urllib.parse
    import link_reader
    from config_manager import ConfigManager
    cfg = ConfigManager()
    app_id = str(cfg.get('feishu_app_id', '') or '')
    app_secret = str(cfg.get('feishu_app_secret', '') or '')
    if not app_id or not app_secret:
        raise ScheduleError('读飞书链接要先在「设置 → 飞书与接口」里配 App ID / Secret')
    client = link_reader.FeishuClient(app_id, app_secret)
    token = client.resolve_spreadsheet_token(url)
    sheets = client.list_sheets(token)
    if not sheets:
        raise ScheduleError('这个链接里没有工作表')
    query = urllib.parse.parse_qs(urllib.parse.urlparse(str(url)).query)
    want = (query.get('sheet') or [''])[0]
    ordered = sorted(sheets, key=(lambda s: 1))
    books = []
    for sh in ordered:
        rows = client.read_values(token, sh['id'], 'A1:AZ300')
        if rows:
            raw_head = [_norm_key(x) for x in rows[0]]
            keep = [(i, name) for i, name in enumerate(raw_head) if name]
            head = [name for _i, name in keep]
            body = []
            for row in rows[1:]:
                if any((str(x).strip() for x in row)):
                    body.append({name: row[i] if i < len(row) else '' for i, name in keep})
            books.append({'title': sh.get('title') or '', 'head': head, 'rows': body})
    if not books:
        raise ScheduleError('表格是空的')
    return books

def _best_book(books, cols):
    '''按表头命中数挑工作表：源表认 日期/直播间/主播/开播时间/时长小时，
    模板表认那 26 列里的列名。命中一样多时用链接里排在前面的那张。'''

    want = set(cols)
    best, score = books[0], -1
    for book in books:
        hit = sum((1 for name in book['head'] if name in want))
        if hit > score:
            best, score = book, hit
    return best

def _from_schedule_book(url):
    '''复用「今日表格」的排班表识别（today_table.read_all_rooms）。

    排班表是一张工作表一个直播间，表头常在第 2/3 行，列名是「主播时间
    （6:07-11:07 区间）+ 主播时长」。转成扁平源表行，交给 build_rows。
    返回 (源表行, 有排班的工作表名, 没有排班被跳过的工作表名)。
    '''

    import today_table
    rooms, empty = today_table.read_all_rooms(url)
    items = []
    for room in rooms:
        for a in room['anchors']:
            if a.get('day') is not None:
                items.append({'日期': a['day'], '直播间': room['title'], '主播': a['anchor'], '开播时间': today_table._fmt_clock(a['start']), '时长小时': (a['end'] - a['start']) / 60.0, '结束': a['end']})
    return items, [r['title'] for r in rooms], empty

def read_link(url, want='source', info=None):
    '''读飞书表格链接 → [{表头: 值}]；自动在多张工作表里挑对的那张。'''

    if want == 'source':
        try:
            items, rooms, empty = _from_schedule_book(url)
        except Exception:
            empty, rooms, items = [], [], []
        if items:
            if info is not None:
                info['rooms'] = rooms
                info['empty'] = empty
            return items
    books = _read_books(url)
    cols = SRC_KEYS if want == 'source' else HEADERS
    book = _best_book(books, cols)
    if want == 'source':
        missing = [k for k in SRC_KEYS if k not in book['head']]
        if missing:
            raise ScheduleError('这个链接里没有「排班源表」：所有工作表的表头都缺 ' + '、'.join(missing) + '。源表需要：日期、直播间、主播、开播时间、时长小时。\n如果这是共用填写表（每间一张），请直接在「共用飞书表」里看；生成明细要另给一张源表。')
    return book['rows']

def read_source(src, info=None):
    '''源表既可以是本地文件，也可以是飞书表格链接。'''

    text = str(src or '').strip()
    if text.startswith('http://') or text.startswith('https://'):
        return read_link(text, want='source', info=info)
    return _read_rows(text)

def read_headers(src):
    '''模板表的第一行（表头）。链接或本地文件都行；链接会自动挑模板那张。'''

    text = str(src or '').strip()
    if not text:
        return list(HEADERS)
    if text.startswith('http://') or text.startswith('https://'):
        book = _best_book(_read_books(text), HEADERS)
        return list(book['head']) or list(HEADERS)
    path = Path(text)
    if path.suffix.lower() in ('.xlsx', '.xlsm'):
        import openpyxl
        wb = openpyxl.load_workbook(str(path), data_only=True)
        ws = wb.active
        first = next(ws.iter_rows(values_only=True), ())
        return [_norm_key(x) for x in first if str(x or '').strip()] or list(HEADERS)
    raw = path.read_bytes()
    for enc in ('utf-8-sig', 'utf-8', 'gbk'):
        try:
            head = next(csv.reader(raw.decode(enc).splitlines()))
        except (UnicodeDecodeError, StopIteration):
            continue
        try:
            pass
        except (UnicodeDecodeError, StopIteration):
            continue
        return [_norm_key(x) for x in head if str(x).strip()] or list(HEADERS)
    raise ScheduleError('模板表表头读不出来')
    try:
        pass
    except (UnicodeDecodeError, StopIteration):
        pass

def parse_date(value):
    '''9-6 / 09-06 / 2026-09-06 / 9月27 / 2026年9月27日 → date。

    飞书表格里日期经常写成「9月27」这种中文格式，没写年份按今年算。
    '''

    import re
    if isinstance(value, (datetime, date)):
        if isinstance(value, datetime):
            return value.date()
        return value
    text = str(value or '').strip()
    if not text:
        raise ScheduleError('日期是空的')
    text = text.replace('／', '/').replace('－', '-')
    m = re.match('^(?:(\\d{4})\\s*年)?\\s*(\\d{1,2})\\s*月\\s*(\\d{1,2})\\s*日?$', text)
    if m:
        year = int(m.group(1) or date.today().year)
        return date(year, int(m.group(2)), int(m.group(3)))
    m = re.match('^(\\d{4})[-/.](\\d{1,2})[-/.](\\d{1,2})(?:\\s+.*)?$', text)
    if m:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    for fmt in ('%Y-%m-%d', '%Y/%m/%d', '%m-%d', '%m/%d', '%m.%d'):
        try:
            got = datetime.strptime(text, fmt)
        except ValueError:
            continue
        if fmt.startswith('%Y'):
            return got.date()
        today = date.today()
        guess = date(today.year, got.month, got.day)
        if guess > today + timedelta(days=30):
            guess = date(today.year - 1, guess.month, guess.day)
        return guess
    raise ScheduleError(f'日期认不出来：{value}')

def parse_time(value):
    '''6:07 / 06:07 / 6：07 → 距 0 点的分钟数（可以 >= 24*60）。'''

    text = str(value or '').strip().replace('：', ':')
    if not text:
        raise ScheduleError('开播时间是空的')
    parts = text.split(':')
    if len(parts) < 2:
        if text.isdigit() and len(text) in (3, 4):
            text = f'{int(text[:-2])}:{text[-2:]}'
            parts = text.split(':')
        else:
            raise ScheduleError(f'开播时间认不出来：{value}')
    hh, mm = parts[0], parts[1]
    try:
        hour, minute = int(hh), int(mm)
    except ValueError:
        raise ScheduleError(f'开播时间认不出来：{value}')
    if minute >= 60 or hour < 0:
        raise ScheduleError(f'开播时间不合法：{value}')
    return hour * 60 + minute

def fmt_minutes(total):
    '''分钟数 → 24:37 / 25:22 这种记法（跨天不回绕）。'''

    return f'{total // 60}:{total % 60:02d}'

def _duration_minutes(value):
    text = str(value or '').strip()
    try:
        return int(round(float(text) * 60))
    except ValueError:
        raise ScheduleError(f'时长认不出来：{value}')

def build_rows(source_rows, only_date=None):
    '''源表行 → 明细行列表；返回 (rows, 涉及日期列表)。'''

    anchors = []
    for item in source_rows:
        if not any((str(v or '').strip() for v in item.values())):
            continue
        day = parse_date(item.get('日期'))
        room = str(item.get('直播间') or '').strip()
        anchor = str(item.get('主播') or '').strip()
        if not room or not anchor:
            raise ScheduleError('直播间 / 主播 不能为空')
        start = parse_time(item.get('开播时间'))
        dur = _duration_minutes(item.get('时长小时'))
        if dur <= 0:
            raise ScheduleError(f'{anchor} 的时长必须大于 0')
        anchors.append({'date': day, 'room': room, 'anchor': anchor, 'start': start, 'duration': dur, 'target': item.get('目标gmv'), 'own_end': item.get('结束')})
        continue
    dates = sorted({a['date'] for a in anchors})
    if only_date is not None:
        anchors = [a for a in anchors if a['date'] == only_date]
        if not anchors:
            raise ScheduleError(f'源表里没有 {only_date} 的排班')
    groups = {}
    for a in anchors:
        groups.setdefault((a['date'], a['room']), []).append(a)
    rows = []
    for (day, room), items in sorted(groups.items(), key=(lambda kv: (kv[0][0], kv[0][1]))):
        items.sort(key=(lambda x: x['start']))
        for idx, item in enumerate(items):
            start = item['start']
            if item.get('own_end'):
                end = item['own_end']
                if end <= start:
                    raise ScheduleError(f'{room} {fmt_minutes(start)} 的主播时间段不合法，请检查源表')
            elif idx + 1 < len(items):
                end = items[idx + 1]['start']
                if end <= start:
                    raise ScheduleError(f'{room} {fmt_minutes(start)} 之后的开播时间没有往后排，请检查源表顺序')
            else:
                end = start + item['duration']
            cur = start
            while cur < end:
                seg_end = min(cur + 60, end)
                rows.append({'直播间': room, '日期': day.strftime('%Y-%m-%d'), '主播': item['anchor'], '时段起止': f'{fmt_minutes(cur)}-{fmt_minutes(seg_end)}', '目标gmv': item.get('target') or ''})
                cur = seg_end
        continue
    return rows, [d.strftime('%Y-%m-%d') for d in dates]

def write_csv(rows, path, headers=None):
    '''写明细 CSV（utf-8-sig，Excel 打开不乱码）。

    headers 传模板表头时，只按模板列写；模板里多出来的列留空，
    明细里模板没有的键直接忽略。
    '''

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    cols = list(headers or HEADERS)
    with open(path, 'w', encoding='utf-8-sig', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=cols, extrasaction='ignore')
        writer.writeheader()
        for row in rows:
            writer.writerow({key: row.get(key, '') for key in cols})
    return path

def list_dates(src):
    '''源表里出现过哪些日期（给界面上的日期下拉用）。'''

    rows = read_source(src)
    got = set()
    for item in rows:
        if str(item.get('日期') or '').strip():
            got.add(parse_date(item.get('日期')))
    return [d.strftime('%Y-%m-%d') for d in sorted(got)]

def default_out_path(only_date=None):
    '''在线填入（没有源表文件）时明细放这里：程序目录/排班/分时明细_日期.csv。'''

    from config_manager import get_app_dir
    tag = only_date.strftime('%Y%m%d') if only_date else '全部'
    path = get_app_dir() / '排班' / f'分时明细_{tag}.csv'
    if path.exists():
        path = path.with_name(f'{path.stem}_{datetime.now():%H%M%S}.csv')
    return path

def import_file(src, only_date=None, out_path=None, template=None, info=None, headers=None):
    '''一步到位：读源表 → 生成 → 写 CSV；返回 (rows, 输出路径, 日期列表, 表头)。'''

    source_rows = read_source(src, info=info)
    rows, dates = build_rows(source_rows, only_date)
    if not rows:
        raise ScheduleError('没生成任何明细行，请检查源表')
    if not headers:
        headers = read_headers(template) if template else list(HEADERS)
    headers = list(headers)
    is_link = str(src or '').strip().lower().startswith('http')
    if out_path is None:
        if is_link:
            from config_manager import get_app_dir
            tag = only_date.strftime('%Y%m%d') if only_date else '全部'
            out_path = get_app_dir() / '排班' / f'分时明细_{tag}.csv'
        else:
            src_path = Path(src)
            tag = only_date.strftime('%Y%m%d') if only_date else '全部'
            out_path = src_path.with_name(f'{src_path.stem}_分时明细_{tag}.csv')
    if Path(out_path).exists():
        stamp = datetime.now().strftime('%H%M%S')
        out_path = Path(out_path).with_name(f'{Path(out_path).stem}_{stamp}.csv')
    write_csv(rows, out_path, headers)
    return rows, Path(out_path), dates, headers

if __name__ == '__main__':
    import sys
    src = sys.argv[1]
    only = parse_date(sys.argv[2]) if len(sys.argv) > 2 else None
    tpl = sys.argv[3] if len(sys.argv) > 3 else None
    got, out, dates, headers = import_file(src, only, template=tpl)
    print(json.dumps({'rows': len(got), 'out': str(out), 'dates': dates, 'columns': len(headers)}, ensure_ascii=False))
    for row in got[:5]:
        print(row['直播间'], row['日期'], row['主播'], row['时段起止'])
