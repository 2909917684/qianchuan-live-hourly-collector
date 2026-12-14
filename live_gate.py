'''在播判定（API 优先）：用千川「今日直播场次」接口直接判 直播中 / 已结束。

为什么要有这一层：页面判定要等罗盘大屏自己轮询 live_base_info，一轮要开页、
等响应、必要时切店，慢且看运气；接口一次请求 150~400ms 就能给出明确结论。

调用口径（2026-11-08 真机验证）：
  · /qianchuan/aweme_auth_list/get/  取「直播间授权的抖音号」
    （authorization_infos[]，aweme_id / aweme_name / aweme_show_id / auth_status）
  · /qianchuan/today_live/room/get/  带 advertiser_id + aweme_id + date_time
    + room_status 查今天场次，行里的 room_id 就是大屏 URL 上的 live_room_id，
    room_status 是 LIVING / FINISH。

硬边界：
  · 只用配置里 room.aweme_id，或授权列表里与直播间名**完全一致**且唯一的那条；
    匹配不到就 unknown，绝不再取「第一个 EFFECTIVE」顶上；
  · 没有 aweme_id / token、接口报错、超时、0 条，一律 unknown 交给页面兜底，
    绝不把「没问出来」当成「没在播」；
  · 每个请求间隔 >= 2s；40110 / 40100 退避 2s，最多重试 2 次；单请求超时 5s；
  · 结果（含 unknown）缓存 90 秒，避免补采连点时重复打接口。
'''

import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
import ec_config
import events
BASE = 'https://api.oceanengine.com/open_api/v1.0'
P_AUTH = '/qianchuan/aweme_auth_list/get/'
P_ROOMS = '/qianchuan/today_live/room/get/'
GAP = 2.0
TIMEOUT = 5
RETRY = 2
TTL = 90
LOOKBACK_DAYS = 4
_LOCK = threading.Lock()
_LAST = [0.0]
_CACHE = {}
_AWEME = {}

def _token(cfg, room):
    '''千川 Key：优先「设置」页那份，其次房间绑定的方舟账号。'''

    token = ''
    try:
        old = json.loads((ec_config.PROGRAM_DIR / 'app_data' / 'config.json').read_text(encoding='utf-8'))
        token = str(old.get('qianchuan_token') or '').strip()
    except Exception:
        token = ''
    if not token:
        try:
            acc = ec_config.account(cfg, room.get('qianchuan_key') or 'fangzhou_1') or {}
            token = str(acc.get('token') or '').strip()
        except Exception:
            token = ''
        return token
        return token
    return token

def _throttle():
    with _LOCK:
        wait = _LAST[0] + GAP - time.time()
        if wait > 0:
            time.sleep(wait)
        _LAST[0] = time.time()

def _call(path, params, token, retry=RETRY):
    '''GET 一次；任何失败都折成 {code, message}，不抛异常。'''

    url = BASE + path + '?' + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={'Access-Token': token})
    _throttle()
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            payload = json.loads(resp.read().decode('utf-8', 'replace'))
    except urllib.error.HTTPError as e:
        payload = {'code': 'HTTP%d' % e.code, 'message': str(e)}
    except Exception as e:
        payload = {'code': 'ERR', 'message': f'{type(e).__name__!s}: {e!s}'}
    while True:
        ms = round((time.time() - t0) * 1000, 1)
        if payload.get('code') in (40110, 40100) and retry > 0:
            time.sleep(2)
            return _call(path, params, token, retry - 1)
        return payload, ms

def _by_name(aavid, token, room_name, log=None):
    '''从这个账户的授权抖音号里，按名字精确取 aweme_id（唯一命中才算）。'''

    now = time.time()
    hit = _AWEME.get(aavid)
    if hit and now - hit['at'] < 21600:
        return hit['by_name'].get(room_name), '授权列表（缓存）'
    payload, ms = _call(P_AUTH, {'advertiser_id': aavid, 'filtering': json.dumps({'auth_status': 'ALL', 'auth_type': 'ALL'}), 'page': 1, 'page_size': 100}, token)
    if payload.get('code') not in (0, None):
        if log:
            log(f'在播判定(API)：取授权抖音号失败 code={payload.get('code')} {str(payload.get('message'))[:80]}（{ms}ms）')
        return (None, '')
    infos = (payload.get('data') or {}).get('authorization_infos') or []
    names = {}
    dup = set()
    for item in infos:
        if str(item.get('auth_status')).upper() != 'EFFECTIVE':
            continue
        name = str(item.get('aweme_name') or '').strip()
        aw = str(item.get('aweme_id') or '').strip()
        if not name or not aw:
            continue
        if name in names and names[name] != aw:
            dup.add(name)
            continue
        names[name] = aw
    for name in dup:
        names.pop(name, None)
    _AWEME[aavid] = {'at': now, 'by_name': names}
    return names.get(room_name), '授权列表'

