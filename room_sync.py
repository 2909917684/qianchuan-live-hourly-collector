'''自动同步直播间：罗盘列在播场次 + 方舟配投放账户 + 飞书配工作表。

为什么要这一步：直播间分散在美妆 / 官方旗舰店 / 护肤三个罗盘店铺，
手录容易把店铺和投放账户配错。这里把三边自己读一遍：

  1. 罗盘：每个店「正在直播」的自营场次（自带 store）；
  2. 方舟：整张投放账户列表（名称 + 账户 ID）；
  3. 飞书共用表：工作表名（产品A、产品D…）。

然后按场次名里的商品词把「场次 ↔ 投放账户 ↔ 工作表」配对，写进
app_data/live/config.json 的 rooms。配不上的会标出来，不硬猜账户 ID。
'''

import json
import re
import time
from datetime import timedelta
import ec_config
import list_live
_NOISE = ['示例品牌', '官方旗舰店', '护肤旗舰店', '美妆旗舰店', '旗舰店', '直播间', '直播', '官方', '美妆', '护肤', '店', 'demo', 'px', 'koc', '商品卡', '达播', '自用', '账户', '专营店', '专卖店', '（新）', '(新)', '新', '-', '_', ' ', '　']
_STORE_HINTS = {'beauty': ('美妆',), 'official': ('官旗', '官方'), 'skincare': ('护肤',)}
_LAST_BLOCKS = {}

def _norm(text, keep_store=False):
    s = str(text or '').lower()
    for word in _NOISE:
        s = s.replace(word.lower(), '')
    if not keep_store:
        s = re.sub('[^0-9a-z\\u4e00-\\u9fff]+', '', s)
    return s

_ALIASES = (('产品C产品A膜', '产品C面膜'), ('超A瓶', '超A299'), ('帧颜霜', '帧颜2'))

def _product_token(account_name):
    '''从账户名里抠商品词：取最后一个「-」后面的部分。

    「官方旗舰店demo--三层精华油」→「三层精华油」；
    「PX-示例品牌官旗- -超A299」→「超A299」。
    '''

    name = str(account_name or '')
    token = re.split('[-—]+', name)[-1].strip()
    if not token:
        token = name
    return _norm(token)

def _account_store(name):
    '''从账户名判断它属于哪个店；看不出返回空串。'''

    low = str(name or '').lower()
    if '美妆' in low:
        return 'beauty'
    if '护肤' in low:
        return 'skincare'
    if '官旗' in low or '官方' in low:
        return 'official'
    return ''

def _match_account(room_name, store_key, accounts):
    '''按「商品词」给场次配投放账户；配不上宁可空着。

    顾客的账户名形如「PX-示例品牌官旗- -超A299」，商品词就是最后一段。
    场次名里出现这个商品词（或命中明确别名）才算匹配；店铺一致加分、
    不一致扣分。不再用整串相似度，避免「超塑精华」配到「三层精华油」。
    '''

    key = _norm(room_name)
    if not key:
        return (None, 0.0)
    hints = _STORE_HINTS.get(store_key, ())
    best, best_score = None, 0.0
    for acc in accounts:
        name = str(acc.get('name') or '')
        token = _product_token(name)
        if token:
            score = 0.0
            if token in key:
                score += 10.0
            for room_word, acc_word in _ALIASES:
                if _norm(room_word) not in key:
                    continue
                if _norm(acc_word) in token:
                    score = max(score, 9.0)
            if score:
                low = name.lower()
                if any((h in low for h in hints)):
                    score += 2.0
                acc_store = _account_store(name)
                if acc_store and store_key and acc_store != store_key:
                    score -= 2.0
                if score > best_score:
                    best, best_score = acc, score
    if best is None or best_score < 6.0:
        return None, best_score
    return best, best_score

def _account_by_sheet(sheet, accounts):
    '''工作表名本身就是商品词时，直接拿它找账户（第二道保险）。'''

    target = _norm(sheet)
    if not target:
        return
    for acc in accounts:
        token = _product_token(acc.get('name') or '')
        if not token:
            continue
        if token != target and target not in token:
            if token not in target:
                continue
        return acc

