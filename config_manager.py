import json
import os
import threading
from pathlib import Path
from log_setup import get_logger
logger = get_logger('config_manager')
_app_dir = None
_app_lock = threading.Lock()

def get_app_dir():
    global _app_dir
    if _app_dir is None:
        if _app_lock.acquire(blocking=False):
            try:
                home = os.environ.get('LIVE_BOARD_HOME')
                if home:
                    base = Path(home)
                elif hasattr(__import__('sys'), 'frozen') and __import__('sys').frozen:
                    base = Path(__import__('sys').executable).parent
                else:
                    base = Path(__file__).resolve().parent
                _app_dir = base / 'app_data'
                _app_dir.mkdir(parents=True, exist_ok=True)
            finally:
                _app_lock.release()
            return _app_dir
        while _app_dir is None:
            import time
            time.sleep(0.05)
    return _app_dir

DEFAULT_ACCOUNT = {'name': '默认账号', 'collect_15min': True, 'collect_enabled': True, 'collect_all_day': True, 'collect_start': '09:00', 'collect_end': '23:00', 'switch_enabled': False, 'switch_url': '', 'window_a': None, 'window_b': None, 'window_c': None, 'advertiser_id': '', 'advertiser_name': '', 'data_points': [{'key': 'cost', 'name': '总消耗', 'region': 'A', 'x': 0, 'y': 0}, {'key': 'coupon', 'name': '千川智能优惠卷', 'region': 'A', 'x': 0, 'y': 0}, {'key': 'subsidy', 'name': '平台补贴金额', 'region': 'A', 'x': 0, 'y': 0}, {'key': 'refund_rate', 'name': '退货率', 'region': 'B', 'x': 0, 'y': 0}, {'key': 'pay_amount', 'name': '百应大屏GMV', 'region': 'B', 'x': 0, 'y': 0}, {'key': 'chart_hover', 'name': '图表悬停点', 'region': 'A', 'x': 0, 'y': 0}, {'key': 'roi_5min', 'name': '提示框·综合ROI', 'region': 'A', 'x': 0, 'y': 0}, {'key': 'cost_5min', 'name': '提示框·综合成本', 'region': 'A', 'x': 0, 'y': 0}, {'key': 'legend_cost', 'name': '图例·综合成本', 'region': 'A', 'x': 0, 'y': 0}, {'key': 'mat_tab', 'name': '素材表现标签页', 'region': 'A', 'x': 0, 'y': 0}, {'key': 'mat_fullscreen', 'name': '素材表现·全屏按钮', 'region': 'A', 'x': 0, 'y': 0}, {'key': 'mat_period', 'name': '数据周期下拉', 'region': 'A', 'x': 0, 'y': 0}, {'key': 'mat_hour', 'name': '数据周期·近一小时', 'region': 'A', 'x': 0, 'y': 0}], 'refresh_points': {'a': [0, 0], 'b': [0, 0]}}
SCHEMA_VERSION = 3
POINT_NAMES = {'cost': '总消耗', 'coupon': '千川智能优惠卷', 'subsidy': '平台补贴金额', 'refund_rate': '退货率', 'pay_amount': '百应大屏GMV', 'chart_hover': '图表悬停点', 'roi_5min': '提示框·综合ROI', 'cost_5min': '提示框·综合成本', 'legend_cost': '图例·综合成本', 'mat_tab': '素材表现标签页', 'mat_fullscreen': '素材表现·全屏按钮', 'mat_period': '数据周期下拉', 'mat_hour': '数据周期·近一小时'}
HOVER_ONLY_KEYS = ('chart_hover',)
TOOLTIP_KEYS = ('roi_5min', 'cost_5min')
CLICK_ONLY_KEYS = ('legend_cost', 'mat_tab', 'mat_fullscreen', 'mat_period', 'mat_hour')
MATERIAL_KEYS = ('mat_tab', 'mat_fullscreen', 'mat_period', 'mat_hour')

