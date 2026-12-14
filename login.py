'''扫码登录：开一个有头 Chrome，人工登录，登录成功后自动关闭并保存登录态。

用法：
  python login.py --account fangzhou_1              # 打开有头窗口扫码
  python login.py --account fangzhou_1 --check      # 只检查当前 profile 是否已登录
  python login.py --account compass_1 --debug       # 扫码时打印 cookie 变化

为什么之前会误判：
  千川大屏的页面壳子里本来就带着「素材表现」等文字，登录页上也能读到，
  只看页面文字就会把"还没登录"当成"登录成功"。现在改成四条同时成立：
    1) 地址不在 login/passport；
    2) 页面（含 iframe）没有"扫码登录/请重新登录"等字样；
    3) 拿到了真正的登录 cookie（sessionid/sid_tt/sid_guard 等，
       或 passport_auth_status=1），登录前的 csrf/ticket 不算；
    4) 用同一个登录态重新打开目标页，再复核一遍。
  缺一条都继续等，不再提前报成功。
'''

import argparse
import re
import sys
import time
from pathlib import Path
import ec_config
from browser import (close, launch, PROFILE_ROOT)
from log_setup import get_logger
logger = get_logger('login')
COMPASS_START = 'https://compass.jinritemai.com/shop/live-overview'
QIANCHUAN_START = 'https://qianchuan.jinritemai.com/'
FANGZHOU_START = 'https://agent.oceanengine.com/admin/optimizeModule/dataSummary/bidding/bidding-adv'
LOGIN_WALL_WORDS = ('扫码登录', '登录状态已过期', '请重新登录', '手机号登录', '验证码登录', '密码登录', '登录后查看', '立即登录')
COMPASS_OK_WORDS = ('直播概览', '用户支付金额', '直播间成交金额', '正在直播')
QIANCHUAN_OK_WORDS = ('综合成本', '素材表现', '净成交金额', '整体成交')
FANGZHOU_OK_WORDS = ('数据汇总', '账户', '消耗')
FANGZHOU_ID_RE = re.compile('ID\\s*[:：]\\s*\\d{12,}')
STRONG_COOKIE_NAMES = {'sid_tt', 'sessionid', 'sid_guard', 'sid_tt_ss', 'sessionid_ss'}
AUX_COOKIE_NAMES = {'uid_tt', 'sso_uid', 'uid_tt_ss', 'sso_uid_tt', 'sso_uid_tt_ss'}
AUTH_STATUS_NAMES = {'passport_auth_status', 'passport_auth_status_ss'}
LOGIN_DOMAINS = ('jinritemai.com', 'oceanengine.com', 'bytedance.com', 'douyin.com')

def _body_text(page):
    '''页面正文 + 所有 iframe 正文。登录框常常在 iframe 里，只看主页面会漏。'''

    parts = []
    try:
        parts.append(page.inner_text('body') or '')
    except Exception:
        pass
    for frame in page.frames:
        try:
            parts.append(frame.inner_text('body') or '')
        except Exception:
            continue
    return '\n'.join(parts)

def _domain_ok(domain):
    d = str(domain or '').lstrip('.').lower()
    if not d:
        return False
    return any((d == root or d.endswith('.' + root) for root in LOGIN_DOMAINS))

def _cookie_alive(cookie):
    expires = cookie.get('expires')
    if isinstance(expires, (int, float)) and expires > 0 and expires < time.time():
        return False
    return True

def _all_cookies(ctx):
    return [c for c in ctx.cookies() or []
         if _domain_ok(c.get('domain'))
         if _cookie_alive(c)]

def _auth_cookies(ctx):
    '''返回可以证明已登录的 cookie；只有辅助 cookie 时返回空。'''

    strong, status, aux = [], [], []
    for cookie in _all_cookies(ctx):
        name = str(cookie.get('name') or '')
        value = str(cookie.get('value') or '')
        if name in STRONG_COOKIE_NAMES and len(value) > 6:
            strong.append(cookie)
        elif name in AUTH_STATUS_NAMES and value.lower() in ('1', 'true', 'yes'):
            status.append(cookie)
        else:
            if name not in AUX_COOKIE_NAMES:
                continue
            if not len(value) > 6:
                continue
            aux.append(cookie)
    if strong or status:
        return strong + status + aux
    return []