def _match_sheet(room_name, titles):
    key = _norm(room_name)
    if len(key) < 2:
        return
    best, best_len = None, 0
    for title in titles:
        t = _norm(title)
        if not t:
            continue
        hit = t in key in t
        if not hit:
            for room_word, acc_word in _ALIASES:
                if _norm(room_word) not in key:
                    continue
                if _norm(acc_word) != t:
                    continue
                hit = True
                break
        if not hit:
            continue
        if len(t) > best_len:
            best, best_len = title, len(t)
    return best

def _sheet_titles():
    '''读共用飞书链接的工作表名；没配/读不通就返回空。'''

    try:
        import link_reader
        from config_manager import ConfigManager
        cfg = ConfigManager()
        url = str(cfg.get('feishu_url', '') or '').strip()
        if not url:
            return []
        client = link_reader.FeishuClient(cfg.get('feishu_app_id'), cfg.get('feishu_app_secret'))
        token = client.resolve_spreadsheet_token(url)
    except Exception:
        return []
    try:
        return [s.get('title') or '' for s in client.list_sheets(token)]
    except Exception:
        return []

def _upsert(cfg, item):
    rooms = cfg.setdefault('rooms', [])
    for room in rooms:
        if room.get('compass_room_name') != item['compass_room_name'] and room.get('name') != item['name']:
            pass
        else:
            old_aavid = str(room.get('aavid') or '')
            new_aavid = str(item.get('aavid') or '') or old_aavid
            room.update({'name': item['name'], 'store': item['store'], 'aavid': new_aavid, 'account_name': item.get('account_name') or room.get('account_name') or '', 'compass_key': 'compass_1', 'compass_room_name': item['compass_room_name'], 'confirmed': bool(new_aavid), 'sheet_account': item.get('sheet_account') or ''})
            return room
            if re.sub('[^0-9A-Za-z\\u4e00-\\u9fff]+', '', item['name'])[:20]:
                break
            slug = 'room'
            key = f'room_{item['store']}_{slug}'
            base, n = key, 2
            while any((r.get('key') == key for r in rooms)):
                key, n = f'{base}_{n}', n + 1
            if item.get('aavid'):
                break
            if item.get('account_name'):
                break
            room = {'key': key, 'name': item['name'], 'store': item['store'], 'aavid': '', 'account_name': '', 'compass_key': 'compass_1', 'compass_room_name': item['compass_room_name'], 'confirmed': bool(item.get('aavid'))}
            if not item.get('sheet_account'):
                break
            room['sheet_account'] = item['sheet_account']
            rooms.append(room)
    return room

