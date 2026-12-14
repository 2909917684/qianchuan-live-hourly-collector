'''方舟 → 千川 账户切换测试。

验证三件事：
  1. 从方舟点账户名进千川，落地 URL 里的 aavid 是不是刚点的那个；
  2. 切到另一个账户再切回来，会不会串号；
  3. 每次切换要多久，23 个账户串行一轮大概多长。

只读，不改账户、不改投放。结果存 out/switch_test.json。
'''

import json
import sys
import time
from pathlib import Path
ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
import ec_config
from browser import close, launch
ARK = 'https://agent.oceanengine.com/admin/optimizeModule/dataSummary/bidding/bidding-adv'
ACCOUNTS = [('示例店铺A', '1000000000000001'), ('示例店铺B', '1000000000000002')]
OUT = ROOT.parent / 'app_data' / 'live' / 'out'
SCROLL_TOP_JS = "\n() => {\n  let best = null;\n  document.querySelectorAll('*').forEach(el => {\n    if (el.scrollHeight > el.clientHeight + 50 && el.clientHeight > 100) {\n      if (!best || el.scrollHeight > best.scrollHeight) best = el;\n    }\n  });\n  if (!best) return false;\n  best.scrollTop = 0;\n  return true;\n}\n"
SCROLL_DOWN_JS = "\n() => {\n  let best = null;\n  document.querySelectorAll('*').forEach(el => {\n    if (el.scrollHeight > el.clientHeight + 50 && el.clientHeight > 100) {\n      if (!best || el.scrollHeight > best.scrollHeight) best = el;\n    }\n  });\n  if (!best) return false;\n  const before = best.scrollTop;\n  best.scrollTop = Math.min(best.scrollHeight, before + best.clientHeight * 0.7);\n  return best.scrollTop !== before;\n}\n"

def _set_page_size(page):
    inp = page.locator('.byted-pager-page-size-select input').first
    if (inp.input_value() or '').strip() == '50条/页':
        return
    page.locator('.byted-pager-page-size-select .byted-popper-trigger').first.click(force=True)
    time.sleep(1)
    try:
        page.get_by_text('50条/页', exact=True).last.click()
        time.sleep(2.5)
        return
    except Exception:
        return

def _find_row(page, aavid):
    '''从顶部往下滚，按 aavid 找行。不按行号，行会随消耗排序移动。'''

    page.evaluate(SCROLL_TOP_JS)
    time.sleep(0.8)
    for _ in range(30):
        loc = page.locator('tr[data-rowindex]').filter(has_text=aavid)
        if loc.count():
            return loc.first
        if not page.evaluate(SCROLL_DOWN_JS):
            return
        time.sleep(0.5)

def _check(target, name, aavid):
    body = target.inner_text('body') or ''
    url = target.url or ''
    return {'url': url, 'url_has_aavid': aavid in url, 'body_has_name': name in body, 'has_data': '综合成本' in body or '净成交金额' in body or '账户整体消耗' in body, 'login_wall': '扫码登录' in body or '请重新登录' in body or '/login' in url.lower(), 'body_head': body[:600]}

def main():
    cfg = ec_config.load()
    acc = ec_config.account(cfg, 'fangzhou_1')
    pw, ctx = launch(acc['profile'], headless=True)
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    OUT.mkdir(exist_ok=True)
    results = []
    try:
        page.goto(ARK, wait_until='domcontentloaded', timeout=60000)
        time.sleep(12)
        if 'login' in (page.url or '').lower():
            print('方舟没登录')
            close(pw, ctx)
            return 2
    finally:
        close(pw, ctx)
    try:
        _set_page_size(page)
        for index, (name, aavid) in enumerate(ACCOUNTS, 1):
            started = time.time()
            row = _find_row(page, aavid)
            if row is None:
                results.append({'step': index, 'name': name, 'aavid': aavid, 'error': '账户行没找到'})
                print(f'[{index}] 没找到 {name}')
                continue
            row_name = ''
            try:
                row_name = row.locator('.sys-text-btn').first.inner_text()
            except Exception:
                pass
            try:
                with ctx.expect_page(timeout=20000) as info:
                    row.locator('.sys-text-btn').first.click()
                target = info.value
                opened = 'new_tab'
            except Exception:
                target = page
                opened = 'same_page'
            time.sleep(10)
            try:
                target.keyboard.press('Escape')
                time.sleep(1)
                check = _check(target, name, aavid)
                elapsed = round(time.time() - started, 1)
                png = OUT / f'switch_{index}_{aavid}.png'
                try:
                    target.screenshot(path=str(png), full_page=True)
                except Exception:
                    png = None
                item = {'step': index, 'expected_name': name, 'expected_aavid': aavid, 'row_name': row_name, 'opened': opened, 'elapsed_sec': elapsed, 'screenshot': str(png) if png else '', **check}
                results.append(item)
                print(json.dumps(item, ensure_ascii=False, indent=1))
                if opened == 'new_tab':
                    target.close()
                    page.bring_to_front()
                    continue
                page.goto(ARK, wait_until='domcontentloaded', timeout=60000)
                time.sleep(10)
                _set_page_size(page)
                continue
            except Exception:
                pass
            finally:
                close(pw, ctx)
    finally:
        close(pw, ctx)
    try:
        times = [x['elapsed_sec'] for x in results if 'elapsed_sec' in x]
        summary = {'steps': results, 'avg_sec': round(sum(times) / len(times), 1) if times else 0, 'max_sec': max(times) if times else 0, 'est_23_accounts_sec': round(sum(times) / len(times) * 23, 1) if times else 0}
        (OUT / 'switch_test.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding='utf-8')
        print('\nSUMMARY')
    finally:
        close(pw, ctx)
    try:
        print(json.dumps({k: v for k, v in summary.items() if k != 'steps'}, ensure_ascii=False, indent=1))
    finally:
        close(pw, ctx)
    return 0

if __name__ == '__main__':
    sys.exit(main())
