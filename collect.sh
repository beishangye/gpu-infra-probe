#!/bin/bash
# gpu-infra-probe 采集脚本
#
# 采集项：GPU 基础信息 / 显存与功耗 / nvidia-smi -q 详情 / 拓扑矩阵 /
#         PCIe 设备 / 系统与 DMI / ECC 错误计数 / 内核 Xid / retired_pages
#
# 用法：
#   ./collect.sh                        # 输出到脚本所在目录的 data/
#   OUTPUT_DIR=/tmp/probe ./collect.sh  # 自定义输出目录（run_probe.py 用的就是这个）
#   CMD_TIMEOUT=60 ./collect.sh         # 单条外部命令的超时秒数，默认 30

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUTPUT_DIR="${OUTPUT_DIR:-$SCRIPT_DIR/data}"
TIMESTAMP="$(date +%Y%m%d_%H%M%S)"
CMD_TIMEOUT="${CMD_TIMEOUT:-30}"

mkdir -p "$OUTPUT_DIR"

echo "==> 采集 GPU 硬件数据（时间戳 $TIMESTAMP）"

command_exists() {
    command -v "$1" >/dev/null 2>&1
}

# GPU 掉卡（Xid 79）时 nvidia-smi 会挂住不退，所有外部命令都必须带超时，
# 否则整条巡检链路会卡死在这里。
TIMEOUT_BIN=""
if command_exists timeout; then
    TIMEOUT_BIN="$(command -v timeout)"
else
    echo "[WARN] 未找到 timeout 命令，外部命令将不带超时执行。"
fi

run_cmd() {
    if [ -n "$TIMEOUT_BIN" ]; then
        "$TIMEOUT_BIN" "$CMD_TIMEOUT" "$@"
    else
        "$@"
    fi
}

# nvidia-smi 存在不代表能用：驱动没加载、Xid 报错时它会直接失败。
# 这里先探一次，避免写出空 CSV 让下游误以为「0 张卡」。
HAS_NVIDIA_SMI=0
if command_exists nvidia-smi; then
    if run_cmd nvidia-smi -L >/dev/null 2>&1; then
        HAS_NVIDIA_SMI=1
    else
        echo "[WARN] nvidia-smi 存在但执行失败（驱动未加载 / GPU 掉卡？），按无 GPU 处理。"
    fi
else
    echo "[WARN] 未检测到 nvidia-smi，将写入占位数据以便跑通流程。"
fi

HAS_LSPCI=0
if command_exists lspci; then
    HAS_LSPCI=1
else
    echo "[WARN] 未检测到 lspci，跳过 PCIe 设备采集。"
fi

# ---------------------------------------------------------------------------
# 1. 基础信息 / 显存与功耗
# ---------------------------------------------------------------------------
BASIC_CSV="$OUTPUT_DIR/gpu_basic_${TIMESTAMP}.csv"
USAGE_CSV="$OUTPUT_DIR/gpu_usage_${TIMESTAMP}.csv"

if [ "$HAS_NVIDIA_SMI" -eq 1 ] \
    && run_cmd nvidia-smi --query-gpu=name,index,uuid,memory.total,driver_version \
        --format=csv > "$BASIC_CSV" 2>/dev/null \
    && run_cmd nvidia-smi --query-gpu=index,memory.used,memory.free,temperature.gpu,power.draw \
        --format=csv > "$USAGE_CSV" 2>/dev/null; then
    :
else
    echo "[WARN] 基础信息采集失败或超时，写入占位数据。"
    {
        echo "name, index, uuid, memory.total, driver_version"
        echo "N/A, 0, N/A, N/A, N/A"
    } > "$BASIC_CSV"
    {
        echo "index, memory.used, memory.free, temperature.gpu, power.draw"
        echo "0, N/A, N/A, N/A, N/A"
    } > "$USAGE_CSV"
fi

# ---------------------------------------------------------------------------
# 2. 详细参数（nvidia-smi -q，逐卡解析的输入）
# ---------------------------------------------------------------------------
DETAIL_TXT="$OUTPUT_DIR/gpu_detail_${TIMESTAMP}.txt"
if [ "$HAS_NVIDIA_SMI" -eq 1 ] && run_cmd nvidia-smi -q > "$DETAIL_TXT" 2>/dev/null; then
    :
