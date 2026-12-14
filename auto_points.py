'''取数点自动识别。

定点的另一条路：拿窗口截图跑一遍 OCR，按页面上的标签（「综合成本（元）」
「整体成交智能优惠券金额（元）」…）在标签正下方找到它那个数值，
把数值的位置当取数点。认不出来就什么都不返回，由界面提示用户手点 ——
绝不猜一个位置写进去。

这里只做纯计算（给一堆文本框 + 图尺寸，返回坐标）：不碰窗口、不碰 OCR 引擎，
方便拿真实截图离线验证。
'''

import re
KEY_LABELS = {'cost': ('A', ('综合成本元', '综合成本')), 'coupon': ('A', ('整体成交智能优惠券金额', '智能优惠券金额', '优惠券金额')), 'subsidy': ('A', ('电商平台补贴金额', '平台补贴金额')), 'refund_rate': ('B', ('退款金额占比',)), 'pay_amount': ('B', ('直播间用户支付金额',))}
SWITCH_TOP_LABELS = {'switch_watch': ('直播间观看人数',), 'switch_expose_pv': ('直播间整体曝光次数', '直播间曝光次数', '曝光次数'), 'switch_expose_person': ('直播间曝光人数',), 'switch_deal': ('成交人数',)}
SWITCH_FUNNEL_LABELS = {'switch_expose_person': ('直播间曝光人数',), 'switch_watch': ('直播间观看人数',), 'switch_item_expose': ('商品曝光人数',), 'switch_item_click': ('商品点击人数',), 'switch_deal': ('成交人数',)}
SWITCH_QC_KPI_LABELS = {'switch_watch': ('直播间整体观看人数',), 'switch_expose_pv': ('直播间整体曝光次数',)}
SWITCH_LP_KPI_LABELS = {'switch_refund_amount': ('退款金额',)}
_UNITS = (('亿', 100000000.0), ('万', 10000.0))
_STRIP = re.compile('[\\s\\u3000\\u00a0（）()【】\\[\\]{}<>《》:：,，.。、·\\-—_/\\\\|\'\\"“”‘’]')
_FIX_CHARS = str.maketrans({'干': '千', '索': '素'})

def _norm(text):
    '''把一段文字收拾成"能拿来比对"的样子。'''

    s = _STRIP.sub('', str(text or ''))
    return s.translate(_FIX_CHARS)

def is_value_text(text, want_percent=False, allow_unit=False):
    '''这框文字像不像"标签下面那个数"。

    数字是必须的；退货率那类要求带 %，其余的要求不带 %。
    剩下还允许的只有数字、千分位、小数点、正负号、货币符、单位「元」，
    以及 OCR 常见的易混字母（O/l/S/B…）—— 再冒出别的字来就说明这是段
    文字（标签、标题），不是数。

    allow_unit：允许末尾挂个「万」或「亿」（漏斗上的大数都这么缩写，
    如「10.79万」）。只有换播那几个键会传 True，别的键照旧不许带单位。
    '''

    s = str(text or '')
    if not re.search('\\d', s):
        return False
    if want_percent:
        return '%' in s
    if '%' in s:
        return False
    if allow_unit:
        s = re.sub('[万亿]$', '', s.strip())
    rest = re.sub('[0-9,.\\s\\u00a0\\u3000+\\-—~￥¥$元]', '', s)
    rest = re.sub('[OoIlS|BsZGQD]', '', rest)
    return rest == ''

def split_number(text):
    '''把页面上读到的一串数收拾成表里那种纯数字，认不出返回 None。

    "10.79万" -> 107900、"1.2亿" -> 120000000、"9,512" -> 9512、
    "53.18%" -> None（百分数不当这种数用，调用方自己判断要不要）。
    单位只认「万/亿」，其余走跟 link_reader._num 同一套口径。
    '''

    s = str(text or '').strip()
    if not s or '%' in s:
        return
    mult = 1.0
    for unit, factor in _UNITS:
        if not s.endswith(unit):
            continue
        mult = factor
        s = s[:-len(unit)].strip()
        break
    s = s.replace(',', '').replace('，', '')
    s = re.sub('[￥¥$\\s\\u00a0\\u3000元]', '', s)
    try:
        f = round(float(s) * mult, 2)
    except ValueError:
        return
    if f == int(f):
        return int(f)
    return f

