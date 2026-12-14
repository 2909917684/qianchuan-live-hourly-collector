'''从飞书电子表格里读排班（走飞书开放平台官方接口，不抓网页）。

为什么不用抓网页：带密码的分享链接，正文是飞书前端跑起来之后从它自己的
私有接口异步取的，程序模拟不了（实测 urllib 只拿到 36KB 空壳页，里面连
密码输入框和正文都没有），而且飞书一改版就断。官方接口是公开契约，稳。

需要准备（一次性，见使用说明书「接飞书排班」那节）：
  1. 飞书开放平台建一个「企业自建应用」，拿到 App ID / App Secret
  2. 「权限管理」里开通云文档 / 电子表格的只读权限，再「创建版本并发布」
     （不发布，权限不生效）
  3. 把本应用加进排班表：打开表格 → 右上角「...」→「...更多」→「添加应用」
     —— 这步最容易漏，漏了会报 1310213 没权限。另外应用必须先有云文档类
     权限，才能在「添加应用」的搜索框里搜到它

之后程序只要 App ID / App Secret + 表格链接就能读了。
'''

import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import (date, datetime, timedelta)
from pathlib import Path
BASE = 'https://open.feishu.cn/open-apis'
TIMEOUT = 20
_URL_KINDS = ('sheets', 'wiki', 'docx', 'docs', 'base')
_TOKEN_RE = re.compile('/(%s)/([A-Za-z0-9]+)' % '|'.join(_URL_KINDS))
_CODE_HINTS = {99991663: '应用凭证不对（App ID 或 App Secret 填错了）', 99991661: '应用凭证过期了，重开一次程序会自己换新的', 99991664: '这个应用没有开通表格相关权限，去飞书后台给应用加权限', 99991672: '应用没开通权限，或者表格没授权给这个应用', 1254000: '表格 token 不对（链接里的那串字符拷全了吗）', 1254005: '飞书说找不到这个表格，检查链接是不是贴错了', 1254006: '没有权限读这个表格，八成是没把它授权给应用', 1254302: '工作表名字对不上，检查账号名和表格里的工作表名', 1310213: '没有权限读这个表格。打开表格 → 右上角「...」→「...更多」→「添加应用」，把本应用加进去（可阅读）', 1310214: '飞书说找不到这个表格，检查链接是不是贴错了', 1310249: '这个表格被删掉了（飞书提示 Spreadsheet Deleted）', 91403: '这个应用只有读取权限，不能往表里写。去飞书开放平台给应用加上「查看、编辑和管理电子表格」权限，再点「创建版本并发布」（不发版权限不生效），回来重开一次程序就行', 1310251: '请求参数不对，把链接原样贴进来再看看', 131006: '飞书拒绝访问这个知识库节点。最常见的原因是：这张表属于别的企业（你看得到，是因为对方把你加成了外部协作者），而飞书规定自建应用只能读同企业的文档，跨企业无论怎么授权都读不了。\n想自动读的话，得把这张表放到你们自己企业的飞书里（或让对方企业单独建一个应用）。'}

class FeishuError(Exception):
    '''读飞书失败。message 是给用户看的白话，不是原始报错。'''

    def __init__(self, message, code=None):
        super().__init__(message)
        self.message = message
        self.code = code


def extract_token(url):
    '''从飞书链接里抠出 token，返回 (类型, token)。

    https://xx.feishu.cn/sheets/SHTabc123?sheet=xyz -> ("sheets", "SHTabc123")
    https://xx.feishu.cn/wiki/WIKabc123             -> ("wiki",   "WIKabc123")
    '''

    if not url or not str(url).strip():
        raise FeishuError('还没填飞书表格链接')
    m = _TOKEN_RE.search(str(url))
    if not m:
        raise FeishuError('这个链接看不懂，应该长这样：https://xxx.feishu.cn/sheets/xxxxxx')
    return m.group(1), m.group(2)

