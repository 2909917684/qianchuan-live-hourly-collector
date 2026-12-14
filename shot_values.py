'''整点轮按截图取数：千川大屏 + 罗盘大屏。

口径（用户定的）：
  · 整点轮（每间每小时第一轮）数值以截图 OCR 为准，API 只用于对账；
  · 非整点轮继续读页面/接口，不跑 OCR，省时间。

金额单位：千川消耗高的时候会显示成「144.00万」/「1.44亿」，
OCR 只抠数字会把百万读成一百四，所以数字、单位和相邻的「万/亿」都要认。
'''

import re
_NOISE = ' 　（）()：:，,·|￥¥%'
_NUM_RE = re.compile('[-+]?\\d[\\d.,]*\\s*(?:%|亿|万)?')

def _norm(text):
    s = str(text or '')
    for ch in _NOISE:
        s = s.replace(ch, '')
    return s.lower()

def _unit_of(text):
    '''这段文字里带的金额单位倍数（没写单位就是 1）。'''

    s = str(text or '')
    if '亿' in s:
        return 100000000.0
    if '万' in s:
        return 10000.0
    return 1.0

def _to_float(raw):
    '''OCR 数字串转 float：千分位、欧式小数点、没有小数的大额都认。

    大屏上消耗高的时候金额会超过百万，而且**不一定带小数**：
    「￥4,078,725」「￥1,440,357」这种 7 位数只有千分位、没有小数点。
    之前把所有多分隔符都按「最后一个是小数点」处理，4,078,725 会被读成
    4078.725（少 1000 倍）。现在按「最后一个分隔符后面是不是正好 3 位」
    判断它到底是千分位还是小数点：

      4,078,725       → 4078725      （每段都是 3 位，全是千分位）
      3,249,359.32    → 3249359.32   （最后一段 2 位，是小数点）
      1.440.357,38    → 1440357.38   （欧式写法 / OCR 把逗号认成点）
      1,234           → 1234         （单分隔符 + 3 位 → 千分位）
      1,234.5         → 1234.5
      0.001           → 0.001        （整数部分是 0 时不猜千分位）
    '''

    s = str(raw or '').strip().strip('.,').replace('，', ',')
    seps = [i for i, c in enumerate(s) if c in '.,']
    if len(seps) >= 2:
        cut = seps[-1]
        tail = s[cut + 1:]
        groups = re.split('[.,]', s)
        if len(tail) == 3 and tail.isdigit():
            if all((len(g) == 3 for g in groups[1:])):
                s = re.sub('[.,]', '', s)
            else:
                s = re.sub('[.,]', '', s[:cut]) + '.' + tail
    elif len(seps) == 1:
        cut = seps[0]
        tail = s[cut + 1:]
        head = s[:cut]
        if len(tail) == 3 and tail.isdigit():
            if 1 <= len(head) <= 3 and head != '0':
                s = re.sub('[.,]', '', s)
            elif s[cut] == ',':
                s = s.replace(',', '.')
    try:
        return float(s)
    except ValueError:
        return

def _num_tokens(text, want_percent=False):
    '''OCR 框里符合要求的数字串（只要金额、或只要百分数）。'''

    raw = str(text or '').replace('￥', '').replace('¥', '')
    out = []
    for tok in _NUM_RE.findall(raw):
        tok = tok.replace(' ', '')
        if tok.endswith('%') != bool(want_percent):
            continue
        out.append(tok)
    return out

def _extract_number(text, want_percent=False):
    '''从一个 OCR 框里取数，带单位换算；取不到返回 None。'''

    for tok in _num_tokens(text, want_percent):
        mult = 1.0
        if tok.endswith('亿'):
            mult, tok = 100000000.0, tok[:-1]
        elif tok.endswith('万'):
            mult, tok = 10000.0, tok[:-1]
        value = _to_float(tok.rstrip('%'))
        if value is not None:
            return value * mult

def _find_label(boxes, keywords, exclude=(), max_cy=None):
    '''按标签文字找 KPI 卡；keywords 需全部命中，exclude 命中一个就跳过。'''

    for text, cx, cy, left, right in boxes:
        name = _norm(text)
        if max_cy is not None:
            if cy > max_cy:
                continue
        if any((_norm(x) in name for x in exclude)):
            continue
        if all((_norm(k) in name for k in keywords)):
            return text, cx, cy, left, right

