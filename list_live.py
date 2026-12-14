'''列出三个店里「正在直播」的场次，供人工挑选后再采集。

为什么单独做这一步：
  罗盘的场次号每场都不一样，采集配置里又不能瞎猜；先让页面上真实在播的
  场次摆出来，人选完再写进 config.json 的 rooms，避免采到不存在的场次。

用法：
  python list_live.py                  # 三个店都列（只列自营，合作跳过）
  python list_live.py --store skincare # 只列护肤
  python list_live.py --pick           # 列完后在终端选 2~3 间 + 一张排班表，
                                       # 写成一个采集组，之后用
                                       # python collect.py --group <组key> 采
输出：
  out/live_<时间>.json，同时打印成表格
'''

import argparse
import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path
ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
import compass
import ec_config
OUT = ec_config.DATA / 'out'
CARDS_JS = "\n() => {\n  const cards = [];\n  document.querySelectorAll(\n    '[class*=nickname], [class*=roomName], [class*=authorName]'\n  ).forEach(el => {\n    // 有些卡片的昵称元素里还带着「自营 / 合作」标签，取第一行才是场次名\n    const lines = (el.innerText || '').split('\\n')\n      .map(s => s.trim()).filter(Boolean);\n    const name = lines[0] || '';\n    if (!name || name.length > 40) return;\n    if (/^(直播中|自营|合作)$/.test(name)) return;\n    let kind = '';\n    if (lines.includes('合作')) kind = '合作';\n    if (lines.includes('自营')) kind = '自营';\n    let box = el;\n    for (let i = 0; i < 8 && box; i++) {\n      const t = box.innerText || '';\n      if (t.includes('用户支付金额') || t.includes('观看次数')) {\n        cards.push({name: name, kind: kind, text: t.slice(0, 260)});\n        return;\n      }\n      box = box.parentElement;\n    }\n  });\n  return cards;\n}\n"
SELF_ONLY = True

def _score(item):
    '''同一间出现多张卡片时，优先自营、其次带金额的。'''

    return 0 if item['kind'] == '合作' else 1, 1 if item['pay_amount'] is None else 0

def _num(text, label):
    '''从卡片文本里取「标签 → 数值」的下一个数字行。'''

    lines = [x.strip() for x in (text or '').splitlines() if x.strip()]
    for i, line in enumerate(lines):
        if label not in line:
            continue
        for cand in lines[i + 1:i + 4]:
            pure = cand.replace(',', '').replace('¥', '').replace('￥', '')
            try:
                pass
            except ValueError:
                continue
            return float(pure.replace('万', '')) * (10000 if '万' in pure else 1)

def list_store(session, cfg, store_key, shop):
    store_name = next((x.get('name') for x in cfg.get('stores') or []
         if x.get('key') == store_key), store_key)
    compass.switch_shop(session, shop)
    compass._overview(session)
    page = session.page
    for _ in range(20):
        if page.get_by_text('正在直播', exact=False).count():
            break
        time.sleep(1)
    time.sleep(2)
    rooms = []
    seen = {}
    for card in page.evaluate(CARDS_JS):
        item = {'store': store_key, 'store_name': store_name, 'shop': shop, 'room_name': card['name'], 'kind': card.get('kind') or '', 'pay_amount': _num(card['text'], '用户支付金额'), 'viewers': _num(card['text'], '观看次数')}
        if SELF_ONLY:
            if item['kind'] == '合作':
                continue
        old = seen.get(item['room_name'])
        if old is None or _score(item) > _score(old):
            seen[item['room_name']] = item
    rooms = list(seen.values())
    return rooms

def _sheets():
    '''排班表清单：沿用老程序 accounts 里的「表名 + 链接」。'''

    path = ec_config.PROGRAM_DIR / 'app_data' / 'config.json'
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except Exception:
        return []
    return [a for a in data.get('accounts') or [] if a.get('name')]

def _slug(name, limit=20):
    s = re.sub('[^0-9A-Za-z\\u4e00-\\u9fff]+', '', name or '')
    return s[:limit] or 'room'

def _upsert_room(cfg, item, sheet_name, sheet_url):
    '''同名场次复用原来的 key，不重复堆 rooms。'''

    rooms = cfg.setdefault('rooms', [])
    for room in rooms:
        if room.get('compass_room_name') == item['room_name']:
            room.update({'name': item['room_name'], 'store': item['store'], 'sheet_account': sheet_name, 'sheet_url': sheet_url, 'compass_key': 'compass_1'})
            return room['key']
    key, base, n = f'room_{item['store']}_{_slug(item['room_name'])}', '', 2
    base = key
    while any((r.get('key') == key for r in rooms)):
        key, n = f'{base}_{n}', n + 1
    rooms.append({'key': key, 'name': item['room_name'], 'store': item['store'], 'sheet_account': sheet_name, 'sheet_url': sheet_url, 'compass_key': 'compass_1', 'compass_room_name': item['room_name'], 'confirmed': True})
    return key

