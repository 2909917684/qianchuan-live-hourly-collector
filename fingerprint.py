'''自适应指纹层（最简可交付版，仅 B 模式）。

只做三件事：
  1. 每个 profile 存一份 fingerprint.json（UA / 视口 / 时区 / 语言 / 会话计数）；
  2. 每次开浏览器会话 counter + 1，到阈值就提示「建议重建 profile 换指纹」，
     不偷偷清登录态、不自动换 UA；
  3. 文件读不出 / 写不进就报错停下，不自动重建、不猜。

为什么不按原始方案轮换 UA / 视口：
  · 我们用的是本机真实 Chrome（channel="chrome"），TLS / JS 特性就是本机版本。
    UA 写 126 而浏览器自己报的 Sec-CH-UA 是 155，自相矛盾，比不换更显眼；
  · 视口必须固定 1920x1080：整点 / 素材截图和人工对账都按这个尺寸；
  · 同机换 UA / 视口改变不了 canvas、WebGL、字体，风控看到的还是同一台机器。
    真正换指纹只能换 profile（代价是重新扫码），所以这里做成「阈值到了提示人工重建」。

存储：app_data/live/profiles/<profile>/fingerprint.json
'''

import json
import os
import sys
from datetime import datetime
from pathlib import Path
try:
    import winreg
except ImportError:
    winreg = None
ROOT = Path(__file__).resolve().parent

def _data_dir():
    '''指纹存哪：源码运行时是 program/app_data/live，打包后跟着 exe 走。'''

    if os.environ.get('LC_LIVE_DATA'):
        return Path(os.environ['LC_LIVE_DATA'])
    home = os.environ.get('LIVE_BOARD_HOME')
    if home:
        return Path(home) / 'app_data' / 'live'
    if getattr(sys, 'frozen', False):
        return Path(sys.executable).resolve().parent / 'app_data' / 'live'
    return ROOT.parent / 'app_data' / 'live'

DATA = _data_dir()
PROFILE_ROOT = DATA / 'profiles'
VIEWPORT = {'width': 1920, 'height': 1080}
TIMEZONE = 'Asia/Shanghai'
LOCALE = 'zh-CN'
ROTATE_THRESHOLD = 40
REAL_UA_TMPL = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{ver} Safari/537.36'
MAC_UA_TMPL = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{ver} Safari/537.36'
MAC_BROWSERS = (('/Applications/Google Chrome.app', 'chrome', 'Google Chrome'), ('/Applications/Microsoft Edge.app', 'msedge', 'Microsoft Edge'))
DISCLAIMER = '【提示】指纹仅降低自动化特征，不能防风控；频繁换网络、短时间高频采集仍可能滑块、掉线、封号。'

class FingerprintError(Exception):
    '''指纹文件坏了 / 写不进去。调用方要停下并告警，不许自动重建。'''

def _log(text):
    print(text, flush=True)

def ua_template():
    '''当前系统该用的 UA 模板（Mac 版本号一样，平台段不同）。'''

    if sys.platform == 'darwin':
        return MAC_UA_TMPL
    return REAL_UA_TMPL

def mac_app_version(app_path):
    '''读 macOS 应用包 Info.plist 的版本号，返回主版本；读不到返回空串。'''

    try:
        import plistlib
        with open(Path(app_path) / 'Contents' / 'Info.plist', 'rb') as f:
            ver = str(plistlib.load(f).get('CFBundleShortVersionString') or '')
    except Exception:
        return ''
    return ver.split('.')[0]

def mac_browser():
    '''macOS 上装了哪个浏览器：(channel, 显示名, 主版本号)；都没装返回空。'''

    for path, channel, label in MAC_BROWSERS:
        if Path(path).is_dir():
            return channel, label, mac_app_version(path)
    return ('', '', '')