def _aweme_of(cfg, room, token, log=None):
    '''这一间的 aweme_id：先认配置，再按名字从授权列表取。'''

    aw = str(room.get('aweme_id') or '').strip()
    if aw:
        return aw, '配置'
    aavid = str(room.get('aavid') or '').strip()
    name = str(room.get('name') or '').strip()
    if not aavid:
        return ('', '没有 aavid')
    if not name:
        return ('', '没有直播间名')
    aw, src = _by_name(aavid, token, name, log=log)
    return aw or '', src or '授权列表无同名抖音号'

def _rows(payload):
    data = payload.get('data') if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return []
    for key in ('room_list', 'list', 'rows'):
        rows = data.get(key)
        if isinstance(rows, list):
            return [r for r in rows if isinstance(r, dict)]
    return []

def _ev(room, state, **kw):
    ev = {'key': room.get('key') or '', 'state': state, 'source': 'api', 'today': True, 'stale': False, 'live_status': 2 if state == 'live' else 4 if state == 'ended' else 0, 'room_id': '', 'live_start_time': '', 'live_end_time': '', 'title': '', 'aweme_id': '', 'ms': 0, 'reason': '', 'at': time.time()}
    ev.update(kw)
    return ev

def _remember(key, ev, name=''):
    '''缓存这次判定，并落一条事件。

    以前 API 判定只在内存里，事后查 events.jsonl 完全看不出「这一轮到底
    有没有调接口」；unknown（含没 aavid/token、接口报错、0 条）也照样落，
    才能区分「问不出来」和「没去问」。
    '''

    _CACHE[key] = {'at': time.time(), 'ev': ev}
    events.record('live_gate', room_key=ev.get('key') or key, room_name=name, room_status=ev.get('state') or '', ms=ev.get('ms') or 0, fallback_page=ev.get('state') == 'unknown', reason=ev.get('reason') or '', aweme_id=ev.get('aweme_id') or '')

