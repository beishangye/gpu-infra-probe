"""H200 8 卡机拓扑解析回归测试

样本来源：真实 H200 8 卡服务器上的 `nvidia-smi topo -m` 输出，原样保留（含 ANSI 转义）。

这次线上暴露的问题：
  nvidia-smi 的表头是 `\\x1b[4mGPU0\\tGPU1...`（下划线转义），
  旧代码用 `line.strip().startswith('GPU0')` 找表头 → 因为开头是转义字符而匹配不上，
  于是把第一行**数据**当成了表头，结果：

    gpu_list = ['GPU0']      # 8 张卡只认出 1 列
    matrix   = 7 条          # GPU0 被当成表头吃掉了
    GPU1.connections = {'GPU0': 'NV18'}   # 所有连接塌缩到一列

  报告里的拓扑图因此变成 7 个孤立节点、没有任何连线。
"""

import re
from pathlib import Path

import parse_topo

FIXTURE = Path(__file__).parent / "fixtures" / "topo_h200_8gpu.txt"

ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def test_fixture_keeps_ansi_escape():
    """样本必须保留 ANSI 转义，否则这个用例就失去意义了"""
    raw = FIXTURE.read_text(encoding="utf-8")
    assert "\x1b[" in raw, "fixture 里应保留原始转义序列"


def test_ansi_header_is_parsed():
    topo = parse_topo.parse_topo(FIXTURE)

    assert topo["gpu_list"] == [f"GPU{i}" for i in range(8)]
    assert topo["available"] is True
    assert len(topo["matrix"]) == 8, "8 张卡必须全部进矩阵，包括 GPU0"


def test_every_pair_is_nvlink():
    """H200 8 卡是全互联：任意两张卡之间应为 NV18"""
    matrix = parse_topo.parse_topo(FIXTURE)["matrix"]

    for i in range(8):
        for j in range(8):
            cell = matrix[f"GPU{i}"]["connections"][f"GPU{j}"]
            expected = "X" if i == j else "NV18"
            assert cell == expected, f"GPU{i}-GPU{j} 应为 {expected}，实际 {cell}"


def test_affinity_columns_are_not_mixed_with_nic():
    """矩阵里夹着 10 个 NIC 列，CPU/NUMA Affinity 必须按列名取，不能按「1+GPU 数」算

    旧算法的 base = 1 + GPU 列数，会把 NIC0 的值（PIX）当成 CPU Affinity。
    """
    matrix = parse_topo.parse_topo(FIXTURE)["matrix"]

    assert matrix["GPU0"]["cpu_affinity"] == "0-47,96-143"
    assert matrix["GPU0"]["numa_affinity"] == "0"
    assert matrix["GPU4"]["cpu_affinity"] == "48-95,144-191"
    assert matrix["GPU4"]["numa_affinity"] == "1"


def test_clean_output_without_ansi_gives_same_result(tmp_path):
    """去掉转义序列后结果必须一致——不能只在「有转义」时才正确"""
    clean = ANSI_RE.sub("", FIXTURE.read_text(encoding="utf-8"))
    path = tmp_path / "topology_clean.txt"
    path.write_text(clean, encoding="utf-8")

    dirty_topo = parse_topo.parse_topo(FIXTURE)
    clean_topo = parse_topo.parse_topo(path)

    assert clean_topo["gpu_list"] == dirty_topo["gpu_list"]
    assert clean_topo["matrix"] == dirty_topo["matrix"]


def test_single_gpu_topology_still_works(tmp_path):
    """单卡机没有 NIC 列，表头也短，不能被新逻辑改坏"""
    text = (
        "        GPU0    CPU Affinity    NUMA Affinity   GPU NUMA ID\n"
        "GPU0     X     0-7             0               N/A\n"
    )
    path = tmp_path / "topology_single.txt"
    path.write_text(text, encoding="utf-8")

    topo = parse_topo.parse_topo(path)

    assert topo["gpu_list"] == ["GPU0"]
    assert topo["matrix"]["GPU0"]["connections"] == {"GPU0": "X"}
    assert topo["matrix"]["GPU0"]["cpu_affinity"] == "0-7"
