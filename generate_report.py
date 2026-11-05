#!/usr/bin/env python3
# gpu-infra-probe 可视化层：把各阶段 JSON 注入 HTML 模板，生成最终报告

import sys
import json
import socket
from pathlib import Path
from datetime import datetime

from probe_version import __version__

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
TEMPLATE_PATH = BASE_DIR / "report_template.html"
PLACEHOLDER = "__REPORT_DATA_PLACEHOLDER__"
TOOL_VERSION = __version__
DMI_MARKER = "======== DMI / BIOS 信息 ========"


def _load_json(data_dir, name):
    path = Path(data_dir) / name
    if not path.exists():
        return None
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _read_text(data_dir, pattern):
    files = sorted(Path(data_dir).glob(pattern), reverse=True)
    if not files:
        return None
    try:
        return files[0].read_text(encoding='utf-8', errors='replace')
    except OSError:
        return None


def _split_system_info(text):
    """system_info 文件里混了 uname、os-release 与 DMI，按标记拆开"""
    if not text:
        return {'kernel': None, 'dmi': None}
    if DMI_MARKER in text:
        kernel, dmi = text.split(DMI_MARKER, 1)
        return {'kernel': kernel.strip() or None, 'dmi': dmi.strip() or None}
    return {'kernel': text.strip() or None, 'dmi': None}


def _guess_hostname(kernel_text):
    """从 uname -a 的第一行取主机名，取不到就退回本机名"""
    if kernel_text:
        first = kernel_text.strip().splitlines()[0]
        parts = first.split()
        if len(parts) >= 2:
            return parts[1]
    try:
        return socket.gethostname()
    except OSError:
        return None


def build_report_data(data_dir=None):
    """汇总各阶段产物，形成注入模板的数据结构"""
    data_dir = Path(data_dir) if data_dir else DATA_DIR

    system_raw = _read_text(data_dir, 'system_info_*.txt')
    system = _split_system_info(system_raw)
    system['pci_devices'] = _read_text(data_dir, 'pci_devices_*.txt')
    system['ecc_raw'] = _read_text(data_dir, 'ecc_errors_*.txt')
    system['xid'] = _read_text(data_dir, 'xid_*.log')

    meta_file = _load_json(data_dir, 'latest_meta.json') or {}
    collect_time = meta_file.get('collect_time')

    return {
        'meta': {
            'generated_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            'collect_time': collect_time,
            'hostname': _guess_hostname(system.get('kernel')),
            'tool_version': TOOL_VERSION,
        },
        'gpus': _load_json(data_dir, 'gpu_info.json') or [],
        'detail': _load_json(data_dir, 'gpu_detail.json') or {},
        'topology': _load_json(data_dir, 'gpu_topology.json') or {},
        'health': _load_json(data_dir, 'health_report.json') or {'score': None, 'checks': [], 'gpus': []},
        'ecc': _load_json(data_dir, 'gpu_ecc.json') or {'gpus': []},
        'system': system,
    }

def generate_html(report_data, output_path):
    """把 report_data 注入模板并写出报告，返回路径"""
    template = TEMPLATE_PATH.read_text(encoding='utf-8')
    if PLACEHOLDER not in template:
        raise RuntimeError(f'模板中找不到占位符 {PLACEHOLDER}：{TEMPLATE_PATH}')

    data_js = json.dumps(report_data, ensure_ascii=False, indent=2)
    # 避免数据里出现 </script> 提前闭合脚本块
    data_js = data_js.replace('</', '<\\/')

    output_path = Path(output_path)
    output_path.write_text(template.replace(PLACEHOLDER, data_js), encoding='utf-8')
    return output_path


def main(data_dir=None, output_path=None):
    """生成报告，成功返回报告路径，失败返回 None"""
    data_dir = Path(data_dir) if data_dir else DATA_DIR

    if not TEMPLATE_PATH.exists():
        print(f'[ERROR] 模板不存在：{TEMPLATE_PATH}')
        return None

    report_data = build_report_data(data_dir)

    if output_path is None:
        stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        output_path = BASE_DIR / f'report_{stamp}.html'

    try:
        path = generate_html(report_data, output_path)
    except (OSError, RuntimeError) as exc:
        print(f'[ERROR] 报告生成失败：{exc}')
        return None

    print(f'报告已生成: {path}')
    return path


if __name__ == '__main__':
    sys.exit(0 if main() else 1)
