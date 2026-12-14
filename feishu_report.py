'''飞书报表：把直播值守每轮的数据自动发到对应飞书群。

只在“直播值守”有新一轮数据时才发，不参与采集流程：
  · 每 15 分钟轮：发「X小时ROI单人ROI」复制文本；
  · 整点轮：再发 千川+罗盘+素材表现 合并大图 + 原飞书表格截图。

为什么原表截图要开浏览器：飞书开放平台没有“表格截图/导出图片”接口，
只能读单元格或导出 xlsx/csv/pdf；客户端里的“下载为图片”是本地功能，
服务端调不到。所以这里用一份专门的飞书网页登录态（profile feishu_1），
打开原表、截网页图。登录一次即可，过期了点页面上的「飞书扫码登录」。
'''

import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path
import ec_config
from config_manager import get_app_dir
from link_reader import (FeishuClient, FeishuError, match_sheet, _resolve_and_sheets)
from log_setup import get_logger
logger = get_logger('feishu_report')
PROFILE = 'feishu_1'
SHOT_ROOT = get_app_dir() / 'feishu_report' / 'shots'
CONFIG_PATH = ec_config.DATA / 'feishu_report.json'
LOGIN_MARK = ec_config.DATA / 'feishu_report_login.json'
VIEWPORT = {'width': 3000, 'height': 1900}
CROP_BOX = (300, 60, 3000, 1100)
DEFAULT_CONFIG = {'text15': True, 'hourly': True, 'rooms': {'room_official_sample': {'group': '产品A测试', 'chat_id': 'oc_00000000000000000000000000000000', 'source': 'manual'}, 'room_skincare_demo_产品B官方直播间': {'group': '产品B测试', 'chat_id': 'oc_00000000000000000000000000000001', 'source': 'manual'}}}

def _error_text(exc):
    '''失败文案统一带上飞书返回码 —— 静默失败查不出来，码和原因必须落日志。'''

    code = getattr(exc, 'code', None)
    tail = f'（飞书 code={code}）' if code is not None else ''
    return f'{type(exc).__name__}: {exc}{tail}'

def load_config():
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding='utf-8'))
    except Exception:
        data = {}
    cfg = dict(DEFAULT_CONFIG)
    cfg.update({k: v for k, v in (data or {}).items()
         if k in ('text15', 'hourly', 'rooms')})
    if 'rooms' in (data or {}):
        cfg['rooms'] = dict(data.get('rooms') or {})
    else:
        cfg['rooms'] = dict(DEFAULT_CONFIG['rooms'])
    if not CONFIG_PATH.exists():
        _save(cfg)
    return cfg

def _save(cfg):
    try:
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = CONFIG_PATH.with_name(CONFIG_PATH.name + '.tmp')
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding='utf-8')
        os.replace(tmp, CONFIG_PATH)
        return
    except Exception as e:
        logger.warning('飞书报表配置保存失败：%s', e)

def update_config(**kwargs):
    cfg = load_config()
    for key in ('text15', 'hourly'):
        if key in kwargs:
            cfg[key] = bool(kwargs[key])
    _save(cfg)
    return cfg

_CLIENT_LOCK = threading.Lock()
_CLIENT = {}

def _client():
    old = _old_config()
    app_id = str(old.get('feishu_app_id') or '').strip()
    secret = str(old.get('feishu_app_secret') or '').strip()
    if not app_id or not secret:
        raise RuntimeError('还没配飞书 App ID / App Secret（设置里配一次）')
    key = app_id, secret
    with _CLIENT_LOCK:
        if key not in _CLIENT:
            _CLIENT[key] = FeishuClient(app_id, secret)
        return _CLIENT[key]

def _old_config():
    path = get_app_dir() / 'config.json'
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except Exception:
        return {}

def _app_token():
    return _client().tenant_token()

def send_text(chat_id, text):
    '''给群发一条文本。'''

    client = _client()
    client.tenant_token()
    client._request('POST', '/im/v1/messages', payload={'receive_id': chat_id, 'msg_type': 'text', 'content': json.dumps({'text': text}, ensure_ascii=False)}, params={'receive_id_type': 'chat_id'})
    return True

def _upload_image(path):
    '''上传图片素材，返回 image_key（群发图片要先换这个）。'''

    path = Path(path)
    token = _app_token()
    boundary = '----liveboard' + uuid.uuid4().hex
    body = f'--{boundary}\r\nContent-Disposition: form-data; name="image_type"\r\n\r\nmessage\r\n--{boundary}\r\nContent-Disposition: form-data; name="image"; filename="{path.name}"\r\nContent-Type: image/png\r\n\r\n'.encode('utf-8') + path.read_bytes() + f'\r\n--{boundary}--\r\n'.encode()
    req = urllib.request.Request('https://open.feishu.cn/open-apis/im/v1/images', data=body, method='POST')
    req.add_header('Content-Type', f'multipart/form-data; boundary={boundary}')
    req.add_header('Authorization', 'Bearer ' + token)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            obj = json.loads(resp.read().decode('utf-8', 'replace'))
    except urllib.error.HTTPError as e:
        obj = json.loads(e.read().decode('utf-8', 'replace'))
    if obj.get('code') not in (0, None):
        raise RuntimeError('飞书图片上传失败：' + str(obj.get('msg') or obj))
    return (obj.get('data') or {}).get('image_key') or ''

def send_image(chat_id, path):
    key = _upload_image(path)
    if not key:
        raise RuntimeError('飞书没返回 image_key')
    _client()._request('POST', '/im/v1/messages', payload={'receive_id': chat_id, 'msg_type': 'image', 'content': json.dumps({'image_key': key})}, params={'receive_id_type': 'chat_id'})
    return True

def find_chat_id(group_name):
    '''按群名找 chat_id（应用机器人已经在群里才看得到）。'''

    client = _client()
    client.tenant_token()
    obj = client._request('GET', '/im/v1/chats', params={'page_size': 100})
    for item in (obj.get('data') or {}).get('items') or []:
        if str(item.get('name') or '').strip() != str(group_name).strip():
            continue
        return str(item.get('chat_id') or '')
    return ''

def list_chats():
    '''列出应用机器人所在的群（只读），给「发到哪个群」的下拉框用。

    飞书 /im/v1/chats 一页最多 100 个，必须翻页 —— 群多的时候只取第一页，
    新群永远选不到。返回 [{"name": 群名, "chat_id": oc_...}]。
    '''

    client = _client()
    client.tenant_token()
    out, token = [], ''
    while True:
        params = {'page_size': 100}
        if token:
            params['page_token'] = token
        obj = client._request('GET', '/im/v1/chats', params=params)
        data = obj.get('data') or {}
        for item in data.get('items') or []:
            cid = str(item.get('chat_id') or '').strip()
            if not cid:
                continue
            out.append({'name': str(item.get('name') or '').strip(), 'chat_id': cid})
        token = str(data.get('page_token') or '')
        if not data.get('has_more') or not token:
            return out

