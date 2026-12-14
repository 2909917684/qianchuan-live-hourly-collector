'''运行事件 + 指标汇总（RSI 窄版的第一层：先有观测，才谈改进）。

每次采集落一行 JSON 到 app_data/live/events.jsonl：
  值守/单间的千川、罗盘、老窗口采集，成功失败都记。
只记"发生了什么"，不记 Token、不记接口原文；事件写不进去也不能影响采集。

events.jsonl 超过 5MB 自动滚成 .1 / .2（最多留两份，旧的删掉）。
'''

import json
import os
import statistics
from collections import Counter
from datetime import datetime, timedelta
import ec_config
EVENTS = ec_config.DATA / 'events.jsonl'
MAX_BYTES = 5242880
KEEP_ROTATED = 2
TS_FMT = '%Y-%m-%d %H:%M:%S'
TIMING = ec_config.DATA / 'timing.jsonl'
TIMING_MAX_BYTES = 2097152
_ROUND = {'id': ''}

def _rotate_if_needed():
    try:
        if not EVENTS.exists() or EVENTS.stat().st_size < MAX_BYTES:
            return
        for idx in range(KEEP_ROTATED, 0, -1):
            src = EVENTS.with_suffix(f'.jsonl.{idx}')
            if not src.exists():
                continue
            if idx == KEEP_ROTATED:
                src.unlink(missing_ok=True)
            else:
                os.replace(src, EVENTS.with_suffix(f'.jsonl.{idx + 1}'))
        os.replace(EVENTS, EVENTS.with_suffix('.jsonl.1'))
        return
    except OSError:
        return

def record(kind, **fields):
    '''记一条事件。永远不抛异常：采集比日志重要。'''

    rec = {'at': datetime.now().strftime(TS_FMT), 'kind': str(kind or '')}
    for key, value in (fields or {}).items():
        if value is None:
            continue
        if isinstance(value, (str, int, float, bool)):
            rec[key] = value
        else:
            rec[key] = str(value)
    try:
        EVENTS.parent.mkdir(parents=True, exist_ok=True)
        _rotate_if_needed()
        with open(EVENTS, 'a', encoding='utf-8') as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + '\n')
    except Exception:
        return
    return rec

def begin_round(round_id=None):
    '''给本轮采集起一个编号，后面所有分段耗时都挂在它下面。'''

    _ROUND['id'] = round_id or datetime.now().strftime('%Y%m%d_%H%M%S')
    return _ROUND['id']

def timing(stage, seconds, room='', **fields):
    '''记一条分段耗时（毫秒精度）到 timing.jsonl。

    只做观测：不改采集行为、不参与重试；写不进去也不能影响采集。
    '''

    try:
        rec = {'at': datetime.now().strftime(TS_FMT), 'round': _ROUND.get('id') or '', 'stage': str(stage), 'room': str(room or ''), 'ms': int(round(float(seconds) * 1000))}
        for key, value in (fields or {}).items():
            if value is None:
                continue
            rec[key] = value if isinstance(value, (str, int, float, bool)) else str(value)
        TIMING.parent.mkdir(parents=True, exist_ok=True)
        if TIMING.exists() and TIMING.stat().st_size >= TIMING_MAX_BYTES:
            os.replace(TIMING, TIMING.with_suffix('.jsonl.1'))
        with open(TIMING, 'a', encoding='utf-8') as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + '\n')
    except Exception:
        return
    return rec

def _paths():
    '''当前文件 + 滚动出来的旧文件（新的在前）。'''

    out = []
    for idx in range(1, KEEP_ROTATED + 1):
        p = EVENTS.with_suffix(f'.jsonl.{idx}')
        if p.exists():
            out.append(p)
    if EVENTS.exists():
        out.append(EVENTS)
    return out

def load(days=7):
    '''读最近 N 天的事件（按时间升序）。坏行跳过，不整份报废。'''

    cutoff = datetime.now() - timedelta(days=max(1, int(days)))
    rows = []
    for path in _paths():
        try:
            with open(path, 'r', encoding='utf-8', errors='replace') as fh:
                for line in fh:
                    line = line.strip()
                    if line:
                        try:
                            rec = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        try:
                            try:
                                at = datetime.strptime(rec.get('at', ''), TS_FMT)
                            except ValueError:
                                continue
                        finally:
                            pass
                        if at >= cutoff:
                            rows.append(rec)
        except OSError:
            continue
        try:
            pass
        except OSError:
            continue
    rows.sort(key=(lambda r: r.get('at', '')))
    return rows

def _p95(values):
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1))))
    return float(ordered[idx])

def _label(rec):
    return rec.get('room_name') or rec.get('room') or rec.get('account') or '未命名'

def _error_key(rec):
    text = str(rec.get('error') or '').strip()
    if not text:
        return ''
    return text.replace('\n', ' ')[:80]

def is_offline(rec):
    '''页面明确说"已结束 / 未开播 / offline" —— 这是正常状态，不算故障。'''

    text = str(rec.get('error') or '')
    return any((word in text for word in ('已结束', '未开播', 'offline', '没在播', '不在播')))

def summary(days=7):
    '''按直播间 + 全局汇总：轮次、成功率、平均/P95 耗时、主要失败。

    成功率只算采集本身（room / compass / window）：API 快照和自愈事件
    是旁路信息，混进来会把正常采集的比率拉歪。
    '''

    rows = load(days)
    total = len(rows)
    collect_rows = [r for r in rows
         if r.get('kind') in ('room', 'compass', 'window')]
    skipped = sum((1 for r in collect_rows if not r.get('ok') if is_offline(r)))
    counted = [r for r in collect_rows if not is_offline(r)]
    ok_count = sum((1 for r in counted if r.get('ok')))
    seconds = [float(r['seconds']) for r in counted
         if isinstance(r.get('seconds'), (int, float))]
    groups = {}
    for rec in counted:
        key = _label(rec)
        groups.setdefault(key, []).append(rec)
    rooms = []
    for label, items in groups.items():
        done = [r for r in items if r.get('ok')]
        fails = [r for r in items if not r.get('ok')]
        secs = [float(r['seconds']) for r in items
             if isinstance(r.get('seconds'), (int, float))]
        errors = Counter((_error_key(r) for r in fails if _error_key(r)))
        rooms.append({'room': label, 'runs': len(items), 'ok': len(done), 'fail': len(fails), 'partial': sum((1 for r in items if r.get('partial'))), 'rate': len(done) / len(items) if items else 0.0, 'avg_s': round(statistics.fmean(secs), 1) if secs else 0.0, 'p95_s': round(_p95(secs), 1), 'top_errors': errors.most_common(3)})
        continue
    rooms.sort(key=(lambda r: (r['rate'], -r['runs'])))
    all_errors = Counter((_error_key(r) for r in counted
         if not r.get('ok') and _error_key(r)))
    return {'days': int(days), 'total': total, 'collected': len(collect_rows), 'counted': len(counted), 'skipped': skipped, 'ok': ok_count, 'rate': ok_count / len(counted) if counted else 0.0, 'avg_s': round(statistics.fmean(seconds), 1) if seconds else 0.0, 'rooms': rooms, 'top_errors': all_errors.most_common(5), 'kinds': dict(Counter((r.get('kind') for r in rows))), 'api_failed': sum((1 for r in rows
         if r.get('kind') == 'api' and not r.get('ok'))), 'selftune': sum((1 for r in rows if r.get('kind') == 'selftune'))}

if __name__ == '__main__':
    import sys
    days = int(sys.argv[1]) if len(sys.argv) > 1 else 7
    print(json.dumps(summary(days), ensure_ascii=False, indent=2))
