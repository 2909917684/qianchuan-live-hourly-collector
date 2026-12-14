'''单账号跑一轮"老程序 15 分钟采集"：方舟 → 千川大屏 → 取数 → 悬停读流速。

和老程序做的事一样：
  1) 打开直播大屏，读顶部卡片：总消耗 / 智能优惠券 / 平台补贴 / 退货率
  2) 悬停分时图，读提示框：综合成本 / 综合ROI / 时间区间
  3) 小时流速 = 5 分钟消耗 × 12
差别只在"怎么开页面"：老程序靠人手开两个窗口再按坐标点，这里走方舟 SSO。

为什么要先点方舟账户再开大屏：
  直接开 board-next?aavid=xxx 会落到"账户开通/暂无已关联店铺"，
  大屏必须先在方舟点账户拿到 SSO 签名，同一 context 里再开才认。

用法：
  python run_once.py --room-key room_official_sample --headless
  python run_once.py --room-key room_official_sample --headful   # 看现场

输出：
  out/run_<时间>/01_大屏.png        整页截图
  out/run_<时间>/02_悬停.png        悬停后的截图（带提示框）
  out/run_<时间>/result.json        取数结果 + 每步耗时
'''

import argparse
import json
import re
import sys
import time
from datetime import datetime
from io import BytesIO
from pathlib import Path
from urllib.parse import (parse_qsl, urlencode, urlsplit, urlunsplit)
from PIL import Image
ROOT = Path(__file__).resolve().parent
WS = ROOT.parent
sys.path.insert(0, str(WS))
sys.path.insert(0, str(ROOT))
import ec_config
import popup
from browser import close, launch
from switch_test import _find_row, _set_page_size
from ocr_engine import OcrEngine
import auto_points
from tooltip_parse import (parse_tooltip, tip_cell_minute, tip_target_minute, _cell_offset)
FANGZHOU_URL = 'https://agent.oceanengine.com/admin/optimizeModule/dataSummary/bidding/bidding-adv'
DATA_WORDS = ('综合成本', '净成交金额', '账户整体消耗', '整体成交')
OFFLINE_WORDS = ('直播已结束', '暂未开播', '无直播数据', '暂无数据', '直播间不存在')
WALL_WORDS = ('扫码登录', '请重新登录', '登录状态已过期', '账户开通', '暂无已关联店铺')
LABEL_MAP = {'综合成本(元)': 'cost', '综合营销ROI': 'roi', '净成交金额(元)': 'gmv', '整体成交订单数': 'orders', '观看成交转化率': 'cvr', '整体成交订单成本(元)': 'order_cost', '实时在线人数': 'online', '直播间退款率': 'refund_rate', '整体成交智能优惠券金额(元)': 'coupon', '电商平台补贴金额(元)': 'subsidy'}
NUM_RE = re.compile('^[-+]?\\d[\\d,，.]*(?:万|亿)?%?$')

def _clean(text):
    return (text or '').replace('　', ' ').strip()

def _dom_values(body):
    '''从大屏正文里按"标签 -> 紧跟的数字"取值。

    空壳页所有值都是 "-"，这里会返回 {}，正好用来判断"数据没出来"，
    不会再被"页面里有综合成本这四个字"骗过去。
    '''

    lines = [_clean(x) for x in (body or '').splitlines()]
    lines = [x for x in lines if x]
    out = {}
    for i, line in enumerate(lines):
        key = LABEL_MAP.get(line)
        if not key:
            continue
        for j in range(i + 1, min(i + 5, len(lines))):
            cand = lines[j].replace(' ', '')
            if not NUM_RE.match(cand):
                pass
        continue
        k = j + 1
        while k < min(j + 3, len(lines)):
            nxt = lines[k].replace(' ', '')
            if re.match('^[.,]\\d+$', nxt):
                cand += nxt.replace(',', '.')
            elif nxt == '%':
                cand += '%'
            elif nxt in ('万', '亿'):
                cand += nxt
            else:
                break
            k += 1
        if cand.endswith('万') or cand.endswith('亿'):
            mult = 10000.0 if cand.endswith('万') else 100000000.0
            base = cand[:-1].replace(',', '').replace('，', '')
            try:
                out[key] = f'{float(base) * mult:,.2f}'
            except ValueError:
                pass
            continue
        out[key] = cand
        continue
        continue
    return out

