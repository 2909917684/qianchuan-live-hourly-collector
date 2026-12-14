'''千川提示框（5 分钟那一格）的文字解析。

这里只放纯字符串处理，不碰 Qt / 浏览器：网页版采集和无头值守都要用，
放在 ui/main_window.py 里会为了一个正则表达式把整个 PyQt5 拖进 exe。
'''

import re
TIP_TARGET_BACK_MIN = 10
_TIME_RE = re.compile('(\\d{1,2}):(\\d{2})(?::(\\d{2}))?')

def _time_token(hour, minute, second=None):
    '''(时, 分, 秒) → "HH:MM:SS"；越界的时刻返回空串（防止把坐标轴刻度当时间）。'''

    try:
        hh = int(hour)
        mm = int(minute)
        ss = int(second) if second not in (None, '') else 0
    except (TypeError, ValueError):
        return ''
    if 0 <= hh <= 23:
        if 0 <= mm <= 59:
            if 0 <= ss:
                if not ss <= 59:
                    return ''
                    mm
                    return ''
    return f'{hh:02d}:{mm:02d}:{ss:02d}'

def extract_time_range(text):
    '''从 OCR 结果里抠出 "19:25:00 ~ 19:29:59"。抠不到返回空串。

    常见变体都要认：
      · "11/04 19:25:00 ~ 11/04 19:29:59"（两端都带日期）
      · "11/04 19:25:00 ~ 19:29:59"（只有一侧带日期）
      · "19:25:00 ~ 19:29:59"（都不带日期）
      · 被拆成两个节点 / 两行（只要文本里按顺序出现两个时刻）
    所以不套"时刻+分隔符+时刻"，直接取前两个合法时刻。
    '''

    if not text:
        return ''
    times = [_time_token(*m.groups()) for m in _TIME_RE.finditer(str(text))]
    times = [t for t in times if t]
    if len(times) < 2:
        return ''
    return f'{times[0]} ~ {times[1]}'

def _minute_of(hms):
    '''把 "15:20:00" 换算成当天的第几分钟；认不出返回 None。'''

    try:
        h, mi, _s = (int(v) for v in str(hms).split(':'))
    except (TypeError, ValueError):
        return
    if 0 <= h <= 23:
        if 0 <= mi:
            if not mi <= 59:
                return
                h
                return
    return h * 60 + mi

def tip_cell_minute(tip):
    '''提示框钉的是哪一格（当天第几分钟）；区间读不出来返回 None。'''

    rng = str((tip or {}).get('tip_range') or '')
    m = _TIME_RE.search(rng)
    if not m:
        return
    token = _time_token(*m.groups())
    if token:
        return _minute_of(token)