def bind_room(room_key, chat_id=''):
    '''把一间直播间绑定到某个飞书群；chat_id 传空 = 解除绑定。

    只接受机器人当前所在群里的 chat_id：群名从飞书现查，不信前端传的名字。
    机器人被移出群时这里会直接报错，不会再静默不推送。
    '''

    key = str(room_key or '').strip()
    if not key:
        raise RuntimeError('没指定直播间')
    room = _find_room(key)
    if room is None:
        raise RuntimeError(f'配置里没有这间直播间：{key}')
    cfg = load_config()
    chat = str(chat_id or '').strip()
    if not chat:
        (cfg.get('rooms') or {}).pop(key, None)
        _save(cfg)
        if key in (load_config().get('rooms') or {}):
            raise RuntimeError(f'解除绑定没写进配置：{CONFIG_PATH}')
        return {}
    name = ''
    for item in list_chats():
        if item['chat_id'] != chat:
            continue
        name = item['name']
        break
    if not name:
        raise RuntimeError('这个群不在应用机器人的群列表里：机器人可能被移出群了，把机器人拉回群后点「刷新群列表」再选')
    owner = _owner_of(cfg, chat, key)
    if owner:
        raise RuntimeError(f'群「{name}」已经绑给「{owner}」，两个直播间不能发同一个群')
    cfg.setdefault('rooms', {})[key] = {'group': name, 'chat_id': chat, 'source': 'manual'}
    _save(cfg)
    with _CHATS_LOCK:
        _CHATS_CACHE['at'] = 0.0
    saved = (load_config().get('rooms') or {}).get(key) or {}
    if saved.get('chat_id') != chat:
        raise RuntimeError(f'绑定没写进配置：{CONFIG_PATH}（检查文件是否只读）')
    return cfg['rooms'][key]

MATCH_MIN = 0.6
CANDIDATE_MIN = 0.3
CHAT_TTL = 30
_GENERIC_WORDS = ('直播间', '直播', '官方旗舰店', '官方', '旗舰店', '专卖店', '专营店', '店铺', '小店', '账号', '店')
_KEYWORD_RULES = [('水光', ('水光',)), ('产品B', ('产品B',)), ('产品C', ('产品C', '产品A膜')), ('产品E', ('产品E',)), ('产品D', ('产品D',)), ('旗舰', ('官方旗舰店', '旗舰店')), ('产品F', ('产品F', '产品B')), ('面膜', ('面膜', '产品C')), ('AIGC', ('AIGC',)), ('直投', ('直投',))]
_CHATS_CACHE = {'at': 0.0, 'items': []}
_CHATS_LOCK = threading.Lock()

def _norm_name(text):
    '''归一化群名/直播间名：去空格标点，再删掉通用词。'''

    raw = re.sub('[^\\w]+', '', str(text or '')).lower()
    for word in _GENERIC_WORDS:
        raw = raw.replace(word, '')
    return raw

def _lcs_len(a, b):
    '''最长公共子序列长度（只算长度，滚动数组）。'''

    if not a or not b:
        return 0
    prev = [0] * (len(b) + 1)
    for ch in a:
        cur = [0]
        for j, other in enumerate(b, 1):
            cur.append(prev[j - 1] + 1 if ch == other else max(prev[j], cur[-1]))
        prev = cur
    return prev[-1]

def _brand_prefix(names):
    '''直播间名共同的开头（品牌/店铺前缀），匹配时先剥掉再比。'''

    normed = [n for n in (_norm_name(x) for x in names if x) if n]
    if len(normed) < 2:
        return ''
    prefix = normed[0]
    for text in normed[1:]:
        i = 0
        while i < min(len(prefix), len(text)) and prefix[i] == text[i]:
            i += 1
        prefix = prefix[:i]
        if prefix:
            continue
        return ''
    prefix = prefix[:4]
    if len(prefix) >= 2:
        return prefix
    return ''

def _name_score(group_name, room_name, brand=''):
    '''群名与直播间名的相似度，0~1。'''

    g = _norm_name(group_name)
    r = _norm_name(room_name)
    if brand and r.startswith(brand):
        r = r[len(brand):]
    if not g or not r:
        return 0.0
    if g == r:
        return 1.0
    if g in r or r in g:
        return 0.95
    lcs = _lcs_len(g, r)
    if lcs < 3:
        return 0.0
    return lcs / max(1, min(len(g), len(r)))

def _chats():
    '''机器人所在群列表（带 30 秒缓存）。'''

    now = time.time()
    with _CHATS_LOCK:
        if _CHATS_CACHE['items'] and now - _CHATS_CACHE['at'] < CHAT_TTL:
            return list(_CHATS_CACHE['items'])
        items = list_chats()
        _CHATS_CACHE['at'] = now
        _CHATS_CACHE['items'] = items
        return list(items)

def refresh_chats():
    '''用户点「刷新群列表」：清缓存后重新拉，报表下一轮也能看到新群。'''

    with _CHATS_LOCK:
        _CHATS_CACHE['at'] = 0.0
    return list_chats()

def _room_label(key):
    room = _find_room(key) or {}
    return str(room.get('name') or key)

def _owner_of(cfg, chat_id, key):
    '''这个群是否已经绑给了另一间直播间；返回那一间的名字。'''

    chat_id = str(chat_id or '')
    if not chat_id:
        return ''
    for other, mapping in (cfg.get('rooms') or {}).items():
        if str(other) == str(key):
            continue
        if str((mapping or {}).get('chat_id') or '') == chat_id:
            return _room_label(other)
    return ''

def _keyword_match(room_name, chats, taken):
    '''关键词白名单快速匹配：群名和直播间名同时包含某个关键词就命中。

    返回命中的群列表 [(chat, keyword)]；0 个=没命中，1 个=唯一命中，≥2 个=歧义。
    '''

    hits = []
    for group_kw, room_kws in _KEYWORD_RULES:
        room_hit = any((kw in room_name for kw in room_kws))
        if room_hit:
            for chat in chats:
                if chat['chat_id'] in taken:
                    continue
                if group_kw in chat['name']:
                    hits.append((chat, group_kw))
    seen = set()
    unique = []
    for chat, kw in hits:
        if chat['chat_id'] not in seen:
            seen.add(chat['chat_id'])
            unique.append((chat, kw))
    return unique

