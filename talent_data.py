'''达人数据：按「素材标题里的达人名字」筛素材，汇总条数与投放指标。

跟千川助手 V1.0 的「达人数据」页同一套口径（2026-10-29 版）：
  1. 条数按**账户素材库（视频库）**统计 —— 视频标题里含达人名字的都算，
     含已删除、含本区间 0 消耗的，跟千川「素材」页一致；
  2. 消耗等指标按本区间素材报表回填（全域素材报表 → 素材列表 → 素材报表
     三层依次退），报表里没有的记 0；
  3. 同一账户内同一素材只计一次；多个达人名字命中同一条素材时，总汇总去重。

这个模块只管算法和接口调用，不碰界面；界面在 ui/talent_page.py。
'''

import re
import time
from qianchuan_api import ApiError
TALENT_FIELDS = ['stat_cost', 'show_cnt', 'click_cnt', 'ctr', 'convert_cnt', 'conversion_rate', 'pay_order_amount', 'prepay_and_pay_order_roi', 'pay_order_count']
TALENT_OVERALL_TOPICS = ['OVERALL_ROI_LIVE_MATERIAL_VIDEO', 'OVERALL_ROI_PRODUCT_MATERIAL']
MATERIAL_TYPES = {'OVERALL_ROI_LIVE_MATERIAL_VIDEO': ['3'], 'OVERALL_ROI_PRODUCT_MATERIAL': ['3', '2']}
PREFERRED_METRICS = ['stat_cost_for_roi2', 'total_pay_order_gmv_include_coupon_for_roi2', 'total_pay_order_count_for_roi2', 'total_prepay_and_pay_order_roi2', 'live_watch_count_for_roi2_v2', 'live_show_count_for_roi2_v2', 'live_cvr_rate_for_roi2_v2', 'live_convert_rate_for_roi2_v2', 'product_click_count_for_roi2', 'product_show_count_for_roi2', 'product_cvr_rate_for_roi2', 'product_convert_rate_for_roi2']
TALENT_MAX_PAGES = 20
LIBRARY_MAX_PAGES = 24
LIBRARY_DELAY = 1.0
LIBRARY_RETRY_WAITS = (8, 16)
_NAME_DIM = re.compile('(^|_)(video|image)_name$')
_NAME_DIM_ALT = re.compile('material_name$|material_title$')

def cell(value):
    '''官方报表的单元格是 {Value, ValueStr}，取 Value（没有就 ValueStr）。'''

    if isinstance(value, dict):
        got = value.get('Value')
        if got is None:
            got = value.get('ValueStr')
        if got is None:
            return ''
        return got
    if value is None:
        return ''
    return value

def num2(value):
    '''跟千川助手里的 num2 一致：认不出的当 0。'''

    try:
        got = float(value)
    except (TypeError, ValueError):
        return 0.0
    if got != got or got in (float('inf'), float('-inf')):
        return 0.0
    return got

def _pick(obj, *keys):
    '''按顺序取第一个有值的键（0 算有值，空串/nil 不算）。'''

    for key in keys:
        value = (obj or {}).get(key)
        if value is None:
            continue
        if value != '':
            return num2(value)
    return 0.0

def pick_material(raw):
    '''素材列表项 → (material_id, 标题)。'''

    mi = (raw or {}).get('material_info') or {}
    vm = mi.get('video_material') or {}
    im = mi.get('image_material') or {}
    tm = mi.get('title_material') or {}
    rm = mi.get('room_material') or {}
    mid = vm.get('material_id') or im.get('material_id') or tm.get('material_id') or raw.get('material_id') or ''
    title = vm.get('title') or im.get('title') or tm.get('title') or rm.get('name') or ''
    return str(mid) if mid else '', str(title or '')

def _material_items(payload):
    '''各家接口的素材列表键不一样，挨个认。'''

    data = (payload or {}).get('data') or {}
    for key in ('ad_material_infos', 'material_list', 'list', 'videos', 'rows'):
        items = data.get(key)
        if isinstance(items, list):
            return items
    if isinstance(data, list):
        return data
    return []

