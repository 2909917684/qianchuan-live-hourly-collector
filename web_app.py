'''直播数据采集助手 · 网页版后端。

只用 Python 标准库起一个本地 HTTP 服务（不额外装 Flask），把现有的
无头采集、排班导入、飞书读取、数据表这些东西包成 JSON 接口；前端是
program/web 下的一套静态页面。

启动：python web_app.py
然后浏览器打开 http://127.0.0.1:8765
'''

import json
import mimetypes
import os
import shutil
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import uuid
import webbrowser
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
FROZEN = bool(getattr(sys, 'frozen', False))
if FROZEN:
    _home = Path(sys.executable).resolve().parent
    if (_home / 'program' / 'app_data').exists():
        os.environ.setdefault('LIVE_BOARD_HOME', str(_home / 'program'))
    BASE = _home
    WEB = Path(getattr(sys, '_MEIPASS')) / 'web'
    LIVE = BASE / 'live'
else:
    BASE = Path(__file__).resolve().parent
    LIVE = BASE / 'live'
    WEB = BASE / 'web'
ASSETS = Path(getattr(sys, '_MEIPASS', BASE)) / 'assets'
for _p in str(BASE), str(LIVE):
    if _p not in sys.path:
        sys.path.insert(0, _p)
import ec_config
import schedule_import
import live_probe
from config_manager import ConfigManager, get_app_dir
from data_manager import (DataManager, ExcelManager, ExcelLockedError)
from log_setup import get_logger
logger = get_logger('web_app')

def safe_dir_name(name):
    safe = str(name or '').strip() or '默认账号'
    for ch in '\\/:*?"<>|':
        safe = safe.replace(ch, '_')
    return safe

def shot_dir_of(account):
    d = get_app_dir() / 'screenshots' / safe_dir_name(account)
    d.mkdir(parents=True, exist_ok=True)
    return d

def media_url(path):
    '''把本地截图路径转成 /media/... 可访问的地址。'''

    try:
        path = Path(path).resolve()
        root = get_app_dir().resolve()
        rel = path.relative_to(root)
        return '/media/' + urllib.parse.quote(rel.as_posix())
    except Exception:
        return ''

def _now():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')

SCREENSHOT_KEEP_DAYS = 3

def cleanup_screenshots(days=SCREENSHOT_KEEP_DAYS, log=None):
    '''删掉超过 N 天的截图和剪贴板临时图；返回 {removed, mb, days}。'''

    emit = log or print
    cutoff = time.time() - max(1, int(days)) * 86400
    roots = [get_app_dir() / 'screenshots', get_app_dir() / '剪贴板']
    removed, freed = 0, 0
    for root in roots:
        if root.exists():
            for path in root.rglob('*'):
                if not path.is_file():
                    continue
                if path.suffix.lower() not in ('.png', '.jpg', '.jpeg', '.webp'):
                    continue
                try:
                    stat = path.stat()
                    if stat.st_mtime >= cutoff:
                        continue
                except OSError:
                    continue
                try:
                    freed += stat.st_size
                    path.unlink()
                    removed += 1
                except OSError:
                    continue
            for sub in sorted(root.rglob('*'), reverse=True):
                if sub.is_dir():
                    try:
                        sub.rmdir()
                    except OSError:
                        continue
    result = {'removed': removed, 'mb': round(freed / 1048576, 2), 'days': int(days)}
    if removed:
        emit(f'清理截图：{removed} 张（{result['mb']} MB，超过 {days} 天）')
        return result
    emit(f'清理截图：没有超过 {days} 天的旧图')
    return result

class Job:
    def __init__(self, kind, label=''):
        self.id = uuid.uuid4().hex[:12]
        self.kind = kind
        self.label = label
        self.status = 'running'
        self.logs = []
        self.result = None
        self.error = ''
        self.started = _now()
        self.ended = ''
        self._lock = threading.Lock()

    def log(self, text):
        line = str(text or '').strip()
        if not line:
            return
        with self._lock:
            self.logs.append(line)
            if len(self.logs) > 500:
                self.logs = self.logs[-500:]

    def done(self, result=None):
        self.result = result
        self.status = 'done'
        self.ended = _now()

    def fail(self, error):
        self.error = str(error)
        self.status = 'error'
        self.ended = _now()
        self.log(error)

    def as_dict(self):
        with self._lock:
            return {'id': self.id, 'kind': self.kind, 'label': self.label, 'status': self.status, 'logs': list(self.logs[-200:]), 'result': self.result, 'error': self.error, 'started': self.started, 'ended': self.ended}


JOBS = {}
_JOBS_LOCK = threading.Lock()

def start_job(kind, target, label=''):
    job = Job(kind, label)
    with _JOBS_LOCK:
        JOBS[job.id] = job
        if len(JOBS) > 40:
            for old in list(JOBS)[:-40]:
                JOBS.pop(old, None)
    def runner():
        try:
            result = target(job)
            job.done(result)
            return
        except Exception as e:
            job.fail(f'{type(e).__name__}: {e}\n' + traceback.format_exc().strip().splitlines()[-1])

    threading.Thread(target=runner, daemon=True).start()
    return job

def _fangzhou_accounts():
    '''方舟账户缓存（自动同步时写进 app_data/live/accounts.json）。

    返回 ([{id, name, store}], 更新时间)。没同步过就是空列表。
    '''

    path = get_app_dir() / 'live' / 'accounts.json'
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except Exception:
        return [], ''
    out = []
    for item in data.get('accounts') or []:
        aavid = str(item.get('id') or '').strip()
        if not aavid.isdigit():
            continue
        out.append({'id': aavid, 'name': str(item.get('name') or '').strip() or aavid, 'store': str(item.get('store') or '')})
    return out, str(data.get('updated') or '')

def _current_account_name(cfgm=None):
    '''顶部「当前账号」：优先用方舟账户列表里选中的那个名字。

    名字存在 config.json 的 current_account_name；列表换了一轮之后
    名字不在了，就退回第一个，别让采集记到一个不存在的账号下面。
    '''

    cfgm = cfgm or ConfigManager()
    name = str(cfgm.get('current_account_name', '') or '').strip()
    accounts, _ = _fangzhou_accounts()
    names = [a['name'] for a in accounts]
    if name and (not names or name in names):
        return name
    if names:
        cfgm.set('current_account_name', names[0])
        return names[0]
    return (cfgm.get_current_account() or {}).get('name') or '未命名'

def _room_view(room, stores, account_names=None):
    aavid = str(room.get('aavid') or '')
    return {'key': room.get('key') or '', 'name': room.get('name') or room.get('key') or '', 'store': room.get('store') or '', 'store_name': stores.get(room.get('store')) or room.get('store') or '未分店铺', 'aavid': aavid, 'has_aavid': bool(aavid.strip()), 'account_name': (account_names or {}).get(aavid) or room.get('account_name') or '', 'compass_room_name': room.get('compass_room_name') or '', 'sheet_account': room.get('sheet_account') or '', 'lark_url': room.get('sheet_url') or '', 'confirmed': bool(room.get('confirmed'))}

def _config_view():
    cfg = ec_config.load()
    stores = {s.get('key'): s.get('name') or s.get('key') for s in cfg.get('stores') or []}
    order = [s.get('key') for s in cfg.get('stores') or []]
    names = {a['id']: a['name'] for a in _fangzhou_accounts()[0]}
    rooms = sorted(cfg.get('rooms') or [], key=(lambda r: (order.index(r.get('store')) if r.get('store') in order else len(order), str(r.get('name') or ''))))
    return cfg, [_room_view(r, stores, names) for r in rooms]

def _compass_block_state():
    '''罗盘封盘状态（值守页显示 + 解除按钮用）。出错不能拖垮状态接口。'''

    try:
        import compass
        return compass.block_state()
    except Exception:
        return {'blocked': False, 'blocked_at': '', 'blocked_reason': '', 'evidence': {}, 'blocked_minutes': None, 'expired': False, 'count': 0}

def _persist_result(account, values, shots, stamp):
    '''一条采集结果落库 + 写 Excel / 15 分钟表。'''

    if not values:
        return
    dm = DataManager()
    xm = ExcelManager()
    now = datetime.now()
    time_str = now.strftime('%H:%M')
    try:
        dm.add_record({'account_name': account, 'collect_time': now.strftime('%Y-%m-%d %H:%M:%S'), 'cost': values.get('cost', ''), 'coupon': values.get('coupon', ''), 'subsidy': values.get('subsidy', ''), 'refund_rate': values.get('refund_rate', ''), 'pay_amount': values.get('pay_amount', ''), 'shot_path': shots.get('千川', '')})
    except Exception as e:
        logger.warning('落库失败 account=%s: %s', account, e)
    try:
        xm.append_record(account, time_str, values)
    except ExcelLockedError:
        pass
    except Exception as e:
        logger.warning('写 Excel 失败 account=%s: %s', account, e)
    tip = values.get('tip') or {}
    c5 = values.get('cost_5min') or tip.get('cost_5min')
    if c5:
        try:
            xm.append_15min(account, time_str, c5, values.get('roi_5min') or tip.get('roi_5min'), time_range=tip.get('tip_range', ''), shot_path=shots.get('提示框', ''))
        except Exception as e:
            logger.warning('写 15 分钟表失败 account=%s: %s', account, e)

def _api_enabled():
    '''千川 API（Key / OpenAPI）总开关：默认关闭。

    config.json 里写 qianchuan_api_enabled=true 即可恢复。关掉只影响
    接口对比/CLI 快照，页面（大屏/罗盘/提示框）该采的照常采。
    '''

    try:
        val = ConfigManager().get('qianchuan_api_enabled', False)
    except Exception:
        return False
    if isinstance(val, str):
        return val.strip().lower() in ('1', 'true', 'yes', 'on')
    return bool(val)

def _api_metrics(room):
    '''千川开放平台当日累计：只读消耗 / 优惠券 / 电商补贴三项。

    其他（GMV、ROI、订单…）一律不读 —— 大屏是「场次累计」，接口是「当日
    累计」，混着用会把 ROI 算错；而且过了零点接口从 0 点重新算，跟场次
    对不上。这三项也仅作对比写日志，绝不覆盖画面上的数。
    '''

    if not _api_enabled():
        return {}
    aavid = str((room or {}).get('aavid') or '').strip()
    token = str(ConfigManager().get('qianchuan_token', '') or '').strip()
    if not aavid.isdigit() or not token:
        return {}
    try:
        import qianchuan_api
        client = qianchuan_api.QianchuanClient(token, qps=2.0, timeout=25)
        report = client.account_report(aavid)
        metrics = report.get('metrics') or {}
    except Exception:
        return {}
    try:
        return {k: metrics.get(k) for k in ('cost', 'coupon', 'subsidy')
             if metrics.get(k) is not None}
    except Exception:
        return {}

def _planned_report_tick(now, arm_at=None, plan_tick=None):
    '''这一轮「计划归属段」的结束分钟数（用于写入前行号断言）。

    plan_tick 是这一间本轮排班算出来的计划时点（room_sync.next_tick 给的
    tick，分钟数）。段以结束时刻标记，计划时点就是这一段的结束边界 ——
    但不是每间都落在 :07（水光 :07、产品B :37、产品C :22）。以前没有 arm_at
    时一律按「最近一个 :07」算，产品C 20:22 那一轮就会被算成 20:07，
    于是它正确的第 16 行（19:37-20:22）被当成「写错行」拒掉。
    只有拿到计划时点才算得准，所以优先用它；plan_tick 拿不到（比如排班表
    读不到的降级轮）才退回 arm_at / 最近 :07 的旧口径。
    '''

    if plan_tick is not None:
        return int(plan_tick) % 1440
    if arm_at is not None:
        return int(arm_at.hour * 60 + arm_at.minute)
    base = now.replace(minute=7, second=0, microsecond=0)
    if base > now:
        base -= timedelta(hours=1)
    return int(base.hour * 60 + base.minute)

def _write_feishu(room, values, job, trigger='mid', expect_tick=None, at=None):
    '''把这一轮采到的数写进共用飞书模板表；写不进去只记日志。

    trigger 必须由调用方按真实触发类型传进来（hourly_end / switch / mid）；
    expect_tick 是计划段末的分钟数，write_report_row 会断言写入行结束边界
    必须与它一致，不一致就拒绝写入（不猜、不写下一行）。
    at 是这一轮的**采集时刻**（整点轮给 arm_at/开跑时刻，mid 给 None）。
    归段必须按采集时刻算：整轮后半段（千川并发/切店）跑得久，写表时间
    可能比整点晚六七分钟，用写表时间去归段会把整点快照算进下一段。
    '''

    if not room:
        return
    try:
        import collect
        import events
        now = at or datetime.now()
        t0 = time.time()
        msg = collect.writeback(room, values, now, trigger=trigger, expect_tick=expect_tick)
        events.timing('飞书回填', time.time() - t0, room=room.get('key') or '', trigger=trigger)
        if msg:
            job.log(f'飞书回填：{msg}')
        try:
            import events
            events.record('report_write', room=room.get('key'), room_name=room.get('name') or '', trigger=trigger, expect_tick=expect_tick, reject=bool(str(msg).startswith('拒绝写入')), result=str(msg)[:300])
        except Exception:
            pass
        else:
            compass_values = {'gmv': values.get('pay_amount'), 'refund_amount': values.get('refund_amount'), 'refund_rate': values.get('refund_rate')}
            if any((v not in (None, '') for v in compass_values.values())):
                t1 = time.time()
                msg2 = collect.writeback(room, compass_values, now, from_compass=True, trigger=trigger, expect_tick=expect_tick)
                events.timing('飞书回填(罗盘)', time.time() - t1, room=room.get('key') or '', trigger=trigger)
                if msg2:
                    job.log(f'飞书回填（罗盘）：{msg2}')
    except Exception as e:
        job.log(f'飞书回填失败：{type(e).__name__}: {e}')

_COLLECT_LOCK = threading.Lock()

def _round_board_dead(result):
    '''整轮每间都「千川页面状态 timeout + 0 图」—— 基本是浏览器/池卡死。'''

    res = [r for r in (result or {}).get('results') or [] if not r.get('fatal')]
    if len(res) < 2:
        return False
    bad = 0
    for item in res:
        err = str(item.get('error') or '')
        if '千川：页面状态 timeout' not in err:
            continue
        if item.get('shots'):
            continue
        if {}:
            continue
        bad += 1
    return bad >= 2 and bad == len(res)

def _collect_job(job, plan, material=None, arm_at=None, wait_fn=None, plan_ticks=None, prewarm_keys=None, switch_keys=None, keep_keys=None, retry_report=None):
    if _COLLECT_LOCK.locked():
        job.log('已有采集在跑，等它结束再开始…')
    with _COLLECT_LOCK:
        out = _collect_job_impl(job, plan, material, arm_at, wait_fn, plan_ticks, prewarm_keys, switch_keys, keep_keys, retry_report)
        if _round_board_dead(out) and not _watch_stopping():
            job.log('整轮千川都超时且 0 图，重启浏览器池后重试一轮…')
            try:
                import browser_pool
                profile = ec_config.account(ec_config.load(), 'fangzhou_1')['profile']
                browser_pool.reset(profile, log=job.log)
            except Exception as e:
                job.log(f'重启浏览器池失败：{type(e).__name__}: {e}')
            if not _watch_stopping():
                out = _collect_job_impl(job, plan, material, arm_at, wait_fn, plan_ticks, prewarm_keys, switch_keys, keep_keys, retry_report)
        return out

