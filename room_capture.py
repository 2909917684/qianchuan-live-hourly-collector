'''直播间模式：采千川大屏 + 素材表现 + 罗盘（支持多间一起采）。

为什么要「批量」而不是一间一间来（用户定的）：
  · 同时值守 3 间以上，一间一间串行采，最后一间的截图会比整点晚一两分钟，
    每小时那一轮的数就不准了；
  · 每间都重开浏览器 + 重进方舟，光启动就十几秒，还容易触发风控。

所以流程改成：
  1. 罗盘：一次登录态，逐间开大屏读 GMV/退款，顺手拿当前场次的 live_room_id；
  2. 千川：同一个常驻浏览器、每间一个标签页，全部点刷新 → 等 4 秒 → 全部截图，
     3 间也只差一两秒；
  3. 截图之后再逐间读提示框（5 分钟流速）、点素材表现 —— 这部分慢一点没关系，
     因为数已经被截下来了。

「准点截图」（整点轮）：提前约 3 分钟调 prepare_batch() 只预热整点那一间的大屏，
到点只做「刷新 + 截图」，截到的就是那一刻的画面。

不碰飞书回填（writeback 跳过）：这页只管采、出图、出数。
'''

import queue
import re
import shutil
import threading
import time
import urllib.parse
from concurrent.futures import Future
from datetime import (date, datetime, timedelta)
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from PIL import Image
from tooltip_parse import tip_cell_minute, tip_target_minute
import browser_pool
import ec_config
import events
import popup

def _money(value):
    try:
        return f'{float(value):,.2f}'
    except (TypeError, ValueError):
        return ''

_LABELS = {'cost': '总消耗', 'coupon': '优惠券', 'subsidy': '补贴', 'pay_amount': 'GMV', 'refund_amount': '退款金额', 'refund_rate': '退款率', 'gmv': '净成交金额', 'roi': '综合ROI', 'orders': '成交订单数', 'cvr': '观看成交转化率', 'order_cost': '成交订单成本', 'online': '实时在线', 'cost_5min': '5分钟消耗', 'roi_5min': '5分钟ROI', 'tip_range': '提示框时段'}
_EXPECTED_KEYS = ('pay_amount', 'refund_amount', 'refund_rate', 'cost', 'coupon', 'subsidy', 'gmv', 'roi', 'orders', 'cvr', 'order_cost', 'online', 'cost_5min', 'roi_5min', 'tip_range')
_OPTIONAL_KEYS = ('orders',)
_REQUIRED_KEYS = tuple((k for k in _EXPECTED_KEYS if k not in _OPTIONAL_KEYS))

def _missing_keys(values):
    '''必采项里真正没取到值的键（选采项不算缺）。

    不能用 len(values)：空串也会占一个键（罗盘退款金额没解析到时
    values["refund_amount"]=""），那样会显示成「14/15 缺 2 项」，
    数字对不上，人工复核时反而更迷惑。
    '''

    return [k for k in _REQUIRED_KEYS if (values or {}).get(k) in (None, '')]

def _plain_pct(text):
    '''罗盘给的 "7.18%" → "7.18"（跟老采集落表口径一致）。'''

    return str(text or '').replace('%', '').strip()

def _flow_ok(tip):
    '''5 分钟提示框里有没有采到有效消耗（>0）。'''

    try:
        return float((tip or {}).get('cost_5min') or 0) > 0
    except (TypeError, ValueError):
        return False

def _num(text):
    try:
        return float(str(text or '').replace(',', '').replace('%', ''))
    except (TypeError, ValueError):
        return

def _plausible(ocr, page, rate=False):
    '''截图 OCR 和页面值比一下：差太多说明 OCR 认错了（单位/串行/串列）。

    金额看相对差 20%；百分比看绝对差 1.5 个点 —— 高消耗直播间 OCR
    把隔壁卡的占比读过来时，百分比只差几个点，相对差不一定大。
    '''

    a, b = _num(ocr), _num(page)
    if a is None or b is None:
        return True
    if b == 0:
        return a == 0
    if rate:
        return abs(a - b) <= 1.5
    return abs(a - b) / abs(b) * 100 <= 20

def _live_id_from_url(url):
    query = urllib.parse.parse_qs(urllib.parse.urlparse(str(url or '')).query)
    return (query.get('live_room_id') or [''])[0]

def _name_key(text):
    '''房间名比对用的归一化：去掉空格/标点，只留中英文数字。'''

    return ''.join((ch for ch in str(text or '').lower()
         if ch.isalnum() or '一' <= ch <= '鿿'))

def _room_mismatch(expected_live, expected_name, page_live, page_name):
    '''截图前校验：当前页面确实是目标直播间。返回空串=通过。

    并发跑多间时，同一个 Chrome 里各开一张标签页，worker 互相不切页；
    但如果开页落错（旧场次/同账号另一间），截图和读数都会记到错误的
    房间名下。所以这里在上游状态校验之外再做一次页面级断言：
      · 两边都有场次号 → 必须一致；
      · 场次号缺失 → 用房间名互相比对（允许简称/去空格差异）；
      · 两边都拿不到 → 无法证伪，放行，由 shot_verify 标注"未取到"。
    '''

    want_live = str(expected_live or '').strip()
    got_live = str(page_live or '').strip()
    if want_live and got_live:
        if got_live != want_live:
            return f'页面未切到目标直播间（当前场次号={got_live}，期望={want_live}）'
        return ''
    want = _name_key(expected_name)
    got = _name_key(page_name)
    if want and got and want not in got and got not in want:
        return f'页面未切到目标直播间（当前={page_name}，期望={expected_name}）'
    return ''

def _qc_url_with(room, live_room_id):
    '''把千川大屏 URL 里的 live_room_id 换成当前场次的。

    没有存链接也行：实测 board-next 只认 live_room_id + aavid（anchorId
    可有可无），所以用账户 ID 现拼一条即可。

    罗盘这轮没给出场次号时不能再跳过千川（那会让每间每轮都空着）：
    只带 aavid 打开 board-next，千川会自己落到当前在播那一间（run_once
    的 --no-room-id 实测可行）。落错页由 _qc_round 里再校验。
    '''

    url = (room.get('qianchuan_url') or '').strip()
    aavid = str(room.get('aavid') or '').strip()
    if not url:
        if not aavid:
            return ''
        if live_room_id:
            return f'https://qianchuan.jinritemai.com/board-next?live_room_id={live_room_id}&aavid={aavid}'
        return f'https://qianchuan.jinritemai.com/board-next?aavid={aavid}'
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

def _find_room(cfg, room_key):
    for room in cfg.get('rooms') or []:
        if room.get('key') != room_key:
            continue
        return room

def _guard_live(cfg, items, emit):
    '''用场次号直进千川之前的归属校验（防止「拿错间」）。

    罗盘大屏是常驻页，切店/串页/缓存都可能把别间的 live_room_id 留在这间
    名下。拿它拼 board-next 直进，轻则页面切不过去（0 图），重则把别间的
    数记到本间台账上。两道校验，都只做「有证据才动手」：
      1. 同一轮里两间拿到同一个场次号 → 至少有一间是错的，两间都改成
         自动落地（只带 aavid），落地后按页面场次/房间名再校验；
      2. 千川「今日直播场次」接口给得出本间场次却不一致 → 以接口为准。
    接口拿不到本间场次（不在播/限流）时不动，保持罗盘原值。
    '''

    import live_gate
    dup = {}
    for it in items:
        live = str(it.get('live_room_id') or '')
        if live:
            dup.setdefault(live, []).append(it['key'])
    for live, keys in dup.items():
        if len(keys) < 2:
            continue
        for it in items:
            if it['key'] not in keys:
                continue
            it['live_room_id'] = ''
            it['qc_room']['live_room_id'] = ''
            it['qc_room']['qianchuan_url'] = _qc_url_with(it['qc_room'], '')
            emit(f'[{it['name']}] 场次号 {live} 同时出现在 {len(keys)} 间，无法确定归属，改成自动落地（落地后按页面校验）')
    rooms = []
    for it in items:
        room = _find_room(cfg, it['key'])
        if room is not None:
            rooms.append(room)
    if not rooms:
        return
    try:
        evs = live_gate.check_rooms(cfg, rooms, log=None)
    except Exception:
        return
    for it in items:
        live = str(it.get('live_room_id') or '')
        ev = (evs or {}).get(it['key']) or {}
        own = str(ev.get('room_id') or '')
        if own:
            if ev.get('state') != 'live' or own == live:
                continue
            if live:
                emit(f'[{it['name']}] 罗盘给的场次 {live} 不是本间的（接口场次 {own}），按本间场次直进')
            else:
                emit(f'[{it['name']}] 罗盘没给场次号，按接口场次 {own} 直进千川')
            it['live_room_id'] = own
            it['qc_room']['live_room_id'] = own
            it['qc_room']['qianchuan_url'] = _qc_url_with(it['qc_room'], own)

_WARM = {}
_WARM_LOCK = threading.Lock()
_COMPASS_Q = queue.Queue()
_COMPASS_THREAD = None
_COMPASS_TLOCK = threading.Lock()

def _in_compass_thread():
    return threading.current_thread() is _COMPASS_THREAD

def _compass_worker():
    while True:
        item = _COMPASS_Q.get()
        if item is None:
            return
        fn, fut = item
        if not fut.set_running_or_notify_cancel():
            continue
        try:
            fut.set_result(fn())
        except BaseException as e:
            fut.set_exception(e)

def _ensure_compass_thread():
    global _COMPASS_THREAD
    with _COMPASS_TLOCK:
        if _COMPASS_THREAD is None or not _COMPASS_THREAD.is_alive():
            _COMPASS_THREAD = threading.Thread(target=_compass_worker, name='compass-worker', daemon=True)
            _COMPASS_THREAD.start()
    return _COMPASS_THREAD

def _compass_call(fn, timeout=None):
    '''把 fn 丢进罗盘工作线程执行，返回结果（异常原样抛回）。'''

    if _in_compass_thread():
        return fn()
    _ensure_compass_thread()
    fut = Future()
    _COMPASS_Q.put((fn, fut))
    return fut.result(timeout=timeout)

def _close_warm_impl():
    with _WARM_LOCK:
        sess = _WARM.pop('sess', None)
        _WARM.clear()
    try:
        if sess is not None:
            sess.close()
            return
    except Exception:
        pass

def close_warm():
    '''值守停止 / 程序退出时把常驻罗盘浏览器关掉（在罗盘线程里关）。'''

    if _COMPASS_THREAD is None:
        _close_warm_impl()
        return
    try:
        _compass_call(_close_warm_impl, timeout=60)
        return
    except Exception:
        return

def _warm_session(cfg, room, emit=None):
    '''拿这间可用的罗盘 Session（同一线程里复用，换账号才重开）。'''

    import compass
    accs = {a.get('key'): a for a in cfg.get('compass_accounts') or []}
    acc = accs.get(room.get('compass_key')) or next(iter(accs.values()), None)
    if acc is None:
        raise RuntimeError('配置里没有罗盘登录账号')
    acc_key = str(acc.get('key') or '')
    tid = threading.get_ident()
    with _WARM_LOCK:
        sess = _WARM.get('sess')
        if sess is not None and _WARM.get('tid') == tid and _WARM.get('acc') == acc_key and compass._page_alive(sess.page):
            return sess
        if sess is not None and _WARM.get('tid') != tid:
            raise RuntimeError('罗盘会话只能在罗盘工作线程里用')
        old = sess
        _WARM.clear()
    try:
        if old is not None:
            old.close()
    except Exception:
        pass
    sess = compass.Session(acc, acc.get('profile') or acc['key'])
    sess.open()
    with _WARM_LOCK:
        _WARM.update({'sess': sess, 'tid': tid, 'acc': acc_key})
    if emit:
        emit('罗盘登录态已打开（之后几轮复用）')
    return sess

def _compass_page(cfg, room, emit=None, reuse=True):
    '''这间的罗盘大屏页；没开就开一张（概览页留着切店用）。'''

    import compass
    sess = _warm_session(cfg, room, emit)
    if reuse:
        page = compass.room_page(sess, room)
        if page is not None:
            return sess, page
    shop = compass.shop_of_store(cfg, room.get('store'))
    emit and emit(f'[{room.get('name') or room.get('key')}] 打开罗盘大屏…')
    _how, page = compass.open_screen(sess, shop, room)
    return sess, page