def _base_row(account):
    return {'account_id': str(account.get('id') or ''), 'account_name': account.get('name') or ''}

def _int(value, default=1):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default

def _overall_row(account, material_id, material_name, metrics):
    '''全域素材报表一行 → 统一指标结构（同一素材多行由调用方累加）。'''

    row = _base_row(account)
    row.update({'material_id': material_id, 'name': material_name, 'cost': num2(cell(metrics.get('stat_cost_for_roi2'))) or num2(cell(metrics.get('stat_cost_for_overall_roi2'))), 'gmv': num2(cell(metrics.get('total_pay_order_gmv_include_coupon_for_roi2'))), 'show': num2(cell(metrics.get('live_show_count_for_roi2_v2'))) or num2(cell(metrics.get('product_show_count_for_roi2'))), 'clicks': num2(cell(metrics.get('product_click_count_for_roi2'))) or num2(cell(metrics.get('live_watch_count_for_roi2_v2'))), 'orders': num2(cell(metrics.get('total_pay_order_count_for_roi2'))), 'ctr_rate': num2(cell(metrics.get('live_cvr_rate_for_roi2_v2'))) or num2(cell(metrics.get('product_cvr_rate_for_roi2'))), 'conv_rate': num2(cell(metrics.get('live_convert_rate_for_roi2_v2'))) or num2(cell(metrics.get('product_convert_rate_for_roi2'))), 'roi_raw': num2(cell(metrics.get('total_prepay_and_pay_order_roi2')))})
    return row

def talent_overall_rows(client, account, start_day, end_day):
    '''全域/乘方素材报表：按素材 ID+名字分页拉全量，本地再按名字过滤。

    实测多数全域账户的素材只在这套接口里有数（/qianchuan/material/get/
    对它们返回空列表），所以先走这里。
    '''

    acc_id = str(account.get('id') or '')
    merged = {}
    calls = 0
    scanned = 0
    error = ''
    try:
        conf = client.uni_material_config(acc_id, TALENT_OVERALL_TOPICS)
        calls += 1
    except ApiError as e:
        return {'rows': [], 'scanned': 0, 'calls': calls, 'error': e.display()}
    by_topic = {d.get('data_topic'): d for d in (conf.get('data') or {}).get('custom_config_datas') or []}
    for topic_name in TALENT_OVERALL_TOPICS:
        topic = by_topic.get(topic_name)
        types = MATERIAL_TYPES.get(topic_name)
        if not topic or not types:
            continue
        dims = topic.get('dimensions') or []
        metric_fields = {m.get('field') for m in topic.get('metrics') or []}
        metrics = [f for f in PREFERRED_METRICS if f in metric_fields]
        id_dim = next((d.get('field') for d in dims
             if 'material_id' in str(d.get('field') or '')), None)
        name_dim = next((d.get('field') for d in dims
             if _NAME_DIM.search(str(d.get('field') or ''))), None)
        if not name_dim:
            name_dim = next((d.get('field') for d in dims
                 if _NAME_DIM_ALT.search(str(d.get('field') or ''))), None)
        if id_dim:
            if not name_dim or not metrics:
                continue
            required = [d.get('field') for d in dims if d.get('is_required')]
            dimensions = []
            for field in list(required) + [id_dim, name_dim]:
                if not field:
                    continue
                if field not in dimensions:
                    dimensions.append(field)
            filter_required = [d.get('field') for d in dims
                 if (d.get('filter_config') or {}).get('filter_required')]
            need_type = 'roi2_material_type_v3' in filter_required
            for mtype in types:
                filters = [{'field': 'roi2_material_type_v3', 'type': 1, 'operator': 7, 'values': [mtype]}] if need_type else []
                for page in range(1, TALENT_MAX_PAGES + 1):
                    try:
                        payload = client.uni_material_report(acc_id, data_topic=topic_name, dimensions=dimensions, metrics=metrics, filters=filters, order_by=[{'field': metrics[0], 'type': 2}], start_day=start_day, end_day=end_day, page=page, page_size=100)
                        calls += 1
                    except ApiError as e:
                        error = e.display()
                    data = (payload or {}).get('data') or {}
                    rows = data.get('rows') or []
                    total_page = (data.get('page_info') or {}).get('total_page') or 1
                    for item in rows:
                        dim = item.get('dimensions') or {}
                        material_id = str(cell(dim.get(id_dim)) or '')
                        if not material_id:
                            pass
                    continue
                    scanned += 1
                    row = _overall_row(account, material_id, str(cell(dim.get(name_dim)) or ''), item.get('metrics') or {})
                    hit = merged.get(material_id)
                    if hit is None:
                        merged[material_id] = row
                        continue
                    hit['cost'] += row['cost']
                    hit['gmv'] += row['gmv']
                    hit['show'] += row['show']
                    hit['clicks'] += row['clicks']
                    hit['orders'] += row['orders']
                    hit['ctr_rate'] = hit['ctr_rate'] or row['ctr_rate']
                    hit['conv_rate'] = hit['conv_rate'] or row['conv_rate']
                    hit['roi_raw'] = hit['roi_raw'] or row['roi_raw']
                    if hit['name']:
                        continue
                    hit['name'] = row['name']
                    continue
                    if rows:
                        if not (len(rows) < 100 or page >= _int(total_page)):
                            continue
                    continue
                continue
        continue
    return {'rows': list(merged.values()), 'scanned': scanned, 'calls': calls, 'error': error}