def _room_status(body):
    '''页面头部那句"直播中 3小时46分钟" / "已结束19小时59分钟"。'''

    m = re.search('(直播中|已结束)\\s*(\\d+\\s*小时\\s*\\d+\\s*分钟|\\d+\\s*分钟)', body or '')
    if not m:
        return ('', '')
    return m.group(1), m.group(2).replace(' ', '')

def _room_name(body):
    '''正文第一行通常就是直播间名。'''

    for line in (body or '').splitlines():
        line = _clean(line)
        if not line:
            continue
        if '直播间' in line or '直播' in line:
            return line
    return ''

def _wall_hit(page, body, url=''):
    '''登录墙判定：主文档 URL + 主文档/全部 iframe 的 DOM。

    只查主文档会漏掉千川乘方的登录 iframe（21:07 那轮就是：主文档正文
    照常有字，登录页在 iframe 里，于是照旧读数字）。这里统一走
    popup.login_reason：URL 特征（login/passport/sso…）+ 可见密码框 +
    login iframe + 正文强特征词。
    '''

    try:
        reason = popup.login_reason(page)
    except Exception:
        reason = ''
    if reason:
        return reason
    if '/login' in (url or '').lower():
        return '登录墙/账户开通页'
    if 'universal_register' not in (url or '').lower():
        if '暂无已关联' in (body or ''):
            return '千川账户未关联店铺（开户/绑定店铺页）'
    if any((w in (body or '') for w in WALL_WORDS)):
        return '登录墙/账户开通页'
    return ''

def _wait_ready(page, timeout=45):
    '''等大屏数据出来。返回 (状态, 说明, 页面正文)。

    判据是"拿到数字"，不是"页面上有这些字" —— 空壳页同样有标签。
    但登录墙必须更早判定：登录 iframe / 半透明遮罩下，正文里可能仍有
    旧数字，先读就成了"拿到别人的/过期的数"，所以每轮先查登录态。
    '''

    deadline = time.time() + timeout
    last = ''
    while time.time() < deadline:
        try:
            body = page.inner_text('body') or ''
        except Exception:
            body = ''
        try:
            url = page.url or ''
        except Exception:
            url = ''
        last = body
        reason = _wall_hit(page, body, url)
        if reason:
            return 'wall', f'页面异常（{reason}）', body
        values = _dom_values(body)
        if values.get('cost') and values['cost'] not in ('-', '--'):
            return 'ok', f'读到 {len(values)} 个指标', body
        if any((w in body for w in OFFLINE_WORDS)) or '已结束' in body:
            status = _room_status(body)
            if status[0] == '已结束':
                return 'offline', f'直播间{status[0]}{status[1]}', body
        time.sleep(1.0)
    try:
        mask = popup.mask_reason(page)
    except Exception:
        mask = ''
    if mask:
        return 'wall', f'页面被{mask}挡住，{timeout}s 内没读到数，可能是登录态失效/需重新登录', last
    return 'timeout', f'{timeout}s 内没等到数字', last

def _live_room_id(page, body):
    '''当前大屏实际在看哪一间。不带 live_room_id 打开时，靠这个把间号捞出来存档。'''

    m = re.search('live_room_id=(\\d+)', page.url or '')
    if m:
        return m.group(1)
    m = re.search('live_room_id[\\"\'：:\\s=]+(\\d{10,})', body or '')
    if m:
        return m.group(1)
    return ''

def _click_refresh(page):
    '''点大屏上的「刷新数据」。

    不点会怎样：实测 17:36 采集，提示框还停在 17:10~17:14 —— 页面不自己刷新，
    流速就落后十几分钟，按这个算出来的"每小时流速"是错的。
    老程序是点坐标（refresh_points），这里直接按文字找按钮，不依赖坐标。
    '''

    for text in ('刷新数据', '刷新'):
        try:
            loc = page.get_by_text(text, exact=False)
            if loc.count():
                loc.first.click(timeout=3000)
                return text
        except Exception:
            continue
    return ''

