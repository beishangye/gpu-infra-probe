"""parse_ecc 回归测试

要点：
  - 兼容「Single Bit / Double Bit」旧格式与「DRAM Uncorrectable」新格式
  - 区分 Volatile（本次上电）与 Aggregate（终身累计）
  - 解析不出来时 parsed=False，绝不能默认成 0 报「无错误」
"""

from parse_ecc import parse_ecc_text

OLD_FORMAT = """==============NVSMI ECC LOG==============

GPU 00000000:07:00.0
    ECC Mode
        Current                         : Enabled
    Volatile
        Single Bit
            Device Memory               : 0
        Double Bit
            Device Memory               : 0
    Aggregate
        Single Bit
            Device Memory               : 0
        Double Bit
            Device Memory               : 0
"""

NEW_FORMAT = """GPU 00000000:1A:00.0
    ECC Mode
        Current                           : Enabled
    ECC Errors
        Volatile
            SRAM Uncorrectable            : 1
            DRAM Uncorrectable            : 2
            DRAM Correctable              : 7
        Aggregate
            DRAM Uncorrectable            : 9
            DRAM Correctable              : 11
"""


def test_old_format_aggregate_counts(sample_dir):
    text = sorted(sample_dir.glob("ecc_errors_*.txt"))[0].read_text(encoding="utf-8")
    by_bus = {g["pci_bus_id"]: g for g in parse_ecc_text(text)}

    bad = by_bus["00000000:09:00.0"]["aggregate"]
    assert bad["parsed"] is True
    assert bad["correctable"] == 3
    assert bad["uncorrectable"] == 1

    good = by_bus["00000000:07:00.0"]["aggregate"]
    assert good["parsed"] is True
    assert good["uncorrectable"] == 0


def test_new_dram_format():
    gpu = parse_ecc_text(NEW_FORMAT)[0]
    assert gpu["volatile"]["uncorrectable"] == 3   # SRAM 1 + DRAM 2
    assert gpu["volatile"]["correctable"] == 7
    assert gpu["aggregate"]["uncorrectable"] == 9
    assert gpu["aggregate"]["correctable"] == 11


def test_volatile_and_aggregate_are_separated():
    gpu = parse_ecc_text(NEW_FORMAT)[0]
    assert gpu["volatile"]["uncorrectable"] != gpu["aggregate"]["uncorrectable"]


def test_unknown_format_marks_unparsed():
    """有 GPU 段但字段不认识时必须标记 parsed=False，而不是当成 0 错误"""
    text = "GPU 00000000:07:00.0\n    ECC Mode\n        Current : Enabled\n"
    gpu = parse_ecc_text(text)[0]
    assert gpu["aggregate"]["parsed"] is False
    assert gpu["volatile"]["parsed"] is False


def test_no_gpu_block_returns_empty():
    assert parse_ecc_text("N/A (无 nvidia-smi)") == []
    assert parse_ecc_text("ECC 采集失败") == []
    assert parse_ecc_text("") == []
