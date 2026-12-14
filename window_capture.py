'''
窗口截图模块
支持多种截图方式自动降级：PrintWindow -> BitBlt
解决现代Chrome/Edge GPU加速导致PrintWindow返回空白的问题。
'''

import ctypes
import ctypes.wintypes as wintypes
import time
from PIL import (Image, ImageChops, ImageStat)
PW_RENDERFULLCONTENT = 2
SW_RESTORE = 9
SW_SHOW = 5
SW_NOACTIVATE = 4
GW_OWNER = 4
WS_MINIMIZE = 536870912
SRCCOPY = 13369376
HALFTONE = 4
DIB_RGB_COLORS = 0
VK_F5 = 116
VK_CONTROL = 17
VK_R = 82
KEYEVENTF_KEYUP = 2
KEYEVENTF_SCANCODE = 8
MOUSEEVENTF_LEFTDOWN = 2
MOUSEEVENTF_LEFTUP = 4
MOUSEEVENTF_WHEEL = 2048
WHEEL_DELTA = 120
VK_MENU = 18
VK_HOME = 36
VK_NEXT = 34
VK_PRIOR = 33
VK_0 = 48
VK_OEM_MINUS = 189
WM_KEYDOWN = 256
WM_KEYUP = 257
RELOAD_MOVE = 5.0
RELOAD_QUIET = 1.0
THUMB_SIZE = (240, 135)
RELOAD_STEP = 0.15
user32 = ctypes.windll.user32
gdi32 = ctypes.windll.gdi32
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
BROWSER_CLASSES = {'Puffin', 'Firefox', 'OperaWindowClass', 'Chrome_WidgetWin_0', 'Chrome_WidgetWin_1', 'Chrome_WidgetWin_2', 'MozillaWindowClass'}

def _get_window_class(hwnd):
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return buf.value

def _get_window_title(hwnd):
    length = user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ''
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value.strip()

def list_windows():
    results = []
    seen = set()
    @ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    def enum_callback(hwnd, lparam):
        if not user32.IsWindow(hwnd):
            return True
        title = _get_window_title(hwnd)
        cls = _get_window_class(hwnd)
        visible = user32.IsWindowVisible(hwnd)
        rect = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        width = rect.right - rect.left
        height = rect.bottom - rect.top
        is_browser = cls in BROWSER_CLASSES
        include = False
        if visible and title and len(title) >= 2 and width > 200 and height > 200:
            include = True
        elif is_browser and width > 400 and height > 300:
            include = True
        if include and hwnd not in seen:
            seen.add(hwnd)
            tag = '[已最小化] ' if not visible else ''
            display_title = f'{tag}{title}' if title else f'{tag}({cls})'
            results.append((hwnd, display_title))
        return True

    user32.EnumWindows(enum_callback, 0)
    results.sort(key=(lambda x: (x[1].startswith('[已最小化]'), x[1])))
    return results

def get_window_rect(hwnd):
    rect = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    return rect

def _ensure_window_visible(hwnd):
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
        time.sleep(0.35)
    elif not user32.IsWindowVisible(hwnd):
        user32.ShowWindow(hwnd, SW_SHOW)
        time.sleep(0.25)
    user32.SetForegroundWindow(hwnd)
    time.sleep(0.15)

def capture_window_printwindow(hwnd):
    rect = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    width = rect.right - rect.left
    height = rect.bottom - rect.top
    if width <= 0 or height <= 0:
        return
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
        time.sleep(0.4)
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        width = rect.right - rect.left
        height = rect.bottom - rect.top
        if width <= 0 or height <= 0:
            return
    hdc_window = user32.GetWindowDC(hwnd)
    hdc_mem = gdi32.CreateCompatibleDC(hdc_window)
    hbmp = gdi32.CreateCompatibleBitmap(hdc_window, width, height)
    hOld = gdi32.SelectObject(hdc_mem, hbmp)
    result = user32.PrintWindow(hwnd, hdc_mem, PW_RENDERFULLCONTENT)
    gdi32.SelectObject(hdc_mem, hOld)
    if not result:
        gdi32.DeleteObject(hbmp)
        gdi32.DeleteDC(hdc_mem)
        user32.ReleaseDC(hwnd, hdc_window)
        return
    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [('biSize', wintypes.DWORD), ('biWidth', wintypes.LONG), ('biHeight', wintypes.LONG), ('biPlanes', wintypes.WORD), ('biBitCount', wintypes.WORD), ('biCompression', wintypes.DWORD), ('biSizeImage', wintypes.DWORD), ('biXPelsPerMeter', wintypes.LONG), ('biYPelsPerMeter', wintypes.LONG), ('biClrUsed', wintypes.DWORD), ('biClrImportant', wintypes.DWORD)]

    bmi = BITMAPINFOHEADER()
    bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bmi.biWidth = width
    bmi.biHeight = -height
    bmi.biPlanes = 1
    bmi.biBitCount = 32
    bmi.biCompression = 0
    buf_size = width * height * 4
    pixel_buf = (ctypes.c_ubyte * buf_size)()
    gdi32.GetDIBits(hdc_mem, hbmp, 0, height, pixel_buf, ctypes.byref(bmi), DIB_RGB_COLORS)
    gdi32.DeleteObject(hbmp)
    gdi32.DeleteDC(hdc_mem)
    user32.ReleaseDC(hwnd, hdc_window)
    img = Image.frombuffer('RGBA', (width, height), pixel_buf, 'raw', 'BGRA', 0, 1)
    return img.convert('RGB')