def match_groups(room_name, chats, taken=None, brand=''):
    '''纯匹配：给定直播间名和群列表，判定唯一目标群。

    taken: {chat_id: 占用它的直播间名} —— 已被别的直播间绑定的群独占。
    返回 matched / ambiguous / none / conflict，绝不猜。

    优先级：关键词白名单 → LCS 相似度。
    '''

    taken = taken or {}
    kw_hits = _keyword_match(room_name, chats, taken)
    if len(kw_hits) == 1:
        chat, kw = kw_hits[0]
        return {'reason': 'matched', 'score': 0.99, 'group': chat['name'], 'chat_id': chat['chat_id'], 'detail': f'关键词命中「{kw}」→「{chat['name']}」', 'candidates': []}
    if len(kw_hits) > 1:
        names = [f'{c['name']}(关键词:{kw})' for c, kw in kw_hits]
        return {'reason': 'ambiguous', 'detail': f'关键词匹配到多个群：{' / '.join(names)}', 'candidates': names[:3]}
    scored = [(round(_name_score(c['name'], room_name, brand), 2), c) for c in chats]
    scored.sort(key=(lambda pair: -pair[0]))
    hits = [pair for pair in scored if pair[0] >= MATCH_MIN]
    free = [pair for pair in hits if pair[1]['chat_id'] not in taken]
    used = [pair for pair in hits if pair[1]['chat_id'] in taken]
    cands = [f'{c['name']}（{s:.2f}）' for s, c in scored
         if s >= CANDIDATE_MIN][:3]
    if used and (not free or used[0][0] >= free[0][0]):
        score, chat = used[0]
        return {'reason': 'conflict', 'score': score, 'group': chat['name'], 'chat_id': chat['chat_id'], 'owner': taken.get(chat['chat_id']) or '其它直播间', 'detail': f'群「{chat['name']}」已经绑给「{taken.get(chat['chat_id']) or '其它直播间'}」，两个直播间不能发同一个群', 'candidates': cands}
    if len(free) > 1:
        return {'reason': 'ambiguous', 'detail': '未识别到唯一对应群（有歧义）', 'candidates': [f'{c['name']}（{s:.2f}）' for s, c in free]}
    if len(free) == 1:
        score, chat = free[0]
        return {'reason': 'matched', 'score': score, 'group': chat['name'], 'chat_id': chat['chat_id'], 'detail': f'群名自动匹配「{chat['name']}」（相似度 {score:.2f}）', 'candidates': cands}
    return {'reason': 'none', 'detail': '未识别到对应群', 'candidates': cands}

def resolve_for(key, cfg=None, persist=True):
    '''判定这间直播间这一轮发到哪个群。

    手动绑定优先；自动学到的绑定先复用，群没了再重新识别。
    返回 (mapping 或 None, verdict)；mapping 为 None 时这一轮不发。
    '''

    cfg = cfg or load_config()
    key = str(key or '')
    rooms = cfg.get('rooms') or {}
    cur = dict(rooms.get(key) or {})
    bound_chat = str(cur.get('chat_id') or '').strip()
    source = str(cur.get('source') or ('manual' if bound_chat else '')).strip()
    room_name = _room_label(key)
    try:
        chats = _chats()
    except Exception as e:
        return None, {'reason': 'error', 'detail': f'拉机器人所在群列表失败：{_error_text(e)}'}
    by_id = {c['chat_id']: c for c in chats}
    if bound_chat and source == 'manual':
        if bound_chat not in by_id:
            return None, {'reason': 'chat_missing', 'group': cur.get('group') or '', 'chat_id': bound_chat, 'detail': f'手动绑定的群「{cur.get('group') or bound_chat}」已不在机器人所在的群（机器人可能被移出群）', 'candidates': [c['name'] for c in chats[:5]]}
        owner = _owner_of(cfg, bound_chat, key)
        if owner:
            return None, {'reason': 'conflict', 'group': by_id[bound_chat]['name'], 'chat_id': bound_chat, 'owner': owner, 'detail': f'群「{by_id[bound_chat]['name']}」已经绑给「{owner}」，两个直播间不能发同一个群'}
        return {'group': by_id[bound_chat]['name'], 'chat_id': bound_chat, 'source': 'manual'}, {'reason': 'manual', 'group': by_id[bound_chat]['name'], 'chat_id': bound_chat, 'score': 1.0, 'detail': '按手动绑定发'}
    if bound_chat and source == 'auto':
        if bound_chat not in by_id:
            return None, {'reason': 'chat_missing', 'group': cur.get('group') or '', 'chat_id': bound_chat, 'detail': f'自动识别的群「{cur.get('group') or bound_chat}」已不在机器人所在的群（机器人可能被移出群）', 'candidates': [c['name'] for c in chats[:5]]}
        owner = _owner_of(cfg, bound_chat, key)
        if owner:
            return None, {'reason': 'conflict', 'group': by_id[bound_chat]['name'], 'chat_id': bound_chat, 'owner': owner, 'detail': f'自动识别的群「{by_id[bound_chat]['name']}」已经被「{owner}」占用'}
        return {'group': by_id[bound_chat]['name'], 'chat_id': bound_chat, 'source': 'auto'}, {'reason': 'learned', 'group': by_id[bound_chat]['name'], 'chat_id': bound_chat, 'score': 1.0, 'detail': '沿用上次自动识别的群'}
    taken = {str((m or {}).get('chat_id') or ''): _room_label(k) for k, m in rooms.items()
         if str(k) != key
         if str((m or {}).get('chat_id') or '')}
    brand = _brand_prefix([r.get('name') or '' for r in ec_config.load().get('rooms') or []])
    verdict = match_groups(room_name, chats, taken, brand)
    if verdict['reason'] != 'matched':
        return None, verdict
    mapping = {'group': verdict['group'], 'chat_id': verdict['chat_id'], 'source': 'auto'}
    if persist:
        fresh = load_config()
        now = (fresh.get('rooms') or {}).get(key) or {}
        if str(now.get('chat_id') or '').strip():
            if str(now.get('source') or 'manual') == 'manual':
                return {'group': now.get('group') or '', 'chat_id': str(now.get('chat_id')), 'source': 'manual'}, {'reason': 'manual', 'group': now.get('group') or '', 'chat_id': now.get('chat_id'), 'score': 1.0, 'detail': '按手动绑定发'}
        fresh.setdefault('rooms', {})[key] = mapping
        _save(fresh)
    verdict['detail'] += '，已记住'
    return mapping, verdict

def _sheet_info(room):
    '''返回 (web_url, sheet_id, sheet_title, url_for_api)。'''

    name = str(room.get('sheet_account') or '').strip()
    if not name:
        raise RuntimeError('这间没填飞书工作表名（sheet_account）')
    old = _old_config()
    url = str(room.get('sheet_url') or old.get('feishu_url') or '').strip()
    client = _client()
    sp, sheets = _resolve_and_sheets(client, client.app_id, url)
    sheet = match_sheet(sheets, name)
    if sheet is None:
        raise RuntimeError(f'飞书表里找不到工作表「{name}」')
    return url, sheet['id'], sheet.get('title') or name

def _with_sheet(url, sheet_id):
    parts = urllib.parse.urlsplit(url)
    query = urllib.parse.parse_qs(parts.query, keep_blank_values=True)
    query['sheet'] = [sheet_id]
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(query, doseq=True), parts.fragment))

