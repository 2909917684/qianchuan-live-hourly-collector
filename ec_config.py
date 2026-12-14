'''企业版配置读写。

硬约束（别再用账户名猜店铺）：
  · 店铺归属只认 rooms[].store；
  · 一个罗盘登录能看到哪些直播间由平台权限决定，可能跨店，所以
    compass_key 只表示"用哪个登录态打开"，不等于店铺；
  · 账户名、直播间名只当线索，必须人工确认后才 confirmed=True。
'''

import json
import os
import sys
from pathlib import Path

def program_dir():
    '''程序目录：打包后是 exe 所在目录，源码运行是 program/。

    打包成单文件后 __file__ 指向临时解压目录，照它找配置会找不到，
    所以一律以 sys.executable 为准（跟 config_manager 的口径一致）。
    网页版 exe 放在项目根目录时，web_app 会设 LIVE_BOARD_HOME 指向旁边的
    program/（老配置、Excel 都在那儿），这里跟着它走，两边才不会用两套数据。
    '''

    home = os.environ.get('LIVE_BOARD_HOME')
    if home:
        return Path(home)
    if getattr(sys, 'frozen', False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent

PROGRAM_DIR = program_dir()
DATA = PROGRAM_DIR / 'app_data' / 'live'
CONFIG_PATH = DATA / 'config.json'
DEFAULT_STORES = [{'key': 'beauty', 'name': '美妆', 'compass_shop': '示例品牌美妆旗舰店'}, {'key': 'official', 'name': '官方旗舰店', 'compass_shop': '示例品牌 官方旗舰店'}, {'key': 'skincare', 'name': '护肤', 'compass_shop': '示例品牌护肤旗舰店'}]
DEFAULT_COMPASS_ACCOUNTS = [{'key': 'compass_1', 'label': '罗盘-通用（可切三店）', 'profile': 'compass_1', 'login_url': 'https://compass.jinritemai.com/shop/live-overview', 'entry_url': 'https://compass.jinritemai.com/shop/live-overview'}]
DEFAULT_FANGZHOU_ACCOUNTS = [{'key': 'fangzhou_1', 'label': '方舟1', 'profile': 'fangzhou_1', 'token': '', 'login_url': 'https://agent.oceanengine.com/admin/optimizeModule/dataSummary/bidding/bidding-adv', 'entry_url': 'https://agent.oceanengine.com/admin/optimizeModule/dataSummary/bidding/bidding-adv'}]

def default_config():
    return {'schema_version': 1, 'stores': [dict(s) for s in DEFAULT_STORES], 'rooms': [], 'groups': [], 'compass_accounts': [dict(a) for a in DEFAULT_COMPASS_ACCOUNTS], 'fangzhou_accounts': [dict(a) for a in DEFAULT_FANGZHOU_ACCOUNTS]}

def _fill_defaults(cfg):
    '''补上缺失的店铺/登录账号，并写回文件。

    别人电脑上第一次运行、或者刚点完「一键清除登录数据」，配置里
    compass_accounts / fangzhou_accounts 是空的 —— 不补的话点扫码登录
    会报「配置里没有账号 compass_1」，方舟和罗盘都进不去。
    '''

    changed = False
    if not cfg.get('stores'):
        cfg['stores'] = [dict(s) for s in DEFAULT_STORES]
        changed = True
    if not cfg.get('compass_accounts'):
        cfg['compass_accounts'] = [dict(a) for a in DEFAULT_COMPASS_ACCOUNTS]
        changed = True
    if not cfg.get('fangzhou_accounts'):
        cfg['fangzhou_accounts'] = [dict(a) for a in DEFAULT_FANGZHOU_ACCOUNTS]
        changed = True
    if changed:
        try:
            save(cfg)
        except OSError:
            pass
        return cfg
    return cfg

def load():
    '''读配置。第一次运行（还没有 config.json）就按默认骨架建一份。

    网页版 exe 单拷给别人时旁边没有现成的 app_data/live/config.json，
    这里要是直接抛 FileNotFoundError，首页和「录入直播间」都会打不开。
    骨架里必须带 compass_1 / fangzhou_1，否则扫码登录拿不到账号。
    '''

    try:
        with open(CONFIG_PATH, 'r', encoding='utf-8') as f:
            cfg = json.load(f)
    except FileNotFoundError:
        cfg = default_config()
        try:
            save(cfg)
        except OSError:
            pass
        return cfg
    return _fill_defaults(cfg)

def save(cfg):
    DATA.mkdir(parents=True, exist_ok=True)
    with open(CONFIG_PATH, 'w', encoding='utf-8') as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)

def account(cfg, key):
    '''按 key 找罗盘 / 方舟账号。'''

    for group in ('compass_accounts', 'fangzhou_accounts'):
        for item in cfg.get(group) or []:
            if item.get('key') != key:
                continue
            return item
    raise KeyError(f'配置里没有账号 {key}')

def store_name(cfg, key):
    for item in cfg.get('stores') or []:
        if item.get('key') != key:
            continue
        return item.get('name') or key
    return key

def compass_keys(cfg):
    return [a['key'] for a in cfg.get('compass_accounts') or []]

def fangzhou_keys(cfg):
    return [a['key'] for a in cfg.get('fangzhou_accounts') or []]