_NUM_TOKEN_RE = re.compile('[￥¥$]?\\s*\\d[\\d.,]*[\\d万亿%]?')

def split_glued_numbers(text):
    '''把一个 OCR 框里的文字切成一个个数字片段，返回列表。

    OCR 有时会把相邻两张卡的数字**粘成一个文本框**（实测罗盘页新增
    「投放消耗（店铺绑定）」卡后，'￥3,464,829.42' 和 '¥1,503,671.37' 被认成
    一框）。这种框整段拿去洗数会拼出天量垃圾（去除分隔符后各数字片段首尾相接），
    所以上层要先把它们切开、再按标签取属于本格的那一段。

    一个数字都没切出来时原样返回 [text]，让上层照旧判它"不像数"。
    '''

    toks = [m.group(0).strip() for m in _NUM_TOKEN_RE.finditer(str(text or ''))]
    return toks or [str(text or '')]

def _looks_complete_amount(tok):
    '''这段数字切片像不像"一个完整的数"，而不是时间刻度里的 09、30。

    判据：去掉货币符/单位后，数字有 4 位以上，或者带小数点（12.34）。
    「2026-10-20」「17:15:00」这类框里最多只有一段能凑够 4 位，不会被当成粘框。
    '''

    s = re.sub('[￥¥$\\s万亿%]', '', str(tok or ''))
    digits = re.sub('\\D', '', s)
    if len(digits) >= 4:
        return True
    return bool(re.search('\\d+\\.\\d+', s))

def is_glued_numbers(text):
    '''这个框里是不是塞了两个以上的数（OCR 把相邻两张卡的数字粘成一框）。

    不靠"数几个货币符"来判断 —— OCR 常常把 ￥ 认丢，那样就漏判了，于是
    两个数被首尾相接拼成一个更大的假数（这就是"有时候还是会读多"）。
    改成看"有几个像完整数的片段"：≥2 段就算粘框。
    '''

    toks = split_glued_numbers(text)
    if len(toks) < 2:
        return False
    return sum((1 for t in toks if _looks_complete_amount(t))) >= 2

def _group_rows(boxes, tol):
    '''把文本框按 y 聚成一行一行的（tol 是同一行的最大 y 偏差）。'''

    rows = []
    for text, cx, cy in sorted(boxes, key=(lambda b: b[2])):
        for row in rows:
            if not abs(row['cy'] - cy) <= tol:
                continue
            row['items'].append((str(text), cx, cy))
            row['cy'] = sum((i[2] for i in row['items'])) / len(row['items'])
            break
        else:
            rows.append({'cy': cy, 'items': [(str(text), cx, cy)]})
    return rows

def _find_anchor(row_items, pattern, whole=False):
    '''在一行文字里找标签，返回命中的那几个框的中心 (x, y)；没有返回 None。

    按"整行拼起来再找"来做：OCR 有时会把「整体成交智能优惠券金额（元）」
    拆成两三个框，单个框都配不上，拼起来才配得上。命中落在拼串的哪一段，
    就回头取那几个框的中心 —— 这样长标签拆成几段也不影响左右位置。

    whole=True 时要求标签是"整词"：拼串里允许出现这个词，但它**后面不能
    再粘着 占/比/率/元**（罗盘 KPI 同一行有「退款金额占比」，不能把那格
    当成「退款金额」）。一行里两处都有时取整词那处。
    '''

    spans, pos = [], []
    p = 0
    for text, x, y in row_items:
        n = len(_norm(text))
        spans.append((p, p + n, x, y))
        p += n
    joined = ''.join((_norm(t) for t, _x, _y in row_items))
    hits = []
    start = 0
    while True:
        idx = joined.find(pattern, start)
        if idx < 0:
            break
        after = joined[idx + len(pattern):idx + len(pattern) + 1]
        if whole:
            if after and after not in '占比率元' or not after:
                hits.append(idx)
        start = idx + len(pattern)
    if not hits:
        return
    idx = hits[0]
    hit = [(x, y) for a, b, x, y in spans if a < idx + len(pattern) if b > idx]
    if not hit:
        return
    return sum((h[0] for h in hit)) / len(hit), sum((h[1] for h in hit)) / len(hit)

CLICK_LABELS = {'mat_tab': ('素材表现',), 'mat_period': ('整场直播', '数据周期'), 'mat_hour': ('近一小时',)}

