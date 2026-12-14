'''live_base_info 旁路缓存：只读页面已经发生的响应，不发任何请求。

罗盘大屏（专业版 / 基础版）每约 3 秒会请求一次 live_base_info，本模块只在
page.on("response") 上挂监听，把 data 里的 live_status、场次时间和
server_cur_ts 按 room_id 缓存下来，供两处使用：

  · 在播判定：页面判「没在播」时，用接口证据反驳（collect._fill_board）；
  · 直播值守页：每间直播间状态点（web_app /api/watch/status）。

硬边界：
  · 不调用 goto / reload / 接口 —— 只读已经发生的响应；
  · live_status 只认 2（直播中）、4（已结束且 live_end_time/ts 有效），
    其余值、坏响应、超时一律 unknown，不参与改判；
  · 时间一律用 server_cur_ts（server_cur_time 是坏的）；
  · 超过 max_age 秒没有新响应就视为 stale，不能拿来当证据。
'''

import json
import re
import threading
import time
import urllib.parse
import weakref
from datetime import datetime
_LOCK = threading.Lock()
_RECORDS = {}
_ATTACHED = weakref.WeakSet()
_PAGE_ROOM = weakref.WeakKeyDictionary()
_CONFLICTS = {}
_DIAG = weakref.WeakKeyDictionary()
DEFAULT_MAX_AGE = 60

def _now_text(ts=None):
    try:
        return datetime.fromtimestamp(float(ts or time.time())).strftime('%H:%M:%S')
    except Exception:
        return ''

def _int(value):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0

def _room_id_of(url):
    try:
        query = urllib.parse.parse_qs(urllib.parse.urlparse(url or '').query)
        return str((query.get('room_id') or [''])[0] or '').strip()
    except Exception:
        return ''

def _diag_of(page, room_key=''):
    rec = _DIAG.get(page)
    if rec is None:
        rec = {'room_key': str(room_key or ''), 'req': 0, 'resp': 0, 'accept': 0, 'drop': {}, 'last_req': '', 'last_resp': '', 'last_room_id': '', 'last_status': 0}
        _DIAG[page] = rec
        return rec
    if room_key:
        rec['room_key'] = str(room_key)
    return rec

def _drop_note(info, reason):
    drop = info.get('drop')
    if isinstance(drop, dict):
        drop[reason] = drop.get(reason, 0) + 1

def _record_from(url, payload, room_key=''):
    '''把一条 live_base_info 响应折成证据；返回 (rec, 丢弃原因)。

    丢弃原因只给日志/取证用（no_room_id / no_live_status / server_cur_ts<=0），
    实际判定逻辑不变。
    '''

    rid = _room_id_of(url)
    if not rid:
        return (None, 'no_room_id')
    data = payload.get('data') if isinstance(payload, dict) else None
    if not isinstance(data, dict) or 'live_status' not in data:
        return (None, 'no_live_status')
    if _int(data.get('server_cur_ts')) <= 0:
        return (None, 'server_cur_ts<=0')
    rec = {'room_id': rid, 'room_key': str(room_key or ''), 'live_status': _int(data.get('live_status')), 'live_start_time': str(data.get('live_start_time') or ''), 'live_start_ts': _int(data.get('live_start_ts')), 'live_end_time': str(data.get('live_end_time') or ''), 'live_end_ts': _int(data.get('live_end_ts')), 'server_cur_ts': _int(data.get('server_cur_ts')), 'nickname': str(data.get('nickname') or ''), 'at': time.time()}
    return rec, ''

def ingest(url, payload, room_key=''):
    '''主动读取到的 live_base_info 按同一口径落一条证据（旁路之外的第二条路）。'''

    rec, reason = _record_from(url, payload, str(room_key or ''))
    if not rec:
        return {'discarded': reason}
    with _LOCK:
        old = _RECORDS.get(rec['room_id'])
        if old is None or rec['at'] >= old['at']:
            _RECORDS[rec['room_id']] = rec
    return describe(rec)

def diag(room_key=''):
    '''取一张页的取证计数（不传 key 就全给）。日志里用来说明卡在哪一环。'''

    with _LOCK:
        items = [dict(v) for v in _DIAG.values()]
    if room_key:
        items = [v for v in items if v.get('room_key') == str(room_key)]
    return items

def attach(page, room_key=''):
    '''给一张罗盘大屏页挂 live_base_info 监听（幂等，不发请求）。

    键一律用 page 对象（WeakSet / WeakKeyDictionary），不能用 id(page)：
    旧页被回收后 id 会被新页复用，复用后就永远走「已挂过」分支直接返回，
    新页实际一条监听都没挂上 —— 该间整轮零个 live_base_info 请求，
    界面只能显示「确认中」。真机复现到的就是这种「每轮恰好一间、哪一间不定」。
    '''

    if page is None:
        return False
    with _LOCK:
        if page in _ATTACHED:
            if room_key:
                _PAGE_ROOM[page] = str(room_key)
            _diag_of(page, str(room_key or ''))
            return False
        _ATTACHED.add(page)
        if room_key:
            _PAGE_ROOM[page] = str(room_key)
        info = _diag_of(page, str(room_key or ''))
    def _on_request(req):
        try:
            url = req.url or ''
            if 'live_base_info' not in url:
                return
            with _LOCK:
                info['req'] += 1
                info['last_req'] = f'room_id={_room_id_of(url) or '-'} {url[:110]}'
        except Exception:
            return

    def _on_response(resp):
        try:
            url = resp.url or ''
            if 'live_base_info' not in url:
                return
            with _LOCK:
                info['resp'] += 1
                info['last_resp'] = url[-180:]
            if '/compass_api/' not in url:
                with _LOCK:
                    _drop_note(info, 'not_compass_api')
                return
        except Exception:
            return
        payload = json.loads(resp.text())
        try:
            rec, reason = _record_from(url, payload, _PAGE_ROOM.get(page, ''))
            if not rec:
                with _LOCK:
                    _drop_note(info, reason or 'unknown')
                return
            with _LOCK:
                info['last_room_id'] = rec['room_id']
                info['last_status'] = rec['live_status']
                info['accept'] = info.get('accept', 0) + 1
                old = _RECORDS.get(rec['room_id'])
                if old is None or rec['at'] >= old['at']:
                    _RECORDS[rec['room_id']] = rec
        except Exception:
            return

    page.on('request', _on_request)
    page.on('response', _on_response)
    return True

