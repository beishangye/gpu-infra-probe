"""health_check 回归测试

覆盖的语义约定：
  - 逐卡评分，整机分取最差卡
  - 只有真正判过的项才计分；全部测不到时评分必须是 None，不能是 100
  - P-State 只作 info，不参与评分（空闲卡 P8 是常态）
  - 功耗贴近 TDP 是满载正常工况，不扣分；超过 Power Limit 才告警
  - ECC 本次上电不可纠正 = error；仅历史累计 = warn；解析失败 = warn
  - PCIe 链路降速要被抓出来
  - Xid 致命码 = error；retired_pages.pending = Yes = error
"""

from health_check import (
    build_events_map,
    calc_health_score,
    check_coverage,
    check_health,
    run_health_check,
)
from parse_detail import parse_detail
from parse_ecc import parse_ecc_text
from parse_events import build_events


def _load(sample_dir):
    detail_file = sorted(sample_dir.glob("gpu_detail_*.txt"))[0]
    ecc_file = sorted(sample_dir.glob("ecc_errors_*.txt"))[0]
    detail = parse_detail(detail_file)
    ecc_map = {g["pci_bus_id"]: g for g in parse_ecc_text(ecc_file.read_text(encoding="utf-8"))}
    events_map = build_events_map(build_events(sample_dir), detail["gpus"])
    return detail, ecc_map, events_map


# ---------------------------------------------------------------------------
# P0-1：测不到 ≠ 满分
# ---------------------------------------------------------------------------
def test_unmeasurable_gpu_scores_none():
    """vGPU 只能读到 P-State 时，其它项全 N/A，评分必须是 N/A 而不是 100"""
    vgpu = {
        "index": 0,
        "product_name": "NVIDIA A100-SXM4-40GB",
        "performance_state": "P0",
        "gpu_current_temp": "N/A",
        "power_draw": "N/A",
        "power_limit": "N/A",
    }
    checks = check_health(vgpu)
    assert calc_health_score(checks) is None
    assert check_coverage(checks)["judged"] == 0


def test_partial_coverage_still_scores():
    """只读到温度也要给分，但覆盖率要如实反映"""
    gpu = {"gpu_current_temp": "40 C", "power_draw": "N/A", "power_limit": "N/A"}
    checks = check_health(gpu)
    assert calc_health_score(checks) == 100
    cov = check_coverage(checks)
    assert cov["judged"] == 1
    assert cov["total"] > cov["judged"]


def test_all_na_returns_none_score():
    assert calc_health_score(check_health({})) is None


# ---------------------------------------------------------------------------
# P0-4：功耗语义
# ---------------------------------------------------------------------------
def test_full_load_power_is_not_penalized():
    """训练满载贴 TDP 是正常工况，不能扣分"""
    gpu = {"gpu_current_temp": "72 C", "power_draw": "298 W", "power_limit": "300 W"}
    check = [c for c in check_health(gpu) if c["item"] == "power"][0]
    assert check["level"] == "info"
    assert calc_health_score(check_health(gpu)) == 100


def test_power_over_limit_is_warn():
    """实际功耗突破 Power Limit 才是异常"""
    gpu = {"gpu_current_temp": "72 C", "power_draw": "320 W", "power_limit": "300 W"}
    check = [c for c in check_health(gpu) if c["item"] == "power"][0]
    assert check["level"] == "warn"


def test_idle_power_is_ok():
    gpu = {"gpu_current_temp": "35 C", "power_draw": "60 W", "power_limit": "300 W"}
    check = [c for c in check_health(gpu) if c["item"] == "power"][0]
    assert check["level"] == "ok"


# ---------------------------------------------------------------------------
# P0-3：P-State 不计分
# ---------------------------------------------------------------------------
def test_pstate_does_not_affect_score():
    gpu = {"gpu_current_temp": "40 C", "power_draw": "50 W", "power_limit": "150 W",
           "performance_state": "P8"}
    checks = check_health(gpu)
    pstate = [c for c in checks if c["item"] == "pstate"][0]
    assert pstate["level"] == "info"
    assert calc_health_score(checks) == 100, "空闲卡 P8 不应该被扣分"