def _legacy_row(account, item):
    material_id, material_name = pick_material(item)
    stats = item.get('metrics') or item.get('stats_info') or {}
    metrics = dict(item, **stats) if stats else item
    if not material_id:
        material_id = str(item.get('material_id') or stats.get('material_id') or '')
    if not material_name:
        material_name = str(item.get('material_name') or stats.get('material_name') or '')
    if not material_id or not material_name:
        return
    row = _base_row(account)
    row.update({'material_id': material_id, 'name': material_name, 'cost': _pick(metrics, 'stat_cost', 'stat_cost_for_roi2'), 'gmv': _pick(metrics, 'pay_order_amount', 'total_pay_order_gmv_include_coupon_for_roi2', 'total_pay_order_gmv_for_roi2'), 'show': _pick(metrics, 'show_cnt', 'live_show_count_for_roi2_v2', 'product_show_count_for_roi2'), 'clicks': _pick(metrics, 'click_cnt', 'product_click_count_for_roi2'), 'orders': _pick(metrics, 'pay_order_count', 'total_pay_order_count_for_roi2', 'convert_cnt'), 'ctr_rate': _pick(metrics, 'ctr'), 'conv_rate': _pick(metrics, 'conversion_rate'), 'roi_raw': _pick(metrics, 'prepay_and_pay_order_roi', 'total_prepay_and_pay_order_roi2')})
    return row

def talent_legacy_rows(client, account, start_day, end_day):
    '''传统账户：账户素材列表（营销目标必填，只认直播投放 / 商品投放）。'''

    acc_id = str(account.get('id') or '')
    merged = {}
    calls = 0
    scanned = 0
    error = ''
    ok_count = 0
    for goal in ('LIVE_PROM_GOODS', 'VIDEO_PROM_GOODS'):
        for scene in ('FEED', 'SEARCH'):
            for mtype in ('VIDEO', 'IMAGE'):
                for page in range(1, 31):
                    try:
                        payload = client.material_list(acc_id, start_day, end_day, material_type=mtype, marketing_goal=goal, marketing_scene=scene, fields=TALENT_FIELDS, page=page, page_size=100)
                        calls += 1
                        ok_count += 1
                    except ApiError as e:
                        error = e.display()
                        continue
                    items = _material_items(payload)
                    for item in items:
                        row = _legacy_row(account, item)
                        if row is not None:
                            scanned += 1
                            if row['material_id'] not in merged:
                                merged[row['material_id']] = row
                    if not len(items) < 100:
                        continue
                    break
    if ok_count:
        return {'rows': list(merged.values()), 'scanned': scanned, 'calls': calls, 'error': ''}
    return {'rows': None, 'scanned': None, 'calls': None, 'error': error}

