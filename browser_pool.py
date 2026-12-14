'''常驻无头浏览器池：一条登录态、一个浏览器、多个大屏标签页。

为什么要有它（而不是每间直播间各开一个浏览器）：
  · 同一份 profile 只能被一个 Chrome 进程占用，同时开两个就会互相顶掉；
  · 每轮都重开浏览器 + 重进方舟列表，光启动就十几秒，3 间直播间要两分多钟；
  · 真正的风控红线是「同一账号多会话」，所以这里只留一个浏览器、一条登录态，
    多间直播间用同一个浏览器里的多个标签页 —— 跟人开着几个大屏看是一个样子。

实现上的硬约束：Playwright 的 sync API 只能在创建它的那个线程里用，
所以整个浏览器归一个专属工作线程所有。别的线程要操作页面，只能 submit
一个函数进来执行（参数 state 里放 ctx / 方舟列表页 / 每间的大屏页）。

浏览器闲置超过 idle_secs 会自动关掉，下次 submit 再自动重开 —— 既不长期
挂着一个会话，又能在连续几轮之间省掉启动时间。
'''

import atexit
import queue
import threading
import time
import urllib.parse
from concurrent.futures import Future
from log_setup import get_logger
logger = get_logger('browser_pool')
FANGZHOU_URL = 'https://agent.oceanengine.com/admin/optimizeModule/dataSummary/bidding/bidding-adv'
IDLE_SECS = 7200

class BrowserPool:
    '''一个 profile = 一个常驻浏览器 + 一个工作线程。'''

    def __init__(self, profile, idle_secs=IDLE_SECS, log=None):
        self.profile = profile
        self.idle_secs = int(idle_secs)
        self._log = log
        self._q = queue.Queue()
        self._state = {}
        self._lock = threading.Lock()
        self._last = time.time()
        self._cdp = ''
        self._thread = threading.Thread(target=self._run, daemon=True, name=f'pool-{profile}')
        self._thread.start()

    def submit_async(self, fn):
        '''把 fn(state) 丢进浏览器线程排队，立刻返回 Future。

        用于「罗盘还在跑、千川先并行动作」：FIFO 队列保证后面的 submit
        一定排在这之后执行，不需要调用方再等一次。
        '''

        fut = Future()
        self._q.put((fn, fut))
        return fut

    def submit(self, fn, timeout=900):
        '''把 fn(state) 丢进浏览器线程执行，返回它的结果（异常原样抛回）。

        state 一直留在这个线程里，可以放 ctx、列表页、每间的大屏页。
        '''

        return self.submit_async(fn).result(timeout=timeout)

    def alive(self):
        with self._lock:
            return bool(self._state.get('ctx'))

    def endpoint(self):
        '''这个浏览器进程的 CDP 地址（没启动返回空串）。线程安全。'''

        with self._lock:
            return self._cdp

    def _emit(self, text):
        try:
            (self._log or print)(text)
            return
        except Exception:
            return

    def _ensure(self):
        state = self._state
        ctx = state.get('ctx')
        if ctx is not None:
            try:
                if ctx.pages:
                    return
            except Exception as e:
                logger.debug('浏览器复用检查失败，按已失效处理 %s: %s', self.profile, e)
        if ctx is not None:
            self._close()
        from browser import devtools_endpoint, launch
        pw, ctx = launch(self.profile, headless=True)
        endpoint = devtools_endpoint(self.profile)
        with self._lock:
            self._cdp = endpoint
        state.clear()
        state.update({'pw': pw, 'ctx': ctx, 'list': None, 'boards': {}, 'preloaded': {}, 'live': {}, 'profile': self.profile, 'endpoint': self.endpoint, 'pool': self})
        if endpoint:
            self._emit(f'[浏览器池] 已启动 {self.profile}' + f'（CDP {endpoint}）')
            return
        None(None + '')

    def _close(self):
        state = self._state
        pw, ctx = state.get('pw'), state.get('ctx')
        state.clear()
        with self._lock:
            self._cdp = ''
        from browser import close as browser_close
        try:
            browser_close(pw, ctx)
        except Exception as e:
            logger.debug('关闭浏览器失败 %s: %s', self.profile, e)
        self._emit(f'[浏览器池] 已关闭 {self.profile}')

    def _run(self):
        while True:
            try:
                item = self._q.get(timeout=5)
            except queue.Empty:
                if self._state.get('ctx') and time.time() - self._last > self.idle_secs:
                    try:
                        self._close()
                    except Exception:
                        pass
            if item is None:
                break
            fn, fut = item
            if fut.set_running_or_notify_cancel():
                try:
                    self._ensure()
                    fut.set_result(fn(self._state))
                except BaseException as e:
                    fut.set_exception(e)
                    try:
                        self._close()
                    except Exception:
                        pass
                self._last = time.time()
        try:
            self._close()
        except Exception:
            return