def _sheet_roi(room, now):
    '''从飞书表读「单小时Roi / 单人总roi」（老程序那套 I 列算法）。'''

    raw_name = (room.get('sheet_account') or '').strip()
    names = []
    for cand in (room.get('sheet_account'), room.get('name'), room.get('compass_room_name')):
        s = str(cand or '').strip()
        if s and s not in names:
            names.append(s)
    if not names:
        return {}, 'room 里没填 sheet_account，跳过飞书'
    try:
        old_cfg_path = ec_config.PROGRAM_DIR / 'app_data' / 'config.json'
        old = json.loads(old_cfg_path.read_text(encoding='utf-8'))
    except Exception as e:
        return {}, f'老配置读不了：{type(e).__name__}'
    app_id = old.get('feishu_app_id') or ''
    secret = old.get('feishu_app_secret') or ''
    urls = []
    room_url = (room.get('sheet_url') or '').strip()
    if room_url:
        urls.append(room_url)
    key_name = raw_name or names[0]
    for acc in old.get('accounts') or []:
        if acc.get('name') != key_name:
            continue
        acc_url = (acc.get('feishu_url') or '').strip()
        if acc_url and acc_url not in urls:
            urls.append(acc_url)
        break
    old_url = str(old.get('feishu_url') or '').strip()
    if old_url and old_url not in urls:
        urls.append(old_url)
    if not app_id or not secret or not urls:
        return {}, f'缺凭证或表链接（账号 {key_name}）'
    sys.path.insert(0, str(WS))
    try:
        from link_reader import read_report_roi
    except Exception as e:
        return {}, f'飞书读取失败：{type(e).__name__}: {e}'
    err = ''
    for url in urls:
        for cand_name in names:
            try:
                data = read_report_roi(app_id, secret, url, cand_name, now)
            except Exception as e:
                err = f'{type(e).__name__}: {e}'
                continue
            if data:
                return data, '飞书表读取成功'
    if err:
        names_txt = ''
        try:
            from link_reader import FeishuClient
            client = FeishuClient(app_id, secret)
            sp = client.resolve_spreadsheet_token(urls[0])
            names_txt = '、'.join(str(s.get('title')) for s in client.list_sheets(sp))
        except Exception:
            names_txt = '（工作表列表也读不到）'
        return {}, f'飞书读取失败：{err}；工作表：{names_txt}'
    return {}, '飞书表没找到对应时段'

def _report_line(hourly, roi_hour, roi_person):
    '''微信里复制的那串，格式和老程序一致：`10.5K小时1.58单人2.23`。

    三个数分别来自：
      小时    = 提示框 5 分钟消耗 × 12（现在每小时烧多少）
      单小时ROI = 飞书表当前时段的 H 列（没有就用本行 gmv÷消耗现算）
      单人    = 飞书表 I 列「单人总roi」（按主播段合并，段首值算本段）
    ROI 取不到就留空（输出 `427小时单人`），绝不用上一时段或大屏当日
    综合ROI 顶替 —— 那会把没出单的时段伪造成有投产。
    '''

    if not hourly:
        cost_txt = '--'
    elif hourly >= 1000:
        cost_txt = f'{hourly / 1000:.1f}K'
    else:
        cost_txt = f'{hourly:.0f}'
    def roi(v):
        if v in (None, ''):
            return ''
        try:
            num = float(v)
        except (TypeError, ValueError):
            return ''
        text = f'{num:.2f}'.rstrip('0').rstrip('.')
        return text or '0'

    return f'{cost_txt}小时{roi(roi_hour)}单人{roi(roi_person)}'

def _copy(text):
    '''放剪贴板。用 tkinter 而不是第三方库 —— 程序自带 Python 就有。'''

    try:
        import tkinter
        root = tkinter.Tk()
        root.withdraw()
        root.clipboard_clear()
        root.clipboard_append(text)
        root.update()
        root.destroy()
        return True
    except Exception:
        return False

def _tip_ok(tip):
    '''提示框读数是否靠谱。

    为什么要卡：OCR 在错位的像素上会把坐标轴刻度、"283.00" 这种数当成 ROI
    （实测退格重试时读到 综合ROI 283、成本 3.46，明显是别处的数）。
    只卡明显的误读：ROI 允许 0~30（实测低效直播间就是 0.16，
    旧版下限写 0.2 会把真值当误读整条丢弃），成本允许 0~100 万。
    '''

    if not tip:
        return False
    try:
        roi = float(tip.get('roi_5min') or 0)
    except (TypeError, ValueError):
        return False
    if not 0 <= roi <= 30:
        return False
    try:
        cost = float(tip.get('cost_5min') or 0)
    except (TypeError, ValueError):
        cost = 0.0
    if cost < 0 or cost > 1000000:
        return False
    return bool(tip.get('tip_range')) and (cost > 0 or roi > 0)