def _login_words(text):
    return any((w in text for w in ('扫码登录', '请使用 豆包/飞书移动端扫码')))

def _page_text(page):
    try:
        return page.inner_text('body') or ''
    except Exception:
        return ''

def _non_white_ratio(path):
    try:
        from PIL import Image
        im = Image.open(path).convert('RGB')
        small = im.resize((max(1, im.width // 8), max(1, im.height // 8)))
        total = small.width * small.height
        lit = 0
        for r, g, b in small.getdata():
            if r > 244 and g > 244:
                if b > 244:
                    continue
            lit += 1
        return lit / max(1, total)
    except Exception:
        return 1.0

_GUTTER_X = (304, 344)
_COL_BAND_Y = (1020, 1090)
_HEAD_WORDS = ('主播', '时间', 'gmv', '消耗', '销售额', 'roi', '目标', '场次')
_TIME_RE = re.compile('\\d{1,2}:\\d{2}\\s*[-~～—]\\s*\\d{1,2}:\\d{2}')
_METRIC_WORDS = ('消耗', 'gmv', 'roi', '销售额', '补贴', '投放', '成交', '支付', '优惠', '金额')
_METRIC_SKIP = ('目标', '完成率', '退货率', '占比', '率', '同比', '环比')

def _text(value):
    return str('' if value is None else value).replace(' ', '').replace('　', '').lower()

def _number(value):
    if isinstance(value, bool):
        return
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value or '').strip().replace(',', ''))
    except ValueError:
        return

def _is_metric(text):
    return any((w in text for w in _METRIC_WORDS)) and not any((w in text for w in _METRIC_SKIP))

def sheet_span(values):
    '''算「今天这张表」的有效范围。

    返回 {"header": 表头行号, "last": 最后一个属于当天的行号, "col": 有效列数}，
    行号从 1 开始；当天还没开始（一个主播都没有）时 last 为 None（只截表头）。

    判定规则（不能只看指标有没有数 —— 主播还没开播的那几个整点是
    0 / #DIV/0!，但那一行仍属于当天表，漏掉就整块少一个主播）：
      · 表头 = 前 6 行里命中「主播/时间/gmv/消耗…」最多的那一行；
      · 当天从「第一个有 主播 / 目标gmv 的行」开始算（合并单元格只有首行有值）；
      · 当天开始之后，只要 时间 列写着 HH:MM-HH:MM（含跨天的 24:07-01:07）
        就算这一行属于当天 —— 指标是 0 / #DIV/0! 也照留，保证主播块整块不断；
      · 只有两种停法：整行全空（主播、目标、时间全空），或又冒出一行新表头
        （下面接了昨天的表）。
    '''

    rows = list(values or [])
    if not rows:
        return {'header': 1, 'last': None, 'col': 0}
    head_idx, head_hits = 0, 0
    for i, row in enumerate(rows[:6]):
        hits = sum((1 for c in row
             if any((w in _text(c) for w in _HEAD_WORDS))))
        if hits > head_hits:
            head_idx, head_hits = i, hits
    header = rows[head_idx]
    time_cols = [i for i, c in enumerate(header) if '时间' in _text(c)]
    metric_cols = [i for i, c in enumerate(header) if _is_metric(_text(c))]
    if _text(c) in ('主播', '主播名', '主播姓名') or _text(c).startswith('目标gmv'):
        pass
    anchor_cols = [i for i, c in enumerate(header)]
    last = None
    started = not anchor_cols
    for i in range(head_idx + 1, len(rows)):
        row = rows[i]
        if all((_text(c) == '' for c in row)):
            break
        if sum((1 for c in row
             if any((w in _text(c) for w in _HEAD_WORDS)))) >= 2:
            break
        anchor = any((j < len(row) and _text(row[j]) != '' for j in anchor_cols))
        stamp = any((j < len(row) and _TIME_RE.search(str(row[j] or '')) for j in time_cols))
        if anchor:
            started = True
            last = i + 1
        elif started and stamp:
            last = i + 1
        else:
            if not started:
                continue
            if not metric_cols:
                continue
            nums = [_number(row[c]) for c in metric_cols if c < len(row)]
            if not any((n is not None and n > 0 for n in nums)):
                continue
            last = i + 1
    col = 0
    upto = last if last is not None else head_idx + 1
    for row in rows[:upto]:
        for j, c in enumerate(row, 1):
            if _text(c) != '':
                col = max(col, j)
    return {'header': head_idx + 1, 'last': last, 'col': col}

def _read_span(url, sheet_id):
    '''读这张工作表的单元格值，算有效范围（不需要开浏览器）。'''

    client = _client()
    sp, _sheets = _resolve_and_sheets(client, client.app_id, url)
    values = client.read_values(sp, sheet_id, 'A1:BZ200', 'UnformattedValue')
    return sheet_span(values)

def _grid_pixel(p):
    r, g, b = p[0], p[1], p[2]
    return r < 240 and g < 240 and b < 240 and max(r, g, b) - min(r, g, b) <= 18

def _h_lines(px, h, x0, x1, y0=100):
    '''在一条竖带里找「横贯整带」的网格线，返回 y 列表（行边界）。'''

    need = int(0.9 * (x1 - x0 + 1))
    lines = []
    for y in range(y0, h):
        n = 0
        for x in range(x0, x1 + 1):
            if _grid_pixel(px[x, y]):
                n += 1
        if not n >= need:
            continue
        if lines and y - lines[-1] <= 1:
            lines[-1] = y
        else:
            lines.append(y)
    return lines

def _v_lines(px, w, y0, y1):
    '''在一条横带里找竖直网格线，返回 x 列表（列边界）。'''

    need = int(0.7 * (y1 - y0))
    lines = []
    for x in range(w):
        n = sum((1 for y in range(y0, y1) if _grid_pixel(px[x, y])))
        if not n >= need:
            continue
        if lines and x - lines[-1] <= 1:
            lines[-1] = x
        else:
            lines.append(x)
    return lines

def _row_origin(lines):
    '''第 1 行上边界在 lines 里的下标 —— 即列标题 A/B/C 那条 ~24px 带的下沿。'''

    if len(lines) < 4:
        return
    gaps = [lines[i + 1] - lines[i] for i in range(min(len(lines) - 1, 7))]
    idx = None
    for i, gap in enumerate(gaps):
        if 18 <= gap <= 26:
            idx = i
    if idx is None:
        return
    top = lines[idx + 1]
    if 140 <= top:
        if top <= 340:
            return idx + 1

def _crop_box_for(raw_path, span):
    '''把「第几行·第几列」折成像素裁剪框；量不出来返回 None（用老固定框）。'''

    from PIL import Image
    im = Image.open(raw_path)
    w, h = im.size
    px = im.convert('RGB').load()
    lines = _h_lines(px, h, _GUTTER_X[0], _GUTTER_X[1], 100)
    origin = _row_origin(lines)
    if origin is None:
        return
    row = span.get('last') or span.get('header') or 1
    idx = origin + row
    bottom = (lines[idx] if idx < len(lines) else lines[-1]) + 2
    y0, y1 = _COL_BAND_Y[0], min(_COL_BAND_Y[1], h - 1)
    cols = _v_lines(px, w, y0, y1)
    used = int(span.get('col') or 0)
    if 0 < used < len(cols):
        right = cols[used]
    else:
        right = w
    left, top = CROP_BOX[0], CROP_BOX[1]
    if right <= left + 600 or bottom <= top + 80:
        return
    return left, top, right, bottom

def capture_sheet(room, out_path, log=None):
    '''打开原飞书表并截图，返回 out_path。失败抛 RuntimeError。'''

    import browser
    url, sheet_id, title = _sheet_info(room)
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    raw = out_path.with_name(out_path.stem + '_raw.png')
    log = log or (lambda *_: None)
    log(f'打开飞书原表：{title}')
    span = None
    try:
        span = _read_span(url, sheet_id)
        if span.get('last'):
            log(f'截图范围：表头第 {span['header']} 行 ~ 最后主播块末行（第 {span['last']} 行），前 {span['col']} 列')
        else:
            log(f'截图范围：当天还没开播，只截表头（第 {span['header']} 行），前 {span['col']} 列')
    except Exception as e:
        log(f'读表值失败，按整窗范围截图：{e}')
    pw, ctx = browser.launch(PROFILE, headless=True, log=log)
    try:
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.set_viewport_size(VIEWPORT)
        page.goto(_with_sheet(url, sheet_id), wait_until='domcontentloaded', timeout=45000)
        ok = False
        for attempt in range(3):
            time.sleep(12 if attempt == 0 else 6)
            text = _page_text(page)
            if _login_words(text) or 'accounts.feishu.cn' in page.url:
                raise RuntimeError('飞书登录已过期，请点「飞书扫码登录」')
            page.screenshot(path=str(raw))
            from PIL import Image
            box = CROP_BOX
            if span:
                try:
                    box = _crop_box_for(raw, span) or CROP_BOX
                except Exception as e:
                    log(f'算裁剪范围失败，用整窗范围：{e}')
            Image.open(raw).crop(box).save(out_path)
            if _non_white_ratio(out_path) > 0.02:
                ok = True
                break
            log(f'截图还是空白（第 {attempt + 1} 次），再等一会')
        if not ok:
            raise RuntimeError('飞书表格没加载出来（截图空白）')
    finally:
        try:
            raw.unlink()
        except Exception:
            pass
        else:
            log(f'原表截图完成：{out_path.name}')
        finally:
            try:
                browser.close(pw, ctx)
            except Exception:
                pass

def login(log=None, wait_seconds=360):
    '''开有头 Chrome 让人扫码登录飞书网页，成功后写标记。'''

    import browser
    log = log or (lambda *_: None)
    url, sheet_id, title = _sheet_info(_demo_room())
    pw, ctx = browser.launch(PROFILE, headless=False, maximized=True, log=log)
    try:
        try:
            try:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                page.goto(_with_sheet(url, sheet_id), wait_until='domcontentloaded', timeout=45000)
                log('请在弹出的窗口里用飞书/豆包扫码登录…')
                deadline = time.time() + wait_seconds
                ok = False
                while time.time() < deadline:
                    text = _page_text(page)
                    if 'accounts.feishu.cn' not in page.url and ('产品A' in text or '产品C面膜' in text or '产品B' in text):
                        ok = True
                        break
                    time.sleep(3)
                if not ok:
                    raise RuntimeError('等待扫码登录超时，窗口已关闭，请重试')
                time.sleep(6)
                LOGIN_MARK.write_text(json.dumps({'at': datetime.now().strftime('%Y-%m-%d %H:%M:%S')}, ensure_ascii=False), encoding='utf-8')
                log('飞书网页登录成功，登录态已保存')
            except Exception as e:
                if type(e).__name__ == 'TargetClosedError':
                    raise RuntimeError('登录窗口被关闭了，没有保存登录态') from e
                raise
        finally:
            pass
    except Exception:
        pass
    try:
        browser.close(pw, ctx)
        return True
    except Exception:
        return True

def _demo_room():
    for room in ec_config.load().get('rooms') or []:
        if str(room.get('sheet_account') or '').strip() == '产品A':
            return room
    return {'sheet_account': '产品A'}

def login_ready():
    profile = ec_config.DATA / 'profiles' / PROFILE
    return profile.is_dir() and LOGIN_MARK.exists()

def merge_shots(paths, out_path, log=None):
    '''把千川/罗盘/素材表现竖着拼成一张，微信里一粘就是三张。'''

    from PIL import Image
    paths = [Path(p) for p in paths if p if Path(p).is_file()]
    if not paths:
        raise RuntimeError('这一轮没有大屏截图')
    ims = [Image.open(p).convert('RGB') for p in paths]
    max_w = 1600
    widths = [min(im.width, max_w) for im in ims]
    heights = [round(im.height * w / im.width) for im, w in zip(ims, widths)]
    gap = 12
    canvas = Image.new('RGB', (max(widths), sum(heights) + gap * (len(ims) - 1)), 'white')
    y = 0
    for im, w, h in zip(ims, widths, heights):
        if im.width != w:
            im = im.resize((w, h), Image.LANCZOS)
        canvas.paste(im, (0, y))
        y += h + gap
    if canvas.height > 6000:
        scale = 6000 / canvas.height
        canvas = canvas.resize((round(canvas.width * scale), 6000), Image.LANCZOS)
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_path, optimize=True)
    if log:
        log(f'合并大屏：{len(ims)} 张 → {out_path.name}')
    return out_path

