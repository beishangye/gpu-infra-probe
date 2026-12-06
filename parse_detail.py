#!/usr/bin/env python3
# gpu-infra-probe 解析层：nvidia-smi -q 文本
#
# 关键点：nvidia-smi -q 会为每张卡输出一个 "GPU 00000000:XX:00.0" 段落，
# 必须按段落切分后逐卡解析，否则多卡机器只会读到第 1 张卡的数据。

import re
import csv
import sys
import json
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent / "data"

# "GPU 00000000:07:00.0" 段落起始位置
GPU_BLOCK_RE = re.compile(r'(?m)^(?=GPU [0-9a-fA-F]{8}:)')


def _search(pattern, text):
    """在文本中取第一个分组的匹配值，找不到返回 None"""
    m = re.search(pattern, text, re.MULTILINE)
    return m.group(1).strip() if m else None


def _first(patterns, text):
    """按顺序尝试多个正则，返回第一个命中的值

    驱动的字段名会变（R580 把 Power Draw 拆成 Average / Instantaneous），
    按「越精确越靠前」的顺序依次尝试，比写一个大正则更好维护。
    """
    for pattern in patterns:
        value = _search(pattern, text)
        if value is not None:
            return value
    return None


def _extract_section(block, name):
    """提取 "FB Memory Usage" 这类段落下的键值对，返回 dict"""
    pattern = re.compile(
        r'(?m)^[ \t]*' + re.escape(name) + r'[ \t]*$\n((?:[ \t]+\S.*:\s*.*\n?)+)'
    )
    m = pattern.search(block)
    if not m:
        return {}
    result = {}
    for line in m.group(1).splitlines():
        km = re.match(r'[ \t]+(\S.*?):\s*(.+)$', line)
        if km:
            result[km.group(1).strip()] = km.group(2).strip()
    return result


def _extract_retired(block):
    """取 Retired Pages 段里的 Pending 值

    优先按段落解析；不同驱动/型号的段落里可能夹着 Failure Occurred 等额外行，
    段落解析失败时再退一步：找 "Retired Pages" 之后第一个独立的 "Pending :"。
    注意不能匹配 "Pending Page Blacklist"，所以 Pending 后面只允许空白再跟冒号。
    """
    pending = _extract_section(block, 'Retired Pages').get('Pending')
    if pending:
        return pending
    m = re.search(r'Retired Pages[^\n]*\n(?:[^\n]*\n)*?[ \t]*Pending[ \t]*:[ \t]*(\S+)', block)
    return m.group(1) if m else None


def _extract_link(block):
    """提取 PCIe 链路的「最大能力」与「当前协商值」

    不同驱动版本的字段形态不一样，这里按可靠性依次尝试：
      1) GPU Link Info 下的嵌套格式：PCIe Generation / Max / Current
      2) 扁平格式：PCIe Generation : 4 / Link Width : 16x
      3) 部分驱动的 Device Current PCIe Link Gen / Width
    拿到 Max 与 Current 才能判断链路是否降速（x16 掉 x8 是最常见的隐性故障）。
    """
    info = {}

    m = re.search(r'PCIe Generation\s*\n\s*Max\s*:\s*(\S+)\s*\n\s*Current\s*:\s*(\S+)', block)
    if m:
        info['pcie_gen_max'], info['pcie_gen_current'] = m.group(1), m.group(2)

    m = re.search(r'Link Width\s*\n\s*Max\s*:\s*(\S+)\s*\n\s*Current\s*:\s*(\S+)', block)
    if m:
        info['link_width_max'], info['link_width_current'] = m.group(1), m.group(2)

    flat_gen = _search(r'^[ \t]*PCIe Generation[ \t]*:[ \t]*(\S+)', block)
    if flat_gen:
        info.setdefault('pcie_gen_max', flat_gen)
        info.setdefault('pcie_gen_current', flat_gen)

    cur_gen = _search(r'^[ \t]*Device Current PCIe Link Gen[ \t]*:[ \t]*(\S+)', block)
    if cur_gen:
        info['pcie_gen_current'] = cur_gen

    flat_width = _search(r'^[ \t]*Link Width[ \t]*:[ \t]*(\S+)', block)
    if flat_width:
        info.setdefault('link_width_max', flat_width)
        info.setdefault('link_width_current', flat_width)

    cur_width = _search(r'^[ \t]*Device Current PCIe Link Width[ \t]*:[ \t]*(\S+)', block)
    if cur_width:
        info['link_width_current'] = cur_width

    return info