def _cookie_summary(ctx):
    '''只打印 cookie 名/域名/长度，不打印值。'''

    lines = []
    for cookie in sorted(_all_cookies(ctx), key=(lambda c: (str(c.get('domain')), str(c.get('name'))))):
        name = str(cookie.get('name') or '')
        domain = str(cookie.get('domain') or '')
        value = str(cookie.get('value') or '')
        if name in STRONG_COOKIE_NAMES:
            tag = '强登录'
        elif name in AUTH_STATUS_NAMES:
            tag = '登录状态'
        elif name in AUX_COOKIE_NAMES:
            tag = '辅助'
        else:
            tag = ''
        lines.append(f'  {domain:<28} {name:<26} len={len(value):<4} {tag}')
    return '\n'.join(lines) or '  （没有 cookie）'

def _fangzhou_evidence(page, text):
    '''方舟账户列表的硬证据：(行数, 是否匹配到 ID:xxx)。

    行数用 SPA 的 `tr[data-rowindex]`；ID 用单元格里的 `ID:<aavid>`。
    这两个都在，才算真的进了账户列表，不靠「账户」两个字猜。
    '''

    rows = 0
    try:
        rows = page.locator('tr[data-rowindex]').count()
    except Exception:
        pass
    return rows, bool(FANGZHOU_ID_RE.search(text or ''))

def _state(page, ctx, kind):
    '''返回 (状态, 说明)。状态：wall / wait / ok。'''

    url = (page.url or '').lower()
    text = _body_text(page)
    auth = _auth_cookies(ctx)
    if kind == 'fangzhou':
        rows, has_id = _fangzhou_evidence(page, text)
        if auth and rows > 0 and has_id:
            names = ','.join(sorted({str(c.get('name')) for c in auth}))
            return 'ok', f'已拿到登录 cookie（{names}），方舟账户列表 {rows} 行'
    if 'login' in url or 'passport' in url:
        return 'wall', f'地址还在登录页（{page.url[:100]}）'
    if any((word in text for word in LOGIN_WALL_WORDS)):
        return ('wall', '页面（含 iframe）还是登录页/登录已过期')
    if not auth:
        return ('wait', '地址离开了登录页，但还没拿到登录 cookie')
    if kind == 'fangzhou':
        rows, has_id = _fangzhou_evidence(page, text)
        if rows > 0 and not has_id:
            return 'wait', f'方舟账户列表有 {rows} 行，但还没读到 ID:<aavid>'
        return 'wait', f'已拿到 {len(auth)} 个登录 cookie，方舟账户列表还没出来'
    words = COMPASS_OK_WORDS if kind == 'compass' else QIANCHUAN_OK_WORDS
    hit = next((word for word in words if word in text), '')
    if hit:
        names = ','.join(sorted({str(c.get('name')) for c in auth}))
        return 'ok', f'已拿到登录 cookie（{names}），页面出现「{hit}」'
    return 'wait', f'已拿到 {len(auth)} 个登录 cookie，页面业务内容还没出来'

def _show_login_form(page):
    '''把登录框滚到可见区域。

    方舟登录页按 1920 宽设计，手机/邮箱登录面板固定在 x≈1452。
    屏幕只有 1366/1536 宽时，面板落在窗口右侧外面，看起来就是"只有一张
    大图、没有登录框"。这里横向滚到最右，再把「手机登录」滚进视口。
    '''

    for _ in range(4):
        try:
            page.evaluate('window.scrollTo(document.documentElement.scrollWidth, 0)')
            page.get_by_text('手机登录', exact=True).first.scroll_into_view_if_needed(timeout=1500)
        except Exception:
            time.sleep(0.5)
            continue
        return True
    return False

def _verify_target(ctx, url, kind, timeout=40):
    '''用同一个登录态重新打开目标页，确认不是只登录了首页。'''

    page = ctx.new_page()
    deadline = time.time() + timeout
    last = '目标页还没加载出业务内容'
    while time.time() < deadline:
        state, why = _state(page, ctx, kind)
        if state == 'wall':
            try:
                page.goto(url, wait_until='domcontentloaded', timeout=60000)
            except Exception as e:
                try:
                    return False, f'目标页打不开：{type(e).__name__}: {e}'
                finally:
                    page.close()
            finally:
                page.close()
            return False, why
        try:
            if state == 'ok':
                page.close()
                return True, why
        finally:
            page.close()
        try:
            last = why
            time.sleep(2)
            if not time.time() < deadline:
                break
        finally:
            page.close()
    try:
        return False, last
    finally:
        page.close()