def _value_below(boxes, label, want_percent=False, dy=(12, 70), dx=260):
    '''标签正下方那个数：纵向差 12~70px，横向以标签那一列为准。

    高分辨率截图上 OCR 会把相邻几张卡的数字粘成一个宽框
    （「￥3,249,359.32 ￥1,440,357.38 1.38万」），所以规则是：
    数值框要从标签左边界之后开始（排除左边上一列的数），
    且中心离标签中心不超过 dx。

    但宽框也可能伸到上一列去（罗盘第二行「￥1,082,592.95 31.49%」
    就是这样，31.49% 才是本列的数）。这种框虽然左边界越界，
    右边界却压着本列标签 —— 只要框和标签这一列有重叠就还认它。
    '''

    _t, lx, ly, lleft, lright = label
    label_w = max(1.0, lright - lleft)
    left_min = lleft - 0.6 * label_w
    best = None
    for text, cx, cy, left, right in boxes:
        d = cy - ly
        if not dy[0] <= d <= dy[1]:
            continue
        covers = left <= lright and right >= lleft + 0.5 * label_w
        stretched = left < left_min
        if stretched:
            if not covers:
                continue
        if stretched and len(_num_tokens(text, want_percent)) != 1:
            continue
        if abs(cx - lx) > dx:
            if lleft <= cx:
                if not cx <= lright:
                    d
                    if not covers:
                        continue
        num = _extract_number(text, want_percent)
        if num is None:
            continue
        if _unit_of(text) == 1.0:
            for t2, cx2, cy2, _l2, _r2 in boxes:
                unit = _unit_of(t2)
                if not unit > 1.0:
                    continue
                if not abs(cy2 - cy) <= 20:
                    continue
                if 0 < cx2 - cx <= 110:
                    num *= unit
                    cx2 - cx
                    break
        score = abs(cx - lx) + abs(d - 35)
        if best is not None and not score < best[0]:
            continue
        best = score, num
        continue
    if best:
        return best[1]

def _money(value):
    try:
        return f'{float(value):,.2f}'
    except (TypeError, ValueError):
        return ''

def read_qianchuan(img, engine, max_cy=None):
    '''千川大屏 KPI：综合成本 / 整体成交智能优惠券金额 / 电商平台补贴金额。'''

    if max_cy is None:
        max_cy = int(img.height * 0.26)
    boxes = engine.recognize_boxes(img, detail=True)
    out, missing = {}, []
    rules = (('cost', (('综合成本',), ('综合营销成本',))), ('coupon', (('整体成交智能优惠券金额',), ('智能优惠券金额',), ('优惠券金额',), ('优惠券',))), ('subsidy', (('电商平台补贴金额',), ('平台补贴金额',), ('补贴金额',), ('补贴',))))
    for key, candidates in rules:
        label = None
        for words in candidates:
            label = _find_label(boxes, words, max_cy=max_cy)
            if label is not None:
                break
        if label is None:
            missing.append(key)
            continue
        raw = _value_below(boxes, label)
        if raw is None:
            missing.append(key)
            continue
        out[key] = _money(raw)
    return out, missing

def read_compass(img, engine, max_cy=None):
    '''罗盘大屏：直播间用户支付金额 / 退款金额 / 退款金额占比。'''

    if max_cy is None:
        max_cy = int(img.height * 0.26)
    boxes = engine.recognize_boxes(img, detail=True)
    out, missing = {}, []
    gmv_label = _find_label(boxes, ('用户支付金额',), max_cy=max_cy, exclude=('千次', '累计', '近5分钟', '成交金额'))
    if gmv_label is None:
        missing.append('pay_amount')
    else:
        raw = _value_below(boxes, gmv_label)
        out['pay_amount'] = _money(raw) if raw is not None else ''
        if not out['pay_amount']:
            missing.append('pay_amount')
    refund_label = _find_label(boxes, ('退款金额',), max_cy=max_cy, exclude=('占比',))
    if refund_label is None:
        missing.append('refund_amount')
    else:
        raw = _value_below(boxes, refund_label)
        out['refund_amount'] = _money(raw) if raw is not None else ''
        if not out['refund_amount']:
            missing.append('refund_amount')
    rate_label = _find_label(boxes, ('退款金额', '占比'), max_cy=max_cy)
    if rate_label is None:
        missing.append('refund_rate')
        return out, missing
    raw = _value_below(boxes, rate_label, want_percent=True)
    out['refund_rate'] = f'{raw:.2f}' if raw is not None else ''
    if not out['refund_rate']:
        missing.append('refund_rate')
    return out, missing

def as_float(text):
    try:
        return float(str(text or '').replace(',', '').replace('%', ''))
    except (TypeError, ValueError):
        return