def find_text_center(boxes, patterns, tol=14):
    '''在一堆文本框里找 patterns 里第一个能配上的，返回它的中心 (x, y)。

    "配得上"的判据跟取数点一样：把同一行的文字拼起来再找（OCR 常把一个
    控件名拆成两三个框）。返回的是那几个框的中心，也就是鼠标该点的位置。
    '''

    if not boxes:
        return
    rows = _group_rows(boxes, tol)
    for pattern in patterns:
        for row in rows:
            hit = _find_anchor(row['items'], pattern)
            if hit:
                return int(round(hit[0])), int(round(hit[1]))

def detect_clicks(boxes, width, height):
    '''认出「素材表现」那几下点哪儿，返回 {key: (x, y)}。

    这三下点的都是控件上的字（标签、下拉框、菜单项），所以直接取那几个字
    所在框的中心。认不出来的键不出现 —— 采集时还会在当时的截图上再找一遍，
    再找不到就跳过这一屏，绝不瞎点别的控件。
    '''

    if not boxes:
        return {}
    tol = max(10, int(0.012 * height))
    out = {}
    for key, patterns in CLICK_LABELS.items():
        pt = find_text_center(boxes, patterns, tol)
        if pt:
            out[key] = pt
    return out

def glued_token_at(text, left, right, ref_x):
    '''粘连框里挑出属于 ref_x 那一格的那段数，返回 (片段, 估算的中心x)。

    OCR 常把相邻两三张卡的数字塞进**一个很宽的框**（实测罗盘
    '￥3,249.359.32￥1,440,357.381.38万' 一框装了用户支付金额、投放消耗、
    成交人数三格）。框中心离本格标签很远，所以不能按"中心在左就取第一段"来
    判断 —— 那是两段数的老情况。这里按各段字符数把框宽切成几份，估出每段的
    中心，取离标签最近的那段（数字宽度差不多，这个估算够用）。

    只有一段、或没有左右边界、或 ref_x 是 None 时返回 (None, None)，让调用方
    走原来的判断。
    '''

    toks = split_glued_numbers(text)
    if len(toks) < 2 or ref_x is None or right <= left:
        return (None, None)
    total = float(sum((max(1, len(t)) for t in toks)))
    acc = 0.0
    best = (None, None, None)
    for t in toks:
        w = max(1, len(t))
        cx = left + (right - left) * (acc + w / 2.0) / total
        acc += w
        d = abs(cx - ref_x)
        if best[2] is None or d < best[2]:
            best = t, cx, d
    return best[0], best[1]

def detect_points_with_label(boxes, region, width, height, spans=None):
    '''跟 detect_points 一样，但连标签锚点一起返回。

    返回 {"pay_amount": ((数值x, 数值y), (标签x, 标签y)), ...}。数值框被 OCR
    跟隔壁卡的数字粘进同一个框时，上层要拿标签的左右位置判断"这一格该取粘框
    里的哪一段"（见 main_window._nearest_value_text），所以要锚点。

    spans：可选，跟 boxes 一一对应的 (左边界, 右边界)（ocr_engine.
    recognize_boxes(..., detail=True) 的返回值）。OCR 把好几张卡的数字粘成
    一个宽框时，框中心离标签很远、按老规则会被当成"太远"而丢掉，结果退回
    存档坐标就读成了隔壁卡（实测「直播间用户支付金额」读成了「直播间成交
    金额」）。有了左右边界，就能判断"本格的数就在这个框里"并收下它。
    '''

    targets = [(k, pats, k == 'refund_rate', k != 'refund_rate') for k, (r, pats) in KEY_LABELS.items()
         if r == region]
    return _detect_by_labels(boxes, targets, width, height, with_anchor=True, spans=spans)

def detect_points(boxes, region, width, height):
    '''在 OCR 结果里认出该区各个取数点的坐标。

    boxes: [(text, cx, cy), ...]，坐标是这张截图里的像素（ocr_engine.
           recognize_boxes 的返回值）
    region: "A"（千川）或 "B"（罗盘）
    width/height: 截图尺寸。用来把"标签下方多远算合理"按比例算出来 ——
           窗口大小、页面缩放不同，绝对值靠不住。
    返回 {"cost": (x, y), ...}（数值框的中心）。认不出来的键不出现。
    '''

    targets = [(k, pats, k == 'refund_rate', k != 'refund_rate') for k, (r, pats) in KEY_LABELS.items()
         if r == region]
    return _detect_by_labels(boxes, targets, width, height)

