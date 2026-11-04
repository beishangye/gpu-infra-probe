"""parse_detail 回归测试

核心回归点：多卡机器必须逐卡解析。v1.0 全文只做一次 re.search，
4 卡机里只有第 1 张卡的数据会进入后续流程。
"""

from parse_detail import parse_detail, split_gpu_blocks


def _sample_detail(sample_dir):
    files = sorted(sample_dir.glob("gpu_detail_*.txt"))
    assert files, "样本数据缺少 gpu_detail_*.txt"
    return files[0]


def test_split_gpu_blocks(sample_dir):
    content = _sample_detail(sample_dir).read_text(encoding="utf-8")
    blocks = split_gpu_blocks(content)
    assert len(blocks) == 4
    assert blocks[0][0] == "00000000:07:00.0"


def test_every_gpu_is_parsed(sample_dir):
    info = parse_detail(_sample_detail(sample_dir))
    gpus = info["gpus"]

    assert len(gpus) == 4, "多卡机器必须逐卡解析，不能只返回第 1 张"
    assert [g["index"] for g in gpus] == [0, 1, 2, 3]
    assert [g["pci_bus_id"] for g in gpus] == [
        "00000000:07:00.0",
        "00000000:08:00.0",
        "00000000:09:00.0",
        "00000000:0A:00.0",
    ]


def test_per_gpu_metrics_are_independent(sample_dir):
    gpus = parse_detail(_sample_detail(sample_dir))["gpus"]
    assert [g["gpu_current_temp"] for g in gpus] == ["46 C", "78 C", "85 C", "40 C"]
    assert [g["performance_state"] for g in gpus] == ["P0", "P2", "P5", "P0"]
    assert gpus[2]["power_draw"] == "148.00 W"


def test_global_fields(sample_dir):
    info = parse_detail(_sample_detail(sample_dir))
    assert info["driver_version"] == "535.129.03"
    assert info["cuda_version"] == "12.2"
    assert info["attached_gpus"] == 4


def test_pcie_link_fields(sample_dir):
    gpus = parse_detail(_sample_detail(sample_dir))["gpus"]
    assert gpus[0]["pcie_gen_max"] == "4"
    assert gpus[0]["pcie_gen_current"] == "4"
    assert gpus[0]["link_width_max"] == "16x"
    assert gpus[0]["fb_memory_usage"]["total"] == "24576 MiB"


def test_gpu_link_info_nested_format(tmp_path):
    """较新驱动会在 GPU Link Info 下用 Max / Current 两级表示链路能力"""
    txt = tmp_path / "detail.txt"
    txt.write_text(
        "==============NVSMI LOG==============\n"
        "Driver Version                            : 550.54.14\n"
        "Attached GPUs                             : 1\n"
        "GPU 00000000:3B:00.0\n"
        "    Product Name                          : NVIDIA H100 80GB HBM3\n"
        "    GPU Link Info\n"
        "        PCIe Generation\n"
        "            Max                       : 5\n"
        "            Current                   : 3\n"
        "        Link Width\n"
        "            Max                       : 16x\n"
        "            Current                   : 8x\n"
        "    Performance State                      : P0\n",
        encoding="utf-8",
    )
    gpu = parse_detail(txt)["gpus"][0]
    assert gpu["pcie_gen_max"] == "5"
    assert gpu["pcie_gen_current"] == "3"
    assert gpu["link_width_max"] == "16x"
    assert gpu["link_width_current"] == "8x"


def test_placeholder_without_gpu_block(tmp_path):
    """没有 nvidia-smi 时的占位数据也要能解析出一条 N/A 记录"""
    txt = tmp_path / "detail.txt"
    txt.write_text(
        "==============NVSMI LOG==============\n"
        "Driver Version                            : N/A\n"
        "Attached GPUs                             : 0\n",
        encoding="utf-8",
    )
    info = parse_detail(txt)
    assert len(info["gpus"]) == 1
    assert info["gpus"][0]["product_name"] is None
    assert info["gpus"][0]["gpu_current_temp"] is None
