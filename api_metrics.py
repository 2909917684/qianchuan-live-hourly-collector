'''千川官方 API 取数（15 分钟用）：一个时间窗内的消耗 / 优惠券 / 补贴 / 成交。

为什么不用截图取这四个数：截图要开浏览器、要认字，慢且有误差；
官方接口 5~10 分钟更新一次，15 分钟节奏够用。截图只留作每小时存档。

字段用的是和老程序完全一致的那套（stat_cost 等），不混 stat_cost_for_roi2 ——
混了会报 50000 字段错误，或拿到口径不同的数。
'''

import json
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path
ROOT = Path(__file__).resolve().parent
WS = ROOT.parent
sys.path.insert(0, str(WS))
sys.path.insert(0, str(ROOT))
import ec_config
from qianchuan_api import (ACCOUNT_FIELDS, ApiError, PATH_ALL_PROMOTION, QianchuanClient, extract_metrics)
SCENES = ('UNI_PROJECT', 'OVERALL_PROJECT')

def window(now=None, minutes=15):
    '''默认取"刚过去的 15 分钟"，整到 5 分钟刻度（接口只认这个粒度）。'''

    now = now or datetime.now()
    end = now.replace(second=0, microsecond=0)
    end -= timedelta(minutes=end.minute % 5)
    start = end - timedelta(minutes=minutes)
    return start, end

def _enabled():
    '''千川 API 总开关（默认关闭）；config.json 里设 true 恢复。

    关掉后这里直接抛「已关闭」，调用方会记成“本轮未使用千川 API”，
    不会发请求，也不会被误判成取数失败。
    '''

    try:
        conf = json.loads((ec_config.PROGRAM_DIR / 'app_data' / 'config.json').read_text(encoding='utf-8'))
        val = conf.get('qianchuan_api_enabled', False)
    except Exception:
        return False
    if isinstance(val, str):
        return val.strip().lower() in ('1', 'true', 'yes', 'on')
    return bool(val)

def fetch(aavid, start, end, account='fangzhou_1'):
    '''日累计口径（这个通道只认整天，窄窗口返回 0）。

    注意 GMV：接口给的是千川「净成交金额」口径，**不是**飞书表里那列
    「百应大屏gmv」。百应大屏的用户支付金额只能从罗盘/百应页面读，
    绝不能拿这个数填过去 —— 老程序就是这么读错的。
    所以这里只产出 gmv，不产出 pay_amount。
    '''

    if not _enabled():
        raise RuntimeError('千川 API 已关闭（config.json 的 qianchuan_api_enabled=false）')
    cfg = ec_config.load()
    token = ''
    try:
        old = json.loads((ec_config.PROGRAM_DIR / 'app_data' / 'config.json').read_text(encoding='utf-8'))
        token = str(old.get('qianchuan_token') or '').strip()
    except Exception:
        token = ''
    if not token:
        token = (ec_config.account(cfg, account) or {}).get('token') or ''
    if not token:
        raise RuntimeError(f'{account} 没有配置 token')
    client = QianchuanClient(token)
    start_s = start.strftime('%Y-%m-%d %H:%M:%S')
    end_s = end.strftime('%Y-%m-%d %H:%M:%S')
    attempts = []
    best = None
    for scene in SCENES:
        def build(fields, scene=scene):
            return {'advertiser_id': str(aavid), 'start_time': start_s, 'end_time': end_s, 'adlab_scene': scene, 'marketing_goal': 'ALL', 'order_platform': 'ALL', 'fields': fields}

        try:
            payload, used, degraded = client._report(PATH_ALL_PROMOTION, build, ACCOUNT_FIELDS)
        except ApiError as e:
            attempts.append(f'{scene}: {e.display()}')
            continue
        metrics = extract_metrics(payload)
        row = {'scene': scene, 'values': metrics, 'fields': used, 'degraded': degraded}
        attempts.append(f'{scene}: 消耗 {metrics.get('cost', 0):.2f}' + ('（字段降级）' if degraded else ''))
        if best is None:
            best = row
        if not (metrics.get('cost') or 0) > 0:
            continue
        best = row
        break
    if best is None:
        raise ApiError('；'.join(attempts) or '两个通道都没返回')
    return {'aavid': str(aavid), 'start': start_s, 'end': end_s, 'channel': best['scene'], 'attempts': attempts, 'values': {k: round(float(v), 2) for k, v in best['values'].items()}}