def capture_switch_detail(cfg, room, live_room_id, outdir, stamp, log=None):
    '''换播：截这场的直播详情整页 + 两张转化漏斗（在罗盘线程里跑）。

    返回 compass.capture_live_detail 的结果：{"paths": [...], "warnings": [...]}。
    '''

    import compass
    def _run():
        sess = _warm_session(cfg, room, log)
        return compass.capture_live_detail(sess, cfg, room, live_room_id, outdir, stamp, emit=log)

    return _compass_call(_run, timeout=240)

def _compass_open(cfg, rooms, emit=None):
    '''一次把多间的大屏都开好：同店只切一次店，同店几间连着点开。

    原来每间各调一次 open_screen，「切店 → 等概览重画」就重复 N 遍；
    3 间分散在 3 个店时省不掉，但同店几间这一轮只切一次，快十几秒。
    返回 (罗盘 session, {key: page}, {key: 错误})。
    '''

    import compass
    out, errors = {}, {}
    if not rooms:
        return None, out, errors
    allowed, why = compass.allowed_now()
    if not allowed:
        for room in rooms:
            errors[room.get('key')] = f'{why}（这轮不访问）'
        return None, out, errors
    try:
        sess = _warm_session(cfg, rooms[0], emit)
    except Exception as e:
        if compass._is_stop_cycle(e):
            raise
        for room in rooms:
            errors.setdefault(room.get('key'), f'{type(e).__name__}: {e}')
        return None, out, errors
    try:
        shops = None
        if len(shops) == 1:
            shop = next(iter(shops))
            if shop:
                pass
        try:
            cur = compass.current_shop(sess)
        except Exception:
            cur = ''
        else:
            if compass._norm(cur) != compass._norm(shop):
                emit and emit(f'罗盘切店铺 → {shop}…')
                names = []
                for r in rooms:
                    names.extend(compass._room_names(r))
                compass.switch_shop(sess, shop, say=emit, expect_names=names)
                sess.shop = shop
            pages, errs = compass.open_screens(sess, cfg, rooms, emit)
            out.update(pages)
            errors.update(errs)
    except Exception as e:
        if compass._is_stop_cycle(e):
            raise
        for room in rooms:
            errors.setdefault(room.get('key'), f'{type(e).__name__}: {e}')
        return None, out, errors
    return sess, out, errors

def prepare_batch(cfg, keys, log=None, pool=None):
    '''准点截图前把罗盘/千川页都开好，到点只刷新+截图。

    返回 {key: {live_room_id, qc_room}}；罗盘打不开的记 error，
    采集时会退回现场开页（会晚一点，日志里写明）。
    '''

    emit = log or print
    def _run():
        out = {}
        rooms = []
        for key in keys:
            room = _find_room(cfg, key)
            if room is None:
                out[key] = {'error': f'没有这间：{key}'}
            else:
                rooms.append(room)
        if rooms:
            emit(f'罗盘预热：一次开 {len(rooms)} 间的大屏…')
            _sess, pages, errs = _compass_open(cfg, rooms, emit)
            for room in rooms:
                key = room['key']
                page = pages.get(key)
                if page is None:
                    out[key] = {'error': '罗盘：' + (errs.get(key) or '大屏没开出来')}
                    continue
                try:
                    live = _live_id_from_url(getattr(page, 'url', ''))
                except Exception:
                    live = ''
                if not live:
                    live = _live_id_from_body(page)
                    if live:
                        emit(f'[{room.get('name') or key}] 场次号从大屏正文取到：{live}')
                qc_room = dict(room)
                qc_room['qianchuan_url'] = _qc_url_with(room, live)
                qc_room['live_room_id'] = live
                out[key] = {'live_room_id': live, 'qc_room': qc_room}
        return out

    out = _compass_call(_run)
    if pool is not None:
        try:
            pool.submit((lambda st: _preopen(st, out, emit)))
        except Exception as e:
            emit(f'[预热] 千川页没开出来：{type(e).__name__}: {e}')
        return out
    return out

def _preopen(state, prepared, emit):
    '''池线程：把每间的大屏标签页先开出来（不进程序、不刷新）。'''

    import collect
    page = browser_pool.list_page(state, log=emit)
    boards = state.setdefault('boards', {})
    pre = state.setdefault('preloaded', {})
    lives = state.setdefault('live', {})
    wedged = ''
    for key, item in prepared.items():
        if item.get('error'):
            continue
        if wedged:
            pre[key] = {'room': key, 'error': wedged}
            continue
        old = boards.get(key)
        try:
            if old is not None and old.is_closed():
                old = None
        except Exception:
            old = None
        if old is not None:
            if lives.get(key) == item.get('live_room_id'):
                continue
        if old is not None:
            browser_pool.drop_board(state, key)
        res, target, _ok = collect.open_board(page, item['qc_room'], prewarm=True)
        if target is not None:
            boards[key] = target
            pre[key] = dict(res)
            lives[key] = item.get('live_room_id') or ''
            continue
        if not _qc_wedged(res):
            continue
        wedged = '千川大屏打不开（浏览器整段不响应，预热不再逐间重试；采集时会重开浏览器再采）'
        pre[key] = dict(res, error=wedged)
        emit(f'[预热] {item.get('name') or key} 大屏打不开，判定浏览器卡死，剩余直播间跳过预热')
        continue
    emit(f'[预热] 千川大屏已开 {len(boards)} 间，等整点刷新截图')

def _qc_prefetch(state, rooms, emit):
    '''池线程：罗盘还在跑的时候，先把方舟列表页和千川大屏标签页开出来。

    罗盘和千川是两个浏览器（不同 profile、不同线程），页面互不影响，
    所以这一步真的和罗盘并行，不是「先做完罗盘再开千川」。

    此时罗盘还没给出场次号，只能按「只带 aavid」的自动落地链接开页；
    等场次号回来，_qc_prepare 在同一张页上 goto 到带场次号的地址 ——
    省掉点方舟账户那次 SSO（实测 30~40 秒，列表 0 行时更久）。

    失败只记日志、绝不往外抛：池线程里抛异常会把整个浏览器关掉。
    '''

    try:
        ctx = state.get('ctx')
        if ctx is None:
            return
        if state.get('list') is None:
            pass
        try:
            state['list'] = ctx.pages[0] if ctx.pages else ctx.new_page()
        except Exception:
            pass
        else:
            boards = state.setdefault('boards', {})
            pre = state.setdefault('preloaded', {})
            lives = state.setdefault('live', {})
            opened = 0
            for room in rooms:
                key = room.get('key')
                url = str(room.get('qianchuan_url') or '')
                if not key or not url:
                    continue
                old = boards.get(key)
    except Exception as e:
        emit(f'[预热] 千川预开跳过：{type(e).__name__}: {e}')
    emit(f'[预热] 千川大屏并联预开 {opened} 间（罗盘同时在跑），等场次号切页')
    browser_pool.list_page(state, timeout=12, log=emit)
    dead = str(state.get('fangzhou_dead') or '')
    if dead:
        emit(f'[预热] {dead}，本轮千川将跳过（请重新登录方舟）')

def _board_drawn(page):
    '''图表画布已经画出来了（刷新后没画完就截图会截到空白）。'''

    import collect
    try:
        return bool(collect._chart_rects(page))
    except Exception:
        return False

def _board_ready(page):
    '''画布出来了、KPI 也过了第一排 —— 用来判断刷新后是不是还在半加载。

    实测 17:37/17:52 两轮大屏只渲染了第一排 3 个指标、没有图表画布，
    这种半残页面取数必然读不到流速；固定等 2 秒挡不住。
    '''

    if not _board_drawn(page):
        return False
    try:
        import run_once
        return len(run_once._dom_values(page.inner_text('body') or '')) >= 6
    except Exception:
        return False

def _latest_chart_tip(page, emit=None):
    '''在图表右端找一个能出提示框的点，返回 tip。

    不依赖鼠标坐标校准：右端这几个比例都是实测能出提示框的位置，
    谁先出数用谁。读不到就说明图表没画好/整块没刷新。
    '''

    import collect
    rects = collect._chart_rects(page)
    if not rects:
        return
    x, y, w, h = max(rects, key=(lambda r: r[2] * r[3]))
    for fx in (0.92, 0.9, 0.8, 0.95, 0.65, 0.45):
        hx, hy = int(x + w * fx), int(y + h * 0.55)
        page.mouse.move(hx, hy)
        for _ in range(5):
            time.sleep(0.3)
            tip = collect._dom_tip(page, hx, hy)
            if not tip:
                continue
            if not tip.get('tip_range'):
                continue
            return tip

def _board_fresh(page, target_min):
    '''大屏刷新有效没有：图表最新一格不能落后目标格。

    18:52 实测整块大屏没更新，图表还停在 18:35，目标格 18:40 根本不存在，
    怎么悬停都没有提示框。这里直接拿图表右端的提示框时间做判据。
    返回 (是否够新, 说明)。
    '''

    tip = _latest_chart_tip(page)
    if not tip:
        return (False, '图表没有提示框（还没画好/整块没刷新）')
    cell = tip_cell_minute(tip)
    if cell is None:
        return (False, '图表提示框没有时间')
    lag = (int(target_min) - cell) % 1440
    if lag > 720:
        lag -= 1440
    if lag <= 0:
        return True, f'图表最新 {cell // 60:02d}:{cell % 60:02d}'
    return False, f'图表最新 {cell // 60:02d}:{cell % 60:02d}，落后目标 {lag} 分钟'

def _reload_boards(items, emit):
    '''重载这些大屏页，等出数，返回还能用的列表。'''

    import collect
    for it in items:
        try:
            it['target'].reload(wait_until='domcontentloaded', timeout=45000)
        except Exception as e:
            it['ready'] = False
            it['fail'] = f'重载失败：{type(e).__name__}: {e}'
            continue
    pages = [(it['key'], it['target']) for it in items if it.get('ready')]
    if not pages:
        return []
    states = collect.wait_boards(pages, wait=30, emit=emit)
    out = []
    for it in items:
        if it.get('ready'):
            bstate, why, body = states.get(it['key'], ('timeout', '没等到', ''))
            it['opened'] = dict(it.get('opened') or {})
            try:
                ok = collect._fill_board(it['opened'], it['target'], bstate, why, body, say=emit)
            except collect.StopCycle as e:
                ok = False
                it['fail'] = str(e)
            if ok:
                out.append(it)
                continue
            it['ready'] = False
            it['fail'] = it['fail'] or it['opened'].get('error') or f'页面状态 {bstate}'
    return out

def _auto_land_ok(state, it, emit):
    '''没有场次号、让千川自己落地时，确认它真的进了「当前在播」那一场。

    落错会落到千川首页或上一场的大屏：首页是当日累计、旧场次是上一场的
    累计，两种都不是本场数据。宁可这轮空着，也绝不写错数。
    '''

    opened = it.get('opened') or {}
    lid = str(opened.get('live_room_id') or '')
    status = (opened.get('room_status') or ('', ''))[0]
    if lid or status == '直播中' or opened.get('api_live_override'):
        if lid:
            state.setdefault('live', {})[it['key']] = lid
        return True
    it['fail'] = '千川没落到当前在播间（页面既没有当前场次号，也不是「直播中」），这轮不采（避免读到当日累计）'
    browser_pool.drop_board(state, it['key'])
    state.setdefault('live', {}).pop(it['key'], None)
    emit(f'[{it['name']}] {it['fail']}')
    return False

def _scene_reason(result, want):
    '''校验页面落地的是不是「当前在播场次」。返回空串=通过。

    2026-11-05 修：旧判据要求「没有场次号时开播日期必须是今天」，跨天在播
    （11-04 06:07 开播、11-05 凌晨仍在播）会被误判成历史场次而整间拒采。
    现在只认页面的实时证据：
      · 读到场次号且与期望不一致 → 旧场次，丢弃；
      · 没有场次号时，只有页面明确写「已结束」才丢弃；「直播中」或状态
        读不到都放行（开播日期不再作为判据）。
    '''

    want = str(want or '')
    got = str(result.get('live_room_id') or '')
    if got and want and got != want:
        return f'千川大屏落地场次与当前场次不一致（期望 {want}，实际 {got}），按旧场次丢弃'
    if not got and not result.get('api_live_override'):
        status = (result.get('room_status') or ('', ''))[0]
        if status == '已结束':
            return '千川大屏显示本场「已结束」且没有当前场次号，按旧场次丢弃'
    return ''

