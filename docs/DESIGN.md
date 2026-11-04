# 设计说明

本文说明 `gpu-infra-probe` 的分层结构、关键取舍，以及为什么某些看起来"可以更简单"的地方没有简化。

## 设计目标与边界

**目标**：把一台 GPU 服务器的现场巡检，变成一条可重复、可归档、可接自动化的命令。

**边界**：

- 只做**单机快照**，不做持续性指标采集（那属于 Prometheus node-exporter / DCGM exporter 的领域）
- 只读不写，不修改任何 GPU 状态（不做 `nvidia-smi -pl`、不做 ECC 复位）
- 只覆盖 NVIDIA，不抽象其他厂商的采集接口

## 数据流

```
nvidia-smi --query-gpu ──► gpu_basic_*.csv ──┐
nvidia-smi --query-gpu ──► gpu_usage_*.csv ──┼─► parse_basic   ──► gpu_info.json
nvidia-smi -q ───────────► gpu_detail_*.txt ──► parse_detail  ──► gpu_detail.json
nvidia-smi -q -d ECC ────► ecc_errors_*.txt ──► parse_ecc     ──► gpu_ecc.json
dmesg -T | grep Xid ─────► xid_*.log ────────┐
nvidia-smi --query-gpu ──► gpu_retired_*.csv ┼─► parse_events  ──► gpu_events.json
nvidia-smi topo -m ──────► topology_*.txt ───► parse_topo    ──► gpu_topology.json
lspci / dmidecode / uname ► system_info_*.txt ─┐
                                              ├──────────────► 报告「系统信息」区块
                                              │
gpu_detail + gpu_ecc + gpu_events ────────────► health_check ──► health_report.json
                                                                    │
所有 JSON ─────────────────────────────────────────────────────────► generate_report ──► report_*.html
```

采集层的每条外部命令都套了 `timeout`（默认 30s）。GPU 掉卡（Xid 79）时 `nvidia-smi` 会挂住不退，
没有超时整条巡检链路就卡死在那里——这是"跑得完"比"跑得快"更重要的地方。

设计原则：**采集层只落原始文本，不做任何解释**。所有解析逻辑放在 Python 层，
这样原始数据可以原样归档，事后换解析规则也能重新出报告（`--skip-collect`）。

## 关键取舍

### 1. 为什么按 `GPU 00000000:XX:00.0` 切段解析

`nvidia-smi -q` 的输出是一份"多卡串在一起"的文本，每张卡一个段落。
早期实现用 `re.search` 取第一个匹配，结果一台 4 卡机只有第 1 张卡的数据进入健康检查——
另外 3 张卡即使 85°C 也完全不会被发现。

现在先按 `^GPU [0-9a-f]{8}:` 切段，再逐段解析。这是整个工具**最重要的一条不变量**，
`tests/test_parse_detail.py::test_every_gpu_is_parsed` 专门守着它。

### 2. 为什么整机分取"最差卡"而不是平均分

巡检的语义是"这台机器还能不能留在池子里"。8 卡机里 1 张卡过热，平均下来可能还有 94 分，
看起来一切正常，但那张卡已经在降频甚至可能掉卡。取最小值能让问题卡直接决定整机结论，
配合报告里的逐卡明细，运维一眼知道该换哪一张。

### 3. 为什么 ECC 要区分 Volatile 和 Aggregate

`Aggregate` 是终身累计计数器，**永不清零**。如果按 `Aggregate > 0 即异常`来判，
一张两年前出过一次不可纠正错误的卡，此后每次巡检都会被判异常，告警很快就会被无视。

现在的语义：

| 情况 | 判定 | 处置动作 |
|------|------|----------|
| Volatile 不可纠正 > 0 | error | 正在出错，下线检修 |
| Aggregate 不可纠正 > 0，Volatile 为 0 | warn | 历史问题，跟进 RMA |
| Volatile 可纠正 > 0 | warn | 持续观察 |
| 仅 Aggregate 可纠正 > 0 | info | 记录即可 |

### 4. 为什么 P-State 和功耗都不参与「健康」判定

这两项是同一种错误：把**工况**当成**故障**。

- **P-State** 是功耗状态。空闲的 A100 停在 P8 是省电策略，拿它判异常会让每台夜间空闲的机器
  在早上巡检时全部飘红。
- **功耗** 是负载的直接反映。跑训练的卡 Power Draw 贴着 Power Limit（100% TDP）是**正常工况**，
  按「>90% 即异常」判，等于给每一张正在干活的卡报警。

