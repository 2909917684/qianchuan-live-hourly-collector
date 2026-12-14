'''千川开放平台取数（诊断用）。

只做三件事：
  1. 用 Access-Token 问平台「这个 token 授权了哪些投放账户」；
  2. 按参考工具同一套办法取账户日累计的消耗、智能优惠券、平台补贴：
     全域/乘方 × 新/老口径四组组合逐个试，哪组有消耗用哪组；
     某个字段没权限时逐个字段探测，只保留有权限的；
  3. 顺手探一下 5 分钟窗口能不能查（试几种参数写法，结果原样报出来）。

不参与现在的采集：采集仍然走大屏 OCR，这里只是「设置」页上的一个测试按钮。
任何拿不准的都原样报出来，不猜。
'''

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
API_BASE = 'https://api.oceanengine.com/open_api/v1.0'
API_ROOT = 'https://api.oceanengine.com/open_api'
PATH_AUTHORIZED = '/oauth2/advertiser/get/'
PATH_ALL_PROMOTION = '/qianchuan/report/all_promotion/get/'
PATH_AD_REPORT = '/qianchuan/report/ad/get/'
PATH_UNI_REPORT = '/qianchuan/report/uni_promotion/get/'
PATH_MATERIAL_LIST = '/qianchuan/material/get/'
PATH_MATERIAL_REPORT = '/qianchuan/report/material/get/'
PATH_UNI_MATERIAL_CONFIG = '/qianchuan/report/uni_promotion/config/get/'
PATH_UNI_MATERIAL_DATA = '/qianchuan/report/uni_promotion/data/get/'
PATH_VIDEO_LIBRARY = '/qianchuan/video/get/'
PATH_AD_MATERIALS = '/qianchuan/ad/material/get/'
PATH_UNI_AD_MATERIALS = '/qianchuan/uni_promotion/ad/material/get/'
TOKEN_ERROR_CODES = {40102, 40103, 40104, 40105}
FIELD_PERMISSION_CODES = {50000}
ACCOUNT_FIELDS = ['stat_cost_for_roi2', 'total_prepay_and_pay_order_roi2', 'total_pay_order_gmv_for_roi2', 'total_pay_order_coupon_amount_for_roi2', 'total_ecom_platform_subsidy_amount_for_roi2', 'total_pay_order_gmv_include_coupon_for_roi2', 'total_pay_order_count_for_roi2']
LEGACY_FIELDS = ['stat_cost', 'pay_order_amount', 'prepay_and_pay_order_roi', 'pay_order_coupon_amount', 'pay_order_count']
REQUEST_FIELDS = ['stat_cost', 'total_pay_order_gmv_include_coupon_for_roi2', 'total_pay_order_gmv_for_roi2', 'total_pay_order_coupon_amount_for_roi2', 'total_ecom_platform_subsidy_amount_for_roi2', 'total_pay_order_count_for_roi2', 'total_prepay_and_pay_order_roi2']
MATERIAL_REPORT_FIELD_SETS = [['stat_cost', 'show_cnt', 'click_cnt', 'ctr', 'cpm_platform', 'convert_cnt', 'conversion_rate', 'pay_order_amount', 'prepay_and_pay_order_roi', 'luban_live_enter_cnt'], ['stat_cost', 'show_cnt', 'click_cnt', 'ctr', 'cpm_platform', 'convert_cnt', 'pay_order_amount', 'prepay_and_pay_order_roi', 'luban_live_enter_cnt'], ['stat_cost', 'show_cnt', 'click_cnt', 'ctr', 'convert_cnt', 'pay_order_amount', 'prepay_and_pay_order_roi'], ['stat_cost', 'show_cnt', 'click_cnt']]
MATERIAL_LIST_FIELDS = ['stat_cost', 'show_cnt', 'click_cnt', 'ctr', 'convert_cnt', 'conversion_rate', 'pay_order_amount', 'prepay_and_pay_order_roi', 'pay_order_count']
COMBOS = [('全域', 'UNI_PROJECT', ACCOUNT_FIELDS), ('乘方', 'OVERALL_PROJECT', ACCOUNT_FIELDS), ('全域·老口径', 'UNI_PROJECT', LEGACY_FIELDS), ('乘方·老口径', 'OVERALL_PROJECT', LEGACY_FIELDS)]

