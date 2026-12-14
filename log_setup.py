'''统一日志：控制台 + 按大小轮转的日志文件。

为什么要有这一层：网页版 exe 是 windowed（console=False），
`print` 在线上没有落点，出问题只能靠截图猜。采集链路与后台异常统一走
`get_logger()`，排查时看 `app_data/live/logs/live_board.log`。

约束：
  · 不改变任何业务判断，只把原本看不见的信息落盘；
  · 文件句柄延迟打开（delay=True），测试没写日志就不会产生文件；
  · 控制台输出保留（源码/命令行运行时行为不变）。
'''

import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path
_ROOT_NAME = 'live_board'
_configured = False
MAX_BYTES = 2097152
BACKUP_COUNT = 3

def _home():
    '''程序目录口径与 ec_config.program_dir 保持一致。'''

    home = os.environ.get('LIVE_BOARD_HOME')
    if home:
        return Path(home)
    if getattr(sys, 'frozen', False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent

def log_path():
    return _home() / 'app_data' / 'live' / 'logs' / 'live_board.log'

def setup(level=logging.INFO):
    '''初始化根日志器；重复调用只生效一次。'''

    global _configured
    root = logging.getLogger(_ROOT_NAME)
    if _configured:
        return root
    root.setLevel(level)
    root.propagate = False
    fmt = logging.Formatter('%(asctime)s %(levelname)s [%(name)s] %(message)s', datefmt='%Y-%m-%d %H:%M:%S')
    if sys.stderr is not None:
        stream = logging.StreamHandler()
        stream.setFormatter(fmt)
        root.addHandler(stream)
    try:
        path = log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(path, maxBytes=MAX_BYTES, backupCount=BACKUP_COUNT, encoding='utf-8', delay=True)
        file_handler.setFormatter(fmt)
        root.addHandler(file_handler)
    except OSError as e:
        root.warning('日志文件不可用，仅输出控制台：%s', e)
        _configured = True
        return root
    _configured = True
    return root

def get_logger(name):
    '''取子日志器，例如 get_logger("collect")。'''

    setup()
    return logging.getLogger(f'{_ROOT_NAME}.{name}')