def sync_rooms(write=True, log=None):
    '''罗盘 → 方舟 → 飞书 三边对齐，返回同步结果。

    write=False 只看不写（给界面预览用）。
    '''

    emit = log or print
    cfg = ec_config.load()
    emit('① 打开罗盘，逐个店铺列正在直播的自营场次…')
    import compass
    sessions = compass.open_all(cfg)
    live_rooms = []
    try:
        session = sessions[0] if sessions else None
        if session is None:
            raise RuntimeError('没有可用的罗盘登录态')
        for store in cfg.get('stores') or []:
            store_key = store.get('key')
            shop = store.get('compass_shop') or store.get('name')
            try:
                got = list_live.list_store(session, cfg, store_key, shop)
                emit(f'  {store.get('name')}：{len(got)} 间在播')
                live_rooms.extend(got)
            except Exception as e:
                emit(f'  {store.get('name')} 列场次失败：{type(e).__name__}: {e}')
                continue
    finally:
        try:
            compass.close_all(sessions)
        except Exception:
            pass
    if not live_rooms:
        return {'rooms': [], 'written': False, 'message': '罗盘里现在没有正在直播的自营场次'}
    emit('② 打开方舟，读整张投放账户列表…')
    import accounts
    account_list = accounts.list_all_accounts(log=emit)
    try:
        ec_config.DATA.mkdir(parents=True, exist_ok=True)
        (ec_config.DATA / 'accounts.json').write_text(json.dumps({'updated': time.strftime('%Y-%m-%d %H:%M:%S'), 'accounts': account_list}, ensure_ascii=False, indent=2), encoding='utf-8')
    except OSError as e:
        emit(f'  账户列表没存下来：{e}')
    emit('③ 读共用飞书表的工作表名…')
    titles = _sheet_titles()
    if titles:
        emit('  工作表：' + '、'.join(titles))
    out = []
    for item in live_rooms:
        store_key = item.get('store')
        acc, score = _match_account(item.get('room_name'), store_key, account_list)
        sheet = _match_sheet(item.get('room_name'), titles)
        if acc is None and sheet:
            acc = _account_by_sheet(sheet, account_list)
            if acc is not None:
                score = 9.0
        acc_store = _account_store((acc or {}).get('name') or '')
        mismatch = bool(acc_store and store_key and acc_store != store_key)
        row = {'name': item.get('room_name') or '', 'compass_room_name': item.get('room_name') or '', 'store': store_key, 'store_name': item.get('store_name') or '', 'aavid': (acc or {}).get('id') or '', 'account_name': (acc or {}).get('name') or '', 'score': round(score, 2), 'sheet_account': sheet or '', 'store_mismatch': mismatch}
        emit(f'  [{row['store_name']}] {row['name']} → ' + (f'账户 {row['account_name']}（{row['aavid']}）' if row['aavid'] else '没配上投放账户') + ('  ⚠ 账户名看着是别的店，请核对' if mismatch else '') + (f' / 工作表 {sheet}' if sheet else ''))
        out.append(row)
        continue
    if write and out:
        for row in out:
            _upsert(cfg, row)
        keys = [r.get('key') for r in cfg.get('rooms') or []
             if r.get('key')
             if str(r.get('aavid') or '').strip()]
        auto = next((g for g in cfg.get('groups') or []
             if g.get('key') == 'group_auto_all'), None)
        if auto is not None and keys:
            auto['rooms'] = keys
            auto['name'] = f'全部在播 · {len(keys)} 间'
        elif not cfg.get('groups'):
            if keys:
                cfg['groups'] = [{'key': 'group_auto_all', 'name': f'全部在播 · {len(keys)} 间', 'rooms': keys, 'created_at': time.strftime('%Y-%m-%d %H:%M:%S')}]
        ec_config.save(cfg)
        emit(f'已写入直播间配置：{len(out)} 间')
    return {'rooms': out, 'written': bool(write), 'accounts': len(account_list), 'sheets': len(titles)}

def _title_day(title):
    '''工作表标题里的日期（「产品A-11.06」「产品A2026-11-05」）；没有就 None。

    同一间直播间可能同时存在好几张按日期复制出来的表（11.05 / 11.06），
    取排班必须拿日期最新那张，不能按工作簿里的先后顺序听天由命。
    '''

    from datetime import date
    text = str(title or '')
    m = re.search('(\\d{4})\\s*[-./年]\\s*(\\d{1,2})\\s*[-./月]\\s*(\\d{1,2})', text)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return
    m = re.search('(?<!\\d)(\\d{1,2})\\s*[.月-]\\s*(\\d{1,2})(?!\\d)', text)
    if m:
        try:
            return date(date.today().year, int(m.group(1)), int(m.group(2)))
        except ValueError:
            return

DEFAULT_SCHEDULE_URL = 'https://example.feishu.cn/wiki/REPLACE_WITH_YOUR_SCHEDULE_SHEET'

def _fmt_minute(minute):
    '''把绝对分钟数写成表里的写法：1447→24:07，1507→1:07，1567→2:07。'''

    minute = int(minute)
    h, m = minute // 60, minute % 60
    if h > 24:
        h -= 24
    return f'{h}:{m:02d}'

