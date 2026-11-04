#!/usr/bin/env python3
# gpu-infra-probe 解析层：nvidia-smi --query-gpu 输出的 CSV

import csv
import sys
import json
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent / "data"


def parse_gpu_basic(csv_path):
    """解析 nvidia-smi --query-gpu 输出的 CSV，返回 list[dict]"""
    with open(csv_path, 'r', encoding='utf-8', errors='replace') as f:
        rows = list(csv.DictReader(f))
    # nvidia-smi 的表头字段带空格（如 " memory.total"），统一去掉
    return [{k.strip(): (v or '').strip() for k, v in row.items() if k} for row in rows]


def merge_usage(gpus, usage_csv):
    """把 usage CSV（显存使用 / 温度 / 功耗）按 index 合并进基础信息"""
    if not usage_csv or not Path(usage_csv).exists():
        return gpus

    with open(usage_csv, 'r', encoding='utf-8', errors='replace') as f:
        usage = {}
        for row in csv.DictReader(f):
            row = {k.strip(): (v or '').strip() for k, v in row.items() if k}
            if row.get('index'):
                usage[row['index']] = row

    for gpu in gpus:
        extra = usage.get(gpu.get('index'))
        if not extra:
            continue
        for key, value in extra.items():
            gpu.setdefault(key, value)
    return gpus


def find_latest(data_dir, pattern):
    files = sorted(Path(data_dir).glob(pattern), reverse=True)
    return files[0] if files else None


def main(data_dir=None):
    """读取最新 gpu_basic_*.csv，写出 data/gpu_info.json"""
    data_dir = Path(data_dir) if data_dir else DATA_DIR

    latest = find_latest(data_dir, 'gpu_basic_*.csv')
    if not latest:
        print(f'[ERROR] 未找到 gpu_basic_*.csv（目录：{data_dir}），请先执行 collect.sh')
        return False

    gpus = parse_gpu_basic(latest)
    gpus = merge_usage(gpus, find_latest(data_dir, 'gpu_usage_*.csv'))

    out_path = data_dir / 'gpu_info.json'
    with open(out_path, 'w', encoding='utf-8') as f:
        json.dump(gpus, f, indent=2, ensure_ascii=False)

    print(f'基础信息解析完成，共 {len(gpus)} 张 GPU')
    for gpu in gpus:
        print(f"  - {gpu.get('name') or 'N/A'}: {gpu.get('memory.total') or 'N/A'}")
    print(f'  -> JSON 已写出: {out_path}')
    return True


if __name__ == '__main__':
    sys.exit(0 if main() else 1)
