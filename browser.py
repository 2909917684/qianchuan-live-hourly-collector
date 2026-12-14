'''企业版浏览器启动：系统 Chrome / Edge + 每个账号独立持久化 profile。

优先用本机已装的 Google Chrome；没装 Chrome 就退到 Windows 自带的
Microsoft Edge（channel="msedge"），两种同一套 Chromium 接口。
两个都没装才报中文提示，不下载 Chromium。
headless=True 时窗口不显示；首次扫码登录时 headless=False。
视口固定 1920x1080：页面布局稳定，OCR 区域才有可比性。
'''

from pathlib import Path
import asyncio
import os
import subprocess
import sys
import threading
import time
import urllib.request
try:
    import msvcrt
except ImportError:
    msvcrt = None
try:
    import fcntl
except ImportError:
    fcntl = None
try:
    import winreg
except ImportError:
    winreg = None
from playwright.sync_api import sync_playwright
import ec_config
from log_setup import get_logger
logger = get_logger('browser')
ROOT = Path(__file__).resolve().parent
PROFILE_ROOT = ec_config.DATA / 'profiles'
VIEWPORT = {'width': 1920, 'height': 1080}
STEALTH_INIT_JS = '\n(() => {\n  try {\n    Object.defineProperty(Navigator.prototype, \'webdriver\', {\n      get: () => false,\n      configurable: true,\n    });\n  } catch (e) {}\n  // Playwright 启动 Chrome 时带 --disable-notifications，页面读到的\n  // Notification.permission 就成了 "denied"；真人 Chrome 是 "default"\n  // （没问过）。这是「是不是脚本」最常被查的一条，2026-11-09 实测：\n  // 无头/有头都露 denied，而 webdriver 已经盖住了，就它还留着。\n  // 两处口径一起改，权限查询和 Notification 必须一致，否则更假。\n  try {\n    if (window.Notification) {\n      Object.defineProperty(Notification, \'permission\', {\n        get: () => \'default\',\n        configurable: true,\n      });\n    }\n  } catch (e) {}\n  try {\n    const proto = window.Permissions && Permissions.prototype;\n    const origin = proto && proto.query;\n    if (origin) {\n      Object.defineProperty(proto, \'query\', {\n        configurable: true,\n        writable: true,\n        value: function (desc) {\n          if (desc && desc.name === \'notifications\') {\n            return Promise.resolve({state: \'prompt\', onchange: null});\n          }\n          return origin.apply(this, arguments);\n        },\n      });\n    }\n  } catch (e) {}\n})();\n'
_LIVE_DIR = Path(__file__).resolve().parent
if str(_LIVE_DIR) not in sys.path:
    sys.path.insert(0, str(_LIVE_DIR))
import fingerprint as fp_mod

def _reg_version(root, subkey):
    '''读注册表里的浏览器版本；没有就返回空串。'''

    if winreg is None:
        return ''
    for view in winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY:
        try:
            with winreg.OpenKey(root, subkey, 0, winreg.KEY_READ | view) as key:
                pass
        except OSError:
            continue
        return str(winreg.QueryValueEx(key, 'version')[0])
    return ''

def _installed(exe_paths, reg_keys):
    '''浏览器装没装：看常见安装路径，或注册表里有版本号。'''

    if any((Path(p).expanduser().is_file() for p in exe_paths)):
        return True
    return any((_reg_version(root, sub) for root, sub in reg_keys))

def _chrome_installed():
    roots = [os.environ.get('ProgramFiles') or 'C:\\Program Files', os.environ.get('ProgramFiles(x86)') or 'C:\\Program Files (x86)', os.environ.get('LocalAppData') or '']
    return _installed([str(Path(r) / 'Google' / 'Chrome' / 'Application' / 'chrome.exe') for r in roots
         if r], [(winreg.HKEY_CURRENT_USER, 'Software\\Google\\Chrome\\BLBeacon'), (winreg.HKEY_LOCAL_MACHINE, 'Software\\Google\\Chrome\\BLBeacon')])