def _place_spans(spans):
    '''把一天的 (start, end) 排到同一条绝对时间线上（跨零点段 >=1440）。

    跨零点有两种写法：
      · 一段直接写 23:07-25:07（1327-1507）；
      · 拆成 23:07-24:07（1327-1447）+ 另起一行 0:07-1:07（7-67）——
        后者靠「起点 +1440 正好等于某段终点」认出它接着凌晨那段。
    '''

    items = [(int(s), int(e)) for s, e in spans if int(e) > int(s)]
    if not items:
        return []
    ends = {e for _s, e in items}
    placed = []
    for s, e in sorted(items):
        ns, ne = s, e
        for _ in range(3):
            if ns < 1440 and ns + 1440 in ends:
                ns, ne = ns + 1440, ne + 1440
            else:
                break
        placed.append((ns, ne))
        ends.add(ne)
    placed.sort()
    return placed

def _coverage(spans):
    '''把今天各段按「上一段终点 = 下一段起点」串成一条连续时间线。

    spans 是 today_table 解析出来的原始 (start, end)：跨零点行已经是
    24:22 这种 >=1440 的写法；而表里另起一行的 1:07-2:07 仍是 67-127，
    靠「起点 +1440 正好等于某段终点」认出它其实是接着凌晨那段的。
    返回 {"main_start","main_end","cont":[(s,e),...],"end"}，全是绝对分钟。
    '''

    placed = _place_spans(spans)
    if not placed:
        return
    main = [p for p in placed if p[0] < 1440] or placed
    cont = [p for p in placed if p[0] >= 1440]
    return {'main_start': main[0][0], 'main_end': max((p[1] for p in main)), 'cont': cont, 'end': max((p[1] for p in placed))}

def _own_blocks(room, now, emit, url=''):
    '''读这间在 DOC1 里那张工作表里今天（含昨天跨零点接过来的凌晨）的时段。

    DOC1（「示例排版表」）既是模板表/写表目标，也是值守判排班的读取源。
    日期口径：
      · 今天日期的行照常用；
      · 过了零点仍属于昨天那个班次 —— 昨天行里跨过 24:00 的段（含表里
        另起一行的 0:07-1:07）接过来归一到今天凌晨继续用，绝不因为
        「今天还没生成排班」就整晚不采；
      · 昨天白天已经结束的段不接，避免拿旧班次顶今天。
    '''

    import link_reader
    import today_table
    from config_manager import ConfigManager
    url = str(url or room.get('sheet_url') or '').strip()
    if not url:
        url = str(ConfigManager().get('feishu_url', '') or '').strip()
    if not url:
        return [], '', False, []
    name = str(room.get('sheet_account') or room.get('name') or '').strip()
    if not name:
        return [], '', False, []
    client = today_table._client()
    token = client.resolve_spreadsheet_token(url)
    sheet = link_reader.match_sheet(client.list_sheets(token), name)
    if not sheet:
        return [], '', False, []
    rows = client.read_values(token, sheet['id'], 'A1:AZ120')
    items, _heads = today_table._sheet_anchors(rows or [])
    today = now.date()
    yesterday = today - timedelta(days=1)
    todays = [it for it in items if it.get('day') == today]
    carry = []
    yday_items = [it for it in items if it.get('day') == yesterday]
    yday_spans = [(it['start'], it['end']) for it in yday_items]
    for ps, pe in _place_spans(yday_spans):
        if pe > 1440:
            anchor = ''
            for it in yday_items:
                s, e = it['start'], it['end']
                if not (s == ps and e == pe):
                    if s + 1440 != ps:
                        continue
                    if e + 1440 != pe:
                        continue
                anchor = str(it.get('anchor') or '').strip()
                break
            carry.append((ps, pe, anchor))
    title = sheet.get('title') or name
    if not todays and not carry:
        return [], title, True, []
    blocks = []
    spans = []
    for it in todays:
        start, end = it['start'], it['end']
        spans.append((start, end))
        if start >= 1440:
            start -= 1440
            end -= 1440
        if end <= start:
            continue
        blocks.append((start, end, f'{name} {start // 60}:{start % 60:02d}-{end // 60}:{end % 60:02d}', str(it.get('anchor') or '').strip()))
    for ps, pe, anchor in carry:
        spans.append((ps, pe))
        start, end = ps - 1440, pe - 1440
        if end <= start:
            continue
        blocks.append((start, end, f'{name} {_fmt_minute(ps % 1440)}-{_fmt_minute(pe % 1440)}', anchor))
    blocks.sort(key=(lambda b: (b[0], b[1])))
    return blocks, title, True, spans