def _save_backup(ctx, profile):
    path = PROFILE_ROOT / f'{profile}_storage.json'
    try:
        ctx.storage_state(path=str(path))
        logger.info('登录态备份：%s', path)
        print(f'登录态备份：{path}')
        return
    except Exception as e:
        logger.warning('存登录态备份失败（不影响 profile）：%s: %s', type(e).__name__, e)
        print(f'存登录态备份失败（不影响 profile）：{e}')

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--account', required=True)
    parser.add_argument('--url', default='')
    parser.add_argument('--timeout', type=int, default=900)
    parser.add_argument('--check', action='store_true', help='只检查当前 profile 登录态，不开有头窗口')
    parser.add_argument('--debug', action='store_true', help='扫码时打印 cookie 名称/域名/长度变化')
    args = parser.parse_args()
    cfg = ec_config.load()
    acc = ec_config.account(cfg, args.account)
    if args.account.startswith('compass'):
        kind = 'compass'
    elif args.account.startswith('fangzhou'):
        kind = 'fangzhou'
    else:
        kind = 'qianchuan'
    default_start = {'compass': COMPASS_START, 'fangzhou': FANGZHOU_START, 'qianchuan': QIANCHUAN_START}[kind]
    start = args.url or acc.get('login_url') or default_start
    print(f'账号：{acc.get('label')}（{args.account}）')
    print(f'目标页：{start}')
    pw, ctx = launch(acc['profile'], headless=args.check, maximized=not args.check)
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    time.sleep(6)
    if _show_login_form(page):
        print('已把登录框滚到可见位置。')
    else:
        print('没找到「手机登录」面板，页面可能还在加载。')
    if args.check:
        state, why = _state(page, ctx, kind)
        print(f'检查结果：{state} —— {why}')
        print('当前 cookie：')
        print(_cookie_summary(ctx))
        if state == 'ok':
            pass
        else:
            try:
                page.goto(start, wait_until='domcontentloaded', timeout=60000)
            except Exception as e:
                print(f'打开页面失败：{e}')
            finally:
                close(pw, ctx)
        return 1
    try:
        print('浏览器已打开，请完成扫码/登录。')
        deadline = time.time() + args.timeout
        last = ''
        last_cookie_sig = None
        while time.time() < deadline:
            try:
                state, why = _state(page, ctx, kind)
                now = f'{state}:{why}'
                if now != last:
                    print(f'[{time.strftime('%H:%M:%S')}] {why}')
                    last = now
                if args.debug:
                    sig = tuple(sorted(((str(c.get('domain')), str(c.get('name')), len(str(c.get('value') or ''))) for c in _all_cookies(ctx))))
                    if sig != last_cookie_sig:
                        print(f'[{time.strftime('%H:%M:%S')}] cookie 变化：')
                        print(_cookie_summary(ctx))
                        last_cookie_sig = sig
                if state == 'ok':
                    print('检测到登录 cookie，正在用同一登录态回目标页复核……')
                    ok, verify_why = _verify_target(ctx, start, kind)
                    if not ok:
                        print(f'复核没通过：{verify_why}，继续等登录。')
                        last = ''
                        time.sleep(3)
                        continue
                    time.sleep(5)
                    _save_backup(ctx, acc['profile'])
                    print(f'登录成功，复核通过：{verify_why}')
                    close(pw, ctx)
                    return 0
            except Exception as e:
                print(f'检查登录状态出错（继续等）：{type(e).__name__}: {e}')
            time.sleep(3)
    finally:
        close(pw, ctx)
    try:
        print('等待登录超时。最后状态：')
        print(f'  {_state(page, ctx, kind)}')
        print('当前 cookie：')
        print(_cookie_summary(ctx))
        print('最后页面内容：')
        print(_body_text(page)[:500])
    finally:
        close(pw, ctx)
    return 2

if __name__ == '__main__':
    sys.exit(main())