class Reporter:
    def __init__(self):
        self.thread = None
        self.stop = threading.Event()
        self.logs = []
        self.started = ''
        self.seen = {}
        self.decisions = {}
        self.sent = 0
        self.last = ''
        self._lock = threading.RLock()

    def log(self, text):
        line = f'[{datetime.now():%H:%M:%S}] {text}'
        with self._lock:
            self.logs.append(line)
            if len(self.logs) > 300:
                self.logs = self.logs[-300:]

    def running(self):
        return bool(self.thread and self.thread.is_alive() and not self.stop.is_set())

    def status(self):
        with self._lock:
            return {'running': self.running(), 'started': self.started, 'logs': list(self.logs[-200:]), 'sent': self.sent, 'last': self.last, 'decisions': {k: dict(v) for k, v in self.decisions.items()}}

    def start(self, snapshot, watch_running):
        if self.running():
            return False
        self.stop = threading.Event()
        self.started = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        self.seen = {}
        self.decisions = {}
        self.sent = 0
        self.last = ''
        self.thread = threading.Thread(target=self._run, args=(snapshot, watch_running), name='feishu-report', daemon=True)
        self.thread.start()
        return True

    def stop_now(self):
        self.stop.set()
        if self.thread:
            self.thread.join(timeout=3)
        self.thread = None
        return True

    def _run(self, snapshot, watch_running):
        self.log('飞书报表已启动：只跟直播值守的轮次发，不会重复发同一轮')
        idle_logged = False
        while not self.stop.is_set():
            cfg = load_config()
            try:
                idle_logged = False
                for item in snapshot() or []:
                    try:
                        if not watch_running():
                            if not idle_logged:
                                self.log('直播值守没在跑，报表待命（值守启动后自动开始发）')
                                idle_logged = True
                            self.stop.wait(4)
                            continue
                    except Exception as e:
                        key = (item or {}).get('room_name') or (item or {}).get('room')
                        self.log(f'{key} 发送失败：{_error_text(e)}')
                        try:
                            self._handle(item, cfg)
                        except Exception as e:
                            self.log(f'报表循环出错：{type(e).__name__}: {e}')
                        continue
            except Exception as e:
                self.log(f'报表循环出错：{type(e).__name__}: {e}')
            self.stop.wait(4)
        self.log('飞书报表已停止')

    def _handle(self, item, cfg):
        key = str(item.get('room') or '')
        if not key:
            return
        at = str(item.get('at') or '')
        if not at:
            return
        token = str(item.get('stamp') or at)
        with self._lock:
            if key not in self.seen:
                self.seen[key] = token
                self.log(f'{item.get('room_name') or key}：已就位，等下一轮')
                return
            if self.seen.get(key) == token:
                return
            self.seen[key] = token
        self._send_round(item, cfg, at)

    def _record(self, name, key, mapping, verdict):
        '''把这一轮的识别结果落进界面状态，并把「判定到哪、依据是什么」写进日志。'''

        verdict = verdict or {}
        reason = str(verdict.get('reason') or '')
        group = (mapping or {}).get('group') or verdict.get('group') or ''
        chat_id = (mapping or {}).get('chat_id') or verdict.get('chat_id') or ''
        with self._lock:
            self.decisions[key] = {'reason': reason, 'group': group, 'chat_id': chat_id, 'source': (mapping or {}).get('source') or '', 'score': verdict.get('score'), 'detail': verdict.get('detail') or '', 'candidates': list(verdict.get('candidates') or []), 'at': datetime.now().strftime('%H:%M:%S')}
        if mapping:
            if mapping.get('source') == 'manual':
                why = '手动绑定'
            elif reason == 'learned':
                why = '沿用自动识别'
            else:
                why = f'群名匹配 {float(verdict.get('score') or 0):.2f}'
            self.log(f'{name} → {group}（{why}）')
            return
        detail = str(verdict.get('detail') or '没识别到对应群')
        cands = list(verdict.get('candidates') or [])
        if reason in ('none', 'ambiguous') and cands:
            detail += '（候选：' + ' / '.join(cands) + '）'
        self.log(f'{name}：{detail}，这一轮不推')

    def _send_round(self, item, cfg, at):
        key = str(item.get('room') or '')
        status = item.get('room_status') or ''
        if isinstance(status, (list, tuple)):
            status = status[0] if status else ''
        if str(status) == '已结束' or item.get('fatal'):
            self.log(f'{item.get('room_name') or key}：已下播/本轮无效，跳过')
            return
        if not (item.get('ok') and item.get('flow_ok')):
            self.log(f'{item.get('room_name') or key}：这一轮没采到大屏数/流速，不发（等自动补采的那一轮）')
            return
        room = _find_room(key)
        if room is None:
            self.log(f'{key}：直播间配置里找不到，跳过')
            return
        line = str(item.get('report_line') or '').strip()
        if not line:
            self.log(f'{room.get('name') or key}：这一轮没有可发的复制文本')
            return
        name = str(room.get('sheet_account') or room.get('name') or key)
        hourly = bool(item.get('hourly'))
        if not hourly and not cfg.get('text15'):
            return
        try:
            mapping, verdict = resolve_for(key, cfg)
        except Exception as e:
            self.log(f'{room.get('name') or key}：自动识别群失败：{_error_text(e)}')
        self._record(room.get('name') or key, key, mapping, verdict)
        if not mapping:
            return
        chat_id = str(mapping.get('chat_id') or '').strip()
        group = str(mapping.get('group') or '').strip()
        head = f'【{name}】{at[11:16]}'
        if hourly:
            head += ' 整点'
        text = head + '\n' + line
        send_text(chat_id, text)
        self._sent(f'{name} → {group}：{line}')
        if hourly:
            if cfg.get('hourly'):
                stamp = str(item.get('stamp') or '').replace('_', '-')
                suffix = stamp or datetime.now().strftime('%Y%m%d-%H%M%S')
                day_dir = SHOT_ROOT / datetime.now().strftime('%Y%m%d')
                shots = item.get('shots') or {}
                dash_paths = [shots.get(tag) for tag in ('千川', '罗盘', '素材表现')]
                try:
                    merged = merge_shots(dash_paths, day_dir / f'{name}_{suffix}_大屏.png', log=self.log)
                    send_image(chat_id, merged)
                    self._sent(f'{name} → {group}：大屏 3 张')
                except Exception as e:
                    self.log(f'{name}：大屏没发出去（{_error_text(e)}）')
                try:
                    if item.get('is_switch'):
                        self.log(f'{name}：换播轮，原表截图等直投写完再发')
                        return
                    sheet_png = capture_sheet(room, day_dir / f'{name}_{suffix}_飞书表.png', log=self.log)
                    send_image(chat_id, sheet_png)
                    self._sent(f'{name} → {group}：飞书原表截图')
                except Exception as e:
                    self.log(f'{name}：飞书原表截图没发出去（{_error_text(e)}）')

    def _sent(self, text):
        with self._lock:
            self.sent += 1
            self.last = text
            self.logs.append(f'[{datetime.now():%H:%M:%S}] 已发送 {text}')
        try:
            _cleanup_old_shots()
        except Exception:
            return