def capture_window_bitblt(hwnd):
    rect = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    width = rect.right - rect.left
    height = rect.bottom - rect.top
    if width <= 0 or height <= 0:
        return
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
        time.sleep(0.4)
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        width = rect.right - rect.left
        height = rect.bottom - rect.top
        if width <= 0 or height <= 0:
            return
    hdc_screen = user32.GetDC(0)
    hdc_mem = gdi32.CreateCompatibleDC(hdc_screen)
    hbmp = gdi32.CreateCompatibleBitmap(hdc_screen, width, height)
    hOld = gdi32.SelectObject(hdc_mem, hbmp)
    result = gdi32.BitBlt(hdc_mem, 0, 0, width, height, hdc_screen, rect.left, rect.top, SRCCOPY)
    gdi32.SelectObject(hdc_mem, hOld)
    if not result:
        gdi32.DeleteObject(hbmp)
        gdi32.DeleteDC(hdc_mem)
        user32.ReleaseDC(0, hdc_screen)
        return
    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [('biSize', wintypes.DWORD), ('biWidth', wintypes.LONG), ('biHeight', wintypes.LONG), ('biPlanes', wintypes.WORD), ('biBitCount', wintypes.WORD), ('biCompression', wintypes.DWORD), ('biSizeImage', wintypes.DWORD), ('biXPelsPerMeter', wintypes.LONG), ('biYPelsPerMeter', wintypes.LONG), ('biClrUsed', wintypes.DWORD), ('biClrImportant', wintypes.DWORD)]

    bmi = BITMAPINFOHEADER()
    bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bmi.biWidth = width
    bmi.biHeight = -height
    bmi.biPlanes = 1
    bmi.biBitCount = 32
    bmi.biCompression = 0
    buf_size = width * height * 4
    pixel_buf = (ctypes.c_ubyte * buf_size)()
    gdi32.GetDIBits(hdc_mem, hbmp, 0, height, pixel_buf, ctypes.byref(bmi), DIB_RGB_COLORS)
    gdi32.DeleteObject(hbmp)
    gdi32.DeleteDC(hdc_mem)
    user32.ReleaseDC(0, hdc_screen)
    img = Image.frombuffer('RGBA', (width, height), pixel_buf, 'raw', 'BGRA', 0, 1)
    return img.convert('RGB')

def is_blank_image(img):
    if img is None:
        return True
    w, h = img.size
    if w < 10 or h < 10:
        return True
    try:
        pixels = img.load()
        total = min(w * h, 1000)
        sample_step = max(1, int(w * h / total))
        colors = set()
        count = 0
        for y in range(0, h, 10):
            for x in range(0, w, 10):
                colors.add(pixels[x, y])
                count += 1
                if count > 500:
                    break
            if count > 500:
                break
        if len(colors) <= 2:
            return True
    except Exception:
        pass
    return False

def capture_window(hwnd):
    '''
    智能截图：依次尝试 PrintWindow -> BitBlt
    截图前自动还原最小化窗口并等待渲染完成
    '''

    _ensure_window_visible(hwnd)
    img = capture_window_printwindow(hwnd)
    if img and not is_blank_image(img):
        return img
    img2 = capture_window_bitblt(hwnd)
    if img2 and not is_blank_image(img2):
        return img2
    return img or img2