else
    {
        echo "==============NVSMI LOG=============="
        echo "Driver Version                            : N/A"
        echo "CUDA Version                              : N/A"
        echo "Attached GPUs                             : 0"
    } > "$DETAIL_TXT"
fi

# ---------------------------------------------------------------------------
# 3. 互联拓扑
# ---------------------------------------------------------------------------
TOPO_TXT="$OUTPUT_DIR/topology_${TIMESTAMP}.txt"
if [ "$HAS_NVIDIA_SMI" -eq 1 ] && run_cmd nvidia-smi topo -m > "$TOPO_TXT" 2>/dev/null; then
    :
else
    echo "N/A (无 nvidia-smi 或采集超时)" > "$TOPO_TXT"
fi

# ---------------------------------------------------------------------------
# 4. PCIe 设备（grep 无匹配时退出码为 1，必须兜住，否则 set -e 会中断脚本）
# ---------------------------------------------------------------------------
PCI_TXT="$OUTPUT_DIR/pci_devices_${TIMESTAMP}.txt"
if [ "$HAS_LSPCI" -eq 1 ]; then
    run_cmd lspci | grep -i nvidia > "$PCI_TXT" || echo "N/A (未发现 NVIDIA PCIe 设备)" > "$PCI_TXT"
else
    echo "N/A (lspci 不可用)" > "$PCI_TXT"
fi

# ---------------------------------------------------------------------------
# 5. 系统 / DMI 信息
# ---------------------------------------------------------------------------
SYS_TXT="$OUTPUT_DIR/system_info_${TIMESTAMP}.txt"
uname -a > "$SYS_TXT"
if [ -f /etc/os-release ]; then
    cat /etc/os-release >> "$SYS_TXT"
fi
{
    echo ""
    echo "======== DMI / BIOS 信息 ========"
    if command_exists dmidecode; then
        run_cmd dmidecode -t system 2>/dev/null || echo "dmidecode 执行失败（通常需要 root 权限）"
    else
        echo "N/A (dmidecode 未安装)"
    fi
} >> "$SYS_TXT"

# ---------------------------------------------------------------------------
# 6. ECC 错误计数
# ---------------------------------------------------------------------------
ECC_TXT="$OUTPUT_DIR/ecc_errors_${TIMESTAMP}.txt"
if [ "$HAS_NVIDIA_SMI" -eq 1 ]; then
    run_cmd nvidia-smi -q -d ECC > "$ECC_TXT" 2>/dev/null \
        || echo "N/A (该卡不支持 ECC 查询，或 vGPU 环境)" > "$ECC_TXT"
else
    echo "N/A (无 nvidia-smi)" > "$ECC_TXT"
fi

# ---------------------------------------------------------------------------
# 7. 内核 Xid 事件（判断硬件故障最直接的证据，通常需要 root 权限）
# ---------------------------------------------------------------------------
XID_LOG="$OUTPUT_DIR/xid_${TIMESTAMP}.log"
if command_exists dmesg; then
    DMESG_TMP="$OUTPUT_DIR/.dmesg_${TIMESTAMP}.tmp"
    if run_cmd dmesg -T > "$DMESG_TMP" 2>/dev/null; then
        # 读得到日志但没有 Xid 也是有效结果：写空文件，而不是写 N/A
        grep -iE 'Xid|NVRM' "$DMESG_TMP" > "$XID_LOG" || : > "$XID_LOG"
    else
        echo "N/A (dmesg 不可读，需要 root 权限)" > "$XID_LOG"
    fi
    rm -f "$DMESG_TMP"
else
    echo "N/A (dmesg 不可用)" > "$XID_LOG"
fi