def chrome_major():
    '''本机 Chrome 的 Chromium 主版本号；没装 Chrome 就用 Edge 的。

    browser.py 在没有 Chrome 的电脑上会改用 Edge，UA 里的版本号
    必须跟着选中的浏览器走，不能写死 Chrome 的版本。
    '''

    if sys.platform == 'darwin':
        return mac_browser()[2]
    if winreg is None:
        return ''
    for root, subkey in (winreg.HKEY_CURRENT_USER, 'Software\\Google\\Chrome\\BLBeacon'), (winreg.HKEY_LOCAL_MACHINE, 'Software\\Google\\Chrome\\BLBeacon'), (winreg.HKEY_CURRENT_USER, 'Software\\Microsoft\\Edge\\BLBeacon'), (winreg.HKEY_LOCAL_MACHINE, 'Software\\Microsoft\\Edge\\BLBeacon'):
        try:
            with winreg.OpenKey(root, subkey) as key:
                pass
        except OSError:
            continue
        return str(winreg.QueryValueEx(key, 'version')[0]).split('.')[0]
    return ''

def _default_fingerprint(profile):
    major = chrome_major()
    ua = ua_template().format(ver=f'{major}.0.0.0') if major else ''
    return {'profile': profile, 'finger_id': f'fp_{profile}', 'counter': 0, 'threshold': ROTATE_THRESHOLD, 'user_agent': ua, 'viewport': dict(VIEWPORT), 'timezone_id': TIMEZONE, 'locale': LOCALE, 'rebuild_advised': False, 'created_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'), 'updated_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S')}

def _fp_path(profile):
    return PROFILE_ROOT / str(profile) / 'fingerprint.json'

def _atomic_write(path, data):
    '''先写 .tmp 再 os.replace：采集中途崩了也不会留半截 JSON。'''

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.json.tmp')
    try:
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except OSError as e:
        raise FingerprintError(f'指纹写不进去（{path}）：{e}')

def _ua_major(ua):
    '''UA 里 Chrome/ 后面的主版本号；取不到返回空串。'''

    try:
        return (ua or '').split('Chrome/')[1].split('.')[0]
    except Exception:
        return ''

def load_or_bump(profile, log=None):
    '''读指纹并给会话计数 + 1；文件不存在就创建，读坏了直接报错。'''

    emit = log or _log
    path = _fp_path(profile)
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
            if not isinstance(data, dict) or 'finger_id' not in data:
                raise ValueError('字段不全')
        except Exception as e:
            raise FingerprintError(f'指纹文件读不出来（{path}）：{type(e).__name__}: {e}；按规则不自动重建，请人工检查或删除后重新扫码')
        major = chrome_major()
        old_ua = data.get('user_agent') or ''
        old_major = _ua_major(old_ua)
        wrong_os = sys.platform == 'darwin' and 'Windows NT' in old_ua
        if major:
            if wrong_os or old_major and old_major != major:
                data['user_agent'] = ua_template().format(ver=f'{major}.0.0.0')
                if wrong_os:
                    emit('[指纹] UA 还是 Windows 的（换了系统），已按 macOS 重写')
                else:
                    emit(f'[指纹] 本机浏览器已升级到 {major}（原 UA {old_major}），UA 版本号已同步')
        data['counter'] = int(data.get('counter') or 0) + 1
        threshold = int(data.get('threshold') or ROTATE_THRESHOLD)
        if data['counter'] >= threshold:
            data['counter'] = 0
            data['rebuild_advised'] = True
            emit(f'[WARN] profile {profile} 已用满 {threshold} 次会话：指纹建议重建（换新 profile 需要重新扫码，程序不会自动动登录态）')
    else:
        data = _default_fingerprint(profile)
    data['updated_at'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    _atomic_write(path, data)
    emit(f'[指纹] profile={profile} finger_id={data.get('finger_id')} counter={data.get('counter')}/{data.get('threshold')}')
    return data

if __name__ == '__main__':
    target = sys.argv[1] if len(sys.argv) > 1 else 'compass_1'
    print(json.dumps(load_or_bump(target), ensure_ascii=False, indent=2))