_POOLS = {}
_POOL_LOCK = threading.Lock()

def get_pool(profile, idle_secs=IDLE_SECS, log=None):
    with _POOL_LOCK:
        pool = _POOLS.get(profile)
        if pool is None:
            pool = BrowserPool(profile, idle_secs=idle_secs, log=log)
            _POOLS[profile] = pool
        return pool

def close_all():
    close_room_workers()
    with _POOL_LOCK:
        pools = list(_POOLS.values())
        _POOLS.clear()
    for pool in pools:
        try:
            pool._q.put((None, Future()))
        except Exception:
            continue

def reset(profile, log=None):
    '''强制关掉这个 profile 的常驻浏览器和每间 worker，下一轮重新开。

    整轮千川都「页面状态 timeout / 0 图」时用：页面或池状态卡死，
    光丢单间标签页救不回来，必须整个浏览器重开。
    '''

    log = log or (lambda *_: None)
    try:
        close_room_workers()
    except Exception:
        pass
    with _POOL_LOCK:
        pool = _POOLS.pop(profile, None)
    if pool is None:
        return
    try:
        pool._q.put((None, Future()))
    except Exception:
        pass
    try:
        pool._thread.join(timeout=15)
    except Exception:
        pass
    if pool._thread.is_alive():
        log(f'[浏览器池] {profile} 15 秒没关干净，强杀残留 Chrome')
        try:
            import browser
            rows = browser._profile_holders(profile)
            if rows:
                browser._kill_holders(rows, log=log)
        except Exception as e:
            log(f'[浏览器池] 强杀残留 Chrome 失败：{type(e).__name__}: {e}')
        try:
            pool._thread.join(timeout=8)
        except Exception:
            pass
    if pool._thread.is_alive():
        log(f'[浏览器池] {profile} 仍有线程没退出；下一轮若还超时就重启程序')
    log(f'[浏览器池] 已重置 {profile}')

atexit.register(close_all)

def list_page(state, timeout=40, log=None, force=False):
    '''方舟投放账户列表页；没开或已关就重开一次。

    force=True 跳过缓存短路、强制回方舟列表首页重取：缓存页只要有任意
    tr[data-rowindex] 就会被复用，万一它是被筛选/翻页/被带偏的表，目标行
    永远找不到，所以行未命中时要能强制重载一次。
    '''

    page = state.get('list')
    if page is not None and not force:
        try:
            if not page.is_closed():
                if page.locator('tr[data-rowindex]').count():
                    return page
        except Exception:
            pass
        fail = state.get('list_fail') or {}
        try:
            if fail.get('page') is page and not page.is_closed():
                if time.time() - float(fail.get('at') or 0) < 120:
                    return page
        except Exception:
            pass
    from switch_test import _set_page_size
    ctx = state['ctx']
    if force:
        try:
            if page is None or page.is_closed():
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
        except Exception:
            page = ctx.new_page()
    else:
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
    page.goto(FANGZHOU_URL, wait_until='domcontentloaded', timeout=60000)
    try:
        _set_page_size(page)
    except Exception:
        pass
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if page.locator('tr[data-rowindex]').count():
                break
        except Exception:
            pass
        time.sleep(1)
    state['list'] = page
    _mark_list_health(state, page)
    return page

def _mark_list_health(state, page):
    '''记下这次列表页好不好用；0 行且页面是登录墙就标成登录态失效。

    登录态失效时再点账户、再开大屏都是白耗（实测 40s×2 + 30s×2 后整轮
    0 图），上层看到 fangzhou_dead 就明确报「请重新登录」并跳过千川。
    '''

    try:
        rows = page.locator('tr[data-rowindex]').count()
    except Exception:
        return
    if rows:
        state.pop('list_fail', None)
        state.pop('fangzhou_dead', None)
        return
    state['list_fail'] = {'at': time.time(), 'page': page}
    try:
        import popup
        reason = popup.login_reason(page)
    except Exception:
        reason = ''
    if reason:
        state['fangzhou_dead'] = f'方舟列表打开的是登录页（{reason}）'
        return
    state.pop('fangzhou_dead', None)

def drop_board(state, room_key):
    page = (state.get('boards') or {}).pop(room_key, None)
    try:
        if page is not None:
            if not page.is_closed():
                page.close()
                return
            return
    except Exception:
        pass