def _qc_prepare(state, items, emit):
    '''池线程：把每间的大屏页开好、等出数（并发前的公共一步）。

    点方舟账户拿 SSO 只能在这个线程里串行做；页面开出来之后交给各自的
    worker 线程接管（同一个 Chrome，各自一张标签页）。

    返回 ready 列表。
    '''

    import collect
    import compass
    t_list = time.time()
    page = browser_pool.list_page(state, log=emit)
    events.timing('千川列表页', time.time() - t_list)
    dead = str(state.get('fangzhou_dead') or '')
    if dead:
        emit(f'[千川] {dead}，本轮千川跳过（请重新登录方舟后再采）')
        for it in items:
            it['fail'] = f'{dead}，本轮千川跳过'
            it['target'] = None
            it['opened'] = {}
        return []
    boards = state.setdefault('boards', {})
    pre = state.setdefault('preloaded', {})
    lives = state.setdefault('live', {})
    page_dirty = False
    wedged = ''
    for it in items:
        if compass.stop_requested():
            it['fail'] = '值守已停止'
            it['target'] = None
            it['opened'] = {}
            continue
        key = it['key']
        target = boards.get(key)
        want = str(it.get('live_room_id') or '')
        try:
            if target is not None and target.is_closed():
                target = None
        except Exception:
            target = None
        if target is not None and want and lives.get(key) != want:
            prev = str(lives.get(key) or '')
            if prev:
                browser_pool.drop_board(state, key)
                target = None
            else:
                live_url = str(it['qc_room'].get('qianchuan_url') or '')
                if live_url:
                    emit(f'[{it['name']}] 并联预开的大屏页切到当前场次…')
                    try:
                        target.goto(live_url, wait_until='commit', timeout=15000)
                        lives[key] = want
                    except Exception as e:
                        emit(f'[{it['name']}] 切场次失败，重新打开大屏：{type(e).__name__}: {e}')
                        browser_pool.drop_board(state, key)
                        target = None
                else:
                    browser_pool.drop_board(state, key)
                    target = None
        if target is not None:
            try:
                cur_url = target.url or ''
            except Exception:
                cur_url = ''
            if not browser_pool._is_board_url(cur_url):
                emit(f'[{it['name']}] 丢弃非大屏页（当前 {cur_url or '未知'}），重新打开千川大屏…')
                browser_pool.drop_board(state, key)
                target = None
                page_dirty = True
        url = str(it['qc_room'].get('qianchuan_url') or '')
        if not url:
            it['fail'] = '这间既没配 aavid 也没存千川大屏链接，打不开千川大屏'
            it['target'] = None
            it['opened'] = {}
            continue
        it['auto_live'] = not want
        if target is None:
            if wedged:
                it['fail'] = wedged
                it['target'] = None
                it['opened'] = {'error': wedged}
                continue
            if page_dirty:
                try:
                    page = browser_pool.list_page(state, force=True, log=emit)
                    emit('[千川] 方舟列表页已重载（登录态/列表可能已经过期）')
                except Exception as e:
                    emit(f'[千川] 方舟列表页重载失败：{type(e).__name__}: {e}')
                page_dirty = False
            emit(f'[{it['name']}] 打开千川大屏…')
            t_open = time.time()
            try:
                res, target, _ok = collect.open_board(page, it['qc_room'], prewarm=True)
            except Exception as e:
                target, res = None, {'room': key, 'aavid': it['qc_room'].get('aavid'), 'at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'), 'error': f'{type(e).__name__}: {e}'}
            events.timing('千川开屏', time.time() - t_open, room=it['name'])
            if target is None and _qc_wedged(res):
                detail = str(res.get('error') or '')
                if any(boards.values()):
                    it['fail'] = f'千川大屏打不开：{detail or '开屏超时'}（同浏览器的其他直播间正常）'
                else:
                    wedged = '千川大屏打不开（浏览器整段不响应，本轮不再逐间重试；会重开浏览器后重采）'
                    it['fail'] = wedged + (f'；原始报错：{detail}' if detail else '')
            elif target is None:
                first = res
                emit(f'[{it['name']}] 列表没命中这行，强制重载方舟列表页后重试…')
                t_retry = time.time()
                try:
                    page = browser_pool.list_page(state, force=True, log=emit)
                    again, target, _ok = collect.open_board(page, it['qc_room'], prewarm=True)
                except Exception as e:
                    target, again = None, {'room': key, 'aavid': it['qc_room'].get('aavid'), 'at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'), 'error': f'{type(e).__name__}: {e}'}
                events.timing('千川开屏(重试)', time.time() - t_retry, room=it['name'])
                res = again if target is not None else first
            if target is not None:
                if (res or {}).get('fallback'):
                    emit(f'[{it['name']}] {res['fallback']}')
            pre[key] = dict(res)
            lives[key] = want
            if target is not None:
                boards[key] = target
        it['target'] = target
        it['opened'] = dict(pre.get(key) or {})
        continue
    def _settle(it, bstate, why, body):
        '''把一张大屏的等待结果落到 it：读数、校验场次、返回是否可用。'''

        it['opened'] = dict(it.get('opened') or {})
        try:
            ok = collect._fill_board(it['opened'], it['target'], bstate, why, body, say=emit)
        except collect.StopCycle as e:
            browser_pool.drop_board(state, it['key'])
            it['fail'] = str(e)
            return False
        if ok and it.get('auto_live'):
            ok = _auto_land_ok(state, it, emit)
        elif ok and it.get('live_room_id'):
            scene_bad = _scene_reason(it['opened'], it['live_room_id'])
            if scene_bad:
                ok = False
                it['fail'] = scene_bad
                browser_pool.drop_board(state, it['key'])
                lives.pop(it['key'], None)
        it['ready'] = ok
        if ok:
            lid = str((it['opened'] or {}).get('live_room_id') or '')
            if lid:
                lives[it['key']] = lid
            return ok
        it['fail'] = it.get('fail') or it['opened'].get('error') or f'页面状态 {it['opened'].get('state')}'
        if (not it['fail'] or '页面状态 timeout' in str(it['fail'])) and body and '整体趋势' in body and not collect._dom_values(body):
            it['fail'] = '千川大屏是空壳页（只有 tab、没有 KPI/场次），没有当前场次号，本轮不采'
        status = (it['opened'].get('room_status') or ('', ''))[0]
        if status == '已结束' and not it['opened'].get('api_live_override') or not ok:
            browser_pool.drop_board(state, it['key'])
            if status == '已结束':
                lives.pop(it['key'], None)
        return ok

    pend = [it for it in items if it.get('target') is not None]
    if pend:
        t_wait = time.time()
        states = collect.wait_boards([(it['key'], it['target']) for it in pend], wait=30, emit=emit)
        events.timing('千川等出数', time.time() - t_wait, rooms=len(pend))
        for it in pend:
            bstate, why, body = states.get(it['key'], ('timeout', '没等到', ''))
            _settle(it, bstate, why, body)
    retry = [it for it in items
         if it.get('target') is not None
         if not it.get('ready')
         if '页面状态 timeout' in str(it.get('fail') or '')
         if not compass.stop_requested()]
    if retry:
        try:
            page = browser_pool.list_page(state, force=True, log=emit)
            emit('[千川] 超时重开前先重载方舟列表页…')
        except Exception as e:
            emit(f'[千川] 方舟列表页重载失败：{type(e).__name__}: {e}')
        page_dirty = False
        for it in retry:
            emit(f'[{it['name']}] 千川大屏超时，丢掉旧页、重开一张再等一次…')
            browser_pool.drop_board(state, it['key'])
            it['target'] = None
            it['fail'] = ''
            try:
                res, target, _ok = collect.open_board(page, it['qc_room'], prewarm=True)
            except Exception as e:
                target, res = None, {'room': it['key'], 'aavid': it['qc_room'].get('aavid'), 'at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'), 'error': f'{type(e).__name__}: {e}'}
            pre[it['key']] = dict(res)
            it['opened'] = dict(res)
            if target is not None:
                boards[it['key']] = target
                lives[it['key']] = str(it.get('live_room_id') or '')
            it['target'] = target
        again = [it for it in retry if it.get('target') is not None]
        if again:
            states = collect.wait_boards([(it['key'], it['target']) for it in again], wait=30, emit=emit)
            for it in again:
                bstate, why, body = states.get(it['key'], ('timeout', '没等到', ''))
                _settle(it, bstate, why, body)
    for it in items:
        if it.get('target') is not None:
            continue
        it['fail'] = it.get('fail') or it.get('error') or it['opened'].get('error') or '大屏没开出来'
    ready = [it for it in items if it.get('ready')]
    return ready

def _qc_wedged(res):
    '''开屏失败是不是「浏览器/千川整段不响应」，而不是这一间自己的问题。

    这种失败再对别的间重试也一样白等一分钟（实测：直达链接 15 秒 + 25 秒
    都不 commit，点方舟账户也不弹新标签）。唯一有效的恢复是整轮重开浏览器
    （capture_batch 里会重开后本轮重采），所以这里认出来就直接短路。
    '''

    err = str((res or {}).get('error') or '')
    return '大屏打不开' in err or 'Timeout' in err or 'timeout' in err

def _qc_any_cost(qc_results):
    '''这批千川结果里有没有任何一间读到消耗（非空即算，含 0.00）。'''

    for it in (qc_results or {}).values():
        vals = (it.get('result') or {}).get('values') or {}
        if vals.get('cost') not in (None, ''):
            return True
    return False

def _qc_result_needs_reset(it):
    '''这一间是不是「浏览器被关/千川打不开」，值得重开浏览器后再采一次。

    2026-12-03 19:53 三间并发采集中途 Chrome 被关：先采完的产品A有数，
    另外两间都是 TargetClosedError。原来的「整轮没读到任何消耗才重开」
    因为产品A有消耗而不触发，这两间整轮就空着了。
    2026-12-07 22:07 产品C产品A膜这间开屏超时（同浏览器其他间正常），
    也是整轮有消耗就不再重开，卡片上写着「会重开浏览器后重采」却没重采。
    '''

    err = str((it.get('result') or {}).get('error') or '')
    return 'TargetClosedError' in err or 'Target page, context or browser has been closed' in err or '浏览器整段不响应' in err or '千川大屏打不开' in err