def _edge_installed():
    roots = [os.environ.get('ProgramFiles(x86)') or 'C:\\Program Files (x86)', os.environ.get('ProgramFiles') or 'C:\\Program Files']
    return _installed([str(Path(r) / 'Microsoft' / 'Edge' / 'Application' / 'msedge.exe') for r in roots], [(winreg.HKEY_CURRENT_USER, 'Software\\Microsoft\\Edge\\BLBeacon'), (winreg.HKEY_LOCAL_MACHINE, 'Software\\Microsoft\\Edge\\BLBeacon')])

def browser_choice():
    '''选本机可用的浏览器：(channel, 显示名, 主版本号)。

    优先本机 Google Chrome，其次 Microsoft Edge ——
    对方电脑只要有一个就能弹出登录窗口；两个都没有才报错，
    不再拿 "Chromium distribution 'chrome' is not found" 这种英文堆栈糊人。
    Windows 按安装路径/注册表判断，macOS 按 /Applications 里的 .app 判断。
    '''

    if sys.platform == 'darwin':
        return fp_mod.mac_browser()
    if winreg is None:
        return ('', '', '')
    if _chrome_installed():
        ver = _reg_version(winreg.HKEY_CURRENT_USER, 'Software\\Google\\Chrome\\BLBeacon') or _reg_version(winreg.HKEY_LOCAL_MACHINE, 'Software\\Google\\Chrome\\BLBeacon')
        return 'chrome', 'Google Chrome', ver.split('.')[0]
    if _edge_installed():
        ver = _reg_version(winreg.HKEY_CURRENT_USER, 'Software\\Microsoft\\Edge\\BLBeacon') or _reg_version(winreg.HKEY_LOCAL_MACHINE, 'Software\\Microsoft\\Edge\\BLBeacon')
        return 'msedge', 'Microsoft Edge', ver.split('.')[0]
    return ('', '', '')

_PW_OWNER = {}
_PROFILE_LOCKS = {}
_PROFILE_STATE = {}
_CTX_REFS = {}
_PROFILE_GUARDS = {}
_STATE_LOCK = threading.RLock()

class ProfileBusyError(RuntimeError):
    '''同一个 profile 已有实例/已被别的线程或进程占用。'''

def _guard_for(profile):
    with _STATE_LOCK:
        guard = _PROFILE_GUARDS.get(profile)
        if guard is None:
            guard = threading.Lock()
            _PROFILE_GUARDS[profile] = guard
        return guard

def _ctx_alive(ctx):
    try:
        return ctx is not None and bool(ctx.pages)
    except Exception:
        return False