def _collect_job_impl(job, plan, material=None, arm_at=None, wait_fn=None, plan_ticks=None, prewarm_keys=None, switch_keys=None, keep_keys=None, retry_report=None):
    '''按 plan=[(直播间 key, 是否整点轮)] 采多间。

    arm_at 给了就是「准点截图」：提前开好罗盘/千川大屏，到点只刷新+截图。
    material=None 时整点轮才截素材表现；采集页手动勾了素材就传 True。
    plan_ticks={key: 本轮计划时点(分钟)}：写入前算行号断言用，见
    _planned_report_tick。只有值守按排班算出来的轮次才给，补采/手动轮没有。
    keep_keys 里的间即使接口判「已结束」也照采（今天最后一拍要收尾直投）。

    千川走常驻浏览器池：3 间大屏在同一个登录态里各开一个标签页，
    全部刷新 → 一起截图，截图时刻只差一两秒（串行一间一间采会晚一两分钟）。
    '''

    import browser_pool
    import room_capture
    from ocr_engine import OcrEngine
    cfg = ec_config.load()
    engine = OcrEngine()
    profile = ec_config.account(cfg, 'fangzhou_1')['profile']
    pool = browser_pool.get_pool(profile, log=job.log)
    by_key = {r.get('key'): r for r in cfg.get('rooms') or []}
    with _WATCH_LOCK:
        WATCH['round_since'] = time.time() - 3
        WATCH['round_rooms'] = [{'key': key, 'name': (by_key.get(key) or {}).get('name') or key} for key, _hourly in plan]
    target_rooms = [r for r in cfg.get('rooms') or [] if r.get('key') in {k for k, _h in plan}]
    def _today_blocks(key):
        '''这一间今天的排班时段（room_sync 读表时留的缓存）；没有返回 []。'''

        try:
            import room_sync
            cached = room_sync._LAST_BLOCKS.get(key) or {}
        except Exception:
            return []
        if cached.get('day') != datetime.now().date():
            return []
        return cached.get('blocks') or []

    def _in_blocks(blocks, minute):
        '''minute 是否落在任一时段内（跨零点段按 +1440 再比一次）。'''

        for b in blocks:
            try:
                s, e = int(b[0]), int(b[1])
            except (TypeError, ValueError, IndexError):
                continue
            if s <= minute:
                if not minute < e:
                    pass
            if s <= minute + 1440:
                if minute + 1440 < e:
                    return True
                    continue
            return True
        return False

    if target_rooms:
        job.log(f'{datetime.now():%H:%M:%S} 在播判定（API 优先）{len(target_rooms)} 间，先判在播再开大屏/截图')
        _gate_in_job(cfg, target_rooms, job.log)
        kept = []
        for key, hourly in plan:
            room = next((r for r in target_rooms if r.get('key') == key), {})
            name = room.get('name') or key
            ev = _live_state(key)
            state = ev.get('state')
            src = 'API' if ev.get('source') == 'api' else '页面'
            if state == 'ended':
                if key in (keep_keys or ()):
                    job.log(f'{name}：{src}判定已结束，但这是今天最后一拍，照常采一次（采完写收尾直投）')
                else:
                    job.log(f'{name}：{src}判定已结束（场次 {ev.get('room_id') or '-'}，结束 {ev.get('live_end_time') or '-'}），本轮不采')
                    continue
            if state != 'live':
                now = datetime.now()
                minute = now.hour * 60 + now.minute + now.second / 60
                bs = _today_blocks(key)
                if bs:
                    if not _in_blocks(bs, minute):
                        later = sorted((int(b[0]) for b in bs
                             if int(b[0]) > minute))
                        tip = f'下一段 {later[0] // 60:02d}:{later[0] % 60:02d} 才开播' if later else '今天的排班已经结束'
                        job.log(f'{name}：现在 {now:%H:%M} 不在排班时段（{tip}），没开播，本轮不采')
                        continue
                if bs:
                    import room_sync
                    started = room_sync.session_start_of(bs, minute)
                    if started is not None:
                        if minute - started < 5:
                            job.log(f'{name}：{int(started) // 60:02d}:{int(started) % 60:02d} 刚开播，取样格还在开播前，本轮不采')
                            continue
                job.log(f'{name}：在播状态确认中（接口与页面都没给出今天的场次），本轮先照常采')
            kept.append((key, hourly))
            continue
        plan = kept
        if not plan:
            job.log('在播闸门：本轮没有确认在播的直播间，跳过采集')
            return {'results': []}
    if not pool.alive():
        def _warm_pool():
            try:
                pool.submit((lambda st: browser_pool.list_page(st, log=job.log)))
                return
            except Exception as e:
                job.log(f'浏览器池预热失败：{type(e).__name__}: {e}')

        threading.Thread(target=_warm_pool, daemon=True, name='pool-warm').start()
    job.log(f'开始采集 {len(plan)} 间直播间')
    if _watch_stopping():
        job.log('值守已停止，本轮不再开始采集')
        return {'results': []}
    if not _api_enabled():
        job.log('本轮未使用千川 API（已关闭）')
    if arm_at is not None:
        lead = (arm_at - datetime.now()).total_seconds()
        if lead > 1:
            warm = list(prewarm_keys or [key for key, _h in plan])
            job.log(f'准点截图：提前 {lead:.0f} 秒打开罗盘/千川大屏（预热 {'、'.join(warm)}）…')
            prepared = room_capture.prepare_batch(cfg, warm, log=job.log, pool=pool)
            for key, info in prepared.items():
                if info.get('error'):
                    job.log(f'  {key}：{info['error']}（这一间到点再开，会晚一点）')
            sleep = wait_fn or time.sleep
            while True:
                left = (arm_at - datetime.now()).total_seconds()
                if left <= 0:
                    break
                if sleep(min(left, 1.0)):
                    job.log('值守已停止，取消这一轮准点截图')
                    return {'results': []}
            job.log(f'到点 {arm_at:%H:%M:%S}：全部刷新 → 一起截图')
    stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    round_at = arm_at or datetime.now()
    try:
        results = room_capture.capture_batch(cfg, plan, engine, shot_dir_of, stamp, log=job.log, material=material, pool=pool, at_time=arm_at, should_stop=_watch_stopping)
    finally:
        try:
            import compass
            compass.STOP_CHECK = _watch_stopping
        except Exception:
            pass
    if arm_at is not None:
        job.log(f'截图与读数完成于 {datetime.now():%H:%M:%S}，开始写表/推飞书')
    for idx, result in enumerate(results, 1):
        key = result.get('room')
        room = next((r for r in cfg.get('rooms') or []
             if r.get('key') == key), None)
        name = result.get('room_name') or (room or {}).get('name') or key or '未命名'
        result['stamp'] = stamp
        result['room_name'] = name
        shots = result.get('shots') or {}
        result['shot_urls'] = {tag: media_url(p) for tag, p in shots.items() if p}
        values = result.get('values') or {}
        if result.get('fatal'):
            job.log(f'⚠ {name}：{result.get('error') or '大屏是旧场次，本轮跳过'}')
            result['values'] = {}
            continue
        board_bad = any((str(e).startswith('千川：') for e in result.get('errors') or []))
        if board_bad:
            if not (values.get('pay_amount') or values.get('refund_rate')):
                job.log(f'⚠ {name}：千川大屏没打开、罗盘也没数，本轮不落库')
                continue
        crossed = False
        try:
            start = str(result.get('session_start') or '')
            crossed = bool(start) and datetime.strptime(start, '%Y-%m-%d %H:%M:%S').date() != datetime.now().date()
        except Exception:
            crossed = False
        api_values = {} if crossed else _api_metrics(room)
        if crossed:
            job.log(f'[对比] {name}：场次跨了零点（开播 {result.get('session_start')}），接口当日累计口径不适用，本轮不读 API，只认截图/页面')
        if api_values:
            parts = []
            for key, label in (('cost', '总消耗'), ('coupon', '优惠券'), ('subsidy', '补贴')):
                shot_value = str(values.get(key) or '').strip()
                api_value = api_values.get(key)
                if shot_value:
                    if api_value is not None:
                        parts.append(f'{label} 截图 {shot_value} / API {api_value:,.2f}')
            if parts:
                job.log(f'[对比] {name}：' + '；'.join(parts) + '（API 是当日累计，仅参考）')
        if not (result.get('flow_ok') or result.get('fatal')):
            job.log(f'⚠ {name}：' + (result.get('tip_error') or '5分钟流速没采到（提示框未取到消耗）'))
        if values:
            if _watch_stopping():
                job.log(f'⚠ {name}：值守已停止，本轮不落库、不推飞书')
                result['values'] = {}
                continue
            values['tip'] = result.get('tip') or {}
            _persist_result(name, values, shots, stamp)
            hourly = bool(result.get('hourly'))
            shot_ts = float(result.get('shot_ts') or 0)
            if hourly and shot_ts and arm_at is not None:
                dev = shot_ts - arm_at.timestamp()
                job.log(f'{name}：计划整点 {arm_at:%H:%M:%S} / 实际截图 {datetime.fromtimestamp(shot_ts):%H:%M:%S} / 偏差 {dev:+.0f} 秒')
            trig = 'hourly_end' if hourly else 'mid'
            tick = _planned_report_tick(datetime.now(), arm_at, (plan_ticks or {}).get(key)) if hourly else None
            at = round_at if hourly else None
            ov = (retry_report or {}).get(key) or {}
            if ov.get('tick') is not None:
                trig = 'hourly_end'
                tick = int(ov['tick'])
                try:
                    at = datetime.fromisoformat(ov['at']) if ov.get('at') else at
                except ValueError:
                    pass
                job.log(f'{name}：整点补采，写回 {tick // 60:02d}:{tick % 60:02d} 结束的那个整点行')
            if tick is not None:
                result['report_tick'] = tick
                result['report_at'] = at.isoformat() if at else ''
            lag = (datetime.now() - (at or round_at)).total_seconds() if hourly else 0
            if lag >= 180:
                job.log(f'整点快照采集于 {at or round_at:%H:%M:%S}，写表晚了 {lag / 60:.0f} 分钟（归段仍按采集时刻）')
            if key in _NO_SCHEDULE_KEYS:
                result['no_schedule_segment'] = True
                result['writeback'] = 'no_schedule_segment'
                job.log(f'⚠ {name}：在播但今天排班没有对应时段（no_schedule_segment），本轮数据已采到、未写表；请更新排班表后重新回填')
            else:
                _write_feishu(room, values, job, trigger=trig, expect_tick=tick, at=at)
        for err in result.get('errors') or []:
            if str(err).startswith('流速：'):
                continue
            job.log(f'  {name}：{err}')
        result['values'] = values
        result.pop('values_page', None)
        job.log(f'[{idx}/{len(results)}] {name}：' + (f'完成，{len(values)} 项数、{len(shots)} 张图' if values else '没取到数'))
        continue
    if switch_keys:
        for result in results:
            if str(result.get('room') or '') in set(switch_keys):
                result['is_switch'] = True
    return {'results': results}

def _room_live_id(room_key):
    '''本轮刚采到的当前场次号。

    只用值守面板里这一轮的，不退回配置里的旧值 —— 旧场次号会打开上一场
    的详情页，截出来的图看着一样但数据不是这一场的。
    '''

    with _WATCH_LOCK:
        item = (WATCH.get('latest') or {}).get(room_key) or {}
    return str(item.get('live_room_id') or '').strip()

def _switch_alert(room_key, text):
    '''换播出问题时往这间的飞书群发一条告警（没配群就只留日志）。'''

    try:
        import feishu_report
        mapping = (feishu_report.load_config().get('rooms') or {}).get(room_key) or {}
        chat = str(mapping.get('chat_id') or '').strip()
        if chat:
            feishu_report.send_text(chat, text)
            return True
    except Exception:
        pass
    return False

def _room_label(room_key):
    for room in ec_config.load().get('rooms') or []:
        if room.get('key') != room_key:
            continue
        return room.get('sheet_account') or room.get('name') or room_key
    return room_key

def _switch_record(room_key, stage, ok, tick=None, branch='', error='', extra=None):
    '''换播两条链路（直投写入 / 详情截图）逐条落 events。

    以前换播失败只写界面日志，events 里查不到；「截图有、直投没写」这次
    就是因为没有 stage/branch，只能靠翻内存日志。这里每个分支都记一条，
    出错时一眼能看出断在哪一步。
    '''

    try:
        import events
        fields = {'mode': '换播', 'stage': stage, 'room': room_key, 'ok': bool(ok), 'branch': branch or ('成功' if ok else '未知'), 'error': str(error or '')[:300]}
        if tick is not None:
            fields['tick'] = f'{int(tick) // 60:02d}:{int(tick) % 60:02d}'
        for key, value in (extra or {}).items():
            fields[key] = value
        events.record('switch', **fields)
        return
    except Exception:
        return

def _switch_detail_job(job, room_key, tick, alert=True):
    '''换播时截罗盘直播详情（整页 + 两张转化漏斗）并发到对应飞书群。

    返回 True/False。alert=False 用于「先并行试一次」：失败先不打扰用户，
    由上层降级串行重试；串行仍失败才发告警。
    '''

    import room_capture
    import feishu_report
    cfg = ec_config.load()
    room = next((r for r in cfg.get('rooms') or []
         if r.get('key') == room_key), None)
    if room is None:
        job.log(f'换播详情跳过：配置里没有 {room_key}')
        _switch_record(room_key, 'detail', False, tick, '配置里没有这间')
        return False
    name = room.get('name') or room_key
    label = room.get('sheet_account') or name
    live = _room_live_id(room_key)
    if not live:
        job.log(f'{name}：换播详情没做 —— 没有当前场次号（live_room_id）')
        _switch_record(room_key, 'detail', False, tick, '场次号缺失', '没有当前场次号（live_room_id）')
        if alert:
            _switch_alert(room_key, f'⚠ {label} {tick // 60}:{tick % 60:02d} 换播详情没截：本轮罗盘没拿到当前场次号（live_room_id）')
        return False
    stamp = f'{tick // 60:02d}{tick % 60:02d}'
    outdir = feishu_report.SHOT_ROOT / datetime.now().strftime('%Y%m%d')
    job.log(f'{name}：换播点 {stamp[:2]}:{stamp[2:]}，截罗盘直播详情（场次 {live}）…')
    try:
        got = room_capture.capture_switch_detail(cfg, room, live, outdir, stamp, log=job.log)
    except Exception as e:
        job.log(f'{name}：换播详情截图失败（{type(e).__name__}: {e}）')
        _switch_record(room_key, 'detail', False, tick, '截图失败', f'{type(e).__name__}: {e}')
        if alert:
            _switch_alert(room_key, f'⚠ {label} {stamp[:2]}:{stamp[2:]} 换播详情截图失败：{type(e).__name__}: {e}')
        return False
    paths = got.get('paths') or []
    if not paths:
        job.log(f'{name}：换播详情截图没生成')
        _switch_record(room_key, 'detail', False, tick, '截图没生成')
        if alert:
            _switch_alert(room_key, f'⚠ {label} {stamp[:2]}:{stamp[2:]} 换播详情截图没生成')
        return False
    job.log(f'{name}：换播详情截图完成，{len(paths)} 张')
    for warn in got.get('warnings') or []:
        job.log(f'{name}：{warn}')
    mapping = (feishu_report.load_config().get('rooms') or {}).get(room_key) or {}
    chat = str(mapping.get('chat_id') or '').strip()
    if not chat:
        job.log(f'{name}：没配飞书群，换播详情图只存本地')
        _switch_record(room_key, 'detail', True, tick, '按只存本地', extra={'paths': len(paths), 'files': [Path(p).name for p in paths]})
        return True
    group = mapping.get('group') or chat
    try:
        if got.get('warnings'):
            feishu_report.send_text(chat, f'⚠ {label} {stamp[:2]}:{stamp[2:]} 换播详情：' + '；'.join(got['warnings']))
        for path in paths:
            feishu_report.send_image(chat, path)
        job.log(f'{name}：换播详情 {len(paths)} 张图已发「{group}」')
    except Exception as e:
        job.log(f'{name}：换播详情图没发出去（{type(e).__name__}: {e}）')
        _switch_record(room_key, 'detail', False, tick, '发群失败', f'{type(e).__name__}: {e}')
        try:
            feishu_report.send_text(chat, f'⚠ {label} {stamp[:2]}:{stamp[2:]} 换播详情截图发送失败：{type(e).__name__}: {e}')
        except Exception:
            pass
    try:
        _switch_record(room_key, 'detail', True, tick, '已发群', extra={'paths': len(paths), 'group': group, 'files': [Path(p).name for p in paths]})
    except Exception as e:
        job.log(f'{name}：换播详情图没发出去（{type(e).__name__}: {e}）')
        _switch_record(room_key, 'detail', False, tick, '发群失败', f'{type(e).__name__}: {e}')
        try:
            feishu_report.send_text(chat, f'⚠ {label} {stamp[:2]}:{stamp[2:]} 换播详情截图发送失败：{type(e).__name__}: {e}')
        except Exception:
            pass
    return True

def _switch_fill_job(job, room_key, tick, switch):
    '''换播到点做的事：直投与换播详情并行，失败自动降级串行，不打扰用户。

    直投走常驻浏览器池（同一个登录态，不新开浏览器），详情走罗盘线程，
    两者本来就是两条独立的线程，并行起来总耗时约等于较慢的那一条。
    '''

    from concurrent.futures import ThreadPoolExecutor
    results = {}
    if _watch_stopping():
        job.log('值守已停止，跳过本次换播回填')
        _switch_record(room_key, 'direct', False, tick, '已停止', '停止指令后不再发起取数与写入')
        return {'direct': False, 'detail': False, 'skipped': True}
    def _direct(alert):
        try:
            results['direct'] = bool(_switch_direct_fill(job, room_key, tick, switch, alert=alert))
            return
        except Exception as e:
            job.log(f'直投回填出错 {type(e).__name__}: {e}')
            _switch_record(room_key, 'direct', False, tick, '异常', f'{type(e).__name__}: {e}')
            results['direct'] = False

    def _detail(alert):
        try:
            results['detail'] = bool(_switch_detail_job(job, room_key, tick, alert=alert))
            return
        except Exception as e:
            job.log(f'换播详情截图出错 {type(e).__name__}: {e}')
            _switch_record(room_key, 'detail', False, tick, '异常', f'{type(e).__name__}: {e}')
            results['detail'] = False

    with ThreadPoolExecutor(max_workers=2, thread_name_prefix='switch') as ex:
        fits = [ex.submit(_direct, False), ex.submit(_detail, False)]
        for fut in fits:
            try:
                try:
                    fut.result()
                except Exception:
                    continue
            finally:
                pass
    if not results.get('direct'):
        job.log(f'{room_key}：直投并行没成，降级串行重试一次')
        _direct(True)
    if not results.get('detail'):
        job.log(f'{room_key}：换播详情并行没成，降级串行重试一次')
        _detail(True)
    if not _watch_stopping():
        try:
            import feishu_report
            feishu_report.send_sheet_shot(room_key, log=job.log)
        except Exception as e:
            job.log(f'{room_key}：直投后原表截图异常 {type(e).__name__}: {e}')
    prev_anchor = (switch or {}).get('prev_anchor') or ''
    if prev_anchor:
        if not _watch_stopping():
            try:
                import feishu_report
                feishu_report._send_switch_report(room_key, prev_anchor, log=job.log)
            except Exception as e:
                job.log(f'{room_key}：换播日报发送异常 {type(e).__name__}: {e}')

def _switch_moment(tick):
    '''换播点对应的绝对时间（tick 是当天 0 点起的分钟数，跨零点会 >=1440）。'''

    now = datetime.now()
    base = now.replace(hour=0, minute=0, second=0, microsecond=0)
    at = base + timedelta(minutes=int(tick))
    if at > now + timedelta(minutes=3):
        at -= timedelta(days=1)
    return min(now, at)

def _switch_direct_fill(job, room_key, tick, switch, alert=True):
    '''换播点：读千川乘方「素材→直播间画面」的整体消耗/整体成交金额，
    写进飞书表该主播最后一行（换播点那一行）的直投消耗 / 直投整体GMV。

    返回 True/False。alert=False 时失败只写日志，由上层串行重试后再告警。
    页面复用常驻池里已开的大屏页（不新开浏览器、不重进方舟列表）。
    '''

    import browser_pool
    import room_capture
    import switch_fill
    cfg = ec_config.load()
    room = next((r for r in cfg.get('rooms') or []
         if r.get('key') == room_key), None)
    if room is None:
        job.log(f'换播回填跳过：配置里没有 {room_key}')
        _switch_record(room_key, 'direct', False, tick, '配置里没有这间')
        return False
    name = room.get('name') or room_key
    label = _room_label(room_key)
    when = f'{tick // 60}:{tick % 60:02d}'
    prev_anchor = (switch or {}).get('prev_anchor') or ''
    job.log(f'{name}：换播点 {when}（{prev_anchor} 收尾），读千川素材→直播间画面的整体消耗/整体成交金额…')
    loc = switch_fill.locate(room, tick, prev_anchor)
    if not loc.get('ok'):
        job.log(f'{name}：换播回填没做 —— {loc.get('error')}')
        _switch_record(room_key, 'direct', False, tick, '表定位失败', loc.get('error'))
        if alert:
            _switch_alert(room_key, f'⚠ {label} {when} 换播直投没写：{loc.get('error')}')
        return False
    profile = ec_config.account(cfg, 'fangzhou_1')['profile']
    pool = browser_pool.get_pool(profile, log=job.log)
    ev = _live_state(room_key) or {}
    live_start = str(ev.get('live_start_time') or '').strip()
    live_end = str(ev.get('live_end_time') or '').strip()
    api = {'ok': False, 'error': '没有开播时间'}
    if live_start:
        end_at = _switch_moment(tick)
        if live_end:
            try:
                le = datetime.strptime(live_end, '%Y-%m-%d %H:%M:%S')
                if le < end_at:
                    end_at = le
            except Exception:
                pass
        end_text = end_at.strftime('%Y-%m-%d %H:%M:%S')
        job.log(f'{name}：本场开播 {live_start}，API 读 {live_start} ~ {end_text}')
        try:
            import api_metrics
            api = api_metrics.read_live_screen(room, live_start, end_text, anchor_id=str(ev.get('aweme_id') or ''), log=job.log)
        except Exception as e:
            api = {'ok': False, 'error': f'{type(e).__name__}: {e}'}
        if not api.get('ok'):
            job.log(f'{name}：API 没读到（{api.get('error')}），改用页面取数')
    else:
        job.log(f'{name}：没有开播时间，跳过 API，直接用页面取数')
    got = room_capture.read_overall_values(cfg, room, log=job.log, pool=pool, session_start=live_start)
    page_ok = bool(got.get('ok'))
    if not page_ok:
        for step in got.get('steps') or []:
            job.log('  ' + step)
    api_ok = bool(api.get('ok'))
    source = ''
    range_text = ''
    if api_ok and page_ok:
        dc = abs(float(api['cost']) - float(got['cost']))
        dg = abs(float(api['gmv']) - float(got['gmv']))
        rc = dc / max(1.0, abs(float(got['cost'])))
        rg = dg / max(1.0, abs(float(got['gmv'])))
        job.log(f'{name}：API / 页面对比 —— 消耗 {api['cost']:,.2f} / {got['cost']:,.2f}（差 {dc:,.2f}），GMV {api['gmv']:,.2f} / {got['gmv']:,.2f}（差 {dg:,.2f}）')
        if (rc <= 0.005 or dc <= 100) and (rg <= 0.005 or dg <= 100):
            cost, gmv, source = api['cost'], api['gmv'], 'api'
            range_text = api.get('range') or ''
        else:
            cost, gmv, source = got['cost'], got['gmv'], 'page'
            range_text = got.get('date_range') or ''
            job.log(f'⚠ {name}：API 与页面差超过 0.5%/100 元，以页面为准')
            if alert:
                _switch_alert(room_key, f'⚠ {label} {when} 直投 API 与页面不一致：API {api['cost']:,.2f}/{api['gmv']:,.2f}，页面 {got['cost']:,.2f}/{got['gmv']:,.2f}，已按页面写')
    elif api_ok:
        cost, gmv, source = api['cost'], api['gmv'], 'api'
        range_text = api.get('range') or ''
        job.log(f'{name}：页面没读到，用 API 的数')
    elif page_ok:
        cost, gmv, source = got['cost'], got['gmv'], 'page'
        range_text = got.get('date_range') or ''
    else:
        branch = got.get('branch') or '千川没读到数'
        err = got.get('error') or api.get('error') or '两个通道都没读到'
        job.log(f'{name}：API 和页面都没读到（{err}），这次不写表（分支：{branch}）')
        _switch_record(room_key, 'direct', False, tick, branch, err)
        if alert:
            _switch_alert(room_key, f'⚠ {label} {when} 换播直投没写：{err}')
        return False
    if _watch_stopping():
        job.log(f'{name}：值守已停止，本次换播不写表（读到 {cost:,.2f} / {gmv:,.2f}）')
        _switch_record(room_key, 'direct', False, tick, '已停止', '停止指令后不写表')
        return False
    msg = switch_fill.write_direct(loc, cost, gmv)
    if not msg:
        job.log(f'{name}：换播回填没写成（两个数都没写进去）')
        _switch_record(room_key, 'direct', False, tick, '写入失败', '两个数都没写进去')
        if alert:
            _switch_alert(room_key, f'⚠ {label} {when} 换播直投没写：两个数都没写进去')
        return False
    job.log(f'{name}：换播回填完成，{msg}（{source} 口径：整体消耗 {cost:,.2f} / 整体成交金额 {gmv:,.2f}；区间 {range_text}）')
    _switch_record(room_key, 'direct', True, tick, '已写表', extra={'cells': msg, 'cost': cost, 'gmv': gmv, 'source': source, 'range': range_text or '', 'api_cost': api.get('cost') if api_ok else None, 'api_gmv': api.get('gmv') if api_ok else None, 'page_cost': got.get('cost') if page_ok else None, 'page_gmv': got.get('gmv') if page_ok else None, 'anchor': loc.get('anchor') or ''})
    return True