def _qc_round_serial(state, items, engine, emit):
    '''串行兜底：拿不到 CDP 端口时仍在池线程里一间一间跑（不并发）。'''

    import collect
    ready = _qc_prepare(state, items, emit)
    shot_items = [it for it in ready if it['hourly'] if it['material']]
    for it in ready:
        got = collect._click_refresh(it['target'])
        if got:
            continue
        time.sleep(1.0)
        if collect._click_refresh(it['target']):
            emit(f'[{it['name']}] 刷新按钮第一次没点到，重试成功')
        else:
            emit(f'[{it['name']}] 刷新没生效（找不到「刷新数据」），本轮数可能不更新')
    if ready:
        time.sleep(5.0)
        stale = []
        for it in ready:
            target_min = tip_target_minute(it.get('at') or datetime.now())
            ok, why = _board_fresh(it['target'], target_min)
            it['fresh'] = ok
            if ok:
                continue
            stale.append((it, why))
        if stale:
            emit('千川大屏没刷新：' + '；'.join((f'{it['name']} {why}' for it, why in stale)) + '，补点一次刷新…')
            for it, _why in stale:
                collect._click_refresh(it['target'])
            time.sleep(5.0)
            still = []
            for it, _why in stale:
                target_min = tip_target_minute(it.get('at') or datetime.now())
                ok, why2 = _board_fresh(it['target'], target_min)
                it['fresh'] = ok
                if ok:
                    continue
                still.append((it, why2))
            if still:
                emit('补刷后还是旧图：' + '；'.join((f'{it['name']} {why}' for it, why in still)) + '，重载页面…')
                _reload_boards([it for it, _w in still], emit)
                for it, _w in still:
                    if not it.get('ready'):
                        continue
                    target_min = tip_target_minute(it.get('at') or datetime.now())
                    ok, why3 = _board_fresh(it['target'], target_min)
                    it['fresh'] = ok
                    if ok:
                        continue
                    emit(f'[{it['name']}] 重载后图表仍不新（{why3}），本轮流速可能采不到')
                emit(f'重载后大屏就绪 {sum((1 for it in ready if it.get('ready')))}/{len(ready)} 间')
                ready = [it for it in items if it.get('ready')]
                if it['hourly'] or it['material']:
                    pass
                shot_items = [it for it in ready]
    if ready:
        t0 = time.time()
        if shot_items:
            time.sleep(2.5)
            deadline = t0 + 15
            while time.time() < deadline:
                if all((_board_drawn(it['target']) for it in shot_items)):
                    break
                time.sleep(0.4)
            for it in shot_items:
                try:
                    it['target'].mouse.move(2, 2)
                except Exception:
                    continue
            time.sleep(0.4)
            for it in shot_items:
                try:
                    login, why = popup.login_guard(it['target'], emit)
                    if login:
                        it['login_reason'] = why
                        if str(why).startswith('临时验证浮层'):
                            raise collect.StopCycle(f'{it['name']} 出现临时验证浮层（等待后仍未消失，命中：{why}），本轮停止采集')
                        raise collect.StopCycle(f'{it['name']} 出现登录/扫码验证墙（登录态失效，命中：{why}），本轮停止采集')
                    got = popup.close_popups(it['target'], say=emit, skip_login_check=True)
                except collect.StopCycle:
                    raise
                except Exception as e:
                    emit(f'[{it['name']}] 关弹窗异常：{type(e).__name__}: {e}')
                if got.get('login'):
                    why2 = got.get('login_reason') or '未给原因'
                    it['login_reason'] = why2
                    raise collect.StopCycle(f'{it['name']} 出现登录/扫码验证墙（登录态失效，命中：{why2}），本轮停止采集')
                if got.get('closed'):
                    emit(f'[{it['name']}] 截图前关掉遮挡弹窗 {got['closed']} 个')
                if got.get('unknown'):
                    it['popup_unknown'] = got['unknown']
                    emit(f'[{it['name']}] 清单未收录的弹窗（未处理）：' + '、'.join(got['unknown']))
                if 'iframe' not in (got.get('notes') or []):
                    continue
                emit(f'[{it['name']}] 弹窗在 iframe 里，自动关不掉，后续悬停可能读不到流速')
                continue
            marks = []
            for it in shot_items:
                it['raw'] = it['target'].screenshot(full_page=True)
                marks.append(time.time())
            spread = max(marks) - min(marks) if marks else 0.0
            emit(f'千川大屏截图 {len(marks)} 张：等画布 {time.time() - t0:.1f}s，同刻误差 {spread:.1f}s')
        else:
            deadline = t0 + 8
            while time.time() < deadline:
                if all((_board_ready(it['target']) for it in ready)):
                    break
                time.sleep(0.4)
            bad = [it['name'] for it in ready
                 if not _board_ready(it['target'])]
            emit(f'千川只读 DOM（{len(ready) - len(bad)}/{len(ready)} 间就绪，不截图）：{time.time() - t0:.1f}s' + (f'；没等到画布：{'、'.join(bad)}（流速可能采不到）' if bad else ''))
    for it in items:
        if not it.get('ready'):
            it['result'] = dict(it['opened'], error=it['fail'], fatal=True)
            continue
        args = SimpleNamespace(no_writeback=True, writeback_dry=False)
        want_shot = bool(it['hourly'] or it['material'])
        try:
            result, _target = collect.capture_room(page, it['qc_room'], engine, False, args, outdir=it['shot_dir'], stamp=it['stamp'], save_shots=want_shot, hourly=it['hourly'], target=it['target'], opened=it['opened'], verified=True, preraw=it.pop('raw', None), at_time=it.get('at'), shot_needed=want_shot)
            it['result'] = result
        except collect.StopCycle as e:
            browser_pool.drop_board(state, it['key'])
            it['result'] = dict(it['opened'], error=str(e), fatal=True)
            continue
        except Exception as e:
            it['result'] = dict(it['opened'], error=f'{type(e).__name__}: {e}', fatal=True)
            continue
    mat_items = [it for it in items
         if it.get('ready')
         if it['material']
         if not (it.get('result') or {}).get('fatal')]
    mpages = []
    if mat_items:
        import material
        t_mat = time.time()
        try:
            for it in mat_items:
                if not it.get('result'):
                    it['result'] = {}
                try:
                    mp = it['target'].context.new_page()
                    mp.goto(it['target'].url, wait_until='domcontentloaded', timeout=45000)
                    mpages.append((it, mp))
                except Exception as e:
                    it['result']['material_error'] = f'{type(e).__name__}: {e}'
                    continue
            if mpages:
                time.sleep(1.2)
                done = material.capture_material_batch([(it['key'], mp, (it['result'] or {}).get('dir') or str(it['shot_dir'])) for it, mp in mpages], emit=emit)
                for it, _mp in mpages:
                    path, steps = done.get(it['key'], (None, []))
                    res = it['result']
                    res['material_steps'] = steps
                    if not path or not Path(path).is_file():
                        res['material'] = ''
                        fail = next((s for s in steps if '失败' in str(s)), '')
                        res['material_error'] = str(fail).replace('截图失败=', '') or '素材表现截图没有生成（原因未记录）'
                        continue
                    res['material'] = str(path)
                    try:
                        target_png = Path(it['shot_dir']) / f'{it['stamp']}_素材表现.png'
                        target_png.parent.mkdir(parents=True, exist_ok=True)
                        with open(path, 'rb') as src:
                            with open(target_png, 'wb') as dst:
                                dst.write(src.read())
                        res.setdefault('shots', {})['素材表现'] = str(target_png)
                    except Exception as e:
                        res['material_error'] = f'{type(e).__name__}: {e}'
                    continue
                emit(f'素材表现批量截图 {len(mpages)} 间：{time.time() - t_mat:.1f}s')
        except Exception as e:
            for it, _mp in mpages:
                (it.get('result') or {}).setdefault('material_error', f'{type(e).__name__}: {e}')
        for _it, mp in mpages:
            try:
                mp.close()
            except Exception:
                continue
    return [{'key': it['key'], 'result': it.get('result') or {}} for it in items]

def _qc_refresh_and_wait(it, page, emit, wait_for_ready=True):
    '''刷新大屏并等它真的画完（条件等待 + 超时上限，不再固定 sleep）。'''

    import collect
    got = collect._click_refresh(page)
    if not got:
        time.sleep(1.0)
        if collect._click_refresh(page):
            emit(f'[{it['name']}] 刷新按钮第一次没点到，重试成功')
        else:
            emit(f'[{it['name']}] 刷新没生效（找不到「刷新数据」），本轮数可能不更新')
    check = _board_ready if wait_for_ready else _board_drawn
    deadline = time.time() + 12
    while time.time() < deadline:
        if check(page):
            return True
        time.sleep(0.4)
    return False

def _qc_ensure_fresh(it, page, emit):
    '''验图表最新一格够不够新；落后就补刷一次，还落后就重载页面。

    返回 (是否够新, 说明)。说明为空表示没问题。
    '''

    import collect
    target_min = tip_target_minute(it.get('at') or datetime.now())
    ok, why = _board_fresh(page, target_min)
    if ok:
        return (True, '')
    emit(f'[{it['name']}] 千川大屏没刷新（{why}），补点一次刷新…')
    collect._click_refresh(page)
    deadline = time.time() + 6
    while time.time() < deadline and not _board_drawn(page):
        time.sleep(0.4)
    ok, why2 = _board_fresh(page, target_min)
    if ok:
        return (True, '')
    emit(f'[{it['name']}] 补刷后还是旧图（{why2}），重载页面…')
    try:
        page.reload(wait_until='domcontentloaded', timeout=45000)
    except Exception as e:
        return False, f'重载失败：{type(e).__name__}: {e}'
    state, why3, body = collect._wait_ready(page, 30)
    try:
        ok2 = collect._fill_board(it.setdefault('opened', {}), page, state, why3, body, say=emit)
    except collect.StopCycle:
        raise
    if not ok2:
        return False, f'重载后页面状态 {state}（{why3}）'
    ok, why4 = _board_fresh(page, target_min)
    if ok:
        return ok, ''
    return None, f'重载后图表仍不新（{why4}），流速可能采不到'

def _qc_room_job(wst, it, engine, emit, shot_at):
    '''worker 线程：这一间的刷新 → 新鲜度 → 弹窗/登录 → 截图 → 读数 → 素材。'''

    import collect
    import material
    qc_room = it['qc_room']
    url = str(qc_room.get('qianchuan_url') or '')
    live = str(it.get('live_room_id') or '')
    aavid = str(qc_room.get('aavid') or '')
    page = browser_pool.board_page(wst, url, live=live, aavid=aavid, log=emit)
    it['target'] = page
    want_shot = bool(it['hourly'] or it['material'])
    result = dict(it.get('opened') or {})
    it['job_start'] = time.time()
    state, why, body = collect._wait_ready(page, 30)
    if state == 'wall':
        if '未关联店铺' in str(why or ''):
            if collect.refresh_qianchuan_sso(page.context, aavid, say=emit):
                try:
                    page.goto(url, wait_until='commit', timeout=30000)
                except Exception:
                    pass
                state, why, body = collect._wait_ready(page, 30)
    try:
        ok = collect._fill_board(result, page, state, why, body, say=emit)
    except collect.StopCycle as e:
        mask = ''
        try:
            mask = popup.mask_reason(page)
        except Exception:
            mask = ''
        result.update(error=str(e), fatal=True, state='wall', login_wall=True, mask_detected=mask)
    if not ok:
        st = result.get('state') or state
        if st == 'wall':
            try:
                import events
                events.record('qc_wall', room=it.get('key'), url=str(getattr(page, 'url', '') or '')[:200], why=str(why or '')[:160], body=' | '.join((body or '').splitlines()[:12])[:500])
            except Exception:
                pass
        tail = f'（{why}）' if why else ''
        result.update(error=result.get('error') or f'页面状态 {st}{tail}', fatal=True)
        return result
    scene_bad = _scene_reason(result, live)
    if scene_bad:
        result.update(error=scene_bad, fatal=True)
        return result
    if it.get('auto_live'):
        lid = str(result.get('live_room_id') or '')
        status = (result.get('room_status') or ('', ''))[0]
        if not lid:
            if status != '直播中' and not result.get('api_live_override'):
                result.update(error='千川没落到当前在播间（页面既没有当前场次号，也不是「直播中」），这间不采（避免读到当日累计）', fatal=True)
                return result
    _qc_refresh_and_wait(it, page, emit, wait_for_ready=not want_shot)
    if _board_drawn(page):
        ok_fresh, note = _qc_ensure_fresh(it, page, emit)
        it['fresh'] = ok_fresh
        if note:
            emit(f'[{it['name']}] {note}')
    notes = []
    try:
        login, reason = popup.login_guard(page, emit)
        if login:
            pass
        try:
            mask = popup.mask_reason(page)
        except Exception:
            mask = ''
        else:
            if str(reason).startswith('临时验证浮层'):
                result.update(error=f'{it['name']} 出现临时验证浮层（等待后仍未消失，命中：{reason}）', fatal=True, verify_wall=reason, mask_detected=mask)
                return result
            result.update(error=f'{it['name']} 出现登录/扫码验证墙（登录态失效，命中：{reason}）', fatal=True, login_wall=True, login_reason=reason, mask_detected=mask)
            return result
    except Exception as e:
        emit(f'[{it['name']}] 关弹窗异常：{type(e).__name__}: {e}')
        got = {}
    if got.get('login'):
        why2 = got.get('login_reason') or '未给原因'
        try:
            mask = popup.mask_reason(page)
        except Exception:
            mask = ''
        result.update(error=f'{it['name']} 出现登录/扫码验证墙（登录态失效，命中：{why2}）', fatal=True, login_wall=True, login_reason=why2, mask_detected=mask)
        return result
    if got.get('closed'):
        emit(f'[{it['name']}] 截图前关掉遮挡弹窗 {got['closed']} 个')
    if got.get('unknown'):
        it['popup_unknown'] = got['unknown']
        result['popup_unknown'] = got['unknown']
        emit(f'[{it['name']}] 清单未收录的弹窗（未处理）：' + '、'.join(got['unknown']))
    if 'iframe' in (got.get('notes') or []):
        emit(f'[{it['name']}] 弹窗在 iframe 里，自动关不掉，后续悬停可能读不到流速')
    cur_live = _live_id_from_url(getattr(page, 'url', ''))
    if not cur_live:
        try:
            cur_live = collect._live_id_of_page(page)
        except Exception:
            cur_live = ''
    page_url = ''
    try:
        page_url = str(page.url or '')
    except Exception:
        pass
    why_bad = _room_mismatch(live, it.get('name'), cur_live, result.get('room_name'))
    if why_bad:
        if page_url:
            why_bad = f'{why_bad}（页面URL={page_url}）'
        result.update(shot_error=why_bad, error=why_bad, fatal=True, page_mismatch=why_bad, page_url=page_url)
        emit(f'[{it['name']}] 拒绝截图：{why_bad}')
        return result
    result['shot_verify'] = f'场次号 {cur_live}' if cur_live else '场次号未取到，按房间名核对'
    raw = None
    if want_shot:
        deadline = time.time() + 15
        while time.time() < deadline and not _board_drawn(page):
            time.sleep(0.4)
        try:
            page.mouse.move(2, 2)
        except Exception:
            pass
        if shot_at:
            left = float(shot_at) - time.time()
            if left > 0:
                time.sleep(min(left, 15.0))
        try:
            raw = page.screenshot(full_page=True)
            it['shot_time'] = time.time()
        except Exception as e:
            emit(f'[{it['name']}] 整屏截图失败：{type(e).__name__}: {e}')
    args = SimpleNamespace(no_writeback=True, writeback_dry=False)
    try:
        result, _target = collect.capture_room(None, qc_room, engine, False, args, outdir=it['shot_dir'], stamp=it['stamp'], save_shots=want_shot, hourly=it['hourly'], target=page, opened=result, verified=True, preraw=raw, at_time=it.get('at'), shot_needed=want_shot, say=emit, refreshed=True)
    except collect.StopCycle as e:
        result.update(error=str(e), fatal=True, login_wall=True)
        return result
    if it['material'] and not result.get('fatal') and url:
        mpage = None
        try:
            day = Path(result.get('dir') or it['shot_dir'])
            mpage = page.context.new_page()
            mpage.goto(url, wait_until='domcontentloaded', timeout=30000)
            material._wait_all([mpage], ('素材表现',), 6.0)
            path, steps = material.capture_material(mpage, day, say=emit)
            result['material_steps'] = steps
            if path and Path(path).is_file():
                target_png = Path(it['shot_dir']) / f'{it['stamp']}_素材表现.png'
                target_png.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, target_png)
                result.setdefault('shots', {})['素材表现'] = str(target_png)
                result['material'] = str(path)
            else:
                result['material'] = ''
                fail = next((s for s in steps if '失败' in str(s)), '')
                result['material_error'] = str(fail).replace('截图失败=', '') or '素材表现截图没有生成（原因未记录）'
        except Exception as e:
            result['material'] = ''
            result['material_error'] = f'{type(e).__name__}: {e}'
        if mpage is not None:
            try:
                mpage.close()
            except Exception:
                pass
    if it.get('popup_unknown'):
        result.setdefault('popup_unknown', it['popup_unknown'])
    result.setdefault('shots', {})
    it['job_end'] = time.time()
    return result