LIVE_SCREEN_TOPIC = 'OVERALL_ROI_LIVE_MATERIAL_LIVE'
LIVE_SCREEN_DIMS = ['roi2_material_anchor_name', 'anchor_id']
LIVE_SCREEN_METRICS = ['stat_cost_for_roi2_fork', 'total_pay_order_gmv_include_coupon_for_roi2_fork', 'total_pay_order_count_for_roi2_fork']
LIVE_SCREEN_FILTERS = [{'field': 'adlab_mode_fork', 'type': 1, 'operator': 7, 'values': ['1']}], [{'field': 'roi2_material_type_v3', 'type': 1, 'operator': 7, 'values': ['4']}], [{'field': 'ecp_app_id', 'type': 1, 'operator': 7, 'values': ['1']}]

def _token(account='fangzhou_1'):
    '''设置页那一份 qianchuan_token 优先，企业版配置兜底。'''

    try:
        old = json.loads((ec_config.PROGRAM_DIR / 'app_data' / 'config.json').read_text(encoding='utf-8'))
        token = str(old.get('qianchuan_token') or '').strip()
    except Exception:
        token = ''
    if not token:
        token = (ec_config.account(ec_config.load(), account) or {}).get('token') or ''
    return str(token or '').strip()

def _cell(value):
    '''报表单元格 {Value, ValueStr} → 数字/字符串。'''

    if isinstance(value, dict):
        got = value.get('Value')
        if got is None:
            got = value.get('ValueStr')
        return got
    return value

def _num(value):
    try:
        return float(_cell(value))
    except (TypeError, ValueError):
        return

def read_live_screen(room, start_time, end_time, anchor_id='', log=None):
    '''按 [start_time, end_time] 读「直播间画面」的整体消耗/整体成交金额。

    返回 {"ok","cost","gmv","orders","rows","range","error"}。
    时间格式 yyyy-MM-dd HH:mm:ss；跨天/38 小时长场次直接传开播时间即可。
    '''

    say = log or (lambda _t: None)
    aavid = str(room.get('aavid') or '').strip()
    if not aavid:
        return {'ok': False, 'error': '这间没有投放账户ID'}
    if not start_time or not end_time:
        return {'ok': False, 'error': '没有开播时间/结束时间'}
    token = _token()
    if not token:
        return {'ok': False, 'error': '没配千川 Access-Token'}
    client = QianchuanClient(token)
    last = ''
    for filters in LIVE_SCREEN_FILTERS:
        try:
            payload = client.uni_material_report(aavid, data_topic=LIVE_SCREEN_TOPIC, dimensions=LIVE_SCREEN_DIMS, metrics=LIVE_SCREEN_METRICS, filters=filters, order_by=[{'field': LIVE_SCREEN_METRICS[0], 'type': 2}], start_time=str(start_time), end_time=str(end_time), page=1, page_size=50)
        except ApiError as e:
            last = e.display()
        rows = ((payload or {}).get('data') or {}).get('rows') or []
        want_id = str(anchor_id or '').strip()
        want_name = re.sub('[\\s\\u3000]', '', str(room.get('name') or ''))
        hit = None
        for item in rows:
            dim = item.get('dimensions') or {}
            row_id = str(_cell(dim.get('anchor_id')) or '').strip()
            row_name = str(_cell(dim.get('roi2_material_anchor_name')) or '')
            if want_id and row_id == want_id:
                hit = item
                break
            if want_id:
                continue
            if not want_name:
                continue
            if want_name in re.sub('[\\s\\u3000]', '', row_name):
                hit = item
        if hit is None:
            names = [str(_cell((i.get('dimensions') or {}).get('roi2_material_anchor_name')) or '') for i in rows]
            last = f'返回里没有这间（anchor_id={want_id or '-'}；返回 {names[:6]}）'
            continue
        met = hit.get('metrics') or {}
        cost = _num(met.get('stat_cost_for_roi2_fork'))
        gmv = _num(met.get('total_pay_order_gmv_include_coupon_for_roi2_fork'))
        if cost is None or gmv is None:
            last = f'指标没返回（cost={cost} gmv={gmv}）'
            continue
        say(f'API 直播间画面 {start_time} ~ {end_time}：整体消耗 {cost:,.2f} / 整体成交金额 {gmv:,.2f}')
        return {'ok': True, 'cost': round(cost, 2), 'gmv': round(gmv, 2), 'orders': _num(met.get('total_pay_order_count_for_roi2_fork')), 'range': f'{start_time}~{end_time}', 'row': {k: _cell(v) for k, v in (hit.get('dimensions') or {}).items()}}
    return {'ok': False, 'error': last or 'API 没返回可用的数据'}

if __name__ == '__main__':
    import json
    aavid = sys.argv[1] if len(sys.argv) > 1 else '1000000000000001'
    s, e = window()
    try:
        print(json.dumps(fetch(aavid, s, e), ensure_ascii=False, indent=2))
    except ApiError as exc:
        print(f'接口报错 code={exc.code} {exc.message}')