def _search_job(job, keyword):
    import accounts
    job.log(f'在方舟里搜索「{keyword}」…')
    matches = accounts.find_accounts(keyword, log=job.log)
    job.log(f'找到 {len(matches)} 个候选')
    return {'matches': matches}

def _sync_rooms_job(job, write=True):
    import room_sync
    with _WATCH_LOCK:
        running = bool(WATCH.get('running'))
    if running:
        raise RuntimeError('值守正在使用罗盘/方舟登录态（一个 profile 只能有一个 Chrome）：先停止值守，再同步直播间')
    return room_sync.sync_rooms(write=write, log=job.log)

def _probe_job(job, aavid):
    import accounts
    job.log(f'点开账户 {aavid} 的千川大屏…')
    info = accounts.capture_dashboard(aavid)
    job.log(f'链接：{info.get('url') or '（没拿到大屏页）'}')
    return {'info': info}

def _feishu_sheets_job(job, url):
    '''读共用飞书链接里所有工作表：标题 + 表头 + 前几行。

    用户给的是一张「每个直播间一张工作表」的总表；不猜死第一张，
    把每张的表头和样例行都带回来，界面直接展示，写入时再按直播间名匹配。
    '''

    job.log('读取共用飞书链接里全部工作表…')
    books = schedule_import._read_books(url)
    job.log('识别到 %d 张工作表：%s' % (len(books), '、'.join((b['title'] or '未命名' for b in books))))
    return {'sheets': [{'title': b['title'], 'headers': b['head'], 'count': len(b['rows']), 'rows': b['rows'][:25]} for b in books]}

def _schedule_job(job, source, template, only_date, headers=None):
    '''生成排班明细：跟「今日表格」走同一套排班表识别，区别是这里把
    表里出现的所有直播间（每张工作表一间）都展开成一小时一行。'''

    job.log('读取排班源表…（与「今日表格」同一套识别：一张工作表 = 一个直播间）')
    only = schedule_import.parse_date(only_date) if only_date else None
    info = {}
    rows, out, dates, headers = schedule_import.import_file(source, only_date=only, template=template or None, info=info, headers=headers)
    got_rooms = sorted({str(r.get('直播间') or '') for r in rows})
    per_room = {name: sum((1 for r in rows if str(r.get('直播间') or '') == name)) for name in got_rooms}
    job.log('识别到直播间 %d 间：%s' % (len(got_rooms), '、'.join((f'{n}({per_room[n]}行)' for n in got_rooms))))
    known = set()
    for room in ec_config.load().get('rooms') or []:
        for key in ('key', 'name', 'sheet_account'):
            value = str(room.get(key) or '').strip()
            if value:
                known.add(value)
    unmatched = [name for name in got_rooms if name not in known]
    if unmatched:
        job.log('这些直播间名没对上配置（仍已生成，请核对）：' + '、'.join(unmatched))
    for name in info.get('empty') or []:
        job.log(f'工作表「{name}」没有排班数据，已跳过')
    job.log(f'生成 {len(rows)} 行，列数 {len(headers)} → {out}')
    return {'rows': rows[:400], 'total': len(rows), 'dates': dates, 'headers': headers, 'file': str(out), 'file_url': media_url(out), 'file_name': Path(out).name, 'rooms': got_rooms, 'per_room': per_room, 'unmatched': unmatched, 'empty': info.get('empty') or []}

def _sched_rows_from_grid(grid):
    '''二维表 → 每日排班表行（表头自动认列，Excel / CSV 通用）。'''

    import re
    from datetime import date as _date, time as _time
    def cell(v):
        if v is None:
            return ''
        if isinstance(v, datetime):
            return v.strftime('%Y-%m-%d')
        if isinstance(v, _date):
            return v.strftime('%Y-%m-%d')
        if isinstance(v, _time):
            return v.strftime('%H:%M')
        return str(v).strip()

    def norm(s):
        return re.sub('\\s|　', '', str(s or '')).lower()

    grid = [list(r) for r in grid if any((str(x).strip() for x in r))]
    if not grid:
        return []
    keys = ('日期', '直播间', '主播', '开播时间', '时长小时', '目标gmv')
    head = [norm(c) for c in grid[0]]
    order = []
    for k in keys:
        nk = norm(k)
        pos = next((i for i, h in enumerate(head) if h == nk), -1)
        if pos < 0:
            pos = next((i for i, h in enumerate(head)
                 if h
                 if h in nk or nk in h
                 if not k == '主播' or not '时间' in h and not '时段' in h), -1)
        order.append(pos)
    has_header = any((i >= 0 for i in order))
    body = grid[1:] if has_header else grid
    out = []
    for r in body:
        row = {k: cell(r[pos]) if 0 <= pos < len(r) else '' for k, pos in zip(keys, order)}
        if any(row.values()):
            out.append(row)
    return out

def _sched_rows_from_upload(name, blob):
    '''前端上传的 Excel/CSV（base64）→ 排班行。'''

    import base64
    import io
    raw = base64.b64decode(blob)
    lower = str(name or '').lower()
    if lower.endswith(('.csv', '.txt')):
        import csv as _csv
        text = raw.decode('utf-8-sig', 'ignore')
        grid = [list(row) for row in _csv.reader(io.StringIO(text))]
        return _sched_rows_from_grid(grid)
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    try:
        grid = [list(row) for row in wb.worksheets[0].iter_rows(values_only=True)]
    finally:
        wb.close()
    return _sched_rows_from_grid(grid)

def _schedule_rows_job(job, source_rows, template, only_date, headers=None):
    '''在线填入的排班（不读飞书链接）：直接按一小时一段展开。'''

    only = schedule_import.parse_date(only_date) if only_date else None
    job.log(f'在线填入 {len(source_rows)} 行排班，开始按一小时一段展开…')
    rows, dates = schedule_import.build_rows(source_rows, only)
    if not rows:
        raise RuntimeError('没生成任何明细行，请检查填入的排班')
    headers = [str(h) for h in headers or [] if str(h).strip()]
    if not headers:
        headers = schedule_import.read_headers(template) if template else list(schedule_import.HEADERS)
    out = schedule_import.default_out_path(only)
    schedule_import.write_csv(rows, out, headers)
    rooms = sorted({str(r.get('直播间') or '') for r in rows})
    per_room = {name: sum((1 for r in rows if str(r.get('直播间') or '') == name)) for name in rooms}
    job.log('识别到直播间 %d 间：%s' % (len(rooms), '、'.join((f'{n}({per_room[n]}行)' for n in rooms))))
    job.log(f'生成 {len(rows)} 行，列数 {len(headers)} → {out}')
    return {'rows': rows[:400], 'total': len(rows), 'dates': dates, 'headers': headers, 'file': str(out), 'file_url': media_url(out), 'file_name': Path(out).name, 'rooms': rooms, 'per_room': per_room, 'unmatched': [], 'empty': []}

TODAY_LOCAL_HEADERS = ['日期', '主播', '主播时间', '目标gmv', '分时消耗', '单小时gmv', '单小时roi', '整体roi', '退货率']

def _online_anchors(rows, room, day):
    '''在线填入的排班行 → 这个直播间这一天的每个主播段。'''

    import re as _re
    def norm(value):
        return _re.sub('\\s|　', '', str(value or '')).lower()

    names = [norm(room.get(k)) for k in ('name', 'sheet_account')]
    names = [n for n in names if n]
    def same_room(value):
        got = norm(value)
        return bool(got) and any((got == n or got in n in got for n in names))

    mine = [row for row in rows if same_room(row.get('直播间'))]
    if not mine:
        raise RuntimeError('在线排班里没有「%s」的排班' % (room.get('name') or room.get('sheet_account') or '这个直播间'))
    days = []
    for row in mine:
        try:
            days.append(schedule_import.parse_date(row.get('日期')))
        except Exception:
            continue
    if not days:
        raise RuntimeError('在线排班的日期认不出来，检查「日期」列')
    picked_day = day if day in days else max(days)
    items = []
    for row in mine:
        try:
            if schedule_import.parse_date(row.get('日期')) != picked_day:
                continue
        except Exception:
            continue
        start = schedule_import.parse_time(row.get('开播时间'))
        dur = schedule_import._duration_minutes(row.get('时长小时'))
        if dur <= 0:
            raise RuntimeError(f'{row.get('主播')} 的时长必须大于 0')
        items.append({'anchor': str(row.get('主播') or '').strip(), 'start': start, 'duration': dur, 'target': str(row.get('目标gmv') or '').strip().replace(',', '')})
        continue
    anchors = []
    for idx, item in enumerate(items):
        if idx + 1 < len(items) and items[idx + 1]['start'] > item['start']:
            end = items[idx + 1]['start']
        else:
            end = item['start'] + item['duration']
        anchors.append({'anchor': item['anchor'], 'start': item['start'], 'end': end, 'target': item['target'], 'day': picked_day})
    if not anchors:
        raise RuntimeError(f'在线排班里没有 {picked_day:%Y-%m-%d} 的主播时段')
    return anchors, picked_day

def _today_local(room, anchors, day, headers, job):
    '''没配飞书 / 模板用在线表头时：把今天的分时表导出成本地 CSV。'''

    heads = [str(h) for h in headers or [] if str(h).strip()]
    if not heads:
        heads = list(TODAY_LOCAL_HEADERS)
    out_rows = []
    for item in anchors:
        cur, end = item['start'], item['end']
        while cur < end:
            seg_end = min(cur + 60, end)
            span = f'{schedule_import.fmt_minutes(cur)}-{schedule_import.fmt_minutes(seg_end)}'
            row = {'日期': day.strftime('%Y-%m-%d'), '主播': item['anchor'], '主播时间': span, '时间': span}
            if cur == item['start']:
                row['目标gmv'] = item['target']
            out_rows.append(row)
            cur = seg_end
    name = room.get('name') or room.get('sheet_account') or '直播间'
    out = get_app_dir() / '排班' / f'今日表格_{name}_{day:%Y%m%d}.csv'
    if out.exists():
        out = out.with_name(f'{out.stem}_{datetime.now():%H%M%S}.csv')
    schedule_import.write_csv(out_rows, out, heads)
    job.log(f'导出本地表格：{out}（{len(out_rows)} 行）')
    return {'ok': True, 'sheet_title': '本地 CSV', 'sheet_url': media_url(out), 'created': False, 'date': f'{day:%Y-%m-%d}', 'rows': len(out_rows), 'anchors': len(anchors), 'cleared': [], 'template': '在线表头', 'local': True, 'file_name': out.name}

def _today_table_job(job, source, template, room_key, day_text, rows=None, headers=None):
    '''按排班生成某个直播间当天的分时表（复制模板，保留公式）。'''

    import today_table
    cfg = ec_config.load()
    room = next((r for r in cfg.get('rooms') or []
         if r.get('key') == room_key), None)
    if room is None:
        raise RuntimeError(f'找不到直播间 {room_key}')
    day = datetime.strptime(day_text, '%Y-%m-%d').date() if day_text else datetime.now().date()
    job.log(f'{room.get('name') or room_key}：生成 {day:%Y-%m-%d} 的表格…')
    if rows:
        anchors, picked_day = _online_anchors(rows, room, day)
        if picked_day != day:
            job.log(f'在线排班里没有 {day:%Y-%m-%d}，按 {picked_day:%Y-%m-%d} 生成')
        job.log(f'用在线填入的排班：{len(anchors)} 个主播段')
        feishu_ready = bool(str(cfg.get('feishu_app_id') or '').strip() and str(cfg.get('feishu_app_secret') or '').strip())
        if template and feishu_ready:
            result = today_table.generate(None, template, room, picked_day, log=job.log, anchors=anchors)
            job.log(f'已写入工作表「{result['sheet_title']}」（不新建表），{result['rows']} 行，日期 {result['date']}')
            return result
        if template and not feishu_ready:
            job.log('没有配飞书 App ID/Secret，不动飞书表，改成导出本地 CSV')
        else:
            job.log('模板表用了在线表头，不动飞书表，导出本地 CSV')
        return _today_local(room, anchors, picked_day, headers, job)
    if not str(source or '').strip():
        raise RuntimeError('先填排班链接，或切到「在线填入」')
    result = today_table.generate(source, template, room, day, log=job.log)
    job.log(f'已写入工作表「{result['sheet_title']}」（不新建表），{result['rows']} 行，日期 {result['date']}')
    return result

def _talent_accounts():
    cfg = {}
    try:
        cfg = ec_config.load()
    except Exception:
        pass
    live_dir = get_app_dir() / 'live'
    candidates = []
    manual = str(cfg.get('manual_accounts_path') or '').strip()
    if manual:
        candidates.append(Path(manual))
    candidates.append(live_dir / 'manual-accounts.json')
    for path in candidates:
        try:
            if path.is_file():
                data = json.loads(path.read_text(encoding='utf-8'))
                got = [{'id': str(a.get('id') or ''), 'name': str(a.get('name') or '')} for a in data.get('accounts') or []
                     if str(a.get('id') or '').isdigit()]
                if got:
                    return got
        except Exception:
            continue
    seen = {}
    for room in cfg.get('rooms') or []:
        aavid = str(room.get('aavid') or '').strip()
        if not aavid.isdigit():
            continue
        seen.setdefault(aavid, {'id': aavid, 'name': str(room.get('name') or '')})
    return list(seen.values())

def _talent_job(job, account_ids, creators, start_day, end_day, plan_ids):
    import qianchuan_api
    import talent_data
    cfg = ConfigManager()
    token = str(cfg.get('qianchuan_token', '') or '').strip()
    if not token:
        raise RuntimeError('还没配千川 Access-Token（设置 → 千川接口）')
    pool = {a['id']: a for a in _talent_accounts()}
    accounts = [pool.get(str(i)) or {'id': str(i), 'name': str(i)} for i in account_ids]
    client = qianchuan_api.QianchuanClient(token, qps=2.0, timeout=25)
    result = talent_data.collect_talent(client, accounts, creators, start_day, end_day, plan_ids=plan_ids, progress=job.log)
    return result

WATCH = {'running': False, 'stopping': False, 'stop': None, 'thread': None, 'logs': [], 'started': '', 'rooms': [], 'last': [], 'round_since': 0.0, 'round_rooms': []}
_WATCH_LOCK = threading.Lock()
_LIVE_NOW = {}
_NO_SCHEDULE_KEYS = set()
_ENDED_RECHECK_TTL = 600
_ENDED_RECHECK = {}
_LIVE_LOCK = threading.Lock()
_BLOCKS_CACHE = {'tried': None, 'blocks': None, 'url': '', 'keys': ()}
_BLOCKS_TTL = 60
_BLOCKS_LOCK = threading.Lock()

def _reset_blocks_cache():
    '''丢掉本轮排班，下一拍重新读表（导入/生成成功后调用）。'''

    with _BLOCKS_LOCK:
        _BLOCKS_CACHE['tried'] = None
        _BLOCKS_CACHE['blocks'] = None
        _BLOCKS_CACHE['url'] = ''
        _BLOCKS_CACHE['keys'] = ()

def _live_state(key, max_age=300):
    '''这一间当日在播证据（5 分钟内有效）；没有/过期返回空。'''

    with _LIVE_LOCK:
        ev = dict(_LIVE_NOW.get(key) or {})
    if not ev:
        return {}
    if time.time() - float(ev.get('picked') or 0) > max_age:
        return {}
    return ev