def _tooltip_text(boxes, cx, cy, rx=520, ry=300):
    '''把鼠标附近那一块 OCR 文字按阅读顺序拼起来 —— 提示框只会出现在光标旁边。'''

    picked = []
    for text, bx, by, left, right in boxes:
        if not abs(bx - cx) <= rx:
            continue
        if abs(by - cy) <= ry:
            picked.append((by, left, text))
    picked.sort()
    return ' '.join((t for _y, _x, t in picked))

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--room-key', default='room_official_sample')
    parser.add_argument('--account', default='fangzhou_1')
    parser.add_argument('--headless', action='store_true', default=True)
    parser.add_argument('--headful', dest='headless', action='store_false')
    parser.add_argument('--wait', type=int, default=45)
    parser.add_argument('--hover-wait', type=float, default=2.0)
    parser.add_argument('--no-room-id', action='store_true', help='打开大屏时不带 live_room_id，让千川自己选当前在播的间')
    parser.add_argument('--board-url', default='', help='直接指定大屏地址（临时核对用，不走配置里的 qianchuan_url）')
    parser.add_argument('--copy', action='store_true', help='把「小时流速/单小时ROI/单人」那串放进剪贴板')
    parser.add_argument('--sheet-account', default='', help='临时指定飞书工作表名（默认用 room.sheet_account）')
    args = parser.parse_args()
    cfg = ec_config.load()
    room = next((r for r in cfg['rooms'] if r['key'] == args.room_key))
    if args.sheet_account:
        room = dict(room, sheet_account=args.sheet_account)
        print(f'[临时] 飞书工作表改用「{args.sheet_account}」')
    acc = ec_config.account(cfg, args.account)
    aavid = room['aavid']
    name = room['name']
    if args.board_url:
        m = re.search('aavid=(\\d+)', args.board_url)
        if m:
            aavid = m.group(1)
    stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    outdir = ec_config.DATA / 'out' / f'run_{stamp}'
    outdir.mkdir(parents=True, exist_ok=True)
    timings = {}
    result = {'time': stamp, 'room': room['key'], 'room_name': name, 'aavid': aavid, 'fangzhou': args.account}
    t0 = time.time()
    pw, ctx = launch(acc['profile'], headless=args.headless)
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    engine = OcrEngine()
    try:
        t = time.time()
        page.goto(FANGZHOU_URL, wait_until='domcontentloaded', timeout=60000)
        _set_page_size(page)
        found_wait = 0
        while not page.locator('tr[data-rowindex]').count():
            time.sleep(1)
            found_wait += 1
        rows = page.locator('tr[data-rowindex]').count()
        timings['方舟列表打开'] = round(time.time() - t, 1)
        if not rows:
            result['error'] = '方舟账户列表没出来（登录态可能失效）'
            close(pw, ctx)
            return _dump(result, timings, outdir)
    finally:
        close(pw, ctx)
    try:
        t = time.time()
        row = _find_row(page, aavid)
        if row is None:
            result['error'] = f'方舟里找不到账户 {aavid}'
            close(pw, ctx)
            return _dump(result, timings, outdir)
    finally:
        close(pw, ctx)
    try:
        row.scroll_into_view_if_needed()
        time.sleep(0.4)
        clicked = False
        try:
            with ctx.expect_page(timeout=25000) as info:
                row.locator('div.sys-text-btn').first.click()
            newpage = info.value
            clicked = True
        except Exception as e:
            result['click_error'] = f'{type(e).__name__}: {e}'
            newpage = None
        timings['点账户->新标签'] = round(time.time() - t, 1)
        if not clicked:
            close(pw, ctx)
            return _dump(result, timings, outdir)
    finally:
        close(pw, ctx)
    try:
        target = newpage
        target.wait_for_load_state('domcontentloaded', timeout=60000)
        time.sleep(2.0)
        sso_url = target.url or ''
        result['sso_url'] = sso_url
        result['sso_aavid_ok'] = aavid in sso_url
        if not result['sso_aavid_ok']:
            result['error'] = 'SSO 落地 URL 里没有这个 aavid（可能被串号）'
            close(pw, ctx)
            return _dump(result, timings, outdir)
    finally:
        close(pw, ctx)
    try:
        t = time.time()
        board_url = args.board_url or room['qianchuan_url']
        if args.no_room_id:
            parts = urlsplit(board_url)
            kept = [(k, v) for k, v in parse_qsl(parts.query)
                 if k not in ('live_room_id', 'anchorId')]
            board_url = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(kept), parts.fragment))
        try:
            target.goto(board_url, wait_until='domcontentloaded', timeout=45000)
        except Exception as e:
            result['goto_note'] = f'{type(e).__name__}，改用 commit 兜底'
            try:
                target.goto(board_url, wait_until='commit', timeout=15000)
            except Exception as e2:
                result['goto_note'] += f' / {type(e2).__name__}'
        state, why, body = _wait_ready(target, args.wait)
        timings['大屏数据就绪'] = round(time.time() - t, 1)
        result.update({'board_url': target.url, 'board_title': target.title(), 'state': state, 'state_why': why, 'room_name': _room_name(body), 'room_status': _room_status(body), 'body_head': body[:1500]})
        raw = target.screenshot()
        png = outdir / '01_大屏.png'
        png.write_bytes(raw)
        img = Image.open(BytesIO(raw)).convert('RGB')
        result['size'] = list(img.size)
        values = _dom_values(body)
        result['values'] = values
        result['live_room_id'] = _live_room_id(target, body)
        boxes = engine.recognize_boxes(img, detail=True)
        result['ocr_text_head'] = ' '.join((t_ for t_, _cx, _cy, _l, _r in boxes))[:600]
        if state != 'ok':
            close(pw, ctx)
            return _dump(result, timings, outdir)
    finally:
        close(pw, ctx)
    try:
        t = time.time()
        btn = _click_refresh(target)
        result['refresh_button'] = btn or '没找到'
        if btn:
            time.sleep(4.0)
            try:
                raw = target.screenshot()
                png.write_bytes(raw)
                img = Image.open(BytesIO(raw)).convert('RGB')
                body = target.inner_text('body') or ''
                values = _dom_values(body)
                result['values'] = values
            except Exception as e:
                result['refresh_note'] = f'{type(e).__name__}'
        cands = auto_points.detect_hover(img, [(t_, cx, cy) for t_, cx, cy, _l, _r in boxes], img.width, img.height)
        result['hover_candidates'] = cands[:6]
        if not cands:
            result['tip_error'] = '没找到分时图悬停点'
            close(pw, ctx)
            return _dump(result, timings, outdir)
    finally:
        close(pw, ctx)
    try:
        cost3 = float(tip3.get('cost_5min') or 0)
    finally:
        try:
            now = datetime.now()
            target_min = tip_target_minute(now)
            tip_tries = []
            weak = None
            for cx, cy in cands[:4]:
                target.mouse.move(cx, cy)
                time.sleep(args.hover_wait)
                raw2 = target.screenshot()
                img2 = Image.open(BytesIO(raw2)).convert('RGB')
                boxes2 = engine.recognize_boxes(img2, detail=True)
                text = _tooltip_text(boxes2, cx, cy)
                tip = parse_tooltip(text)
                cell = tip_cell_minute(tip)
                try:
                    cost_now = float(tip.get('cost_5min') or 0)
                except ValueError:
                    cost_now = 0.0
                tip_tries.append({'at': [cx, cy], 'text': text[:400], 'tip': tip, 'cell': cell, 'cost': cost_now})
                if not _tip_ok(tip):
                    continue
                if cost_now <= 0:
                    weak = weak or {'tip': tip, 'at': [cx, cy], 'text': text, 'raw': raw2, 'cell': cell}
                    continue
                result['tip'] = tip
                result['tip_at'] = [cx, cy]
                result['tip_text'] = text[:600]
                result['cost_source'] = 'direct' if tip.get('has_cost') else 'derived(净成交/ROI)'
                (outdir / '02_悬停.png').write_bytes(raw2)
                if cell is not None:
                    result['tip_cell_offset'] = _cell_offset(cell, target_min)
                result['hourly_flow'] = round(cost_now * 12, 2)
                break
            result['tip_tries'] = tip_tries
            timings['悬停读提示框'] = round(time.time() - t, 1)
            if not result.get('hourly_flow'):
                if weak:
                    px, py = weak['at']
                    retry_log = []
                    for dx in (-30, -60, -90, -120, -160, -200, -240):
                        target.mouse.move(max(5, px + dx), py)
                        time.sleep(args.hover_wait)
                        raw3 = target.screenshot()
                        img3 = Image.open(BytesIO(raw3)).convert('RGB')
                        text3 = _tooltip_text(engine.recognize_boxes(img3, detail=True), max(5, px + dx), py)
                        tip3 = parse_tooltip(text3)
                        retry_log.append({'dx': dx, 'range': tip3.get('tip_range'), 'cost': cost3, 'roi': tip3.get('roi_5min'), 'ok': _tip_ok(tip3)})
                        if _tip_ok(tip3):
                            if cost3 <= 0:
                                continue
                        result['tip'] = tip3
                        result['tip_at'] = [max(5, px + dx), py]
                        result['tip_text'] = text3[:600]
                        result['hourly_flow'] = round(cost3 * 12, 2)
                        result['cost_source'] = 'direct' if tip3.get('has_cost') else 'derived(净成交/ROI)'
                        result['hourly_source'] = f'当前格未回填，退 {-dx}px 读前一格'
                        (outdir / '03_悬停_前格.png').write_bytes(raw3)
                        break
                    result['retry_log'] = retry_log
        except ValueError:
            cost3 = 0.0
        finally:
            close(pw, ctx)
    if 'tip' not in result and weak:
        result['tip'] = weak['tip']
        result['tip_at'] = weak['at']
        result['tip_text'] = weak['text'][:600]
        result['hourly_source'] = '当前格未回填且前格也没数，flow 不可用'
    if 'tip' not in result:
        result['tip_error'] = '四次悬停都没读到提示框'
    else:
        sheet, sheet_note = _sheet_roi(room, datetime.now())
        result['sheet_note'] = sheet_note
        result['sheet_roi'] = sheet
        roi_hour = sheet.get('单小时Roi')
        roi_person = sheet.get('单人总roi')
        result['roi_source'] = '飞书表' if sheet else sheet_note
        result['board_roi_for_ref'] = values.get('roi', '')
        result['report_line'] = _report_line(result.get('hourly_flow'), roi_hour, roi_person)
        result['copied'] = _copy(result['report_line']) if args.copy else False
        result['remembered'] = _remember(cfg, args.room_key, result)
    close(pw, ctx)
    return _dump(result, timings, outdir)