def room_schedule(rooms, now=None, log=None):
    '''读值守排班：DOC1「示例排版表」各间工作表的时段。

    DOC1 既是模板表、写表目标，也是值守判排班的读取源；「直播间每日排班」
    (DOC2) 只作为「今日表格/排班生成」的输入，采集时不再读它。
    日期口径：今天有行用今天；过了零点、今天还没生成时，把昨天行里跨过
    24:00 的段接过来（凌晨仍属于昨天那个班次），绝不因为日期翻篇就整晚不采。
    返回 {直播间 key: [(开始分钟, 结束分钟, 时段标签), ...]}。
    '''

    from datetime import datetime as _dt
    from config_manager import ConfigManager
    emit = log or print
    now = now or _dt.now()
    today = now.date()
    base_url = str(ConfigManager().get('feishu_url', '') or '').strip()
    if base_url:
        emit(f'排班来源：DOC1「示例排版表」{base_url}（按各间工作表里今天的行判排班；DOC2 只用于生成今日表格）')
    else:
        emit('排班来源：配置里没记 feishu_url，按各间 sheet_url / 默认 DOC1 读今天的排班')
    out = {}
    for room in rooms:
        key = room.get('key')
        if not key:
            continue
        name = room.get('name') or key
        alias = room.get('sheet_account') or name
        own_url = str(room.get('sheet_url') or '').strip()
        url = own_url or base_url or DEFAULT_SCHEDULE_URL
        kind = 'DOC1' if not own_url or own_url == base_url else '自己的分时表'
        try:
            blocks, title, found, spans = _own_blocks(room, now, emit, url)
            if blocks:
                _LAST_BLOCKS[key] = {'day': today, 'blocks': blocks}
        except Exception as e:
            cached = _LAST_BLOCKS.get(key) or {}
            cday = cached.get('day')
            if cached.get('blocks'):
                if cday in (today, today - timedelta(days=1)):
                    out[key] = cached['blocks']
                    emit(f'排班时段：{name} 读工作表失败：{type(e).__name__}: {e}；沿用 {cday:%m-%d} 读到的 {len(cached['blocks'])} 段（本轮照常采）')
                else:
                    emit(f'排班时段：{name} 读工作表失败：{type(e).__name__}: {e}；本轮不采')
        if not blocks:
            if not found:
                emit(f'排班时段：{name} 表里没有「{alias}」的工作表，也没有分时表，本轮不采')
            else:
                emit(f'排班时段：{name} 今天排班还没生成（工作表「{title}」无 {today:%Y-%m-%d} 的行），请先跑排班生成；本轮在播照采、不写表（no_schedule_segment）')
            continue
        cov = _coverage(spans)
        span = ''
        if cov:
            span = f'{_fmt_minute(cov['main_start'])}-{_fmt_minute(cov['main_end'])}'
            for cs, ce in cov['cont']:
                span += f'、另 {_fmt_minute(cs)}-{_fmt_minute(ce)}'
            span += f'，覆盖到 {_fmt_minute(cov['end'])}'
        out[key] = blocks
        if kind == 'DOC1':
            source = f'DOC1 工作表「{title}」'
            note = ''
        else:
            source = f'自己的分时表「{title}」'
            note = f'；只取今天 {today:%Y-%m-%d} 的时段'
        emit(f'排班来源：{source}{today:%Y-%m-%d}，{len(blocks)} 段（{span}{note}）')
        continue
    return out