class FeishuClient:
    '''飞书开放平台的薄封装。

    读（排班、汇报用的 ROI）用得最多；写只有一处：把采集到的数回填进飞书表。
    写入要应用有「编辑」权限，只有只读权限时飞书会拒。
    '''

    def __init__(self, app_id, app_secret):
        self.app_id = (app_id or '').strip()
        self.app_secret = (app_secret or '').strip()
        self._token = ''
        self._token_deadline = 0.0

    def _request(self, method, path, payload=None, params=None):
        if not self.app_id or not self.app_secret:
            raise FeishuError('还没填飞书的 App ID / App Secret')
        url = BASE + path
        if params:
            url += '?' + urllib.parse.urlencode(params)
        data = None
        if payload is not None:
            data = json.dumps(payload).encode('utf-8')
        body = None
        last = None
        for attempt in range(3):
            req = urllib.request.Request(url, data=data, method=method)
            req.add_header('Content-Type', 'application/json; charset=utf-8')
            if self._token:
                req.add_header('Authorization', 'Bearer ' + self._token)
            try:
                with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                    body = r.read().decode('utf-8', 'replace')
            except urllib.error.HTTPError as e:
                body = e.read().decode('utf-8', 'replace')
                break
            except Exception as e:
                last = e
                if attempt < 2:
                    time.sleep(0.6 * (attempt + 1))
                continue
            break
        if body is None:
            if isinstance(last, urllib.error.URLError):
                raise FeishuError(f'连不上飞书（检查这台电脑的网络）：{last.reason}')
            raise FeishuError(f'请求飞书出错：{last}')
        try:
            obj = json.loads(body)
        except Exception:
            raise FeishuError('飞书返回的不是正常数据，可能被网络代理拦了')
        code = obj.get('code', 0)
        if code not in (0, None):
            hint = _CODE_HINTS.get(code)
            msg = obj.get('msg') or obj.get('message') or ''
            if not hint:
                hint = f'飞书说：{msg}' if msg else '飞书返回了未知错误'
            raise FeishuError(hint, code)
        return obj

    def tenant_token(self):
        '''拿应用身份令牌（tenant_access_token），缓存到快过期。

        官方给 2 小时，这里提前 5 分钟换新的，免得刚好卡在过期那一刻。
        '''

        if self._token and time.time() < self._token_deadline:
            return self._token
        self._token = ''
        obj = self._request('POST', '/auth/v3/tenant_access_token/internal', payload={'app_id': self.app_id, 'app_secret': self.app_secret})
        token = obj.get('tenant_access_token')
        if not token:
            raise FeishuError('飞书没给令牌，App ID / App Secret 多半不对')
        expire = int(obj.get('expire') or 7200)
        self._token = token
        self._token_deadline = time.time() + max(60, expire - 300)
        return token

    def resolve_spreadsheet_token(self, url):
        '''把链接换成电子表格 token。wiki 链接要多走一步换真实 token。'''

        kind, token = extract_token(url)
        if kind == 'sheets':
            return token
        if kind == 'wiki':
            self.tenant_token()
            obj = self._request('GET', '/wiki/v2/spaces/get_node', params={'token': token})
            node = (obj.get('data') or {}).get('node') or {}
            obj_type = node.get('obj_type')
            obj_token = node.get('obj_token')
            if not obj_token:
                raise FeishuError('这个知识库链接打不开，检查应用有没有知识库权限')
            if obj_type != 'sheet':
                raise FeishuError(f'知识库里这个是「{obj_type}」，不是电子表格。排班要用电子表格（Sheets）的链接')
            return obj_token
        raise FeishuError('这个链接不是电子表格。请打开排班表后点右上角「分享」→ 复制链接，链接里应该带 /sheets/')

    def list_sheets(self, spreadsheet_token):
        '''列出所有工作表，返回 [{"id":..., "title":...}, ...]。'''

        self.tenant_token()
        obj = self._request('GET', f'/sheets/v3/spreadsheets/{spreadsheet_token}/sheets/query')
        sheets = (obj.get('data') or {}).get('sheets') or []
        out = []
        for s in sheets:
            out.append({'id': s.get('sheet_id') or '', 'title': s.get('title') or '', 'rows': s.get('grid_properties', {}).get('row_count'), 'cols': s.get('grid_properties', {}).get('column_count')})
        if not out:
            raise FeishuError('这个表格里一个工作表都没有')
        return out

    def read_values(self, spreadsheet_token, sheet_id, cell_range='A1:Z200', value_render_option='UnformattedValue'):
        '''读一块单元格，返回二维列表（行 × 列），空单元格是 None。

        value_render_option 默认 UnformattedValue：表里那两个 ROI 是公式
        （=IFERROR(G2/F2,0)），不加这个参数飞书回的是**公式原文**，
        拿到手是一串 "IFERROR(...)"，不是算好的数。UnformattedValue 才会
        让飞书把公式算完再把值给出来。
        '''

        self.tenant_token()
        rng = f'{sheet_id}!{cell_range}'
        obj = self._request('GET', f'/sheets/v2/spreadsheets/{spreadsheet_token}/values/{rng}', params={'valueRenderOption': value_render_option})
        values = ((obj.get('data') or {}).get('valueRange') or {}).get('values')
        return values or []

    def sheet_merges(self, spreadsheet_token):
        '''每张工作表已有的合并区域（行/列都是 0 基）。

        返回 {sheet_id: [{"row": 0基起始行, "col": 0基起始列,
                          "rows": 行数, "cols": 列数}, ...]}。
        '''

        self.tenant_token()
        obj = self._request('GET', f'/sheets/v2/spreadsheets/{spreadsheet_token}/metainfo')
        out = {}
        for s in (obj.get('data') or {}).get('sheets') or []:
            items = []
            for m in s.get('merges') or []:
                items.append({'row': int(m.get('startRowIndex') or 0), 'col': int(m.get('startColumnIndex') or 0), 'rows': int(m.get('rowCount') or 1), 'cols': int(m.get('columnCount') or 1)})
            out[s.get('sheetId') or ''] = items
        return out

    def merge_cells(self, spreadsheet_token, range_text):
        '''合并一块单元格（range_text 形如 "t1!B2:B6"）。'''

        self.tenant_token()
        return self._request('POST', f'/sheets/v2/spreadsheets/{spreadsheet_token}/merge_cells', payload={'range': range_text, 'mergeType': 'MERGE_ALL'})

    def unmerge_cells(self, spreadsheet_token, range_text):
        '''拆掉一块合并单元格。对没合并的区域也会返回成功。'''

        self.tenant_token()
        return self._request('POST', f'/sheets/v2/spreadsheets/{spreadsheet_token}/unmerge_cells', payload={'range': range_text})

    def insert_rows(self, spreadsheet_token, sheet_id, before_row, count, inherit_style='BEFORE'):
        '''在第 before_row 行（1 基）之前插入 count 行。

        inherit_style：新行抄谁的样式 —— "BEFORE" 抄上一行（往下长行，默认），
        "AFTER" 抄下一行（在表头下面向上插一天，抄原来第一行数据行的样式）。
        表格模板只有 20 行样式、这次排班要 24 行时用它：插出来的行带底色和
        数字格式（30.0万），不然新行是白底、300000。
        行号语义（实测）：startIndex 是 0 基插入位置，endIndex = startIndex + count。
        '''

        if count <= 0:
            return {}
        self.tenant_token()
        obj = self._request('POST', f'/sheets/v2/spreadsheets/{spreadsheet_token}/insert_dimension_range', payload={'dimension': {'sheetId': sheet_id, 'majorDimension': 'ROWS', 'startIndex': before_row - 1, 'endIndex': before_row - 1 + count}, 'inheritStyle': inherit_style})
        return obj.get('data') or {}

    def set_background(self, spreadsheet_token, ranges, color):
        '''给一组范围统一上背景色（只改底色，不动数字格式/边框/字体）。

        ranges 形如 ["sheetId!A2:AB6"]；color 是 "#E8F5E9"。
        用的是「批量更新单元格样式」，样式对象只带 backColor，
        飞书其余属性保持原样。
        '''

        self.tenant_token()
        obj = self._request('PUT', f'/sheets/v2/spreadsheets/{spreadsheet_token}/styles_batch_update', payload={'data': [{'ranges': list(ranges), 'style': {'backColor': color}}]})
        return obj.get('data') or {}

    def write_values(self, spreadsheet_token, range_text, values):
        '''往一块单元格写值。**这是真的改表**，只给「回填采集数」用。

        range_text 形如 "e2d66e!O2:R2"，values 是二维列表（行 × 列），
        形状要跟 range 对上。返回飞书回显的更新说明（更新了几个格）。

        单元格既可以写值，也可以写真公式：{"type": "formula", "text": "=A1*2"}。
        直接写字符串 "=A1*2" 飞书会当成一句话存着、永远不计算。

        需要应用有「编辑」权限 —— 只有只读权限时会报错，见 _CODE_HINTS。
        '''

        self.tenant_token()
        obj = self._request('PUT', f'/sheets/v2/spreadsheets/{spreadsheet_token}/values', payload={'valueRange': {'range': range_text, 'values': values}})
        data = obj.get('data') or {}
        return {'updated_range': data.get('updatedRange') or range_text, 'updated_cells': data.get('updatedCells')}


_CLIENT_LOCK = threading.Lock()
_CLIENTS = {}
_META = {}
_META_TTL = 180

def _client_for(app_id, app_secret):
    '''同一套凭证只建一个 client，tenant_token 就能跨轮复用。'''

    key = (app_id or '').strip(), (app_secret or '').strip()
    with _CLIENT_LOCK:
        client = _CLIENTS.get(key)
        if client is None:
            client = FeishuClient(*key)
            _CLIENTS[key] = client
        return client

def _resolve_and_sheets(client, app_id, url):
    '''链接 → (表格 token, 工作表列表)，同一应用 + 链接 3 分钟内只解析一次。'''

    key = (app_id or '').strip(), url
    hit = _META.get(key)
    if hit and time.time() < hit[0]:
        return hit[1], hit[2]
    sp = client.resolve_spreadsheet_token(url)
    sheets = client.list_sheets(sp)
    with _CLIENT_LOCK:
        _META[key] = time.time() + _META_TTL, sp, sheets
    return sp, sheets

def match_sheet(sheets, account_name, pick=None):
    '''按账号名找工作表，三级降级。

    ① 名字完全相同  ② 去空格/大小写后相同  ③ 表名里包含账号名
    （比如账号「谢谢」→ 工作表「谢谢·9月」）

    pick="newest" 时，把同一级里命中的所有工作表按标题里的日期比一下，
    取日期最新那张 —— 同一本工作簿常有好几张按日期复制出来的表
    （「产品A-11.05」「产品A-11.06」），写表必须落到最新那张。

    返回 {"id","title"}；找不到返回 None。**绝不瞎猜** ——
    匹配不上宁可报错，也不能把别人的数据写进这个账号。
    '''

    name = (account_name or '').strip()
    if not name:
        return
    def newest(hits):
        if not hits:
            return
        if pick != 'newest' or len(hits) == 1:
            return hits[0]
        dated = [(d, s) for s in hits
             if d is not None]
        if dated:
            return max(dated, key=(lambda x: x[0]))[1]
        return hits[0]

    for s in sheets:
        if s['title'] == name:
            return newest([s])
    flat = re.sub('\\s+', '', name).lower()
    same = [s for s in sheets
         if re.sub('\\s+', '', s['title']).lower() == flat]
    if same:
        return newest(same)
    contains = [s for s in sheets if name in s['title']]
    if contains:
        return newest(contains)
    flat_name = re.sub('\\s+', '', name).lower()
    reversed_hits = []
    for s in sheets:
        title = re.sub('\\s+', '', s['title'] or '').lower()
        if not title:
            continue
        if title in flat_name:
            reversed_hits.append(s)
    if reversed_hits:
        return newest(reversed_hits)