class ConfigManager:
    def __init__(self):
        self._path = get_app_dir() / 'config.json'
        self._data = {}
        self.load()

    def load(self):
        if self._path.exists():
            try:
                with open(self._path, 'r', encoding='utf-8') as f:
                    self._data = json.load(f)
            except Exception:
                self._data = {}
        if 'accounts' not in self._data or not self._data['accounts']:
            self._data['accounts'] = [json.loads(json.dumps(DEFAULT_ACCOUNT))]
        if 'current_account_index' not in self._data:
            self._data['current_account_index'] = 0
        if 'schedule_enabled' not in self._data:
            self._data['schedule_enabled'] = False
        if 'sched_first_account' not in self._data:
            self._data['sched_first_account'] = ''
        if 'qianchuan_token' not in self._data:
            self._data['qianchuan_token'] = ''
        self._migrate()

    def _migrate(self):
        '''把老配置补齐成当前结构，并把取数点显示名统一到用户口径。'''

        changed = False
        if 'feishu_url' not in self._data:
            url = ''
            for acc in self.accounts:
                if not str(acc.get('feishu_url', '') or '').strip():
                    continue
                url = acc['feishu_url']
                break
            self._data['feishu_url'] = url
            changed = True
        if self._data.get('schema_version', 1) < SCHEMA_VERSION:
            for acc in self.accounts:
                for k in ('anchor_a', 'anchor_b', 'window_title_a', 'window_title_b', 'region_a', 'region_b'):
                    if acc.pop(k, None) is not None:
                        changed = True
            self._data['schema_version'] = SCHEMA_VERSION
            changed = True
        for acc in self.accounts:
            for k in ('collect_15min', 'collect_enabled', 'collect_all_day', 'collect_start', 'collect_end', 'switch_enabled', 'switch_url', 'window_a', 'window_b', 'window_c', 'advertiser_id', 'advertiser_name'):
                if k not in acc:
                    acc[k] = DEFAULT_ACCOUNT[k]
                    changed = True
            rp = acc.get('refresh_points')
            if not isinstance(rp, dict):
                acc['refresh_points'] = json.loads(json.dumps(DEFAULT_ACCOUNT['refresh_points']))
                changed = True
            else:
                for side in ('a', 'b'):
                    if not isinstance(rp.get(side), list) or len(rp[side]) != 2:
                        rp[side] = [0, 0]
                        changed = True
            if acc.pop('collect_minute', None) is not None:
                changed = True
            points = acc.get('data_points')
            if not points:
                acc['data_points'] = json.loads(json.dumps(DEFAULT_ACCOUNT['data_points']))
                changed = True
                continue
            have = {p.get('key') for p in points}
            for default in DEFAULT_ACCOUNT['data_points']:
                if default['key'] not in have:
                    points.append(json.loads(json.dumps(default)))
                    changed = True
            for p in points:
                new_name = POINT_NAMES.get(p.get('key'))
                if not new_name:
                    continue
                if p.get('name') != new_name:
                    p['name'] = new_name
                    changed = True
            continue
        if changed:
            self.save()

    def save(self):
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with open(self._path, 'w', encoding='utf-8') as f:
                json.dump(self._data, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.error('保存配置失败：%s: %s', type(e).__name__, e)

    def reset(self):
        '''把配置恢复成刚装好的样子（账号、飞书密钥、表格链接全没）。

        发人之前用。删不掉 config.json（被占用）就返回 False，
        免得嘴上说清干净了、包里还带着老密钥。
        '''

        if self._path.exists():
            try:
                self._path.unlink()
            except Exception:
                return False
        self._data = {}
        self.load()
        self.save()
        return True

    def get(self, key, default=None):
        return self._data.get(key, default)

    def set(self, key, val):
        self._data[key] = val
        self.save()

    @property
    def accounts(self):
        return self._data.setdefault('accounts', [])

    def get_current_account(self):
        idx = self._data.get('current_account_index', 0)
        accts = self.accounts
        if 0 <= idx:
            if idx < len(accts):
                return accts[idx]
        if accts:
            return accts[0]
        return json.loads(json.dumps(DEFAULT_ACCOUNT))

    def set_current_account(self, idx):
        self._data['current_account_index'] = idx
        self.save()

    def add_account(self, name):
        new_acc = json.loads(json.dumps(DEFAULT_ACCOUNT))
        new_acc['name'] = name
        self.accounts.append(new_acc)
        self._data['current_account_index'] = len(self.accounts) - 1
        self.save()

    def remove_account(self, idx):
        if 0 <= idx < len(self.accounts):
            self.accounts.pop(idx)
            if self._data['current_account_index'] >= len(self.accounts):
                self._data['current_account_index'] = len(self.accounts) - 1
            self.save()

    def rename_account(self, idx, new_name):
        '''只改名字。截图目录 / Excel 工作表 / 数据库记录由调用方一起搬。'''

        if 0 <= idx < len(self.accounts):
            self.accounts[idx]['name'] = new_name
            self.save()


