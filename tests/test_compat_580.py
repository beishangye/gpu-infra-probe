"""真机兼容性回归测试：NVIDIA A10 + 驱动 580.126.09 + CUDA 13.0

样本来源：阿里云 GPU 实例（Alibaba Cloud Linux 4）上的真实 `nvidia-smi -q` 输出。
这一版驱动改了三处字段命名，样本数据（驱动 535）永远测不出来：

  1. `UUID` 改成 `GPU UUID`            → 旧正则以 UUID 开头，取不到值
  2. `Power Draw` 拆成                  → 旧正则取不到值，功耗恒为 N/A
     `Average Power Draw` / `Instantaneous Power Draw`
  3. `Power Limit` 改成 `Current Power Limit`
  4. `--query-gpu=retired_pages.pending` 返回 `[N/A]`，
     只有 `-q` 的 Retired Pages 段里还有真值

另外这里还固定了一个判定逻辑：PCIe 空闲降速（Gen4→Gen1）是省电行为，不是故障。
"""

import health_check
import parse_detail

# 真实输出的精简版，保留原始缩进与字段名
NVSMI_580 = """==============NVSMI LOG==============

Timestamp                                 : Thu Nov  5 20:24:08 2026
Driver Version                            : 580.126.09
CUDA Version                              : 13.0

Attached GPUs                             : 1
GPU 00000000:00:07.0
    Product Name                          : NVIDIA A10
    Product Brand                         : NVIDIA
    Serial Number                         : 1324321113291
    GPU UUID                              : GPU-004b63c7-eec4-ecd3-817b-3c7e6b22b9b7
    Persistence Mode                      : Enabled
    MIG Mode
        Current                           : N/A
        Pending                           : N/A
    GPU Current Temp                      : 27 C
    GPU Power Readings
        Average Power Draw                 : 10.19 W
        Instantaneous Power Draw           : 10.19 W
        Current Power Limit                : 150.00 W
        Requested Power Limit              : 150.00 W
        Max Power Limit                    : 150.00 W
    FB Memory Usage
        Total                             : 23028 MiB
        Used                              : 0 MiB
        Free                              : 22588 MiB
    Performance State                     : P8
    GPU Link Info
        PCIe Generation
            Max                           : 4
            Current                       : 1
        Link Width
            Max                           : 16x
            Current                       : 16x
    Retired Pages
        Pending Page Blacklist            : N/A
        Pending                           : No
"""


def _parse(tmp_path):
    path = tmp_path / "gpu_detail_20261105_202408.txt"
    path.write_text(NVSMI_580, encoding="utf-8")
    return parse_detail.parse_detail(path)


def test_driver580_fields_are_parsed(tmp_path):
    data = _parse(tmp_path)
    gpu = data["gpus"][0]

    assert data["driver_version"] == "580.126.09"
    assert data["cuda_version"] == "13.0"
    assert gpu["product_name"] == "NVIDIA A10"
    # 「GPU UUID」而不是「UUID」
    assert gpu["uuid"] == "GPU-004b63c7-eec4-ecd3-817b-3c7e6b22b9b7"
    assert gpu["gpu_current_temp"] == "27 C"
    assert gpu["performance_state"] == "P8"
    assert gpu["fb_memory_usage"]["total"] == "23028 MiB"


def test_driver580_power_fields(tmp_path):
    """功耗取瞬时值，上限取 Current Power Limit"""
    gpu = _parse(tmp_path)["gpus"][0]

    assert gpu["power_draw"] == "10.19 W"
    assert gpu["power_limit"] == "150.00 W"


def test_driver580_retired_pages_from_q_section(tmp_path):
    """--query-gpu 返回 [N/A] 时，-q 的 Retired Pages 段是唯一可信来源"""
    assert _parse(tmp_path)["gpus"][0]["retired_pending"] == "No"


def test_retired_with_blank_line_uses_fallback(tmp_path):
    """段落里夹了空行时段落解析会失效，必须靠兜底正则仍能取到值"""
    text = NVSMI_580.replace(
        "        Pending Page Blacklist            : N/A",
        "        Failure Occurred                  : No\n\n        Pending Page Blacklist            : N/A",
    )
    assert "Failure Occurred" in text, "fixture 替换失败，用例会假通过"

    path = tmp_path / "gpu_detail_blank.txt"
    path.write_text(text, encoding="utf-8")

    assert parse_detail.parse_detail(path)["gpus"][0]["retired_pending"] == "No"


def test_retired_falls_back_to_detail_field():
    """events 里是 [N/A]，必须回退到 gpu_detail 的 retired_pending"""
    events = {"xid_available": True, "xid": [], "retired_pending": "[N/A]"}
    gpu = {"retired_pending": "No"}

    result = health_check._check_retired(events, gpu)

    assert result["level"] == "ok"
    assert "无待处理退休页" in result["msg"]


def test_retired_still_na_when_both_sources_missing():
    result = health_check._check_retired({"retired_pending": "[N/A]"}, {"retired_pending": None})
    assert result["level"] == "na"


def test_pcie_gen_downshift_is_not_a_fault():
    """空载 Gen4→Gen1、宽度 x16 不变：省电降速，判 ok 且说明原因

    真机上如果判 warn，每一台空闲机器都会被扣 5 分（A10 实测正是这个情况）。
    """
    gpu = {
        "pcie_gen_max": "4", "pcie_gen_current": "1",
        "link_width_max": "16x", "link_width_current": "16x",
    }

    result = health_check._check_pcie(gpu)

    assert result["level"] == "ok", result
    assert "省电" in result["msg"]


def test_pcie_width_drop_is_a_fault():
    """宽度掉 x16→x8 才是真问题，必须 warn"""
    gpu = {
        "pcie_gen_max": "4", "pcie_gen_current": "4",
        "link_width_max": "16x", "link_width_current": "8x",
    }

    result = health_check._check_pcie(gpu)

    assert result["level"] == "warn"
    assert "宽度下降" in result["msg"]
