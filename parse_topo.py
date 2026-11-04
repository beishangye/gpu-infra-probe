#!/usr/bin/env python3
# gpu-infra-probe 解析层：nvidia-smi topo -m 拓扑矩阵

import re
import sys
import json
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent / "data"

# 拓扑矩阵单元格含义
LINK_TYPE_MAP = {
    'X': 'Self',
    'NV': 'NVLink',
    'PIX': 'PCIe Bridge',
    'PXB': 'PCIe Switch',
    'PHB': 'PCIe Host Bridge',
    'NODE': '跨 NUMA（同节点）',
    'SYS': '跨 NUMA / SMP',
    'N/A': 'Unavailable',
}


def empty_topo():
    """没有拓扑数据时的空结构（无 GPU / vGPU / 采集失败）"""
    return {'gpu_list': [], 'matrix': {}, 'link_types': LINK_TYPE_MAP, 'available': False}


def parse_topo(txt_path):
    """解析 nvidia-smi topo -m 输出，返回 {'gpu_list','matrix','link_types','available'}"""
    lines = Path(txt_path).read_text(encoding='utf-8', errors='replace').splitlines()

    # 矩阵从包含 GPU0 表头的那一行开始
    start = None
    for i, line in enumerate(lines):
        if line.strip().startswith('GPU0'):
            start = i
            break
    if start is None:
        # 没有矩阵不代表出错：单卡、vGPU 或本机没有 nvidia-smi 时都可能没有
        return empty_topo()

    header = lines[start].split()
    gpu_columns = [h for h in header if re.match(r'^GPU\d+$', h)]

    rows = []
    for line in lines[start + 1:]:
        parts = line.split()
        if parts and re.match(r'^GPU\d+$', parts[0]):
            rows.append(parts)
        elif rows and not line.strip():
            # 空行之后是 Legend，矩阵结束
            break

    matrix = {}
    for row in rows:
        gpu_id = row[0]
        connections = {}
        for j, target in enumerate(gpu_columns):
            if gpu_id == target:
                connections[target] = 'X'
            else:
                connections[target] = row[j + 1] if j + 1 < len(row) else 'N/A'
        base = 1 + len(gpu_columns)
        matrix[gpu_id] = {
            'connections': connections,
            'cpu_affinity': row[base] if base < len(row) else None,
            'numa_affinity': row[base + 1] if base + 1 < len(row) else None,
        }

    return {
        'gpu_list': gpu_columns,
        'matrix': matrix,
        'link_types': LINK_TYPE_MAP,
        'available': bool(matrix),
    }


def find_latest(data_dir, pattern):
    files = sorted(Path(data_dir).glob(pattern), reverse=True)
    return files[0] if files else None


def main(data_dir=None):
    """读取最新 topology_*.txt，写出 data/gpu_topology.json"""
    data_dir = Path(data_dir) if data_dir else DATA_DIR

    latest = find_latest(data_dir, 'topology_*.txt')
    if not latest:
        print(f'[ERROR] 未找到 topology_*.txt（目录：{data_dir}），请先执行 collect.sh')
        return False

    topo = parse_topo(latest)
    if not topo.get('matrix'):
        print('[WARN] 拓扑矩阵为空（单卡 / vGPU / 未采集到），报告中将不显示拓扑图')

    out_path = data_dir / 'gpu_topology.json'
    with open(out_path, 'w', encoding='utf-8') as f:
        json.dump(topo, f, indent=2, ensure_ascii=False)

    print(f"拓扑解析完成，共 {len(topo['gpu_list'])} 张 GPU")
    for gpu_id, data in topo['matrix'].items():
        peers = [f'{k}={v}' for k, v in data['connections'].items() if v != 'X']
        print(f"  - {gpu_id}: {', '.join(peers) if peers else '单卡 / 无互联'}")
    print(f'  -> JSON 已写出: {out_path}')
    return True


if __name__ == '__main__':
    sys.exit(0 if main() else 1)