# ---------------------------------------------------------------------------
# ECC
# ---------------------------------------------------------------------------
def test_ecc_volatile_uncorrectable_is_error():
    ecc = {"volatile": {"parsed": True, "uncorrectable": 2, "correctable": 0},
           "aggregate": {"parsed": True, "uncorrectable": 2, "correctable": 0}}
    check = [c for c in check_health({"gpu_current_temp": "40 C"}, ecc=ecc) if c["item"] == "ecc"][0]
    assert check["level"] == "error"


def test_ecc_aggregate_only_is_warn():
    ecc = {"volatile": {"parsed": True, "uncorrectable": 0, "correctable": 0},
           "aggregate": {"parsed": True, "uncorrectable": 1, "correctable": 3}}
    check = [c for c in check_health({"gpu_current_temp": "40 C"}, ecc=ecc) if c["item"] == "ecc"][0]
    assert check["level"] == "warn", "历史累计错误不应等同于正在故障"


def test_ecc_unparsed_is_warn_not_ok():
    ecc = {"volatile": {"parsed": False}, "aggregate": {"parsed": False}}
    check = [c for c in check_health({"gpu_current_temp": "40 C"}, ecc=ecc) if c["item"] == "ecc"][0]
    assert check["level"] == "warn", "解析不出来不能默认报健康"


# ---------------------------------------------------------------------------
# Xid / retired pages
# ---------------------------------------------------------------------------
def test_fatal_xid_is_error():
    events = {"xid_available": True,
              "xid": [{"xid": 79, "pci": "09:00", "time": "2026-08-21"}],
              "retired_pending": None}
    check = [c for c in check_health({"gpu_current_temp": "40 C"}, events=events) if c["item"] == "xid"][0]
    assert check["level"] == "error"
    assert "79" in check["msg"]


def test_application_xid_is_warn():
    events = {"xid_available": True,
              "xid": [{"xid": 13, "pci": "08:00", "time": "2026-08-21"}],
              "retired_pending": None}
    check = [c for c in check_health({"gpu_current_temp": "40 C"}, events=events) if c["item"] == "xid"][0]
    assert check["level"] == "warn"


def test_no_xid_is_ok_but_unreadable_is_na():
    readable = {"xid_available": True, "xid": [], "retired_pending": "No"}
    unreadable = {"xid_available": False, "xid": [], "retired_pending": None}

    ok_check = [c for c in check_health({}, events=readable) if c["item"] == "xid"][0]
    na_check = [c for c in check_health({}, events=unreadable) if c["item"] == "xid"][0]
    assert ok_check["level"] == "ok"
    assert na_check["level"] == "na", "读不到内核日志不能算健康"


def test_retired_pages_pending_is_error():
    events = {"xid_available": True, "xid": [], "retired_pending": "Yes"}
    check = [c for c in check_health({}, events=events) if c["item"] == "retired"][0]
    assert check["level"] == "error"


# ---------------------------------------------------------------------------
# PCIe
# ---------------------------------------------------------------------------
def test_pcie_width_downgrade_is_detected():
    """宽度掉 x16→x8 才是硬件问题（金手指 / 插槽 / 转接卡）

    速率掉 Gen4→Gen3 不再单独判故障：真机 A10 空载时就是 Gen4→Gen1，
    那是 ASPM 省电，和 P-State 掉 P8 一个道理，见 test_pcie_gen_only_downgrade。
    """
    gpu = {"gpu_current_temp": "40 C", "pcie_gen_max": "4", "pcie_gen_current": "3",
           "link_width_max": "16x", "link_width_current": "8x"}
    check = [c for c in check_health(gpu) if c["item"] == "pcie"][0]
    assert check["level"] == "warn"
    assert "x16→x8" in check["msg"]


def test_pcie_gen_only_downgrade_is_power_saving():
    """只降速率、宽度不变 → 空闲省电，判 ok（否则每台空载机器都被扣分）"""
    gpu = {"gpu_current_temp": "40 C", "pcie_gen_max": "4", "pcie_gen_current": "1",
           "link_width_max": "16x", "link_width_current": "16x"}
    check = [c for c in check_health(gpu) if c["item"] == "pcie"][0]
    assert check["level"] == "ok"
    assert "省电" in check["msg"]


