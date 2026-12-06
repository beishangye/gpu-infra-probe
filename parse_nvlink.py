#!/usr/bin/env python3
# gpu-infra-probe 解析层：nvidia-smi nvlink -s（NVLink 链路带宽）
#
# 拓扑图回答「两张卡之间有没有 NVLink」，这个回答「连得宽不宽」：
# H200 每张卡 18 条链路，正常都是 26.562 GB/s；某条链路掉成 12.5 GB/s 或 N/A，
# 就是链路劣化 / lane 丢失的直接证据，比「有没有连线」更早发现问题。
#
# 采集输出形如：
#   GPU 0: NVIDIA H200 (UUID: GPU-4861d5e0-...)
#        Link 0: 26.562 GB/s
#        Link 1: 26.562 GB/s
#        ...
#   GPU 1: NVIDIA H200 (UUID: ...)

import re
import sys
import json
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent / "data"

GPU_RE = re.compile(r'^GPU\s+(\d+):\s*(.*?)(?:\(UUID:\s*([^)]+)\))?\s*$')
LINK_RE = re.compile(r'^\s*Link\s+(\d+):\s*(.+?)\s*$')
SPEED_RE = re.compile(r'(\d+(?:\.\d+)?)\s*GB/s', re.IGNORECASE)

NA_MARKER = 'N/A'


def _to_gbs(text):
    """'26.562 GB/s' -> 26.562；'N/A' -> None"""
    m = SPEED_RE.search(text or '')
    return float(m.group(1)) if m else None


def parse_nvlink_text(text):
    """解析 nvlink -s 输出，返回 {'available': bool, 'gpus': [...]}"""
    text = (text or '').strip()
    if not text or text.startswith(NA_MARKER):
        return {'available': False, 'gpus': []}

    gpus = []
    current = None
    for line in text.splitlines():
        if not line.strip():
            continue
        gpu_match = GPU_RE.match(line)
        if gpu_match:
            current = {
                'index': int(gpu_match.group(1)),
                'product': (gpu_match.group(2) or '').strip() or None,
                'uuid': (gpu_match.group(3) or '').strip() or None,
                'links': [],
            }
            gpus.append(current)
            continue
        if current is None:
            continue
        link_match = LINK_RE.match(line)
        if link_match:
            speed_text = link_match.group(2)
            current['links'].append({
                'id': int(link_match.group(1)),
                'speed': speed_text,
                'gbs': _to_gbs(speed_text),
            })

    for gpu in gpus:
        speeds = [lk['gbs'] for lk in gpu['links'] if lk['gbs'] is not None]
        gpu['link_count'] = len(gpu['links'])
        gpu['min_gbs'] = min(speeds) if speeds else None
        gpu['max_gbs'] = max(speeds) if speeds else None
        gpu['down_links'] = [lk['id'] for lk in gpu['links'] if lk['gbs'] is None]
        gpu['slow_links'] = [lk['id'] for lk in gpu['links']
                             if lk['gbs'] is not None and lk['gbs'] < 20]
        # 不再保留原始 links 列表的 speed 字符串，报告只用汇总值
        del gpu['links']

    return {'available': bool(gpus), 'gpus': gpus}


def find_latest(data_dir, pattern):
    files = sorted(Path(data_dir).glob(pattern), reverse=True)
    return files[0] if files else None


def main(data_dir=None):
    """读取最新 nvlink_*.txt，写出 data/gpu_nvlink.json"""
    data_dir = Path(data_dir) if data_dir else DATA_DIR

    latest = find_latest(data_dir, 'nvlink_*.txt')
    if not latest:
        print(f'[WARN] 未找到 nvlink_*.txt（目录：{data_dir}），NVLink 检查将标记为 N/A')
        data = {'available': False, 'gpus': []}
    else:
        try:
            data = parse_nvlink_text(latest.read_text(encoding='utf-8', errors='replace'))
        except OSError:
            data = {'available': False, 'gpus': []}

    if not data['available']:
        print('NVLink 解析：无数据（单卡 / vGPU / 不支持 NVLink），已标注为 N/A')
    else:
        print(f"NVLink 解析完成：{len(data['gpus'])} 张 GPU")
        for gpu in data['gpus']:
            speeds = f"{gpu['min_gbs']:.3f}~{gpu['max_gbs']:.3f} GB/s" if gpu['min_gbs'] is not None else 'N/A'
            extra = ''
            if gpu['down_links']:
                extra += f"，{len(gpu['down_links'])} 条链路不可用"
            if gpu['slow_links']:
                extra += f"，{len(gpu['slow_links'])} 条链路偏慢"
            print(f"  - GPU{gpu['index']}: {gpu['link_count']} 条链路 | {speeds}{extra}")

    out_path = data_dir / 'gpu_nvlink.json'
    with open(out_path, 'w', encoding='utf-8') as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    print(f'  -> JSON 已写出: {out_path}')
    return True


if __name__ == '__main__':
    sys.exit(0 if main() else 1)