def save_group(cfg, picked, sheet_name, sheet_url, name=''):
    '''把选中的场次写进 rooms，再打包成一个组。返回 (组key, 场次key列表)。'''

    keys = [_upsert_room(cfg, item, sheet_name, sheet_url) for item in picked]
    stores = sorted({r['store_name'] for r in picked})
    name = name or f'{'-'.join(stores)}-{len(picked)}间'
    gkey = f'group_{datetime.now():%Y%m%d_%H%M%S}'
    existing = {g.get('key') for g in cfg.get('groups') or []}
    base, n = gkey, 2
    while gkey in existing:
        gkey, n = f'{base}_{n}', n + 1
    cfg.setdefault('groups', []).append({'key': gkey, 'name': name, 'sheet_account': sheet_name, 'sheet_url': sheet_url, 'rooms': keys, 'created_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S')})
    ec_config.save(cfg)
    return gkey, keys

def pick_and_save(cfg, rooms):
    '''交互选 2~3 间 + 一张排班表，写成一个组。'''

    for i, r in enumerate(rooms, 1):
        pay = r['pay_amount']
        pay_text = f'¥{pay:,.2f}' if pay is not None else '-'
        print(f'  {i:>2}. [{r['store_name']}] {r['room_name']}   {pay_text}')
    raw = input('\n选择场次（回车=取消；多个用空格/逗号分隔）：').strip()
    if not raw:
        print('已取消')
        return 2
    picked = []
    for token in re.split('[\\s,，、]+', raw):
        if token:
            try:
                idx = int(token)
            except ValueError:
                print(f'跳过看不懂的：{token}')
                continue
            if not 1 <= idx <= len(rooms):
                print(f'序号超出范围：{idx}')
            elif rooms[idx - 1] not in picked:
                picked.append(rooms[idx - 1])
    if not picked:
        print('没选中任何场次')
        return 2
    sheets = _sheets()
    print('\n这个组用哪张排班表？')
    for i, s in enumerate(sheets, 1):
        url = s.get('feishu_url') or ''
        print(f'  {i}. {s.get('name')}' + ('' if url else '（没有表链接）'))
    print(f'  {len(sheets) + 1}. 手输表链接')
    choice = input('选择：').strip()
    sheet_name, sheet_url = '', ''
    if choice.isdigit():
        if 1 <= int(choice) <= len(sheets):
            sheet = sheets[int(choice) - 1]
            sheet_name = sheet.get('name') or ''
            sheet_url = (sheet.get('feishu_url') or '').strip()
            if not sheet_url:
                for r in cfg.get('rooms') or []:
                    if r.get('sheet_account') != sheet_name:
                        continue
                    if not (r.get('sheet_url') or '').strip():
                        continue
                    sheet_url = r['sheet_url'].strip()
                    int(choice)
                    break
        elif choice.isdigit() and int(choice) == len(sheets) + 1:
            sheet_url = input('表链接：').strip()
            sheet_name = input('表名（工作表名）：').strip()
    if not sheet_name:
        print('没选排班表，没法回填')
        return 2
    name = input('组名（回车=默认）：').strip()
    gkey, keys = save_group(cfg, picked, sheet_name, sheet_url, name)
    print(f'\n已写入组 {gkey}（{cfg['groups'][-1]['name']}），{len(keys)} 间：{'、'.join(keys)}')
    if not sheet_url:
        print('注意：这张排班表没有链接，采集能跑但不会回填。')
    print(f'采集命令：python collect.py --group {gkey}')
    return 0

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--store', default='')
    parser.add_argument('--pick', action='store_true', help='列出后在终端选 2~3 间，写成一个采集组')
    args = parser.parse_args()
    cfg = ec_config.load()
    sessions = compass.open_all(cfg)
    session = sessions[0]
    all_rooms = []
    try:
        for item in cfg.get('stores') or []:
            key = item.get('key')
            if args.store and key != args.store:
                continue
            shop = item.get('compass_shop') or item.get('name')
            try:
                rooms = list_store(session, cfg, key, shop)
            except Exception as e:
                print(f'[{item.get('name')}] 失败：{type(e).__name__}: {e}')
                continue
            all_rooms.extend(rooms)
            print(f'\n== {item.get('name')}（{shop}）正在直播 {len(rooms)} 间 ==')
            if args.pick:
                continue
            for i, r in enumerate(rooms, 1):
                pay = r['pay_amount']
                pay_text = f'¥{pay:,.2f}' if pay is not None else '-'
                print(f'  {i}. {r['room_name']}   用户支付 {pay_text}')
    finally:
        compass.close_all(sessions)
    OUT.mkdir(exist_ok=True)
    path = OUT / f'live_{datetime.now():%Y%m%d_%H%M%S}.json'
    path.write_text(json.dumps(all_rooms, ensure_ascii=False, indent=2), encoding='utf-8')
    print(f'\n共 {len(all_rooms)} 间，结果：{path}')
    if args.pick and all_rooms:
        print('\n可选场次：')
        return pick_and_save(cfg, all_rooms)
    return 0

if __name__ == '__main__':
    sys.exit(main())