def _title_day(title):
    '''工作表标题里的日期（「产品A-11.06」「产品A2026-11-05」）；没有就 None。'''

    text = str(title or '')
    m = re.search('(\\d{4})\\s*[-./年]\\s*(\\d{1,2})\\s*[-./月]\\s*(\\d{1,2})', text)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return
    m = re.search('(?<!\\d)(\\d{1,2})\\s*[.月-]\\s*(\\d{1,2})(?!\\d)', text)
    if m:
        try:
            return date(date.today().year, int(m.group(1)), int(m.group(2)))
        except ValueError:
            return

def read_account_sheet(app_id, app_secret, url, account_name, cell_range='A1:Z200'):
    '''一站式：按账号读它那张工作表的原始内容。

    返回 (工作表信息, 二维数据)。找不到对应工作表时抛 FeishuError，
    并把表格里实际有哪些工作表名列出来，方便对着改账号名。
    '''

    client = FeishuClient(app_id, app_secret)
    token = client.resolve_spreadsheet_token(url)
    sheets = client.list_sheets(token)
    sheet = match_sheet(sheets, account_name)
    if sheet is None:
        titles = '、'.join((s['title'] for s in sheets)) or '（空）'
        raise FeishuError(f'表格里找不到账号「{account_name}」的工作表。\n表格里现有：{titles}\n要么把工作表名改成跟账号一样，要么在排班页里手动指定工作表名。')
    rows = client.read_values(token, sheet['id'], cell_range)
    return sheet, rows

_COL_ANCHOR = 2
_COL_TIME = 5
_COL_HOUR_SPEND = 6
_COL_ROI_H = 8
_COL_ROI_I = 9
_SPEND_HEADERS = ('该小时投放金额', '分时消耗', '分时投放金额')
_ROI_H_HEADERS = ('单小时Roi', '单小时ROI', '单小时roi')
_ROI_I_HEADERS = ('单人总roi', '单人总ROI', '单人总roi')
_GMV_H_HEADERS = ('单小时gmv', '单小时GMV', '该小时gmv', '分时gmv')
_COL_HOUR_GMV = 7

def _header_col(head, names, fallback):
    '''按表头名字找列号（1 基）；找不到用兜底列。

    统一走 find_header_col（别名 + 归一化 + 双向包含）；兜底列只在
    读 ROI/分时消耗这种「读错了也不写表」的场景用，写表不兜底。
    '''

    hit = find_header_col(head, names)
    return hit or fallback

_TIME_HEADERS = ('时间', '时间段', '时段', '直播时段', '直播时间段')
_DATE_HEADERS = ('日期', '直播日期', '统计日期', '开播日期')

def _date_col(rows):
    '''「日期」列（1 基）；表里没有日期列返回 None（老表行为保持不变）。'''

    head = rows[0] if rows else []
    for row in (rows or [])[:15]:
        if not row:
            continue
        norm = []
        for h in row:
            s = str(h or '').strip().lower()
            s = s.replace('（', '(').replace('）', ')').replace('：', ':')
            s = re.sub('\\([^()]*\\)', '', s)
            s = re.sub('[\\s\\u3000]+', '', s)
            if s:
                norm.append(s)
        if len(norm) < 3:
            continue
        has_time = any(('时间' in h or '时段' in h) for h in norm)
        has_other = any(('主播' in h or 'roi' in h or 'gmv' in h or '日期' in h or '消耗' in h or '投放' in h) for h in norm)
        if has_time and has_other:
            head = row
            break
    for i, c in enumerate(head):
        text = str(c or '').replace(' ', '').replace('　', '').strip()
        if text in _DATE_HEADERS:
            return i + 1

def _parse_day(value):
    '''日期单元格 → date；认不出（含合并单元格取到的空值）返回 None。'''

    if value is None or value == '' or isinstance(value, bool):
        return
    if isinstance(value, (int, float)):
        try:
            return date(1899, 12, 30) + timedelta(days=int(value))
        except (ValueError, OverflowError):
            return
    text = str(value).strip()
    if re.fullmatch('\\d{4,6}(?:\\.\\d+)?', text):
        try:
            num = float(text)
            if num > 40000:
                return date(1899, 12, 30) + timedelta(days=int(num))
        except (ValueError, OverflowError):
            return
    m = re.match('(\\d{4})\\s*[-/.年]\\s*(\\d{1,2})\\s*[-/.月]\\s*(\\d{1,2})', text)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return
    m = re.match('(\\d{1,2})\\s*[./月-]\\s*(\\d{1,2})', text)
    if m:
        try:
            return date(date.today().year, int(m.group(1)), int(m.group(2)))
        except ValueError:
            return

def _row_days(rows, dcol):
    '''每一行属于哪一天：日期列是合并单元格，只有块首行有值，往下沿用。'''

    days, last = [], None
    for row in rows or []:
        raw = row[dcol - 1] if dcol and len(row) >= dcol else None
        day = _parse_day(raw)
        if day is not None:
            last = day
        days.append(last)
    return days

def _target_day(rows, now_dt=None, dcol=None):
    '''这张表当前该用哪一天：有今天用今天，没有就用表里最新的一天。

    返回 (date|None, 日期列号|None)。表里没有日期列时两者都是 None，
    调用方按原来的"只按时段"逻辑走。
    '''

    dcol = dcol or _date_col(rows)
    if not dcol:
        return (None, None)
    days = _row_days(rows, dcol)
    present = [d for d in days if d]
    if not present:
        return None, dcol
    today = (now_dt or datetime.now()).date()
    if today in present:
        return today, dcol
    return max(present), dcol

def _parse_time_range(text):
    """飞书「时间」列 '6:07-7:07' -> (开始秒, 结束秒)；'24:07' 结束秒会 > 86400。"""

    if text is None:
        return
    s = str(text)
    for a, b in (('：', ':'), ('—', '-'), ('－', '-'), ('–', '-'), ('~', '-'), ('～', '-'), ('至', '-')):
        s = s.replace(a, b)
    s = s.strip()
    parts = s.split('-')
    if len(parts) < 2:
        return
    out = []
    for part in parts[:2]:
        m = re.search('(\\d{1,2}):(\\d{2})', part)
        if not m:
            return
        out.append(int(m.group(1)) * 3600 + int(m.group(2)) * 60)
    start, end = out[0], out[1]
    if end < start:
        end += 86400
    return start, end

def _cell(rows, i, col):
    '''取 rows 第 i 行、第 col 列（1 基）的值；越界返回 None。'''

    if i is not None:
        if 0 <= i:
            if not i < len(rows):
                return
                return
    row = rows[i]
    if len(row) >= col:
        return row[col - 1]

def _as_float(v):
    '''飞书回的可能是数字也可能是字符串（含千分位/百分号），统一转 float。'''

    if v is None or v == '':
        return
    try:
        return float(str(v).replace(',', '').replace('%', '').strip())
    except Exception:
        return