class ApiError(Exception):
    '''接口调用失败：message 给人看，code/rid 用来查官方文档。'''

    def __init__(self, message, code=None, rid=None, raw=None):
        super().__init__(message)
        self.message = str(message or '')
        self.code = code
        self.rid = rid
        self.raw = raw

    def display(self):
        bits = [self.message]
        if self.code is not None:
            bits.append(f'错误码 {self.code}')
        if self.rid:
            bits.append(f'rid {self.rid}')
        return '（'.join(bits[:1]) + ('（' + '，'.join(bits[1:]) + '）' if len(bits) > 1 else '')


def _to_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return

def _is_permission(code, message):
    '''这个错误码是不是「字段/接口没权限」。

    40110 既是「字段没权限」又被限流用，所以得看提示文字：
    带「频率/限流/QPS/请求过快」的一律按限流处理。
    '''

    if code in FIELD_PERMISSION_CODES:
        return True
    if code != 40110:
        return False
    text = str(message or '').lower()
    rate_words = ('频率', '限流', 'qps', '过快', 'too many', 'rate limit')
    return not any((w in text for w in rate_words))

def _is_token_error(code):
    return code in TOKEN_ERROR_CODES

def _encode_params(params):
    pairs = []
    for key, value in (params or {}).items():
        if value is None:
            continue
        if isinstance(value, (dict, list)):
            value = json.dumps(value, ensure_ascii=False, separators=(',', ':'))
        elif isinstance(value, bool):
            value = 'true' if value else 'false'
        pairs.append((key, str(value)))
    return urllib.parse.urlencode(pairs)

def _num(value):
    '''把接口返回的数字收拾成 float；认不出返回 None。'''

    if value is None or isinstance(value, bool):
        return
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(',', '').replace('%', '')
    try:
        return float(text)
    except ValueError:
        return

def extract_metrics(payload):
    '''从接口返回里挑出我们关心的几个指标。

    返回的字典只放**确实返回了**的键：没权限/没返回的字段不填 0，
    让上层能明确区分「接口说没有」和「真的是 0」。
    '''

    data = (payload or {}).get('data')
    if isinstance(data, list):
        data = data[0] if data else {}
    if not isinstance(data, dict):
        data = {}
    for key in ('metrics', 'report', 'summary'):
        inner = data.get(key)
        if isinstance(inner, dict):
            data = dict(data, **inner)
    for key in ('list', 'rows'):
        inner = data.get(key)
        if not isinstance(inner, list):
            continue
        if not inner:
            continue
        if not isinstance(inner[0], dict):
            continue
        data = dict(data, **inner[0])
        break
    def pick(*names):
        for name in names:
            if name in data:
                if data[name] is None:
                    continue
                value = _num(data[name])
                if value is None:
                    continue
                return value

    out = {}
    pairs = (('cost', ('stat_cost_for_roi2', 'stat_cost', 'total_stat_cost')), ('coupon', ('total_pay_order_coupon_amount_for_roi2', 'pay_order_coupon_amount', 'coupon_amount')), ('subsidy', ('total_ecom_platform_subsidy_amount_for_roi2', 'subsidy_amount')), ('gmv', ('total_pay_order_gmv_for_roi2', 'total_pay_order_gmv_include_coupon_for_roi2', 'pay_order_amount')), ('roi', ('total_prepay_and_pay_order_roi2', 'prepay_and_pay_order_roi')), ('orders', ('total_pay_order_count_for_roi2', 'pay_order_count')))
    for key, names in pairs:
        value = pick(*names)
        if value is not None:
            out[key] = value
    return out

