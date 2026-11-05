"""SQLite 存储层回归测试

覆盖四个最容易写错的地方：
  1. 建库可重复执行（CREATE IF NOT EXISTS），且视图真的建出来了；
  2. 同一份数据导两次只产生一条 probe_run（run_uid 去重）；
  3. 采集失败时字段落成 NULL，绝不能变成 0——否则 vGPU 又会被判"ECC 无错误"；
  4. v_gpu_latest 只返回每台机器最新一次；prune 能靠 CASCADE 清掉子表。
"""

import json
import shutil
import sqlite3

import db_init
import db_writer
import health_check
import parse_basic
import parse_detail
import parse_ecc
import parse_events
import parse_topo


def _run_pipeline(data_dir):
    """跑完整的解析链，产出 gpu_detail/gpu_ecc/gpu_events/health_report"""
    assert parse_basic.main(data_dir)
    assert parse_detail.main(data_dir)
    assert parse_ecc.main(data_dir)
    assert parse_events.main(data_dir)
    assert parse_topo.main(data_dir)
    assert health_check.main(data_dir)


def _second_run(workdir, tmp_path, temp_c=83):
    """复制一份样本数据，改成第二天的结果（GPU0 温度升到 83）"""
    run2 = tmp_path / "run2"
    shutil.copytree(workdir, run2)

    meta = json.loads((run2 / "latest_meta.json").read_text(encoding="utf-8"))
    meta["collect_time"] = "2026-08-22 10:00:00"
    (run2 / "latest_meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")

    detail = json.loads((run2 / "gpu_detail.json").read_text(encoding="utf-8"))
    detail["gpus"][0]["gpu_current_temp"] = f"{temp_c} C"
    (run2 / "gpu_detail.json").write_text(json.dumps(detail, ensure_ascii=False), encoding="utf-8")

    assert health_check.main(run2)
    return run2


def _connect(db_path):
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    return conn


def test_init_creates_tables_and_views(tmp_path):
    db = tmp_path / "probe.db"

    assert db_init.init_db(db)
    assert db_init.init_db(db), "重复建库必须安全，不能报错"

    conn = _connect(db)
    try:
        tables = {r["name"] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        views = {r["name"] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='view'")}
    finally:
        conn.close()

    assert {"probe_run", "gpu_sample", "health_finding", "xid_event"} <= tables
    assert {"v_gpu_latest", "v_attention"} <= views


def test_ingest_writes_per_gpu_rows(workdir, tmp_path):
    _run_pipeline(workdir)
    db = tmp_path / "probe.db"

    result = db_writer.ingest(workdir, db, verbose=False)
    assert result["inserted"] is True
    assert result["gpu_count"] == 4

    conn = _connect(db)
    try:
        run = conn.execute("SELECT * FROM probe_run").fetchone()
        assert run["hostname"] == "gpu-node-01"
        assert run["driver_version"] == "535.129.03"
        assert run["score"] == 55

        samples = conn.execute("SELECT * FROM gpu_sample ORDER BY gpu_index").fetchall()
        assert [s["temp_c"] for s in samples] == [46.0, 78.0, 85.0, 40.0]
        assert samples[0]["health_score"] == 100
        assert samples[2]["health_level"] == "error"
        assert samples[2]["ecc_agg_uncorrectable"] == 1, "样本里 GPU2 有 1 个历史不可纠正错误"
        assert samples[2]["xid_error_count"] == 1, "Xid 79 必须计入 error 级"

        assert conn.execute("SELECT COUNT(*) c FROM health_finding").fetchone()["c"] == 28
        assert conn.execute("SELECT COUNT(*) c FROM xid_event").fetchone()["c"] == 2
    finally:
        conn.close()


def test_ingest_twice_is_idempotent(workdir, tmp_path):
    _run_pipeline(workdir)
    db = tmp_path / "probe.db"

    first = db_writer.ingest(workdir, db, verbose=False)
    second = db_writer.ingest(workdir, db, verbose=False)

    assert first["inserted"] is True
    assert second["inserted"] is False, "同一份数据重复导入必须被识别"
    assert second["run_id"] == first["run_id"]

    conn = _connect(db)
    try:
        assert conn.execute("SELECT COUNT(*) c FROM probe_run").fetchone()["c"] == 1
        assert conn.execute("SELECT COUNT(*) c FROM gpu_sample").fetchone()["c"] == 4
    finally:
        conn.close()


def test_missing_ecc_is_null_not_zero(workdir, tmp_path):
    """ECC 采集失败时列必须是 NULL——0 会被读成"没有错误"
    """
    _run_pipeline(workdir)
    (workdir / "gpu_ecc.json").unlink()

    db = tmp_path / "probe.db"
    db_writer.ingest(workdir, db, verbose=False)

    conn = _connect(db)
    try:
        row = conn.execute("SELECT * FROM gpu_sample WHERE gpu_index = 0").fetchone()
        assert row["ecc_vol_correctable"] is None
        assert row["ecc_vol_uncorrectable"] is None
        assert row["ecc_agg_correctable"] is None
        assert row["ecc_agg_uncorrectable"] is None
    finally:
        conn.close()


def test_latest_view_returns_newest_run(workdir, tmp_path):
    _run_pipeline(workdir)
    db = tmp_path / "probe.db"
    db_writer.ingest(workdir, db, verbose=False)

    run2 = _second_run(workdir, tmp_path)
    db_writer.ingest(run2, db, verbose=False)

    conn = _connect(db)
    try:
        assert conn.execute("SELECT COUNT(*) c FROM probe_run").fetchone()["c"] == 2
        rows = conn.execute("SELECT * FROM v_gpu_latest ORDER BY gpu_index").fetchall()
        assert len(rows) == 4, "两次巡检 × 4 张卡，视图里只能剩最新一次的 4 行"
        assert rows[0]["temp_c"] == 83.0
        assert rows[0]["collect_time"] == "2026-08-22 10:00:00"
    finally:
        conn.close()


def test_prune_keeps_recent_and_cascades(workdir, tmp_path):
    _run_pipeline(workdir)
    db = tmp_path / "probe.db"
    db_writer.ingest(workdir, db, verbose=False)
    db_writer.ingest(_second_run(workdir, tmp_path), db, verbose=False)

    removed = db_writer.prune(db, keep=1, verbose=False)
    assert removed == 1

    conn = _connect(db)
    try:
        assert conn.execute("SELECT COUNT(*) c FROM probe_run").fetchone()["c"] == 1
        assert conn.execute("SELECT COUNT(*) c FROM gpu_sample").fetchone()["c"] == 4
        assert conn.execute("SELECT COUNT(*) c FROM health_finding").fetchone()["c"] == 28
    finally:
        conn.close()


def test_worst_level_ignores_info():
    """info（P-State）只展示不评分，不能把一张健康的卡拉成 info"""
    assert db_writer._worst_level([
        {"level": "info"}, {"level": "ok"}, {"level": "na"},
    ]) == "ok"
    assert db_writer._worst_level([{"level": "na"}, {"level": "info"}]) == "unknown"
    assert db_writer._worst_level([]) == "unknown"