def segment_tolerance_seconds():
    '''采集执行延迟的容差（默认前 10 分钟、后 5 分钟，可在 app_data/config.json 改）。

    口径（用户 2026-11-02 确认）：
      · 段以结束 :07 标记、右闭：19:07–20:07 含 20:07:00；20:07 整算上一段；
      · 采集有调度抖动和启动耗时：t ∈ (段起点-前容差, 段终点+后容差] 归这一段；
      · 20:06/20:07/20:08/20:09 都回 19:07–20:07；20:15 才算 20:07–21:07。
    前后分开配：`segment_tolerance_before_minutes`（默认 10）、
    `segment_tolerance_after_minutes`（默认 5 —— 20:15 离边界 8 分钟，
    必须落到下一段，所以后容差不能放到 10）。
    '''

    before, after = 10.0, 5.0
    try:
        cfg = json.loads((Path(__file__).resolve().parent / 'app_data' / 'config.json').read_text(encoding='utf-8'))
        before = float(cfg.get('segment_tolerance_before_minutes', before))
        after = float(cfg.get('segment_tolerance_after_minutes', after))
        if 'segment_tolerance_minutes' in cfg:
            before = after = float(cfg['segment_tolerance_minutes'])
    except Exception:
        pass
    return max(0, int(before * 60)), max(0, int(after * 60))

def _seg_candidates(rows_or_segs, now_dt, tcol=None, tolerance=None, trigger=None):
    '''返回 [(上界秒, 下标)]：t 落在 (start-前容差, end+后容差] 的候选。

    容差只对「整点结束(hourly_end)」和「换播(switch)」生效 ——
    这两类采集的计划时刻是固定的，实际执行会晚几十秒到几分钟，必须算回计划
    所属的那一段；其它中途记录(mid)一律按时钟自然归段，不往前拉。
    规则（用户 2026-11-02 定稿）：
      · 段以结束时刻 :07 标记，右闭：19:07–20:07 含 20:07:00，20:07 整算上一段；
      · hourly_end / switch：t ∈ (start-前容差, end+后容差] 归这一段；
      · mid：t ∈ (start, end] 归这一段。
    跨零点用 t+86400 再比一次。tolerance 传 (before, after) 秒可覆盖配置（测试用）。
    '''

    if tolerance is None:
        tol_before, tol_after = segment_tolerance_seconds()
    else:
        tol_before, tol_after = int(tolerance[0]), int(tolerance[1])
    if trigger not in ('hourly_end', 'switch'):
        tol_before = tol_after = 0
    now_sec = now_dt.hour * 3600 + now_dt.minute * 60 + now_dt.second
    out = []
    for idx, item in enumerate(rows_or_segs or []):
        if tcol is None:
            start, end = item['开始秒'], item['结束秒']
        else:
            rng = _parse_time_range(_cell(rows_or_segs, idx, tcol))
            if rng is None:
                continue
            start, end = rng
        for t in now_sec, now_sec + 86400:
            if start - tol_before < t <= end + tol_after:
                out.append((abs(end + tol_after - t), idx))
                t
                break
    return out

def _pick_current_row(rows, now_dt, tolerance=None, trigger=None):
    '''当前时刻落在哪个时段，返回该时段在 rows 里的下标；找不到返回 None。'''

    cands = _seg_candidates(rows, now_dt, _time_col(rows), tolerance, trigger)
    if not cands:
        return
    day, dcol = _target_day(rows, now_dt)
    if dcol and day:
        days = _row_days(rows, dcol)
        kept = [c for c in cands if c[1] < len(days) and days[c[1]] == day]
        if kept:
            cands = kept
    return min(cands)[1]

def _session_value(rows, i, col, positive=False):
    '''合并单元格的 ROI 飞书只在段首行给值，段内其余行回 None。'''

    anchor = _COL_ANCHOR
    for row in (rows or [])[:15]:
        if not row:
            continue
        norm = []
        for h in row:
            s = str(h or '').strip().lower()
            s = s.replace('（', '(').replace('）', ')').replace('：', ':')
            s = re.sub('\\([^()]*\\)', '', s)
            s = re.sub('[\\s\\u3000]+', '', s)
            if s:
                norm.append(s)
        if len(norm) < 3:
            continue
        has_time = any(('时间' in h or '时段' in h) for h in norm)
        has_other = any(('主播' in h or 'roi' in h or 'gmv' in h or '日期' in h or '消耗' in h or '投放' in h) for h in norm)
        if has_time and has_other:
            hit = find_header_col(row, ('主播',))
            if hit:
                anchor = hit
            break
    start = i
    while start > 0:
        if _cell(rows, start, anchor) not in (None, ''):
            break
        start -= 1
    for j in range(start, i + 1):
        v = _as_float(_cell(rows, j, col))
        if v is None:
            continue
        if positive and v <= 0:
            continue
        return v

def read_report_roi(app_id, app_secret, url, account_name, now_dt, cell_range='A1:R60'):
    '''按当前时刻，从飞书排班表里读这个时段的两个 ROI。'''

    client = _client_for(app_id, app_secret)
    sp, sheets = _resolve_and_sheets(client, app_id, url)
    sheet = match_sheet(sheets, account_name, pick='newest')
    if sheet is None:
        sid = ''
        try:
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(str(url or '')).query)
            sid = (q.get('sheet') or [''])[0].strip()
        except Exception:
            sid = ''
        if sid:
            for s in sheets or []:
                if s.get('id') == sid:
                    sheet = s
                    break
    if sheet is None:
        return {}
    if not cell_range or cell_range == 'A1:R60':
        try:
            nrows = int(sheet.get('rows') or 200)
        except Exception:
            nrows = 200
        try:
            ncols = int(sheet.get('cols') or 26)
        except Exception:
            ncols = 26
        nrows = max(60, min(nrows, 500))
        ncols = max(18, min(ncols, 52))
        cell_range = 'A1:%s%d' % (_col_letter(ncols), nrows)
    rows = client.read_values(sp, sheet['id'], cell_range)
    i = _pick_current_row(rows, now_dt)
    if i is None:
        return {}
    return _pick_report_roi(rows, i)

def _pick_report_roi(rows, i):
    '''按当前行 i 取汇报用的两个 ROI（纯函数，便于离线回归）。'''

    head = rows[0] if rows else []
    for row in (rows or [])[:15]:
        if not row:
            continue
        norm = []
        for h in row:
            s = str(h or '').strip().lower()
            s = s.replace('（', '(').replace('）', ')').replace('：', ':')
            s = re.sub('\\([^()]*\\)', '', s)
            s = re.sub('[\\s\\u3000]+', '', s)
            if s:
                norm.append(s)
        if len(norm) < 3:
            continue
        has_time = any(('时间' in h or '时段' in h) for h in norm)
        has_other = any(('主播' in h or 'roi' in h or 'gmv' in h or '日期' in h or '消耗' in h or '投放' in h) for h in norm)
        if has_time and has_other:
            head = row
            break
    spend_col = _header_col(head, _SPEND_HEADERS, _COL_HOUR_SPEND)
    roi_h_col = _header_col(head, _ROI_H_HEADERS, _COL_ROI_H)
    roi_i_col = _header_col(head, _ROI_I_HEADERS, _COL_ROI_I)
    gmv_col = _header_col(head, _GMV_H_HEADERS, _COL_HOUR_GMV)
    anchor_col = find_header_col(head, ('主播',)) or _COL_ANCHOR
    spend = _as_float(_cell(rows, i, spend_col))
    gmv = _as_float(_cell(rows, i, gmv_col))

    def hour_roi_at(k):
        '''第 k 行的小时ROI：先读表，表里是 #DIV/0! / 0 就用 gmv÷消耗算。'''

        v = _as_float(_cell(rows, k, roi_h_col))
        if v is not None and v > 0:
            return v
        sp = _as_float(_cell(rows, k, spend_col))
        gm = _as_float(_cell(rows, k, gmv_col))
        if sp and gm and sp > 0 and gm > 0:
            return round(gm / sp, 4)

    roi_h = hour_roi_at(i)
    roi_h_src = '表' if roi_h is not None else ''
    roi_i = _as_float(_cell(rows, i, roi_i_col))
    roi_i_src = '表'
    if roi_i is None or roi_i <= 0:
        roi_i = _session_value(rows, i, roi_i_col, positive=True)
        roi_i_src = '段首'
    if roi_i is None or roi_i <= 0:
        roi_i = None
        roi_i_src = ''
    seg = _cell(rows, i, _time_col(rows))
    return {'单小时Roi': roi_h, '单人总roi': roi_i, '时段': str(seg).strip() if seg is not None else '', '行': i + 1, '消耗': spend, 'gmv': gmv, '小时来源': roi_h_src, '单人来源': roi_i_src, '列': {'消耗': spend_col, 'gmv': gmv_col, '单小时Roi': roi_h_col, '单人总roi': roi_i_col}}