def _gate_in_job(cfg, targets, log=print):
    '''在播闸门：取每间今天当前场次的 live_status，生成在播名单。

    必须在采集线程里跑 —— 罗盘会话是线程绑定的（room_capture._warm_session
    会拒绝跨线程使用），在外层 loop 线程开会把 compass profile 占死，
    采集线程随后就是 ProfileBusyError。

    证据来自罗盘大屏自己轮询的 live_base_info（live_probe 旁路，不发请求）。
    当日闸在 live_probe 里：server_cur_ts 不是今天的、或结束时间是昨天以前，
    一律「确认中」，绝不当成今天已下播。
    '''

    import live_gate
    import live_probe as lp
    import room_capture
    try:
        api = live_gate.check_rooms(cfg, targets, log=log) or {}
    except Exception as e:
        api = {}
        log(f'[在播闸门] 接口判定失败，全部回退页面判定：{type(e).__name__}: {e}')
    for key, ev in api.items():
        if ev.get('state') not in ('live', 'ended'):
            continue
        room = next((r for r in targets if r.get('key') == key), {})
        if ev.get('state') == 'ended' and ev.get('aweme_src') != '配置':
            if not (room.get('aweme_id') or room.get('live_room_id') or room.get('compass_url') or room.get('qianchuan_url')):
                log(f'[在播闸门] {room.get('name') or key}：接口按同名抖音号（aweme {ev.get('aweme_id') or '-'}）判「已结束」，但这一间没有写死的 aweme_id/场次号，身份不确定 → 不整间跳过，转页面复核')
                continue
        with _LIVE_LOCK:
            _LIVE_NOW[key] = dict(ev, picked=time.time())
        continue
    need = [r for r in targets if not _live_state(r.get('key'))]
    opened = []
    holder = {}
    def _open_all():
        import compass
        out = []
        for room in need:
            key = room.get('key')
            name = room.get('name') or key
            try:
                sess, page = room_capture._compass_page(cfg, room, emit=log)
                holder['sess'] = sess
                try:
                    fresh = lp.attach(page, key)
                    log(f'[在播闸门] {name}：监听{'新挂上' if fresh else '此前已挂（复用的同一张页）'}')
                except Exception as e:
                    log(f'[在播闸门] {name}：挂监听失败 {type(e).__name__}: {e}')
                else:
                    try:
                        try:
                            log(f'[在播闸门] {name}：大屏页 {page.url}（页面 live_room_id={room_capture._live_id_from_url(page.url) or '-'}）')
                        except Exception:
                            pass
                    except Exception as e:
                        log(f'[在播闸门] {name}：大屏没打开（{type(e).__name__}: {e}）')
                    out.append((key, page, compass.shop_of_store(cfg, room.get('store'))))
            except Exception as e:
                log(f'[在播闸门] {name}：大屏没打开（{type(e).__name__}: {e}）')
                continue
        return out

    try:
        opened = room_capture._compass_call(_open_all, timeout=300) or []
    except Exception as e:
        log(f'[在播闸门] 开大屏失败（按现状继续）：{type(e).__name__}: {e}')
        opened = []
    def _absorb(seconds, keys=None):
        want = list(keys) if keys else [r.get('key') for r in need]
        deadline = time.time() + seconds
        while time.time() < deadline:
            snap = (lp.snapshot() or {}).get('rooms') or {}
            for key in want:
                ev = snap.get(key) or {}
                if not ev:
                    continue
                if not ev.get('today'):
                    continue
                if ev.get('stale'):
                    continue
                with _LIVE_LOCK:
                    _LIVE_NOW[key] = dict(ev, picked=time.time())
            if all((_live_state(k) for k in want)):
                return
            time.sleep(1)

    def _active_fetch(page, key):
        '''刷完还没证据：从本页资源里找到它真实发的 live_base_info URL，
        用同一浏览器上下文主动读一次（只重读页面自己发过的请求）。'''

        want = room_capture._live_id_from_url(page.url)
        got = ''
        deadline = time.time() + 8
        while time.time() < deadline and not got:
            try:
                urls = page.evaluate("() => performance.getEntriesByType('resource').map(e => e.name).filter(u => u.indexOf('live_base_info') >= 0)")
            except Exception:
                urls = []
            for url in reversed(list(dict.fromkeys(urls or []))[-3:]):
                rid = (urllib.parse.parse_qs(urllib.parse.urlparse(url).query).get('room_id') or [''])[0]
                if want and rid and rid != want:
                    log(f'[在播闸门] {key}：接口 room_id={rid} 与页面 live_room_id={want} 不一致，跳过')
                    continue
                try:
                    payload = page.request.get(url, timeout=15000).json()
                except Exception as e:
                    log(f'[在播闸门] {key}：主动取数失败 {type(e).__name__}: {e}')
                ev = lp.ingest(url, payload, key)
                if ev and not ev.get('discarded'):
                    log(f'[在播闸门] {key}：主动补取成功（场次 {rid or want}，live_status={ev.get('live_status')}，server_cur_ts={ev.get('server_cur_ts')}）')
                    got = rid or want
                    break
                log(f'[在播闸门] {key}：主动取数的响应被丢弃（{ev.get('discarded')}）')
                continue
            if not got:
                time.sleep(1)
        return got

    def _reload_groups():
        import compass
        sess = holder.get('sess')
        groups = []
        for key, page, shop in opened:
            for group in groups:
                if compass._norm(group['shop']) != compass._norm(shop):
                    continue
                group['items'].append((key, page))
                break
            else:
                groups.append({'shop': shop, 'items': [(key, page)]})
        try:
            cur = compass.current_shop(sess) if sess else ''
        except Exception:
            cur = ''
        groups.sort(key=(lambda g: 0 if compass._norm(g['shop']) == compass._norm(cur) else 1))
        for group in groups:
            keys = [k for k, _p in group['items']]
            if all((_live_state(k) for k in keys)):
                continue
            shop = group['shop']
            try:
                cur = compass.current_shop(sess) if sess else ''
            except Exception:
                cur = ''
            if shop and cur and compass._norm(cur) != compass._norm(shop):
                log(f'[在播闸门] 这组在「{shop}」，当前在「{cur}」：不切店，留给采集阶段取证（这一组先按确认中）')
                continue
            for key, page in group['items']:
                if _live_state(key):
                    continue
                try:
                    page.bring_to_front()
                except Exception:
                    pass
                try:
                    page.reload(wait_until='domcontentloaded', timeout=45000)
                except Exception:
                    pass
                _active_fetch(page, key)
            _absorb(8, keys)

    if need:
        _absorb(6)
        if any((not _live_state(k) for k, _p, _s in opened)):
            try:
                room_capture._compass_call(_reload_groups, timeout=420)
            except Exception as e:
                log(f'[在播闸门] 补取失败：{type(e).__name__}: {e}')
            _absorb(6)
    else:
        log('[在播闸门] 全部由接口判定，本轮不打开罗盘大屏取证')
    for room in targets:
        key = room.get('key')
        ev = _live_state(key)
        label = {'live': '直播中', 'ended': '已结束'}.get(ev.get('state'), '确认中')
        src = 'API' if ev.get('source') == 'api' else '页面'
        log(f'[在播闸门] {room.get('name') or key}：{label}（来源 {src}，场次 {ev.get('room_id') or '-'}，live_status={ev.get('live_status')}，开播 {ev.get('live_start_time') or '-'}，server_cur_ts={ev.get('server_cur_ts') or '-'}）')
        if label != '确认中':
            continue
        log(f'[在播闸门] {room.get('name') or key}：接口与页面都没拿到今天的场次，显示「确认中」，不当作已下播')
        for info in lp.diag(key):
            if info.get('req') or info.get('resp'):
                log(f'[在播闸门] 取证（{key}）：请求 {info.get('req')} 条 / 响应 {info.get('resp')} 条 / 采纳 {info.get('accept', 0)} 条 / 丢弃 {info.get('drop') or '无'} / 最后请求 {info.get('last_req') or '-'}')
            else:
                log(f'[在播闸门] 取证（{key}）：这张页在窗口内没有发出任何 live_base_info 请求')
        continue

def _watch_log(text):
    line = f'[{datetime.now():%H:%M:%S}] {text}'
    with _WATCH_LOCK:
        WATCH['logs'].append(line)
        if len(WATCH['logs']) > 300:
            WATCH['logs'] = WATCH['logs'][-300:]

_PHOTO_TAGS = ('千川', '罗盘', '素材表现', '提示框')

def _round_photos():
    '''本轮已经落盘的截图：{房间key: {name, shots: {标签: url}}}。

    只看文件名里的时间戳，不依赖采集流程回报：哪间先拍完，页面就能先
    显示哪间的图，不用等整轮所有间一起出（2026-11-28）。
    '''

    with _WATCH_LOCK:
        since = float(WATCH.get('round_since') or 0)
        rooms = list(WATCH.get('round_rooms') or [])
    if not since or not rooms:
        return {}
    out = {}
    for room in rooms:
        name = room.get('name') or ''
        try:
            folder = shot_dir_of(name)
        except Exception:
            continue
        if not folder.exists():
            continue
        best = {}
        for path in folder.glob('*.png'):
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            if mtime < since:
                continue
            parts = path.stem.split('_')
            if len(parts) < 3:
                continue
            tag = '_'.join(parts[2:])
            if tag.startswith('提示框'):
                tag = '提示框'
            if tag not in _PHOTO_TAGS:
                continue
            if tag not in best or mtime > best[tag][0]:
                best[tag] = mtime, path
        shots = {}
        for tag, (_mtime, path) in best.items():
            url = media_url(path)
            if url:
                shots[tag] = url
        if not shots:
            continue
        out[room.get('key') or name] = {'name': name, 'shots': shots}
        continue
    return out

def _watch_merge(result, order=None):
    '''把一轮结果合并进值守面板（值守轮、单间补采都走这里）。

    面板按 room 去重，room 必须是唯一的直播间标识。历史上 room 曾被写成
    tip_range（_assemble 的循环变量覆盖了参数），两间共用一键后后一间把前
    一间挤掉；这里兜底：同键不同直播间的拆成 key|名称，同一间换键的旧条目
    剔掉，保证并发 N 间就出 N 张卡。
    '''

    with _WATCH_LOCK:
        latest = dict(WATCH.get('latest') or {})
        for item in (result or {}).get('results') or []:
            key = str(item.get('room') or '').strip()
            name = str(item.get('room_name') or '').strip()
            if not key:
                key = name or f'anon-{len(latest) + 1}'
            if key in latest and name:
                if str((latest.get(key) or {}).get('room_name') or '') != name:
                    key = f'{key}|{name}'
            if name:
                for old_key, old in list(latest.items()):
                    if old_key == key:
                        continue
                    if str((old or {}).get('room_name') or '') == name:
                        latest.pop(old_key, None)
            latest[key] = item
            continue
        seq = list(order or [])
        if not seq:
            seq = [it.get('room') for it in WATCH.get('last') or []
                 if it.get('room')]
        for key in latest:
            if key not in seq:
                seq.append(key)
        WATCH['latest'] = latest
    WATCH['last'] = [latest[k] for k in seq if k in latest]

def _manual_flow_job(job, room_key):
    '''手动采集：刷新这一间的场次数值和 5 分钟流速（非整点轮，不截整屏图）。

    不落库、不回填飞书，也不动值守的到点标记；结果只合并进值守面板，
    这次没采到的项沿用上一轮，别把旧数清掉。
    '''

    import browser_pool
    import room_capture
    from ocr_engine import OcrEngine
    cfg = ec_config.load()
    room = next((r for r in cfg.get('rooms') or []
         if r.get('key') == room_key), None)
    if room is None:
        raise RuntimeError(f'找不到直播间 {room_key}')
    name = room.get('name') or room_key
    _watch_log(f'[手动采集] {name}：刷新数值和 5 分钟流速（不影响到点轮）')
    if _COLLECT_LOCK.locked():
        job.log('已有采集在跑，等它结束再开始…')
    with _COLLECT_LOCK:
        pool = browser_pool.get_pool(ec_config.account(cfg, 'fangzhou_1')['profile'], log=job.log)
        stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        got = room_capture.capture_batch(cfg, [(room_key, False)], OcrEngine(), shot_dir_of, stamp, log=job.log, material=False, pool=pool)
    item = (got or [{}])[0]
    tip = item.get('tip') or {}
    flow_ok = bool(item.get('flow_ok') and tip)
    item_values = dict(item.get('values') or {})
    with _WATCH_LOCK:
        old = dict((WATCH.get('latest') or {}).get(room_key) or {})
    merged = dict(old)
    merged.update({'room': room_key, 'room_name': name, 'at': _now()})
    if not flow_ok:
        for k in ('cost_5min', 'roi_5min', 'tip_range'):
            item_values.pop(k, None)
    values = dict(old.get('values') or {})
    values.update({k: v for k, v in item_values.items()
         if v not in (None, '')})
    if flow_ok:
        values['tip'] = tip
    merged['values'] = values
    if values and old.get('values'):
        merged['last_ok_at'] = old.get('last_ok_at') or old.get('at') or ''
    if flow_ok:
        merged.update({'tip': tip, 'flow_ok': True, 'tip_error': '', 'tip_source': item.get('tip_source') or ''})
    else:
        merged['flow_ok'] = bool(old.get('flow_ok'))
        merged.setdefault('tip', old.get('tip') or {})
    shots = dict(old.get('shot_urls') or {})
    tip_path = (item.get('shots') or {}).get('提示框')
    if flow_ok and tip_path:
        shots['提示框'] = media_url(tip_path)
    merged['shot_urls'] = shots
    if not flow_ok or not str(e).startswith('流速：'):
        pass
    errors = [e for e in item.get('errors') or []]
    if not flow_ok and not item.get('fatal'):
        if not any((str(e).startswith('流速：') for e in errors)):
            errors.append('流速：手动采集没采到（' + (item.get('tip_error') or '5分钟消耗未取到') + '）')
    merged['errors'] = errors
    _watch_merge({'results': [merged]})
    if item_values:
        _watch_log(f'[手动采集] {name}：更新 {len(item_values)} 项数' + (f'，流速 {tip.get('cost_5min')}（{tip.get('tip_range')}）' if flow_ok else '，流速没采到'))
    else:
        _watch_log(f'[手动采集] {name}：没取到数（' + (item.get('tip_error') or '大屏可能没打开') + '）')
    return {'results': [merged], 'values': len(item_values)}

def _item_fail_reason(item):
    '''补采失败提示：把「具体原因 + 缺哪几项」拼出来，别只说流速没采到。'''

    item = item or {}
    parts = []
    if item.get('page_mismatch'):
        parts.append(str(item['page_mismatch']))
    for e in item.get('errors') or []:
        e = str(e or '').strip()
        if not e:
            continue
        if '罗盘' not in e:
            continue
        if e not in parts:
            parts.append(e)
    for e in item.get('errors') or []:
        e = str(e or '').strip()
        if not e:
            continue
        if e.startswith('千川') or e.startswith('素材'):
            if e in parts:
                continue
        parts.append(e)
    if item.get('tip_error'):
        parts.append(str(item['tip_error']).strip())
    if not parts:
        missing = item.get('missing') or []
        if missing:
            parts.append('缺项：' + '、'.join((str(m) for m in missing)))
        elif not item.get('shots') and not {}:
            parts.append('截图没截到（这一轮一张图都没落盘）')
    return '；'.join((p for p in parts if p)) or '没取到数'

_PRESENCE = {'clients': {}, 'last_left': 0.0}
_PRESENCE_LOCK = threading.Lock()
PAGE_TIMEOUT = 150
PAGE_LEAVE_GRACE = 20

def _page_touch(client):
    now = time.time()
    with _PRESENCE_LOCK:
        _PRESENCE['clients'][client] = now
        _PRESENCE['last_left'] = 0.0

def _page_leave(client):
    now = time.time()
    with _PRESENCE_LOCK:
        _PRESENCE['clients'].pop(client, None)
        if not _PRESENCE['clients']:
            _PRESENCE['last_left'] = now

def _presence_loop():
    '''页面全关了 → 自动结束值守（保护账号，也免得人走了还在跑）。'''

    while True:
        time.sleep(5)
        try:
            now = time.time()
            with _PRESENCE_LOCK:
                _PRESENCE['clients'] = {c: t for c, t in _PRESENCE['clients'].items()
                     if now - t <= PAGE_TIMEOUT}
                left = _PRESENCE['last_left']
                gone = not _PRESENCE['clients'] and left and now - left >= PAGE_LEAVE_GRACE
            if not gone:
                continue
        except Exception:
            pass
        try:
            with _WATCH_LOCK:
                running = WATCH['running']
            if running:
                _watch_log('网页已关闭，值守自动结束（程序还在托盘里）')
                _watch_stop()
        except Exception:
            pass

def _login_data_clear(log=None):
    '''一键清登录态：打包发人之前用。

    清掉方舟/罗盘 Chrome 用户目录（profiles）、登录态缓存（*_storage.json）、
    方舟账户缓存（accounts.json）、直播间/店铺/账号配置（live/config.json），
    再把全局 config.json 恢复默认（千川 Token、飞书 App ID/密钥全没）。
    浏览器和值守先停掉，否则文件被占用删不干净。
    '''

    emit = log or print
    try:
        _watch_stop()
    except Exception:
        pass
    time.sleep(0.8)
    try:
        import browser_pool
        import room_capture
        room_capture.close_warm()
        browser_pool.close_all()
    except Exception as e:
        emit(f'关常驻浏览器：{type(e).__name__}: {e}')
    live_dir = get_app_dir() / 'live'
    targets = [live_dir / 'profiles']
    if live_dir.exists():
        targets += sorted(live_dir.glob('*_storage.json'))
        targets += [p for p in (live_dir / 'accounts.json', live_dir / 'config.json')
             if p.exists()]
    removed, freed, errors = 0, 0, []
    def _size(path):
        if path.is_file():
            return path.stat().st_size
        total = 0
        for sub in path.rglob('*'):
            if sub.is_file():
                try:
                    total += sub.stat().st_size
                except OSError:
                    continue
        return total

    for path in targets:
        for attempt in range(3):
            try:
                freed += _size(path)
                if path.is_dir():
                    shutil.rmtree(path)
                else:
                    path.unlink()
                removed += 1
                emit(f'已删除：{path.name}')
            except FileNotFoundError:
                continue
            except OSError as e:
                if attempt == 2:
                    errors.append(f'{path.name}：{e}')
                    emit(f'删不掉：{path.name}（{e}）')
                else:
                    time.sleep(0.5)
                continue
            break
    reset_ok = False
    try:
        reset_ok = bool(ConfigManager().reset())
        if reset_ok:
            emit('全局配置已恢复默认（Token / 飞书密钥 / 账号）')
        else:
            errors.append('config.json 删不掉（被占用）')
    except Exception as e:
        errors.append(f'config.json：{type(e).__name__}: {e}')
    try:
        ec_config.load()
    except Exception as e:
        errors.append(f'live/config.json：{type(e).__name__}: {e}')
    result = {'ok': not errors, 'removed': removed, 'mb': round(freed / 1048576, 2), 'config_reset': reset_ok, 'errors': errors}
    emit(f'清除登录数据完成：{removed} 项，{result['mb']} MB' + (f'；{len(errors)} 项删不掉' if errors else ''))
    return result

def _login_job(job, account='compass_1'):
    if account in ('compass_1', 'fangzhou_1'):
        with _WATCH_LOCK:
            running = bool(WATCH.get('running'))
        if running:
            raise RuntimeError('值守正在使用这个登录态（同一个 profile 只能有一个 Chrome）：先在页面点「停止值守」，再扫码登录')
    env = dict(os.environ, PYTHONIOENCODING='utf-8')
    job.log('会弹出一个有头 Chrome，扫码后自动关窗…')
    if FROZEN:
        cmd = [sys.executable, '--login', account]
        cwd = str(BASE)
    else:
        script = LIVE / 'login.py'
        if not script.is_file():
            raise RuntimeError('找不到 login.py')
        cmd = [sys.executable, str(script), '--account', account]
        cwd = str(LIVE)
    proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding='utf-8', errors='replace')
    for line in proc.stdout:
        job.log(line.rstrip())
    code = proc.wait()
    if code == 0 and account == 'compass_1':
        try:
            import compass
            if compass.clear_block('login'):
                job.log('罗盘登录成功：已自动解除今天的封盘')
        except Exception as e:
            job.log(f'解除封盘失败（不影响登录）：{type(e).__name__}: {e}')
    return {'ok': code == 0, 'code': code}

def _rooms_job(job):
    import list_live
    import room_capture
    cfg = ec_config.load()
    accs = cfg.get('compass_accounts') or []
    if not accs:
        raise RuntimeError('配置里没有罗盘登录账号')
    acc = accs[0]
    def _run():
        sess = room_capture._warm_session(cfg, {'key': 'rooms_job', 'compass_key': acc.get('key')}, job.log)
        rooms = []
        for item in cfg.get('stores') or []:
            shop = item.get('compass_shop') or item.get('name')
            try:
                got = list_live.list_store(sess, cfg, item.get('key'), shop)
                job.log(f'{item.get('name')}：{len(got)} 间在播')
                rooms.extend(got)
            except Exception as e:
                job.log(f'{item.get('name')} 刷新失败：{type(e).__name__}: {e}')
                continue
        return {'rooms': rooms}

    return room_capture._compass_call(_run, timeout=240)

class _WatchJob:
    '''给 _collect_job 用的日志适配器：把日志写进值守控制台。'''

    def log(self, text):
        _watch_log(text)


def _watch_copy_line(room_key):
    '''复制文本时现读飞书 ROI。

    飞书那两列是公式，跟着分时消耗/单小时gmv 一直在变。采集那一刻读到的
    2.29/2.95 过十几分钟就可能变成 2.96/2.98；发出去的文本要跟群里看到的
    表对得上，所以流速沿用这一轮截下来的（5分钟消耗×12），ROI 现读。
    '''

    cfg = ec_config.load()
    room = next((r for r in cfg.get('rooms') or []
         if r.get('key') == room_key), None)
    if room is None:
        raise RuntimeError(f'找不到直播间 {room_key}')
    with _WATCH_LOCK:
        item = dict((WATCH.get('latest') or {}).get(room_key) or {})
    if not item:
        raise RuntimeError('这间还没采到，先等一轮')
    values = item.get('values') or {}
    flow = values.get('cost_5min') or (item.get('tip') or {}).get('cost_5min')
    try:
        flow = round(float(str(flow).replace(',', '')) * 12, 2)
    except Exception:
        flow = None
    import run_once
    sheet, note = run_once._sheet_roi(room, datetime.now())
    last = item.get('sheet_roi') or {}
    if last.get('时段') and sheet.get('时段') and last.get('时段') == sheet.get('时段'):
        for key in ('单小时Roi', '单人总roi'):
            if sheet.get(key) is None:
                if last.get(key) is not None:
                    sheet[key] = last[key]
    line = run_once._report_line(flow, sheet.get('单小时Roi'), sheet.get('单人总roi'))
    roi_missing = bool(sheet.get('时段')) and sheet.get('单小时Roi') is None and sheet.get('单人总roi') is None
    return {'line': line, 'roi': sheet, 'note': note, 'roi_missing': roi_missing, 'flow_hour': flow, 'room': room_key, 'room_name': room.get('name') or '', 'at': _now()}