def test_pcie_healthy_link_is_ok():
    gpu = {"gpu_current_temp": "40 C", "pcie_gen_max": "4", "pcie_gen_current": "4",
           "link_width_max": "16x", "link_width_current": "16x"}
    check = [c for c in check_health(gpu) if c["item"] == "pcie"][0]
    assert check["level"] == "ok"


# ---------------------------------------------------------------------------
# 型号阈值
# ---------------------------------------------------------------------------
def test_model_specific_threshold():
    """H100 的温度墙更高：同一个温度在 A10 上是警告，在 H100 上应算正常"""
    a10 = {"product_name": "NVIDIA A10", "gpu_current_temp": "76 C"}
    h100 = {"product_name": "NVIDIA H100 80GB HBM3", "gpu_current_temp": "76 C"}

    a10_level = [c for c in check_health(a10) if c["item"] == "temp"][0]["level"]
    h100_level = [c for c in check_health(h100) if c["item"] == "temp"][0]["level"]
    assert a10_level == "warn", "A10 正常线 75°C，76°C 应为警告"
    assert h100_level == "ok", "H100 正常线 78°C，76°C 应为正常"


def test_model_specific_threshold_error_band():
    """84°C：A10 判异常（>82），H100 只是警告（<=85）"""
    a10 = {"product_name": "NVIDIA A10", "gpu_current_temp": "84 C"}
    h100 = {"product_name": "NVIDIA H100 80GB HBM3", "gpu_current_temp": "84 C"}

    assert [c for c in check_health(a10) if c["item"] == "temp"][0]["level"] == "error"
    assert [c for c in check_health(h100) if c["item"] == "temp"][0]["level"] == "warn"


# ---------------------------------------------------------------------------
# 整机汇总（样本数据）
# ---------------------------------------------------------------------------
def test_overall_score_is_worst_gpu(sample_dir):
    detail, ecc_map, events_map = _load(sample_dir)
    report = run_health_check(detail, ecc_map, events_map)

    scores = [g["score"] for g in report["gpus"] if g["score"] is not None]
    assert report["score"] == min(scores)
    assert report["worst_gpu"]["index"] == 2


def test_hot_gpu_is_flagged(sample_dir):
    detail, ecc_map, events_map = _load(sample_dir)
    report = run_health_check(detail, ecc_map, events_map)

    gpu2 = report["gpus"][2]
    assert gpu2["score"] < 100, "85°C 的卡必须被扣分"
    assert any(c["level"] == "error" and "85.0" in c["msg"] for c in gpu2["checks"])


def test_xid_and_evidence_reach_the_report(sample_dir):
    """样本里 GPU2 有 Xid 79（掉卡），证据必须出现在该卡的检查项里"""
    detail, ecc_map, events_map = _load(sample_dir)
    report = run_health_check(detail, ecc_map, events_map)

    gpu2 = report["gpus"][2]
    xid = [c for c in gpu2["checks"] if c["item"] == "xid"][0]
    assert xid["level"] == "error"
    assert "Xid 79" in xid["msg"]


def test_idle_gpu_scores_full_mark(sample_dir):
    detail, ecc_map, events_map = _load(sample_dir)
    report = run_health_check(detail, ecc_map, events_map)
    assert report["gpus"][0]["score"] == 100
    assert report["gpus"][3]["score"] == 100


def test_every_gpu_is_checked(sample_dir):
    detail, ecc_map, events_map = _load(sample_dir)
    report = run_health_check(detail, ecc_map, events_map)
    assert report["gpu_count"] == 4
    assert all(g["checks"] for g in report["gpus"])


def test_report_carries_coverage(sample_dir):
    detail, ecc_map, events_map = _load(sample_dir)
    report = run_health_check(detail, ecc_map, events_map)
    assert report["coverage"]["judged"] > 0
    assert report["coverage"]["judged"] <= report["coverage"]["total"]
