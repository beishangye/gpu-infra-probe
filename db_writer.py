#!/usr/bin/env python3
# db_writer.py —— 把一次巡检的 JSON 产物写入 SQLite
#
# 用法：
#   python3 db_writer.py                                  # 默认读 ./data，写 db/probe.db
#   python3 db_writer.py --data-dir data --db db/probe.db
#   python3 db_writer.py --prune-keep 90                  # 每台机器只保留最近 90 次
#
# 关键设计：
#   1. 幂等：run_uid = sha1(hostname|collect_time|uuid列表)，同一份数据导两次只有一行；
#   2. 单事务：一次巡检的所有表要么全进，要么全不进，不会出现"有 run 没 gpu"的半截数据；
#   3. 失败不阻断：入库异常只打印警告并返回 None，不让报告生成受影响（存储是旁路）。
#
# 数据来源（全部由 run_probe.py 阶段 2~4 产出）：
#   latest_meta.json  → 主机名 / 采集时间 / 驱动版本
#   gpu_detail.json   → 每卡数值指标
#   gpu_ecc.json      → 每卡 ECC（按 PCI bus 关联）
#   gpu_events.json   → Xid 事件与 retired pages（按归一化 bus 关联）
#   health_report.json→ 每卡评分与 7 项检查结论

import re
import json
import hashlib
import sqlite3
import argparse
import sys
import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

from health_check import build_events_map, unassigned_xid, XID_SEVERITY   # noqa: E402
from parse_events import normalize_bus                        # noqa: E402
from probe_version import __version__                           # noqa: E402

DEFAULT_DB = BASE_DIR / "db" / "probe.db"
SCHEMA_FILE = BASE_DIR / "db" / "schema.sql"
LEVEL_RANK = {"ok": 0, "info": 1, "na": 2, "warn": 3, "error": 4}


# ---------------------------------------------------------------------------
# 类型转换：nvidia-smi 的字段是带单位的字符串，统一转成数值再入库
# ---------------------------------------------------------------------------
def _num(value):
    """'46 C' / '75.20 W' / '24576 MiB' -> float；解析不出返回 None（不是 0）"""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    m = re.search(r"-?\d+(?:\.\d+)?", str(value))
    return float(m.group(0)) if m else None


def _int(value):
    num = _num(value)
    return int(num) if num is not None else None


def _text(value):
    if value is None:
        return None
    text = str(value).strip()
    return text if text else None


def _load(path, default):
    """读 JSON，文件不存在或格式坏掉都退化成 default，不抛异常"""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _worst_level(checks):
    """一张卡的综合等级：有 error 就是 error，其次 warn，再次 ok，全 na 则 unknown

    info（如 P-State）只展示、不代表健康度，不参与等级判定。
    """
    levels = [c.get("level") for c in checks if c.get("level") in LEVEL_RANK]
    judged = [lv for lv in levels if lv not in ("na", "info")]
    if not judged:
        return "unknown"
    return max(judged, key=lambda lv: LEVEL_RANK[lv])


# ---------------------------------------------------------------------------
# 入库
# ---------------------------------------------------------------------------
def connect(db_path):
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def ensure_schema(conn):
    if not SCHEMA_FILE.exists():
        raise FileNotFoundError(f"找不到 {SCHEMA_FILE}，请先执行 db_init.py")
    conn.executescript(SCHEMA_FILE.read_text(encoding="utf-8"))