class QianchuanClient:
    '''一个很小的千川开放平台客户端（只用 GET，够诊断用）。'''

    def __init__(self, token, qps=3.0, timeout=20):
        self.token = str(token or '').strip()
        if not self.token:
            raise ApiError('还没填 Access-Token')
        self.timeout = timeout
        self._gap = 1.0 / max(1.0, float(qps or 3.0))
        self._last = 0.0
        self.denied = set()

    def _throttle(self):
        wait = self._last + self._gap - time.time()
        if wait > 0:
            time.sleep(wait)
        self._last = time.time()

    def _get(self, path, params, base=None):
        base = base or API_BASE
        url = base.rstrip('/') + path
        query = _encode_params(params)
        if query:
            url += '?' + query
        req = urllib.request.Request(url, headers={'Access-Token': self.token, 'Content-Type': 'application/json'})
        self._throttle()
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                body = resp.read()
        except urllib.error.HTTPError as e:
            body = e.read()
            try:
                payload = json.loads(body.decode('utf-8', 'replace'))
            except Exception:
                payload = {}
            msg = payload.get('message') or payload.get('msg') or f'HTTP {e.code}'
            raise ApiError(f'接口返回 HTTP {e.code}：{msg}', _to_int(payload.get('code')), payload.get('request_id'), payload)
        except urllib.error.URLError as e:
            raise ApiError(f'连不上巨量开放平台：{getattr(e, 'reason', e)}')
        except Exception as e:
            raise ApiError(f'请求出错：{type(e).__name__}: {e}')
        try:
            payload = json.loads(body.decode('utf-8'))
        except Exception:
            raise ApiError('接口返回的不是 JSON，可能是网络被拦截或地址不对')
        code = _to_int(payload.get('code'))
        if code not in (None, 0):
            msg = payload.get('message') or payload.get('msg') or '接口报错'
            raise ApiError(msg, code, payload.get('request_id'), payload)
        return payload

    def authorized_accounts(self):
        '''已授权的投放账户列表：[{id, name, role}, ...]。'''

        payload = self._get(PATH_AUTHORIZED, {}, API_ROOT)
        data = payload.get('data')
        items = []
        if isinstance(data, dict):
            for key in ('list', 'advertiser_list', 'data'):
                if not isinstance(data.get(key), list):
                    continue
                items = data[key]
                break
            else:
                if isinstance(data, list):
                    items = data
        out = []
        for item in items or []:
            if not isinstance(item, dict):
                continue
            aid = str(item.get('advertiser_id') or item.get('id') or '').strip()
            if not aid:
                continue
            out.append({'id': aid, 'name': str(item.get('advertiser_name') or item.get('name') or '').strip(), 'role': str(item.get('role') or '').strip()})
        return out

    def _report(self, path, build_params, fields):
        '''带字段权限降级的报表请求。

        先用全部字段试；命中权限错误就逐个字段试，把有权限的留住再查一次。
        '''

        usable = [f for f in fields if f not in self.denied]
        if not usable:
            raise ApiError('这个 token 在这张报表上没有任何可用字段')
        try:
            payload = self._get(path, build_params(usable))
        except ApiError as e:
            if _is_token_error(e.code):
                raise ApiError(f'{e.message}（Access-Token 无效或已过期）', e.code, e.rid)
            if not _is_permission(e.code, e.message):
                raise
        return payload, usable, False

    def account_report(self, advertiser_id, day=None):
        '''账户日累计：四组通道逐个试，返回最好的一组。'''

        day = day or datetime.now().strftime('%Y-%m-%d')
        start = f'{day} 00:00:00'
        end = f'{day} 23:59:59'
        attempts = []
        best = None
        last_error = None
        for label, scene, fields in COMBOS:
            def build(fs, scene=scene, start=start, end=end):
                return {'advertiser_id': str(advertiser_id), 'start_time': start, 'end_time': end, 'adlab_scene': scene, 'marketing_goal': 'ALL', 'order_platform': 'ALL', 'fields': fs}

            try:
                payload, used, degraded = self._report(PATH_ALL_PROMOTION, build, fields)
            except ApiError as e:
                last_error = e
                attempts.append(f'{label}：失败（{e.display()}）')
                continue
            metrics = extract_metrics(payload)
            cost = metrics.get('cost') or 0.0
            row = {'channel': label, 'scene': scene, 'fields': used, 'degraded': degraded, 'metrics': metrics, 'raw': payload}
            attempts.append(f'{label}：成功，消耗 {cost:.2f}，字段 {len(used)} 个' + ('（有字段被降级）' if degraded else ''))
            if best is None:
                best = row
            if not cost > 0:
                continue
            best = row
        if best is None:
            def build_uni(fs):
                return {'advertiser_id': str(advertiser_id), 'start_time': start, 'end_time': end, 'marketing_goal': 'ALL', 'order_platform': 'ALL', 'fields': fs}

            try:
                payload, used, degraded = self._report(PATH_UNI_REPORT, build_uni, REQUEST_FIELDS)
                metrics = extract_metrics(payload)
                best = {'channel': '通用', 'scene': '', 'fields': used, 'degraded': degraded, 'metrics': metrics, 'raw': payload}
                attempts.append(f'通用：成功，消耗 {metrics.get('cost') or 0.0:.2f}，字段 {len(used)} 个')
            except ApiError as e:
                last_error = e
                attempts.append(f'通用：失败（{e.display()}）')
        if best is None:
            msg = '四组账户通道和通用报表都没取到'
            code = rid = None
            if last_error is not None:
                msg += f'：{last_error.display()}'
                code, rid = last_error.code, last_error.rid
            raise ApiError(msg, code, rid)
        best['attempts'] = attempts
        best['day'] = day
        return best

    def five_minute_probe(self, advertiser_id):
        '''试几种写法，看 5 分钟窗口能不能查。

        返回一个列表，每项：{label, ok, code, message, total, rows, raw}。
        这里只探测、不猜测：接口报什么就原样记下来。
        '''

        now = datetime.now()
        start = (now - timedelta(minutes=5)).strftime('%Y-%m-%d %H:%M:%S')
        end = now.strftime('%Y-%m-%d %H:%M:%S')
        attempts = [('report/ad/get（start_date 带时分秒）', PATH_AD_REPORT, {'advertiser_id': str(advertiser_id), 'start_date': start, 'end_date': end, 'fields': ['stat_cost'], 'filtering': {'marketing_goal': 'ALL'}, 'order_field': 'stat_cost', 'order_type': 'DESC', 'page': 1, 'page_size': 50}), ('report/ad/get（start_time）', PATH_AD_REPORT, {'advertiser_id': str(advertiser_id), 'start_time': start, 'end_time': end, 'fields': ['stat_cost'], 'filtering': {'marketing_goal': 'ALL'}, 'page': 1, 'page_size': 50}), ('uni_promotion/get（start_time）', PATH_UNI_REPORT, {'advertiser_id': str(advertiser_id), 'start_time': start, 'end_time': end, 'marketing_goal': 'ALL', 'order_platform': 'ALL', 'fields': REQUEST_FIELDS})]
        out = []
        for label, path, params in attempts:
            try:
                payload = self._get(path, params)
            except ApiError as e:
                out.append({'label': label, 'ok': False, 'code': e.code, 'message': e.message, 'total': None, 'rows': None, 'raw': e.raw})
                continue
            data = (payload or {}).get('data')
            rows = None
            total = None
            if isinstance(data, list):
                rows = len(data)
                total = sum((_num((r or {}).get('stat_cost')) or 0.0 for r in data
                     if isinstance(r, dict)))
            elif isinstance(data, dict):
                for key in ('list', 'rows'):
                    inner = data.get(key)
                    if not isinstance(inner, list):
                        continue
                    rows = len(inner)
                    total = sum((_num((r or {}).get('stat_cost')) or 0.0 for r in inner
                         if isinstance(r, dict)))
                    break
                if rows is None:
                    total = _num(data.get('stat_cost'))
            out.append({'label': label, 'ok': True, 'code': 0, 'message': '', 'total': total, 'rows': rows, 'raw': payload})
        return out

    @staticmethod
    def _is_param_error(err):
        '''40000「参数错误」多半是某个字段不被这套接口认，可以退字段重试。'''

        if getattr(err, 'code', None) == 40000:
            return True
        return '参数错误' in str(getattr(err, 'message', '') or '')

    def _get_with_fields(self, path, build, field_sets):
        '''按字段集从全到简重试：只要还报「参数错误」就换下一套。'''

        last = None
        for fields in field_sets:
            try:
                pass
            except ApiError as e:
                last = e
                if not self._is_param_error(e):
                    raise
                continue
            return self._get(path, build(fields))
        raise last

    def material_list(self, advertiser_id, start_day, end_day, **opts):
        '''账户维度素材列表（/qianchuan/material/get/）。

        marketing_scene 必填；marketing_goal 不传就是全部 —— 传了不认的值
        整个请求会报「参数错误」，所以要传也只能传官方枚举。
        '''

        base = {'advertiser_id': str(advertiser_id), 'marketing_scene': opts.get('marketing_scene') or 'FEED', 'filtering': {'material_type': opts.get('material_type') or 'VIDEO', 'having_cost': 'ALL', 'start_time': f'{start_day} 00:00:00', 'end_time': f'{end_day} 23:59:59'}, 'order_field': 'stat_cost', 'order_type': 'DESC', 'page': opts.get('page') or 1, 'page_size': opts.get('page_size') or 100}
        goal = opts.get('marketing_goal')
        if goal and goal != 'ALL':
            base['marketing_goal'] = goal
        sets = [opts.get('fields') or MATERIAL_LIST_FIELDS, MATERIAL_REPORT_FIELD_SETS[2], MATERIAL_REPORT_FIELD_SETS[3]]
        return self._get_with_fields(PATH_MATERIAL_LIST, (lambda f: dict(base, fields=f)), sets)

    def material_report(self, advertiser_id, start_day, end_day, **opts):
        '''账户维度素材报表（/qianchuan/report/material/get/）。

        注意 material_type 在这里是小写 video / image / carousel，
        跟素材列表接口的大写枚举不是一套。
        '''

        base = {'advertiser_id': str(advertiser_id), 'start_date': start_day, 'end_date': end_day, 'filtering': {'material_type': opts.get('material_type') or 'video'}, 'page': opts.get('page') or 1, 'page_size': opts.get('page_size') or 100}
        if opts.get('use_order', True):
            base['order_field'] = 'stat_cost'
            base['order_type'] = 'DESC'
        sets = [opts.get('fields')] if opts.get('fields') else MATERIAL_REPORT_FIELD_SETS
        return self._get_with_fields(PATH_MATERIAL_REPORT, (lambda f: dict(base, fields=f)), sets)

    def uni_material_config(self, advertiser_id, data_topics):
        '''乘方/全域素材报表的可用维度与指标。'''

        return self._get(PATH_UNI_MATERIAL_CONFIG, {'advertiser_id': str(advertiser_id), 'data_topics': list(data_topics or [])})

    def uni_material_report(self, advertiser_id, **opts):
        '''乘方/全域素材报表数据（custom 接口已下线，统一走这套）。

        应答里每列是 {Value, ValueStr}，取数时由上层拆包。
        实测：filters 和 order_by 都是必填，少一个就报「参数错误」。
        '''

        params = {'advertiser_id': str(advertiser_id), 'data_topic': opts.get('data_topic'), 'dimensions': opts.get('dimensions') or [], 'metrics': opts.get('metrics') or [], 'start_time': opts.get('start_time') or f'{opts.get('start_day')} 00:00:00', 'end_time': opts.get('end_time') or f'{opts.get('end_day')} 23:59:59', 'page': opts.get('page') or 1, 'page_size': opts.get('page_size') or 100}
        if opts.get('filters'):
            params['filters'] = opts['filters']
        if opts.get('order_by'):
            params['order_by'] = opts['order_by']
        return self._get(PATH_UNI_MATERIAL_DATA, params)

    def video_library(self, advertiser_id, page=1, page_size=100):
        '''千川素材库（视频库）：含已删除、含本区间 0 消耗的视频。'''

        return self._get(PATH_VIDEO_LIBRARY, {'advertiser_id': str(advertiser_id), 'page': page, 'page_size': page_size})

    def ad_materials(self, advertiser_id, ad_id, start_day, end_day, **opts):
        '''计划下素材列表（传统投放计划）。'''

        return self._get(PATH_AD_MATERIALS, {'advertiser_id': str(advertiser_id), 'ad_id': str(ad_id), 'filtering': {'material_type': opts.get('material_type') or 'VIDEO', 'having_cost': 'ALL', 'start_time': f'{start_day} 00:00:00', 'end_time': f'{end_day} 23:59:59'}, 'page': opts.get('page') or 1, 'page_size': opts.get('page_size') or 100, 'order_field': 'stat_cost', 'order_type': 'DESC'})

    def uni_ad_materials(self, advertiser_id, ad_id, start_day, end_day, **opts):
        '''全域推广计划下素材（ROI2 专用）。'''

        return self._get(PATH_UNI_AD_MATERIALS, {'advertiser_id': str(advertiser_id), 'ad_id': str(ad_id), 'filtering': {'material_type': opts.get('material_type') or 'VIDEO', 'start_date': start_day, 'end_date': end_day}, 'page': opts.get('page') or 1, 'page_size': opts.get('page_size') or 100})