def _today_start_ts():
    '''今天 00:00 的 epoch（本地时区）。用于「当日有效」这道闸。'''

    now = datetime.now()
    return time.mktime(datetime(now.year, now.month, now.day).timetuple())

def _same_day(text, today_ts):
    '''live_end_time 的日期部分是不是今天。'''

    m = re.match('\\s*(\\d{4})-(\\d{1,2})-(\\d{1,2})', str(text or ''))
    if not m:
        return False
    try:
        day = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return False
    return day.date() == datetime.fromtimestamp(today_ts).date()

def _state_of(rec, max_age):
    '''把原始证据折算成 live / ended / unknown，过期一律 unknown。

    当日闸（2026-11-08 用户指出）：证据的 server_cur_ts 不是今天的，或者
    live_end_time 早于今天零点，都不能作为「今天在播/已下播」的依据 ——
    否则会把昨天 00:07 的结束时间当成今天已下播，直接导致整间不采。
    这类证据一律 unknown（界面显示「确认中」），让调用方重新取当前场次。
    '''

    age = max(0.0, time.time() - float(rec.get('at') or 0))
    stale = age > float(max_age)
    status = _int(rec.get('live_status'))
    if stale:
        return ('unknown', True)
    today = _today_start_ts()
    if _int(rec.get('server_cur_ts')) < today:
        return ('unknown', True)
    if status == 2:
        return ('live', False)
    if status == 4:
        end_ts = _int(rec.get('live_end_ts'))
        if end_ts > 0:
            return ('ended', False) if end_ts >= today else ('unknown', True)
        if _same_day(rec.get('live_end_time'), today):
            return ('ended', False)
        return ('unknown', True)
    return ('unknown', False)

def describe(rec, max_age=DEFAULT_MAX_AGE):
    if not rec:
        return
    state, stale = _state_of(rec, max_age)
    ts = _int(rec.get('server_cur_ts'))
    today = _today_start_ts()
    return {'room_id': rec.get('room_id') or '', 'room_key': rec.get('room_key') or '', 'live_status': _int(rec.get('live_status')), 'state': state, 'stale': stale, 'today': ts >= today, 'age': round(max(0.0, time.time() - float(rec.get('at') or 0)), 1), 'live_start_time': rec.get('live_start_time') or '', 'live_end_time': rec.get('live_end_time') or '', 'live_end_ts': _int(rec.get('live_end_ts')), 'server_cur_ts': ts, 'confirmed_at': _now_text(ts or rec.get('at')), 'nickname': rec.get('nickname') or ''}

def verdict(room_id, max_age=DEFAULT_MAX_AGE):
    '''按场次号取最新证据；没有 / 过期返回 None（调用方维持原判据）。'''

    rid = str(room_id or '').strip()
    if not rid:
        return
    with _LOCK:
        rec = dict(_RECORDS[rid]) if rid in _RECORDS else None
    if not rec:
        return
    return describe(rec, max_age)

def brief(ev):
    '''给结果/日志用的小字典（不带原始 body）。'''

    if not ev:
        return
    return {key: ev.get(key) for key in ('room_id', 'live_status', 'state', 'stale', 'today', 'age', 'live_start_time', 'live_end_time', 'server_cur_ts', 'confirmed_at')}

def snapshot(max_age=DEFAULT_MAX_AGE):
    '''值守页用：每个配置房间 key 的最新状态。

    没有证据的房间不出现（前端显示中性「确认中」），绝不猜在播/已结束。
    '''

    with _LOCK:
        records = [dict(rec) for rec in _RECORDS.values()]
    newest = {}
    for rec in records:
        key = rec.get('room_key') or ''
        if key:
            old = newest.get(key)
            if old is None or rec.get('at', 0) >= old.get('at', 0):
                newest[key] = rec
    rooms = {}
    ids = {}
    for key, rec in newest.items():
        rooms[key] = describe(rec, max_age)
        ids[key] = rec.get('room_id') or ''
    return {'at': _now_text(), 'max_age': int(max_age), 'rooms': rooms, 'room_ids': ids}

def mark_conflict(room_id, ev=None):
    '''记下「页面在播 / 接口已结束」的冲突，下一轮按不在播处理。'''

    rid = str(room_id or '').strip()
    if not rid:
        return
    with _LOCK:
        _CONFLICTS[rid] = {'live_end_time': (ev or {}).get('live_end_time') or '', 'server_cur_ts': (ev or {}).get('server_cur_ts') or 0, 'at': time.time()}

def conflicted(room_id):
    '''这个场次号上一轮是否已标过「页面在播 / 接口已结束」。'''

    rid = str(room_id or '').strip()
    with _LOCK:
        return dict(_CONFLICTS[rid]) if rid in _CONFLICTS else None

def clear_conflict(room_id):
    rid = str(room_id or '').strip()
    with _LOCK:
        _CONFLICTS.pop(rid, None)