def _build_run_uid(hostname, collect_time, gpus):
    uuids = sorted(str(g.get("uuid") or g.get("pci_bus_id") or g.get("index")) for g in gpus)
    raw = "|".join([hostname, collect_time, ",".join(uuids)])
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def ingest(data_dir, db_path=DEFAULT_DB, report_path=None, tool_version=None, verbose=True):
    """把 data_dir 下的一次巡检结果写入数据库

    返回 {'run_id', 'inserted', 'gpu_count'}；失败返回 None（不抛异常打断主流程）。
    """
    tool_version = tool_version or f"v{__version__}"
    data_dir = Path(data_dir).resolve()
    meta = _load(data_dir / "latest_meta.json", {})
    detail = _load(data_dir / "gpu_detail.json", {})
    health = _load(data_dir / "health_report.json", {})
    ecc_data = _load(data_dir / "gpu_ecc.json", {})
    events_data = _load(data_dir / "gpu_events.json", {})

    if not detail.get("gpus"):
        if verbose:
            print("[WARN] 没有 gpu_detail.json 或其中无 GPU 记录，跳过入库")
        return None

    gpus = detail["gpus"]
    hostname = _text(meta.get("hostname")) or _text(health.get("hostname")) or "unknown-host"
    # 采集脚本写的是本地时间；没有 meta 时退化成数据目录的修改时间，保证有值可排序
    collect_time = _text(meta.get("collect_time")) or _text(health.get("collect_time"))
    if not collect_time:
        mtime = datetime.datetime.fromtimestamp(data_dir.stat().st_mtime)
        collect_time = mtime.strftime("%Y-%m-%d %H:%M:%S")

    run_uid = _build_run_uid(hostname, collect_time, gpus)

    # 按 PCI bus 建索引，跨文件关联全靠它
    health_by_bus = {g.get("pci_bus_id"): g for g in (health.get("gpus") or [])}
    ecc_by_bus = {g.get("pci_bus_id"): g for g in (ecc_data.get("gpus") or [])}
    events_map = build_events_map(events_data, gpus) if events_data else {}

    coverage = health.get("coverage") or {}

    try:
        conn = connect(db_path)
        ensure_schema(conn)
        with conn:                              # 单事务：失败自动回滚
            cur = conn.execute(
                """INSERT OR IGNORE INTO probe_run
                   (run_uid, hostname, collect_time, tool_version, driver_version, cuda_version,
                    gpu_count, score, coverage_judged, coverage_total, data_dir, report_path)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (run_uid, hostname, collect_time, tool_version,
                 _text(detail.get("driver_version")), _text(detail.get("cuda_version")),
                 len(gpus), health.get("score"),
                 coverage.get("judged"), coverage.get("total"),
                 str(data_dir), str(report_path) if report_path else None),
            )
            if cur.rowcount == 0:               # 幂等命中：这份数据已经入过库
                row = conn.execute("SELECT run_id FROM probe_run WHERE run_uid=?", (run_uid,)).fetchone()
                if verbose:
                    print(f"[SKIP] 该次巡检已入库（run_id={row['run_id']}，{hostname} {collect_time}）")
                return {"run_id": row["run_id"], "inserted": False, "gpu_count": len(gpus)}

            run_id = cur.lastrowid

            for gpu in gpus:
                bus = gpu.get("pci_bus_id")
                hp = health_by_bus.get(bus) or {}
                ecc = ecc_by_bus.get(bus) or {}
                ev = events_map.get(normalize_bus(bus)) or {}
                vol = ecc.get("volatile") or {}
                agg = ecc.get("aggregate") or {}

                xids = ev.get("xid") or []
                xid_errors = [x for x in xids
                              if XID_SEVERITY.get(x.get("xid"), ("warn", ""))[0] == "error"]

                draw = _num(gpu.get("power_draw"))
                limit = _num(gpu.get("power_limit"))
                fb = gpu.get("fb_memory_usage") or {}
                gpu_cov = hp.get("coverage") or {}

                conn.execute(
                    """INSERT INTO gpu_sample
                       (run_id, gpu_index, gpu_uuid, pci_bus_id, product_name,
                        mem_total_mib, mem_used_mib, temp_c, power_draw_w, power_limit_w, power_ratio,
                        pstate, pcie_gen_max, pcie_gen_cur, pcie_width_max, pcie_width_cur,
                        ecc_vol_correctable, ecc_vol_uncorrectable, ecc_agg_correctable, ecc_agg_uncorrectable,
                        retired_pending, xid_count, xid_error_count,
                        health_score, health_level, coverage_judged, coverage_total)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (run_id, _int(gpu.get("index")), _text(gpu.get("uuid")), _text(bus),
                     _text(gpu.get("product_name")),
                     _int(fb.get("total")), _int(fb.get("used")),
                     _num(gpu.get("gpu_current_temp")), draw, limit,
                     round(draw / limit, 4) if draw is not None and limit else None,
                     _text(gpu.get("performance_state")),
                     _int(gpu.get("pcie_gen_max")), _int(gpu.get("pcie_gen_current")),
                     _int(gpu.get("link_width_max")), _int(gpu.get("link_width_current")),
                     _int(vol.get("correctable")), _int(vol.get("uncorrectable")),
                     _int(agg.get("correctable")), _int(agg.get("uncorrectable")),
                     _text(ev.get("retired_pending")), len(xids), len(xid_errors),
                     hp.get("score"), _worst_level(hp.get("checks") or []),
                     gpu_cov.get("judged"), gpu_cov.get("total")),
                )

                for check in hp.get("checks") or []:
                    conn.execute(
                        "INSERT INTO health_finding (run_id, gpu_index, item, level, message) VALUES (?,?,?,?,?)",
                        (run_id, _int(gpu.get("index")), check.get("item"),
                         check.get("level"), check.get("msg")),
                    )

                for xid in xids:
                    conn.execute(
                        """INSERT INTO xid_event (run_id, gpu_index, pci_bus, xid_code, event_time, raw)
                           VALUES (?,?,?,?,?,?)""",
                        (run_id, _int(gpu.get("index")), normalize_bus(bus),
                         _int(xid.get("xid")), _text(xid.get("time")), _text(xid.get("raw"))),
                    )

            # 归属不到任何 GPU 的 Xid（NVSwitch / PCIe 桥）也要留档：gpu_index 记 NULL，
            # 不能因为「不知道算给谁」就丢掉——这类事件恰恰是织网问题的主要线索。
            for event in unassigned_xid(events_data, gpus):
                conn.execute(
                    """INSERT INTO xid_event (run_id, gpu_index, pci_bus, xid_code, event_time, raw)
                       VALUES (?, NULL, ?, ?, ?, ?)""",
                    (run_id, _text(event.get("pci")),
                     _int(event.get("xid")), _text(event.get("time")), _text(event.get("raw"))),
                )

        gpu_count = len(gpus)
        if verbose:
            print(f"[OK] 已入库 run_id={run_id}：{hostname} {collect_time}，{gpu_count} 张卡，"
                  f"{len(health.get('checks') or [])} 条检查结论")
        return {"run_id": run_id, "inserted": True, "gpu_count": gpu_count}

    except sqlite3.Error as exc:
        if verbose:
            print(f"[WARN] 入库失败（不影响报告）：{exc}")
        return None
    finally:
        try:
            conn.close()
        except Exception:
            pass