REPORTER = Reporter()

def _find_room(key):
    for room in ec_config.load().get('rooms') or []:
        if room.get('key') != key:
            continue
        return room

def send_sheet_shot(room_key, log=None):
    '''换播直投写完后补发飞书原表截图（图里能看到刚填的直投两列）。

    换播轮报表线程会跳过原表截图，等这里补发；失败只记日志，不抛。
    '''

    log = log or (lambda *_: None)
    try:
        cfg = load_config()
        room = _find_room(room_key)
        if room is None:
            log(f'{room_key}：直投后原表截图跳过，配置里找不到这间')
            return False
        mapping, _verdict = resolve_for(room_key, cfg)
        chat_id = str((mapping or {}).get('chat_id') or '').strip()
        group = str((mapping or {}).get('group') or '').strip()
        if not chat_id:
            log(f'{room_key}：没识别到飞书群，直投后原表截图不发')
            return False
        name = str(room.get('sheet_account') or room.get('name') or room_key)
        stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
        day_dir = SHOT_ROOT / datetime.now().strftime('%Y%m%d')
        out = day_dir / f'{name}_{stamp}_飞书表_直投后.png'
        png = capture_sheet(room, out, log=log)
        send_image(chat_id, png)
        log(f'{name} → {group}：飞书原表截图（直投后）')
        return True
    except Exception as e:
        log(f'{room_key}：直投后原表截图没发出去（{_error_text(e)}）')
        return False