def seg_label(text):
    """时段文本 -> 能当文件名的标签，也兼作定时采集的去重键。

    '18:07-19:07' -> '18.07-19.07'（Windows 文件名不能带冒号）。
    认不出格式就把非法字符换掉、空格去掉，别丢信息。
    """

    s = str(text or '').strip()
    if not s:
        return ''
    s = s.replace('：', ':').replace('—', '-').replace('－', '-')
    m = re.match('\\s*(\\d{1,2}):(\\d{2})\\s*[-~至]\\s*(\\d{1,2}):(\\d{2})', s)
    if m:
        return f'{int(m.group(1)):02d}.{m.group(2)}-{int(m.group(3)):02d}.{m.group(4)}'
    for ch in '\\/:*?"<>|':
        s = s.replace(ch, '_')
    return re.sub('\\s+', '', s)

def read_segments(app_id, app_secret, url, account_name, cell_range='A1:R60'):
    '''读飞书表里这个账号的时段列表。

    范围从第 1 行起读，带着表头 —— 「时间」列靠表头名字现找（_time_col），
    表里挪到哪一列都认。表头那一格不是时段、解析不出来，自然会被跳过。

    返回 [{"文本":"6:07-7:07", "开始秒":…, "结束秒":…, "标签":"06.07-07.07"}, ...]，
    顺序照表里从上到下。跨零点的段（'23:37-24:07' 或 '22:37-00:07'）结束秒
    都会大于 86400。
    表里没这个账号的工作表、或一行时段都没认出来时返回 []；
    网络 / 权限问题照常抛 FeishuError，交给调用方处理。
    '''

    client = FeishuClient(app_id, app_secret)
    sp = client.resolve_spreadsheet_token(url)
    sheets = client.list_sheets(sp)
    sheet = match_sheet(sheets, account_name, pick='newest')
    if sheet is None:
        return []
    rows = client.read_values(sp, sheet['id'], cell_range)
    tcol = _time_col(rows)
    day, dcol = _target_day(rows)
    days = _row_days(rows, dcol) if dcol else []
    out = []
    for i in range(len(rows)):
        if dcol and day and i < len(days):
            if days[i] != day:
                continue
        text = _cell(rows, i, tcol)
        rng = _parse_time_range(text)
        if rng is not None:
            label = seg_label(text)
            if label:
                out.append({'文本': str(text).strip(), '开始秒': rng[0], '结束秒': rng[1], '标签': label})
    return out

def pick_segment(segments, now_dt, tolerance=None, trigger=None):
    '''当前时刻落在哪一段，返回那一段；不在任何一段里返回 None。

    口径与 _pick_current_row 相同：段以结束 :07 右闭，trigger=hourly_end /
    switch 时吃容差，mid 不吃；多个候选取最早结束的那段。
    跨零点用 now+86400 再比一次。
    '''

    cands = _seg_candidates(segments, now_dt, None, tolerance, trigger)
    if not cands:
        return
    return (segments or [])[min(cands)[1]]

def segment_end_hit(segments, now_dt, tolerance=60, lead=0):
    '''现在是不是该为某一段的结束时刻采一次了，是就返回那一段。

    lead 是提前量（秒）：提前 30 秒就传 30，判定时刻从「结束时刻」挪到
    「结束时刻 - 30」（大屏要刷新、要悬停、要截图，全套下来二三十秒，
    掐着段末那一刻才开始的话，截到的已经过了）。

    命中是**单边**的：到了「结束时刻 - lead」这个时刻、或之后 tolerance
    秒内还没采过，才算命中；在那之前一律不算。老口径是「结束时刻前后各
    60 秒」，结果每次都在段末前 50 秒就开跑，不是用户要的「收尾值」。
    放宽成「晚一点补上」没问题 —— 一个时段只会采一次（去重键挡着）。

    跨零点（23:37-24:07 的结束时刻是次日 00:07）也算得对。
    '''

    now_sec = now_dt.hour * 3600 + now_dt.minute * 60 + now_dt.second
    best, best_gap = None, None
    for seg in segments or []:
        target = seg['结束秒'] - lead
        for shift in (0, 86400, -86400):
            gap = now_sec + shift - target
            if 0 <= gap < tolerance:
                if best_gap is None or gap < best_gap:
                    best_gap, best = gap, seg
                gap
                break
    return best

_WRITE_FIELDS = (('cost', '总消耗', ('总消耗', '整体消耗', '账户整体消耗')), ('coupon', '千川智能优惠券', ('千川智能优惠券', '智能优惠券', '千川智能优惠卷', '电商智能优惠券')), ('subsidy', '电商平台补贴金额', ('电商平台补贴金额', '平台补贴金额', '电商平台补贴', '平台补贴', '补贴')), ('pay_amount', '百应大屏gmv', ('百应大屏gmv', '大屏gmv', '百应gmv', '百应大屏成交金额', '直播间用户支付金额')), ('refund_amount', '退款金额', ('退款金额',)), ('refund_rate', '当前退货率', ('当前退货率', '累计退货率')))

def _norm_header(text):
    """表头归一化：去掉括号里的后缀、去掉空格、大小写统一。

    '电商平台补贴金额(元)' -> '电商平台补贴金额'
    '百应大屏GMV'          -> '百应大屏gmv'
    """

    s = str(text or '').strip().lower()
    s = s.replace('（', '(').replace('）', ')').replace('：', ':')
    s = re.sub('\\([^()]*\\)', '', s)
    return re.sub('[\\s\\u3000]+', '', s)

def find_header_col(headers, aliases, bad_words=(), position=None, position_ok=None):
    '''统一的列定位：别名集合 + 归一化（空格/全半角括号/大小写）+ 位置兜底。

    返回 1 基列号，找不到返回 None。规则：
      ① 归一化后整格相等；
      ② 双向包含（表头带后缀 / 别名带后缀都算），但含 bad_words 的一律不认
         （比如金额列不能命中「占比 / 率」）；
      ③ 名字没认出来时，position（1 基）且该格表头满足 position_ok 才认 ——
         用户确认「直投GMV 和 直投整体GMV 是同一个意思、位置也一样」，
         所以换播表 S/T 允许按位置兜底，但必须表头看起来仍是那一列。
    '''

    norm = [_norm_header(h) for h in headers or []]
    wants = [_norm_header(a) for a in aliases or ()]
    wants = [w for w in wants if w]
    for want in wants:
        for i, h in enumerate(norm):
            if not h:
                continue
            if h == want:
                return i + 1
    for want in wants:
        for i, h in enumerate(norm):
            h = norm[i]
            if want in h or h in want:
                if any((bad in h for bad in bad_words)):
                    continue
            return i + 1
    if position and position <= len(norm):
        h = norm[position - 1]
        if h:
            if position_ok is None or position_ok(h):
                return position