def _profile_holders(profile):
    '''列出命令行里带这个 profile 目录的浏览器进程：[(pid, 命令行)]。

    只在启动失败/清理幽灵进程时调用（要起子进程，比较慢）。
    Windows 用 PowerShell 查 Win32_Process，macOS 用 ps。
    '''

    if sys.platform == 'darwin':
        return _holders_mac(profile)
    try:
        cmd = 'Get-CimInstance Win32_Process -Filter "Name=\'chrome.exe\'" | ForEach-Object { "$($_.ProcessId)`t$($_.CommandLine)" }'
        out = subprocess.run(['powershell', '-NoProfile', '-Command', cmd], capture_output=True, text=True, errors='replace', timeout=15, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        token = f'profiles\\{profile}'.lower()
        rows = []
        for line in (out.stdout or '').splitlines():
            pid, _, cmdline = line.partition('\t')
            low = cmdline.lower()
            if token not in low:
                continue
            if '--type=' not in low:
                rows.append((pid.strip(), cmdline.strip()))
        return rows
    except Exception:
        return []

def _holders_mac(profile):
    '''macOS：ps 里命令行带这个 profile 目录的浏览器主进程。'''

    try:
        out = subprocess.run(['ps', '-Ao', 'pid=,command='], capture_output=True, text=True, timeout=15)
    except Exception:
        return []
    token = f'profiles/{profile}'.lower()
    rows = []
    for line in (out.stdout or '').splitlines():
        pid, _, cmdline = line.strip().partition(' ')
        low = cmdline.lower()
        if token not in low:
            continue
        if '--type=' not in low:
            rows.append((pid.strip(), cmdline.strip()))
    return rows

def _kill_holders(rows, log=None):
    for pid, _cmd in rows:
        if not pid.isdigit():
            continue
        try:
            if sys.platform == 'darwin':
                subprocess.run(['kill', '-9', pid], capture_output=True, timeout=10)
            else:
                subprocess.run(['taskkill', '/PID', pid, '/F', '/T'], capture_output=True, timeout=10, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            if log:
                log(f'[浏览器] 已清理残留 Chrome PID {pid}')
        except Exception as e:
            logger.debug('清理残留 Chrome 失败 PID %s: %s', pid, e)
            continue

def _endpoint_alive(profile):
    '''profile 的 DevToolsActivePort 还能连上，说明同 profile 还有 Chrome 活着。'''

    try:
        path = PROFILE_ROOT / profile / 'DevToolsActivePort'
        port = int(path.read_text(encoding='utf-8', errors='replace').splitlines()[0].strip())
        url = f'http://127.0.0.1:{port}/json/version'
        with urllib.request.urlopen(url, timeout=1.5) as resp:
            return resp.status == 200
    except Exception:
        return False

def _cleanup_ghost(profile, log=None):
    '''启动前自检：同 profile 还有 Chrome（上一轮崩溃残留）就先清掉。

    只清命令行里明确带 `profiles\\<profile>` 的 chrome.exe；别的 Chrome 不动。
    '''

    if not _endpoint_alive(profile):
        return
    rows = _profile_holders(profile)
    if not rows:
        raise ProfileBusyError(f'登录态 {profile} 的 Chrome 还在运行（DevTools 端口可连），但拿不到命令行；请手动关掉这个采集窗口再试')
    _kill_holders(rows, log)
    deadline = time.time() + 8
    while time.time() < deadline and _endpoint_alive(profile):
        time.sleep(0.4)
    if _endpoint_alive(profile):
        raise ProfileBusyError(f'登录态 {profile} 清理后仍被占用：' + '；'.join((f'PID {p}' for p, _c in rows)))

def _clear_running_loop():
    '''清掉当前线程残留的「事件循环运行中」标记。'''

    try:
        asyncio._set_running_loop(None)
        return True
    except Exception:
        return False

def _start_pw():
    '''启动 Playwright；线程被上一轮的失败搞脏时先清标记再进一次。'''

    try:
        return sync_playwright().start()
    except Exception as e:
        if 'asyncio loop' not in str(e) or not _clear_running_loop():
            raise
        return sync_playwright().start()

def _stop_pw(pw):
    '''停 Playwright。停失败也不向外抛，顺手把线程标记清掉。'''

    if pw is None:
        return
    try:
        pw.stop()
        return
    except Exception:
        _clear_running_loop()

def _lock_file(profile):
    return PROFILE_ROOT / profile / '.agent_collect.lock'

def devtools_endpoint(profile, timeout=8.0):
    '''读 Chrome 写出的 DevToolsActivePort，返回 CDP 端点（http://127.0.0.1:端口）。

    为什么要它：Playwright 同步 API 只能在创建它的线程里用，而并发采集要求
    每间直播间各有一个线程驱动自己的标签页。唯一既「只开一个浏览器/一份
    profile」又能多线程的办法，是各线程用自己的 Playwright 通过 CDP 连到
    同一个 Chrome 进程 —— 这里就是那条连接地址。
    '''

    path = PROFILE_ROOT / profile / 'DevToolsActivePort'
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            lines = path.read_text(encoding='utf-8', errors='replace').splitlines()
            port = (lines[0] or '').strip() if lines else ''
            if port.isdigit() and int(port) > 0:
                return f'http://127.0.0.1:{port}'
        except Exception:
            pass
        time.sleep(0.2)
    return ''

def _profile_lock(profile):
    '''同一份 profile 同时只允许一个进程打开（采集、扫码登录都算）。

    撞车时 Chrome 会直接 exitCode=21 退出，Playwright 只报一句
    TargetClosedError，完全看不出是「登录态被另一个进程占着」。
    这里用系统文件锁提前拦住，报一句能看懂的话；锁随进程退出自动
    释放，不会留下死锁。
    '''

    with _STATE_LOCK:
        held = _PROFILE_LOCKS.get(profile)
        if held is not None:
            return held
    path = _lock_file(profile)
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, 'a+b')
    try:
        fh.seek(0)
        if msvcrt is not None:
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        rows = _profile_holders(profile)
        detail = '；'.join((f'PID {p}：{c[:160]}' for p, c in rows)) if rows else '（拿不到命令行）'
        raise ProfileBusyError(f'登录态 {profile} 正被另一个进程占用（开了两个程序窗口，或者扫码登录窗口还开着）：{detail}。先关掉那一处再试')
    with _STATE_LOCK:
        _PROFILE_LOCKS[profile] = fh
    return fh

def _profile_unlock(profile):
    with _STATE_LOCK:
        fh = _PROFILE_LOCKS.pop(profile, None)
    if fh is None:
        return
    try:
        fh.seek(0)
        if msvcrt is not None:
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        fh.close()
    except OSError:
        return

def _launch_error(label, profile, e):
    text = f'{label} 启动失败：{type(e).__name__}: {e}'
    if 'exitCode=21' in str(e):
        rows = _profile_holders(profile)
        detail = '；'.join((f'PID {p}' for p, _c in rows))
        text += '\n同一份登录态被另一个 Chrome 进程占着：把另一个采集窗口或扫码登录窗口关掉，再试一次'
        if detail:
            text += f'（占用进程：{detail}）'
    return text

def launch(profile, headless=True, maximized=False, log=None):
    '''返回 (playwright, context)。调用方负责 close()。

    maximized=True：只给扫码登录用，窗口最大化、viewport=真实窗口大小。
    登录页的扫码/手机号面板在页面右侧，窗口不够宽就看不见，所以登录时
    不能套固定视口。

    取数/截图一律走 else 这条分支：viewport 固定 1920x1080。
    viewport 是 Playwright 的 Emulation 覆盖，不是"窗口要多大" ——
    物理屏只有 1280 宽也照样能拿到 1920x1080 的页面和截图，实测
    窗口 1455x915 时 innerWidth 仍是 1920、截图仍是 1920x1080。
    device_scale_factor 也钉死 1：不然系统缩放 125%/150% 时截图会被放大，
    同一套点位在不同电脑上就对不上了。

    chromium_sandbox=True：Playwright 默认会加 --no-sandbox，Chrome 顶部
    也会弹「不受支持的命令行标记」那条警告。打开沙箱后这条警告消失。

    指纹（live/fingerprint.py）：每次会话按 profile 记一次数，UA 用本机
    Chrome 的真实版本；时区/语言显式钉死，客户机时区不是上海也一致。
    '''

    try:
        try:
            with _STATE_LOCK:
                st = _PROFILE_STATE.get(profile)
                if st and _ctx_alive(st['ctx']):
                    if st['thread'] == threading.get_ident():
                        _CTX_REFS[id(st['ctx'])] = _CTX_REFS.get(id(st['ctx']), 1) + 1
                        if log:
                            log(f'[浏览器] 复用已打开的 {profile}')
                        guard.release()
                        return st['pw'], st['ctx']
                    raise ProfileBusyError(f'登录态 {profile} 正被本进程线程「{st['thread_name']}」占用（一个 profile 只能有一个 Chrome）。先停止值守或关闭登录窗口，再试一次')
        finally:
            PROFILE_ROOT.mkdir(parents=True, exist_ok=True)
            profile = str(profile)
            guard = _guard_for(profile)
            if not guard.acquire(timeout=30):
                rows = _profile_holders(profile)
                raise ProfileBusyError(f'登录态 {profile} 正被本进程另一个线程启动/占用：' + ('；'.join((f'PID {p}' for p, _c in rows)) or '未拿到进程') + '。先停止值守/关闭登录窗口再试')
    finally:
        st = _PROFILE_STATE.get(profile)
        if st and _ctx_alive(st['ctx']):
            if st['thread'] == threading.get_ident():
                _CTX_REFS[id(st['ctx'])] = _CTX_REFS.get(id(st['ctx']), 1) + 1
                if log:
                    log(f'[浏览器] 复用已打开的 {profile}')
                guard.release()
    if st:
        _PROFILE_STATE.pop(profile, None)
        _CTX_REFS.pop(id(st['ctx']), None)
        _PW_OWNER.pop(id(st['ctx']), None)
    try:
        ctx = pw.chromium.launch_persistent_context(str(PROFILE_ROOT / profile), headless=headless, chromium_sandbox=True, args=args, **kwargs)
        ctx.add_init_script(STEALTH_INIT_JS)
    finally:
        try:
            _profile_lock(profile)
            try:
                _cleanup_ghost(profile, log)
                channel, label, major = browser_choice()
                fp = fp_mod.load_or_bump(profile, log=log)
                pw = _start_pw()
            except Exception:
                _profile_unlock(profile)
                raise
            args = []
            options = {'locale': fp.get('locale') or 'zh-CN', 'timezone_id': fp.get('timezone_id') or 'Asia/Shanghai'}
            ua = fp.get('user_agent') or ''
            if maximized and not headless:
                if sys.platform == 'darwin':
                    args += ['--window-size=1600,1000']
                else:
                    args += ['--start-maximized', '--window-position=0,0']
                options['viewport'] = None
            else:
                args += ['--window-size=1920,1080', '--remote-debugging-port=0']
                options['viewport'] = dict(VIEWPORT)
                options['device_scale_factor'] = 1
                if not ua:
                    if headless and major:
                        ua = fp_mod.ua_template().format(ver=f'{major}.0.0.0')
                if ua:
                    options['user_agent'] = ua
            if log:
                log(f'[浏览器] 使用 {label or '内置 Chromium'}' + (f'（主版本 {major}）' if major else ''))
            kwargs = dict(options)
            if channel:
                kwargs['channel'] = channel
            ctx = None
            last = None
            for attempt in (0, 1):
                break
        except Exception as e:
            last = e
            if ctx is not None:
                try:
                    ctx.close()
                except Exception:
                    pass
                ctx = None
            if attempt == 0 and type(e).__name__ == 'TargetClosedError':
                time.sleep(5)
                try:
                    pass
                finally:
                    guard.release()
        finally:
            guard.release()
    with _STATE_LOCK:
        _PW_OWNER[id(ctx)] = profile
        _PROFILE_STATE[profile] = {'pw': pw, 'ctx': ctx, 'thread': threading.get_ident(), 'thread_name': threading.current_thread().name}
        _CTX_REFS[id(ctx)] = 1
    guard.release()
    return pw, ctx

def close(pw, ctx):
    '''关浏览器 + 停 Playwright + 放掉 profile 锁。

    同一个 context 可能被同一线程 launch 复用多次，按引用计数只在最后一次
    真正关闭；每一步失败都只吞掉，别把 Playwright 线程标记弄脏。
    '''

    cid = id(ctx) if ctx is not None else None
    profile = _PW_OWNER.get(cid) if cid is not None else None
    with _STATE_LOCK:
        if cid is None or cid not in _CTX_REFS:
            pass
        else:
            refs = _CTX_REFS[cid] - 1
            _CTX_REFS[cid] = refs
            if refs > 0:
                return
        if profile:
            _PROFILE_STATE.pop(profile, None)
        if cid is not None:
            _PW_OWNER.pop(cid, None)
            _CTX_REFS.pop(cid, None)
    try:
        if ctx is not None:
            try:
                ctx.close()
            except Exception:
                pass
    finally:
        _stop_pw(pw)
        if profile:
            _profile_unlock(profile)