def _cleanup_old_shots(days=3):
    '''原表截图留 3 天，别一直涨。'''

    cutoff = time.time() - days * 86400
    if not SHOT_ROOT.exists():
        return
    for sub in SHOT_ROOT.iterdir():
        try:
            if sub.is_dir() and sub.stat().st_mtime < cutoff:
                for p in sub.glob('*'):
                    p.unlink()
                sub.rmdir()
        except Exception:
            continue

_SR_ANCHOR = ('主播', '主播名')
_SR_TARGET = ('目标gmv', '目标GMV', '目标金额', '今日目标')
_SR_TOTAL_SALES = ('总销售额（加智能优惠券）', '总销售额（加智能优惠券金额）', '总销售额')
_SR_COUPON = ('智能优惠券', '千川智能优惠卷', '千川智能优惠券', '千川智能优惠卷', '优惠券成交金额')
_SR_HOUR_GMV = ('单小时gmv', '单小时GMV')
_SR_PERSON_GMV = ('单人总gmv', '单人总GMV')
_SR_TIME = ('时间', '时间段', '时段', '直播时段')

def _col_by_alias(headers, aliases):
    '''在表头里按别名找列号（1 基），找不到返回 None。'''

    from link_reader import _norm_header
    norm_aliases = [_norm_header(a) for a in aliases]
    for i, h in enumerate(headers):
        if h is not None:
            nh = _norm_header(str(h))
            if nh in norm_aliases:
                return i + 1

def _parse_time_minutes(text):
    '''把 HH:MM 转成分钟数；跨零点 24:07 / 01:07 这种也能解析。'''

    text = str(text or '').strip()
    if not text:
        return
    m = re.match('^(\\d{1,2}):(\\d{2})$', text)
    if not m:
        return
    h = int(m.group(1))
    mm = int(m.group(2))
    return h * 60 + mm

def _parse_time_range(text):
    '''解析「6:07-7:07」或「24:07-01:07」这种时段，返回 (start_min, end_min)。'''

    text = str(text or '').strip()
    if not text:
        return
    for sep in ('-', '~', '—', '～'):
        if sep in text:
            parts = text.split(sep, 1)
            s = _parse_time_minutes(parts[0])
            e = _parse_time_minutes(parts[1]) if len(parts) > 1 else None
            if s is not None:
                if e is not None:
                    return s, e

def read_anchor_summary(room):
    '''从飞书排班表读当天所有主播的汇总数据。

    返回 {"today_target": float, "today_sales": float, "anchors": [...]}
    anchors 每项包含 name / target / actual / coupon / duration_hours / rate。
    失败返回 {"ok": False, "error": "..."}。
    '''

    from link_reader import (FeishuClient, _resolve_and_sheets, match_sheet)
    name = str(room.get('sheet_account') or room.get('name') or '').strip()
    if not name:
        return {'ok': False, 'error': '这间没配工作表名（sheet_account）'}
    old = _old_config()
    url = str(room.get('sheet_url') or old.get('feishu_url') or '').strip()
    if not url:
        return {'ok': False, 'error': '这间没配飞书表链接'}
    cfg = _old_config()
    app_id = str(cfg.get('feishu_app_id') or '').strip()
    secret = str(cfg.get('feishu_app_secret') or '').strip()
    if not app_id or not secret:
        return {'ok': False, 'error': '还没配飞书 App ID / Secret'}
    client = FeishuClient(app_id, secret)
    try:
        sp, sheets = _resolve_and_sheets(client, client.app_id, url)
    except Exception as e:
        return {'ok': False, 'error': f'解析飞书表失败：{e}'}
    sheet = match_sheet(sheets, name)
    if sheet is None:
        return {'ok': False, 'error': f'飞书表里找不到工作表「{name}」'}
    try:
        rows = client.read_values(sp, sheet['id'], 'A1:AZ100')
    except Exception as e:
        return {'ok': False, 'error': f'读飞书表值失败：{e}'}
    if not rows:
        return {'ok': False, 'error': '工作表是空的'}
    headers = list(rows[0] or [])
    anchor_col = _col_by_alias(headers, _SR_ANCHOR)
    target_col = _col_by_alias(headers, _SR_TARGET)
    total_sales_col = _col_by_alias(headers, _SR_TOTAL_SALES)
    coupon_col = _col_by_alias(headers, _SR_COUPON)
    hour_gmv_col = _col_by_alias(headers, _SR_HOUR_GMV)
    person_gmv_col = _col_by_alias(headers, _SR_PERSON_GMV)
    time_col = _col_by_alias(headers, _SR_TIME)
    missing = []
    if anchor_col is None:
        missing.append('主播列')
    if time_col is None:
        missing.append('时间列')
    if missing:
        return {'ok': False, 'error': '表头缺：' + '、'.join(missing)}
    anchors = []
    cur_anchor = None
    cur_target = None
    cur_hours = 0.0
    cur_person_gmv = None
    cur_total_sales = None
    cur_coupon = None
    today_target = None
    today_sales = None
    for i in range(1, len(rows)):
        row = rows[i]
        if row:
            if all((str(c or '').strip() == '' for c in row)):
                if cur_anchor is not None:
                    anchors.append({'name': cur_anchor, 'target': cur_target or 0, 'actual': cur_person_gmv if cur_person_gmv is not None else 0, 'coupon': cur_coupon if cur_coupon is not None else 0, 'duration_hours': round(cur_hours, 1)})
                    cur_anchor = None
                continue
        a_val = _cell_val(row, anchor_col)
        if a_val is not None and str(a_val).strip():
            if cur_anchor is not None:
                anchors.append({'name': cur_anchor, 'target': cur_target or 0, 'actual': cur_person_gmv if cur_person_gmv is not None else 0, 'coupon': cur_coupon if cur_coupon is not None else 0, 'duration_hours': round(cur_hours, 1)})
            cur_anchor = str(a_val).strip()
            cur_target = _float_val(_cell_val(row, target_col))
            cur_hours = 0.0
            cur_person_gmv = _float_val(_cell_val(row, person_gmv_col))
            cur_total_sales = _float_val(_cell_val(row, total_sales_col))
            cur_coupon = _float_val(_cell_val(row, coupon_col))
        else:
            pg = _float_val(_cell_val(row, person_gmv_col))
            if pg is not None:
                cur_person_gmv = pg
            ts = _float_val(_cell_val(row, total_sales_col))
            if ts is not None:
                cur_total_sales = ts
            cp = _float_val(_cell_val(row, coupon_col))
            if cp is not None:
                cur_coupon = cp
        tr = _parse_time_range(_cell_val(row, time_col) or '')
        if tr is None:
            continue
        s, e = tr
        if e < s:
            e += 1440
        cur_hours += (e - s) / 60.0
        continue
    if cur_anchor is not None:
        anchors.append({'name': cur_anchor, 'target': cur_target or 0, 'actual': cur_person_gmv if cur_person_gmv is not None else 0, 'coupon': cur_coupon if cur_coupon is not None else 0, 'duration_hours': round(cur_hours, 1)})
    today_target = sum((a['target'] for a in anchors if a['target']))
    if today_sales is None:
        today_sales = sum((a['actual'] for a in anchors))
    return {'ok': True, 'today_target': today_target or 0, 'today_sales': today_sales or 0, 'anchors': anchors}

