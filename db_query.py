#!/usr/bin/env python3
# db_query.py —— 查库（纯标准库，无第三方依赖）
#
# 用法：
#   python3 db_query.py latest                 # 每台机最新一次、每张卡一行
#   python3 db_query.py runs --host gpu-node-01
#   python3 db_query.py errors --limit 20      # 最近 20 条 warn/error 明细
#   python3 db_query.py trend --uuid GPU-xxxx  # 单卡温度/功耗/ECC 趋势（按天）
#   python3 db_query.py regress                # 本次 vs 上次：新增/升级的问题
#   python3 db_query.py sql "SELECT ..."       # 临时查询（只读）
#
# 这些都是日常巡检真正会用到的四个视角：
#   现在怎么样（latest）→ 历史上怎么样（trend）→ 出过什么事（errors）→ 有没有变坏（regress）

import sys
import argparse
import sqlite3
import unicodedata
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_DB = BASE_DIR / "db" / "probe.db"
LEVEL_RANK = {"ok": 0, "info": 1, "na": 2, "warn": 3, "error": 4}


# ---------------------------------------------------------------------------
# 终端表格输出：中文是宽字符，按显示宽度补空格才对得齐
# ---------------------------------------------------------------------------
def _width(text):
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in str(text))


def _pad(text, width):
    return str(text) + " " * max(0, width - _width(text))


def print_table(headers, rows):
    if not rows:
        print("（无记录）")
        return
    cells = [["N/A" if v is None else str(v) for v in row] for row in rows]
    widths = [max(_width(h), *(_width(r[i]) for r in cells)) for i, h in enumerate(headers)]
    print("  ".join(_pad(h, widths[i]) for i, h in enumerate(headers)))
    print("  ".join("-" * w for w in widths))
    for row in cells:
        print("  ".join(_pad(v, widths[i]) for i, v in enumerate(row)))


def open_db(db_path):
    path = Path(db_path)
    if not path.exists():
        print(f"[ERROR] 数据库不存在：{path}\n        先执行 python3 db_init.py")
        sys.exit(1)
    # 只读打开：查询脚本绝不应该改数据（query_only 比 file:...?mode=ro 更省心，不受路径转义影响）
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    return conn


# ---------------------------------------------------------------------------
# 各子命令
# ---------------------------------------------------------------------------
def cmd_latest(conn, args):
    sql = """SELECT hostname, collect_time, gpu_index, product_name, temp_c, power_ratio,
                    pstate, ecc_agg_uncorrectable, xid_error_count, health_score, health_level
             FROM v_gpu_latest"""
    params = []
    if args.host:
        sql += " WHERE hostname = ?"
        params.append(args.host)
    sql += " ORDER BY hostname, gpu_index"
    rows = [(r["hostname"], r["collect_time"], f"GPU{r['gpu_index']}", r["product_name"],
             f"{r['temp_c']:.0f}C" if r["temp_c"] is not None else None,
             f"{r['power_ratio'] * 100:.0f}%" if r["power_ratio"] is not None else None,
             r["pstate"], r["ecc_agg_uncorrectable"], r["xid_error_count"],
             r["health_score"], r["health_level"])
            for r in conn.execute(sql, params)]
    print_table(["主机", "采集时间", "卡", "型号", "温度", "功耗比", "P-State",
                 "ECC累计UE", "Xid致命", "评分", "等级"], rows)


def cmd_runs(conn, args):
    sql = """SELECT run_id, hostname, collect_time, gpu_count, score,
                    coverage_judged, coverage_total
             FROM probe_run"""
    params = []
    if args.host:
        sql += " WHERE hostname = ?"
        params.append(args.host)
    sql += " ORDER BY collect_time DESC, run_id DESC LIMIT ?"
    params.append(args.limit)
    rows = [(r["run_id"], r["hostname"], r["collect_time"], r["gpu_count"],
             "N/A" if r["score"] is None else r["score"],
             f"{r['coverage_judged']}/{r['coverage_total']}")
            for r in conn.execute(sql, params)]
    print_table(["run_id", "主机", "采集时间", "卡数", "整机分", "覆盖率"], rows)


def cmd_errors(conn, args):
    rows = [(r["hostname"], r["collect_time"], f"GPU{r['gpu_index']}", r["level"],
             r["item"], r["message"])
            for r in conn.execute(
                """SELECT * FROM v_attention
                   ORDER BY collect_time DESC, CASE level WHEN 'error' THEN 0 ELSE 1 END
                   LIMIT ?""", (args.limit,))]
    print_table(["主机", "采集时间", "卡", "级别", "项", "说明"], rows)


