import json
import os
import re
import sqlite3
import threading
from pathlib import Path
from datetime import datetime
from config_manager import get_app_dir
from log_setup import get_logger
logger = get_logger('data_manager')
COLUMN_KEYS = ['collect_time', 'cost', 'coupon', 'subsidy', 'pay_amount', 'refund_rate']
COLUMN_NAMES = ['时间', '总消耗', '千川智能优惠卷', '平台补贴金额', '百应大屏GMV', '退货率']
EXCEL_HEADERS = ['日期', '时间', '总消耗', '千川智能优惠卷', '平台补贴金额', '百应大屏GMV', '退货率']
EXCEL_VALUE_KEYS = ['cost', 'coupon', 'subsidy', 'pay_amount', 'refund_rate']
_SHEET_BAD_CHARS = re.compile('[\\[\\]\\:\\*\\?\\/\\\\]')

def _safe_sheet_name(name):
    s = _SHEET_BAD_CHARS.sub('_', str(name or '').strip()) or '未命名'
    return s[:31]

def save_schedule_backup(account_name, rows, when=None):
    '''把飞书读回来的排班原样存一份到 app_data/排班/<日期>_<账号>.xlsx。

    每个账号每天一份，同一天再读就覆盖 —— 读回来的本来就是当天最新的排班。
    纯粹留档：存不下来不影响主流程，成功返回文件路径，失败返回 None。
    '''

    rows = [r for r in rows or [] if any((str(c or '').strip() for c in r))]
    if not rows:
        return
    from openpyxl import Workbook
    day = (when or datetime.now()).strftime('%Y-%m-%d')
    out_dir = get_app_dir() / '排班'
    path = out_dir / f'{day}_{_safe_sheet_name(account_name)}.xlsx'
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        wb = Workbook()
        ws = wb.active
        ws.title = day
        for r in rows:
            ws.append(['' if c is None else c for c in r])
    except Exception:
        return
    wb.save(str(path))
    return path

class ExcelLockedError(Exception):
    '''直播数据.xlsx 被 Excel/WPS 占用，这一行已暂存，等文件释放后会自动补写。'''