def _cell_val(row, col_1based):
    if col_1based is None or col_1based < 1:
        return
    idx = col_1based - 1
    if idx >= len(row):
        return
    v = row[idx]
    if v is None:
        return
    if isinstance(v, dict):
        return
    return v

def _float_val(v):
    if v is None:
        return
    if isinstance(v, bool):
        return
    if isinstance(v, (int, float)):
        return float(v)
    try:
        s = str(v).strip()
        if not s or s.startswith('#'):
            return
        return float(s.replace(',', ''))
    except ValueError:
        return

def _fmt_money(v):
    '''金额格式化：≥10000 写成 X.X万，否则原样。'''

    if v is None:
        return '0'
    v = float(v)
    if v >= 10000:
        return f'{v / 10000:.1f}万'
    if v == int(v):
        return f'{int(v)}'
    return f'{v:.2f}'

def _fmt_pct(v):
    '''百分比格式化：原始值是小数倍数（1.01 → 101%，2.13 → 213%）。'''

    if v is None:
        return '0%'
    v = float(v)
    return f'{v * 100:.0f}%'

def build_switch_report(room, prev_anchor='', now_dt=None):
    '''生成换播日报文本（给前一个主播）。

    prev_anchor: 前一个主播名字（精确匹配到 anchors 里那一项才写）；
                 空字符串 = 写当天全量。
    '''

    summary = read_anchor_summary(room)
    if not summary.get('ok'):
        return
    now_dt = now_dt or datetime.now()
    sheet = str(room.get('sheet_account') or room.get('name') or '').strip()
    date_str = now_dt.strftime('%m.%d')
    lines = [f'{sheet}销售日报-{date_str}', '']
    lines.append('一.累计数据')
    target = summary['today_target']
    sales = summary['today_sales']
    lines.append(f'1.今日目标：{_fmt_money(target)}')
    lines.append(f'2.累计销售额（含智能优惠券)：{_fmt_money(sales)}')
    if target > 0:
        progress = sales / target
        lines.append(f'进度达成：{_fmt_pct(progress)}')
    lines.append('')
    if prev_anchor:
        names = [str(a.get('name') or '') for a in summary['anchors']]
        last = max((i for i, n in enumerate(names) if n == prev_anchor), default=None)
        if last is None:
            anchors_to_show = summary['anchors']
        else:
            anchors_to_show = summary['anchors'][:last + 1]
    else:
        anchors_to_show = summary['anchors']
    if anchors_to_show:
        lines.append('二.主播数据')
        for idx, a in enumerate(anchors_to_show, 1):
            target_a = a['target']
            actual_a = a['actual']
            coupon_a = a['coupon']
            rate = actual_a / target_a if target_a > 0 else 0
            lines.append(f'{idx}.主播：{a['name']}')
            lines.append(f'直播时长：{a['duration_hours']}H')
            lines.append(f'目标金额:{_fmt_money(target_a)}')
            lines.append(f'实际完成金额：{_fmt_money(actual_a)}')
            lines.append(f'智能优惠券金额：{coupon_a:.2f}')
            lines.append(f'达成率：{_fmt_pct(rate)}')
    return '\n'.join(lines)

def _send_switch_report(room_key, prev_anchor, log=None):
    '''换播时推送前一个主播的日报文本到飞书群。

    内部处理所有异常，失败只写日志不影响主流程。
    '''

    log = log or (lambda *_: None)
    try:
        cfg = ec_config.load()
        room = next((r for r in cfg.get('rooms') or []
             if r.get('key') == room_key), None)
        if room is None:
            log(f'换播日报跳过：配置里没有 {room_key}')
            return False
        text = build_switch_report(room, prev_anchor=prev_anchor)
        if not text:
            log(f'{room.get('name') or room_key}：日报没生成出来')
            return False
        mapping, verdict = resolve_for(room_key)
        if not mapping:
            log(f'{room.get('name') or room_key}：日报没发，未识别到飞书群（{verdict.get('detail', '')}）')
            return False
        chat_id = str(mapping.get('chat_id') or '').strip()
        group = str(mapping.get('group') or '').strip()
        send_text(chat_id, text)
        log(f'{room.get('name') or room_key}：换播日报已发「{group}」（前主播={prev_anchor}）')
        return True
    except Exception as e:
        log(f'{room_key}：换播日报发送失败：{_error_text(e)}')
        return False

def status():
    cfg = load_config()
    conf = ec_config.load() or {}
    group_keys = set()
    for g in conf.get('groups') or []:
        group_keys.update((str(k) for k in g.get('rooms') or []))
    rooms = []
    for room in conf.get('rooms') or []:
        key = room.get('key')
        mapping = (cfg.get('rooms') or {}).get(key) or {}
        if not mapping:
            if not str(room.get('sheet_account') or ''):
                if key not in group_keys:
                    continue
        rooms.append({'key': key, 'name': room.get('name') or '', 'sheet_account': room.get('sheet_account') or '', 'group': mapping.get('group') or '', 'chat_id': mapping.get('chat_id') or '', 'mapped': bool(str(mapping.get('chat_id') or '').strip()), 'source': str(mapping.get('source') or ('manual' if mapping.get('chat_id') else '')), 'in_group': key in group_keys})
        continue
    out = REPORTER.status()
    decisions = out.pop('decisions', {}) or {}
    for row in rooms:
        row['decision'] = decisions.get(row['key']) or {}
    out.update({'watch_running': False, 'feishu_ready': login_ready(), 'text15': bool(cfg.get('text15')), 'hourly': bool(cfg.get('hourly')), 'rooms': rooms})
    return out