class RoomWorker:
    '''一条线程 + 一个 CDP 连接 + 一张常驻标签页（跨轮复用）。'''

    def __init__(self, profile, key, endpoint, log=None):
        self.profile = profile
        self.key = key
        self._endpoint = endpoint
        self._log = log
        self._q = queue.Queue()
        self._state = {}
        self._thread = threading.Thread(target=self._run, daemon=True, name=f'room-{key}')
        self._thread.start()

    def submit_async(self, fn):
        '''把任务丢进 worker 线程，立刻返回 Future（并发派发用）。'''

        fut = Future()
        self._q.put((fn, fut))
        return fut

    def submit(self, fn, timeout=900):
        return self.submit_async(fn).result(timeout=timeout)

    def close(self):
        try:
            self._q.put((None, Future()))
            return
        except Exception:
            return

    def _emit(self, text):
        try:
            (self._log or print)(text)
            return
        except Exception:
            return

    def _reset(self):
        state = self._state
        pw = state.get('pw')
        state.clear()
        if pw is not None:
            try:
                pw.stop()
                return
            except Exception:
                pass

    def _ensure(self):
        state = self._state
        browser = state.get('browser')
        if browser is not None:
            try:
                if browser.is_connected():
                    return
            except Exception:
                pass
        self._reset()
        endpoint = str(self._endpoint() or '')
        if not endpoint:
            raise RuntimeError('常驻浏览器还没启动（拿不到 CDP 端口）')
        from playwright.sync_api import sync_playwright
        from browser import STEALTH_INIT_JS
        pw = sync_playwright().start()
        browser = pw.chromium.connect_over_cdp(endpoint)
        ctx = browser.contexts[0] if browser.contexts else browser.new_context()
        try:
            ctx.add_init_script(STEALTH_INIT_JS)
        except Exception:
            pass
        state.update({'pw': pw, 'browser': browser, 'ctx': ctx, 'page': None})

    def _run(self):
        while True:
            item = self._q.get()
            if item is None:
                return
            fn, fut = item
            if not fut.set_running_or_notify_cancel():
                continue
            try:
                self._ensure()
                fut.set_result(fn(self._state))
            except BaseException as e:
                fut.set_exception(e)
                self._reset()


_ROOM_WORKERS = {}
_ROOM_LOCK = threading.Lock()

def get_room_worker(profile, key, endpoint, log=None):
    with _ROOM_LOCK:
        worker = _ROOM_WORKERS.get((profile, key))
        if worker is None:
            worker = RoomWorker(profile, key, endpoint, log=log)
            _ROOM_WORKERS[profile, key] = worker
        return worker

def close_room_workers():
    with _ROOM_LOCK:
        workers = list(_ROOM_WORKERS.values())
        _ROOM_WORKERS.clear()
    for worker in workers:
        try:
            worker.close()
        except Exception:
            continue

def _is_board_url(url):
    '''是不是千川「直播大屏」页（board-next）。

    千川乘方 overall-prom（「推直播间」计划列表）的 URL 也带 aavid，
    绝不能当成大屏页复用 —— 那样页面停在列表视角，读数/截图全错。
    '''

    try:
        path = urllib.parse.urlparse(str(url or '')).path or ''
    except Exception:
        return False
    return '/board-next' in path

def board_page(state, url, live='', aavid='', log=None):
    '''在 worker 线程里拿这间的大屏标签页（优先复用，绝不新开浏览器）。

    优先按 URL 里的 live_room_id / aavid 找池线程已经开好的那张页；
    找不到才新开一张并导航 —— 仍在这个浏览器里，不是新进程。
    只复用 board-next 大屏页：overall-prom 等千川乘方页一律不算。
    '''

    page = state.get('page')
    if page is not None:
        try:
            if not page.is_closed():
                cur = page.url or ''
                if _is_board_url(cur):
                    if not live or not str(live) in cur:
                        if not live:
                            if aavid and str(aavid) in cur:
                                pass
                    if log:
                        log(f'[{state.get('key') or ''}] 复用大屏页：{cur}')
                    return page
        except Exception:
            pass
    ctx = state['ctx']
    target = None
    deadline = time.time() + 3
    while target is None:
        for cand in ctx.pages:
            try:
                cur = cand.url or ''
            except Exception:
                continue
            if not _is_board_url(cur):
                continue
            if live and str(live) in cur:
                target = cand
                break
            if live:
                continue
            if not aavid:
                continue
            if str(aavid) not in cur:
                continue
            target = cand
            break
        if target is None:
            time.sleep(0.3)
    if target is None:
        target = ctx.new_page()
        if log:
            log(f'[{state.get('key') or ''}] 没找到已开的大屏页，新开一张并直达链接')
        try:
            target.goto(url, wait_until='commit', timeout=20000)
        except Exception:
            pass
    elif log:
        try:
            log(f'[{state.get('key') or ''}] 接管已开大屏页：{target.url}')
        except Exception:
            pass
    state['page'] = target
    return target