def talent_report_rows(client, account, start_day, end_day):
    '''兜底：账户维度素材报表（不需要营销目标）。'''

    acc_id = str(account.get('id') or '')
    merged = {}
    calls = 0
    scanned = 0
    error = ''
    ok_count = 0
    for mtype in ('video', 'image'):
        for page in range(1, TALENT_MAX_PAGES + 1):
            try:
                payload = client.material_report(acc_id, start_day, end_day, material_type=mtype, page=page, page_size=100)
                calls += 1
                ok_count += 1
            except ApiError as e:
                error = e.display()
            items = _material_items(payload)
            for item in items:
                material_id = str(item.get('material_id') or item.get('materialId') or '')
                material_name = str(item.get('material_name') or item.get('name') or '')
                if not material_id or not material_name:
                    pass
            continue
            if material_id in merged:
                pass
            continue
            scanned += 1
            row = _base_row(account)
            row.update({'material_id': material_id, 'name': material_name, 'cost': num2(item.get('stat_cost')), 'gmv': num2(item.get('pay_order_amount')), 'show': num2(item.get('show_cnt')), 'clicks': num2(item.get('click_cnt')), 'orders': num2(item.get('pay_order_count')), 'ctr_rate': num2(item.get('ctr')), 'conv_rate': num2(item.get('conversion_rate')), 'roi_raw': num2(item.get('prepay_and_pay_order_roi'))})
            merged[material_id] = row
            continue
            if not len(items) < 100:
                continue
            break
        continue
    if ok_count:
        return {'rows': list(merged.values()), 'scanned': scanned, 'calls': calls, 'error': ''}
    return {'rows': None, 'scanned': None, 'calls': None, 'error': error}

def talent_materials(client, account, start_day, end_day):
    '''三层依次退：全域素材报表 → 素材列表 → 素材报表。'''

    a = talent_overall_rows(client, account, start_day, end_day)
    if a['scanned'] > 0:
        return a
    b = talent_legacy_rows(client, account, start_day, end_day)
    if b['scanned'] > 0:
        return {'rows': b['rows'], 'scanned': b['scanned'], 'calls': a['calls'] + b['calls'], 'error': ''}
    c = talent_report_rows(client, account, start_day, end_day)
    if c['rows']:
        return {'rows': c['rows'], 'scanned': b['scanned'] + c['scanned'], 'calls': a['calls'] + b['calls'] + c['calls'], 'error': ''}
    return {'rows': None, 'scanned': None, 'calls': None, 'error': c['error'] or b['error'] or a['error']}

def talent_plan_rows(client, account, plan_ids, start_day, end_day):
    '''指定计划下的素材（含已删除、含 0 消耗）：全域接口失败回落传统接口。'''

    merged = {}
    calls = 0
    error = ''
    for plan_id in plan_ids:
        mode = 'uni'
        page = 1
        if not page <= 12:
            continue
        try:
            if mode == 'uni':
                payload = client.uni_ad_materials(account.get('id'), plan_id, start_day, end_day, material_type='VIDEO', page=page, page_size=100)
            else:
                payload = client.ad_materials(account.get('id'), plan_id, start_day, end_day, material_type='VIDEO', page=page, page_size=100)
            calls += 1
        except ApiError as e:
            msg = str(e.message or e)
            if mode == 'uni' and page == 1:
                if not re.search('频控|rate', msg, re.I):
                    mode = 'legacy'
        items = _material_items(payload)
        for item in items:
            row = _legacy_row(account, item)
            if not row:
                continue
            if row['material_id'] not in merged:
                merged[row['material_id']] = row
        total_page = (((payload or {}).get('data') or {}).get('page_info') or {}).get('total_page') or 1
        if len(items) < 100 or page >= _int(total_page):
            continue
        page += 1
        if page <= 12:
            pass
        continue
    return {'rows': list(merged.values()), 'calls': calls, 'error': error}