def _qc_room_job_retry(wst, it, engine, emit, shot_at):
    '''单间失败自动重试一次：同页刷新重读，失败只影响这一间。'''

    import collect
    import compass
    def _reopen_on_timeout(out):
        '''千川大屏「页面状态 timeout」要不要丢页重开。

        偶发，且总在 19:5x 那一拍（11-15 19:53、11-16 19:53、11-19 19:52
        都是一模一样：30 秒没出数、只有罗盘那 3 项），同页再等也没用。
        串行路径早就有「丢旧页重开一张」的补救，并发路径一直缺这一步，
        于是这一拍整块千川空着。登录墙/已结束/场次不符重开也救不回来，不重开。
        '''

        err = str((out or {}).get('error') or '')
        if '页面状态' not in err:
            return False
        if any((w in err for w in ('登录', '扫码', '验证', '已结束', '场次'))):
            return False
        return not compass.stop_requested()

    try:
        out = _qc_room_job(wst, it, engine, emit, shot_at)
    except collect.StopCycle as e:
        return dict(it.get('opened') or {}, error=str(e), fatal=True, login_wall=True)
    except Exception as e:
        emit(f'[{it['name']}] 采集失败（{type(e).__name__}: {e}），同页刷新后重试一次…')
        it['retry_error'] = f'{type(e).__name__}: {e}'
        page = wst.get('page')
        try:
            if page is not None and not page.is_closed():
                page.reload(wait_until='domcontentloaded', timeout=45000)
                state, why, body = collect._wait_ready(page, 30)
                collect._fill_board(it.setdefault('opened', {}), page, state, why, body, say=emit)
        except Exception:
            pass
        try:
            out = _qc_room_job(wst, it, engine, emit, shot_at)
            out['retry_once'] = True
        except collect.StopCycle as e2:
            e = None
            del e
            return dict(it.get('opened') or {}, error=str(e2), fatal=True, login_wall=True, retry_once=True)
        except Exception as e2:
            e = None
            del e
            return dict(it.get('opened') or {}, error=f'{type(e2).__name__}: {e2}', fatal=True, retry_once=True)
    if _reopen_on_timeout(out):
        emit(f'[{it['name']}] 千川大屏 30 秒没出数，丢掉这张页重开再等一次…')
        page = wst.get('page')
        try:
            if page is not None and not page.is_closed():
                page.close()
        except Exception:
            pass
        wst['page'] = None
        try:
            again = _qc_room_job(wst, it, engine, emit, shot_at)
            again['retry_reopen'] = True
        except collect.StopCycle as e3:
            return dict(it.get('opened') or {}, error=str(e3), fatal=True, login_wall=True, retry_reopen=True)
        except Exception as e3:
            out.update(error=f'重开后仍失败：{type(e3).__name__}: {e3}', fatal=True, retry_reopen=True)
            return out
        return again
    return out

def _qc_round(state, items, engine, emit, concurrency=5):
    '''并发采集：池线程开页 → 每间一个 worker 线程同时刷新/截图/读数。

    并发度 concurrency 默认按直播间数自适应、上限 5；浏览器只有一个
    （同一个 CDP 端口），OCR 引擎内部有锁，天然限流，不会一起把内存打满。
    '''

    import collect
    import compass
    ready = _qc_prepare(state, items, emit)
    for it in items:
        if it.get('ready'):
            continue
        it['result'] = dict(it.get('opened') or {}, error=it.get('fail'), fatal=True)
    if not ready:
        return [{'key': it['key'], 'result': it.get('result') or {}} for it in items]
    endpoint = state.get('endpoint')
    if endpoint is None:
        emit('拿不到 CDP 端口，本轮退回串行采集')
        return _qc_round_serial(state, items, engine, emit)
    profile = str(state.get('profile') or '')
    conc = int(concurrency or 0)
    if conc <= 0:
        conc = min(len(ready), 5)
    conc = max(1, min(5, conc))
    emit(f'并发采集：{len(ready)} 间，并发度 {conc}（一个浏览器 / 每间独立标签页）')
    shot_at = None
    if any((it['hourly'] or it['material'] for it in ready)):
        shot_at = time.time() + 6.5
    pending = list(ready)
    while pending:
        if compass.stop_requested():
            emit('值守已停止：剩余直播间不再采（这一轮不落库、不推飞书）')
            for it in pending:
                it['result'] = {'error': '值守已停止', 'fatal': True}
            break
        chunk, pending = pending[:conc], pending[conc:]
        jobs = []
        for it in chunk:
            worker = browser_pool.get_room_worker(profile, it['key'], endpoint, log=emit)
            jobs.append((it, worker.submit_async((lambda st, it=it: _qc_room_job_retry(st, it, engine, emit, shot_at)))))
        for it, fut in jobs:
            while not fut.done():
                if compass.stop_requested():
                    it['result'] = {'error': '值守已停止', 'fatal': True}
                    continue
                time.sleep(0.5)
            try:
                it['result'] = fut.result() or {}
            except Exception as e:
                it['result'] = dict(it.get('opened') or {}, error=f'{type(e).__name__}: {e}', fatal=True)
                continue
    marks = [it.get('shot_time') for it in ready if it.get('shot_time')]
    if marks:
        emit(f'并发截图 {len(marks)} 张：同刻误差 {max(marks) - min(marks):.1f}s')
    for it in ready:
        start = it.get('job_start') or 0
        end = it.get('job_end') or time.time()
        dur = max(end - start, 0) if start else 0
        emit(f'[{it['name']}] 并发单间耗时 {dur:.1f}s，读数 {len((it.get('result') or {}).get('values') or {})} 项' + ('（partial）' if (it.get('result') or {}).get('partial') else ''))
        events.timing('千川单间', dur, room=it['name'])
    walls = [it for it in items if (it.get('result') or {}).get('login_wall')]
    if items and walls and len(walls) == len(items):
        first = walls[0]['result'].get('error') or '登录态失效'
        raise collect.StopCycle(f'全部直播间都命中登录墙：{first}')
    return [{'key': it['key'], 'result': it.get('result') or {}} for it in items]

def _live_id_from_body(page):
    '''URL 里没有场次号时，从大屏正文里再捞一次（有些跳转不带 query）。'''

    try:
        body = page.inner_text('body') or ''
    except Exception:
        return ''
    m = re.search('live_room_id[\\"\'：:\\s=]+(\\d{10,})', body)
    if m:
        return m.group(1)
    return ''

def _check_own_live(cfg, room, sess, page, live, emit, errors):
    '''这页的场次号必须属于本间，不属于就重开一次，再不对就停。

    护肤店那几张卡名字很像，历史上一旦取错卡就会串间：11-11 产品B读成
    产品A，11-15 产品A又读成产品B，而且错页会被缓存、整轮复用；千川再拿
    别间的场次 + 本间 aavid 拼 URL，还会表现成「页面状态 timeout / 0 图 0 项」。
    所以所有间都做，不再只管产品B。

    校验依据是千川「今日直播场次」接口（live_gate.check_room，90s 内命中
    缓存），它给的 room_id 就是本间大屏 URL 上的 live_room_id。
    返回 (live, page 或 None, sess)；page=None 表示这页不能用，本轮不读数。
    '''

    import compass
    import live_gate
    name = room.get('name') or room.get('key')
    ev = live_gate.check_room(cfg, room, log=emit)
    own = str(ev.get('room_id') or '')
    if not own:
        emit(f'[{name}] 在播判定拿不到本间场次（{ev.get('state') or 'unknown'}：{ev.get('reason') or '-'}），这轮无法校验场次归属')
        return live, page, sess
    if not live:
        emit(f'[{name}] 大屏 URL 没带场次号，无法与本间 {own} 校验归属（按名称/缓存继续读）')
        return live, page, sess
    if str(live) == own:
        return live, page, sess
    emit(f'[{name}] 罗盘大屏的场次不属于本间：页面 {live} / 本间 {own}（开播 {ev.get('live_start_time') or '-'}），丢掉这页按本间的卡重开…')
    sess.room_pages.pop(room.get('key'), None)
    sess.page_shops.pop(room.get('key'), None)
    try:
        page.close()
    except Exception:
        pass
    try:
        sess, page = _compass_page(cfg, room, emit, reuse=False)
    except Exception as e:
        if compass._is_stop_cycle(e):
            raise
        msg = f'罗盘场次不属于本间（页面 {live} / 本间 {own}），重开本间大屏失败：{e}'
        errors.append(msg)
        emit(f'[{name}] {msg}')
        return '', None, sess
    live2 = _live_id_from_url(getattr(page, 'url', '')) or _live_id_from_body(page)
    if not live2 or str(live2) != own:
        msg = f'罗盘场次不属于本间：页面 {live2 or '-'} / 本间 {own}（重开大屏后仍不一致，这页可能是别间的，本轮不读数）'
        errors.append(msg)
        emit(f'[{name}] {msg}')
        sess.room_pages.pop(room.get('key'), None)
        sess.page_shops.pop(room.get('key'), None)
        try:
            page.close()
        except Exception:
            pass
        return '', None, sess
    emit(f'[{name}] 重开后场次 {live2} 与本间一致，继续读数')
    return live2, page, sess