def bring_to_front(hwnd):
    '''把窗口切到前台，并确认真的切过去了。

    F5 是发给"当前前台窗口"的，切不过去就会刷到别的窗口头上，
    所以这里必须确认结果 —— 返回 False 就别往下采，否则刷错窗口、截错画面。

    Windows 不允许后台进程直接抢焦点（SetForegroundWindow 会被前台锁定挡下来），
    但"先敲一下 ALT 再切"是系统允许的做法，用这个绕过去。
    '''

    if not hwnd or not user32.IsWindow(hwnd):
        return False
    try:
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)
            time.sleep(0.35)
        elif not user32.IsWindowVisible(hwnd):
            user32.ShowWindow(hwnd, SW_SHOW)
            time.sleep(0.25)
        if user32.GetForegroundWindow() == hwnd:
            return True
        user32.SetForegroundWindow(hwnd)
        time.sleep(0.15)
        if user32.GetForegroundWindow() == hwnd:
            return True
        user32.keybd_event(VK_MENU, 0, 0, 0)
        user32.SetForegroundWindow(hwnd)
        user32.keybd_event(VK_MENU, 0, KEYEVENTF_KEYUP, 0)
        time.sleep(0.2)
        return user32.GetForegroundWindow() == hwnd
    except Exception:
        return False

def refresh_window(hwnd, wait=3.5, click_pt=None):
    '''截图前先刷新页面：切到前台 → 按 F5 → **确认页面真的重载了**。

    千川/罗盘这类看板不刷新就会一直读到旧数字。但"把 F5 发出去"和
    "页面真的刷上了"是两回事：窗口刚激活还没接上键盘、焦点不在网页上、
    被前台锁定挡住，F5 都会石沉大海 —— 以前这里察觉不到，
    于是截回来一张跟上次一模一样的旧图，还当成新数据记进表里。

    所以现在按完 F5 要盯着画面看有没有"重载时那一闪"，没闪就换个办法再来：
    F5 → Ctrl+R → 直接把 F5 投给窗口 → 点浏览器工具栏上的刷新按钮。
    四次都没闪才算失败。

    click_pt 是刷新按钮在窗口截图里的坐标（用户定点时标的），没定过就传 None，
    这一招直接跳过。

    返回 (刷成功没, 没成功的原因)。
    '''

    if not hwnd:
        return (False, '没有窗口句柄')
    if not bring_to_front(hwnd):
        return (False, '窗口切不到前台。F5 是发给当前前台窗口的，切不过去会刷到别的窗口上，所以没敢往下走')
    before = _screen_sig(hwnd)
    budget = max(1.0, min(2.5, wait))
    if _wait_reload(hwnd, before, budget, (lambda: _tap_key(VK_F5))):
        return (True, '')
    if _wait_reload(hwnd, before, budget, (lambda: _tap_combo(VK_CONTROL, VK_R))):
        return (True, '')
    if _wait_reload(hwnd, before, budget, (lambda: _post_key(hwnd, VK_F5))):
        return (True, '')
    tried = ['按了 F5', '按了 Ctrl+R', '也直接把 F5 投给了窗口']
    if click_pt:
        rect = get_window_rect(hwnd)
        tried.append('点了浏览器上的刷新按钮')
        if _wait_reload(hwnd, before, budget, (lambda: click_at(rect.left + click_pt[0], rect.top + click_pt[1], 0))):
            return (True, '')
    else:
        tried.append('（浏览器刷新按钮还没定点，没试这一招）')
    return False, '、'.join(tried) + '，页面画面始终没动一下 —— 说明这一次页面并没有重新加载'

def _tap_key(vk):
    scan = user32.MapVirtualKeyW(vk, 0)
    user32.keybd_event(vk, scan, KEYEVENTF_SCANCODE, 0)
    time.sleep(0.05)
    user32.keybd_event(vk, scan, KEYEVENTF_SCANCODE | KEYEVENTF_KEYUP, 0)

def _tap_combo(mod, vk):
    vscan = user32.MapVirtualKeyW(vk, 0)
    user32.keybd_event(mod, 0, 0, 0)
    time.sleep(0.05)
    user32.keybd_event(vk, vscan, KEYEVENTF_SCANCODE, 0)
    time.sleep(0.05)
    user32.keybd_event(vk, vscan, KEYEVENTF_SCANCODE | KEYEVENTF_KEYUP, 0)
    time.sleep(0.05)
    user32.keybd_event(mod, 0, KEYEVENTF_KEYUP, 0)

def _post_key(hwnd, vk):
    '''绕过键盘焦点，直接把按键消息投给这个窗口（前两招都不灵时的兜底）。'''

    user32.PostMessageW(hwnd, WM_KEYDOWN, vk, 0)
    time.sleep(0.05)
    user32.PostMessageW(hwnd, WM_KEYUP, vk, 0)