现在的处理：P-State 只展示（`info`）；功耗只在**超过 Power Limit 2% 以上**时才告警（说明 limit 配置
或驱动有问题），贴近上限则给一条"满载运行"的提示。真正要判断是否降频，需要 SM 时钟与利用率，
单次快照做不到，所以不硬判。

### 5. 为什么要采 Xid 和 Retired Pages

温度高、ECC 有计数，都只能"怀疑"；Xid 能"定性"：

- `Xid 79` = GPU 从 PCIe 总线上掉了，基本等于这张卡不能再用
- `Xid 48` = 显存双比特错误，数据已损坏
- `Xid 13 / 31 / 43` 多半是应用非法访存或超时被杀，**不是硬件故障**，误判成 error 会天天狼来了
- `retired_pages.pending = Yes` 是 NVIDIA RMA 流程里的硬指标，重启后仍为 Yes 就该报修

所以 `XID_SEVERITY` 表把 Xid 分成 error / warn 两档，而不是"看见 Xid 就报红"。
`dmesg` 需要 root，读不到时记 `N/A` —— 又是同一条原则：**没查到 ≠ 没问题**。

### 6. 为什么宁可标 `N/A` 也不给分数

vGPU 实例读不到温度、功耗、ECC。如果把这些字段当成 0 参与评分，报告会给出一个漂亮的 100 分——
而实际上什么都没检查。所以：

- 全部指标为 `N/A` → 健康分显示 `N/A`
- ECC 段落存在但字段不认识 → 判 `warn`（"格式未识别"），**不是 `ok`**

宁可让人去确认，也不能给出错误的安心感。

### 7. 为什么阈值外置

不同卡的结温上限不一样（A10 约 82°C，H100 约 83-85°C），同一套数字套所有卡必然产生误报。
阈值放在 `thresholds.json`，按型号名子串匹配覆盖默认值，现场可以直接改而不动代码。

### 8. 为什么退出码要区分 1 和 2

`1` 是"没跑起来"（缺数据、解析失败），`2` 是"跑起来了但巡检不通过"。
接 cron 时这两者的处置完全不同：前者要修工具或采集链路，后者要去看机器。

## 数据结构约定

`gpu_detail.json`：

```json
{
  "driver_version": "535.129.03",
  "cuda_version": "12.2",
  "attached_gpus": 4,
  "gpus": [
    {
      "index": 0,
      "pci_bus_id": "00000000:07:00.0",
      "product_name": "NVIDIA A10",
      "gpu_current_temp": "46 C",
      "power_draw": "75.20 W",
      "power_limit": "150.00 W",
      "performance_state": "P0",
      "pcie_gen_max": "4",
      "pcie_gen_current": "4",
      "link_width_max": "16x",
      "link_width_current": "16x",
      "fb_memory_usage": { "total": "24576 MiB", "used": "512 MiB", "free": "24064 MiB" }
    }
  ]
}
```

各卡之间通过 `pci_bus_id` 关联 ECC 数据（`gpu_ecc.json` 用同样的键）。

`gpu_events.json`（Xid 与 retired_pages）：

```json
{
  "xid_available": true,
  "events": [
    { "pci": "09:00", "xid": 79, "time": "Thu Aug 21 09:47:55 2026", "raw": "NVRM: Xid ..." }
  ],
  "retired": { "07:00": "No", "09:00": "Yes" }
}
```

注意 `pci` 用的是归一化后的 `bus:device`：`nvidia-smi` 输出 `00000000:07:00.0`（8 位 domain），
`dmesg` 输出 `0000:07:00`（4 位），不归一化两边永远对不上。

`health_report.json` 的关键字段：`score`（整机，取最差卡）、`gpus[]`（逐卡评分、检查项与覆盖率）、
`coverage`（有效指标 x/y）、`summary`（各级别计数）、`worst_gpu`、`hostname`。

## 如何扩展

**加一个检查项**：在 `health_check.py` 里写一个 `_check_xxx(gpu)` 返回
`{'level','item','msg'}`，加进 `check_health()` 的列表即可，报告端无需改动。

**换一种采集源**：只要产出的 `gpu_detail.json` 符合上面的结构，
`health_check` 与 `generate_report` 可以完全复用（例如从 DCGM 采集）。

## 已知取舍

- 报告图表走 CDN，内网离线时降级为表格。做本地化会显著增大仓库体积，暂不做
- 拓扑图用 ECharts `circular` 布局，8 卡以上会比较拥挤，因此同时提供矩阵表格
- 没有历史对比：单次快照无法回答"这条 ECC 是这次新长的还是一直都有"，
  依赖 Volatile / Aggregate 的语义差异做近似判断，真正的解法是 Roadmap 里的历史基线