def _refresh_compass(sess, page, cfg, room, emit):
    '''读之前把罗盘大屏连刷两次，返回刷没刷成。

    切店会把别的店开着的大屏打成「无权访问」，这时候刷新也白刷 ——
    所以先切回这张页自己所属的店再刷。刷不动（页面被关 / 网络断）返回
    False，由调用方丢掉缓存页重开一张：新开的页本身就是最新数据。

    切店失败返回 "shop"：重开大屏时还要再切一次店，18:22 那轮产品C就是
    这样白等 113.9 秒、整轮拖到 18:26 的。调用方收到 "shop" 直接跳过
    本间罗盘，交给 90 秒后的自动补采，不再把整轮拖慢。
    '''

    import compass
    name = room.get('name') or room.get('key')
    shop = getattr(sess, 'page_shops', {}).get(room.get('key'), '') or compass.shop_of_store(cfg, room.get('store'))
    if shop:
        cur = compass.current_shop(sess)
        if cur and compass._norm(cur) != compass._norm(shop):
            emit(f'[{name}] 罗盘切回店铺 {shop}（当前 {cur}）…')
            try:
                compass.switch_shop(sess, shop, say=emit, expect_names=compass._room_names(room))
                sess.shop = shop
            except Exception as e:
                if compass._is_stop_cycle(e):
                    raise
                emit(f'[{name}] 切回店铺失败：{type(e).__name__}: {e}')
                return 'shop'
    if not compass.refresh_screen(page):
        emit(f'[{name}] 罗盘连刷两次失败，重开大屏…')
        return False
    return True

def _compass_part(cfg, room, engine, shot_dir, stamp, hourly, emit, values, shots, errors, page=None, init_error='', want_shot=True):
    '''罗盘：读 GMV / 退款（+ 整点轮截图 OCR），顺手拿当前场次 ID。

    page 是批量开好的大屏页（同店只切一次店）；没给就自己开这一间。
    want_shot=False（15 分钟轮）时不整屏截图、不存图，只读 DOM。
    '''

    import compass
    live = ''
    page_values = {}
    ocr = {}
    _sess = None
    try:
        if init_error:
            errors.append(f'罗盘：{init_error}')
            return live, page_values, ocr
        if page is not None and not compass._page_alive(page):
            page = None
        if page is None:
            allowed, why = compass.allowed_now()
            if not allowed:
                errors.append(f'罗盘：{why}（这轮不访问）')
                return live, page_values, ocr
            _sess, page = _compass_page(cfg, room, emit, reuse=True)
        else:
            _sess = _warm_session(cfg, room, emit)
        _refreshed = _refresh_compass(_sess, page, cfg, room, emit)
        if _refreshed == 'shop':
            errors.append('罗盘：切回店铺失败，本轮跳过罗盘读数（重开大屏还要再切一次店，先不空等；90 秒后自动补采）')
            return live, page_values, ocr
        if not _refreshed:
            _sess.room_pages.pop(room.get('key'), None)
            _sess.page_shops.pop(room.get('key'), None)
            _sess, page = _compass_page(cfg, room, emit, reuse=False)
        live = _live_id_from_url(getattr(page, 'url', ''))
        if not live:
            live = _live_id_from_body(page)
        live, page, _sess = _check_own_live(cfg, room, _sess, page, live, emit, errors)
        if page is None:
            return live, page_values, ocr
        data = compass._read_page(_sess, page, shop=getattr(_sess, 'page_shops', {}).get(room.get('key'), ''), room=room)
        raw = None
        if want_shot:
            raw = page.screenshot(full_page=True)
            shot_dir.mkdir(parents=True, exist_ok=True)
            out = shot_dir / f'{stamp}_罗盘.png'
            out.write_bytes(raw)
            shots['罗盘'] = str(out)
        if data.get('pay_amount') is not None:
            values['pay_amount'] = _money(data['pay_amount'])
        if data.get('refund_rate') is not None:
            values['refund_rate'] = _plain_pct(data['refund_rate'])
        values['refund_amount'] = _money(data.get('refund_amount'))
        page_values = {'pay_amount': values.get('pay_amount', ''), 'refund_amount': values.get('refund_amount', ''), 'refund_rate': values.get('refund_rate', '')}
        if hourly:
            if raw is not None:
                try:
                    try:
                        import shot_values
                        img = Image.open(BytesIO(raw)).convert('RGB')
                        h = img.height
                        got, missing = shot_values.read_compass(img.crop((0, 0, img.width, int(h * 0.32))), engine, max_cy=int(h * 0.26))
                        ocr = dict(got)
                        for key in ('pay_amount', 'refund_amount', 'refund_rate'):
                            val = got.get(key)
                            if val:
                                page_value = page_values.get(key)
                                if page_value:
                                    if not _plausible(val, page_value, rate=key == 'refund_rate'):
                                        errors.append(f'罗盘OCR：{_LABELS[key]} 截图 {val} 与页面 {page_value} 差太多，用页面值')
                                        continue
                                values[key] = val
                    except Exception as e:
                        errors.append(f'罗盘OCR：{type(e).__name__}: {e}')
                except Exception as e:
                    if compass._is_stop_cycle(e):
                        raise
                    if '登录墙' in str(e):
                        errors.append(f'罗盘：登录墙，{e}')
                    else:
                        if '无权访问' in str(e) and _sess is not None:
                            _sess.room_pages.pop(room.get('key'), None)
                            _sess.page_shops.pop(room.get('key'), None)
                        errors.append(f'罗盘取数失败：{type(e).__name__}: {e}')
                        if _sess is not None:
                            amount = compass.overview_pay_amount(_sess, room, shop=getattr(_sess, 'page_shops', {}).get(room.get('key'), ''), emit=emit)
                            if amount is not None:
                                values['pay_amount'] = _money(amount)
                                page_values['pay_amount'] = values['pay_amount']
                try:
                    try:
                        missing = [m for m in missing if not page_values.get(m)]
                        if missing:
                            errors.append('罗盘OCR：没认到 ' + '、'.join((_LABELS.get(m, m) for m in missing)))
                    except Exception as e:
                        errors.append(f'罗盘OCR：{type(e).__name__}: {e}')
                except Exception as e:
                    if compass._is_stop_cycle(e):
                        raise
                    if '登录墙' in str(e):
                        errors.append(f'罗盘：登录墙，{e}')
                    else:
                        if '无权访问' in str(e) and _sess is not None:
                            _sess.room_pages.pop(room.get('key'), None)
                            _sess.page_shops.pop(room.get('key'), None)
                        errors.append(f'罗盘取数失败：{type(e).__name__}: {e}')
                        if _sess is not None:
                            amount = compass.overview_pay_amount(_sess, room, shop=getattr(_sess, 'page_shops', {}).get(room.get('key'), ''), emit=emit)
                            if amount is not None:
                                values['pay_amount'] = _money(amount)
                                page_values['pay_amount'] = values['pay_amount']
    except Exception as e:
        if compass._is_stop_cycle(e):
            raise
        if '登录墙' in str(e):
            errors.append(f'罗盘：登录墙，{e}')
        else:
            if '无权访问' in str(e) and _sess is not None:
                _sess.room_pages.pop(room.get('key'), None)
                _sess.page_shops.pop(room.get('key'), None)
            errors.append(f'罗盘取数失败：{type(e).__name__}: {e}')
            if _sess is not None:
                amount = compass.overview_pay_amount(_sess, room, shop=getattr(_sess, 'page_shops', {}).get(room.get('key'), ''), emit=emit)
                if amount is not None:
                    values['pay_amount'] = _money(amount)
                    page_values['pay_amount'] = values['pay_amount']
    emit(f'[{room.get('name') or room.get('key')}] 罗盘取到 GMV {values.get('pay_amount') or '-'} / 退款占比 {values.get('refund_rate') or '-'}' + ('（截图OCR）' if hourly and ocr else '') + ('（概览卡片兜底）' if data.get('pay_src') else '') + (f'（当前场次 {live}）' if live else ''))
    if data.get('empty_note'):
        emit(f'[{room.get('name') or room.get('key')}] 罗盘：{data['empty_note']} 页面显示「-」（本场暂无退款），按 0 记')
    return live, page_values, ocr

def _assemble(room, key, hourly, stamp, comp_values, comp_shots, comp_errors, compass_page, compass_ocr, live, qc, engine, started):
    '''把罗盘 + 千川两块拼成调用方要的结果字典（老采集那套字段）。'''

    values = dict(comp_values or {})
    shots = dict(comp_shots or {})
    errors = list(comp_errors or [])
    tip = {}
    result = qc.get('result') or {}
    fatal = bool(result.get('fatal'))
    mismatch = str(result.get('page_mismatch') or '').strip()
    if mismatch:
        for path in list(shots.values()):
            try:
                Path(path).unlink(missing_ok=True)
            except Exception:
                continue
        values = {}
        shots = {}
        errors = []
        tip = {}
        fatal = True
    report_line = result.get('report_line') or ''
    qianchuan_ocr = {}
    qc_values = {} if mismatch else {k: v for k, v in (result.get('values') or {}).items()
         if k not in ('pay_amount', 'refund_rate', 'refund_amount')}
    values.update(qc_values)
    if not mismatch:
        shots.update(result.get('shots') or {})
        tip = result.get('tip') or {}
    shot_error = str(result.get('shot_error') or '').strip()
    if shot_error:
        errors.append('截图：' + shot_error)
    shot_path = (shots or {}).get('千川')
    values_page = dict(values)
    if shot_path and hourly:
        try:
            import shot_values
            img = Image.open(shot_path).convert('RGB')
            h = img.height
            ocr, missing = shot_values.read_qianchuan(img.crop((0, 0, img.width, int(h * 0.32))), engine, max_cy=int(h * 0.26))
            qianchuan_ocr = dict(ocr)
            for key2 in ('cost', 'coupon', 'subsidy'):
                val = ocr.get(key2)
                if val:
                    page_value = values_page.get(key2)
                    if page_value and not _plausible(val, page_value):
                        errors.append(f'千川OCR：{_LABELS[key2]} 截图 {val} 与页面 {page_value} 差太多，用页面值')
                        continue
                    values[key2] = val
        except Exception as e:
            errors.append(f'千川OCR：{type(e).__name__}: {e}')
        try:
            missing = [m for m in missing if not values_page.get(m)]
            if missing:
                errors.append('千川OCR：没认到 ' + '、'.join((_LABELS.get(m, m) for m in missing)))
        except Exception as e:
            errors.append(f'千川OCR：{type(e).__name__}: {e}')
        result['values_page'] = values_page
    if result.get('error'):
        errors.append(f'千川：{result['error']}')
    elif result.get('state') and result.get('state') != 'ok':
        errors.append(f'千川：页面状态 {result.get('state')}（{result.get('why') or '原因未给'}）')
    if result.get('material_error'):
        errors.append(f'素材表现：{result['material_error']}')
    qc_opened = bool(result) and not fatal
    if not _flow_ok(tip):
        if qc_opened:
            default = '5分钟消耗未取到（提示框里没有该项）' if (tip or {}).get('cost_5min') in (None, '') else '5分钟消耗为 0，提示框还没回填'
            errors.append('流速：' + (result.get('tip_error') or default))
    if qc_opened and result.get('cost_legend') == 'failed':
        if not (tip or {}).get('has_cost'):
            errors.append('流速：' + (result.get('cost_legend_error') or '指标切换失败/未生效（分时图未固定到「综合成本」）'))
    if tip:
        for field in ('cost_5min', 'roi_5min', 'tip_range'):
            val = tip.get(field)
            if val not in (None, ''):
                values.setdefault(field, val)
    missing = _missing_keys(values)
    present = len(_REQUIRED_KEYS) - len(missing)
    unknown = result.get('popup_unknown') or []
    state = 'ok'
    if mismatch:
        state = 'fail'
    elif values:
        if errors or missing:
            state = 'partial'
        elif errors:
            state = 'fail'
    if values and missing:
        compass_missing = [k for k in ('pay_amount', 'refund_amount', 'refund_rate')
             if k in missing]
        if compass_missing:
            errors.append('罗盘取数失败：没读到 ' + '、'.join((_LABELS.get(k, k) for k in compass_missing)) + '（页面标签缺失/数值未解析，或该指标被轮换）')
        errors.append(f'读数缺项 {present}/{len(_REQUIRED_KEYS)}：' + '、'.join((_LABELS.get(k, k) for k in missing)))
    out = {'ok': bool(values), 'partial': state == 'partial', 'room': key, 'room_name': room.get('name') or '', 'live_room_id': live, 'values': values, 'missing': [_LABELS.get(k, k) for k in missing], 'shots': shots, 'tip': tip, 'shot_error': shot_error, 'page_mismatch': mismatch, 'page_url': result.get('page_url') or '', 'flow_ok': _flow_ok(tip), 'hourly': bool(hourly), 'fatal': fatal, 'report_line': report_line, 'session_start': result.get('session_start') or '', 'room_status': tuple(result.get('room_status') or ('', '')), 'tip_source': result.get('tip_source') or '', 'compass_ocr': compass_ocr, 'compass_page': compass_page, 'qianchuan_ocr': qianchuan_ocr, 'timing': result.get('timing') or {}, 'cost_legend': result.get('cost_legend') or '', 'cost_legend_state': result.get('cost_legend_state') or '', 'cost_legend_error': result.get('cost_legend_error') or '', 'legend_clicks': int(result.get('legend_clicks') or 0), 'legend_state_before': result.get('legend_state_before') or '', 'legend_state_after': result.get('legend_state_after') or '', 'legend_check': result.get('legend_check') or '', 'shot_metric': '', 'shot_verify': result.get('shot_verify') or '', 'popup_unknown': unknown, 'login_reason': result.get('login_reason') or '', 'need_login': bool(result.get('login_wall')) or any((w in str(result.get('error') or '') for w in ('扫码登录', '请重新登录', '登录状态已过期'))), 'mask_detected': result.get('mask_detected') or '', 'errors': errors, 'error': errors[0] if errors else '', 'seconds': round(time.time() - started, 1), 'at': datetime.now().strftime('%Y-%m-%d %H:%M:%S')}
    events.record('room', room=key, room_name=out['room_name'], ok=bool(values), partial=state == 'partial', state=state, seconds=out['seconds'], values=present, shots=len(shots), missing='、'.join(out['missing']), popup_unknown='、'.join((str(x) for x in unknown)), login_reason=out['login_reason'], need_login=out['need_login'], mask=out['mask_detected'], legend_clicks=out['legend_clicks'], legend_before=out['legend_state_before'], legend_after=out['legend_state_after'], legend_check=out['legend_check'], error='；'.join((str(e) for e in errors))[:300])
    return out