def _fmt_money(value):
    if value is None:
        return '未返回'
    return f'{value:,.2f}'

MATCH_TOLERANCE = 0.03

def merge_account_metrics(result, metrics):
    '''把账户日报的消耗/优惠券/补贴写进采集结果。

    只覆盖接口确实返回了的项。截图 OCR 读到的旧值拿去对数：
      · 差 ≤1%：直接用接口的数，不吭声；
      · 差 1%~3%：用接口的数，记一句「按接口取数」；
      · 差 >3%（或接口报 0、画面有钱）：**保留截图数**，记一句「对不上」——
        宁可留画面上的数，也不能把整账户的口径写到单个直播间头上。
    返回 (用了哪些项的名称, 差异说明列表)。
    '''

    labels = {'cost': '总消耗', 'coupon': '千川智能优惠卷', 'subsidy': '平台补贴金额'}
    def old_value(text):
        '''截图上的数：去掉￥/¥，带「万」的乘一万。'''

        t = str(text or '').replace('￥', '').replace('¥', '').strip()
        if t.endswith('万'):
            base = _num(t[:-1])
            if base is not None:
                return base * 10000
            return
        return _num(t)

    used, diffs = [], []
    for key in ('cost', 'coupon', 'subsidy'):
        if key not in (metrics or {}):
            continue
        value = float(metrics[key])
        old_text = str(result.get(key, '') or '')
        old = old_value(old_text)
        if value == 0 and old and old > 1:
            diffs.append(f'{labels[key]}：API 报 0 / 截图 {old_text}（疑似账户不对）')
            continue
        if old is not None:
            diff = abs(value - old)
            if diff > max(1.0, abs(value) * MATCH_TOLERANCE):
                diffs.append(f'{labels[key]}：API {value:,.2f} / 截图 {old_text}，差太多，保留截图数（账户ID绑错或该账户跑了多个直播间？）')
                continue
        result[key] = f'{value:.2f}'
        used.append(labels[key])
        if old is None:
            continue
        if not abs(value - old) > max(1.0, abs(value) * 0.01):
            continue
        diffs.append(f'{labels[key]}：API {value:,.2f} / 截图 {old_text}（按接口取数）')
        continue
    return used, diffs