def parse_gpu_block(bus_id, block, index):
    """解析单个 GPU 段落"""
    fb_mem = _extract_section(block, 'FB Memory Usage')
    gpu = {
        'index': index,
        'pci_bus_id': bus_id,
        'product_name': _search(r'^[ \t]*Product Name[ \t]*:[ \t]*(.+)$', block),
        # R580 起字段是 "GPU UUID"，旧驱动是 "UUID"
        'uuid': _first([
            r'^[ \t]*GPU UUID[ \t]*:[ \t]*(.+)$',
            r'^[ \t]*UUID[ \t]*:[ \t]*(.+)$',
        ], block),
        'performance_state': _search(r'^[ \t]*Performance State[ \t]*:[ \t]*(.+)$', block),
        'gpu_current_temp': _search(r'^[ \t]*GPU Current Temp[ \t]*:[ \t]*(.+)$', block),
        # R580 拆成 Instantaneous / Average，旧驱动只有 Power Draw。
        # 取瞬时值：它和 nvidia-smi 顶部那张表的 Pwr:Usage 一致，对负载最敏感。
        'power_draw': _first([
            r'^[ \t]*Instantaneous Power Draw[ \t]*:[ \t]*(.+)$',
            r'^[ \t]*Average Power Draw[ \t]*:[ \t]*(.+)$',
            r'^[ \t]*Power Draw[ \t]*:[ \t]*(.+)$',
        ], block),
        'power_limit': _first([
            r'^[ \t]*Current Power Limit[ \t]*:[ \t]*(.+)$',
            r'^[ \t]*Power Limit[ \t]*:[ \t]*(.+)$',
        ], block),
        # R580 上 --query-gpu=retired_pages.pending 会返回 [N/A]（A10 实测），
        # 只有 -q 的 "Retired Pages" 段里还有真实值，这里先取一份备用
        'retired_pending': _extract_retired(block),
        'fb_memory_usage': {
            'total': fb_mem.get('Total'),
            'used': fb_mem.get('Used'),
            'free': fb_mem.get('Free'),
        },
    }
    gpu.update(_extract_link(block))
    return gpu


def split_gpu_blocks(content):
    """把 nvidia-smi -q 全文按 GPU 段落切开，返回 [(bus_id, block), ...]"""
    parts = GPU_BLOCK_RE.split(content)
    blocks = []
    for part in parts[1:]:
        m = re.match(r'GPU ([0-9a-fA-F:\.]+)', part)
        if m:
            blocks.append((m.group(1), part))
    return blocks


def parse_detail(txt_path):
    """解析整份 nvidia-smi -q 输出，返回 {driver_version, cuda_version, gpus: [...]}"""
    content = Path(txt_path).read_text(encoding='utf-8', errors='replace')

    blocks = split_gpu_blocks(content)
    if blocks:
        gpus = [parse_gpu_block(bus_id, block, i) for i, (bus_id, block) in enumerate(blocks)]
    else:
        # 无 GPU 占位数据（采集阶段没检测到 nvidia-smi）：仍产出一条记录，
        # 让整条流水线可以跑通，但各字段均为 N/A，健康分会是 N/A 而不是 100。
        gpus = [parse_gpu_block(None, content, 0)]

    attached = _search(r'^[ \t]*Attached GPUs[ \t]*:[ \t]*(\d+)', content)

    return {
        'driver_version': _search(r'^[ \t]*Driver Version[ \t]*:[ \t]*(.+)$', content),
        'cuda_version': _search(r'^[ \t]*CUDA Version[ \t]*:[ \t]*(.+)$', content),
        'attached_gpus': int(attached) if attached else len(gpus),
        'gpus': gpus,
    }