def detect_switch_top(boxes, width, height):
    '''认「直播间详情」页「关键指标」那一块（标签在数上面），返回 {"switch_*": (x, y)}。

    跟 detect_points 同一套"标签正下方就是数"的找法，但只认 SWITCH_TOP_LABELS
    这份，且允许数后面挂「万/亿」（如 18.25万）。
    '''

    targets = [(k, pats, False, True) for k, pats in SWITCH_TOP_LABELS.items()]
    return _detect_by_labels(boxes, targets, width, height)

def detect_switch_funnel(boxes, width, height):
    '''认「成交转化漏斗」蓝条上的数（数在标签**上方**），返回 {"switch_*": (x, y)}。

    漏斗每条蓝条里上面是数字、下面是标签，跟关键指标那块正好倒过来，所以用
    "标签正上方最近的数"。左右要卡得紧：蓝条右边那些转化率（88.07% 之类）在
    标签的右上方，不卡紧会被抓进来；上邻那条蓝条的数离得更远，取"最近"的
    自然落在本条上。
    '''

    targets = [(k, pats, False, True) for k, pats in SWITCH_FUNNEL_LABELS.items()]
    return _detect_by_labels(boxes, targets, width, height, direction='above')

def detect_switch_qc_kpi(boxes, width, height):
    '''换播时刻读千川乘方大屏顶部 KPI（标签在上、数在下）：整体观看人数、
    整体曝光次数。调用方只需 OCR 顶部 KPI 横带（右栏核心漏斗在更下面）。'''

    targets = [(k, pats, False, False) for k, pats in SWITCH_QC_KPI_LABELS.items()]
    return _detect_by_labels(boxes, targets, width, height)

def detect_switch_lp_kpi(boxes, width, height):
    '''换播时刻读罗盘大屏顶部 KPI：退款金额（整词匹配，避开退款金额占比）。

    这一格常被别的指标轮换顶替，认不到返回空 dict 是正常的，调用方会用
    支付金额×退款占比补。
    '''

    targets = [(k, pats, False, False) for k, pats in SWITCH_LP_KPI_LABELS.items()]
    return _detect_by_labels(boxes, targets, width, height, exact=set(SWITCH_LP_KPI_LABELS))

def _detect_by_labels(boxes, targets, width, height, direction='below', exact=(), with_anchor=False, spans=None):
    '''targets: [(键, 标签候选, 要不要带 %, 允不允许挂「万/亿」), ...]。

    对每个键：先在 OCR 的每一行里找标签，找到就在它正下方（below）或正上方
    （above，漏斗用）那个像数的框。exact 里的键要求标签"整词"匹配（标签后
    不能再粘着 占/比/率/元），给罗盘「退款金额」避开同一行的「退款金额占比」。

    with_anchor=True 时每个键返回 ((数值x, 数值y), (标签x, 标签y))，好让上层
    在"数值框粘了两个数"时按标签的左右位置挑属于本格的那一段。

    spans：可选，跟 boxes 一一对应的 (左, 右) 边界。粘框的横向范围盖住标签
    x 时，即便框中心离标签超过 max_dx 也收下 —— 摩框把好几格数字并成一框时
    中心会偏得很远（实测偏 169px，容差只有 142px），按老规则整个键就丢了，
    上层退回存档坐标反而读成隔壁卡。
    '''

    out = {}
    if not boxes or not targets:
        return out
    if direction == 'above':
        min_dy = max(4, int(0.006 * height))
        max_dy = max(16, int(0.08 * height))
        max_dx = max(40, int(0.05 * width))
    else:
        min_dy = max(6, int(0.008 * height))
        max_dy = max(24, int(0.06 * height))
        max_dx = max(60, int(0.06 * width))
    row_tol = max(10, int(0.012 * height))
    rows = _group_rows(boxes, row_tol)
    rows.sort(key=(lambda r: r['cy']))
    for key, patterns, want_percent, allow_unit in targets:
        for pattern in patterns:
            anchors = []
            for row in rows:
                a = _find_anchor(row['items'], pattern, whole=key in exact)
                if a:
                    anchors.append(a)
            best, best_score, best_anchor = None, None, None
            for ax, ay in anchors:
                for i, (text, cx, cy) in enumerate(boxes):
                    if not is_value_text(text, want_percent, allow_unit):
                        continue
                    if direction == 'above':
                        dy = ay - cy
                    else:
                        dy = cy - ay
                    dx = cx - ax
                    if dy < min_dy or dy > max_dy:
                        continue
                    if abs(dx) > max_dx:
                        span = spans[i] if spans and i < len(spans) else None
                        if span and is_glued_numbers(text):
                            if not span[0] <= ax <= span[1]:
                                continue
                        dx = 0.0
                    score = abs(dx) / max_dx + dy / max_dy
                    if best_score is None or score < best_score:
                        best_score = score
                        best = int(round(cx)), int(round(cy))
                        best_anchor = int(round(ax)), int(round(ay))
                if not best:
                    pass
            continue
            if not best:
                continue
            out[key] = (best, best_anchor) if with_anchor else best
            break
        continue
    return out