def talent_library_rows(client, account, keywords, max_pages=LIBRARY_MAX_PAGES, delay=LIBRARY_DELAY, should_stop=None):
    '''视频库扫描：账户素材库（含已删除、含 0 消耗）按标题匹配达人。

    千川「素材」页就是这个口径：视频标题里有达人名字就计一条，不管有没有消耗。
    '''

    lows = [str(k or '').lower() for k in keywords if str(k or '')]
    if not lows:
        return {'rows': [], 'calls': 0, 'scanned': 0, 'error': ''}
    merged = {}
    calls = 0
    scanned = 0
    error = ''
    for page in range(1, max_pages + 1):
        if should_stop and should_stop():
            break
        payload = None
        for attempt in range(len(LIBRARY_RETRY_WAITS) + 1):
            if delay:
                time.sleep(delay)
            try:
                payload = client.video_library(account.get('id'), page=page, page_size=100)
                calls += 1
            except ApiError as e:
                msg = str(e.message or e)
                if re.search('频控|rate|40100', msg, re.I) and attempt < len(LIBRARY_RETRY_WAITS):
                    time.sleep(LIBRARY_RETRY_WAITS[attempt])
                continue
            break
        if payload is None:
            break
        data = payload.get('data') or {}
        items = data.get('list') or data.get('videos') or []
        scanned += len(items)
        for item in items:
            name = str(item.get('filename') or '')
            low = name.lower()
            if not any((k in low for k in lows)):
                continue
            material_id = str(item.get('material_id') or '')
            if not material_id or material_id in merged:
                continue
            row = _base_row(account)
            row.update({'material_id': material_id, 'name': name, 'cost': 0.0, 'gmv': 0.0, 'show': 0.0, 'clicks': 0.0, 'orders': 0.0, 'ctr_rate': 0.0, 'conv_rate': 0.0, 'roi_raw': 0.0})
            merged[material_id] = row
        total_page = (data.get('page_info') or {}).get('total_page') or 1
        if not (len(items) < 100 or page >= _int(total_page)):
            continue
    return {'rows': list(merged.values()), 'calls': calls, 'scanned': scanned, 'error': error}

def finish_row(row):
    '''把中间态的 ctr_rate / conv_rate / roi_raw 折成最终三段。'''

    out = dict(row)
    cost = num2(out.get('cost'))
    gmv = num2(out.get('gmv'))
    show = num2(out.get('show'))
    clicks = num2(out.get('clicks'))
    orders = num2(out.get('orders'))
    roi_raw = num2(out.get('roi_raw'))
    ctr_rate = num2(out.get('ctr_rate'))
    conv_rate = num2(out.get('conv_rate'))
    out['roi'] = roi_raw or (gmv / cost if cost > 0 and gmv > 0 else 0.0)
    out['ctr'] = ctr_rate / 100.0 if ctr_rate else clicks / show if show > 0 else 0.0
    out['cvr'] = conv_rate / 100.0 if conv_rate else orders / clicks if clicks > 0 else 0.0
    out.pop('roi_raw', None)
    out.pop('ctr_rate', None)
    out.pop('conv_rate', None)
    return out

def summarize(rows):
    total = {'count': len(rows), 'cost': 0.0, 'gmv': 0.0, 'show': 0.0, 'clicks': 0.0, 'orders': 0.0}
    for row in rows:
        total['cost'] += num2(row.get('cost'))
        total['gmv'] += num2(row.get('gmv'))
        total['show'] += num2(row.get('show'))
        total['clicks'] += num2(row.get('clicks'))
        total['orders'] += num2(row.get('orders'))
    total['roi'] = total['gmv'] / total['cost'] if total['cost'] > 0 else 0.0
    total['ctr'] = total['clicks'] / total['show'] if total['show'] > 0 else 0.0
    total['cvr'] = total['orders'] / total['clicks'] if total['clicks'] > 0 else 0.0
    return total