def _compass_batch(cfg, plan, rooms, engine, shot_dir_for, stamp, emit, material):
    '''罗盘整块：开大屏 + 逐间刷新读数（+整点截图）。

    只能在罗盘工作线程里跑（由 capture_batch 提交进来）：里面所有 page
    都是那个线程创建的，换线程碰就会把浏览器弄坏。
    '''

    import compass
    if compass.stop_requested():
        emit('值守已停止：本轮不再打开罗盘大屏')
        return {key: ({}, {}, ['值守已停止'], {}, {}, '', '') for key, _h in plan}
    def _shop_of(room):
        if room:
            return compass.shop_of_store(cfg, room.get('store'))
        return ''

    head = [(k, h, r) for (k, h), r in zip(plan, rooms) if h]
    rest = [(k, h, r) for (k, h), r in zip(plan, rooms) if not h if r is not None]
    tail = [(k, h, r) for (k, h), r in zip(plan, rooms) if r is None]
    shops = []
    for _k, _h, room in rest:
        shop = _shop_of(room)
        if shop not in shops:
            shops.append(shop)
    if head:
        first = _shop_of(head[0][2])
        if first in shops:
            shops.remove(first)
            shops.insert(0, first)
    try:
        sess0 = _WARM.get('sess')
        if sess0 is not None:
            if _WARM.get('tid') == threading.get_ident():
                cur = compass._norm(compass.current_shop(sess0))
                if cur:
                    for idx, shop in enumerate(shops):
                        if not idx:
                            continue
                        if compass._norm(shop) != cur:
                            continue
                        shops.insert(0, shops.pop(idx))
                        break
    except Exception:
        pass
    body = []
    for shop in shops:
        body.extend((x for x in rest if _shop_of(x[2]) == shop))
    order = head + body + tail
    pages, perr = {}, {}
    out = {}
    groups = []
    for item in order:
        shop = _shop_of(item[2])
        if groups and groups[-1][0] == shop:
            groups[-1][1].append(item)
        else:
            groups.append((shop, [item]))
    for _shop, group in groups:
        g_rooms = [r for _k, _h, r in group if r is not None]
        if g_rooms:
            t_open = time.time()
            _sess, g_pages, g_errs = _compass_open(cfg, g_rooms, emit)
            pages.update(g_pages)
            perr.update(g_errs)
            events.timing('罗盘开页', time.time() - t_open, store=_shop or '', rooms=len(g_rooms))
        for key, hourly, room in group:
            if compass.stop_requested():
                emit('值守已停止：中止罗盘逐间采集')
                out[key] = {}, {}, ['值守已停止'], {}, {}, '', ''
                continue
            if room is None:
                emit(f'没有这间：{key}')
                out[key] = {}, {}, [f'没有这间：{key}'], {}, {}, '', {}
                continue
            values, shots, errors = {}, {}, []
            mat = bool(hourly if material is None else material)
            t_room = time.time()
            try:
                live, page_values, ocr = _compass_part(cfg, room, engine, shot_dir_for(room.get('name') or key), stamp, hourly, emit, values, shots, errors, page=pages.get(key), init_error=perr.get(key, ''), want_shot=bool(hourly or mat))
                qc_url = _qc_url_with(room, live)
            except Exception as e:
                if compass._is_stop_cycle(e):
                    raise
                emit(f'[{room.get('name') or key}] 罗盘单间失败：{type(e).__name__}: {e}')
                errors.append(f'罗盘取数失败：{type(e).__name__}: {e}')
                live, page_values, ocr = '', {}, {}
                qc_url = ''
                try:
                    qc_url = _qc_url_with(room, '')
                except Exception:
                    qc_url = ''
            out[key] = values, shots, errors, page_values, ocr, live, qc_url
            events.timing('罗盘单间', time.time() - t_room, room=room.get('name') or key, hourly=bool(hourly))
            continue
        continue
    return out

def capture_batch(cfg, plan, engine, shot_dir_for, stamp, log=None, material=None, pool=None, at_time=None, should_stop=None):
    '''采多间。plan=[(直播间 key, 是否整点轮)]，pool 是常驻浏览器池。

    material=None 时整点轮才截素材表现；采集页手动勾了就统一按勾的来。
    at_time 是「这一轮的画面时刻」（准点截图传整点时间），用来冻结
    5 分钟提示框应该停在哪一格。
    should_stop 是值守的停止钩子：罗盘切店/逐间采集的长循环每轮问一次，
    收到停止就尽快抛出来，不再发起新的页面操作。
    '''

    emit = log or print
    import collect
    import compass as compass_mod
    prev_hook = compass_mod.STOP_CHECK
    if should_stop is not None:
        compass_mod.STOP_CHECK = should_stop
    started = time.time()
    events.begin_round()
    rooms = []
    todo_rooms = []
    for key, _hourly in plan:
        room = _find_room(cfg, key)
        rooms.append(room)
        if room is not None:
            todo_rooms.append(room)
    if todo_rooms:
        emit(f'罗盘：一次打开 {len(todo_rooms)} 间的大屏（同店只切一次店）…')
    if pool is not None:
        if todo_rooms:
            pre_rooms = [dict(r, qianchuan_url=_qc_url_with(r, '')) for r in todo_rooms]
            try:
                pool.submit_async((lambda st, rs=pre_rooms: _qc_prefetch(st, rs, emit)))
            except Exception as e:
                emit(f'[预热] 千川预开没排上队：{type(e).__name__}: {e}')
    conc = cfg.get('capture_concurrency')
    try:
        conc = int(conc)
    except (TypeError, ValueError):
        conc = 0
    if conc <= 0:
        conc = 3
    conc = max(1, min(5, conc))
    qc_future = None
    qc_stats = {}
    parallel_items = []
    if pool is not None:
        if todo_rooms:
            early = []
            for (key, hourly), room in zip(plan, rooms):
                if room is None:
                    continue
                early.append({'key': key, 'name': room.get('name') or key, 'qc_room': dict(room, qianchuan_url=_qc_url_with(room, '')), 'live_room_id': '', 'hourly': bool(hourly), 'material': bool(hourly if material is None else material), 'shot_dir': shot_dir_for(room.get('name') or key), 'stamp': stamp, 'at': at_time, 'error': None})
            _guard_live(cfg, early, emit)
            missing = [it['name'] for it in early if not it['live_room_id']]
            if early and not missing:
                emit('接口已给出全部场次号：千川与罗盘同时开跑（不用等罗盘）…')
                def _run_qc(st, _items=early, _conc=conc, _stats=qc_stats):
                    _t = time.time()
                    try:
                        return _qc_round(st, _items, engine, emit, _conc)
                    finally:
                        _stats['secs'] = time.time() - _t

                try:
                    qc_future = pool.submit_async(_run_qc)
                    parallel_items = early
                except Exception as e:
                    emit(f'千川并行启动失败，退回串行：{type(e).__name__}: {e}')
            elif missing:
                emit('接口没给全场次号（' + '、'.join(missing) + '），千川等罗盘出来再采')
    try:
        compass = _compass_call((lambda: _compass_batch(cfg, plan, rooms, engine, shot_dir_for, stamp, emit, material)))
    except Exception as e:
        if compass_mod._is_stop_cycle(e):
            raise
        emit(f'罗盘整块失败：{type(e).__name__}: {e}')
        compass = {}
        for (key, _hourly), room in zip(plan, rooms):
            compass[key] = {}, {}, [f'罗盘：{type(e).__name__}: {e}'], {}, {}, '', _qc_url_with(room or {'key': key}, '')
    emit(f'罗盘完成：{time.time() - started:.1f}s')
    events.timing('罗盘整块', time.time() - started)
    parallel_qc = {}
    parallel_live = {}
    if qc_future is not None:
        try:
            qc_future.result(timeout=900)
        except collect.StopCycle:
            raise
        except Exception as e:
            emit(f'千川取数失败：{type(e).__name__}: {e}')
        parallel_qc = {it['key']: it for it in parallel_items}
        parallel_live = {it['key']: it.get('live_room_id') or '' for it in parallel_items}
        events.timing('千川整块', qc_stats.get('secs') or 0)
        emit(f'千川取数完成（与罗盘并行）：{time.time() - started:.1f}s')
    t_qc = time.time()
    items = []
    for (key, hourly), room in zip(plan, rooms):
        if room is None:
            emit(f'采集间数校验：{key} 不在直播间配置里，本轮无法取数')
            continue
        values, shots, errors, page_values, ocr, live, qc_url = compass.get(key) or ({}, {}, [f'罗盘：{key} 没有产出结果'], {}, {}, '', '')
        if key in parallel_qc:
            live = parallel_live.get(key) or live
            qc_url = (parallel_qc[key].get('qc_room') or {}).get('qianchuan_url') or qc_url
        qc_room = dict(room, qianchuan_url=qc_url, live_room_id=live)
        items.append({'key': key, 'name': room.get('name') or key, 'qc_room': qc_room, 'live_room_id': live, 'hourly': bool(hourly), 'material': bool(hourly if material is None else material), 'shot_dir': shot_dir_for(room.get('name') or key), 'stamp': stamp, 'at': at_time, 'error': None})
    if qc_future is None:
        _guard_live(cfg, items, emit)
    qc_results = parallel_qc
    if qc_future is None:
        if items:
            if pool is not None:
                try:
                    got = pool.submit((lambda st: _qc_round(st, items, engine, emit, conc)))
                except collect.StopCycle:
                    raise
                except Exception as e:
                    emit(f'千川取数失败：{type(e).__name__}: {e}')
                try:
                    qc_results = {it['key']: it for it in got}
                except collect.StopCycle:
                    raise
                except Exception as e:
                    emit(f'千川取数失败：{type(e).__name__}: {e}')
            else:
                from browser import close, launch
                from run_once import FANGZHOU_URL
                from switch_test import _set_page_size
                acc = ec_config.account(cfg, 'fangzhou_1')
                pw = ctx = None
                try:
                    emit('打开方舟（无头）…')
                    pw, ctx = launch(acc['profile'], headless=True, log=emit)
                    page = ctx.pages[0] if ctx.pages else ctx.new_page()
                    page.goto(FANGZHOU_URL, wait_until='domcontentloaded', timeout=60000)
                    _set_page_size(page)
                    for _ in range(40):
                        if page.locator('tr[data-rowindex]').count():
                            break
                        time.sleep(1)
                    if not page.locator('tr[data-rowindex]').count():
                        for it in items:
                            it['result'] = {'error': '方舟账户列表没出来（登录态可能失效）', 'fatal': True}
                        got = [{'key': it['key'], 'result': it['result']} for it in items]
                        qc_results = {it['key']: it for it in got}
                    else:
                        from browser import devtools_endpoint
                        endpoint = devtools_endpoint(acc['profile'])
                        state = {'ctx': ctx, 'list': page, 'boards': {}, 'preloaded': {}, 'live': {}, 'profile': acc['profile'], 'endpoint': (lambda e=endpoint: e)}
                        got = _qc_round(state, items, engine, emit, conc)
                        qc_results = {it['key']: it for it in got}
                finally:
                    try:
                        if pw is not None:
                            close(pw, ctx)
                    except Exception:
                        pass
                try:
                    if pw is not None:
                        close(pw, ctx)
                except Exception:
                    pass
    retry_items = parallel_items if qc_future is not None else items
    wall_hit = any(((it.get('result') or {}).get('login_wall') for it in (qc_results or {}).values()))
    browser_gone = any((_qc_result_needs_reset(it) for it in (qc_results or {}).values()))
    if pool is not None:
        if qc_results and retry_items:
            if not wall_hit and not compass_mod.stop_requested():
                if browser_gone or not _qc_any_cost(qc_results):
                    emit('[千川] 浏览器被关/大屏打不开/整轮没读到消耗：重开浏览器后本轮重采一次…')
                    profile = str(getattr(pool, 'profile', '') or '')
                    retry_list = retry_items
                    if browser_gone and _qc_any_cost(qc_results):
                        retry_list = [it for it in retry_items
                             if _qc_result_needs_reset(it)]
                    try:
                        browser_pool.reset(profile, log=emit)
                    except Exception as e:
                        emit(f'[千川] 重开浏览器失败：{type(e).__name__}: {e}')
                    else:
                        for it in retry_list:
                            for name in ('target', 'opened', 'fail', 'ready', 'result', 'retry_error', 'retry_once', 'retry_reopen'):
                                it.pop(name, None)
                        try:
                            pool = browser_pool.get_pool(profile, log=emit)
                            t_retry = time.time()
                            got = pool.submit((lambda st: _qc_round(st, retry_list, engine, emit, conc)), timeout=600)
                            for it in got:
                                qc_results[it['key']] = it
                            emit(f'[千川] 重采完成：{time.time() - t_retry:.1f}s')
                        except collect.StopCycle:
                            raise
                        except Exception as e:
                            emit(f'[千川] 重采失败：{type(e).__name__}: {e}')
    by_key = {it['key']: it for it in items}
    if qc_future is None:
        events.timing('千川整块', time.time() - t_qc)
        emit(f'千川取数完成：{time.time() - started:.1f}s')
    lost = [k for k, _h in plan if k not in compass]
    if lost:
        emit('罗盘间数校验失败：计划 %d 间，只有 %d 间有结果，缺 %s' % (len(plan), len(compass), '、'.join(lost)))
    out = []
    for key, hourly in plan:
        room = _find_room(cfg, key) or {'key': key}
        values, shots, errors, page_values, ocr, live, _u = compass.get(key) or ({}, {}, [f'罗盘：{key} 没有产出结果'], {}, {}, '', '')
        live = parallel_live.get(key) or live
        qc = qc_results.get(key) or by_key.get(key) or {}
        if not qc.get('result'):
            qc = {'result': {'error': '千川：没有结果'}}
        out.append(_assemble(room, key, hourly, stamp, values, shots, errors, page_values, ocr, live, qc, engine, started))
        out[-1]['shot_ts'] = float(qc.get('shot_time') or 0)
    if len(out) != len(plan):
        emit('采集间数校验失败：计划 %d 间，出结果 %d 间' % (len(plan), len(out)))
    for it in out:
        vals = it.get('values') or {}
        present = len([k for k in _REQUIRED_KEYS
             if vals.get(k) not in (None, '')])
        first_err = next(iter(it.get('errors') or []), '')
        emit(f'采集结果：{it.get('room_name') or it.get('room')} 读数 {present}/{len(_REQUIRED_KEYS)} 项' + (f'；{first_err}' if first_err else ''))
    if pool is not None and out:
        if not any(((it.get('values') or {}).get('cost') not in (None, '') for it in out)):
            emit('[千川] 本轮仍没读到任何消耗：重开常驻浏览器，下一轮自动恢复')
            try:
                browser_pool.reset(pool.profile, log=emit)
            except Exception as e:
                emit(f'[千川] 重开常驻浏览器失败：{type(e).__name__}: {e}')
    events.timing('整轮', time.time() - started)
    compass_mod.STOP_CHECK = prev_hook
    return out