def check_room(cfg, room, token=None, log=None):
    '''判一间：live（有 LIVING 场次）/ ended（有 FINISH 场次）/ unknown。

    跨零点：场次挂在开播日名下，11-09 23:59 开播的场子到 11-10 01:00
    仍然挂在 11-09 名下。所以「今天」和「昨天」的 LIVING 都要先问完，
    两天都没有 LIVING 才轮到 FINISH —— 不能因为今天（11-10）还没有场次、
    或今天先查到一条 FINISH，就把昨天跨零点还在播的场子误判成已结束。
    任一接口报错直接 unknown（交页面兜底），绝不拿「没问出来」当「已结束」。
    '''

    key = room.get('key') or ''
    aavid = str(room.get('aavid') or '').strip()
    name = room.get('name') or key
    now = time.time()
    cached = _CACHE.get(key)
    if cached and now - cached['at'] < TTL:
        return dict(cached['ev'])
    token = token if token is not None else _token(cfg, room)
    if not aavid:
        ev = _ev(room, 'unknown', reason='房间没有 aavid')
        _remember(key, ev, name)
        return ev
    if not token:
        ev = _ev(room, 'unknown', reason='没有千川 token')
        _remember(key, ev, name)
        return ev
    aweme, src = _aweme_of(cfg, room, token, log=log)
    if not aweme:
        ev = _ev(room, 'unknown', reason=src)
        _remember(key, ev, name)
        return ev
    today = datetime.now()
    days = [today.strftime('%Y-%m-%d'), (today - timedelta(days=1)).strftime('%Y-%m-%d')]
    base = {'advertiser_id': aavid, 'aweme_id': aweme, 'fields': json.dumps(['room_id', 'room_status', 'room_title', 'start_time', 'end_time']), 'page': 1, 'page_size': 20}
    def _probe(day, status):
        '''查一天的单个口径，返回 (rows, 错误原因, 耗时ms)。

        只问一个口径：跨零点必须先确认两天的 LIVING，才轮到 FINISH，
        所以不能像以前那样「今天命中 FINISH 就直接收工」。
        '''

        payload, ms = _call(P_ROOMS, dict(base, date_time=day, room_status=status), token)
        if payload.get('code') not in (0, None):
            return [], f'接口 code={payload.get('code')} {str(payload.get('message'))[:60]}', ms
        return _rows(payload), '', ms

    def _hit(want, rows, ms, reason):
        row = rows[0]
        return _ev(room, want, aweme_id=aweme, ms=round(ms, 1), room_id=str(row.get('room_id') or ''), live_start_time=str(row.get('start_time') or ''), live_end_time=str(row.get('end_time') or ''), title=str(row.get('room_title') or ''), reason=reason)

    ev = None
    total_ms = 0.0
    def _probe_one(day, status):
        nonlocal total_ms, ev
        rows, err, ms = _probe(day, status)
        total_ms += ms
        if err:
            ev = _ev(room, 'unknown', aweme_id=aweme, ms=round(total_ms, 1), reason=f'查 {day} {status} {err}')
            return
        return rows

    for day, label in (days[0], '今天'), (days[1], '昨天'):
        rows = _probe_one(day, 'LIVING')
        if ev is not None:
            break
        if not rows:
            continue
        reason = f'{label} {day} LIVING 命中 {len(rows)} 条' if label == '今天' else f'今天没有 LIVING → {label} {day} LIVING 命中（跨零点场次仍在播）'
        ev = _hit('live', rows, total_ms, reason)
        break
    if ev is None:
        for day, label in (days[0], '今天'), (days[1], '昨天'):
            rows = _probe_one(day, 'FINISH')
            if ev is not None:
                break
            if not rows:
                continue
            end_text = str(rows[0].get('end_time') or '')
            if label == '昨天' and (not end_text or end_text[:10] < days[0]):
                ev = _ev(room, 'unknown', aweme_id=aweme, ms=round(total_ms, 1), reason=f'昨天场次（结束 {end_text or '-'}）昨天已结束，今天还没有场次')
                break
            ev = _hit('ended', rows, total_ms, f'两天都没有 LIVING；{label} {day} FINISH 命中 {len(rows)} 条')
            break
    if ev is None:
        for n in range(2, LOOKBACK_DAYS + 1):
            day = (today - timedelta(days=n)).strftime('%Y-%m-%d')
            rows = _probe_one(day, 'LIVING')
            if ev is not None:
                break
            if not rows:
                continue
            ev = _hit('live', rows, total_ms, f'今天/昨天没有场次 → {n}天前 {day} LIVING 命中（跨零点/连播场次仍在播）')
            break
    if ev is None:
        ev = _ev(room, 'unknown', aweme_id=aweme, ms=round(total_ms, 1), reason=f'近 {LOOKBACK_DAYS + 1} 天都没有场次（{days[0]} / {days[1]}）')
    ev['aweme_src'] = src if aweme else ''
    _remember(key, ev, name)
    if log:
        label = {'live': '直播中', 'ended': '已结束'}.get(ev['state'], '未知')
        tail = ''
        if ev['state'] == 'live':
            tail = f'（场次 {ev['room_id'] or '-'}，开播 {ev['live_start_time'] or '-'}）'
        elif ev['state'] == 'unknown':
            tail = f'（{ev['reason']}）→ 回退页面判定'
        log(f'在播判定(API) {name}：{label} {ev['ms']:.0f}ms（aweme {aweme}，{src}）{tail}')
    return ev

def check_rooms(cfg, rooms, log=print):
    '''批量判（串行 + 内置限流），返回 {key: ev}。'''

    out = {}
    token = None
    for room in rooms:
        key = room.get('key') or ''
        if key:
            try:
                if token is None:
                    token = _token(cfg, room)
                out[key] = check_room(cfg, room, token=token, log=log)
            except Exception as e:
                ev = _ev(room, 'unknown', reason=f'{type(e).__name__}: {e}')
                _remember(key, ev, room.get('name') or key)
                out[key] = ev
                if log:
                    log(f'在播判定(API) {room.get('name') or key}：未知（{type(e).__name__}: {e}）→ 回退页面判定')
                continue
    return out

def clear_cache():
    '''值守新一轮开始时清掉，避免上一轮的结论被复用。'''

    with _LOCK:
        _CACHE.clear()