# ---------------------------------------------------------------------------
# 8. retired_pages 状态（Yes 基本等价于该送修）
# ---------------------------------------------------------------------------
RETIRED_CSV="$OUTPUT_DIR/gpu_retired_${TIMESTAMP}.csv"
if [ "$HAS_NVIDIA_SMI" -eq 1 ]; then
    run_cmd nvidia-smi --query-gpu=index,pci.bus_id,retired_pages.pending --format=csv > "$RETIRED_CSV" 2>/dev/null \
        || echo "N/A (retired_pages 字段不可用)" > "$RETIRED_CSV"
else
    echo "N/A (无 nvidia-smi)" > "$RETIRED_CSV"
fi

# ---------------------------------------------------------------------------
# 8.5 PCIe 链路能力（gpumax / hostmax）
#     只看「当前 vs 最大」会把空闲省电降速误判成故障；要判断「插错槽 / 平台给不够」，
#     必须拿 GPU 自身能力（gpumax）和主机/插槽能力（hostmax）比。
# ---------------------------------------------------------------------------
PCIE_LINK_CSV="$OUTPUT_DIR/pcie_link_${TIMESTAMP}.csv"
if [ "$HAS_NVIDIA_SMI" -eq 1 ]; then
    run_cmd nvidia-smi --query-gpu=index,pci.bus_id,pcie.link.gen.gpumax,pcie.link.gen.gpucurrent,pcie.link.gen.hostmax,pcie.link.width.max,pcie.link.width.current \
        --format=csv,noheader > "$PCIE_LINK_CSV" 2>/dev/null \
        || echo "N/A (pcie.link.gen.hostmax 字段不可用)" > "$PCIE_LINK_CSV"
else
    echo "N/A (无 nvidia-smi)" > "$PCIE_LINK_CSV"
fi

# ---------------------------------------------------------------------------
# 8.6 NVLink 链路带宽（每卡每条链路的速度）
#     拓扑图只回答「两张卡之间有没有 NVLink」，这条回答「连得宽不宽」——
#     单条链路从 26.5 GB/s 掉到 12.5 GB/s 或 N/A，是链路劣化 / lane 丢失的直接证据。
# ---------------------------------------------------------------------------
NVLINK_TXT="$OUTPUT_DIR/nvlink_${TIMESTAMP}.txt"
if [ "$HAS_NVIDIA_SMI" -eq 1 ] && run_cmd nvidia-smi nvlink -s > "$NVLINK_TXT" 2>/dev/null; then
    :
else
    echo "N/A (无 nvidia-smi 或该卡不支持 NVLink)" > "$NVLINK_TXT"
fi

# ---------------------------------------------------------------------------
# 9. 采集元数据
# ---------------------------------------------------------------------------
META_JSON="$OUTPUT_DIR/collect_meta_${TIMESTAMP}.json"
cat > "$META_JSON" <<EOF
{
    "timestamp": "${TIMESTAMP}",
    "collect_time": "$(date '+%Y-%m-%d %H:%M:%S')",
    "hostname": "$(hostname 2>/dev/null || echo unknown)",
    "has_nvidia_smi": ${HAS_NVIDIA_SMI},
    "has_lspci": ${HAS_LSPCI},
    "cmd_timeout": ${CMD_TIMEOUT},
    "files": {
        "basic_csv": "$(basename "$BASIC_CSV")",
        "usage_csv": "$(basename "$USAGE_CSV")",
        "detail_txt": "$(basename "$DETAIL_TXT")",
        "topology_txt": "$(basename "$TOPO_TXT")",
        "pci_txt": "$(basename "$PCI_TXT")",
        "system_txt": "$(basename "$SYS_TXT")",
        "ecc_txt": "$(basename "$ECC_TXT")",
        "xid_log": "$(basename "$XID_LOG")",
        "retired_csv": "$(basename "$RETIRED_CSV")",
        "pcie_link_csv": "$(basename "$PCIE_LINK_CSV")",
        "nvlink_txt": "$(basename "$NVLINK_TXT")"
    }
}
EOF

cp "$META_JSON" "$OUTPUT_DIR/latest_meta.json"

echo "采集完成，输出目录：$OUTPUT_DIR"
ls -1 "$OUTPUT_DIR"/*_"${TIMESTAMP}".* 2>/dev/null || true