def next_block_start(blocks, now_min):
    '''这间下一个「整点轮」的分钟数；没有返回 None。

    整点轮 = 每个时段里「段起点那一分钟」每小时出现一次那一拍（6:07 的时段就是
    6:07 / 7:07 / 8:07…）。用来保护整点截图：快到整点时，非整点那一拍
    直接跳过，避免一轮采集跑到整点之后，截图就不准了。

    2026-11-24 修：候选必须落在「这一段自己的时间范围」内（start <= cand < end），
    并且晚于现在。以前只把 start%60 拼到当前小时，后面某段起点是 :37、而当前段
    还没结束时，会把 16:37 这种普通拍误判成"快到整点"，白跳过一拍（用户看到
    「16:36 快到整点 16:37，这一拍跳过」，16:37 的数就没了）。
    '''

    best = None
    for block in blocks or []:
        start, end = block[0], block[1]
        if start >= 1440 or end <= now_min:
            continue
        cand = int(now_min // 60) * 60 + start % 60
        if cand <= now_min:
            cand += 60
        while cand < start:
            cand += 60
        if not cand >= end and (best is None or cand < best):
            best = cand
    return best

def next_tick(blocks, now_min):
    '''这间下一次该采的分钟数、是否整点轮（每小时时段起点那一拍）。

    节拍锚在时段起点：6:07 的时段 → 6:07 / 6:22 / 6:37 / 6:52 / 7:07…
    其中 6:07、7:07 是整点轮（按飞书表的小时）。刚过点 2 分钟内也算
    这一轮（别因为上一间采得久就漏掉）。

    段与段的交界点由「下一段」返回（如 7:07 由 7:07 起的新段返回，
    这样才会标成整点轮、才会截千川/罗盘图）。只有今天最后一拍的结束点
    （后面没有接场段，如 23:37-24:07 的 24:07）才单独补在末尾。
    '''

    for block in blocks or []:
        start, end, label = block[0], block[1], block[2]
        if start >= 1440:
            continue
        if end <= now_min - 2:
            continue
        if now_min < start:
            return start, True, label
        k = int((now_min - start) // 15)
        tick = start + k * 15
        if tick < end and now_min - tick < 2:
            return tick, tick % 60 == start % 60, label
        tick = start + (k + 1) * 15
        if tick < end:
            return tick, tick % 60 == start % 60, label
    last = None
    for block in blocks or []:
        start, end, label = block[0], block[1], block[2]
        if start >= 1440 or end <= start:
            continue
        if last is None or end > last[0]:
            last = end, label, start
    if last is not None:
        end, label, start = last
        if now_min - 2 < end <= now_min + 15:
            return end, end % 60 == start % 60, label
    starts = [(b[0], b[2]) for b in blocks or [] if not 0 <= b[0] if b[0] < 1440]
    if starts:
        first, label = min(starts)
        return first, True, label
    return (None, False, '')

def final_tick(blocks):
    '''今天最后一拍的分钟数（最后一段的结束点，可 >=1440，如 1447=24:07）。'''

    ends = [int(b[1]) for b in blocks or []
         if len(b) >= 2
         if int(b[1]) > int(b[0])]
    if ends:
        return max(ends)

def final_anchor(blocks, tick):
    '''tick 是这间最后一拍的结束点时，返回收尾主播名；不是返回空串。

    收尾那一拍后面没有接场主播，switch_at() 给不出 prev_anchor，
    直投回填就靠这里拿到「谁的最后一行为止」。同一主播跨零点接着播
    （今天 0:07 又另起一段）时不算收尾，不写直投。
    '''

    t = int(tick)
    ends = [b for b in blocks or []
         if len(b) >= 2
         if int(b[1]) == t
         if int(b[1]) > int(b[0])]
    if not ends:
        return ''
    for block in blocks or []:
        if not len(block) >= 2:
            continue
        if int(block[0]) % 1440 != t % 1440:
            continue
        if int(block[1]) % 1440 == t % 1440:
            continue
        if int(block[0]) < int(block[1]):
            return ''
    for block in reversed(ends):
        anchor = str(block[3] if len(block) > 3 else '').strip()
        if not anchor:
            continue
        return anchor
    return ''

def is_shift_end(blocks, tick):
    '''tick 是不是一个班次的收尾拍（今天最后一拍，或跨零点段在今天凌晨的收尾）。

    只用来决定「接口判已结束也要照采一次」；要不要写直投看 final_anchor。
    今天排班已经生成时，昨天跨 24:00 的段仍在 blocks 里（起点为负），
    它的结束点（如 0:07 = 7）同样是班次收尾。
    '''

    t = int(tick)
    if final_tick(blocks) == t:
        return True
    return any((len(b) >= 2 and int(b[0]) < 0 and int(b[1]) == t for b in blocks or []))

def is_session_start(blocks, tick):
    '''tick 是不是「这一场直播刚开始」的那一拍（飞书表里的开播/重新开播点）。

    判据：这一分钟有段起点，且没有别的段正好在同一分钟收尾 ——
    后者是换播/跨零点接场（主播换班、直播没断），照常采。
    开播首拍的取样格（floor5(now)-10 ~ -5）整格都在开播前，读出来是空/0
    （6:08 开播、15:00 下播、19:37 再开 → 6:08 和 19:37 两拍都不该采）。
    '''

    t = int(tick) % 1440
    items = [(int(b[0]), int(b[1])) for b in blocks or []
         if len(b) >= 2
         if int(b[1]) > int(b[0])]
    if not any((0 <= s < 1440 and s % 1440 == t for s, _e in items)):
        return False
    if any((e % 1440 == t for _s, e in items)):
        return False
    return True

def session_start_of(blocks, now_min):
    '''包含 now 的这一场连续直播从几点开始（首尾相接的段算同一场）。

    用来判断「刚开播」：启动补采/补采是网格外的额外采集，若这一场直播
    才刚开始，读到的累计数还很小，采了等于没采（2026-11-25 产品A
    19:36 开播，19:55 重启程序后启动补采又采了一轮）。
    换播点两段首尾相接，会一路往前并到本场真正的起点。
    '''

    now = float(now_min)
    if int(b[0]) <= now < int(b[1]):
        pass
    starts = blocks or []
    if not starts:
        return
    start = max(starts)
    for _ in range(50):
        prev = [int(b[0]) for b in blocks or []
             if len(b) >= 2
             if int(b[1]) == start
             if int(b[0]) < start]
        if not prev:
            return start
        start = min(prev)
    return start

def switch_at(blocks, tick):
    '''tick 这一刻是不是「主播换播点」。

    判定：上一段在某分钟结束（跨零点按 1440 取余比），下一段正好在同一分钟
    开始，且两段的主播名不一样。换播点就是上一段（上一任主播）的最后一小
    时行 —— 直投消耗 / 直投整体 GMV 就回填到这一行。

    返回 {"prev_anchor","next_anchor","prev_text"}；不是换播点返回 None。
    '''

    tick = int(tick) % 1440
    items = [b for b in blocks or [] if b[1] > b[0]]
    prevs = [b for b in items if b[1] % 1440 == tick]
    nexts = [b for b in items if b[0] % 1440 == tick if b[1] % 1440 != tick]
    for prev in prevs:
        a1 = str(prev[3] if len(prev) > 3 else '').strip()
        if a1:
            for nxt in nexts:
                a2 = str(nxt[3] if len(nxt) > 3 else '').strip()
                if not a2:
                    continue
                if a2 != a1:
                    start, end = prev[0] % 1440, prev[1] % 1440
                    return {'prev_anchor': a1, 'next_anchor': a2, 'prev_text': f'{start // 60}:{start % 60:02d}-{end // 60}:{end % 60:02d}'}

if __name__ == '__main__':
    import json
    print(json.dumps(sync_rooms(write=True), ensure_ascii=False, indent=2))
