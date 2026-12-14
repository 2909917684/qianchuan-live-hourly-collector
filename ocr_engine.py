import re
import threading
from PIL import Image, ImageEnhance
from log_setup import get_logger
logger = get_logger('ocr_engine')
_LOAD_ERROR = None
try:
    from rapidocr_onnxruntime import RapidOCR
    _HAS_RAPIDOCR = True
except Exception as e:
    _HAS_RAPIDOCR = False
    _LOAD_ERROR = f'{type(e).__name__}: {e}'

def is_available():
    '''OCR 引擎能不能用。不能用时 recognize_* 会一路返回「识别异常」。'''

    return _HAS_RAPIDOCR

def load_error():
    '''引擎加载失败的原因；加载成功返回 None。'''

    return _LOAD_ERROR

CHAR_REPLACEMENTS = {'O': '0', 'o': '0', 'D': '0', 'l': '1', 'I': '1', '|': '1', 'S': '5', 's': '5', 'B': '8', 'Z': '2', 'G': '6', 'Q': '0', 'U': '0'}
_SEPARATORS = (',', '，', ' ', ' ', '　', "'", '_')
MIN_SIDE = 736

def _pad_to_min(pil_img, min_side=MIN_SIDE):
    '''把图片补白到短边不小于 min_side，返回 (补白后的图, x偏移, y偏移)。

    补白而不是缩放：缩放会改变文字大小，补白保持原比例。
    '''

    try:
        w, h = pil_img.size
        if w >= min_side and h >= min_side:
            return pil_img, 0, 0
        big_w, big_h = max(w, min_side), max(h, min_side)
        bg = pil_img.resize((1, 1), Image.BILINEAR).getpixel((0, 0))
        canvas = Image.new('RGB', (big_w, big_h), bg)
        off_x, off_y = (big_w - w) // 2, (big_h - h) // 2
        canvas.paste(pil_img, (off_x, off_y))
        return canvas, off_x, off_y
    except Exception:
        return pil_img, 0, 0

def _preprocess(pil_img):
    '''轻度增强。

    注意：这里不做缩放，也不转灰度。
    - 缩放会让 RapidOCR 返回的文本框坐标与传入图片尺寸不一致，导致"就近取数"错位；
    - 转灰度会丢掉彩色数字（千川/罗盘的数字常带颜色）的对比信息。
    '''

    try:
        img = pil_img.convert('RGB')
        img = ImageEnhance.Contrast(img).enhance(1.6)
        img = ImageEnhance.Sharpness(img).enhance(1.5)
        return img
    except Exception:
        return pil_img

def _fix_confusables(s):
    '''把易混字符（O/l/S/B...）纠正成数字。

    只在它紧邻数字或小数点时才纠正，避免把标签里的字母也改成数字，
    例如 "GPM(元) 3,632.47" 里的 G 不能被改成 6。
    '''

    chars = list(s)
    n = len(chars)
    for i, ch in enumerate(chars):
        if ch not in CHAR_REPLACEMENTS:
            continue
        prev_ch = chars[i - 1] if i > 0 else ''
        next_ch = chars[i + 1] if i + 1 < n else ''
        if prev_ch.isdigit() or next_ch.isdigit() or prev_ch == '.' or next_ch == '.':
            chars[i] = CHAR_REPLACEMENTS[ch]
    return ''.join(chars)

def _extract_from_line(line):
    if not line:
        return
    if len(re.findall('[￥¥$]', line)) >= 2:
        return
    has_pct = '%' in line
    s = line.replace('%', '')
    s = _fix_confusables(s)
    s = re.sub('(?<=\\d)\\.(?=\\d{3}[,.])', '', s)
    for sep in _SEPARATORS:
        s = s.replace(sep, '')
    pattern = '\\d+\\.?\\d*'
    matches = [m for m in re.findall(pattern, s) if m if m != '.']
    if not matches:
        alt = ''.join((CHAR_REPLACEMENTS.get(c, c) for c in s))
        matches = [m for m in re.findall(pattern, alt) if m if m != '.']
        if not matches:
            return
    if len(matches) > 1:
        return
    best = ''.join(matches)
    best = best.strip('.')
    if not best:
        return
    if best.count('.') > 1:
        idx = best.rfind('.')
        best = best[:idx].replace('.', '') + best[idx:]
    if has_pct:
        return best + '%'
    m = re.search('\\d\\s*([万亿])', s)
    if m:
        return best + m.group(1)
    return best