def _load_pcie_links(data_dir):
    """读 pcie_link_*.csv，补上 -q 里拿不到的「主机侧能力」

    nvidia-smi -q 的 GPU Link Info 只给「协商后的 Max / Current」，
    判断不了「卡能跑 Gen5、槽位只给 Gen3」这种情况。hostmax 只有
    --query-gpu=pcie.link.gen.hostmax 能给。
    返回 {index: {pcie_gen_gpumax, pcie_gen_hostmax, ...}}，失败返回空字典。
    """
    path = find_latest(data_dir, 'pcie_link_*.csv')
    if not path:
        return {}
    try:
        text = path.read_text(encoding='utf-8', errors='replace').strip()
    except OSError:
        return {}
    if not text or text.startswith('N/A'):
        return {}

    links = {}
    for row in csv.reader(text.splitlines()):
        row = [c.strip() for c in row]
        if not row or row[0].lower() == 'index':
            continue  # 表头（collect.sh 用 noheader，这里兼容带表头的情况）
        try:
            index = int(row[0])
        except (ValueError, IndexError):
            continue
        if len(row) < 7:
            continue
        links[index] = {
            'pcie_gen_gpumax': _num_or_none(row[2]),
            'pcie_gen_gpucurrent': _num_or_none(row[3]),
            'pcie_gen_hostmax': _num_or_none(row[4]),
            'link_width_max': _num_or_none(row[5]),
            'link_width_current': _num_or_none(row[6]),
        }
    return links


def _num_or_none(value):
    """'16' / '5' -> int；'N/A' / '[N/A]' -> None"""
    m = re.search(r'\d+', str(value or ''))
    return int(m.group(0)) if m else None


def find_latest(data_dir, pattern):
    files = sorted(Path(data_dir).glob(pattern), reverse=True)
    return files[0] if files else None


def main(data_dir=None):
    """读取最新 gpu_detail_*.txt，写出 data/gpu_detail.json。成功返回 True"""
    data_dir = Path(data_dir) if data_dir else DATA_DIR

    latest = find_latest(data_dir, 'gpu_detail_*.txt')
    if not latest:
        print(f'[ERROR] 未找到 gpu_detail_*.txt（目录：{data_dir}），请先执行 collect.sh')
        return False

    info = parse_detail(latest)

    # 合并 PCIe 链路能力：hostmax / gpumax 只有 --query-gpu 能拿到
    links = _load_pcie_links(data_dir)
    for gpu in info['gpus']:
        extra = links.get(gpu.get('index'))
        if not extra:
            continue
        gpu['pcie_gen_gpumax'] = extra.get('pcie_gen_gpumax')
        gpu['pcie_gen_hostmax'] = extra.get('pcie_gen_hostmax')
        # -q 没解析出宽度时，用 query 的值兜底
        if gpu.get('link_width_max') is None and extra.get('link_width_max'):
            gpu['link_width_max'] = f"{extra['link_width_max']}x"
        if gpu.get('link_width_current') is None and extra.get('link_width_current'):
            gpu['link_width_current'] = f"{extra['link_width_current']}x"

    out_path = data_dir / 'gpu_detail.json'
    with open(out_path, 'w', encoding='utf-8') as f:
        json.dump(info, f, indent=2, ensure_ascii=False)

    print(f"详情解析完成：{len(info['gpus'])} 张 GPU（驱动 {info.get('driver_version') or 'N/A'}）")
    for gpu in info['gpus']:
        name = gpu.get('product_name') or 'N/A'
        print(f"  - [{gpu['index']}] {name} | {gpu.get('gpu_current_temp') or 'N/A'}"
              f" | {gpu.get('power_draw') or 'N/A'} | {gpu.get('performance_state') or 'N/A'}")
    print(f'  -> JSON 已写出: {out_path}')
    return True


if __name__ == '__main__':
    sys.exit(0 if main() else 1)
