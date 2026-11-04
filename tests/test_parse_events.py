"""parse_events 回归测试：Xid 与 retired_pages"""

from parse_events import build_events, normalize_bus, parse_retired_csv, parse_xid_log

XID_LOG = """[Thu Aug 21 09:32:11 2026] NVRM: Xid (PCI:0000:08:00): 13, pid=41233, Graphics SM Warp Exception
[Thu Aug 21 09:47:55 2026] NVRM: Xid (PCI:0000:09:00): 79, pid=51892, GPU has fallen off the bus.
[Thu Aug 21 09:47:56 2026] NVRM: GPU at PCI:0000:09:00: GPU-5555
"""


def test_normalize_bus_handles_both_formats():
    """nvidia-smi 用 8 位 domain，dmesg 用 4 位，必须归一化成同一个键"""
    assert normalize_bus("00000000:07:00.0") == "07:00"
    assert normalize_bus("0000:07:00") == "07:00"
    assert normalize_bus("PCI:0000:0A:00") == "0a:00"
    assert normalize_bus(None) is None
    assert normalize_bus("garbage") is None


def test_parse_xid_log():
    events = parse_xid_log(XID_LOG)
    assert len(events) == 2
    assert events[0]["pci"] == "08:00"
    assert events[0]["xid"] == 13
    assert events[0]["time"] == "Thu Aug 21 09:32:11 2026"
    assert events[1]["pci"] == "09:00"
    assert events[1]["xid"] == 79


def test_parse_xid_log_ignores_unrelated_lines():
    assert parse_xid_log("[x] NVRM: GPU at PCI:0000:09:00: GPU-5555") == []
    assert parse_xid_log("") == []


def test_parse_retired_csv():
    text = (
        "index, pci.bus_id, retired_pages.pending\n"
        "0, 00000000:07:00.0, No\n"
        "2, 00000000:09:00.0, Yes\n"
    )
    retired = parse_retired_csv(text)
    assert retired["07:00"] == "No"
    assert retired["09:00"] == "Yes"


def test_parse_retired_csv_placeholder():
    assert parse_retired_csv("N/A (retired_pages 字段不可用)") == {}
    assert parse_retired_csv("") == {}


def test_build_events_from_sample(sample_dir):
    data = build_events(sample_dir)
    assert data["xid_available"] is True
    assert len(data["events"]) == 2
    assert set(data["retired"]) == {"07:00", "08:00", "09:00", "0a:00"}


def test_build_events_when_dmesg_unreadable(tmp_path):
    """dmesg 无权限时写的是 N/A 占位，必须标成不可用而不是「没有 Xid」"""
    (tmp_path / "xid_20260101_000000.log").write_text(
        "N/A (dmesg 不可读，需要 root 权限)\n", encoding="utf-8"
    )
    data = build_events(tmp_path)
    assert data["xid_available"] is False
    assert data["events"] == []


def test_build_events_empty_log_means_no_xid(tmp_path):
    """能读日志但确实没有 Xid：空文件 → available=True 且无事件"""
    (tmp_path / "xid_20260101_000000.log").write_text("", encoding="utf-8")
    data = build_events(tmp_path)
    assert data["xid_available"] is True
    assert data["events"] == []