def _time_col(rows):
    '''找「时间」列（1 基列号）。rows 要含表头行。'''

    head = rows[0] if rows else []
    for row in (rows or [])[:15]:
        if not row:
            continue
        norm = []
        for h in row:
            s = str(h or '').strip().lower()
            s = s.replace('（', '(').replace('）', ')').replace('：', ':')
            s = re.sub('\\([^()]*\\)', '', s)
            s = re.sub('[\\s\\u3000]+', '', s)
            if s:
                norm.append(s)
        if len(norm) < 3:
            continue
        has_time = any(('时间' in h or '时段' in h) for h in norm)
        has_other = any(('主播' in h or 'roi' in h or 'gmv' in h or '日期' in h or '消耗' in h or '投放' in h) for h in norm)
        if has_time and has_other:
            head = row
            break
    if head:
        hit = find_header_col(head, _TIME_HEADERS)
        if hit:
            return hit
    return _COL_TIME

def _match_write_columns(headers):
    '''按表头名字找列，返回 [(本地key, 表头名, 1 基列号), ...]，找不到的跳过。

    统一走 find_header_col：别名 + 归一化 + 位置兜底（位置仅在表头看起来
    仍是那一列时生效，绝不瞎猜）。
    '''

    out = []
    for key, label, names in _WRITE_FIELDS:
        hit = find_header_col(headers, names, bad_words=('占比', '率') if key not in ('refund_rate',) else ('占比',), position={'cost': 15, 'coupon': 16, 'subsidy': 17, 'pay_amount': 18, 'refund_rate': 12}.get(key), position_ok=_POSITION_OK.get(key))
        if hit is not None:
            out.append((key, label, hit))
    return out

_POSITION_OK = {'cost': (lambda h: '消耗' in h), 'coupon': (lambda h: '券' in h or '卷' in h), 'subsidy': (lambda h: '补贴' in h), 'pay_amount': (lambda h: 'gmv' in h or '成交金额' in h or '支付' in h), 'refund_rate': (lambda h: '退货率' in h or '退款率' in h)}

def _col_letter(n):
    '''1 -> A、18 -> R。'''

    s = ''
    while n > 0:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s

def _num(v):
    '''采集到的值 -> 能写进表的数；识别异常 / 未定点 / 空 一律返回 None（不写脏数）。'''

    if v is None:
        return
    s = str(v).replace(',', '').replace('%', '').strip()
    try:
        f = float(s)
    except ValueError:
        return
    if f == int(f):
        return int(f)
    return f

def _rate(v):
    '''退货率这种百分数 -> 表里存的那种小数（"8.64%" -> 0.0864）。

    表里 L/M 列存的是 0.0571 这样的小数、显示成百分比；采回来的是
    "8.64%" 这种带 % 的字符串，直接写进去会变成 864%。所以带 % 就除 100，
    没带 % 但又大于 1 的（OCR 把 % 漏掉了）同样按百分数处理。
    '''

    f = _num(v)
    if f is None:
        return
    if '%' in str(v) or abs(f) > 1:
        return round(f / 100.0, 6)
    return f

class RowAssertError(Exception):
    '''写入前行号断言失败：拒绝写入（宁可不写，也不写错行）。'''

def _write_in_window(now_sec, start, end, before, after):
    '''now 是否真的落在这一段的归属窗口里（跨零点各试一次）。'''

    for shift in (0, 86400, -86400):
        t = now_sec + shift
        if start - before < t:
            if t <= end + after:
                return True
    return False

def _reject_write(reason, now_dt, trigger, row_no=None, segment='', expect_tick=None):
    '''拒绝写入：落 events + ALERT.txt，再抛 RowAssertError。'''

    try:
        import events
        events.record('report_write_reject', trigger=trigger, at=now_dt.strftime('%Y-%m-%d %H:%M:%S'), row=row_no, segment=str(segment or '')[:40], expect_tick=expect_tick, error=str(reason)[:300])
    except Exception:
        pass
    try:
        import ec_config
        alert = ec_config.DATA / 'out' / 'ALERT.txt'
        alert.parent.mkdir(parents=True, exist_ok=True)
        with alert.open('a', encoding='utf-8') as fh:
            fh.write(f'{now_dt:%Y-%m-%d %H:%M:%S} 回填拒绝：{reason}\n')
    except Exception:
        raise RowAssertError(reason)
    raise RowAssertError(reason)