def cmd_trend(conn, args):
    sql = """SELECT substr(r.collect_time, 1, 10) AS day,
                    COUNT(*)                       AS samples,
                    ROUND(AVG(s.temp_c), 1)        AS avg_temp,
                    MAX(s.temp_c)                  AS max_temp,
                    ROUND(AVG(s.power_ratio) * 100, 0) AS avg_power_pct,
                    MAX(s.ecc_agg_uncorrectable)   AS max_ecc_ue,
                    MAX(s.xid_error_count)         AS max_xid_err
             FROM gpu_sample s
             JOIN probe_run r ON r.run_id = s.run_id
             WHERE s.gpu_uuid = ?
             GROUP BY day ORDER BY day DESC LIMIT ?"""
    rows = [(r["day"], r["samples"], r["avg_temp"], r["max_temp"],
             f"{r['avg_power_pct']:.0f}%" if r["avg_power_pct"] is not None else None,
             r["max_ecc_ue"], r["max_xid_err"])
            for r in conn.execute(sql, (args.uuid, args.limit))]
    print_table(["日期", "样本数", "平均温度", "最高温度", "平均功耗比", "ECC累计UE", "Xid致命"], rows)


def cmd_regress(conn, args):
    """同一台机器最近两次巡检对比：哪些问题新出现、哪些升级了"""
    hosts = [r["hostname"] for r in conn.execute("SELECT DISTINCT hostname FROM probe_run")]
    total = 0
    for host in hosts:
        runs = conn.execute(
            """SELECT run_id, collect_time FROM probe_run WHERE hostname = ?
               ORDER BY collect_time DESC, run_id DESC LIMIT 2""", (host,)).fetchall()
        if len(runs) < 2:
            print(f"\n[{host}] 只有 {len(runs)} 次巡检记录，跳过对比")
            continue

        def findings(run_id):
            return {(r["gpu_index"], r["item"]): r["level"] for r in conn.execute(
                "SELECT gpu_index, item, level FROM health_finding WHERE run_id = ?", (run_id,))}

        curr, prev = findings(runs[0]["run_id"]), findings(runs[1]["run_id"])
        changes = []
        for key, level in curr.items():
            if level not in ("warn", "error"):
                continue
            before = prev.get(key)
            if before is None or LEVEL_RANK.get(level, 0) > LEVEL_RANK.get(before, -1):
                tag = "新增" if before is None else f"升级（{before}→{level}）"
                changes.append((f"GPU{key[0]}", key[1], tag))

        print(f"\n[{host}] {runs[1]['collect_time']} → {runs[0]['collect_time']}")
        if changes:
            print_table(["卡", "检查项", "变化"], changes)
            total += len(changes)
        else:
            print("  无新增或升级问题")
    print(f"\n合计变化：{total} 项")


def cmd_sql(conn, args):
    sql = args.statement.strip()
    if not sql.lower().startswith(("select", "with", "pragma", "explain")):
        print("[ERROR] 只允许只读查询（SELECT / WITH / PRAGMA / EXPLAIN）")
        return
    cur = conn.execute(sql)
    rows = cur.fetchall()
    if not rows:
        print("（无记录）")
        return
    headers = [d[0] for d in cur.description]
    print_table(headers, [[r[h] for h in headers] for r in rows])


def main():
    parser = argparse.ArgumentParser(description="查询 gpu-infra-probe 数据库")
    parser.add_argument("--db", default=str(DEFAULT_DB), help="数据库路径，默认 db/probe.db")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("latest", help="每台机最新一次、每卡一行")
    p.add_argument("--host", default=None)
    p.set_defaults(func=cmd_latest)

    p = sub.add_parser("runs", help="巡检历史列表")
    p.add_argument("--host", default=None)
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(func=cmd_runs)

    p = sub.add_parser("errors", help="最近的 warn/error 明细")
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(func=cmd_errors)

    p = sub.add_parser("trend", help="单卡趋势（按天聚合）")
    p.add_argument("--uuid", required=True, help="GPU UUID，可从 latest 或 gpu_detail.json 取")
    p.add_argument("--limit", type=int, default=30)
    p.set_defaults(func=cmd_trend)

    p = sub.add_parser("regress", help="最近两次巡检对比")
    p.set_defaults(func=cmd_regress)

    p = sub.add_parser("sql", help="临时只读查询")
    p.add_argument("statement")
    p.set_defaults(func=cmd_sql)

    args = parser.parse_args()
    conn = open_db(args.db)
    try:
        args.func(conn, args)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