def browser_zoom_reset():
    '''Ctrl+0：把浏览器缩放还原成 100%。调缩小之前先归零，不然连跑几天
    会一次比一次小。调用前窗口要已经在前台。'''

    _tap_combo(VK_CONTROL, VK_0)
    time.sleep(0.15)

def browser_zoom_out(times=3):
    '''Ctrl+- 连按 times 下缩小页面。Chrome/Edge/Firefox 每档约 10%：
    3 下约到 75%，「直播间详情」页的关键指标整块正好进画面。'''

    for _ in range(max(1, times)):
        _tap_combo(VK_CONTROL, VK_OEM_MINUS)
        time.sleep(0.12)

def browser_scroll_top():
    '''Ctrl+Home：把网页滚回最顶上。'''

    _tap_combo(VK_CONTROL, VK_HOME)
    time.sleep(0.15)

def browser_page_down():
    '''按一下 PageDown，网页往下翻一屏。'''

    _tap_key(VK_NEXT)
    time.sleep(0.15)

def browser_wheel(hwnd, ticks):
    '''鼠标滚轮小步滚动：ticks>0 往页面下方滚（看后面的内容），<0 往回滚。

    PageDown 一翻就是一整屏，会把"关键指标""成交转化漏斗"这种不到一屏高
    的整块直接跨过去 —— 换播页定位全靠这个一格一格蹭。一格约滚
    120~180px（夸克平滑滚动，每格距离有点飘，所以调用方要边滚边 OCR
    看位置，不能按固定格数算）。鼠标先挪到页面左半留白再发，免得落在
    渠道分析那种自带滚动条的表格上，结果只滚了表格没滚页面。
    '''

    try:
        r = get_window_rect(hwnd)
        user32.SetCursorPos(r.left + 60, r.top + int((r.bottom - r.top) * 0.5))
        delta = -WHEEL_DELTA if ticks > 0 else WHEEL_DELTA
        for _ in range(max(1, abs(int(ticks)))):
            user32.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, delta, 0)
            time.sleep(0.05)
        time.sleep(0.1)
        return True
    except Exception:
        return False

def browser_focus_page(hwnd):
    '''动缩放快捷键之前，先点一下页面把键盘焦点送进网页渲染区。

    夸克实测：焦点停在地址栏/工具栏时，Ctrl+- 会被整组无视（连按好几下
    页面纹丝不动）；点过页面空白处后才稳。点的是最左边那条页面背景留白，
    没有任何链接/按钮，不会触发跳转。调用前窗口要已在前台。
    '''

    try:
        r = get_window_rect(hwnd)
        x = r.left + 50
        y = r.top + int((r.bottom - r.top) * 0.55)
        return click_at(x, y, 0.25)
    except Exception:
        return False

def crop_region(img, box, margin=0):
    '''按 (x1, y1, x2, y2) 从截图上裁一块，自动夹在画面范围内。

    越界/失败就返回原图，绝不让裁剪把存档流程带崩。
    '''

    try:
        w, h = img.size
        x1, y1, x2, y2 = box
        x1 = max(0, int(x1) - margin)
        y1 = max(0, int(y1) - margin)
        x2 = min(w, int(x2) + margin)
        y2 = min(h, int(y2) + margin)
        if x2 <= x1 or y2 <= y1:
            return img
        return img.crop((x1, y1, x2, y2))
    except Exception:
        return img