class DataManager:
    def __init__(self):
        self._db_path = get_app_dir() / 'data.db'
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self):
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        return sqlite3.connect(str(self._db_path))

    def _init_db(self):
        with self._lock:
            conn = self._connect()
        try:
            conn.execute('\n                    CREATE TABLE IF NOT EXISTS records (\n                        id INTEGER PRIMARY KEY AUTOINCREMENT,\n                        account_name TEXT,\n                        collect_time TEXT,\n                        cost TEXT,\n                        coupon TEXT,\n                        subsidy TEXT,\n                        refund_rate TEXT,\n                        pay_amount TEXT\n                    )\n                ')
            cols = [r[1] for r in conn.execute('PRAGMA table_info(records)').fetchall()]
            if 'shot_path' not in cols:
                conn.execute('ALTER TABLE records ADD COLUMN shot_path TEXT')
            conn.commit()
        finally:
            conn.close()

    def add_record(self, rec):
        with self._lock:
            conn = self._connect()
            try:
                conn.execute('INSERT INTO records\n                       (account_name, collect_time, cost, coupon, subsidy,\n                        refund_rate, pay_amount, shot_path)\n                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)', (rec.get('account_name', ''), rec.get('collect_time', ''), rec.get('cost', ''), rec.get('coupon', ''), rec.get('subsidy', ''), rec.get('refund_rate', ''), rec.get('pay_amount', ''), rec.get('shot_path', '')))
                conn.commit()
            finally:
                conn.close()
            return conn.execute('SELECT last_insert_rowid()').fetchone()[0]

    def update_record(self, rid, fields):
        if not fields:
            return
        sets = ', '.join((f'{k} = ?' for k in fields.keys()))
        vals = list(fields.values()) + [rid]
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(f'UPDATE records SET {sets} WHERE id = ?', vals)
                conn.commit()
            finally:
                conn.close()

    def _row_to_dict(self, row):
        if len(row) > 8:
            return {'id': row[0], 'account_name': row[1], 'collect_time': row[2], 'cost': row[3], 'coupon': row[4], 'subsidy': row[5], 'refund_rate': row[6], 'pay_amount': row[7], 'shot_path': row[8]}
        return {'id': None, 'account_name': None, 'collect_time': None, 'cost': None, 'coupon': None, 'subsidy': None, 'refund_rate': None, 'pay_amount': None, 'shot_path': ''}

    def get_all_records(self, account_name=None):
        with self._lock:
            conn = self._connect()
        try:
            if account_name:
                rows = conn.execute('SELECT * FROM records WHERE account_name = ? ORDER BY id DESC', (account_name,)).fetchall()
            else:
                rows = conn.execute('SELECT * FROM records ORDER BY id DESC').fetchall()
        finally:
            conn.close()
        return [self._row_to_dict(r) for r in rows]

    def get_latest_record(self, account_name):
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute('SELECT * FROM records WHERE account_name = ? ORDER BY id DESC LIMIT 1', (account_name,)).fetchone()
            finally:
                conn.close()
            return self._row_to_dict(row) if row else None

    def rename_account(self, old_name, new_name):
        '''账号改名时把历史记录一起改过去，不然表格里就查不到了。'''

        with self._lock:
            conn = self._connect()
            try:
                conn.execute('UPDATE records SET account_name = ? WHERE account_name = ?', (new_name, old_name))
                conn.commit()
            finally:
                conn.close()

    def clear_records_before(self, account_name, cutoff_text):
        '''删掉 collect_time 早于 cutoff_text 的记录，返回删除条数。

        account_name 为 None 时不分账号，全表按时间清（网页版每个投放账户
        一个桶，清历史时用户要的是"所有桶里 3 天前的都删掉"）。
        '''

        with self._lock:
            conn = self._connect()
            try:
                if account_name:
                    cur = conn.execute('DELETE FROM records WHERE account_name = ? AND collect_time < ?', (account_name, cutoff_text))
                else:
                    cur = conn.execute('DELETE FROM records WHERE collect_time < ?', (cutoff_text,))
                conn.commit()
            finally:
                conn.close()
            return cur.rowcount

    def clear_records(self, account_name=None):
        '''清除记录。给 account_name 只清该账号，给 None 清空全部。'''

        with self._lock:
            conn = self._connect()
            try:
                if account_name is None:
                    conn.execute('DELETE FROM records')
                    conn.execute("DELETE FROM sqlite_sequence WHERE name = 'records'")
                else:
                    conn.execute('DELETE FROM records WHERE account_name = ?', (account_name,))
                conn.commit()
            finally:
                conn.close()