_TICK_RE = re.compile('\\d{1,2}\\s*[:：]\\s*\\d{2}')

def _hover_axis(boxes, width, height):
    '''从 x 轴刻度算出（最新柱子的 x，轴基准线的 y）。算不出来返回 None。

    千川图表的 x 轴是按时间滚动的：最新的一段 5 分钟贴着轴的右端，
    具体像素位置随页面宽度、缩放、时间一起变，所以不能写死一个坐标。
    好在轴上有 10 分钟一个的时间刻度，最新那段 5 分钟就落在
    "最后一个刻度再往左半个刻度"的位置 —— 实测 4 张不同日期/时刻的截图
    全都吻合（刻度间距 135~136px，最后一个刻度都在 x≈2113，
    最近一段 17:10~17:14:59 正好在 17:05 和 17:15 两个刻度的中点 2045）。
    '''

    if not boxes:
        return
    ticks = []
    for text, cx, cy in boxes:
        s = str(text)
        if '~' in s or len(s) > 16:
            continue
        if not _TICK_RE.search(s) or cy < 0.55 * height:
            continue
        ticks.append((s, cx, cy))
    if len(ticks) < 3:
        return
    rows = sorted(_group_rows(ticks, max(6, int(0.01 * height))), key=(lambda r: -len(r['items'])))
    row = rows[0]
    if len(row['items']) < 3:
        return
    xs = sorted((item[1] for item in row['items']))
    diffs = sorted((xs[i + 1] - xs[i] for i in range(len(xs) - 1)))
    spacing = diffs[len(diffs) // 2]
    if spacing < 0.02 * width or spacing > 0.15 * width:
        return
    axis_y = sum((item[2] for item in row['items'])) / len(row['items'])
    hover_x = xs[-1] - spacing / 2.0
    if hover_x <= 0:
        return
    return int(round(hover_x)), int(round(axis_y))

def _curve_ys(img, x, top, bottom, min_sat=50):
    '''在 x 这一列里找曲线上那些彩色像素，返回几段彩色的中心 y（从下往上）。

    图表区里白底、灰网格线的饱和度都很低，只有曲线/柱子是明显带色的，
    所以按"饱和度够高"把曲线从背景里挑出来。同一段连续的彩色像素算一处，
    取它的中心当悬停点 —— 线图上这就是那根线本身，柱状图上也在柱子里面，
    鼠标落上去提示框就会弹出来。
    '''

    if img is None or x <= 0 or x >= img.width:
        return []
    groups = []
    cur = []
    for y in range(bottom, top - 1, -1):
        try:
            r, g, b = img.getpixel((x, y))[:3]
        except Exception:
            break
        if max(r, g, b) - min(r, g, b) >= min_sat:
            cur.append(y)
        else:
            if not cur:
                continue
            groups.append(cur)
            cur = []
    if cur:
        groups.append(cur)
    out = []
    for g in groups:
        if len(g) < 2:
            continue
        out.append((g[0] + g[-1]) // 2)
    return out

def detect_hover(img, boxes, width, height):
    '''算"最新那一根柱子"在哪儿，返回几个待验证的悬停点（越可信越靠前）。

    x 由轴刻度推出来（见 _hover_axis）；y 就不猜了 —— 直接在那张截图的
    这一列上，把曲线/柱子那些彩色像素找出来（见 _curve_ys），它们的高度
    就是鼠标该落的位置。这样跟"在曲线上上下浮动"是一回事，只是不用真瞎晃。

    调用方还得真悬停、真把提示框读出来才算数：图表的数会变，页面也可能
    还没画完，猜出来的位置必须验一下。停错柱子会把别的时间段的数悄悄记进
    表里，所以这一步不能省。
    '''

    ax = _hover_axis(boxes, width, height)
    if ax is None:
        return []
    hover_x, axis_y = ax
    top = int(axis_y - 0.42 * height)
    bottom = int(axis_y - 0.02 * height)
    if top < 0 or bottom <= top:
        return []
    cands = []
    for y in _curve_ys(img, hover_x, top, bottom):
        if all((abs(y - oy) > 12 for _ox, oy in cands)):
            cands.append((hover_x, y))
    for ratio in (0.05, 0.1, 0.15, 0.2, 0.28, 0.36):
        y = int(axis_y - ratio * height)
        if top <= y <= bottom:
            if not all((abs(y - oy) > 12 for _ox, oy in cands)):
                continue
        cands.append((hover_x, y))
    return cands[:8]

LIVE_NAME_BAND = (0.4, 0.05, 1.0, 0.2)
_NAME_SKIP = ('开播时间', '已开播', '更多操作', '网络正常', '刷新数据', '数据口径', '全屏', '直播中', '小时', '分钟', '更多', '设置', '搜索', '消息', '管理', '统计', '说明', '返回', '下载', '导出')
_CJK_RE = re.compile('[\\u4e00-\\u9fff]')

def _looks_like_live_name(s):
    '''这一段文字像不像"直播间名"。

    名字是纯中文的一小段（实测 4~14 个字），所以：太短的不是、带数字的
    不是（那是「开播时间 2026/10/18 06:07」这类）、含 URL 符号的不是
    （地址栏那截）、命中 _NAME_SKIP 的页面上别的控件也不是。
    汉字得占一半以上 —— 免得把 "80%"、"@…" 这种混进来。
    '''

    if len(s) < 4 or re.search('\\d', s):
        return False
    for w in _NAME_SKIP:
        if w in s:
            return False
    if any((c in s for c in '=/%&|<>[]{}@#*\\')):
        return False
    cjk = len(_CJK_RE.findall(s))
    return cjk >= 4 and cjk * 2 >= len(s)

def live_name(boxes, width, height):
    '''从整窗 OCR 结果里读出页面右上角那个「直播间名」，认不出返回 ""。

    boxes 是 ocr_engine.recognize_boxes 的返回值，整窗坐标。认不出来就照实
    返回空 —— 这个名字是拿来让人核对"窗口选对了没"的，报一个错名字比报不出
    更糟（用户会以为选错了窗口）。名字取最长的那一段：同一带上页面上别的字
    都比它短（"更多操作" 4 个字、"数据口径说明" 6 个字）。
    '''

    if not boxes:
        return ''
    x0 = LIVE_NAME_BAND[0] * width
    y0 = LIVE_NAME_BAND[1] * height
    x1 = LIVE_NAME_BAND[2] * width
    y1 = LIVE_NAME_BAND[3] * height
    best, best_n = '', 0
    for text, cx, cy in boxes:
        s = str(text or '').strip()
        if x0 <= cx <= x1:
            if not y0 <= cy <= y1:
                continue
        if _looks_like_live_name(s):
            n = len(_CJK_RE.findall(s))
            if n > best_n:
                best, best_n = s, n
    return best

_ICON_ANGLES = ((1.0, 0.0), (0.7071, 0.7071), (0.0, 1.0), (-0.7071, 0.7071), (-1.0, 0.0), (-0.7071, -0.7071), (0.0, -1.0), (0.7071, -0.7071))
_ICON_RADII = (17, 19, 21, 23, 25, 27, 29)
_ICON_INNER_LO, _ICON_INNER_HI = 40.0, 105.0
_ICON_OUTER_MAX = 48.0
_ICON_MIN_SCORE = 20.0

def _icon_sat(gray):
    '''积分图，让任意小方块的均值都能 O(1) 取到。'''

    import numpy as np
    return np.pad(gray, ((1, 0), (1, 0))).cumsum(0).cumsum(1)

def _icon_box(sat, cx, cy, r):
    '''积分图上以 (cx,cy) 为中心、半径 r 的小方块均值（cx/cy 可以是数组）。'''

    import numpy as np
    cx = np.rint(cx).astype(np.int64)
    cy = np.rint(cy).astype(np.int64)
    x0 = np.clip(cx - r, 0, None)
    x1 = np.clip(cx + r + 1, None, sat.shape[1] - 1)
    y0 = np.clip(cy - r, 0, None)
    y1 = np.clip(cy + r + 1, None, sat.shape[0] - 1)
    total = sat[y1, x1] - sat[y0, x1] - sat[y1, x0] + sat[y0, x0]
    return total / np.maximum((x1 - x0) * (y1 - y0), 1)

def _icon_score_at(sat, px, py, radii, min_score):
    '''给一批候选中心点打分，返回分最高的那个 (x, y, 分)；都不够分返回 None。

    px/py 是同一长度的数组（候选点在带子里的坐标）。判据：内圈 8 个点都落在
    同一个中灰区间、外圈 8 个点都是深底（见上面那段说明）。
    '''

    import numpy as np
    best = None
    for r in radii:
        inner = [_icon_box(sat, px + ax * r * 0.85, py + ay * r * 0.85, r // 10) for ax, ay in _ICON_ANGLES]
        outer = [_icon_box(sat, px + ax * r * 1.45, py + ay * r * 1.45, r // 8) for ax, ay in _ICON_ANGLES]
        inner = np.stack(inner)
        outer = np.stack(outer)
        i_mean, o_mean = inner.mean(0), outer.mean(0)
        ok = (inner.min(0) >= _ICON_INNER_LO) & (inner.max(0) <= _ICON_INNER_HI) & (outer.max(0) <= _ICON_OUTER_MAX)
        score = np.where(ok, i_mean - o_mean, -9999.0)
        i = int(np.argmax(score))
        if score[i] < min_score:
            continue
        if best is not None and not score[i] > best[2]:
            continue
        best = int(px[i]), int(py[i]), float(score[i])
        continue
    return best

def find_fullscreen_icon(img, band, radii=_ICON_RADII, min_score=_ICON_MIN_SCORE, stride=4):
    '''在整窗截图 band=(上,下,左,右)（都是比例）里找「全屏」圆盘按钮的中心。

    找到返回 (x, y)（整窗里的绝对像素），找不到返回 None —— 找不到就由调用方
    退回按比例取，绝不瞎点别的地方。

    两遍扫：先每隔 `stride` 个像素粗扫一遍定个大概，再在它四周逐像素细扫一遍。
    逐像素全带扫一遍太贵（实测 0.6M 像素的带子要 5.7 秒），粗扫把候选点砍掉
    十几倍，两遍加起来零点几秒 —— 这样带子就能给得宽一些（罩得住换浏览器
    整页上下平移），不用为了速度把带子卡得那么死。

    numpy 是 OCR 引擎带来的，正常情况下一定有；万一没有就返回 None 退比例。
    '''

    if img is None:
        return
    try:
        import numpy as np
    except Exception:
        return
    width, height = img.size
    top, bottom, left, right = band
    x0, y0 = int(left * width), int(top * height)
    crop = img.crop((x0, y0, int(right * width), int(bottom * height)))
    try:
        gray = np.asarray(crop.convert('L'), dtype=np.float64)
    except Exception:
        return
    if gray.size == 0:
        return
    sat = _icon_sat(gray)
    h, w = gray.shape
    pad = int(max(radii) * 1.7) + 24
    if w <= 2 * pad or h <= 2 * pad:
        return
    step = max(1, int(stride))
    gy, gx = np.mgrid[pad:h - pad:step, pad:w - pad:step]
    coarse = _icon_score_at(sat, gx.ravel(), gy.ravel(), radii, min_score * 0.5)
    if coarse is None:
        return
    cx, cy = coarse[0], coarse[1]
    fy, fx = np.mgrid[max(pad, cy - step):min(h - pad, cy + step + 1), max(pad, cx - step):min(w - pad, cx + step + 1)]
    fine = None
    if fx.size:
        fine = _icon_score_at(sat, fx.ravel(), fy.ravel(), radii, min_score)
    if fine is not None:
        best = fine
    elif coarse[2] >= min_score:
        best = coarse
    else:
        return
    return int(x0 + best[0]), int(y0 + best[1])

