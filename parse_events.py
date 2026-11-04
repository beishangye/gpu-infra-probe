#!/usr/bin/env python3
# gpu-infra-probe 解析层：内核日志 Xid 事件 + retired_pages 状态
#
# Xid 是判断 GPU 硬件故障最直接的证据（NVRM: Xid (PCI:0000:07:00): 79 ...），
# retired_pages.pending = Yes 则表示有显存页被永久退休，基本等价于「该送修」。
# 这两项把巡检从「看温度猜」变成「有证据链」。

import re
import sys
import csv
import json
import io
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent / "data"

# nvidia-smi 用 8 位 domain（00000000:07:00.0），dmesg 用 4 位（0000:07:00），
# 统一归一化成 "bus:device"，两边才能对上。
BUS_RE = re.compile(r'([0-9a-fA-F]{1,8}):([0-9a-fA-F]{2}):([0-9a-fA-F]{2})(?:\.[0-9a-fA-F])?')

# NVRM: Xid (PCI:0000:07:00): 79, pid=1234, GPU has fallen off the bus.
XID_RE = re.compile(r'Xid\s*\(PCI:([0-9a-fA-F:\.]+)\):\s*(\d+)')

# dmesg -T 的时间前缀：[Thu Aug 21 10:00:00 2026]
TIME_RE = re.compile(r'^\[([^\]]+)\]')

NA_MARKER = 'N/A'


def normalize_bus(value):
    """把任意格式的 PCI 地址归一化成 'bus:device'（小写），用于跨数据源关联"""
    if not value:
        return None
    m = BUS_RE.search(str(value))
    if not m:
        return None
    return f'{m.group(2).lower()}:{m.group(3).lower()}'


def parse_xid_log(text):
    """从内核日志中提取 Xid 事件"""
    events = []
    for line in (text or '').splitlines():
        m = XID_RE.search(line)
        if not m:
            continue
        bus = normalize_bus(m.group(1))
        if not bus:
            continue
        t = TIME_RE.match(line.strip())
        events.append({
            'pci': bus,
            'xid': int(m.group(2)),
            'time': t.group(1).strip() if t else None,
            'raw': line.strip()[:200],
        })
    return events


def parse_retired_csv(text):
    """解析 nvidia-smi --query-gpu=index,pci.bus_id,retired_pages.pending 的 CSV"""
    text = (text or '').strip()
    if not text or text.startswith(NA_MARKER):
        return {}

    reader = csv.DictReader(io.StringIO(text))
    retired = {}
    for row in reader:
        row = {(k or '').strip(): (v or '').strip() for k, v in row.items()}
        bus = normalize_bus(row.get('pci.bus_id'))
        value = row.get('retired_pages.pending')
        if bus and value:
            retired[bus] = value
    return retired


def find_latest(data_dir, pattern):
    files = sorted(Path(data_dir).glob(pattern), reverse=True)
    return files[0] if files else None


def _read(data_dir, pattern):
    path = find_latest(data_dir, pattern)
    if not path:
        return None
    try:
        return path.read_text(encoding='utf-8', errors='replace')
    except OSError:
        return None


def build_events(data_dir):
    """汇总 Xid 与 retired_pages，返回可直接落盘的 dict"""
    xid_text = _read(data_dir, 'xid_*.log')
    # 文件存在且不含 N/A 标记 → 说明内核日志真的读到了（读到但没有 Xid 也是有效的「无记录」）
    xid_available = xid_text is not None and not xid_text.strip().startswith(NA_MARKER)
    events = parse_xid_log(xid_text) if xid_available else []

    retired = parse_retired_csv(_read(data_dir, 'gpu_retired_*.csv'))

    return {
        'xid_available': xid_available,
        'events': events,
        'retired': retired,
    }


def main(data_dir=None):
    """读取最新 Xid 日志与 retired_pages CSV，写出 data/gpu_events.json"""
    data_dir = Path(data_dir) if data_dir else DATA_DIR

    data = build_events(data_dir)

    out_path = data_dir / 'gpu_events.json'
    with open(out_path, 'w', encoding='utf-8') as f:
        json.dump(data, f, indent=2, ensure_ascii=False)

    if not data['xid_available']:
        print('Xid 解析：内核日志不可读（dmesg 需要 root 权限），已标注为 N/A')
    else:
        print(f"Xid 解析完成：{len(data['events'])} 条事件")
        for event in data['events'][-5:]:
            print(f"  - {event['time'] or '时间未知'} | PCI {event['pci']} | Xid {event['xid']}")

    if data['retired']:
        flagged = [bus for bus, value in data['retired'].items() if str(value).lower() == 'yes']
        print(f"Retired Pages：{len(data['retired'])} 张卡有数据"
              + (f"，其中 {len(flagged)} 张有待处理退休页" if flagged else "，均无待处理退休页"))
    else:
        print('Retired Pages：无数据（字段不可用或 vGPU）')

    print(f'  -> JSON 已写出: {out_path}')
    return True


if __name__ == '__main__':
    sys.exit(0 if main() else 1)