def _feishu_report_status():
    import feishu_report
    st = feishu_report.status()
    with _WATCH_LOCK:
        st['watch_running'] = bool(WATCH['running'])
    return st

def _feishu_report_start_job(job):
    import feishu_report
    with _WATCH_LOCK:
        running = bool(WATCH['running'])
        items = list(WATCH.get('last') or [])
    if not running:
        raise RuntimeError('先启动「直播值守」，飞书报表只发值守采到的数据')
    if not items:
        job.log('值守还没采到第一轮，启动后先等这一轮出数…')
    def snapshot():
        with _WATCH_LOCK:
            return list(WATCH.get('last') or [])

    def watch_running():
        with _WATCH_LOCK:
            return bool(WATCH['running'])

    if not feishu_report.REPORTER.start(snapshot, watch_running):
        raise RuntimeError('飞书报表已经在跑了')
    job.log('飞书报表已启动：每轮发复制文本，整点加发大屏和原飞书表截图')
    return {'ok': True}

def _feishu_report_stop_job(job):
    import feishu_report
    feishu_report.REPORTER.stop_now()
    job.log('飞书报表已停止')
    return {'ok': True}

def _feishu_report_login_job(job):
    import feishu_report
    feishu_report.login(log=job.log)
    return {'ok': True}

def _feishu_report_test_job(job):
    '''给每个配好的群发一条测试消息（群里能看到才算接通）。'''

    import feishu_report
    cfg = feishu_report.load_config()
    sent = []
    for key, mapping in (cfg.get('rooms') or {}).items():
        chat_id = str(mapping.get('chat_id') or '').strip()
        group = str(mapping.get('group') or '').strip()
        if not chat_id:
            job.log(f'{key}：没配群，跳过')
            continue
        room = next((r for r in ec_config.load().get('rooms') or []
             if r.get('key') == key), {})
        name = room.get('sheet_account') or room.get('name') or key
        feishu_report.send_text(chat_id, f'【测试】{name} 的直播数据播报已接入，整点会附原飞书表截图。')
        job.log(f'已发送测试消息：{group or chat_id}')
        sent.append(group or chat_id)
        continue
    return {'ok': True, 'sent': sent}

