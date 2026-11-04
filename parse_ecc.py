#!/usr/bin/env python3
# gpu-infra-probe 解析层：nvidia-smi -q -d ECC
#
# nvidia-smi 的 ECC 输出有两种常见形态，这里都要兼容：
#   旧（A100 时代的驱动）：
#       Aggregate
#           Single Bit
#               Device Memory : 3
#           Double Bit
#               Device Memory : 1
#   新（较新驱动）：
#       ECC Errors
#           Aggregate
#               DRAM Uncorrectable : 0
#               SRAM Correctable   : 0
#
# 另外必须区分 Volatile（本次上电计数）与 Aggregate（终身累计）。
# Aggregate 计数永不清零，只看它会让「两年前的一次报错」永久告警。

import re
import sys
import json
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent / "data"

GPU_BLOCK_RE = re.compile(r'(?m)^(?=GPU [0-9a-fA-F]{8}:)')
SECTION_NAMES = ('Volatile', 'Aggregate')


def _split_sections(block):
    """按 Volatile / Aggregate 标题切段，返回 {'volatile': text, 'aggregate': text}"""
    sections = {}
    current = None
    buf = []

    def flush():
        if current is not None:
            sections[current] = '\n'.join(buf)

    for line in block.splitlines():
        name = line.strip()
        if name in SECTION_NAMES:
            flush()
            current = name.lower()
            buf = []
        elif current is not None:
            buf.append(line)
    flush()
    return sections


def _sum_errors(text):
    """统计一个段落里的可纠正 / 不可纠正计数

    段落内可能出现两种结构：
      - 子标题 + 键值：Single Bit / Device Memory : 3
      - 扁平键值：DRAM Uncorrectable : 0
    """
    correctable = 0
    uncorrectable = 0
    parsed = False
    header = ''

    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        m = re.match(r'^(.*?)\s*:\s*(\d+)$', s)
        if not m:
            header = s.lower()
            continue
        label = (header + ' ' + m.group(1)).lower()
        value = int(m.group(2))
        parsed = True
        # 注意：'uncorrectable' 里也包含 'correctable'，必须先判不可纠正
        if 'uncorrectable' in label or 'double' in label:
            uncorrectable += value
        elif 'correctable' in label or 'single' in label:
            correctable += value

    return {'parsed': parsed, 'correctable': correctable, 'uncorrectable': uncorrectable}


def parse_ecc_text(content):
    """解析整份 ECC 输出，返回 [{'pci_bus_id','ecc_mode','volatile','aggregate'}, ...]"""
    parts = GPU_BLOCK_RE.split(content or '')
    gpus = []

    for part in parts[1:]:
        m = re.match(r'GPU ([0-9a-fA-F:\.]+)', part)
        if not m:
            continue
        bus_id = m.group(1)
        sections = _split_sections(part)
        mode = re.search(r'^[ \t]*Current[ \t]*:[ \t]*(\S+)', part, re.MULTILINE)
        gpus.append({
            'pci_bus_id': bus_id,
            'ecc_mode': mode.group(1).strip() if mode else None,
            'volatile': _sum_errors(sections.get('volatile', '')),
            'aggregate': _sum_errors(sections.get('aggregate', '')),
        })

    return gpus


def find_latest(data_dir, pattern):
    files = sorted(Path(data_dir).glob(pattern), reverse=True)
    return files[0] if files else None


def main(data_dir=None):
    """读取最新 ecc_errors_*.txt，写出 data/gpu_ecc.json。成功返回 True"""
    data_dir = Path(data_dir) if data_dir else DATA_DIR

    latest = find_latest(data_dir, 'ecc_errors_*.txt')
    if not latest:
        print(f'[ERROR] 未找到 ecc_errors_*.txt（目录：{data_dir}），请先执行 collect.sh')
        return False

    content = latest.read_text(encoding='utf-8', errors='replace')
    gpus = parse_ecc_text(content)

    out_path = data_dir / 'gpu_ecc.json'
    with open(out_path, 'w', encoding='utf-8') as f:
        json.dump({'gpus': gpus}, f, indent=2, ensure_ascii=False)

    if not gpus:
        # 不是失败：vGPU / 不支持 ECC 的卡、或采集时无 nvidia-smi，属于已知情况
        print('ECC 解析：本机无可用 ECC 数据（vGPU 或不支持 ECC），已标注为 N/A')
    else:
        print(f'ECC 解析完成：{len(gpus)} 张 GPU')
        for gpu in gpus:
            agg = gpu['aggregate']
            vol = gpu['volatile']
            print(f"  - {gpu['pci_bus_id']}: 累计 可纠正 {agg['correctable']} / 不可纠正 {agg['uncorrectable']}"
                  f" | 本次上电 可纠正 {vol['correctable']} / 不可纠正 {vol['uncorrectable']}")
    print(f'  -> JSON 已写出: {out_path}')
    return True


if __name__ == '__main__':
    sys.exit(0 if main() else 1)
