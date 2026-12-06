#!/usr/bin/env python3
# gpu-infra-probe 主入口
#
# 用法：
#   python3 run_probe.py                  # 采集 → 解析 → 健康检查 → 生成报告
#   python3 run_probe.py --skip-collect   # 复用 data/ 下已有数据，只重跑解析与报告
#   python3 run_probe.py --no-open        # 不自动打开浏览器（服务器/远程环境用）
#   python3 run_probe.py --fail-on warn   # 存在 warn/error 时以退出码 2 结束，便于接 cron/CI
#   python3 run_probe.py --no-db          # 只出报告，不写数据库（默认会自动写入 db/probe.db）
#
# 退出码：0 正常；1 流程失败；2 健康检查未通过（配合 --fail-on）

import os
import sys
import json
import platform
import argparse
import subprocess
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

import parse_basic       # noqa: E402
import parse_detail      # noqa: E402
import parse_ecc         # noqa: E402
import parse_events      # noqa: E402
import parse_nvlink      # noqa: E402
import parse_topo        # noqa: E402
import health_check      # noqa: E402
import generate_report   # noqa: E402
from probe_version import __version__  # noqa: E402

TOOL_BANNER = f"GPU 资产巡检工具 v{__version__}"
LEVEL_RANK = {'ok': 0, 'info': 1, 'na': 2, 'warn': 3, 'error': 4}


def run_collect(data_dir):
    """执行采集脚本；OUTPUT_DIR 通过环境变量传给脚本，避免依赖当前工作目录"""
    script = BASE_DIR / "collect.sh"
    if not script.exists():
        print(f"[ERROR] 采集脚本不存在：{script}")
        return False

    env = dict(os.environ, OUTPUT_DIR=str(data_dir))

    commands = [["bash", str(script)]]
    if platform.system() == "Windows":  # Git Bash 常见安装位置兜底
        commands.append(["C:/Program Files/Git/bin/bash.exe", str(script)])

    for cmd in commands:
        try:
            result = subprocess.run(cmd, env=env, cwd=str(BASE_DIR))
        except FileNotFoundError:
            continue
        if result.returncode != 0:
            print(f"[ERROR] 采集脚本执行失败（退出码 {result.returncode}）")
            return False
        return True

    print("[ERROR] 找不到 bash。Windows 请安装 Git for Windows，或在 WSL / Linux 上运行。")
    return False


def run_parse(data_dir):
    """依次执行各解析模块，任一失败即整体失败"""
    steps = [
        ("基础信息", parse_basic.main),
        ("详情字段", parse_detail.main),
        ("ECC 错误", parse_ecc.main),
        ("Xid 事件", parse_events.main),
        ("NVLink 链路", parse_nvlink.main),
        ("互联拓扑", parse_topo.main),
    ]
    for name, func in steps:
        print(f"  - {name} ...")
        if not func(data_dir):
            print(f"[ERROR] {name} 解析失败")
            return False
    return True


def open_in_browser(path):
    """尝试打开浏览器，失败也不影响流程"""
    path = str(path)
    try:
        if platform.system() == "Windows":
            os.startfile(path)  # noqa: S606  (Windows 专用)
        elif platform.system() == "Darwin":
            subprocess.run(["open", path], check=False)
        else:
            subprocess.run(["xdg-open", path], check=False,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:  # 无图形环境是常态，静默跳过
        pass


def main():
    parser = argparse.ArgumentParser(description="GPU 资产巡检工具")
    parser.add_argument("--skip-collect", action="store_true", help="跳过采集，复用 data/ 下的已有数据")
    parser.add_argument("--data-dir", default=None, help="数据目录，默认 ./data")
    parser.add_argument("--no-open", action="store_true", help="生成报告后不自动打开浏览器")
    parser.add_argument("--output", default=None, help="报告输出路径，默认 ./report_<时间戳>.html")
    parser.add_argument("--fail-on", choices=["warn", "error"], default=None,
                        help="存在该级别及以上问题时以退出码 2 结束")
    parser.add_argument("--db", default=str(BASE_DIR / "db" / "probe.db"), metavar="PATH",
                        help="SQLite 路径，默认 db/probe.db；首次运行自动建表")
    parser.add_argument("--no-db", action="store_true",
                        help="不写数据库，只出报告")
    args = parser.parse_args()

    data_dir = Path(args.data_dir).resolve() if args.data_dir else BASE_DIR / "data"
    data_dir.mkdir(parents=True, exist_ok=True)

    print(TOOL_BANNER)
    print("=" * 52)

    # 1. 采集
    print("[1/5] 采集硬件数据 ...")
    if args.skip_collect:
        print("  -> 已跳过（--skip-collect）")
    elif not run_collect(data_dir):
        print("[FATAL] 采集失败，终止。")
        return 1

    # 2. 解析
    print("[2/5] 解析数据 ...")
    if not run_parse(data_dir):
        print("[FATAL] 解析失败，终止。数据目录里可能没有可用的采集文件。")
        return 1

    # 3. 健康检查
    print("[3/5] 健康检查 ...")
    if not health_check.main(data_dir):
        print("[FATAL] 健康检查失败，终止。")
        return 1

    # 4. 生成报告
    print("[4/5] 生成 HTML 报告 ...")
    report_path = generate_report.main(data_dir, args.output)
    if not report_path:
        print("[FATAL] 报告生成失败，终止。")
        return 1

    # 4.5 自动入库：默认开启，--no-db 关闭；只写结构化结论，失败也不影响已生成的报告
    #     存储是旁路，不能成为巡检本身的单点故障
    if not args.no_db:
        print(f"[DB] 写入 SQLite（{args.db}）...")
        import db_writer  # 延迟导入：--no-db 时完全不加载
        db_writer.ingest(data_dir, args.db, report_path=report_path)

    # 5. 完成
    print("[5/5] 完成")
    print(f"  报告路径: {report_path}")
    if not args.no_open:
        open_in_browser(report_path)
    else:
        print("  （--no-open：未自动打开浏览器）")

    if args.fail_on:
        report_file = data_dir / "health_report.json"
        report = {}
        if report_file.exists():
            with open(report_file, "r", encoding="utf-8") as f:
                report = json.load(f)
        threshold = LEVEL_RANK[args.fail_on]
        worst = max((LEVEL_RANK.get(c.get("level"), 0) for c in report.get("checks", [])), default=0)
        if worst >= threshold:
            print(f"  [FAIL] 存在 {args.fail_on} 及以上级别问题，退出码 2")
            return 2

    return 0


if __name__ == "__main__":
    sys.exit(main())