def capture_once(cfg, room_key, engine, shot_dir, stamp, want_material=True, hourly=False, log=None, pool=None):
    '''采一间（旧接口，批量流程的单间包装）。'''

    got = capture_batch(cfg, [(room_key, hourly)], engine, (lambda _name: shot_dir), stamp, log=log, material=want_material, pool=pool)
    if got:
        return got[0]
    return {'ok': False, 'errors': [f'没有这间：{room_key}']}

def _start_day_of(session_start):
    '''开播时间 -> 日期范围起点。过零点时就是「昨天」，没解析到按凌晨猜。'''

    try:
        return datetime.strptime(session_start, '%Y-%m-%d %H:%M:%S').date()
    except Exception:
        if datetime.now().hour < 6:
            return date.today() - timedelta(days=1)
        return date.today()

def read_overall_values(cfg, room, log=None, pool=None, debug=False, force_day=None, session_start=''):
    '''换播点读千川「直播间画面」的整体消耗/整体成交金额（整场直播累计）。

    2026-11 千川乘方改版后，「推直播间 → 场次 → 素材 → 直播间画面」
    那张表没了，所以改成读大屏的「素材表现 → 素材报表」：第一行就是
    「直播间画面」，列名仍是整体消耗/整体成交金额，数据周期选「整场直播」。
    不碰常驻大屏页的状态：另开一个临时标签打开同一条大屏链接，读完就关。
    '''

    emit = log or print
    def _job(state):
        import material
        aavid = str(room.get('aavid') or '').strip()
        if not aavid:
            return {'ok': False, 'branch': '没有投放账户ID', 'error': '这间没有投放账户ID，打不开千川乘方'}
        start_text = str(session_start or '').strip()
        target = None
        if not start_text:
            import collect
            boards = state.setdefault('boards', {})
            target = boards.get(room['key'])
            try:
                if target is not None and target.is_closed():
                    target = None
            except Exception:
                target = None
            if target is None:
                page = browser_pool.list_page(state, log=emit)
                qc_room = dict(room, qianchuan_url=_qc_url_with(room, ''))
                res, target, _ok = collect.open_board(page, qc_room)
                if target is None:
                    return {'ok': False, 'branch': '打开大屏失败', 'error': res.get('error') or '千川大屏没打开'}
                boards[room['key']] = target
            try:
                start_text = collect._session_start(target.inner_text('body') or '')
            except Exception:
                start_text = ''
        start_day = _start_day_of(start_text)
        end_day = date.today()
        if force_day:
            start_day = end_day = force_day
        days = None
        if not force_day:
            try:
                if isinstance(start_day, date):
                    if start_day == date.today() - timedelta(days=1):
                        days = [('昨天', start_day.strftime('%Y-%m-%d')), ('今天', end_day.strftime('%Y-%m-%d'))]
            except Exception:
                days = None
        ctx = target.context if target is not None else state.get('ctx')
        if ctx is None:
            return {'ok': False, 'branch': '浏览器不可用', 'error': '常驻浏览器没有可用的标签页上下文'}
        temp = ctx.new_page()
        try:
            url = material.overall_url(aavid, start_day, end_day)
            temp.goto(url, wait_until='domcontentloaded', timeout=60000)
            body = ''
            deadline = time.time() + 10
            while time.time() < deadline:
                try:
                    body = temp.inner_text('body') or ''
                except Exception:
                    body = ''
                if '推直播间' in body or '千川乘方' in body or '扫码登录' in body:
                    break
                time.sleep(0.4)
            login, reason = popup.login_guard(temp, emit)
            if login:
                if str(reason).startswith('临时验证浮层'):
                    try:
                        temp.close()
                    except Exception:
                        return
                    return {'ok': False, 'branch': '临时验证浮层', 'error': f'千川乘方临时验证浮层未消失（{reason}）', 'url': temp.url}
                try:
                    temp.close()
                except Exception:
                    return
                return {'ok': False, 'branch': '登录墙', 'error': f'千川乘方要求重新登录（{reason}）', 'url': temp.url}
        finally:
            try:
                temp.close()
            except Exception:
                pass
        try:
            out = ec_config.DATA / 'out'
            out.mkdir(parents=True, exist_ok=True)
            shot = out / f'switch_overall_{datetime.now():%Y%m%d_%H%M%S}.png'
            temp.screenshot(path=str(shot), full_page=True)
            got['debug_shot'] = str(shot)
        except Exception as e:
            pass
        finally:
            try:
                got = material.read_overall(temp, room.get('name') or '', log=emit, debug=debug, days=days, span=(str(start_day)[:10], str(end_day)[:10]))
                got = dict(got)
                if not got.get('ok'):
                    got.setdefault('branch', '读取表格失败')
                    got.setdefault('url', temp.url)
                    try:
                        temp.close()
                    except Exception:
                        pass
                    return got
                got['session_start'] = start_text
                got['date_range'] = got.get('date_range') or f'{start_day}~{end_day}'
                got['days_mode'] = days or []
                got['url'] = temp.url
                if debug:
                    try:
                        got['date_inputs'] = temp.evaluate("() => {\n                      return [...document.querySelectorAll('input')]\n                        .map(i => i.value || '')\n                        .filter(v => /20\\d\\d-\\d\\d-\\d\\d/.test(v));\n                    }")
                    except Exception as e:
                        got['date_inputs'] = f'<{type(e).__name__}: {e}>'
            except Exception as e:
                try:
                    got['date_inputs'] = temp.evaluate("() => {\n                      return [...document.querySelectorAll('input')]\n                        .map(i => i.value || '')\n                        .filter(v => /20\\d\\d-\\d\\d-\\d\\d/.test(v));\n                    }")
                except Exception as e:
                    got['debug_shot'] = f'<{type(e).__name__}: {e}>'
                else:
                    got['date_inputs'] = f'<{type(e).__name__}: {e}>'
                finally:
                    try:
                        temp.close()
                    except Exception:
                        pass
            try:
                out = ec_config.DATA / 'out'
                out.mkdir(parents=True, exist_ok=True)
                shot = out / f'switch_overall_{datetime.now():%Y%m%d_%H%M%S}.png'
                temp.screenshot(path=str(shot), full_page=True)
                got['debug_shot'] = str(shot)
            except Exception as e:
                got['debug_shot'] = f'<{type(e).__name__}: {e}>'
            finally:
                try:
                    temp.close()
                except Exception:
                    pass

    if pool is not None:
        try:
            return pool.submit(_job)
        except Exception as e:
            return {'ok': False, 'branch': '异常', 'error': f'{type(e).__name__}: {e}'}
    from browser import close, launch
    acc = ec_config.account(cfg, 'fangzhou_1')
    pw, ctx = launch(acc['profile'], headless=True, log=emit)
    try:
        return _job({'ctx': ctx, 'list': None, 'boards': {}})
    finally:
        close(pw, ctx)

