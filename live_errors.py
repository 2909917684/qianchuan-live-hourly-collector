'''采集链路的公共异常类型。

独立成模块是为了打断 collect ↔ compass 的循环依赖：
  · collect 顶层需要 compass 开/复用罗盘大屏页；
  · compass 遇到验证码/登录墙时要抛 StopCycle 停整轮。
两边都只依赖本模块，互相不再 import。
'''

class StopCycle(Exception):
    '''遇到登录墙/验证码：整轮停下来，等人工处理。'''