def _choose_account(accounts, advertiser_id='', account_name=''):
    '''按「指定 ID → 同名 → 名字包含 → 第一个」挑账户，绝不硬绑。'''

    want_id = str(advertiser_id or '').strip()
    if want_id:
        for acc in accounts:
            if acc['id'] != want_id:
                continue
            return acc
        return {'id': want_id, 'name': '（手动填的 ID，不在授权列表里）', 'role': '', 'manual': True}
    name = str(account_name or '').strip()
    if name:
        for acc in accounts:
            if acc['name'] != name:
                continue
            return acc
        for acc in accounts:
            if not name:
                continue
            if name in acc['name'] or acc['name'] in name:
                return acc
    if accounts:
        return accounts[0]

def _brief(value, limit=900):
    text = json.dumps(value, ensure_ascii=False, default=str)
    if len(text) <= limit:
        return text
    return text[:limit] + ' …（截断）'

def probe(token, advertiser_id='', account_name=''):
    '''诊断入口：返回一个可以直接展示的字典，其中 text 是完整报告。'''

    now = datetime.now()
    client = QianchuanClient(token)
    lines = ['千川 API 测试结果', f'测试时间：{now:%Y-%m-%d %H:%M:%S}', '', '一、Access-Token 和授权账户']
    try:
        accounts = client.authorized_accounts()
    except ApiError as e:
        if _is_token_error(e.code):
            raise ApiError(f'Access-Token 无效或已过期：{e.message}', e.code, e.rid)
        raise ApiError(f'Access-Token 用不了：{e.message}', e.code, e.rid)
    lines.append(f'授权投放账户：{len(accounts)} 个')
    for acc in accounts[:30]:
        lines.append(f'  - {acc['id']}  {acc['name']}  {acc['role']}')
    if len(accounts) > 30:
        lines.append(f'  …… 还有 {len(accounts) - 30} 个')
    if not accounts:
        lines.append('  （这个 token 名下没有授权账户，后面没法查数）')
        return {'accounts': [], 'selected': None, 'report': None, 'five_min': [], 'text': '\n'.join(lines)}
    selected = _choose_account(accounts, advertiser_id, account_name)
    lines.append('')
    lines.append(f'二、账户日报（{selected['id']}  {selected['name']}）')
    if not str(advertiser_id or '').strip() and not account_name:
        lines.append('（没填投放账户 ID，先拿授权列表里的第一个试；查不了就在设置里填千川后台的投放账户 ID）')
    report = None
    try:
        report = client.account_report(selected['id'])
    except ApiError as e:
        lines.append(f'取数失败：{e.display()}')
        if e.code == 40002 or "doesn't exist or the role is wrong" in e.message:
            lines.append('  → 这个 ID 查不了报表（账户不存在或角色不对）。多半是 /oauth2/advertiser/get/ 返回的店铺/其他角色账户，不是投放账户。\n  → 请在千川后台复制「投放账户 ID」（纯数字），填到设置页「投放账户ID」再测。')
    if report:
        metrics = report.get('metrics') or {}
        lines.append(f'通道：{report['channel']}；可用字段：{', '.join(report['fields'])}')
        if report.get('degraded'):
            lines.append('注意：这个 token 有字段没权限，已按有权限的字段降级取数。')
        lines.append(f'总消耗：{_fmt_money(metrics.get('cost'))}')
        lines.append(f'千川智能优惠卷：{_fmt_money(metrics.get('coupon'))}')
        lines.append(f'平台补贴金额：{_fmt_money(metrics.get('subsidy'))}')
        lines.append(f'成交金额（参考）：{_fmt_money(metrics.get('gmv'))}')
        lines.append(f'ROI（参考）：{metrics.get('roi', '未返回')}')
        lines.append('')
        lines.append('四组通道试下来的结果：')
        for item in report.get('attempts') or []:
            lines.append(f'  - {item}')
        missing = [name for key, name in (('coupon', '千川智能优惠卷'), ('subsidy', '平台补贴金额'))
             if key not in metrics]
        if missing:
            lines.append('缺少：' + '、'.join(missing) + '（这几项只能继续用大屏 OCR）')
    lines.append('')
    lines.append('三、5 分钟窗口探测（只看接口认不认这种查法）')
    five = client.five_minute_probe(selected['id'])
    for item in five:
        if item['ok']:
            lines.append(f'  - {item['label']}：通过，返回 {item['rows']} 行，stat_cost 合计 {_fmt_money(item['total'])}')
        else:
            lines.append(f'  - {item['label']}：失败（错误码 {item['code']}：{item['message']}）')
    if all((not item['ok'] for item in five)):
        if all((item['code'] == 40002 for item in five)):
            lines.append('  → 三种写法都报 40002（账户不存在或角色不对），是账户 ID 的问题，不是接口不支持；把投放账户 ID 填对再测。')
        else:
            lines.append('  → 这几种写法都没通过，5 分钟数据不能从这几个接口直接查。')
    elif all((item['ok'] for item in five)):
        lines.append('  → 三种写法都通过，5 分钟数据可查；还要拿真实页面数核对口径。')
    else:
        lines.append('  → 有的通、有的不通，按上面通过的那种写法继续验证。')
    lines.append('')
    lines.append('四、原始返回（排查用，已截断）')
    if report:
        lines.append('账户日报：')
        lines.append(_brief(report.get('raw')))
    for item in five:
        lines.append(f'5分钟·{item['label']}：')
        lines.append(_brief(item.get('raw')))
    return {'accounts': accounts, 'selected': selected, 'report': report, 'five_min': five, 'text': '\n'.join(lines)}

