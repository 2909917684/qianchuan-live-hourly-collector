'''取数点自愈的守卫（RSI 窄版·C 档）。

采集每轮都会按标签重新找取数点，但"找到并读到一个数"不等于"这个位置可信"：
OCR 可能把隔壁卡片的数认到本格，页面上移时旧坐标也可能读到一个看着正常的错值。
所以坐标要写回配置之前，先过三道闸：
  1. 值要能解析，且跟上一轮同键的值在合理范围内（金额涨/跌、百分比跳变）；
  2. 位移超过 25px 才记一次"移动"，旧坐标留作回滚点；
  3. 移动后的下一轮如果这个键还是「识别异常/未定点」，就把旧坐标回滚，
     报给人工重新定点 —— 宁可回到老位置，也不让一个坏坐标一直用下去。

状态存在 app_data/point_state.json（按账号分），只在窗口 OCR 模式用；
无头模式读 DOM，不涉及坐标。
'''

import json
from datetime import datetime
from pathlib import Path
from config_manager import get_app_dir
STATE_PATH = get_app_dir() / 'point_state.json'
MOVE_EPS = 25
ROLLBACK_FAILS = 2
CUMULATIVE_KEYS = {'cost', 'coupon', 'subsidy', 'pay_amount', 'refund_amount'}
PERCENT_KEYS = {'refund_rate'}
MONEY_KEYS = CUMULATIVE_KEYS
RATIO_KEYS = {'roi', 'roi_5min', 'cost_5min'}

def _num(text):
    if text is None:
        return
    raw = str(text).strip().replace(',', '').replace('，', '')
    raw = raw.replace('%', '').replace('￥', '').replace('¥', '')
    try:
        return float(raw)
    except ValueError:
        return

def _limits(key):
    if key in PERCENT_KEYS:
        return (0.5, 10.0)
    if key in RATIO_KEYS:
        return (0.5, 1.5)
    return (0.5, 500.0)

def accept_move(key, old_text, new_text):
    '''新坐标读到的值能不能信？返回 (ok, 原因)。没基线时一律放行。'''

    new_value = _num(new_text)
    if new_value is None:
        return (False, '新位置读不出数字')
    old_value = _num(old_text)
    if old_value is None:
        return (True, '')
    rel, absolute = _limits(key)
    diff = abs(new_value - old_value)
    if key in CUMULATIVE_KEYS and new_value < old_value * 0.5 and old_value > 50:
        return False, f'比上一轮小太多（{old_value}→{new_value}）'
    if diff > max(absolute, abs(old_value) * rel):
        return False, f'变化过大（{old_value}→{new_value}）'
    return (True, '')

def _load_all():
    try:
        return json.loads(STATE_PATH.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}
    except Exception:
        return {}

def load_state(account):
    '''取这个账号的自愈状态（{键: {x,y,prev,moved_at,fails}}）。'''

    data = _load_all()
    state = data.get(str(account or '')) or {}
    if isinstance(state, dict):
        return state
    return {}

def save_state(account, state):
    try:
        data = _load_all()
        data[str(account or '')] = state or {}
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_PATH.with_suffix('.json.tmp')
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
        tmp.replace(STATE_PATH)
        return
    except Exception:
        return

def note_move(state, key, old_xy, new_xy):
    '''记一次坐标移动：旧坐标留作回滚点。'''

    item = state.setdefault(key, {})
    if not item.get('prev'):
        if old_xy:
            item['prev'] = [int(old_xy[0]), int(old_xy[1])]
    item['x'], item['y'] = int(new_xy[0]), int(new_xy[1])
    item['moved_at'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    item['fails'] = 0

def note_result(state, key, ok):
    '''记一次读数结果；连续失败到阈值就返回要回滚的坐标。'''

    item = state.get(key)
    if not item:
        return
    if ok:
        item['fails'] = 0
        item.pop('prev', None)
        return
    item['fails'] = int(item.get('fails') or 0) + 1
    prev = item.get('prev')
    if item['fails'] >= ROLLBACK_FAILS and prev:
        item['x'], item['y'] = int(prev[0]), int(prev[1])
        item.pop('prev', None)
        item['fails'] = 0
        item['rolled_at'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        return int(prev[0]), int(prev[1])

