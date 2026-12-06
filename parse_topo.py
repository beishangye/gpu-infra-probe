#!/usr/bin/env python3
# gpu-infra-probe 解析层：nvidia-smi topo -m 拓扑矩阵
#
# 真机（H200 8 卡）踩到的三个坑，都在这里兜住：
#   1. nvidia-smi 输出的表头带 ANSI 下划线转义（\x1b[4mGPU0），
#      直接 strip().startswith('GPU0') 判断会失败，于是把第一行**数据**
#      当成了表头 → 只剩一列 GPU0，拓扑图变成一堆孤立节点。
#   2. 多卡机的矩阵里夹着 NIC 列，CPU Affinity / NUMA Affinity 的列号
#      不能靠「1 + GPU 列数」算，必须按表头里的实际位置取。
#   3. 表头里的 "CPU Affinity" 会被 split() 拆成两个 token，需要合并回逻辑列。

import re
import sys
import json
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent / "data"

# 拓扑矩阵单元格含义（NV 后面会跟链路数，如 NV12 / NV18，按前缀归类）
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

# 合法的矩阵单元格：X / NV18 / PIX / PXB / PHB / NODE / SYS / N/A
LINK_CELL_RE = re.compile(r'^(X|NV\d*|PIX|PXB|PHB|NODE|SYS|N/A)$')
GPU_COL_RE = re.compile(r'^GPU\d+$')

# ANSI CSI 序列（颜色、下划线等），采集文件里可能出现
ANSI_RE = re.compile(r'\x1b\[[0-9;]*[A-Za-z]')


def _strip_ansi(text):
    """去掉 ANSI 转义序列

    nvidia-smi topo -m 的表头会带下划线转义（\\x1b[4m），不清掉的话
    "GPU0" 前面的转义会让所有按列名匹配的逻辑失效。
    """
    return ANSI_RE.sub('', text)


def _logical_columns(tokens):
    """把被空格拆散的表头合并成逻辑列名

    "CPU Affinity" / "NUMA Affinity" / "GPU NUMA ID" 会被 split() 拆成
    2~3 个 token，这里还原成一个列名，后面才能按列名取下标。
    """
    cols = []
    i = 0
    while i < len(tokens):
        if tokens[i].startswith('CPU') and i + 1 < len(tokens) and tokens[i + 1].startswith('Affinity'):
            cols.append('CPU Affinity')
            i += 2
        elif tokens[i].startswith('NUMA') and i + 1 < len(tokens) and tokens[i + 1].startswith('Affinity'):
            cols.append('NUMA Affinity')
            i += 2
        elif tokens[i] == 'GPU' and i + 2 < len(tokens) and tokens[i + 1] == 'NUMA' and tokens[i + 2] == 'ID':
            cols.append('GPU NUMA ID')
            i += 3
        else:
            cols.append(tokens[i])
            i += 1
    return cols


def empty_topo():
    """没有拓扑数据时的空结构（无 GPU / vGPU / 采集失败）"""
    return {'gpu_list': [], 'matrix': {}, 'link_types': LINK_TYPE_MAP, 'available': False}


def _find_header(lines):
    """返回 (表头 token 列表, 第一条数据行的下标)

    判定数据行靠「首列是 GPUx、第二列是链路类型」——表头第二列是 GPU1
    或 CPU，不会被误判；这样表头带不带 ANSI 转义都能找对。
    """
    data_start = None
    for i, line in enumerate(lines):
        tokens = line.split()
        if len(tokens) >= 2 and GPU_COL_RE.match(tokens[0]) and LINK_CELL_RE.match(tokens[1]):
            data_start = i
            break
    if data_start is None:
        return None, None

    for i in range(data_start - 1, -1, -1):
        if lines[i].strip():
            return lines[i].split(), data_start

    return None, None


def parse_topo(txt_path):
    """解析 nvidia-smi topo -m 输出，返回 {'gpu_list','matrix','link_types','available'}"""
    raw = Path(txt_path).read_text(encoding='utf-8', errors='replace')
    lines = [_strip_ansi(line) for line in raw.splitlines()]

    header_tokens, data_start = _find_header(lines)
    if not header_tokens:
        # 没有矩阵不代表出错：单卡、vGPU 或本机没有 nvidia-smi 时都可能没有
        return empty_topo()

    header = _logical_columns(header_tokens)
    gpu_columns = [h for h in header if GPU_COL_RE.match(h)]
    if not gpu_columns:
        return empty_topo()

    idx_cpu = header.index('CPU Affinity') if 'CPU Affinity' in header else None
    idx_numa = header.index('NUMA Affinity') if 'NUMA Affinity' in header else None
    idx_gpu_numa = header.index('GPU NUMA ID') if 'GPU NUMA ID' in header else None

    matrix = {}
    for line in lines[data_start:]:
        tokens = line.split()
        if len(tokens) >= 2 and GPU_COL_RE.match(tokens[0]):
            gpu_id = tokens[0]
            # 表头没有行标签列，所以「表头第 i 列」对应「数据行第 i+1 个 token」
            connections = {}
            for col in gpu_columns:
                pos = header.index(col) + 1
                connections[col] = tokens[pos] if pos < len(tokens) else 'N/A'
            node = {'connections': connections}
            if idx_cpu is not None and idx_cpu + 1 < len(tokens):
                node['cpu_affinity'] = tokens[idx_cpu + 1]
            if idx_numa is not None and idx_numa + 1 < len(tokens):
                node['numa_affinity'] = tokens[idx_numa + 1]
            if idx_gpu_numa is not None and idx_gpu_numa + 1 < len(tokens):
                node['gpu_numa_id'] = tokens[idx_gpu_numa + 1]
            matrix[gpu_id] = node
            continue
        if matrix:
            # GPU 行之后是 NIC 行 / 空行 / Legend，矩阵到此结束
            break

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
