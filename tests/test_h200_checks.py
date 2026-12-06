"""H200 8 卡机新增判据的回归测试

三件事，都是真机上暴露出来才补的：
  1. NVLink 带宽：拓扑图只说「有没有连」，这里说「连得宽不宽」
  2. PCIe 能力对比：卡支持 Gen5、主机只给 Gen3，是插错槽/转接卡问题，不是省电
  3. Xid 归属核对：PCI 对不上任何 GPU 的 Xid（NVSwitch / PCIe 桥）要单独列出，
     既不能塞给某张卡，也不能悄悄丢掉

样本来自真实 H200 服务器（`nvidia-smi nvlink -s` 与 `topo -m` 原样输出）。
"""

from pathlib import Path

import health_check
import parse_nvlink

FIXTURE = Path(__file__).parent / "fixtures" / "nvlink_h200_8gpu.txt"


# ---------------------------------------------------------------------------
# NVLink 解析
# ---------------------------------------------------------------------------
def test_nvlink_fixture_parsed():
    data = parse_nvlink.parse_nvlink_text(FIXTURE.read_text(encoding="utf-8"))

    assert data["available"] is True
    assert len(data["gpus"]) == 8

    gpu0 = data["gpus"][0]
    assert gpu0["index"] == 0
    assert gpu0["product"] == "NVIDIA H200"
    assert gpu0["link_count"] == 18, "H200 每卡 18 条 NVLink"
    assert gpu0["min_gbs"] == 26.562
    assert gpu0["down_links"] == []
    assert gpu0["slow_links"] == []


def test_nvlink_missing_data_is_na():
    assert parse_nvlink.parse_nvlink_text("N/A (无 nvidia-smi 或该卡不支持 NVLink)")["available"] is False
    assert parse_nvlink.parse_nvlink_text("")["available"] is False


# ---------------------------------------------------------------------------
# NVLink 判定
# ---------------------------------------------------------------------------
def _entry(**kwargs):
    base = {"link_count": 18, "down_links": [], "slow_links": [],
            "min_gbs": 26.562, "max_gbs": 26.562}
    base.update(kwargs)
    return base


def test_nvlink_healthy_is_ok():
    result = health_check._check_nvlink(_entry(), expected_links=18)

    assert result["level"] == "ok"
    assert "18 条链路" in result["msg"]


def test_nvlink_single_down_link_is_warn():
    result = health_check._check_nvlink(_entry(down_links=[7]), expected_links=18)

    assert result["level"] == "warn"
    assert "1/18" in result["msg"]


def test_nvlink_mass_down_is_error():
    """掉 1/4 以上的链路就不只是「绕路」了，互联能力已经实质性下降"""
    result = health_check._check_nvlink(_entry(down_links=[1, 2, 3, 4, 5]), expected_links=18)

    assert result["level"] == "error"


def test_nvlink_slow_link_is_warn():
    result = health_check._check_nvlink(_entry(slow_links=[2]), expected_links=18)

    assert result["level"] == "warn"
    assert "偏低" in result["msg"]


def test_nvlink_fewer_links_than_peers_is_warn():
    """同机其他卡都是 18 条，这张只有 16 条 —— 有 lane 没起来"""
    result = health_check._check_nvlink(_entry(link_count=16), expected_links=18)

    assert result["level"] == "warn"
    assert "少于同机其他卡" in result["msg"]


def test_nvlink_absent_is_na():
    assert health_check._check_nvlink(None)["level"] == "na"
    assert health_check._check_nvlink(_entry(link_count=0))["level"] == "na"


# ---------------------------------------------------------------------------
# PCIe 能力对比
# ---------------------------------------------------------------------------
def test_pcie_host_limit_is_warn():
    """卡支持 Gen5，主机/插槽只给 Gen3：真降速，不是省电"""
    gpu = {
        "pcie_gen_max": "3", "pcie_gen_current": "3",
        "pcie_gen_gpumax": 5, "pcie_gen_hostmax": 3,
        "link_width_max": "16x", "link_width_current": "16x",
    }

    result = health_check._check_pcie(gpu)

    assert result["level"] == "warn"
    assert "Gen5" in result["msg"] and "Gen3" in result["msg"]


def test_pcie_full_capability_is_ok():
    """能力和平台一致、当前值低于最大值 → 空闲省电，判 ok"""
    gpu = {
        "pcie_gen_max": "5", "pcie_gen_current": "1",
        "pcie_gen_gpumax": 5, "pcie_gen_hostmax": 5,
        "link_width_max": "16x", "link_width_current": "16x",
    }

    result = health_check._check_pcie(gpu)

    assert result["level"] == "ok"
    assert "省电" in result["msg"]


# ---------------------------------------------------------------------------
# Xid 归属核对
# ---------------------------------------------------------------------------
def _gpus(*buses):
    return [{"index": i, "pci_bus_id": bus} for i, bus in enumerate(buses)]


def test_unassigned_xid_excludes_non_gpu_devices():
    gpus = _gpus("00000000:19:00.0", "00000000:2A:00.0")
    events = {
        "xid_available": True,
        "events": [
            {"pci": "19:00", "xid": 31},
            {"pci": "05:00", "xid": 10000},   # NVSwitch / PCIe 桥
        ],
    }

    unassigned = health_check.unassigned_xid(events, gpus)

    assert len(unassigned) == 1
    assert unassigned[0]["pci"] == "05:00"


def test_machine_finding_reports_unassigned_xid():
    findings = health_check._machine_findings(
        [{"pci": "05:00", "xid": 10000}], total_xid=2)

    assert len(findings) == 1
    assert findings[0]["item"] == "xid_unassigned"
    assert findings[0]["level"] == "warn"
    assert "05:00" in findings[0]["msg"]


def test_machine_finding_confirms_scope_when_all_assigned():
    findings = health_check._machine_findings([], total_xid=3)

    assert findings[0]["item"] == "xid_scope"
    assert findings[0]["level"] == "info"
    assert "3 条" in findings[0]["msg"]


def test_no_machine_finding_without_xid():
    assert health_check._machine_findings([], total_xid=0) == []