def crop_overview_shot(img, top_y=None):
    '''33% 全貌存档图：把整窗截图裁成"只剩页面数据卡片"的样子。

    33% 缩小后页面会缩到画面右边、左边一大条留白，浏览器标签栏地址栏也在
    画面里 —— 存档不要这些，只要从「商品数据范围」往下的整页卡片（跟排班
    表对照时看的就是这块）。左右边界靠深色像素列投影自动找；上边优先用
    OCR 认到的「商品数据范围」那行（main_window 传 top_y 进来），没认到
    才用行投影兜底。纯 PIL：这函数跟 OCR 在同一进程，引 numpy 会和
    onnxruntime 抢 OpenBLAS，实测直接内存分配失败。
    '''

    try:
        rgb = img.convert('RGB')
        w, h = rgb.size
        k = 4
        zone_top = int(h * 0.28)
        small = rgb.crop((14, zone_top, w - 14, h))
        sw, sh = small.size
        sw, sh = max(1, sw // k), max(1, sh // k)
        sm = small.resize((sw, sh))
        px = sm.load()
    except Exception:
        return img
    try:
        dark = [[False] * sw for _ in range(sh)]
        colcnt = [0] * sw
        rowcnt = [0] * sh
        for yy in range(sh):
            for xx in range(sw):
                r, g, b = px[xx, yy]
                if r * 0.299 + g * 0.587 + b * 0.114 < 200:
                    dark[yy][xx] = True
                    colcnt[xx] += 1
                    rowcnt[yy] += 1
    except Exception:
        return img
    try:
        cols = [i for i, c in enumerate(colcnt) if c > 3]
        if not cols:
            return img
        lc = cols[0]
        for c in cols:
            if not sum((1 for t in colcnt[c:c + 20] if t > 0)) >= 10:
                continue
            lc = c
            break
        L = max(0, 14 + lc * k - 14)
        R = min(w, 14 + cols[-1] * k + 18)
        if top_y is not None:
            T = max(0, int(top_y) - int(h * 0.012))
        else:
            T = int(h * 0.3)
            start_y = int(sh * 0.02)
            for yy in range(start_y, sh):
                if rowcnt[yy] < 35:
                    continue
                lc_t = lc - 6
                if any((dark[yy][xx] for xx in range(0, max(0, lc_t)))):
                    continue
                T = zone_top + yy * k - int(h * 0.012)
                break
        return img.crop((L, T, R, h))
    except Exception:
        return img

def browser_jump_to_funnel(hwnd):
    '''回顶后**一次**滚到「成交转化漏斗」的位置（75% 缩放下用）。

    不用滚轮一格一格找：夸克会把单个滚轮事件的 delta 截断（实测
    -3000/-3480/-3960 全都只落到渠道分析表那一行，再大也没用），但
    "-2880 一次到渠道分析表 + 紧接连发 5 小格"正好把漏斗整块滚进画面
    中部（真机逐帧量出来的固定动作，不依赖页面内容、不做 OCR 搜索）。
    鼠标放在页面内容区中部再发，落在左缘留白上滚轮可能不滚。
    '''

    try:
        r = get_window_rect(hwnd)
        user32.SetCursorPos(r.left + int((r.right - r.left) * 0.45), r.top + int((r.bottom - r.top) * 0.55))
        time.sleep(0.15)
        user32.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, -2880, 0)
        time.sleep(0.55)
        for _ in range(5):
            user32.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, -WHEEL_DELTA, 0)
            time.sleep(0.04)
        time.sleep(0.6)
        return True
    except Exception:
        return False