def write_report_row(app_id, app_secret, url, account_name, now_dt, values, cell_range='A1:R60', trigger='mid', expect_tick=None):
    '''把一次采集到的数回填进飞书表当前时段那一行。

    values 是本地那套 key 的 dict（cost / coupon / subsidy / pay_amount /
    refund_rate，值可以是字符串也可以是数字）。列按第一行表头名字找，
    行按表头「时间」列（现找，见 _time_col）跟 now_dt 对。

    trigger 决定归属规则（用户 2026-11-02 定稿）：
      · hourly_end —— 整点结束那次采集（计划 :07，实际可能 :06/:08/:09）：
        容差内算回计划所属的上一段；
      · switch     —— 换播那次采集：同样算回切换前的那一段，并在返回值里
        标「含换播点」；
      · mid        —— 其它中途采集：按本地时钟自然归段，不吃容差。
    同一段多次采集**直接覆盖同一行**（写的是场次累计值），绝不累加。

    匹配到的列按"挨着的并成一段"分几次写，段里没匹配到的列原样取回填进去
    （**不会把中间那几列清掉、也不会把公式变成死数字**）。退货率是百分数，
    写进去前会换算成表里那种小数（8.64% -> 0.0864）。

    返回 {"行":…, "时段":…, "写入":"L2、O2:R2", "列":"…"}；hourly_end /
    switch 超出容差时再带 {"延迟分钟": N}，switch 带 {"含换播点": True}。
    表里没有对得上的时段、或表头一列都没匹配上、或几个数全是坏值时返回 {}。
    写失败（没权限 / 网络）抛 FeishuError。
    '''

    client = FeishuClient(app_id, app_secret)
    sp = client.resolve_spreadsheet_token(url)
    sheets = client.list_sheets(sp)
    sheet = match_sheet(sheets, account_name, pick='newest')
    if sheet is None:
        raise FeishuError(f'表格里找不到账号「{account_name}」的工作表，在排班页里手动指定一个再读一次')
    rows = client.read_values(sp, sheet['id'], cell_range)
    if not rows:
        return {}
    cols = _match_write_columns(rows[0])
    if not cols:
        return {}
    i = _pick_current_row(rows, now_dt, trigger=trigger)
    if i is None:
        return {}
    row_no = i + 1
    seg = _cell(rows, i, _time_col(rows))
    rng = _parse_time_range(seg)
    now_sec = now_dt.hour * 3600 + now_dt.minute * 60 + now_dt.second
    if rng is None:
        if trigger in ('hourly_end', 'switch'):
            if expect_tick is not None:
                _reject_write(f'行号断言失败：第{row_no}行时间列读不出区间（{seg!r}）', now_dt, trigger, row_no, seg, expect_tick)
    else:
        start, end = rng
        if trigger in ('hourly_end', 'switch'):
            before, after = segment_tolerance_seconds()
            end_tick = end // 60 % 1440
            off = end % 3600
            boundary = int(round((now_sec - off) / 3600.0)) * 3600 + off
            delay = int(round((now_sec - boundary) / 60.0))
            if expect_tick is not None:
                exp = int(expect_tick) % 1440
                overflow_ok = end_tick == (exp + 60) % 1440 and delay > after // 60
                inside_ok = False
                _s, _e = start // 60, end // 60
                if _e <= _s:
                    _e += 1440
                for _x in exp, exp + 1440:
                    if _s < _x:
                        if not _x < _e:
                            continue
                    inside_ok = True
                    break
                if end_tick != exp and not overflow_ok and not inside_ok:
                    _reject_write(f'行号断言失败：trigger={trigger} 期望结束于 {exp // 60:02d}:{exp % 60:02d} 的段，实际选中第{row_no}行（{str(seg).strip()}，延迟 {delay} 分钟）', now_dt, trigger, row_no, seg, expect_tick)
            if not _write_in_window(now_sec, start, end, before, after):
                _reject_write(f'行号断言失败：{now_dt:%H:%M:%S} 不在{str(seg).strip()} 的容差窗口内（trigger={trigger}，容差 {before:}s/{after:}s）', now_dt, trigger, row_no, seg, expect_tick)
        else:
            if expect_tick is not None:
                exp = int(expect_tick) % 1440
                end_tick = end // 60 % 1440
                if end_tick != exp:
                    _reject_write(f'行号断言失败：trigger=mid 但期望结束于 {exp // 60:02d}:{exp % 60:02d} 的段，实际选中第{row_no}行（{str(seg).strip()}）', now_dt, trigger, row_no, seg, expect_tick)
            if not _write_in_window(now_sec, start, end, 0, 0):
                _reject_write(f'行号断言失败：{now_dt:%H:%M:%S} 不在{str(seg).strip()} 的自然时段内（trigger=mid）', now_dt, trigger, row_no, seg, expect_tick)
    note = {}
    if trigger in ('hourly_end', 'switch'):
        if rng is not None:
            off = rng[1] % 3600
            base = (now_sec - off) / 3600.0
            boundary = int(round(base)) * 3600 + off
            delay = int(round((now_sec - boundary) / 60.0))
            _before, after = segment_tolerance_seconds()
            if delay > after // 60:
                note['延迟分钟'] = delay
        if trigger == 'switch':
            note['含换播点'] = True
    cur = rows[i]
    groups = []
    for item in sorted(cols, key=(lambda c: c[2])):
        if groups and item[2] == groups[-1][-1][2] + 1:
            groups[-1].append(item)
        else:
            groups.append([item])
    written, spans = [], []
    for grp in groups:
        start, end = grp[0][2], grp[-1][2]
        out = [cur[c - 1] if len(cur) >= c else None for c in range(start, end + 1)]
        got = False
        for key, label, col in grp:
            num = _rate(values.get(key)) if key == 'refund_rate' else _num(values.get(key))
            if num is not None:
                out[col - start] = num
                written.append(label)
                got = True
        if got:
            span = f'{_col_letter(start)}{row_no}:{_col_letter(end)}{row_no}'
            client.write_values(sp, f'{sheet['id']}!{span}', [out])
            spans.append(span)
    if not written:
        return {}
    seg = _cell(rows, i, _time_col(rows))
    day, _dcol = _target_day(rows, now_dt)
    out = {'行': row_no, '时段': str(seg).strip() if seg is not None else '', '日期': f'{day:%Y-%m-%d}' if day else '', '工作表': sheet.get('title') or '', '写入': '、'.join(spans), '列': '、'.join(written), 'trigger': trigger}
    out.update(note)
    return out

_SWITCH_ANCHOR_HEADERS = ('主播',)
_SWITCH_START_HEADERS = ('上播时间', '开播时间', '开始时间')
_SWITCH_END_HEADERS = ('下播时间', '结束时间', '下播')
_SWITCH_BLOCK_COL = 30
_SWITCH_FIELDS = (('pay_amount', '用户支付金额', ('用户支付金额', '用户实际支付金额'), False), ('refund_amount', '退款金额', ('退款金额',), False), ('cost', '总消耗', ('总消耗',), False), ('coupon', '优惠券成交', ('优惠券成交', '优惠券成交金额', '整体成交智能优惠券金额', '智能优惠券金额', '智能优惠券'), False), ('subsidy', '电商平台补贴', ('电商平台补贴', '电商平台补贴金额', '平台补贴金额', '平台补贴'), False), ('watch', '直播间观看人数', ('直播间观看人数',), False), ('expose_pv', '直播间曝光次数', ('直播间曝光次数',), False), ('expose_person', '直播间曝光人数', ('直播间曝光人数',), False), ('deal', '成交人数', ('成交人数',), False), ('item_click', '商品点击人数', ('商品点击人数',), False), ('item_expose', '商品曝光人数', ('商品曝光人数',), False), ('refund_rate', '总退货率', ('总退货率', '累计退货率', '退货率'), True))

def _time_of_cell(value):
    '''把表里的时刻单元格收拾成 (秒, "H:MM")；认不出返回 (None, "")。

    换播表的「上播时间」「下播时间」是一个时刻（不是排班表那种
    '6:07-7:07' 区间）。飞书读回来有两种样子，两种都得认：
      · 手打的文本……………… "10:37"、"0:07"
      · 被飞书当成时间格式存的**一天中的小数** … 0.4423611…（= 10:37）
    实测这张表的「下播时间」就是第二种（UnformattedValue 读回来是一串
    小数），只认文本的话一个时刻都对不上，换播永远不会触发。
    '0:07' 照当天 0 点算（凌晨那场），跨零点由 segment_end_hit 的
    0/±86400 平移去兜。
    '''

    if value is None or isinstance(value, bool):
        return (None, '')
    if isinstance(value, (int, float)):
        sec = int(round(float(value) * 86400)) % 86400
        h, rem = divmod(sec, 3600)
        return sec, f'{h}:{rem // 60:02d}'
    s = str(value).replace('：', ':').strip()
    if not s:
        return (None, '')
    m = re.search('(\\d{1,2}):(\\d{2})', s)
    if m:
        h, mi = int(m.group(1)), int(m.group(2))
        if h > 24 or mi > 59:
            return (None, '')
        return h * 3600 + mi * 60, f'{h}:{mi:02d}'
    try:
        f = float(s)
    except ValueError:
        return (None, '')
    sec = int(round(f * 86400)) % 86400
    h, rem = divmod(sec, 3600)
    return sec, f'{h}:{rem // 60:02d}'

def _parse_time_point(text):
    '''单个时刻 -> 秒；认不出来返回 None（只取秒，不要文本时用）。'''

    return _time_of_cell(text)[0]

def _find_col(norm_headers, wanted):
    '''在一行**已归一化**的表头里按名字找列（1 基）；找不到返回 None。

    统一走 find_header_col（重复归一化是幂等的）。
    '''

    return find_header_col(norm_headers, wanted)

def _find_switch_header(rows):
    '''换播表的表头在第几行（0 基下标）；找不到返回 None。

    表头上压着日期、标题两行，所以现找：哪一行**整格**就是「下播时间」
    （或它的别写法），哪一行就是表头。用整格相等，免得标题里带个"主播"
    就把标题行当表头。
    '''

    wants = [_norm_header(w) for w in _SWITCH_END_HEADERS]
    for i, row in enumerate(rows):
        norm = [_norm_header(h) for h in row or []]
        for w in wants:
            if w not in norm:
                continue
            return i