def clean_value_text(text):
    '''把单个 OCR 框里的原文洗成干净的数（保留末尾的 % 或万/亿）。

    走"复用整块 OCR 结果"那条路时要过一遍：框里存的是原文，可能带货币
    符号和千分位（实测 ￥632,756.67、602,711.93），不洗就原样进表了。
    '''

    return _extract_from_line(text)

def _extract_number(text):
    '''从文本里还原出数字。

    - 先去掉千分位分隔符再合并数字片段："35,850.37" -> "35850.37"
    - 多行时（OCR 把标签和数字拆成多段）取数字位数最多的那一行
    '''

    if not text:
        return
    best = None
    best_score = -1
    for line in str(text).split('\n'):
        val = _extract_from_line(line)
        if val is not None:
            score = len(re.sub('[万亿%]', '', val).replace('.', ''))
            if score > best_score:
                best, best_score = val, score
    return best

class OcrEngine:
    def __init__(self):
        self._lock = threading.Lock()
        self._engine = None

    def is_available(self):
        '''引擎能不能用。不能用时 recognize_* 一路返回「识别异常」。'''

        return _HAS_RAPIDOCR

    def load_error(self):
        '''加载失败的原因，成功返回 None。'''

        return _LOAD_ERROR

    def _ensure_engine(self):
        if self._engine is None and _HAS_RAPIDOCR:
            try:
                self._engine = RapidOCR()
            except Exception as e:
                logger.error('OCR 引擎初始化失败：%s: %s', type(e).__name__, e)
            return self._engine
        return self._engine

    def warmup(self):
        with self._lock:
            self._ensure_engine()

    def recognize_text(self, pil_img):
        '''识别图里所有文字，拼成一行返回。

        数字取数走 recognize_number（只关心一个数），这个用来读
        提示框上「17:15:00 ~ 17:19:59」这种带冒号的文本。
        '''

        with self._lock:
            if not _HAS_RAPIDOCR:
                return ''
            engine = self._ensure_engine()
            if engine is None:
                return ''
            try:
                processed = _preprocess(pil_img)
                processed, _, _ = _pad_to_min(processed)
                result, _ = engine(processed)
            except Exception:
                return ''
            if not result:
                return ''
            parts = []
            for item in result:
                try:
                    text = item[1]
                except (IndexError, TypeError):
                    continue
                if text:
                    parts.append(str(text))
            return ' '.join(parts)

    def recognize_boxes(self, pil_img, detail=False):
        '''识别图里所有文字，连同它们在原图中的中心坐标一起返回。

        返回 [(text, cx, cy), ...]。坐标已经换算回传入图片的坐标系
        （减掉补白偏移），可以直接和截图坐标对上。

        detail=True 时每个框多带左右边界，返回
        [(text, cx, cy, left, right), ...]。标签定位要用它：OCR 有时把相邻
        好几张卡的数字粘成一个很宽的框，光看中心会被当成"离标签太远"而丢掉，
        有了左右边界才能判断"本格的数就在这个框里"。
        '''

        with self._lock:
            if not _HAS_RAPIDOCR:
                return []
            engine = self._ensure_engine()
            if engine is None:
                return []
            try:
                processed = _preprocess(pil_img)
                processed, off_x, off_y = _pad_to_min(processed)
                result, _ = engine(processed)
            except Exception:
                return []
            out = []
            for item in result or []:
                try:
                    box, text = item[0], item[1]
                except (IndexError, TypeError):
                    continue
                if text:
                    try:
                        pass
                    except Exception:
                        continue
                    try:
                        xs = [float(p[0]) for p in box]
                    except Exception:
                        continue
                    try:
                        ys = [float(p[1]) for p in box]
                        cx = sum(xs) / len(xs) - off_x
                        cy = sum(ys) / len(ys) - off_y
                        left = min(xs) - off_x
                        right = max(xs) - off_x
                    except Exception:
                        continue
                    if detail:
                        out.append((str(text), cx, cy, left, right))
                    else:
                        out.append((str(text), cx, cy))
            return out

    def recognize_boxes_quad(self, pil_img):
        '''同 recognize_boxes(detail=True)，但额外带上下边界。

        返回 [(text, cx, cy, left, right, top, bottom), ...]。
        提示框裁图要按文字的上下边界算外框，detail 两个值不够用。
        '''

        with self._lock:
            if not _HAS_RAPIDOCR:
                return []
            engine = self._ensure_engine()
            if engine is None:
                return []
            try:
                processed = _preprocess(pil_img)
                processed, off_x, off_y = _pad_to_min(processed)
                result, _ = engine(processed)
            except Exception:
                return []
            out = []
            for item in result or []:
                try:
                    box, text = item[0], item[1]
                except (IndexError, TypeError):
                    continue
                if text:
                    try:
                        pass
                    except Exception:
                        continue
                    try:
                        xs = [float(p[0]) for p in box]
                    except Exception:
                        continue
                    try:
                        ys = [float(p[1]) for p in box]
                        cx = sum(xs) / len(xs) - off_x
                        cy = sum(ys) / len(ys) - off_y
                        left = min(xs) - off_x
                        right = max(xs) - off_x
                        top = min(ys) - off_y
                        bottom = max(ys) - off_y
                    except Exception:
                        continue
                    out.append((str(text), cx, cy, left, right, top, bottom))
            return out

    def recognize_number(self, pil_img, center=None):
        '''识别 pil_img 里的数字。

        center: 可选，目标点在 pil_img 中的坐标 (x, y)。
                给了 center 时优先取"离目标点最近且含数字"的文本框，
                避免放大截取范围后把旁边那一列的数字也读进来。
        '''

        with self._lock:
            if not _HAS_RAPIDOCR:
                return ('识别异常', False)
            engine = self._ensure_engine()
            if engine is None:
                return ('识别异常', False)
            try:
                processed = _preprocess(pil_img)
                processed, off_x, off_y = _pad_to_min(processed)
                if center is not None:
                    center = center[0] + off_x, center[1] + off_y
                result, _ = engine(processed)
            except Exception:
                return ('识别异常', False)
            if not result:
                return ('识别异常', False)
            items = []
            for item in result:
                try:
                    box, text = item[0], item[1]
                except (IndexError, TypeError):
                    continue
                if text:
                    items.append((box, text))
            if not items:
                return ('识别异常', False)
            candidates = []
            for box, text in items:
                if re.search('\\d', text):
                    dist = 0.0
                    if center is not None:
                        try:
                            pass
                        except Exception:
                            dist = 0.0
                        try:
                            xs = [float(p[0]) for p in box]
                        except Exception:
                            dist = 0.0
                        try:
                            ys = [float(p[1]) for p in box]
                            cx, cy = sum(xs) / len(xs), sum(ys) / len(ys)
                            dist = (cx - center[0]) ** 2 + (cy - center[1]) ** 2
                        except Exception:
                            dist = 0.0
                    candidates.append((dist, text))
            if candidates:
                candidates.sort(key=(lambda t: t[0]))
                num = _extract_number(candidates[0][1])
                if num is not None:
                    return num, True
            num = _extract_number('\n'.join((t for _, t in items)))
            if num is None:
                return ('识别异常', False)
            return num, True