def tip_target_minute(now):
    '''这次采集要求提示框停在哪一格（当天第几分钟）。

    就是"截图时刻往前 10 分钟"那一格：15:30:12 采 → 15:20，
    15:34:50 采 → 还是 15:20（同一格内采集都读这一格）。
    '''

    return ((now.hour * 60 + now.minute) // 5 * 5 - TIP_TARGET_BACK_MIN) % 1440

def _cell_offset(cur, target):
    '''从 cur 这一格挪到 target 那一格要动几格（按最近的方向，可正可负）。'''

    d = (target - cur) % 1440
    if d > 720:
        return d - 1440
    return d

COST_ALIASES = ('5分钟消耗', '5分钟成本', '综合成本', '综合消耗', '消耗')
ROI_ALIASES = ('5分钟ROI', '综合ROI', 'ROI')
GMV_ALIASES = ('净成交金额', '净成交额', '成交金额')
_NUM = '(\\d[\\d.,]*)'
_LABEL_COST = re.compile('综合成本\\s*[（(]?元?[）)]?\\s*[:：]?\\s*' + _NUM)
_LABEL_ROI = re.compile('综合\\s*R\\s*[O0Q]\\s*[I1l]\\s*[:：]?\\s*' + _NUM)
_LABEL_GMV = re.compile('净成交金额\\s*[（(]?元?[）)]?\\s*[:：]?\\s*' + _NUM)
_FILL_RE = re.compile('[\\s\\u00a0:：·•|（）()元]{0,10}')
_VALUE_RE = re.compile('(\\d[\\d.,]*)')

def _alias_re(alias):
    '''标签 → 宽松正则（OCR 会把 ROI 认成 RO1 / R0I，O/0、I/1 都要认）。'''

    out = []
    for ch in str(alias):
        low = ch.lower()
        if low == 'r':
            out.append('[Rr]')
        elif low == 'o':
            out.append('[Oo0Q]')
        elif low == 'i':
            out.append('[Ii1l]')
        elif ch == ' ':
            out.append('\\s*')
        else:
            out.append(re.escape(ch))
    return ''.join(out)

def _parse_num(raw):
    '''把 OCR 读到的数字串转成 float。

    OCR 常把千分位的逗号认成小数点："1,728.05" → "1.728.05"。
    这种不能按第一个点切 —— 那样会读成 1.728，整整少一千倍。
    分隔符出现两次以上时，最后一个才是真正的小数点，
    前面的都当千分位去掉；只有一个逗号（"1,728"）则当千分位去掉。
    '''

    s = str(raw or '').strip().strip('.,')
    seps = [i for i, c in enumerate(s) if c in '.,']
    if len(seps) >= 2:
        cut = seps[-1]
        s = re.sub('[.,]', '', s[:cut]) + '.' + s[cut + 1:]
    elif len(seps) == 1 and s[seps[0]] == ',':
        s = s.replace(',', '')
    try:
        return float(s)
    except ValueError:
        return

def _label_spans(text, aliases):
    '''找出标签在文本里的位置；被更长别名覆盖的短别名只算一次。'''

    spans = []
    for alias in aliases:
        for m in re.finditer(_alias_re(alias), text):
            spans.append((m.start(), m.end(), alias))
    spans.sort(key=(lambda x: (x[0], -(x[1] - x[0]))))
    kept = []
    for start, end, alias in spans:
        if any((a <= start and end <= b for a, b, _ in kept)):
            continue
        kept.append((start, end, alias))
    return kept

def _value_at(text, span, all_spans):
    '''取某个标签后面紧跟的数字；取不到返回 None（绝不当 0）。

    只看到下一个标签为止；标签和数值之间只允许空白/标点（可跨一个换行，
    兼容值被拆到下一行），夹了别的中文词就不认 —— 这样「综合ROI」没有值时
    不会把「综合成本」的数字抢过来。
    '''

    start, end, _alias = span
    nxt = min([a for a, _b, _c in all_spans if a > end] or [len(text)])
    chunk = text[end:nxt]
    fill = _FILL_RE.match(chunk)
    if not fill:
        return
    num = _VALUE_RE.match(chunk, fill.end())
    if not num:
        return
    val = _parse_num(num.group(1))
    if val is None:
        return
    tail = text[end + num.end():end + num.end() + 3]
    if '亿' in tail:
        val *= 100000000.0
        return val
    if '万' in tail:
        val *= 10000.0
    return val

def _first_value(text, spans, all_spans):
    for span in spans:
        val = _value_at(text, span, all_spans)
        if val is None:
            continue
        return val

def parse_tooltip(text):
    '''从提示框的文本里抠出 5 分钟消耗 / 综合ROI / 时间区间。

    千川提示框只显示两三行，标签还会变：有时是「净成交金额(元) + 综合ROI」，
    有时是「综合ROI + 综合成本(元)」，也见过「5分钟消耗 / 5分钟ROI」。
    所以按别名表找，不按第几行找。

    找不到「消耗」时**不再用 净成交金额 ÷ 综合ROI 反推**：分时图当前
    没开「综合成本」时提示框就只有净成交金额 + ROI，反推出来的成本
    既不是页面展示的数，也会让上层误判成"图例已经切到综合成本"而
    不再去切指标（实测 20:45/20:55 两轮就是这么漏掉流速的）。消耗缺失
    一律返回 None，由上层切指标后重读；净成交金额只做 gmv_label 诊断。

    取不到的字段一律返回 None（旧版返回 ""，下游会当 0 用，进而误报
    "消耗为 0 / 还没回填"）。另给 cost_label / roi_label 标记页面上到底有没有
    这个标签，供上层区分"本轮未展示"和"没有这个指标"。
    '''

    out = {'cost_5min': None, 'roi_5min': None, 'tip_range': None, 'has_cost': False, 'cost_label': False, 'roi_label': False, 'gmv_label': False}
    if not text:
        return out
    s = str(text)
    out['tip_range'] = extract_time_range(s) or None
    cost_spans = _label_spans(s, COST_ALIASES)
    roi_spans = _label_spans(s, ROI_ALIASES)
    gmv_spans = _label_spans(s, GMV_ALIASES)
    all_spans = sorted(cost_spans + roi_spans + gmv_spans)
    out['cost_label'] = bool(cost_spans)
    out['roi_label'] = bool(roi_spans)
    out['gmv_label'] = bool(gmv_spans)
    cost = _first_value(s, cost_spans, all_spans)
    roi = _first_value(s, roi_spans, all_spans)
    out['has_cost'] = cost is not None
    if cost is not None:
        out['cost_5min'] = f'{cost:.2f}'
    if roi is not None:
        out['roi_5min'] = f'{roi:.2f}'
    return out

_TIME_PAIR = re.compile('\\d{1,2}:\\d{2}')
_TOOLTIP_WORDS = ('综合成本', '净成交金额', '综合roi')

def _clean(text):
    return re.sub('[ \\u3000（）()：:，,·|]', '', str(text or '')).lower()

def tooltip_bbox(boxes_quad, cx, cy, rx=520, ry=300, pad=14):
    '''算提示框这张卡片的裁切外框，返回 (left, top, right, bottom)。

    boxes_quad 是 ocr_engine.recognize_boxes_quad 的返回值：
    [(text, cx, cy, left, right, top, bottom), ...]。
    读不出来返回 None（调用方就退回整屏图，别裁一张空图）。
    '''

    near = [b for b in boxes_quad
         if abs(b[1] - cx) <= rx
         if abs(b[2] - cy) <= ry]
    if not near:
        return
    header = None
    labels = []
    for box in near:
        text, _bx, _by, _l, _r, _t, _b = box
        if header is None and len(_TIME_PAIR.findall(str(text))) >= 2:
            header = box
        if any((word in _clean(text) for word in _TOOLTIP_WORDS)):
            labels.append(box)
    if header is None and not labels:
        return
    anchors = ([header] if header else []) + labels
    left = min((b[3] for b in anchors))
    right = max((b[4] for b in anchors))
    top = min((b[5] for b in (anchors if header else labels)))
    bottom = max((b[6] for b in labels or anchors))
    if header is None:
        top = min((b[5] for b in labels)) - 46
    bottom += 22
    row_top = header[2] + 10 if header else top
    for text, bx, by, l, r, t, b in near:
        if not row_top <= by <= bottom + 12:
            continue
        if bx < left - 40 or bx > right + 300:
            continue
        if not re.search('\\d', str(text)):
            continue
        if re.match('^\\d{1,2}/\\d{1,2}', str(text)):
            continue
        left = min(left, l)
        right = max(right, r)
        top = min(top, t)
        bottom = max(bottom, b)
    return left - pad, top - pad, right + pad, bottom + pad