def _pick_switch_sheet(sheets, sheet_name=''):
    '''换播表用哪张工作表。给了名字就按名字找；没给就"只有一张才用它"。

    换播表的工作表名（如「换播表格」）跟账号名无关，所以不走 match_sheet。
    **表里有多张、又没说用哪张时返回 None** —— 宁可什么都不做，
    也不能挑错一张往上写。
    '''

    if not sheets:
        return
    want = str(sheet_name or '').strip()
    if not want:
        if len(sheets) == 1:
            return sheets[0]
        return
    for s in sheets:
        if s['title'] != want:
            continue
        return s
    flat = re.sub('\\s+', '', want).lower()
    for s in sheets:
        if re.sub('\\s+', '', s['title']).lower() != flat:
            continue
        return s
    for s in sheets:
        if want not in s['title']:
            continue
        return s

def read_switch_times(app_id, app_secret, url, sheet_name='', cell_range='A1:F80'):
    '''读换播表里每个主播的「下播时刻」，当换播触发点用。

    返回 [{"文本": "10:37", "主播": "任美婷", "场次": 1,
           "开始秒": … 或 None, "结束秒": …, "标签": "场1"}, ...]，
    顺序照表里从上到下、场次从 1 数起。

    表里没读到「下播时间」这一列、或一行都没认出来时返回 []；
    网络 / 权限问题照常抛 FeishuError，交给调用方（后台线程）处理。
    '''

    client = FeishuClient(app_id, app_secret)
    sp = client.resolve_spreadsheet_token(url)
    sheets = client.list_sheets(sp)
    sheet = _pick_switch_sheet(sheets, sheet_name)
    if sheet is None:
        return []
    rows = client.read_values(sp, sheet['id'], cell_range)
    if not rows:
        return []
    hr = _find_switch_header(rows)
    if hr is None:
        return []
    head = [_norm_header(h) for h in rows[hr] or []]
    ecol = _find_col(head, _SWITCH_END_HEADERS)
    if ecol is None:
        return []
    icol = _find_col(head, _SWITCH_ANCHOR_HEADERS)
    scol = _find_col(head, _SWITCH_START_HEADERS)
    out, n = [], 0
    for i in range(hr + 1, len(rows)):
        end, text = _time_of_cell(_cell(rows, i, ecol))
        if end is not None:
            n += 1
            name = str(_cell(rows, i, icol) or '').strip() if icol else ''
            out.append({'文本': text, '主播': name, '场次': n, '开始秒': _time_of_cell(_cell(rows, i, scol))[0] if scol else None, '结束秒': end, '标签': f'场{n}'})
    return out

def write_switch_values(app_id, app_secret, url, seg, values, sheet_name='', cell_range='A1:BA80'):
    '''把换播那一刻截到的几个数回填进换播表「场次数据累计」块。

    seg 是 read_switch_times 返回的那一条（要用里面的「场次」「文本」）。
    values 是本地键的 dict（watch / expose_pv / expose_person / deal /
    item_click / item_expose，值可以是字符串也可以是数字；没认到的键别传）。
    目标行 = 表头行往下第「场次」行（第 1 场就是表头下面第一行）；
    写之前**核对该行的下播时间**跟 seg 对得上，对不上就不写 —— 表结构变了
    宁可空着，也不能把数填错行。列只在 AD 列之后按表头名找，只写真认到的格。

    返回 {"行":…, "场次":…, "写入":"AK5:AP5", "列":"…"}；
    表里没对上的行、或几个数全是坏值时返回 {}。写失败抛 FeishuError。
    '''

    client = FeishuClient(app_id, app_secret)
    sp = client.resolve_spreadsheet_token(url)
    sheets = client.list_sheets(sp)
    sheet = _pick_switch_sheet(sheets, sheet_name)
    if sheet is None:
        raise FeishuError('换播表里有多张工作表、又没说用哪一张，不知道该往哪写')
    rows = client.read_values(sp, sheet['id'], cell_range)
    if not rows:
        return {}
    hr = _find_switch_header(rows)
    if hr is None:
        return {}
    head = [_norm_header(h) for h in rows[hr] or []]
    ecol = _find_col(head, _SWITCH_END_HEADERS)
    if ecol is None:
        return {}
    try:
        n = int(seg.get('场次', 0))
    except (TypeError, ValueError):
        return {}
    want = hr + n
    if not n < 1:
        if hr < want:
            if not want < len(rows):
                return {}
                return {}
    got_end, _got_text = _time_of_cell(_cell(rows, want, ecol))
    want_end, _want_text = _time_of_cell(seg.get('文本'))
    if got_end is None or want_end is None or got_end != want_end:
        return {}
    cols = []
    for key, label, cands, is_rate in _SWITCH_FIELDS:
        wanted = [_norm_header(c) for c in cands]
        hit = None
        for i in range(_SWITCH_BLOCK_COL - 1, len(head)):
            if head[i] not in wanted:
                continue
            hit = i + 1
            break
        if hit is None:
            for w in wanted:
                for i in range(_SWITCH_BLOCK_COL - 1, len(head)):
                    if not head[i]:
                        continue
                    if w not in head[i]:
                        continue
                    hit = i + 1
                    break
                if hit is not None:
                    break
        if hit is not None:
            cols.append((key, label, hit, is_rate))
    if not cols:
        return {}
    cur = rows[want] if len(rows) > want else []
    groups = []
    for item in sorted(cols, key=(lambda c: c[2])):
        if groups and item[2] == groups[-1][-1][2] + 1:
            groups[-1].append(item)
        else:
            groups.append([item])
    written, spans = [], []
    for grp in groups:
        start, end = grp[0][2], grp[-1][2]
        out = [cur[c - 1] if len(cur) >= c else None for c in range(start, end + 1)]
        got = False
        for key, label, col, is_rate in grp:
            num = _rate(values.get(key)) if is_rate else _num(values.get(key))
            if num is not None:
                out[col - start] = num
                written.append(label)
                got = True
        if got:
            row_no = want + 1
            span = f'{_col_letter(start)}{row_no}:{_col_letter(end)}{row_no}'
            client.write_values(sp, f'{sheet['id']}!{span}', [out])
            spans.append(span)
    if not written:
        return {}
    return {'行': want + 1, '场次': n, '写入': '、'.join(spans), '列': '、'.join(written)}

if __name__ == '__main__':
    import sys
    if len(sys.argv) < 4:
        print('用法: python link_reader.py <app_id> <app_secret> <表格链接> [账号名]')
        raise SystemExit(2)
    _app_id, _app_secret, _url = sys.argv[1], sys.argv[2], sys.argv[3]
    _account = sys.argv[4] if len(sys.argv) > 4 else ''
    try:
        _cli = FeishuClient(_app_id, _app_secret)
        _token = _cli.resolve_spreadsheet_token(_url)
        _sheets = _cli.list_sheets(_token)
        print(f'连上了，表格里有 {len(_sheets)} 张工作表：')
        for _s in _sheets:
            print(f'  - {_s['title']}  （{_s['rows']}行 × {_s['cols']}列）')
        if _account:
            _hit = match_sheet(_sheets, _account)
            if _hit is None:
                print(f'\n账号「{_account}」没匹配上任何工作表')
                raise SystemExit(1)
            print(f'\n账号「{_account}」→ 工作表「{_hit['title']}」，前 8 行：')
            for _row in _cli.read_values(_token, _hit['id'], 'A1:Z8'):
                print('   ', _row)
    except FeishuError as _e:
        print('读失败：', _e.message)
        raise SystemExit(1)
