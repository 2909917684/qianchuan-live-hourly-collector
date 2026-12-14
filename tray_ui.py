'''系统托盘 + 常驻小窗（只用标准库，不再拉第三方依赖）。

exe 是 console=False 的窗口程序，网页一关就只剩进程、没有入口。这里放
一个置顶小窗（右下角）和一个托盘图标：
  - 小窗：显示值守状态 / 最近一条日志；按钮「打开面板」「退出程序」；
    点右上角 × 只收起小窗，程序继续在托盘里跑
  - 托盘：左键 / 右键都弹菜单 —— 打开控制台 / 显示小窗 / 退出程序

托盘用 ctypes 直接调 Shell_NotifyIconW，消息循环跑在后台线程；tkinter
只负责主线程的窗口。整个模块不产生控制台窗口（黑框）。
'''

import ctypes
import ctypes.wintypes as wt
import os
import queue
import threading
import time
import tkinter as tk
user32 = ctypes.windll.user32
shell32 = ctypes.windll.shell32
kernel32 = ctypes.windll.kernel32
LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
WM_NULL = 0
WM_DESTROY = 2
WM_COMMAND = 273
WM_TRAY = 1044
WM_LBUTTONDBLCLK = 515
WM_LBUTTONUP = 514
WM_RBUTTONUP = 517
WM_QUIT = 18
NIM_ADD, NIM_DELETE = 0, 2
NIF_MESSAGE, NIF_ICON, NIF_TIP = 1, 2, 4
IMAGE_ICON = 1
LR_LOADFROMFILE, LR_DEFAULTSIZE = 16, 64
IDI_APPLICATION = 32512
MF_STRING, MF_SEPARATOR = 0, 2048
TPM_RIGHTBUTTON = 2
ID_OPEN, ID_SHOW, ID_QUIT = 1001, 1002, 1003
_ACTION = queue.Queue()
_WNDPROC_REF = None
_HWND = None
_NID = None

class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [('cbSize', wt.DWORD), ('hWnd', wt.HWND), ('uID', wt.UINT), ('uFlags', wt.UINT), ('uCallbackMessage', wt.UINT), ('hIcon', wt.HICON), ('szTip', wt.WCHAR * 128), ('dwState', wt.DWORD), ('dwStateMask', wt.DWORD), ('szInfo', wt.WCHAR * 256), ('uVersion', wt.UINT), ('szInfoTitle', wt.WCHAR * 64), ('dwInfoFlags', wt.DWORD), ('guidItem', ctypes.c_byte * 16), ('hBalloonIcon', wt.HICON)]

class WNDCLASSW(ctypes.Structure):
    _fields_ = [('style', wt.UINT), ('lpfnWndProc', WNDPROC), ('cbClsExtra', ctypes.c_int), ('cbWndExtra', ctypes.c_int), ('hInstance', wt.HINSTANCE), ('hIcon', wt.HICON), ('hCursor', wt.HANDLE), ('hbrBackground', wt.HBRUSH), ('lpszMenuName', wt.LPCWSTR), ('lpszClassName', wt.LPCWSTR)]