def funnel_blue_band(img):
    '''检测左半屏「成交转化漏斗」那组蓝色漏斗条。

    返回 (中心y比例, 竖向跨度, 蓝色占左半面积比, 上沿y, 下沿y)；没检测到
    成组蓝条返回 None。上下沿用来判断当前是"蓝条从底部滚进来"（下沿贴底，
    该继续下滚）还是"首条已滚出画面顶"（上沿贴顶，该往回滚一格）。

    换播页定位用它做**快速粗定位**（纯像素、毫秒级，不用 OCR）：右半的互动
    漏斗同色，所以只扫画面左 45%。判定"是一组漏斗"而不是个别蓝链接，靠
    两条硬指标——蓝色行要够多、总面积要够大。颜色阈值在真实截图上逐张
    核对过（d75_0 顶部/w75_1 关键指标 = None，d75_2、g75_14 漏斗在屏 =
    命中），不是拍脑袋定的；最终是否停在这一屏仍由 OCR 认齐 5 个数说了算，
    本函数只负责快速把漏斗滚到画面中间。
    '''

    try:
        rgb = img.convert('RGB')
        w, h = rgb.size
        k = 3
        sw, sh = max(1, w // k), max(1, h // k)
        sm = rgb.resize((sw, sh))
        xmax = int(sw * 0.45)
        px = sm.load()
        rowcnt = [0] * sh
        total = 0
        for yy in range(sh):
            c = 0
            for xx in range(xmax):
                r, g, b = px[xx, yy]
                if not b > 150:
                    continue
                if not b - r > 40:
                    continue
                if b - g > 28:
                    c += 1
            rowcnt[yy] = c
            total += c
    except Exception:
        return
    try:
        rows = [yy for yy, c in enumerate(rowcnt) if c > xmax * 0.15]
        area = sh * xmax
        if total < area * 0.015 or len(rows) < sh * 0.1:
            return
        y0, y1 = rows[0], rows[-1]
        if y1 - y0 < sh * 0.1:
            return
        return (y0 + y1) / 2 / sh, (y1 - y0) / sh, total / area, y0 / sh, y1 / sh
    except Exception:
        return

def _wait_reload(hwnd, before, budget, fire):
    '''发一次刷新，然后在 budget 秒内盯着画面，看页面有没有真的重载。

    判据是"画面明显动过"。动过之后还要再等它安静下来才返回 ——
    只看到闪一下就走，截回来的是渲染到一半的半张页面。

    fire 是个不带参数的函数：三招的发键方式参数个数不一样
    （_tap_key 一个、_tap_combo 两个、_post_key 两个），
    所以由调用方用 lambda 包一层 —— 直接传函数、再补一个参数
    进来是接不上的（以前就是这么写的，Ctrl+R 和投递这两招一走到
    就抛 TypeError，等于从来没有真正兜底过）。
    '''

    fire()
    t0 = time.time()
    prev = before
    moved = False
    quiet = 0
    while time.time() - t0 < budget:
        time.sleep(RELOAD_STEP)
        cur = _screen_sig(hwnd)
        if cur is None:
            continue
        gap = _sig_diff(prev, cur)
        if gap >= RELOAD_MOVE:
            moved = True
            quiet = 0
        elif moved:
            quiet += 1
            if quiet >= 5:
                return True
        prev = cur
    return moved

def _screen_sig(hwnd):
    '''窗口现在长什么样（一张缩略灰度图），只看不动。'''

    img = _screen_thumb(hwnd)
    if img is None:
        img = capture_window_bitblt(hwnd)
        if img is None:
            return
        img = img.convert('L').resize(THUMB_SIZE)
    return img

def _sig_diff(a, b):
    if a is None or b is None:
        return 0.0
    return ImageStat.Stat(ImageChops.difference(a, b)).mean[0]

def wait_page_settle(hwnd, min_wait=0.4, max_wait=2.5, quiet_reads=3, step=RELOAD_STEP):
    '''点完一个控件后，等页面自己画完，返回实际等了多久（秒）。

    以前这里是一律死等一个固定秒数：等少了页面还没画完，下一步的 OCR 认不出，
    只能整个重试一遍（一次重试就是重新截图 + 再跑一遍 OCR，两三秒起步），
    实测"素材表现"那一屏因此要四十多秒。等多了又白等。

    现在改成盯着看：隔 `step` 秒拿一张缩略图跟上一张比，连着 `quiet_reads` 眼
    几乎没变化就算画完了，立刻返回；最多等 max_wait 秒（就是以前那个死等的
    秒数，所以只会比原来快，不会更慢）。

    缩略图走 StretchBlt 直接读屏并顺手缩小（见 _screen_thumb），一眼很便宜。
    '''

    if not hwnd:
        return 0.0
    t0 = time.time()
    if min_wait > 0:
        time.sleep(min_wait)
    prev = _screen_sig(hwnd)
    quiet = 0
    while time.time() - t0 < max_wait:
        cur = _screen_sig(hwnd)
        if cur is None:
            break
        if _sig_diff(prev, cur) < RELOAD_QUIET:
            quiet += 1
            if quiet >= quiet_reads:
                break
        quiet = 0
        prev = cur
        time.sleep(step)
    return time.time() - t0

def _screen_thumb(hwnd, size=THUMB_SIZE):
    '''把窗口在屏幕上的样子缩成一张小图，专门用来判断"页面动没动"。

    走 StretchBlt 直接读屏并顺手缩小，一次就画完；比每 0.15 秒整窗截一张
    2900×1750（几十兆）便宜得多 —— 这个循环一秒要看六七眼。
    '''

    rect = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    width = rect.right - rect.left
    height = rect.bottom - rect.top
    if width <= 0 or height <= 0:
        return
    hdc_screen = user32.GetDC(0)
    hdc_mem = gdi32.CreateCompatibleDC(hdc_screen)
    hbmp = gdi32.CreateCompatibleBitmap(hdc_screen, size[0], size[1])
    h_old = gdi32.SelectObject(hdc_mem, hbmp)
    gdi32.SetStretchBltMode(hdc_mem, HALFTONE)
    ok = gdi32.StretchBlt(hdc_mem, 0, 0, size[0], size[1], hdc_screen, rect.left, rect.top, width, height, SRCCOPY)
    img = _hbmp_to_image(hdc_mem, hbmp, size[0], size[1]) if ok else None
    gdi32.SelectObject(hdc_mem, h_old)
    gdi32.DeleteObject(hbmp)
    gdi32.DeleteDC(hdc_mem)
    user32.ReleaseDC(0, hdc_screen)
    if img is None:
        return
    return img.convert('L')

class _BMIH(ctypes.Structure):
    _fields_ = [('biSize', wintypes.DWORD), ('biWidth', wintypes.LONG), ('biHeight', wintypes.LONG), ('biPlanes', wintypes.WORD), ('biBitCount', wintypes.WORD), ('biCompression', wintypes.DWORD), ('biSizeImage', wintypes.DWORD), ('biXPelsPerMeter', wintypes.LONG), ('biYPelsPerMeter', wintypes.LONG), ('biClrUsed', wintypes.DWORD), ('biClrImportant', wintypes.DWORD)]

def _hbmp_to_image(hdc_mem, hbmp, width, height):
    '''内存 DC 里的位图 -> PIL 图（32 位 BGRA，负高度表示自上而下）。'''

    bmi = _BMIH()
    bmi.biSize = ctypes.sizeof(_BMIH)
    bmi.biWidth = width
    bmi.biHeight = -height
    bmi.biPlanes = 1
    bmi.biBitCount = 32
    bmi.biCompression = 0
    buf = (ctypes.c_ubyte * (width * height * 4))()
    gdi32.GetDIBits(hdc_mem, hbmp, 0, height, buf, ctypes.byref(bmi), DIB_RGB_COLORS)
    img = Image.frombuffer('RGBA', (width, height), buf, 'raw', 'BGRA', 0, 1)
    return img.convert('RGB')

def hover_at(screen_x, screen_y, wait=1.2):
    '''把鼠标移到屏幕坐标上并停住，让图表弹出提示框。

    千川图表的"每5分钟消耗"只有悬停才会显示，所以截图前必须先停上去。
    '''

    try:
        user32.SetCursorPos(int(screen_x), int(screen_y))
        time.sleep(max(0.0, wait))
        return True
    except Exception:
        return False

def click_at(screen_x, screen_y, wait=1.0):
    '''把鼠标移到屏幕坐标上点一下左键。

    千川图表刷新后图例会重置回默认指标，采集时要靠这个把「综合成本」点回来，
    点完等 wait 秒让图表重绘完，再去悬停取提示框。
    '''

    try:
        user32.SetCursorPos(int(screen_x), int(screen_y))
        time.sleep(0.15)
        user32.mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
        time.sleep(0.06)
        user32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
        time.sleep(max(0.0, wait))
        return True
    except Exception:
        return False

def get_window_title(hwnd):
    return _get_window_title(hwnd)

def is_minimized(hwnd):
    '''窗口是不是最小化着。

    最小化的窗口 GetWindowRect 给的是还原位置那个小占位矩形（160×27 上下），
    不是真实大小 —— 拿它去比"窗口大小变没变"会得出离谱的结论。
    '''

    try:
        return bool(hwnd and user32.IsWindow(hwnd) and user32.IsIconic(hwnd))
    except Exception:
        return False

def get_window_info(hwnd):
    '''把窗口的"身份"取出来，好存进配置里下次找回来。

    只存标题是不够的：千川和罗盘两个大屏页的标题常常一模一样
    （都叫「直播大屏·专业版 - Google Chrome」），光凭标题找回去
    说不好是哪一个。所以连类名、进程号和位置大小一起存下来，
    再加上窗口句柄 —— 同一个浏览器里两个同名同大小的窗口，只有句柄能分开
    （见 _pick_by_identity）。句柄只在这一次开机内有效，下次开浏览器就换了，
    那时按进程号和位置退回着认。
    '''

    rect = get_window_rect(hwnd)
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return {'title': _get_window_title(hwnd), 'cls': _get_window_class(hwnd), 'pid': int(pid.value), 'hwnd': int(hwnd), 'left': rect.left, 'top': rect.top, 'width': rect.right - rect.left, 'height': rect.bottom - rect.top}

def _enum_titled_windows():
    '''所有有标题的顶层窗口。认窗口用，不带 list_windows 那套"给人看"的过滤。'''

    found = []
    @ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    def callback(hwnd, lparam):
        if user32.IsWindow(hwnd) and _get_window_title(hwnd):
            found.append(hwnd)
        return True

    user32.EnumWindows(callback, 0)
    return found

_TITLE_SEPS = (' - ', ' — ', ' – ', ' | ')

def page_title_of(title):
    '''从窗口标题里剥出"网页标题"这一截。

    "直播大屏 - Google Chrome" → "直播大屏"
    "直播大屏·专业版 — Mozilla Firefox" → "直播大屏·专业版"
    '''

    t = (title or '').strip()
    if not t:
        return ''
    cut = len(t)
    for sep in _TITLE_SEPS:
        i = t.rfind(sep)
        if i > 0:
            cut = min(cut, i)
    return t[:cut].strip()

def _is_same_page(want_title, now_title):
    '''"同一个网页"吗 —— 换浏览器/换电脑后还能不能认出这个窗口就靠它。

    网页标题一样、后缀（浏览器名）变了要算同一个；但「直播大屏」不能把
    「直播大屏·专业版」也认走，所以网页标题后面必须紧跟空白/分隔符或到头。
    '''

    if not now_title:
        return False
    if now_title == want_title:
        return True
    page = page_title_of(want_title)
    if not page or not now_title.startswith(page):
        return False
    rest = now_title[len(page):]
    return rest == '' or rest[0] in ' \t-—–|:：'

def _pick_by_identity(candidates, ident):
    '''几张窗口都像时怎么挑一张；分不清就返回 None（绝不猜）。

    ① 存过的窗口句柄还在（选窗口那会儿一起记下的）→ 就是它。这是唯一能分开
       "同一个 Chrome 里两个同名、同大小窗口"的依据：Chrome 的窗口共用一个
       进程号，两块大屏又都最大化（矩形完全一样），进程号和位置都分不出来。
    ② 按进程号分（一个在夸克、一个在 Chrome 时最管用）。
    ③ 位置大小跟当初选的一模一样的那一张。
    ④ 还是分不清：以前这里按"谁离得近"挑一张 —— 那等于蒙，蒙出来的就是
       别的直播间那块屏（用户说的"采集串号"就是这么来的）。宁可返回 None，
       让界面报"请重新选一次"，也绝不暗中换一个。
    '''

    if len(candidates) == 1:
        return candidates[0]
    hwnd = ident.get('hwnd')
    if hwnd:
        for h in candidates:
            if int(h) != int(hwnd):
                continue
            return h
    same_pid = [h for h in candidates
         if get_window_info(h)['pid'] == ident.get('pid')]
    pool = same_pid or candidates
    if len(pool) == 1:
        return pool[0]
    def same_rect(h):
        r = get_window_rect(h)
        return abs(r.left - ident.get('left', 0)) <= 4 and abs(r.top - ident.get('top', 0)) <= 4 and abs(r.right - r.left - ident.get('width', 0)) <= 4 and abs(r.bottom - r.top - ident.get('height', 0)) <= 4

    hit = [h for h in pool if same_rect(h)]
    if len(hit) == 1:
        return hit[0]

def _browser_class_running(cls, windows):
    '''配置里记的那个浏览器，现在还有窗口开着吗。'''

    if not cls:
        return False
    return any((_get_window_class(h) == cls for h in windows))

def resolve_window(ident):
    '''按配置里存的窗口身份，找回现在这个窗口。找不到返回 None。

    ① 完整标题 + 类名都对得上 —— 同一台电脑、没换浏览器，就是当初选的那个。
    ② 标题一模一样、只有类名变了 —— 浏览器升级/换安装方式会把类名改掉。
    ③ 换了浏览器/换了电脑 —— 标题后面那截浏览器名会变，但网页标题不变。

    ③ 是兜底，以前只要"网页标题像"就认，结果出过事：用户选的窗口只是被
    **关掉了**，屏幕上往往还有另一个网页标题一样的窗口（最典型的就是别的
    账号那块同款大屏）。这时照着网页标题去认，就把用户选好的窗口偷偷换成
    了别的那一个，采回来的数全是另一个账号/另一块屏的 —— 用户看到的就是
    "我选得好好的，它给我强制改错了"。

    所以 ③ 现在卡两个条件，缺一不认：
      · 配置里记的那个浏览器确实已经不在场了（是真换了浏览器，
        不是"这个窗口被关了"）；
      · 对得上的窗口只有一个（多张都像就说不清是哪个）。
    不满足就返回 None —— 界面会明说"找不到，请重新选一次"，绝不暗中换一个。
    '''

    if not ident:
        return
    title = (ident.get('title') or '').strip()
    if not title:
        return
    cls = ident.get('cls') or ''
    windows = _enum_titled_windows()
    if not cls or _get_window_class(h) == cls:
        pass
    exact = [h for h in windows
         if _get_window_title(h) == title]
    if exact:
        return _pick_by_identity(exact, ident)
    same_title = [h for h in windows if _get_window_title(h) == title]
    if same_title:
        return _pick_by_identity(same_title, ident)
    if _browser_class_running(cls, windows):
        return
    page_match = [h for h in windows
         if _get_window_class(h) in BROWSER_CLASSES
         if _is_same_page(title, _get_window_title(h))]
    if len(page_match) == 1:
        return page_match[0]