def prune(db_path=DEFAULT_DB, keep=90, hostname=None, verbose=True):
    """只保留每台机器最近 keep 次巡检，子表靠 ON DELETE CASCADE 自动清理"""
    conn = connect(db_path)
    try:
        with conn:
            hosts = [hostname] if hostname else [
                r["hostname"] for r in conn.execute("SELECT DISTINCT hostname FROM probe_run")
            ]
            removed = 0
            for host in hosts:
                cur = conn.execute(
                    """DELETE FROM probe_run
                       WHERE hostname = ?
                         AND run_id NOT IN (
                             SELECT run_id FROM probe_run
                             WHERE hostname = ? ORDER BY collect_time DESC, run_id DESC LIMIT ?)""",
                    (host, host, keep),
                )
                removed += cur.rowcount
        # 事务已提交，VACUUM 必须单独执行（SQLite 不允许在事务里 VACUUM）
        conn.isolation_level = None
        conn.execute("VACUUM")
        if verbose:
            print(f"[OK] 清理完成：删除 {removed} 次历史巡检（每台保留最近 {keep} 次）")
        return removed
    finally:
        conn.close()


def main():
    parser = argparse.ArgumentParser(description="把巡检结果写进 SQLite")
    parser.add_argument("--data-dir", default=str(BASE_DIR / "data"), help="数据目录，默认 ./data")
    parser.add_argument("--db", default=str(DEFAULT_DB), help="数据库路径，默认 db/probe.db")
    parser.add_argument("--report", default=None, help="本次报告路径（可选，写入 run 记录）")
    parser.add_argument("--prune-keep", type=int, default=None, help="入库后每台机器只保留最近 N 次")
    args = parser.parse_args()

    result = ingest(args.data_dir, args.db, args.report)
    if result is None:
        return 1
    if args.prune_keep:
        prune(args.db, args.prune_keep)
    return 0


if __name__ == "__main__":
    sys.exit(main())