user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.DefWindowProcW.restype = LRESULT
user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
user32.RegisterClassW.restype = wt.ATOM
user32.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.HWND, wt.HMENU, wt.HINSTANCE, ctypes.c_void_p]
user32.CreateWindowExW.restype = wt.HWND
user32.DestroyWindow.argtypes = [wt.HWND]
user32.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT]
user32.GetMessageW.restype = ctypes.c_int
user32.TranslateMessage.argtypes = [ctypes.POINTER(wt.MSG)]
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]
user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.PostQuitMessage.argtypes = [ctypes.c_int]
user32.LoadImageW.argtypes = [wt.HINSTANCE, wt.LPCWSTR, wt.UINT, ctypes.c_int, ctypes.c_int, wt.UINT]
user32.LoadImageW.restype = wt.HANDLE
user32.LoadIconW.argtypes = [wt.HINSTANCE, ctypes.c_void_p]
user32.LoadIconW.restype = wt.HICON
user32.CreatePopupMenu.restype = wt.HMENU
user32.AppendMenuW.argtypes = [wt.HMENU, wt.UINT, ctypes.c_size_t, wt.LPCWSTR]
user32.TrackPopupMenu.argtypes = [wt.HMENU, wt.UINT, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.HWND, ctypes.c_void_p]
user32.SetForegroundWindow.argtypes = [wt.HWND]
user32.GetCursorPos.argtypes = [ctypes.POINTER(wt.POINT)]
user32.DestroyMenu.argtypes = [wt.HMENU]
shell32.Shell_NotifyIconW.argtypes = [wt.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
shell32.Shell_NotifyIconW.restype = ctypes.c_int
kernel32.GetModuleHandleW.restype = wt.HMODULE

def _show_menu(hwnd):
    hmenu = user32.CreatePopupMenu()
    if not hmenu:
        return
    try:
        user32.AppendMenuW(hmenu, MF_STRING, ID_OPEN, '打开控制台')
        user32.AppendMenuW(hmenu, MF_STRING, ID_SHOW, '显示小窗')
        user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
        user32.AppendMenuW(hmenu, MF_STRING, ID_QUIT, '退出程序')
        pt = wt.POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        user32.SetForegroundWindow(hwnd)
        user32.TrackPopupMenu(hmenu, TPM_RIGHTBUTTON, pt.x, pt.y, 0, hwnd, None)
        user32.PostMessageW(hwnd, WM_NULL, 0, 0)
    finally:
        user32.DestroyMenu(hmenu)

def _wnd_proc(hwnd, msg, wparam, lparam):
    if msg == WM_TRAY:
        event = int(lparam) & 65535
        if event in (WM_RBUTTONUP, WM_LBUTTONUP, WM_LBUTTONDBLCLK):
            _show_menu(hwnd)
        return 0
    if msg == WM_COMMAND:
        cmd = int(wparam) & 65535
        if cmd == ID_OPEN:
            _ACTION.put('open')
            return 0
        if cmd == ID_SHOW:
            _ACTION.put('show')
            return 0
        if cmd == ID_QUIT:
            _ACTION.put('quit')
        return 0
    return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

def _load_icon(path):
    if path and os.path.exists(path):
        try:
            h = user32.LoadImageW(None, path, IMAGE_ICON, 0, 0, LR_LOADFROMFILE | LR_DEFAULTSIZE)
            if h:
                return h
        except Exception:
            pass
    return user32.LoadIconW(None, ctypes.c_void_p(IDI_APPLICATION))

def _add_icon(hwnd, hicon, tip):
    global _NID
    nid = NOTIFYICONDATAW()
    nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
    nid.hWnd = hwnd
    nid.uID = 1
    nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
    nid.uCallbackMessage = WM_TRAY
    nid.hIcon = hicon
    nid.szTip = str(tip or '直播数据采集助手')[:127]
    for _ in range(10):
        if shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid)):
            _NID = nid
            return True
        time.sleep(0.3)
    return False

def _remove_icon():
    global _NID
    if _NID is not None:
        try:
            shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(_NID))
        except Exception:
            pass
        _NID = None

def _tray_thread(icon_path, tip):
    '''后台线程：建隐藏窗口 → 加托盘图标 → 跑消息循环。'''

    global _WNDPROC_REF, _HWND
    try:
        hinst = kernel32.GetModuleHandleW(None)
        _WNDPROC_REF = WNDPROC(_wnd_proc)
        cls = WNDCLASSW()
        cls.lpfnWndProc = _WNDPROC_REF
        cls.hInstance = hinst
        cls.lpszClassName = 'LiveBoardTrayWindow'
        user32.RegisterClassW(ctypes.byref(cls))
        _HWND = user32.CreateWindowExW(0, 'LiveBoardTrayWindow', 'LiveBoardTray', 0, 0, 0, 0, 0, None, None, hinst, None)
        if not _HWND:
            raise ctypes.WinError()
        _add_icon(_HWND, _load_icon(icon_path), tip)
        msg = wt.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
    except Exception:
        return