def _remember(cfg, room_key, result):
    '''把这一轮验证过的间号/主播/大屏地址写回配置。

    为什么必须存：live_room_id 每场都不一样，千川又没有"列出当前在播间"的
    接口（today_live/room/get 要 aweme_id，代理商账户查出来是空）。
    存住之后下一轮直接复用；页面显示"已结束"就知道该换间了。
    注意：只写客观事实（间号、主播 ID、实测店铺名），confirmed 不自动改 ——
    店铺归属必须人工确认，不能按名字猜。
    '''

    for item in cfg.get('rooms') or []:
        if item.get('key') != room_key:
            continue
        item['live_room_id'] = result.get('live_room_id') or ''
        item['qianchuan_url'] = result.get('board_url') or item.get('qianchuan_url')
        item['aavid'] = result.get('aavid') or item.get('aavid')
        item['observed_room_name'] = result.get('room_name') or ''
        item['last_ok_at'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        item['last_values'] = result.get('values') or {}
        ec_config.save(cfg)
        return True
    return False

def _dump(result, timings, outdir):
    result['timings'] = timings
    result['total'] = round(sum((v for v in timings.values())), 1)
    path = outdir / 'result.json'
    path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({k: v for k, v in result.items()
         if k not in ('body_head', 'tip_tries')}, ensure_ascii=False, indent=2))
    print(f'\n耗时：{timings} 合计 {result['total']}s')
    print(f'结果：{path}')
    return 0

if __name__ == '__main__':
    sys.exit(main())
