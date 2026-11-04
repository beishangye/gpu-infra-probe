"""parse_topo 回归测试"""

from parse_topo import parse_topo


def _sample_topo(sample_dir):
    return sorted(sample_dir.glob("topology_*.txt"))[0]


def test_matrix_parsed(sample_dir):
    topo = parse_topo(_sample_topo(sample_dir))
    assert topo["gpu_list"] == ["GPU0", "GPU1", "GPU2", "GPU3"]
    assert topo["matrix"]["GPU0"]["connections"]["GPU1"] == "NV12"
    assert topo["matrix"]["GPU3"]["connections"]["GPU0"] == "SYS"
    assert topo["matrix"]["GPU0"]["cpu_affinity"] == "0-7"
    assert topo["available"] is True


def test_cells_are_symmetric(sample_dir):
    matrix = parse_topo(_sample_topo(sample_dir))["matrix"]
    for src, node in matrix.items():
        for dst, cell in node["connections"].items():
            assert matrix[dst]["connections"][src] == cell


def test_missing_matrix_is_not_an_error(tmp_path):
    """没有 nvidia-smi 时写的是占位文本，应返回空结构而不是抛错"""
    txt = tmp_path / "topology.txt"
    txt.write_text("N/A (无 nvidia-smi)\n", encoding="utf-8")

    topo = parse_topo(txt)
    assert topo["available"] is False
    assert topo["matrix"] == {}