def _watch_start_job(job, group_key):
    import room_sync
    cfg = ec_config.load()
    rooms = []
    group_name = ''
    groups = cfg.get('groups') or []
    group = None
    if group_key:
        group = next((g for g in groups
             if g.get('key') != group_key
             if str(g.get('name') or '') == group_key), None)
        if group is None:
            raise RuntimeError(f'找不到采集组「{group_key}」，本轮不启动；不会退回全部直播间，请在「设置 → 直播间管理」重选采集组')
    elif groups:
        group = groups[0]
        _watch_log(f'没指定采集组，按配置里的第一个组「{group.get('name') or group.get('key')}」跑')
    if group is not None:
        group_name = str(group.get('name') or '')
        keys = set(group.get('rooms') or [])
        rooms = [r for r in cfg.get('rooms') or [] if r.get('key') in keys]
        if not rooms:
            raise RuntimeError(f'采集组「{group_name or group_key}」里没有可采的直播间')
    else:
        rooms = [r for r in cfg.get('rooms') or []
             if str(r.get('aavid') or '').strip()]
        if rooms:
            _watch_log(f'配置里还没有采集组，本轮按 {len(rooms)} 间已配投放账户的直播间跑（建议先在设置里建组）')
    if not rooms:
        raise RuntimeError('没有可采的直播间：先在「设置」里自动同步或录入，并配投放账户')
    stop = threading.Event()
    with _WATCH_LOCK:
        WATCH.update({'running': True, 'stopping': False, 'stop': stop, 'started': _now(), 'rooms': [r.get('name') for r in rooms], 'logs': [], 'latest': {}})
    try:
        import compass
        compass.STOP_CHECK = _watch_stopping
    except Exception:
        pass
    names = {r.get('key'): r.get('name') or r.get('key') for r in rooms}
    order = [r.get('key') for r in rooms]
    group_name = group_name or '全部直播间'
    skip_note = {}
    with _LIVE_LOCK:
        _LIVE_NOW.clear()
        _NO_SCHEDULE_KEYS.clear()
        _ENDED_RECHECK.clear()
    try:
        import live_gate
        live_gate.clear_cache()
    except Exception:
        pass
    def block_text(items):
        '''把时段列表说成人话：今天排班 06:07-07:07；最多列 3 段。'''

        segs = []
        for b in (items or [])[:3]:
            start, end = int(b[0]) % 1440, int(b[1]) % 1440
            segs.append(f'{start // 60:02d}:{start % 60:02d}-{end // 60:02d}:{end % 60:02d}')
        more = '' if len(items or []) <= 3 else f' 等 {len(items)} 段'
        if segs:
            return '今天排班 ' + '、'.join(segs) + more
        return '排班表里没有时段'

    def note_skip(key, reason):
        '''这间为什么没参与本轮 —— 必须留痕，不能静默少一间。'''

        if skip_note.get(key) == reason:
            return
        skip_note[key] = reason
        _watch_log(f'{names.get(key, key)}：跳过本轮（{reason}）')

    def round_trace(when, plan):
        '''每轮一行：组里共几间、本轮参与几间、谁被跳过及原因。'''

        planned = {k for k, _h in plan}
        skipped = [(names.get(k, k), r) for k, r in skip_note.items()
             if k not in planned]
        line = f'{when:%H:%M} 组「{group_name}」共 {len(rooms)} 间，本轮参与 {len(plan)} 间'
        if skipped:
            line += '；跳过 ' + '、'.join((f'{n}（{r}）' for n, r in skipped))
        _watch_log(line)

    ended_streak = {}
    retry_at = {}
    retry_times = {}
    retry_report = {}
    cap_logged = set()
    def failed_keys(result):
        '''这一轮里「流速没采到 / 截图没截到 / 千川缺数 / 罗盘缺数」的直播间。

        已下播、登录墙不算 —— 那些补采也补不出来。
        '''

        out = []
        for item in (result or {}).get('results') or []:
            key = item.get('room')
            if not key or key not in names:
                continue
            status = item.get('room_status') or ('', '')
            if isinstance(status, (list, tuple)):
                status = status[0] if status else ''
            if str(status) == '已结束' or item.get('fatal'):
                continue
            bad = not item.get('flow_ok')
            if not bad:
                bad = not (item.get('shots') or {})
            if not bad:
                bad = any((str(e).startswith('千川：') for e in item.get('errors') or []))
            if not bad:
                vals = item.get('values') or {}
                bad = any((not str(vals.get(k) or '').strip() for k in ('pay_amount', 'refund_amount', 'refund_rate')))
            if not bad:
                bad = any((str(e).startswith('罗盘') for e in item.get('errors') or []))
            if not bad:
                continue
            out.append(key)
            continue
        return out

    def schedule_retry(result, at):
        '''失败的间约一次自动补采（90 秒后，数据晚到时正好补上）；采到的清零。

        每次失败都把「具体原因 + 第几次自动补采」写进值守日志；同一间
        连续失败到上限（2 次）后只记一条「已停止自动补采」，不再反复刷。
        '''

        bad = set(failed_keys(result))
        by_key = {it.get('room'): it for it in (result or {}).get('results') or []}
        for item in (result or {}).get('results') or []:
            key = item.get('room')
            if not key:
                continue
            if key not in bad:
                retry_at.pop(key, None)
                retry_times.pop(key, None)
                retry_report.pop(key, None)
                cap_logged.discard(key)
        for key in bad:
            item = by_key.get(key) or {}
            if item.get('report_tick') is not None:
                retry_report[key] = {'tick': int(item['report_tick']), 'at': str(item.get('report_at') or '')}
            if key in retry_at:
                continue
            name = names.get(key, key)
            reason = _item_fail_reason(by_key.get(key))
            tried = retry_times.get(key, 0)
            if tried >= 2:
                if key not in cap_logged:
                    cap_logged.add(key)
                    _watch_log(f'[补采] {name}：连续自动补采 {tried} 次仍失败（{reason}），已达上限，停止自动补采')
                continue
            retry_at[key] = at + timedelta(seconds=90)
            _watch_log(f'[补采] {name}：本轮失败（{reason}），第 {tried + 1} 次自动补采约 90 秒后（上限 2 次）')

    def merge_latest(result):
        '''每间直播间各自到点，把每间的最新一轮合并起来给界面看。

        以前是「这一轮采了谁就只显示谁」，两间错峰时面板永远只剩最后那间。
        '''

        for item in (result or {}).get('results') or []:
            key = item.get('room') or item.get('room_name')
            status = item.get('room_status') or ('', '')
            if isinstance(status, (list, tuple)):
                status = status[0] if status else ''
            if str(status) == '已结束':
                ended_streak[key] = ended_streak.get(key, 0) + 1
            else:
                if not status:
                    continue
                ended_streak[key] = 0
        _watch_merge(result, order)

    def shift_end_pending(blocks_now, done_now):
        '''班次收尾那一拍快到了/刚过点却还没采到 → 不允许结束值守。

        只拦 20 分钟内的收尾拍：白天排班还在、所有间都下播了也要能正常结束。
        收尾拍 = 今天最后一拍（如 23:37-24:07 的 24:07），或昨天跨 24:00
        那段在今天凌晨的结束点（00:07）。
        '''

        now = datetime.now()
        base = now.replace(hour=0, minute=0, second=0, microsecond=0)
        for room in rooms:
            key = room.get('key')
            bl = (blocks_now or {}).get(key) or []
            for block in bl:
                if len(block) < 2 or int(block[1]) <= int(block[0]):
                    continue
                t = int(block[1])
                if not room_sync.is_shift_end(bl, t):
                    continue
                at = base + timedelta(minutes=t)
                if now - timedelta(minutes=2) <= at:
                    if not at <= now + timedelta(minutes=20):
                        continue
                if (done_now or {}).get(key) != f'{at.date()}-{t}':
                    return True
        return False

    def schedule_pending(blocks_now, done_now):
        '''今天排班里还有没到的时间点 → 不许「自动结束」。

        用户口径：表里有今天的排班就得一直值守。以前结束判断只看接口的
        「已结束」，把排班改成今天的之后接口还挂着上一场，连续两轮就判
        「所有直播间已下播」直接退出（2026-11-19 15:38）。现在只要今天
        还有没采到的时点，就不结束。
        '''

        now = datetime.now()
        minute = now.hour * 60 + now.minute + now.second / 60
        base = now.replace(hour=0, minute=0, second=0, microsecond=0)
        for room in rooms:
            key = room.get('key')
            for block in (blocks_now or {}).get(key) or []:
                try:
                    end = int(block[1])
                except (TypeError, ValueError, IndexError):
                    continue
                if end <= minute + 2:
                    continue
                at = base + timedelta(minutes=end)
                if (done_now or {}).get(key) == f'{at.date()}-{end}':
                    continue
                return True
        return False

    def all_ended(blocks_now, done_now):
        '''每间连续两轮都是「已结束」才算整场下播。

        只认一轮容易误停：千川大屏换场次有延迟，新一场刚开播时
        大屏可能还挂着上一场的「已结束」。没采到状态的房间不算下播。

        收尾那一拍没采到也不算结束 —— 用户口径：最后一个时间点采完、
        收尾直投填完才算完（见 shift_end_pending）。今天排班还有没到
        的时点同样不结束（见 schedule_pending）。
        '''

        if shift_end_pending(blocks_now, done_now):
            return False
        if schedule_pending(blocks_now, done_now):
            return False
        return bool(rooms) and all((ended_streak.get(r.get('key'), 0) >= 2 for r in rooms))

    def load_blocks(current, force=False):
        '''读排班表；60 秒内复用上一次结果，过期自动重读（改排班不重启也生效）。

        force=True 表示「这一轮采集前必须按表里的最新内容走」：用户刚把
        排班改成今天的行，60 秒缓存会让改表后的第一轮还在用旧表，把整组
        判成没排班、直接结束值守（2026-11-19 15:38 就是这么停的）。

        缓存按「本轮房间集合」隔离：换了采集组/房间集合就立刻重读，
        否则会拿上一轮那套（甚至别的组的）排班套到这一轮上 —— 2026-11-08
        22:08 那轮 14 间里 11 间没有排班、被当成「先送在播闸门」，就是从
        这里串进去的。
        '''

        sig = tuple(sorted((str(r.get('key') or '') for r in rooms)))
        with _BLOCKS_LOCK:
            tried = _BLOCKS_CACHE['tried']
            if not force and tried is not None:
                if _BLOCKS_CACHE['keys'] == sig and (current - tried).total_seconds() < _BLOCKS_TTL:
                    return _BLOCKS_CACHE['blocks']
        try:
            blocks = room_sync.room_schedule(rooms, current, log=_watch_log)
        except Exception as e:
            _watch_log(f'读表格排班失败：{type(e).__name__}: {e}')
            blocks = None
        with _BLOCKS_LOCK:
            gap = '' if tried is None else f'，距上次 {(current - tried).total_seconds():.0f} 秒'
            _BLOCKS_CACHE['tried'] = current
            _BLOCKS_CACHE['blocks'] = blocks
            _BLOCKS_CACHE['url'] = str(ConfigManager().get('feishu_url', '') or '')
            _BLOCKS_CACHE['keys'] = sig
        if blocks is None:
            _watch_log(f'{current:%H:%M} 排班重读{gap}：没读到，本轮只按本组 {len(rooms)} 间采（不扩到全部直播间）')
            return blocks
        _watch_log(f'{current:%H:%M} 排班已刷新{gap}：{len(blocks)} 间（来源 {_BLOCKS_CACHE['url'] or 'DOC1'}）')
        return blocks

    def loop():
        import collect
        adapter = _WatchJob()
        done = {}
        blocks = None
        warned = set()
        caught_up = False
        def final_switch_of(key, tick):
            '''末拍不是换播点：给收尾主播补一条直投回填用的 switch 描述。'''

            anchor = room_sync.final_anchor((blocks or {}).get(key) or [], tick)
            if not anchor:
                return
            return {'prev_anchor': anchor, 'next_anchor': '', 'prev_text': ''}

        def wait_next(wait):
            '''到下一轮之前先醒一次：有自动补采排队时别被整轮等待压住。'''

            if retry_at:
                wait = min(wait, max(1, (min(retry_at.values()) - datetime.now()).total_seconds()))
            return stop.wait(wait)

        try:
            while not stop.is_set():
                now = datetime.now()
                retry_due = [k for k, at_r in retry_at.items() if at_r <= now]
                if retry_due:
                    for k in retry_due:
                        retry_at.pop(k, None)
                        retry_times[k] = retry_times.get(k, 0) + 1
                    plan = [(k, False) for k in retry_due if k in names]
                    if plan:
                        _watch_log(f'{now:%H:%M} 自动补采 {len(plan)} 间：' + '、'.join((names.get(k, k) for k, _h in plan)))
                        result = _collect_job(adapter, plan, material=False, retry_report={k: retry_report[k] for k in retry_due
                             if k in retry_report})
                        merge_latest(result)
                        schedule_retry(result, datetime.now())
                        if all_ended(blocks, done):
                            _watch_log('所有直播间已下播（连续两轮「已结束」），值守自动结束')
                            break
                blocks = load_blocks(now, force=not caught_up)
                if blocks:
                    with _LIVE_LOCK:
                        repaired = [k for k in list(_NO_SCHEDULE_KEYS)
                             if blocks.get(k)]
                        for k in repaired:
                            _NO_SCHEDULE_KEYS.discard(k)
                    for k in repaired:
                        _watch_log(f'{names.get(k, k)}：排班表已补上今天的时段（{block_text(blocks[k])}），恢复写表')
                if blocks is None:
                    hourly = now.minute < 15
                    plan = [(r['key'], hourly) for r in rooms]
                    _watch_log(f'{now:%H:%M} 读不到排班，只按本组 {len(plan)} 间采' + ('（整点轮）' if hourly else ''))
                    result = _collect_job(adapter, plan)
                    merge_latest(result)
                    schedule_retry(result, datetime.now())
                    cleanup_screenshots(SCREENSHOT_KEEP_DAYS, log=_watch_log)
                    if all_ended(blocks, done):
                        _watch_log('所有直播间已下播（连续两轮「已结束」），值守自动结束')
                        break
                    base = now.replace(second=0, microsecond=0)
                    nxt = base + timedelta(minutes=15 - base.minute % 15)
                    if nxt <= now:
                        nxt += timedelta(minutes=15)
                    wait = min(300, max(30, (nxt - now).total_seconds()))
                    _watch_log(f'下一轮 {nxt:%H:%M}（约 {wait / 60:.0f} 分钟后）')
                    if wait_next(wait):
                        break
                if not caught_up:
                    caught_up = True
                    minute = now.hour * 60 + now.minute + now.second / 60
                    active = []
                    for room in rooms:
                        key = room['key']
                        room_blocks = blocks.get(key) or []
                        ev = _live_state(key)
                        is_live = ev.get('state') == 'live'
                        ended_today = ev.get('state') == 'ended'
                        _tick, _h, _lb = room_sync.next_tick(room_blocks, minute)
                        if room_blocks:
                            if _tick is not None:
                                if _tick - minute <= 2 and room_sync.is_session_start(room_blocks, _tick):
                                    note_skip(key, f'{_tick // 60:02d}:{_tick % 60:02d} 刚开播，取样格还在开播前，启动补采跳过')
                                    continue
                        if any((b[0] <= minute < b[1] for b in room_blocks)):
                            active.append(key)
                            continue
                        if is_live:
                            with _LIVE_LOCK:
                                _NO_SCHEDULE_KEYS.add(key)
                            _watch_log(f'{names.get(key, key)}：接口确认在播（场次 {ev.get('room_id') or '-'}，开播 {ev.get('live_start_time') or '-'}），但今天排班没有对应时段（no_schedule_segment）→ 照常采数，本轮不写表，请补排班')
                            active.append(key)
                            continue
                        if room_blocks:
                            note_skip(key, '当前不在有效时段（%s）' % block_text(room_blocks))
                            continue
                        if ended_today:
                            note_skip(key, f'排班无今天时段，接口确认已结束（场次 {ev.get('room_id') or '-'}）')
                            continue
                        with _LIVE_LOCK:
                            _NO_SCHEDULE_KEYS.add(key)
                        _watch_log(f'{names.get(key, key)}：排班没有今天时段，先进本轮在播闸门判定（在播则标 no_schedule_segment 照采、不写表）')
                        active.append(key)
                        continue
                    if active:
                        plan = []
                        plan_ticks = {}
                        for key in active:
                            if key in _NO_SCHEDULE_KEYS:
                                plan.append((key, False))
                                continue
                            _tick, is_hourly, _lb = room_sync.next_tick(blocks.get(key) or [], minute)
                            near = _tick is not None and _tick - minute <= 2
                            plan.append((key, bool(is_hourly and near)))
                            if _tick is not None:
                                plan_ticks[key] = _tick
                        round_trace(now, plan)
                        _watch_log('启动补采 %d 间：%s' % (len(plan), '、'.join((names.get(k, k) for k, _h in plan))))
                        switch_map = {}
                        for key, _h in plan:
                            t = plan_ticks.get(key)
                            if t is None:
                                continue
                            sw = room_sync.switch_at(blocks.get(key) or [], t)
                            if sw:
                                switch_map[key] = sw
                        result = _collect_job(adapter, plan, plan_ticks=plan_ticks, switch_keys=set(switch_map))
                        merge_latest(result)
                        schedule_retry(result, datetime.now())
                        cleanup_screenshots(SCREENSHOT_KEEP_DAYS, log=_watch_log)
                        if all_ended(blocks, done):
                            _watch_log('所有直播间已下播（连续两轮「已结束」），值守自动结束')
                            break
                        for key, _h in plan:
                            tick, _hr, _lb = room_sync.next_tick(blocks.get(key) or [], minute)
                            if tick is not None:
                                at = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(minutes=tick)
                                if tick < minute - 3:
                                    at += timedelta(days=1)
                                if at <= now + timedelta(seconds=2):
                                    done[key] = f'{at.date()}-{tick}'
                                    switch = room_sync.switch_at(blocks.get(key) or [], tick)
                                    if switch:
                                        try:
                                            _switch_fill_job(adapter, key, tick, switch)
                                        except Exception as e:
                                            _watch_log(f'{names.get(key, key)}：换播回填出错 {type(e).__name__}: {e}')
                                            continue
                    continue
                def due_rooms(current):
                    '''这一秒到点的直播间 + 最近的下一个时间点（含整点标记）。

                    每间按自己时段的起点错峰：表里 6:07 的时段就是
                    6:07/6:22/6:37/6:52，不等整刻。
                    '''

                    out, cands = [], []
                    minute = current.hour * 60 + current.minute + current.second / 60
                    def at_of(tick):
                        at = current.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(minutes=tick)
                        if tick < minute - 3:
                            at += timedelta(days=1)
                        return at

                    for room in rooms:
                        key = room['key']
                        room_blocks = blocks.get(key) or []
                        ev = _live_state(key)
                        is_live = ev.get('state') == 'live'
                        if not room_blocks:
                            if ev.get('state') == 'ended':
                                if key not in warned:
                                    warned.add(key)
                                    _watch_log(f'{names.get(key, key)}：表里没有对应时段、接口确认已结束（场次 {ev.get('room_id') or '-'}），这间本轮不采')
                                now_ts = time.time()
                                if now_ts - float(_ENDED_RECHECK.get(key) or 0) < _ENDED_RECHECK_TTL:
                                    continue
                                with _LIVE_LOCK:
                                    _LIVE_NOW.pop(key, None)
                                _ENDED_RECHECK[key] = now_ts
                                _watch_log(f'{names.get(key, key)}：已结束超过 {_ENDED_RECHECK_TTL // 60} 分钟，复查一次在播状态（重开则按网格照采）')
                            with _LIVE_LOCK:
                                if key not in _NO_SCHEDULE_KEYS:
                                    _NO_SCHEDULE_KEYS.add(key)
                                    _watch_log(f'{names.get(key, key)}：排班没有今天时段（接口{'确认在播' if is_live else '确认中'}），标 no_schedule_segment → 按 15 分钟网格照采，写表留空并提示补排班')
                            tick = int((minute // 15 + 1) * 15) % 1440
                            hourly = tick % 60 == 0
                            label = '网格拍'
                        else:
                            tick, hourly, label = room_sync.next_tick(room_blocks, minute)
                        if tick is None:
                            note_skip(key, '今天排班里没有可采的时点（%s）' % block_text(blocks.get(key) or []))
                            continue
                        at = at_of(tick)
                        mark = f'{at.date()}-{tick}'
                        if done.get(key) == mark:
                            if room_blocks:
                                tick, hourly, label = room_sync.next_tick(room_blocks, minute + 2.1)
                                if tick is None:
                                    note_skip(key, '这一间今天的排班已经采完')
                                    continue
                            tick = int((minute + 2.1) // 15 + 1) * 15 % 1440
                            hourly = tick % 60 == 0
                            label = '网格拍'
                            at = at_of(tick)
                            mark = f'{at.date()}-{tick}'
                        if room_blocks and room_sync.is_shift_end(room_blocks, tick):
                            hourly = True
                        if at <= current + timedelta(seconds=2):
                            if room_blocks and room_sync.is_session_start(room_blocks, tick):
                                _watch_log(f'{now:%H:%M} {names.get(key, key)}：{tick // 60:02d}:{tick % 60:02d} 刚开播，取样格还在开播前，这一拍不采')
                                done[key] = mark
                                nxt = room_sync.next_tick(room_blocks, tick + 2.1)
                                if nxt and nxt[0] is not None:
                                    _at = at_of(nxt[0])
                                    cands.append((_at, key, nxt[1], nxt[2], f'{_at.date()}-{nxt[0]}', nxt[0]))
                                continue
                            if not hourly:
                                nxt_hour = room_sync.next_block_start(blocks.get(key) or [], minute)
                                if nxt_hour is not None:
                                    if nxt_hour - minute <= 6:
                                        nxt = room_sync.next_tick(room_blocks, tick + 2.1) if room_blocks else None
                                        if nxt:
                                            if nxt[0] is not None:
                                                _at = at_of(nxt[0])
                                                if _at.date() == current.date():
                                                    _watch_log(f'{now:%H:%M} {names.get(key, key)}：快到整点 {nxt_hour // 60:02d}:{nxt_hour % 60:02d}，这一拍跳过')
                                                    done[key] = mark
                                                    cands.append((_at, key, nxt[1], nxt[2], f'{_at.date()}-{nxt[0]}', nxt[0]))
                                                    continue
                            out.append((key, hourly, label, mark, tick))
                        cands.append((at, key, hourly, label, mark, tick))
                        continue
                    future = [c for c in cands
                         if c[0] > current + timedelta(seconds=2)]
                    pick = min(future, key=(lambda c: c[0])) if future else min(cands, key=(lambda c: c[0])) if cands else None
                    nearest = pick[0] if pick else None
                    near = [c for c in cands
                         if pick
                         if c[0] == pick[0]
                         if c[0] > current + timedelta(seconds=2)]
                    nearest_hourly = bool(pick and (pick[2] or any((c[2] for c in near))))
                    upcoming = near if any((c[2] for c in near)) else []
                    return out, nearest, upcoming, nearest_hourly

                due, nearest, upcoming, nearest_hourly = due_rooms(now)
                if not due:
                    if upcoming and nearest is not None:
                        if 0 < (nearest - now).total_seconds() <= 180:
                            fresh = load_blocks(datetime.now(), force=True)
                            if fresh is not None:
                                blocks = fresh
                                due, nearest, upcoming, nearest_hourly = due_rooms(datetime.now())
                if not due:
                    if upcoming:
                        lead = (nearest - now).total_seconds()
                        if 0 < lead <= 180:
                            items = [(k, bool(_h)) for _a, k, _h, _l, _m, _t in upcoming]
                            items.sort(key=(lambda it: 0 if it[1] else 1))
                            warm = [k for k, h in items if h] or [items[0][0]]
                            parts = [names.get(k, k) + ('（整点）' if _h else '') for _a, k, _h, _l, _m, _t in upcoming]
                            switch_map = {}
                            for _a, k, _h, _l, _m, t in upcoming:
                                sw = room_sync.switch_at(blocks.get(k) or [], t)
                                if sw:
                                    switch_map[k] = sw
                            _watch_log(f'{now:%H:%M} 快整点 {nearest:%H:%M:%S}，提前开大屏：' + '、'.join(parts))
                            keep = {k for _a, k, _h, _l, _m, t in upcoming
                                 if room_sync.is_shift_end(blocks.get(k) or [], t)}
                            result = _collect_job(adapter, items, arm_at=nearest, wait_fn=stop.wait, plan_ticks={k: _t for _a, k, _h, _l, _m, _t in upcoming}, prewarm_keys=warm, switch_keys=set(switch_map), keep_keys=keep)
                            merge_latest(result)
                            schedule_retry(result, datetime.now())
                            cleanup_screenshots(SCREENSHOT_KEEP_DAYS, log=_watch_log)
                            for _a, k, _h, _l, mark, tick in upcoming:
                                done[k] = mark
                                switch = room_sync.switch_at(blocks.get(k) or [], tick)
                                if not switch:
                                    switch = final_switch_of(k, tick)
                                    if not switch:
                                        continue
                                    try:
                                        _switch_direct_fill(adapter, k, tick, switch)
                                    except Exception as e:
                                        _watch_log(f'{names.get(k, k)}：末拍直投回填出错 {type(e).__name__}: {e}')
                                    continue
                                try:
                                    _switch_fill_job(adapter, k, tick, switch)
                                except Exception as e:
                                    _watch_log(f'{names.get(k, k)}：换播回填出错 {type(e).__name__}: {e}')
                                    continue
                            if all_ended(blocks, done):
                                _watch_log('所有直播间已下播（连续两轮「已结束」），值守自动结束')
                                break
                        if stop.is_set():
                            break
                        after = datetime.now()
                        due, nearest, upcoming, nearest_hourly = due_rooms(after)
                        if nearest is not None and nearest < after:
                            nearest = after
                if due:
                    due.sort(key=(lambda item: 0 if item[1] else 1))
                    parts = [names.get(k, k) + ('（整点）' if h else '') for k, h, _l, _m, _t in due]
                    round_trace(now, [(k, h) for k, h, _l, _m, _t in due])
                    _watch_log(f'{now:%H:%M} 按表采 {len(due)} 间：' + '、'.join(parts))
                    switch_map = {}
                    for k, _h, _l, _m, t in due:
                        sw = room_sync.switch_at(blocks.get(k) or [], t)
                        if sw:
                            switch_map[k] = sw
                    keep = {k for k, _h, _l, _m, t in due
                         if room_sync.is_shift_end(blocks.get(k) or [], t)}
                    result = _collect_job(adapter, [(k, h) for k, h, _l, _m, _t in due], plan_ticks={k: _t for k, _h, _l, _m, _t in due}, switch_keys=set(switch_map), keep_keys=keep)
                    merge_latest(result)
                    schedule_retry(result, datetime.now())
                    cleanup_screenshots(SCREENSHOT_KEEP_DAYS, log=_watch_log)
                    for key, _h, _l, mark, _t in due:
                        done[key] = mark
                    for key, _h, _l, _m, tick in due:
                        switch = room_sync.switch_at(blocks.get(key) or [], tick)
                        if not switch:
                            switch = final_switch_of(key, tick)
                            if not switch:
                                continue
                            try:
                                _switch_direct_fill(adapter, key, tick, switch)
                            except Exception as e:
                                _watch_log(f'{names.get(key, key)}：末拍直投回填出错 {type(e).__name__}: {e}')
                            continue
                        try:
                            _switch_fill_job(adapter, key, tick, switch)
                        except collect.StopCycle as e:
                            msg = f'值守被登录态中断：{e}'
                            _watch_log(msg)
                            try:
                                try:
                                    out = collect.OUT
                                    out.mkdir(parents=True, exist_ok=True)
                                    (out / 'ALERT.txt').write_text(f'{datetime.now():%Y-%m-%d %H:%M:%S} {msg}\n', encoding='utf-8')
                                except Exception as e:
                                    _watch_log(f'{names.get(key, key)}：换播回填出错 {type(e).__name__}: {e}')
                                    continue
                            except Exception:
                                pass
                        except Exception as e:
                            if stop.is_set():
                                tb = traceback.format_exc().strip().splitlines()
                                where = tb[-2].strip() if len(tb) >= 2 else ''
                                _watch_log(f'值守已中止：{type(e).__name__}: {e}' + (f' @ {where}' if where else ''))
                            else:
                                _watch_log(f'值守异常停止：{type(e).__name__}: {e}')
                            break
                    if all_ended(blocks, done):
                        _watch_log('所有直播间已下播（连续两轮「已结束」），值守自动结束')
                        break
                    after = datetime.now()
                    due, nearest, upcoming, nearest_hourly = due_rooms(after)
                    if nearest is not None and nearest < after:
                        nearest = after
                if nearest is None:
                    fresh = load_blocks(datetime.now(), force=True)
                    if fresh is not None:
                        blocks = fresh
                        now2 = datetime.now()
                        due, nearest, upcoming, nearest_hourly = due_rooms(now2)
                        if nearest is not None:
                            _watch_log(f'{now2:%H:%M} 排班补上了，下一轮 {nearest:%H:%M}')
                if nearest is None and not due:
                    _watch_log(f'{now:%H:%M} 表格里没有排班了，90 秒后再看')
                    wait = 90
                elif nearest is None:
                    wait = 2
                else:
                    wait = min(300, max(10, (nearest - datetime.now()).total_seconds()))
                    if nearest_hourly:
                        wait = min(wait, max(10, (nearest - datetime.now()).total_seconds() - 180))
                    if wait >= 60:
                        left = max(1, int((nearest - datetime.now()).total_seconds() // 60))
                        _watch_log(f'下一轮 {nearest:%H:%M}（{left} 分钟后）' + ('·整点' if nearest_hourly else ''))
                if wait_next(wait):
                    break
        except collect.StopCycle as e:
            msg = f'值守被登录态中断：{e}'
            _watch_log(msg)
            try:
                out = collect.OUT
                out.mkdir(parents=True, exist_ok=True)
                (out / 'ALERT.txt').write_text(f'{datetime.now():%Y-%m-%d %H:%M:%S} {msg}\n', encoding='utf-8')
            except Exception:
                pass
        except Exception as e:
            if stop.is_set():
                tb = traceback.format_exc().strip().splitlines()
                where = tb[-2].strip() if len(tb) >= 2 else ''
                _watch_log(f'值守已中止：{type(e).__name__}: {e}' + (f' @ {where}' if where else ''))
            else:
                _watch_log(f'值守异常停止：{type(e).__name__}: {e}')
        with _WATCH_LOCK:
            WATCH['running'] = False
            WATCH['stopping'] = False
        try:
            import compass
            compass.STOP_CHECK = None
        except Exception:
            pass
        try:
            import browser_pool
            import room_capture
            room_capture.close_warm()
            browser_pool.close_all()
        except Exception:
            pass
        _watch_log('值守已停止')

    thread = threading.Thread(target=loop, daemon=True)
    thread.start()
    with _WATCH_LOCK:
        WATCH['thread'] = thread
    job.log(f'值守已开始：{len(rooms)} 间（按表里每间自己的时段错峰）')
    return {'ok': True, 'rooms': len(rooms)}

def _watch_stopping():
    '''值守是否已收到停止指令（采集侧在落库/推飞书前用它兜底）。'''

    with _WATCH_LOCK:
        return bool(WATCH.get('stopping'))

def _watch_stop():
    '''置停止标志；真正的中止由采集侧检查点完成。

    旧实现还会关浏览器，但 close_all() 要拿浏览器池的锁，而锁正被采集中
    的那一轮占着 —— 结果停一次要卡 60 秒，日志还每轮刷一行「收到停止
    指令」。现在只置标志并打一次日志：
      · 罗盘切店/逐间采集/千川并发的长循环每秒检查一次（compass.STOP_CHECK）；
      · 本轮剩下的落库/飞书由 _collect_job 里的 _watch_stopping() 拦住；
      · 浏览器等值守循环退出后在 finally 里统一关。
    '''

    with _WATCH_LOCK:
        stop = WATCH.get('stop')
        running = bool(WATCH.get('running'))
        already = bool(WATCH.get('stopping'))
        if running and not already:
            WATCH['stopping'] = True
    if stop is not None:
        stop.set()
    if not running or already:
        return {'ok': True, 'stopping': True}
    _watch_log('收到停止指令…（等当前页面操作收尾，本轮不再落库/推飞书）')
    try:
        import events
        events.record('watch_stop', action='stop', note='收到停止指令：中止采集，本轮不落库、不推飞书')
    except Exception:
        pass
    return {'ok': True, 'stopping': True}

def _bootstrap():
    cfgm = ConfigManager()
    try:
        live_cfg = ec_config.load()
    except Exception:
        live_cfg = {}
    fz_accounts, fz_updated = _fangzhou_accounts()
    if fz_accounts:
        accounts = [{'name': a['name'], 'id': a['id'], 'index': i} for i, a in enumerate(fz_accounts)]
        accounts_source = 'fangzhou'
    else:
        accounts = [{'name': a.get('name', ''), 'id': str(a.get('advertiser_id') or ''), 'index': i} for i, a in enumerate(cfgm.accounts)]
        accounts_source = 'local'
    acc_name = _current_account_name(cfgm)
    dm = DataManager()
    try:
        recs = dm.get_all_records()
    except Exception:
        recs = []
    today = datetime.now().strftime('%Y-%m-%d')
    today_recs = [r for r in recs if str(r.get('collect_time', '')).startswith(today)]
    latest = recs[0] if recs else {}
    d = shot_dir_of(acc_name)
    shots = {}
    for tag in ('千川', '罗盘', '素材表现', '提示框'):
        files = sorted(d.glob(f'*_{tag}.png'), key=(lambda p: p.stat().st_mtime), reverse=True)
        if files:
            shots[tag] = media_url(files[0])
    _, rooms = _config_view()
    with _WATCH_LOCK:
        watch = {'running': WATCH['running'], 'logs': WATCH['logs'][-80:], 'started': WATCH['started'], 'rooms': WATCH['rooms']}
    return {'version': '2.9.9', 'app_dir': str(get_app_dir()), 'accounts': accounts, 'accounts_source': accounts_source, 'accounts_updated': fz_updated, 'current_account': acc_name, 'rooms': rooms, 'shots': shots, 'today_count': len(today_recs), 'latest_cost': str(latest.get('cost') or ''), 'records_total': len(recs), 'watch': watch, 'groups': [{'key': g.get('key'), 'name': g.get('name'), 'rooms': g.get('rooms') or [], 'sheet_account': g.get('sheet_account') or ''} for g in live_cfg.get('groups') or []], 'stores': [{'key': s.get('key'), 'name': s.get('name')} for s in live_cfg.get('stores') or []], 'talent_accounts': _talent_accounts(), 'feishu_url': str(cfgm.get('feishu_url', '') or ''), 'schedule_url': str(cfgm.get('schedule_url', '') or ''), 'feishu_ready': bool(cfgm.get('feishu_app_id') and cfgm.get('feishu_app_secret')), 'qc_token_ready': bool(str(cfgm.get('qianchuan_token', '') or '').strip())}

_DASH_CACHE = {'at': 0.0, 'data': None}
_ROOM_SEG_CACHE = {}
DASH_SHEET_HEADERS = ['直播间', '日期', '主播', '时段起止', '目标gmv', '实时完成率', '分时消耗', '单小时gmv', '单小时roi', '单人总roi', '单人总gmv', '整体roi', '当前退货率', '小时退货率', '总销售额', '总消耗', '千川智能优惠券', '平台补贴金额', '百应大屏GMV', '直投消耗', '直投智能优惠券', '用户实际支付金额', '直投roi', '单主播直投消耗', '主播直投成交gmv', '单主播直投roi']

def _dash_col(headers, *names):
    for name in names:
        for i, h in enumerate(headers):
            if str(h or '').strip() != name:
                continue
            return i
    for name in names:
        for i, h in enumerate(headers):
            if not name:
                continue
            if name not in str(h or ''):
                continue
            return i
    return -1

def _dash_span(text):
    '''「9:00-10:00」「10:07-10:37」→ (开始分钟, 结束分钟)，跨零点自动折回。'''

    import re
    m = re.search('(\\d{1,2})[:：](\\d{1,2})\\s*[-~至]\\s*(\\d{1,2})[:：](\\d{1,2})', str(text or ''))
    if not m:
        return
    sh, sm, eh, em = (int(v) for v in m.groups())
    start, end = sh * 60 + sm, eh * 60 + em
    if end <= start:
        end += 1440
    return start, end

def _dash_week(text):
    """日期文本 → (YYYY-MM-DD, 周x)；认不出返回 ('', '')。"""

    s = str(text or '').strip()
    for fmt in ('%Y-%m-%d', '%Y/%m/%d', '%Y.%m.%d', '%Y年%m月%d日'):
        try:
            d = datetime.strptime(s, fmt)
            break
        except ValueError:
            d = None
            continue
    if d is None:
        return ('', '')
    return d.strftime('%Y-%m-%d'), '周' + '一二三四五六日'[d.weekday()]

def _now_text():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')

DASH_COL_ALIASES = {'主播': ('主播',), '目标gmv': ('目标gmv',), '实时完成率': ('实时完成率',), '时间': ('时间',), '该小时投放金额': ('该小时投放金额', '分时消耗'), '单小时gmv': ('单小时gmv',), '单小时Roi': ('单小时Roi', '单小时roi'), '单人总roi': ('单人总roi',), '单人总gmv': ('单人总gmv',), '整体roi': ('整体roi',), '累计退货率': ('累计退货率', '当前退货率'), '小时退货率': ('小时退货率', '小时退回率'), '总销售额': ('总销售额（加智能优惠券金额）', '总销售额'), '总消耗': ('总消耗',), '智能优惠券': ('智能优惠券', '千川智能优惠卷', '千川智能优惠券'), '平台补贴': ('平台补贴金额', '补贴'), '百应大屏gmv': ('百应大屏GMV', '百应大屏gmv', '大屏GMV', '大屏gmv'), '直投消耗': ('直投消耗',), '直投整体GMV': ('直投整体GMV',), '单主播直投消耗': ('单主播直投消耗',), '单主播直投成交gmv': ('单主播直投成交gmv',), '单主播直投roi': ('单主播直投roi',)}
DASH_RATIO_KEYS = ('实时完成率', '累计退货率', '小时退货率')

def _dash_num(value):
    if isinstance(value, bool):
        return
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value or '').strip().replace(',', '').replace('万', '')
    try:
        if s:
            return float(s)
    except ValueError:
        return

def _feishu_room_segments(room, today):
    '''读共用飞书分时表里这间今天的分时数据（原样搬，不自己算）。

    返回 None 表示「没有飞书工作表 / 读不了」→ 退回导入的排班；
    返回 [] 表示表里有这间、但今天没数据 → 看板不显示这一间。
    '''

    import link_reader
    import today_table
    from config_manager import ConfigManager
    sheet_name = str(room.get('sheet_account') or '').strip()
    if not sheet_name:
        return
    url = str(room.get('sheet_url') or '').strip() or str(ConfigManager().get('feishu_url', '') or '').strip()
    if not url:
        return
    client = today_table._client()
    token = client.resolve_spreadsheet_token(url)
    sheet = link_reader.match_sheet(client.list_sheets(token), sheet_name)
    if not sheet:
        return
    grid = client.read_values(token, sheet['id'], 'A1:AZ300') or []
    head_idx = -1
    for i, row in enumerate(grid[:12]):
        texts = [str(x or '').strip() for x in row]
        if '时间' not in texts:
            continue
        if '主播' not in texts:
            continue
        head_idx = i
        break
    if head_idx < 0:
        return
    heads = [str(h or '').strip() for h in grid[head_idx]]
    def col(key):
        for alias in DASH_COL_ALIASES.get(key, (key,)):
            for i, h in enumerate(heads):
                if h != alias:
                    continue
                return i
        return -1

    cols = {k: col(k) for k in DASH_COL_ALIASES}
    i_date = next((i for i, h in enumerate(heads) if '日期' in h), 0)
    i_time = cols['时间']
    if i_time < 0:
        return
    _, week = _dash_week(today.isoformat())
    base = datetime.combine(today, datetime.min.time())
    out, cur_day, last_anchor, last_target = [], None, '', None
    for row in grid[head_idx + 1:]:
        got = today_table._cell_date(row[i_date] if i_date < len(row) else None)
        if got:
            if cur_day and got != cur_day:
                last_anchor, last_target = '', None
            cur_day = got
        if cur_day != today:
            continue
        anchor = str(row[cols['主播']] or '').strip() if 0 <= cols['主播'] < len(row) else ''
        if anchor.lower() in ('none', 'nan'):
            anchor = ''
        if anchor:
            last_anchor = anchor
        else:
            anchor = last_anchor
        target = _dash_num(row[cols['目标gmv']]) if 0 <= cols['目标gmv'] < len(row) else None
        if target is not None:
            last_target = target
        span = str(row[i_time] or '').strip()
        parsed = _dash_span(span)
        if not span or parsed is None or not anchor:
            continue
        start, end = parsed
        if start >= 1440:
            continue
        cells = {}
        for key in DASH_COL_ALIASES:
            i = cols.get(key, -1)
            v = row[i] if 0 <= i < len(row) else None
            if key == '主播':
                cells[key] = anchor
            elif key == '时间':
                cells[key] = span
            elif key in ('目标gmv',):
                cells[key] = round((last_target or 0) / 10000, 4) if last_target else ''
            else:
                n = _dash_num(v)
                if n is None:
                    cells[key] = ''
                elif key in DASH_RATIO_KEYS and abs(n) <= 1.5:
                    cells[key] = round(n * 100, 4)
                else:
                    cells[key] = round(n, 4)
        cost_v = cells.get('该小时投放金额') or 0.0
        gmv_v = cells.get('单小时gmv') or 0.0
        coupon_v = cells.get('智能优惠券') or 0.0
        subsidy_v = cells.get('平台补贴') or 0.0
        refund_v = cells.get('小时退货率')
        cells = {'直播间': room.get('name') or sheet_name, '日期': today.isoformat(), '主播': anchor, '目标gmv': round((last_target or 0) / 10000, 4) if last_target else '', '实时完成率': cells.get('实时完成率', ''), '时段起止': span, '分时消耗': cells.get('该小时投放金额', ''), '单小时gmv': cells.get('单小时gmv', ''), '单小时roi': cells.get('单小时Roi', ''), '单人总roi': cells.get('单人总roi', ''), '单人总gmv': cells.get('单人总gmv', ''), '整体roi': cells.get('整体roi', ''), '当前退货率': cells.get('累计退货率', ''), '小时退货率': cells.get('小时退货率', ''), '总销售额': cells.get('总销售额', ''), '总消耗': cells.get('总消耗', ''), '千川智能优惠券': cells.get('智能优惠券', ''), '平台补贴金额': cells.get('平台补贴', ''), '百应大屏GMV': cells.get('百应大屏gmv', ''), '直投消耗': cells.get('直投消耗', ''), '直投整体GMV': cells.get('直投整体GMV', ''), '单主播直投消耗': cells.get('单主播直投消耗', ''), '主播直投成交gmv': cells.get('单主播直投成交gmv', ''), '单主播直投roi': cells.get('单主播直投roi', '')}
        out.append({'room': room.get('name') or sheet_name, 'date': today.isoformat(), 'week': week, 'span': span, 'hours': round((end - start) / 60, 1), 'anchor': anchor, 'target': round((last_target or 0) / 10000, 4), 'cost': cost_v, 'gmv': gmv_v, 'coupon': coupon_v, 'subsidy': subsidy_v, 'refund': refund_v if refund_v != '' else None, 'ready': True, 'cells': cells, '_start': base + timedelta(minutes=start), '_end': base + timedelta(minutes=end)})
        continue
    return out

def _room_segments(room, aliases, today, csv_segs):
    '''一间直播间今天的排班：飞书分时表优先，没有飞书就用导入的排班表。'''

    key = str(room.get('key') or room.get('name') or '').strip()
    now = time.time()
    cached = _ROOM_SEG_CACHE.get(key)
    if cached and now - cached['at'] < 120 and cached.get('day') == today.isoformat():
        return [{**s, '_aliases': aliases} for s in cached['segs']]
    try:
        segs = _feishu_room_segments(room, today)
    except Exception as exc:
        logger.info('看板读飞书分时表失败（%s）：%s', key, exc)
        segs = None
    if segs is None:
        segs = [{**s, '_aliases': aliases, 'src': 'import'} for s in csv_segs
             if s['date'] == today.isoformat()
             if s['room'] in aliases]
    else:
        segs = [{**s, '_aliases': aliases, 'src': 'feishu'} for s in segs]
    _ROOM_SEG_CACHE[key] = {'at': now, 'day': today.isoformat(), 'segs': segs}
    return [{**s} for s in segs]

def _dashboard_data(fresh=False):
    '''看板数据：按「设置 → 直播间」逐间取今天的排班（飞书优先），
    再跟采集记录按（直播间, 日期, 时段）对照。今天没排班就不显示这一间。
    fresh=True 跳过 8 秒缓存（看板「刷新」按钮用）。
    '''

    import csv as _csv
    from data_manager import DataManager
    now = time.time()
    if fresh:
        _DASH_CACHE.update(at=0.0, data=None)
        _ROOM_SEG_CACHE.clear()
    if _DASH_CACHE['data'] is not None and now - _DASH_CACHE['at'] < 8:
        return _DASH_CACHE['data']
    sched_dir = get_app_dir() / '排班'
    headers, raw = [], []
    if sched_dir.exists():
        csvs = sorted(sched_dir.glob('分时明细_*.csv'), key=(lambda p: p.stat().st_mtime), reverse=True)
        if csvs:
            try:
                with open(csvs[0], encoding='utf-8-sig', newline='') as fh:
                    reader = _csv.reader(fh)
                    headers = next(reader, []) or []
            except OSError:
                raw, headers = [], []
            raw = [r for r in reader if any((x.strip() for x in r))]
            try:
                pass
            except OSError:
                raw, headers = [], []
    i_room = _dash_col(headers, '直播间')
    i_date = _dash_col(headers, '日期')
    i_anchor = next((i for i, h in enumerate(headers)
         if '主播' in str(h or '')
         if not any((k in str(h) for k in ('时间', '时段', '时长')))), -1)
    if i_anchor < 0:
        i_anchor = _dash_col(headers, '主播')
    i_span = _dash_col(headers, '时段', '主播时间')
    i_target = _dash_col(headers, '目标')
    i_note = _dash_col(headers, '备注')
    csv_segs = []
    for r in raw:
        room = r[i_room].strip() if 0 <= i_room < len(r) else ''
        span = _dash_span(r[i_span]) if 0 <= i_span < len(r) else None
        date, week = _dash_week(r[i_date]) if 0 <= i_date < len(r) else ('', '')
        if not room or span is None or len(date) != 10:
            continue
        base = datetime.strptime(date, '%Y-%m-%d')
        start, end = span
        {i_target: r[i_target].strip() if 0 <= i_target < len(r) else ''}({i_note: r[i_note].strip() if 0 <= i_note < len(r) else '', '_start': base + timedelta(minutes=start), '_end': base + timedelta(minutes=end), 'cost': 0.0, 'gmv': 0.0, 'coupon': 0.0, 'subsidy': 0.0, 'refund': 0.0, 'rn': 0})
        continue
    _cfg_rooms, room_views = _config_view()
    today_date = datetime.now().date()
    today_s = today_date.isoformat()
    segs, room_names = [], []
    if room_views:
        for rv in room_views:
            aliases = {str(rv.get(k) or '').strip() for k in ('name', 'key', 'account_name', 'sheet_account')}
            aliases.discard('')
            if not aliases:
                continue
            room_names.append(rv.get('name') or rv.get('key') or '')
            segs.extend(_room_segments(rv, aliases, today_date, csv_segs))
    else:
        room_names = sorted({s['room'] for s in csv_segs})
        segs = [{**s, '_aliases': {s['room']}, 'src': 'import'} for s in csv_segs
             if s['date'] == today_s]
    try:
        recs = DataManager().get_all_records('')
    except Exception:
        recs = []
    def _f(text):
        try:
            s = str(text or '').strip().replace(',', '')
            if s:
                return float(s)
            return 0.0
        except ValueError:
            return 0.0

    def _refund(rec):
        s = str(rec.get('refund_rate') or '').strip()
        try:
            if s:
                return float(s.replace('%', ''))
        except ValueError:
            return

    daily = {}
    for rec in recs:
        day = str(rec.get('collect_time') or '')[:10]
        if day:
            d = daily.setdefault(day, {'date': day, 'cost': 0.0, 'gmv': 0.0, 'refund': 0.0, 'rn': 0})
            d['cost'] += _f(rec.get('cost'))
            d['gmv'] += _f(rec.get('pay_amount'))
            rv = _refund(rec)
            if rv is not None:
                d['refund'] += rv
                d['rn'] += 1
    days = [{'date': day, 'cost': round(daily[day]['cost'], 2), 'gmv': round(daily[day]['gmv'], 2), 'refund': round(daily[day]['refund'] / daily[day]['rn'], 2) if daily[day]['rn'] else None} for day in sorted(daily)]
    by_room = {}
    for rec in recs:
        room = str(rec.get('account_name') or '').strip()
        day = str(rec.get('collect_time') or '')[:10]
        if not room or not day:
            continue
        d = by_room.setdefault(room, {}).setdefault(day, {'date': day, 'cost': 0.0, 'gmv': 0.0, 'refund': 0.0, 'rn': 0})
        d['cost'] += _f(rec.get('cost'))
        d['gmv'] += _f(rec.get('pay_amount'))
        rv = _refund(rec)
        if rv is not None:
            d['refund'] += rv
            d['rn'] += 1
    room_days = {room: [{'date': day, 'cost': round(v[day]['cost'], 2), 'gmv': round(v[day]['gmv'], 2), 'refund': round(v[day]['refund'] / v[day]['rn'], 2) if v[day]['rn'] else None} for day in sorted(v)] for room, v in by_room.items()}
    for rec in recs:
        when = str(rec.get('collect_time') or '')
        try:
            dt = datetime.strptime(when[:19], '%Y-%m-%d %H:%M:%S')
        except ValueError:
            continue
        name = str(rec.get('account_name') or '').strip()
        cost = _f(rec.get('cost'))
        gmv = _f(rec.get('pay_amount'))
        coupon = _f(rec.get('coupon'))
        subsidy = _f(rec.get('subsidy'))
        refund = _refund(rec)
        for seg in segs:
            if seg.get('ready'):
                continue
            if name not in seg.get('_aliases', {seg['room']}):
                continue
            if not seg['_start'] <= dt < seg['_end']:
                continue
            seg['cost'] += cost
            seg['gmv'] += gmv
            seg['coupon'] += coupon
            seg['subsidy'] += subsidy
            if refund is not None:
                seg['refund'] += refund
                seg['rn'] += 1
            dt
            break
        continue
    out = []
    for seg in segs:
        t = str(seg.pop('target') or '').replace(',', '').replace('万', '')
        try:
            target = float(t) if t else 0.0
        except ValueError:
            target = 0.0
        seg.pop('_start', None)
        seg.pop('_end', None)
        seg.pop('_aliases', None)
        seg['target'] = target
        seg['cost'] = round(seg['cost'], 2)
        seg['gmv'] = round(seg['gmv'], 2)
        seg['coupon'] = round(seg['coupon'], 2)
        seg['subsidy'] = round(seg['subsidy'], 2)
        if not seg.get('ready'):
            seg['refund'] = round(seg['refund'] / seg['rn'], 2) if seg['rn'] else None
        out.append(seg)
        continue
    day_sum, anchor_sum = {}, {}
    for seg in out:
        d = day_sum.setdefault(seg['date'], {'cost': 0.0, 'gmv': 0.0, 'coupon': 0.0})
        d['cost'] += seg['cost']
        d['gmv'] += seg['gmv']
        d['coupon'] += seg['coupon']
        key = seg['date'], seg['anchor'] or '—'
        a = anchor_sum.setdefault(key, {'cost': 0.0, 'gmv': 0.0})
        a['cost'] += seg['cost']
        a['gmv'] += seg['gmv']
    def _roi(g, c):
        if c:
            return round(g / c, 2)
        return ''

    def _pct(v):
        if v is not None:
            return round(v, 2)
        return ''

    for seg in out:
        if seg.get('ready'):
            cells = seg.setdefault('cells', {})
            cells.update({'直播间': seg['room'], '日期': seg['date'], '时段起止': seg['span'], '目标gmv': seg['target'] or '', '主播': seg['anchor']})
            seg['cells'] = cells
            seg.pop('ready', None)
            continue
        d = day_sum[seg['date']]
        a = anchor_sum[seg['date'], seg['anchor'] or '—']
        rate = seg['gmv'] / (seg['target'] * 10000) * 100 if seg['target'] else None
        seg['cells'] = {'直播间': seg['room'], '日期': seg['date'], '主播': seg['anchor'], '时段起止': seg['span'], '目标gmv': seg['target'] or '', '实时完成率': _pct(rate), '分时消耗': seg['cost'], '单小时gmv': seg['gmv'], '单小时roi': _roi(seg['gmv'], seg['cost']), '单人总roi': _roi(a['gmv'], a['cost']), '单人总gmv': round(a['gmv'], 2), '整体roi': _roi(d['gmv'], d['cost']), '当前退货率': _pct(seg['refund']), '小时退货率': _pct(seg['refund']), '总销售额': round(d['gmv'] + d['coupon'], 2), '总消耗': round(d['cost'], 2), '千川智能优惠券': seg['coupon'], '平台补贴金额': seg['subsidy'], '百应大屏GMV': seg['gmv'], '用户实际支付金额': seg['gmv']}
        continue
    sheet_headers = [str(h).strip() for h in headers if str(h).strip()] or list(DASH_SHEET_HEADERS)
    data = {'rows': out, 'days': days, 'by_room': room_days, 'headers': sheet_headers, 'rooms': room_names, 'updated': _now_text(), 'schedule': '有' if raw or segs else ''}
    _DASH_CACHE.update(at=now, data=data)
    return data

def _records(account, limit=200):
    dm = DataManager()
    try:
        recs = dm.get_all_records(account)
    except Exception:
        recs = []
    out = []
    for rec in recs[:int(limit)]:
        item = dict(rec)
        item['shot_url'] = media_url(rec.get('shot_path') or '')
        out.append(item)
    return out

class Handler(BaseHTTPRequestHandler):
    server_version = 'LiveBoard/2.9.9'
    def log_message(self, fmt, *args):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def _file(self, path, content_type=None):
        try:
            data = Path(path).read_bytes()
        except Exception:
            self._json({'error': '文件不存在'}, 404)
        else:
            ctype = content_type or mimetypes.guess_type(str(path))[0] or 'application/octet-stream'
            if ctype.startswith('text/') or ctype in ('application/javascript',):
                ctype += '; charset=utf-8'
            self.send_response(200)
            self.send_header('Content-Type', ctype)
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-cache')
            self.end_headers()
            self.wfile.write(data)

    def _body(self):
        length = int(self.headers.get('Content-Length') or 0)
        if not length:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode('utf-8'))
        except Exception:
            return {}

    LOCAL_HOSTS = {'127.0.0.1', 'localhost'}
    def _origin_ok(self):
        '''校验 Host 与 Origin/Referer 是否都在本机白名单内。'''

        port = str(getattr(self.server, 'server_address', ('', ''))[1] or '')
        host_name, _, host_port = (self.headers.get('Host') or '').strip().partition(':')
        if host_name.lower() not in self.LOCAL_HOSTS:
            return False
        if host_port and port and host_port != port:
            return False
        for header in ('Origin', 'Referer'):
            value = (self.headers.get(header) or '').strip()
            if not value:
                continue
            try:
                name = (urllib.parse.urlsplit(value).hostname or '').lower()
            except Exception:
                return False
            if name not in self.LOCAL_HOSTS:
                return False
        return True

    def do_GET(self):
        if not self._origin_ok():
            self._json({'error': '来源校验未通过'}, 403)
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        if path in ('/', '/index.html'):
            self._file(WEB / 'index.html')
            return
        if path.startswith('/static/'):
            name = urllib.parse.unquote(path[len('/static/'):])
            target = (WEB / name).resolve()
            try:
                target.relative_to(WEB.resolve())
            except Exception:
                self._json({'error': '越界'}, 403)
            self._file(target)
            return
        if path.startswith('/media/'):
            rel = urllib.parse.unquote(path[len('/media/'):])
            target = (get_app_dir() / rel).resolve()
            try:
                target.relative_to(get_app_dir().resolve())
            except Exception:
                self._json({'error': '越界'}, 403)
            parts = {p.lower() for p in target.parts}
            if 'profiles' in parts or target.name.lower() == 'config.json' or target.suffix.lower() in ('.log', '.jsonl'):
                self._json({'error': '不允许访问'}, 403)
                return
            self._file(target)
            return
        if path == '/api/bootstrap':
            self._json(_bootstrap())
            return
        if path == '/api/rooms':
            cfg, rooms = _config_view()
            self._json({'rooms': rooms, 'stores': [{'key': s.get('key'), 'name': s.get('name')} for s in cfg.get('stores') or []]})
            return
        if path == '/api/records':
            self._json({'records': _records(query.get('account', [''])[0], query.get('limit', [200])[0])})
            return
        if path == '/api/dashboard':
            fresh = query.get('fresh', [''])[0] in ('1', 'true', 'yes')
            self._json({'data': _dashboard_data(fresh=fresh)})
            return
        if path.startswith('/api/jobs/'):
            job = JOBS.get(path.rsplit('/', 1)[-1])
            if job is None:
                self._json({'error': '任务不存在'}, 404)
                return
            self._json(job.as_dict())
            return
        if path == '/api/watch/status':
            round_photos = _round_photos()
            with _WATCH_LOCK:
                live_view = live_probe.snapshot(max_age=900)
                with _LIVE_LOCK:
                    api_now = {k: dict(v) for k, v in _LIVE_NOW.items()
                         if v.get('source') == 'api'}
                now_ts = time.time()
                for key, ev in api_now.items():
                    if now_ts - float(ev.get('picked') or 0) > 900:
                        continue
                    rooms_view = live_view.setdefault('rooms', {})
                    if key in rooms_view:
                        continue
                    rooms_view[key] = {'room_id': ev.get('room_id') or '', 'room_key': key, 'live_status': ev.get('live_status'), 'state': ev.get('state'), 'stale': False, 'today': True, 'age': round(max(0.0, now_ts - float(ev.get('at') or 0)), 1), 'live_start_time': ev.get('live_start_time') or '', 'live_end_time': ev.get('live_end_time') or '', 'confirmed_at': datetime.fromtimestamp(float(ev.get('at') or now_ts)).strftime('%H:%M:%S'), 'nickname': ev.get('title') or ''}
                    live_view.setdefault('room_ids', {})[key] = ev.get('room_id') or ''
                    continue
                self._json({'running': WATCH['running'], 'logs': WATCH['logs'], 'started': WATCH['started'], 'rooms': WATCH['rooms'], 'last': WATCH.get('last') or [], 'photos': round_photos, 'compass': _compass_block_state(), 'live': live_view})
            return
        if path == '/api/watch/copy':
            key = query.get('room', [''])[0]
            try:
                self._json(_watch_copy_line(key))
            except Exception as e:
                self._json({'error': f'{type(e).__name__}: {e}'}, 400)
            return
        if path == '/api/feishu-report/status':
            self._json(_feishu_report_status())
            return
        if path == '/api/feishu-report/chats':
            import feishu_report
            try:
                self._json({'chats': feishu_report.refresh_chats()})
            except Exception as e:
                self._json({'error': f'{type(e).__name__}: {e}'}, 400)
            return
        self._json({'error': 'not found'}, 404)

    def do_POST(self):
        if not self._origin_ok():
            self._json({'error': '来源校验未通过'}, 403)
            return
        path = urllib.parse.urlparse(self.path).path
        body = self._body()
        try:
            if path == '/api/page/ping':
                client = str(body.get('client') or '').strip() or 'page'
                _page_touch(client)
                self._json({'ok': True})
                return
            if path == '/api/page/bye':
                client = str(body.get('client') or '').strip() or 'page'
                _page_leave(client)
                self._json({'ok': True})
                return
            if path == '/api/collect':
                keys = [str(k) for k in body.get('rooms') or [] if str(k)]
                if not keys:
                    self._json({'error': '没勾选直播间'}, 400)
                    return
                job = start_job('collect', (lambda j: _collect_job(j, [(k, False) for k in keys], material=bool(body.get('material', True)))), f'采集 {len(keys)} 间')
                self._json({'job': job.id})
                return
        except Exception as e:
            self._json({'error': f'{type(e).__name__}: {e}'}, 500)
        if path == '/api/accounts/search':
            kw = str(body.get('keyword') or '').strip()
            if not kw:
                self._json({'error': '先填关键字'}, 400)
                return
            job = start_job('search', (lambda j: _search_job(j, kw)), kw)
            self._json({'job': job.id})
            return
        if path == '/api/accounts/probe':
            aavid = str(body.get('aavid') or '').strip()
            if not aavid.isdigit():
                self._json({'error': '账户 ID 必须是数字'}, 400)
                return
            job = start_job('probe', (lambda j: _probe_job(j, aavid)), aavid)
            self._json({'job': job.id})
            return
        if path == '/api/rooms/sync':
            write = bool(body.get('write', True))
            job = start_job('room_sync', (lambda j: _sync_rooms_job(j, write)), '同步直播间')
            self._json({'job': job.id})
            return
        if path == '/api/rooms/save':
            cfg = ec_config.load()
            room = dict(body.get('room') or {})
            key = str(room.get('key') or '').strip()
            if not key:
                key = f'room_{int(time.time())}'
            room['key'] = key
        if path == '/api/groups/save':
            cfg = ec_config.load()
            group = dict(body.get('group') or {})
            key = str(group.get('key') or '').strip()
            if not key:
                key = f'group_{int(time.time())}'
            group['key'] = key
            group['name'] = str(group.get('name') or '未命名采集组')
            try:
                rooms = [r for r in cfg.get('rooms') or [] if r.get('key') != key]
                room.setdefault('confirmed', bool(room.get('aavid')))
                rooms.append(room)
                cfg['rooms'] = rooms
                ec_config.save(cfg)
                self._json({'ok': True, 'key': key})
                return
            except Exception as e:
                self._json({'error': f'{type(e).__name__}: {e}'}, 500)
                try:
                    group['rooms'] = [str(k) for k in group.get('rooms') or [] if str(k)]
                    group.setdefault('created_at', _now())
                except Exception as e:
                    self._json({'error': f'{type(e).__name__}: {e}'}, 500)
        if path == '/api/groups/delete':
            cfg = ec_config.load()
            key = str(body.get('key') or '')
        if path == '/api/rooms/delete':
            cfg = ec_config.load()
            key = str(body.get('key') or '')
        if path == '/api/feishu/sheets':
            url = str(body.get('url') or '').strip()
            if not url:
                url = str(ConfigManager().get('feishu_url', '') or '')
            if not url:
                self._json({'error': '先填共用飞书链接'}, 400)
                return
            job = start_job('feishu', (lambda j: _feishu_sheets_job(j, url)), '读飞书工作表')
            self._json({'job': job.id})
            return
        if path == '/api/schedule/upload':
            name = str(body.get('name') or '').strip()
            blob = str(body.get('data') or '').strip()
            if not blob:
                self._json({'error': '没有收到文件内容'}, 400)
                return
            try:
                cfg['rooms'] = [r for r in cfg.get('rooms') or []
                     if r.get('key') != key]
                ec_config.save(cfg)
                self._json({'ok': True})
                return
            except Exception as exc:
                self._json({'error': f'解析失败：{type(exc).__name__}: {exc}'}, 400)
                try:
                    rows = _sched_rows_from_upload(name, blob)
                except Exception as e:
                    self._json({'error': f'{type(e).__name__}: {e}'}, 500)
            if not rows:
                self._json({'error': '没认出排班行，表头要有：日期、直播间、主播、开播时间、时长小时、目标gmv'}, 400)
                return
        if path == '/api/schedule/import':
            src = str(body.get('source') or '').strip()
            tpl = str(body.get('template') or '').strip()
            only = str(body.get('date') or '').strip()
            rows = body.get('rows') or []
            try:
                self._json({'ok': True, 'rows': rows, 'count': len(rows)})
                return
            except Exception as e:
                self._json({'error': f'{type(e).__name__}: {e}'}, 500)
                try:
                    headers = [str(h).strip() for h in body.get('headers') or []
                         if str(h).strip()]
                    if rows:
                        clean = []
                        for row in rows:
                            if isinstance(row, dict):
                                item = {k: str(row.get(k) if row.get(k) is not None else '').strip() for k in ('日期', '直播间', '主播', '开播时间', '时长小时', '目标gmv')}
                                if any(item.values()):
                                    clean.append(item)
                        if not clean:
                            self._json({'error': '在线填入的排班是空的'}, 400)
                            return
                        job = start_job('schedule', (lambda j: _schedule_rows_job(j, clean, tpl, only, headers)), '排班导入')
                        self._json({'job': job.id})
                        return
                except Exception as e:
                    self._json({'error': f'{type(e).__name__}: {e}'}, 500)
            if not src:
                self._json({'error': '先填排班源表，或在线填入排班'}, 400)
                return
            if src.lower().startswith('http'):
                ConfigManager().set('schedule_url', src)
                _reset_blocks_cache()
            job = start_job('schedule', (lambda j: _schedule_job(j, src, tpl, only, headers)), '排班导入')
            self._json({'job': job.id})
            return
        if path == '/api/schedule/today':
            src = str(body.get('source') or '').strip()
            tpl = str(body.get('template') or '').strip()
            room_key = str(body.get('room') or '').strip()
            day = str(body.get('date') or '').strip()
            rows = body.get('rows') or []
            try:
                headers = [str(h).strip() for h in body.get('headers') or []
                     if str(h).strip()]
                if not rows and not src:
                    self._json({'error': '先填排班链接，或切到「在线填入」'}, 400)
                    return
                if not room_key:
                    self._json({'error': '先选直播间'}, 400)
                    return
                clean = []
                for row in rows:
                    if isinstance(row, dict):
                        item = {k: str(row.get(k) if row.get(k) is not None else '').strip() for k in ('日期', '直播间', '主播', '开播时间', '时长小时', '目标gmv')}
                        if any(item.values()):
                            clean.append(item)
            except Exception as e:
                self._json({'error': f'{type(e).__name__}: {e}'}, 500)
            if rows and not clean:
                self._json({'error': '在线填入的排班是空的'}, 400)
                return
            if src.lower().startswith('http'):
                ConfigManager().set('schedule_url', src)
                _reset_blocks_cache()
            job = start_job('today_table', (lambda j: _today_table_job(j, src, tpl, room_key, day, clean, headers)), '生成今日表格')
            self._json({'job': job.id})
            return
        if path == '/api/login-data/clear':
            job = start_job('login_clear', (lambda j: _login_data_clear(j.log)), '清除登录数据')
            self._json({'job': job.id})
            return
        if path == '/api/records/clear':
            days = int(body.get('days') or 3)
            account = str(body.get('account') or '').strip() or None
            clear_all = bool(body.get('all'))
            dm = DataManager()
            xm = ExcelManager()
            if clear_all:
                dm.clear_records(account)
                xm.clear_records(account)
                db_rows = xl_rows = -1
            else:
                cutoff = datetime.now() - timedelta(days=days)
                db_rows = dm.clear_records_before(account, cutoff.strftime('%Y-%m-%d %H:%M:%S'))
                xl_rows = xm.clear_records_before(account, cutoff.date())
            shots = cleanup_screenshots(days)
            self._json({'ok': True, 'account': account or '', 'db_rows': db_rows, 'excel_rows': xl_rows, 'screenshots': shots.get('removed', 0), 'days': days})
            return
        if path == '/api/settings':
            cfgm = ConfigManager()
            for key in ('feishu_url', 'feishu_app_id', 'feishu_app_secret', 'qianchuan_token', 'schedule_url'):
                if key not in body:
                    continue
                cfgm.set(key, str(body.get(key) or ''))
            self._json({'ok': True})
            return
        if path == '/api/talent/collect':
            try:
                ids = [str(x) for x in body.get('accounts') or [] if str(x)]
            except Exception as e:
                self._json({'error': f'{type(e).__name__}: {e}'}, 500)
            try:
                names = [str(x) for x in body.get('creators') or [] if str(x).strip()]
                start = str(body.get('start') or '')
                end = str(body.get('end') or '')
            except Exception as e:
                self._json({'error': f'{type(e).__name__}: {e}'}, 500)
        if path == '/api/shutdown':
            self._json({'ok': True})
            threading.Thread(target=_shutdown_server, args=(self.server,), daemon=True).start()
            return
        if path == '/api/watch/login':
            account = str(body.get('account') or 'compass_1')
            label = '方舟登录' if account.startswith('fangzhou') else '罗盘登录'
            job = start_job('login', (lambda j: _login_job(j, account)), label)
            self._json({'job': job.id})
            return
        if path == '/api/watch/compass/unblock':
            return
        if path == '/api/watch/rooms':
            job = start_job('watch_rooms', _rooms_job, '刷新在播场次')
            self._json({'job': job.id})
            return
        if path == '/api/watch/start':
            group = str(body.get('group') or '').strip()
            job = start_job('watch', (lambda j: _watch_start_job(j, group)), '开始值守')
            self._json({'job': job.id})
            return
        if path == '/api/watch/manual':
            key = str(body.get('room') or '').strip()
            if not key:
                self._json({'error': '缺少直播间 key'}, 400)
                return
            room = next((r for r in ec_config.load().get('rooms') or []
                 if r.get('key') == key), None)
            if room is None:
                self._json({'error': f'找不到直播间 {key}'}, 404)
                return
            job = start_job('watch_manual', (lambda j: _manual_flow_job(j, key)), f'手动采集 {room.get('name') or key}')
            self._json({'job': job.id})
            return
        if path == '/api/watch/stop':
            self._json(_watch_stop())
            return
        if path == '/api/feishu-report/start':
            job = start_job('feishu-report', _feishu_report_start_job, '启动飞书报表')
            self._json({'job': job.id})
            return
        if path == '/api/feishu-report/stop':
            return
        if path == '/api/feishu-report/login':
            job = start_job('feishu-login', _feishu_report_login_job, '飞书扫码登录')
            self._json({'job': job.id})
            return
        if path == '/api/feishu-report/test':
            job = start_job('feishu-test', _feishu_report_test_job, '飞书报表测试发送')
            self._json({'job': job.id})
            return
        if path == '/api/feishu-report/config':
            import feishu_report
            feishu_report.update_config(text15=bool(body.get('text15', True)), hourly=bool(body.get('hourly', True)))
            self._json(_feishu_report_status())
            return
        if path == '/api/feishu-report/bind':
            import feishu_report
            try:
                feishu_report.bind_room(str(body.get('room') or '').strip(), str(body.get('chat_id') or '').strip())
            except Exception as e:
                self._json({'error': f'{type(e).__name__}: {e}'}, 400)
                try:
                    plans = None
                    if not ids or not names:
                        self._json({'error': '先选账户、填达人名字'}, 400)
                        return
                    job = start_job('talent', (lambda j: _talent_job(j, ids, names, start, end, plans)), '达人数据')
                    self._json({'job': job.id})
                    return
                    try:
                        import compass
                        was = compass.clear_block('user')
                        self._json({'ok': True, 'cleared': was, 'compass': compass.block_state()})
                    except Exception as e:
                        self._json({'error': f'{type(e).__name__}: {e}'}, 400)
                    else:
                        return
                except Exception as e:
                    self._json({'error': f'{type(e).__name__}: {e}'}, 500)
            self._json(_feishu_report_status())
            return
        self._json({'error': 'not found'}, 404)


def _shutdown_server(server):
    '''关掉本地服务：exe 没有控制台窗口，网页上得留一个能退出的口子。'''

    time.sleep(0.3)
    try:
        _watch_stop()
    except Exception:
        pass
    try:
        server.shutdown()
    finally:
        time.sleep(0.4)
        os._exit(0)

def _cleanup_loop():
    '''后台每 6 小时清一次 3 天前的截图，保证长期跑也不会把盘塞满。'''

    while True:
        try:
            cleanup_screenshots(SCREENSHOT_KEEP_DAYS, log=print)
        except Exception:
            pass
        time.sleep(21600)

def _port_busy(host, port):
    import socket
    try:
        with socket.create_connection((host, port), timeout=0.6):
            pass
    except OSError:
        return False
    return True

def _tray_status():
    '''托盘小窗上那两行：值守状态 + 最近一条日志。'''

    with _WATCH_LOCK:
        running = WATCH['running']
        rooms = list(WATCH['rooms'] or [])
        logs = list(WATCH['logs'] or [])
        last = list(WATCH.get('last') or [])
    text = f'值守中 · {len(rooms)} 间' if running else '未值守'
    at = str((last[0] or {}).get('at') or '') if last else ''
    if at:
        text += f' · 最近采集 {at[11:16]}'
    tip = logs[-1] if logs else '等待开始值守'
    if len(tip) > 11 and tip.startswith('['):
        tip = tip[11:]
    return text, tip

def _open_devnull():
    try:
        return open(os.devnull, 'w', encoding='utf-8', errors='replace')
    except Exception:
        return

def _fix_std_streams():
    '''无控制台 exe 里 stdout 句柄可能是坏的，print 会抛 OSError 22。

    扫码登录子进程以前就是这样：用户关掉扫码窗口 → 循环里 print 报错
    （TargetClosedError）→ except 里再 print 又抛 Errno 22 → 直接把
    「启动失败」对话框弹出来。这里只把坏掉的流换成 devnull，正常的
    终端照常打印。
    '''

    for name in ('stdout', 'stderr'):
        stream = getattr(sys, name, None)
        if stream is None:
            setattr(sys, name, _open_devnull())
            continue
        try:
            stream.write('')
            stream.flush()
        except Exception:
            setattr(sys, name, _open_devnull())
            continue

def main():
    _fix_std_streams()
    argv = sys.argv[1:]
    if '--login' in argv:
        idx = argv.index('--login')
        account = argv[idx + 1] if len(argv) > idx + 1 else 'compass_1'
        import login
        sys.argv = ['login.py', '--account', account]
        try:
            return login.main()
        except Exception as e:
            logger.exception('登录流程异常：%s: %s', type(e).__name__, e)
            return 1
    host = '127.0.0.1'
    port = int(os.environ.get('LIVE_BOARD_PORT') or 8765)
    url = f'http://{host}:{port}/'
    if _port_busy(host, port):
        if os.environ.get('LIVE_BOARD_NO_BROWSER') != '1':
            webbrowser.open(url)
        return 0
    server = ThreadingHTTPServer((host, port), Handler)
    logger.info('直播数据采集助手（网页版）已启动：%s', url)
    print('按 Ctrl+C 关闭。')
    threading.Thread(target=_cleanup_loop, daemon=True).start()
    threading.Thread(target=_presence_loop, daemon=True, name='presence').start()
    threading.Thread(target=server.serve_forever, daemon=True, name='http').start()
    if os.environ.get('LIVE_BOARD_NO_BROWSER') != '1':
        threading.Timer(1.0, (lambda: webbrowser.open(url))).start()
    if os.environ.get('LIVE_BOARD_NO_TRAY') != '1':
        try:
            import tray_ui
            tray_ui.run(open_url=(lambda: webbrowser.open(url)), quit_app=(lambda: _shutdown_server(server)), status=_tray_status, icon=str(ASSETS / 'app.ico'))
        except Exception as e:
            try:
                (get_app_dir() / 'error.log').write_text(f'托盘启动失败：{type(e).__name__}: {e}', encoding='utf-8')
            except Exception:
                pass
            logger.warning('托盘启动失败：%s: %s', type(e).__name__, e, exc_info=True)
        try:
            (get_app_dir() / 'tray_exit.log').write_text('托盘/小窗结束，服务继续运行 ' + _now(), encoding='utf-8')
        except Exception as e:
            try:
                try:
                    (get_app_dir() / 'error.log').write_text(f'托盘启动失败：{type(e).__name__}: {e}', encoding='utf-8')
                except Exception:
                    pass
            except Exception:
                pass
            logger.warning('托盘启动失败：%s: %s', type(e).__name__, e, exc_info=True)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    logger.warning('托盘启动失败：%s: %s', type(e).__name__, e, exc_info=True)
    e = None
    del e, e
    e = None
    server.server_close()

def _fatal(exc_text):
    '''窗口版 exe 没有控制台：启动失败至少留个日志、弹个框。'''

    try:
        (get_app_dir() / 'error.log').write_text(exc_text, encoding='utf-8')
    except Exception:
        pass
    if FROZEN:
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, '启动失败：\n' + exc_text[-800:], '直播数据采集助手', 16)
            return
        except Exception:
            pass

if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception:
        _fatal(traceback.format_exc())
        raise