def run(open_url, quit_app, status, icon=''):
    '''主线程跑小窗。status() 返回 (状态行, 最近一条日志)。'''

    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    root = tk.Tk()
    root.title('直播数据采集助手')
    root.resizable(False, False)
    root.attributes('-topmost', True)
    try:
        if icon and os.path.exists(icon):
            root.iconbitmap(default=icon)
    except Exception:
        pass
    bg = '#f6f2e9'
    root.configure(bg=bg)
    width, height = 302, 142
    sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
    root.geometry(f'{width}x{height}+{sw - width - 24}+{sh - height - 96}')
    head = tk.Frame(root, bg=bg)
    head.pack(fill='x', padx=14, pady=(12, 0))
    dot = tk.Label(head, text='●', bg=bg, fg='#b0a99c', font=('Microsoft YaHei', 11))
    dot.pack(side='left')
    status_var = tk.StringVar(value='未值守')
    tk.Label(head, textvariable=status_var, bg=bg, fg='#2c352f', font=('Microsoft YaHei', 11, 'bold')).pack(side='left', padx=6)
    tip_var = tk.StringVar(value='等待开始值守')
    tk.Label(root, textvariable=tip_var, bg=bg, fg='#77827a', anchor='w', justify='left', wraplength=274, font=('Microsoft YaHei', 9)).pack(fill='x', padx=14, pady=(4, 0))
    buttons = tk.Frame(root, bg=bg)
    buttons.pack(fill='x', padx=14, pady=(8, 10))
    def show():
        root.deiconify()
        root.attributes('-topmost', True)
        root.lift()

    def hide(_event=None):
        root.withdraw()

    quitting = {'done': False}
    def do_quit():
        if quitting['done']:
            return
        quitting['done'] = True
        status_var.set('正在退出…')
        try:
            root.update_idletasks()
        except Exception:
            pass
        _remove_icon()
        try:
            quit_app()
        finally:
            try:
                root.destroy()
            except Exception:
                pass

    def open_panel():
        try:
            open_url()
            return
        except Exception:
            return

    tk.Button(buttons, text='打开面板', command=open_panel, relief='flat', bg='#e4572e', fg='#fff8f2', activebackground='#cf4826', activeforeground='#fff8f2', font=('Microsoft YaHei', 9), cursor='hand2', padx=12, pady=3).pack(side='left')
    tk.Button(buttons, text='退出程序', command=do_quit, relief='flat', bg='#e8e2d5', fg='#5c665e', activebackground='#ddd5c6', activeforeground='#5c665e', font=('Microsoft YaHei', 9), cursor='hand2', padx=12, pady=3).pack(side='right')
    root.protocol('WM_DELETE_WINDOW', hide)
    threading.Thread(target=_tray_thread, args=(icon, '直播数据采集助手'), daemon=True, name='tray').start()
    def poll():
        try:
            while True:
                action = _ACTION.get_nowait()
                if action == 'open':
                    open_panel()
                elif action == 'show':
                    show()
                elif action == 'quit':
                    do_quit()
        except queue.Empty:
            pass
        try:
            root.after(300, poll)
            return
        except tk.TclError:
            return

    def refresh():
        try:
            text, tip = status()
        except Exception:
            text, tip = '未值守', ''
        status_var.set(text or '未值守')
        tip_var.set(tip or '')
        dot.configure(fg='#2f9e62' if (text or '').startswith('值守') else '#b0a99c')
        try:
            root.after(1500, refresh)
        except tk.TclError:
            return

    root.after(300, poll)
    root.after(100, refresh)
    root.mainloop()
    _remove_icon()