class ExcelManager:
    '''把每次采集的结果写入 app_data/直播数据.xlsx。

    每个账号一个工作表，表头固定为：
    日期 / 时间 / 总消耗 / 千川智能优惠卷 / 平台补贴金额 / 百应大屏GMV / 退货率
    表里只放数，不再嵌截图 —— 截图文件照常存在 screenshots/，
    要用的时候点「复制大屏截图」直接粘到微信。
    '''

    SHOT_GAP = 6
    def __init__(self):
        self._path = get_app_dir() / '直播数据.xlsx'
        self._pending_path = get_app_dir() / 'excel_pending.json'
        self._lock = threading.Lock()

    @property
    def path(self):
        return self._path

    def rename_sheet(self, old_name, new_name):
        '''账号改名时把工作表一起改名，数据才不会留在旧名字下面。

        目标名字已被占用时不动（新采集会直接追加进那个同名工作表）。
        '''

        with self._lock:
            if not self._path.exists():
                return False
            from openpyxl import load_workbook
            old_sheet = _safe_sheet_name(old_name)
            new_sheet = _safe_sheet_name(new_name)
            if old_sheet == new_sheet:
                return False
            try:
                wb = load_workbook(str(self._path))
                if old_sheet not in wb.sheetnames:
                    return False
            except Exception as e:
                logger.debug('工作表改名失败 name=%s: %s', old_sheet, e)
                return False
            try:
                if new_sheet in wb.sheetnames:
                    return False
            except Exception as e:
                logger.debug('工作表改名失败 name=%s: %s', old_sheet, e)
                return False
            try:
                wb[old_sheet].title = new_sheet
                wb.save(str(self._path))
            except Exception as e:
                logger.debug('工作表改名失败 name=%s: %s', old_sheet, e)
                return False
        return True

    def clear_records(self, account_name=None):
        '''清空数据行（保留表头）。account_name 为 None 时整个表格文件删掉。'''

        with self._lock:
            if not self._path.exists():
                return
            if account_name is None:
                try:
                    self._path.unlink()
                except Exception as e:
                    logger.warning('删除 Excel 文件失败：%s', e)
                return
            from openpyxl import load_workbook
            name = _safe_sheet_name(account_name)
            try:
                wb = load_workbook(str(self._path))
            except Exception as e:
                logger.warning('读取 Excel 失败，清空未执行：%s', e)
                return
            targets = [n for n in (name, self.min15_sheet_name(account_name))
                 if n in wb.sheetnames]
            if not targets:
                return
            for target in targets:
                ws = wb[target]
                try:
                    pass
                except Exception:
                    ws._images = []
                try:
                    ws._images = [im for im in ws._images
                         if getattr(im.anchor._from, 'row', 0) < 1]
                except Exception:
                    ws._images = []
                rows = ws.max_row - 1
                if rows > 0:
                    ws.delete_rows(2, rows)
            try:
                wb.save(str(self._path))
            except Exception as e:
                logger.warning('清空 Excel 后保存失败：%s', e)

    def clear_records_before(self, account_name, cutoff_date):
        '''删掉 Excel 里日期早于 cutoff_date 的行（小时表 + 15分钟表）。'''

        from datetime import date, datetime
        with self._lock:
            if not self._path.exists():
                return 0
            from openpyxl import load_workbook
            try:
                wb = load_workbook(str(self._path))
            except Exception as e:
                logger.warning('读取 Excel 失败，按 0 行返回：%s', e)
                return 0
            if account_name:
                name = _safe_sheet_name(account_name)
                targets = [n for n in (name, self.min15_sheet_name(account_name))
                     if n in wb.sheetnames]
            else:
                targets = list(wb.sheetnames)
            removed = 0
            for target in targets:
                ws = wb[target]
                for row in range(ws.max_row, 1, -1):
                    value = ws.cell(row=row, column=1).value
                    day = None
                    if isinstance(value, datetime):
                        day = value.date()
                    elif isinstance(value, date):
                        day = value
                    elif value:
                        try:
                            day = datetime.strptime(str(value)[:10], '%Y-%m-%d').date()
                        except ValueError:
                            try:
                                day = datetime.strptime(str(value)[:10], '%Y/%m/%d').date()
                            except ValueError:
                                day = None
                    if day is None:
                        continue
                    if day < cutoff_date:
                        try:
                            pass
                        except Exception:
                            ws._images = []
                        try:
                            ws._images = [im for im in ws._images
                                 if getattr(im.anchor._from, 'row', 0) != row - 1]
                        except Exception:
                            ws._images = []
                        ws.delete_rows(row, 1)
                        removed += 1
                continue
            try:
                wb.save(str(self._path))
            except Exception as e:
                logger.warning('清理历史行后保存失败：%s', e)
            return removed
        try:
            pass
        except Exception:
            ws._images = []

    @staticmethod
    def _combine_shots(paths, max_width, max_height, gap):
        '''把多张截图纵向拼成一张，返回 PIL Image；没有可用图片时返回 None。

        按原图清晰度拼接（不再一律缩到 320px），只在拼完超过 Excel
        单行高度上限时才整体等比缩小 —— 缩得越小，Excel 里越看不清。
        '''

        from PIL import Image
        parts = []
        for p in paths or []:
            if not p or not Path(p).exists():
                continue
            try:
                im = Image.open(p).convert('RGB')
            except Exception:
                continue
            parts.append(im)
        if not parts:
            return
        target_w = min(max((im.width for im in parts)), max_width)
        scaled = []
        for im in parts:
            h = max(1, int(im.height * target_w / im.width))
            scaled.append(im.resize((target_w, h), Image.LANCZOS))
        total_h = sum((p.height for p in scaled)) + gap * (len(scaled) - 1)
        canvas = Image.new('RGB', (target_w, total_h), (255, 255, 255))
        y = 0
        for p in scaled:
            canvas.paste(p, (0, y))
            y += p.height + gap
        if canvas.height > max_height:
            ratio = max_height / canvas.height
            canvas = canvas.resize((max(1, int(canvas.width * ratio)), max_height), Image.LANCZOS)
        return canvas

    def _load_pending(self):
        try:
            with open(self._pending_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            if isinstance(data, list):
                return data
        except Exception as e:
            logger.warning('Excel 暂存队列读取失败，按空处理：%s', e)
        return []

    def _save_pending(self, items):
        try:
            if not items:
                if self._pending_path.exists():
                    self._pending_path.unlink()
                return
            self._pending_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self._pending_path, 'w', encoding='utf-8') as f:
                json.dump(items, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.warning('Excel 暂存队列写盘失败：%s', e)

    @property
    def pending_count(self):
        with self._lock:
            return len(self._load_pending())

    def flush_pending(self):
        '''把暂存的行补写进 Excel，返回补写成功的行数。'''

        with self._lock:
            return self._flush_pending_locked()

    def _flush_pending_locked(self):
        '''补写暂存行。调用前必须已持有 self._lock（Lock 不可重入）。'''

        items = self._load_pending()
        if not items:
            return 0
        done = 0
        while True:
            while items:
                item = items[0]
                try:
                    self._write_row(item.get('account', ''), item.get('time', ''), item.get('values') or {})
                except PermissionError:
                    break
                except Exception as e:
                    logger.warning('Excel 暂存行补写失败，已丢弃 account=%s: %s', item.get('account', ''), e)
                    items.pop(0)
                    continue
                items.pop(0)
                done += 1
            self._save_pending(items)
            return done

    def append_record(self, account_name, collect_time, values):
        '''写入一行。文件被占用时不丢数据：先暂存，并抛 ExcelLockedError。'''

        with self._lock:
            self._flush_pending_locked()
            try:
                pass
            except PermissionError:
                items = self._load_pending()
                items.append({'account': account_name, 'time': collect_time, 'values': dict(values or {})})
                self._save_pending(items)
                raise ExcelLockedError('直播数据.xlsx 正被 Excel/WPS 打开')
            return self._write_row(account_name, collect_time, values)

    def _write_row(self, account_name, collect_time, values):
        '''values: dict，键为 EXCEL_VALUE_KEYS。'''

        from openpyxl import Workbook, load_workbook
        from openpyxl.styles import (Font, Alignment, PatternFill)
        from openpyxl.utils import get_column_letter
        if self._path.exists():
            wb = load_workbook(str(self._path))
        else:
            wb = Workbook()
            wb.remove(wb.active)
        sheet_name = _safe_sheet_name(account_name)
        if sheet_name in wb.sheetnames:
            ws = wb[sheet_name]
        else:
            ws = wb.create_sheet(sheet_name)
        heads_now = [ws.cell(row=1, column=c).value for c in range(1, len(EXCEL_HEADERS) + 1)]
        if heads_now != EXCEL_HEADERS:
            for col, head in enumerate(EXCEL_HEADERS, start=1):
                cell = ws.cell(row=1, column=col, value=head)
                cell.font = Font(bold=True, color='FFFFFF')
                cell.fill = PatternFill('solid', fgColor='2F5FE0')
                cell.alignment = Alignment(horizontal='center', vertical='center')
            widths = [12, 10, 14, 18, 16, 16, 10]
            for col, w in enumerate(widths, start=1):
                ws.column_dimensions[get_column_letter(col)].width = w
            ws.row_dimensions[1].height = 22
            ws.freeze_panes = 'A2'
            for col in range(len(EXCEL_HEADERS) + 1, ws.max_column + 1):
                ws.cell(row=1, column=col).value = None
            try:
                pass
            except Exception:
                ws._images = []
            try:
                ws._images = [im for im in ws._images
                     if getattr(im.anchor._from, 'row', 0) < 1]
            except Exception:
                ws._images = []
        row = ws.max_row + 1
        date_str = collect_time[:10] if len(collect_time) >= 10 else collect_time
        time_str = collect_time[11:] if len(collect_time) >= 19 else ''
        ws.cell(row=row, column=1, value=date_str)
        ws.cell(row=row, column=2, value=time_str)
        for idx, key in enumerate(EXCEL_VALUE_KEYS, start=3):
            cell = ws.cell(row=row, column=idx, value=str(values.get(key, '')))
            cell.alignment = Alignment(horizontal='center', vertical='center')
        for col in range(1, len(EXCEL_HEADERS) + 1):
            ws.cell(row=row, column=col).alignment = Alignment(horizontal='center', vertical='center')
        self._path.parent.mkdir(parents=True, exist_ok=True)
        wb.save(str(self._path))
        return row

    MIN15_HEADERS = ['日期', '时间', '时间区间', '5分钟消耗', '小时消耗', '综合ROI', '截图']
    MIN15_SHEET_SUFFIX = '·15分钟'
    MIN15_SCALE = 12
    MIN15_COL_SHOT = 7
    MIN15_MAX_SHOT_WIDTH = 1400
    MIN15_MAX_SHOT_HEIGHT = 540
    @staticmethod
    def _to_float(v):
        try:
            return float(str(v).replace(',', '').replace('%', '').strip())
        except Exception:
            return

    def min15_sheet_name(self, account_name):
        return _safe_sheet_name(f'{account_name}{self.MIN15_SHEET_SUFFIX}')[:31]

    def append_15min(self, account_name, collect_time, cost_5min, roi_5min, time_range='', shot_path=None):
        '''每15分钟记一行：5分钟消耗 × 12 = 小时消耗。

        写在同一个 直播数据.xlsx 里的「<账号>·15分钟」工作表，跟小时表分开。
        写不进去（文件被占用）时抛 PermissionError，由调用方处理。
        '''

        import tempfile
        from openpyxl import Workbook, load_workbook
        from openpyxl.drawing.image import Image as XLImage
        from openpyxl.styles import (Font, Alignment, PatternFill)
        from openpyxl.utils import get_column_letter
        c5 = self._to_float(cost_5min)
        if c5 is None:
            return
        hourly = c5 * self.MIN15_SCALE
        sheet_name = self.min15_sheet_name(account_name)
        with self._lock:
            if self._path.exists():
                wb = load_workbook(str(self._path))
            else:
                wb = Workbook()
                wb.remove(wb.active)
            if sheet_name in wb.sheetnames:
                ws = wb[sheet_name]
            else:
                ws = wb.create_sheet(sheet_name)
            self._ensure_min15_header(ws)
            row = ws.max_row + 1
            date_str = collect_time[:10] if len(collect_time) >= 10 else collect_time
            time_str = collect_time[11:16] if len(collect_time) >= 16 else ''
            ws.cell(row=row, column=1, value=date_str)
            ws.cell(row=row, column=2, value=time_str)
            ws.cell(row=row, column=3, value=time_range or '')
            ws.cell(row=row, column=4, value=round(c5, 2))
            ws.cell(row=row, column=5, value=round(hourly, 2))
            ws.cell(row=row, column=6, value=roi_5min or '')
            for col in range(1, len(self.MIN15_HEADERS) + 1):
                ws.cell(row=row, column=col).alignment = Alignment(horizontal='center', vertical='center')
            shot_tmp = None
            try:
                combined = self._combine_shots([shot_path], self.MIN15_MAX_SHOT_WIDTH, self.MIN15_MAX_SHOT_HEIGHT, self.SHOT_GAP)
                if combined is not None:
                    fd, shot_tmp = tempfile.mkstemp(suffix='.png', prefix='shot15_')
                    os.close(fd)
                    combined.save(shot_tmp, 'PNG')
                    ws.add_image(XLImage(shot_tmp), f'{get_column_letter(self.MIN15_COL_SHOT)}{row}')
                    ws.row_dimensions[row].height = min(409.0, max(60, combined.height * 0.75))
                else:
                    ws.row_dimensions[row].height = 20
            except Exception as e:
                logger.debug('15分钟表截图拼接失败，本行只留数值：%s', e)
                ws.row_dimensions[row].height = 20
            self._path.parent.mkdir(parents=True, exist_ok=True)
            try:
                wb.save(str(self._path))
            finally:
                if shot_tmp:
                    try:
                        os.remove(shot_tmp)
                    except Exception:
                        pass
            return

    def latest_15min(self, account_name):
        '''15分钟表里最新那一行，用来给汇报文本提供"小时流速"。

        返回 {"time", "range", "cost5", "hourly", "roi"}；还没采过返回 None。
        '''

        from openpyxl import load_workbook
        sheet_name = self.min15_sheet_name(account_name)
        with self._lock:
            if not self._path.exists():
                return
            try:
                wb = load_workbook(str(self._path))
            except Exception:
                return
            if sheet_name not in wb.sheetnames:
                return
            ws = wb[sheet_name]
            last = None
            for r in range(2, ws.max_row + 1):
                if self._to_float(ws.cell(row=r, column=4).value) is not None:
                    last = r
            if last is None:
                return
            return {'time': ws.cell(row=last, column=2).value or '', 'range': ws.cell(row=last, column=3).value or '', 'cost5': self._to_float(ws.cell(row=last, column=4).value), 'hourly': self._to_float(ws.cell(row=last, column=5).value), 'roi': ws.cell(row=last, column=6).value or ''}

    def _ensure_min15_header(self, ws):
        '''表头不对（老版本少两列）就重写一遍，并把已有数据往后挪。'''

        from openpyxl.styles import (Font, Alignment, PatternFill)
        from openpyxl.utils import get_column_letter
        want = self.MIN15_HEADERS
        cur = [ws.cell(row=1, column=i + 1).value for i in range(len(want))]
        if ws.max_row >= 1 and cur == want:
            return
        old = [ws.cell(row=1, column=i + 1).value for i in range(5)]
        if old == ['日期', '时间', '5分钟消耗', '小时消耗', '综合ROI']:
            for r in range(ws.max_row, 1, -1):
                for c in range(5, 2, -1):
                    ws.cell(row=r, column=c + 1).value = ws.cell(row=r, column=c).value
                    ws.cell(row=r, column=c).value = None
        for col, head in enumerate(want, start=1):
            cell = ws.cell(row=1, column=col, value=head)
            cell.font = Font(bold=True, color='FFFFFF')
            cell.fill = PatternFill('solid', fgColor='2F5FE0')
            cell.alignment = Alignment(horizontal='center', vertical='center')
        for col, w in enumerate([12, 10, 20, 14, 14, 12, 48], start=1):
            ws.column_dimensions[get_column_letter(col)].width = w
        ws.row_dimensions[1].height = 22
        ws.freeze_panes = 'A2'


CHROME_LIGHT = 170
CHROME_DARK = 110
CHROME_LIGHT_RATIO = 0.5
CHROME_DARK_RATIO = 0.75
CHROME_HOLD = 6
CHROME_MAX_SCAN = 0.3
CHROME_MIN_CUT = 0.02

def crop_browser_chrome(img):
    '''裁掉浏览器工具栏，只留大屏页面。认不出来就原样返回。

    宁可不裁（图里多一条工具栏），也绝不能裁错（把页面顶部切掉半截），
    所以找不到一个靠谱的分界时一律不动。
    '''

    w, h = img.size
    if w < 40 or h < 80:
        return img
    px = img.convert('L').load()
    step = max(1, w // 200)
    cols = list(range(0, w, step))
    def row_ratios(y):
        vals = [px[x, y] for x in cols]
        n = len(vals)
        light = sum((1 for v in vals if v > CHROME_LIGHT)) / n
        dark = sum((1 for v in vals if v < CHROME_DARK)) / n
        return light, dark

    limit = int(h * CHROME_MAX_SCAN)
    top = None
    for y in range(0, limit, 2):
        light, dark = row_ratios(y)
        if not light >= CHROME_LIGHT_RATIO:
            continue
        if not light >= dark:
            continue
        top = y
        break
    if top is None:
        return img
    for y in range(top + 2, limit, 2):
        if row_ratios(y)[1] < CHROME_DARK_RATIO:
            continue
        hold_ok = all((y + k * 2 >= h or row_ratios(y + k * 2)[1] >= CHROME_DARK_RATIO for k in range(1, CHROME_HOLD + 1)))
        if not hold_ok or y < h * CHROME_MIN_CUT:
            continue
        return img.crop((0, y, w, h))
    return img

BAND_COLORS = [(47, 95, 224), (232, 122, 34), (56, 160, 92), (176, 62, 148), (200, 52, 62), (26, 148, 168), (128, 92, 200), (150, 118, 20)]

def band_color_for(index):
    '''账号在列表里的第几个，就用第几个颜色（超出就绕回来）。'''

    try:
        i = int(index)
    except (TypeError, ValueError):
        i = 0
    return BAND_COLORS[i % len(BAND_COLORS)]

def _safe_file_part(name):
    s = str(name or '').strip()
    for ch in '\\/:*?"<>|':
        s = s.replace(ch, '_')
    return s or '未命名'

def export_shots_for_clipboard(shots, out_dir, account='', stamp='', crop_chrome=True):
    '''把大屏截图裁掉浏览器工具栏后各存一张，返回 [(标签, 落盘路径), ...]。

    复制到剪贴板走的是"文件"方式（一次能带多张），所以得先把图落成文件。
    目录里旧的那几张先清掉，攒着只会占地方。

    account：只用来给文件名加个前缀（"甲_千川_20261008_163600.png"），
    图片内容一个字都不加 —— 之前在图底部加过一条账号色带，用户看过之后
    要求去掉，图保持原样。
    stamp：这次采集的批次号（截图文件名里那串时间戳）。给了就用它当文件名，
    复制出去的和截图文件夹里的那一批对得上号。
    crop_chrome：大屏整窗图要裁掉浏览器工具栏（默认裁）；已经裁好的小图
    （比如 5 分钟提示框那张）传 False。
    '''

    from PIL import Image
    out_dir.mkdir(parents=True, exist_ok=True)
    for old in out_dir.glob('*.png'):
        try:
            old.unlink()
        except OSError:
            continue
    stamp = stamp or datetime.now().strftime('%Y%m%d_%H%M%S')
    prefix = _safe_file_part(account) + '_' if account else ''
    saved = []
    for tag, src in shots:
        target = out_dir / f'{prefix}{tag}_{stamp}.png'
        try:
            with Image.open(src) as im:
                out = crop_browser_chrome(im) if crop_chrome else im
                out = out.convert('RGB')
                out.save(str(target), 'PNG')
        except Exception as e:
            logger.debug('截图落盘失败 tag=%s: %s', tag, e)
            continue
        saved.append((tag, target))
    return saved

def format_report_line(metrics, hourly=None):
    '''微信里要复制的那串：11K小时2.01单人2.10。

    格式是用户定的：{小时消耗}小时{单小时Roi}单人{单人总roi}。
    hourly: 提示框算出来的小时流速（5分钟消耗 × 12）。给了就用它当"X小时" ——
    飞书表里的分时消耗是"这个时段一共花了多少"，跟用户要的"现在每小时烧多少"
    不是一回事。两个 ROI 从飞书表读（见 link_reader.read_report_roi），
    读不到就是 None，显示成 --。
    '''

    metrics = metrics or {}
    if not metrics and hourly is None:
        return '数据不足，先采集一轮'
    f = hourly if hourly is not None else metrics.get('分时消耗')
    h = metrics.get('单小时Roi')
    i = metrics.get('单人总roi')
    if f is None:
        cost_txt = '--'
    elif f >= 1000:
        cost_txt = f'{f / 1000:.1f}K'
    else:
        cost_txt = f'{f:.0f}'
    def roi(v):
        if v is None:
            return '--'
        return f'{v:.2f}'

    return f'{cost_txt}小时{roi(h)}单人{roi(i)}'