def collect_talent(client, accounts, creators, start_day, end_day, plan_ids=None, progress=None, should_stop=None):
    '''主流程：逐账户拉素材 → 按达人名字分组 → 汇总。

    accounts: [{id, name}, ...]；creators: 达人名字列表；
    progress: 回调收进度文字；should_stop: 回调返回 True 时提前收工。
    '''

    plan_ids = [str(x) for x in plan_ids or [] if str(x).isdigit()]
    groups = [{'creator': c, 'rows': []} for c in creators]
    errors = []
    calls = 0
    scanned = 0
    plan_scanned = 0
    lib_scanned = 0
    try:
        for idx, acc in enumerate(accounts, 1):
            if should_stop and should_stop():
                break
            label = acc.get('name') or acc.get('id')
            if progress:
                progress(f'[{idx}/{len(accounts)}] {label}：拉素材报表…')
            got = talent_materials(client, acc, start_day, end_day)
            calls += got['calls']
            scanned += got['scanned']
            if not got['rows'] and got['error']:
                errors.append(f'{label}：{got['error']}')
            if progress:
                progress(f'  {label}：素材报表 {len(got['rows'])} 条，接着扫视频库…')
            lib = talent_library_rows(client, acc, creators, should_stop=should_stop)
            calls += lib['calls']
            scanned += lib['scanned']
            lib_scanned += len(lib['rows'])
            if lib['error'] and not lib['rows']:
                errors.append(f'{label}｜素材库：{lib['error']}')
            by_id = {row['material_id']: row for row in lib['rows']}
            for row in got['rows']:
                hit = by_id.get(row['material_id'])
                if hit:
                    merged_row = dict(row)
                    merged_row['name'] = hit.get('name') or row.get('name')
                    by_id[row['material_id']] = merged_row
                else:
                    low = str(row.get('name') or '').lower()
                    if not any((str(k).lower() in low for k in creators)):
                        continue
                    by_id[row['material_id']] = row
            rows = list(by_id.values())
            if plan_ids:
                plan = talent_plan_rows(client, acc, plan_ids, start_day, end_day)
                calls += plan['calls']
                plan_scanned += len(plan['rows'])
                if plan['error'] and not plan['rows']:
                    errors.append(f'{label}｜计划素材：{plan['error']}')
                plan_map = {row['material_id']: row for row in plan['rows']}
                for row in rows:
                    plan_map[row['material_id']] = row
                rows = list(plan_map.values())
            for group in groups:
                low_kw = str(group['creator']).lower()
                for row in rows:
                    if low_kw in str(row.get('name') or '').lower():
                        group['rows'].append(dict(row))
            if not progress:
                continue
            progress(f'  {label}：视频库命中 {len(lib['rows'])} 条，完成')
            continue
    except Exception as e:
        errors.append(f'查询中断：{type(e).__name__}: {e}')
    union = {}
    for group in groups:
        seen = {}
        for row in group['rows']:
            key = f'{row.get('account_id')}:{row.get('material_id')}'
            if key not in seen:
                seen[key] = row
        done_rows = [finish_row(r) for r in seen.values()]
        done_rows.sort(key=(lambda r: -num2(r.get('cost'))))
        group['rows'] = done_rows
        group['count'] = len(done_rows)
        group['summary'] = summarize(done_rows)
        for row in done_rows:
            union[f'{row.get('account_id')}:{row.get('material_id')}'] = row
    union_rows = sorted(union.values(), key=(lambda r: -num2(r.get('cost'))))
    return {'creators': creators, 'start_day': start_day, 'end_day': end_day, 'count': len(union_rows), 'summary': summarize(union_rows), 'rows': union_rows, 'groups': groups, 'errors': errors, 'calls': calls, 'scanned': scanned, 'plan_ids': plan_ids, 'plan_scanned': plan_scanned, 'lib_scanned': lib_scanned, 'accounts': len(accounts)}

