# gpu-infra-probe

> GPU 服务器资产巡检工具：一条命令完成采集 → 解析 → 健康检查 → HTML 报告

[![CI](https://github.com/beishangye/gpu-infra-probe/actions/workflows/ci.yml/badge.svg)](https://github.com/beishangye/gpu-infra-probe/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.8%2B-3776ab)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-MIT-green)](LICENSE)

![巡检报告截图](docs/images/report-full.png)

## 这个工具解决什么问题

一台 8 卡 GPU 服务器的日常巡检，人工做要依次跑 `nvidia-smi`、`nvidia-smi -q`、`topo -m`、`lspci`、
`dmidecode`，再逐项比对温度、功耗、ECC、PCIe 链路，半小时起步，还容易漏看。

`gpu-infra-probe` 把这些动作固化成一条命令，输出一份可直接归档或发群的 HTML 报告，
并且**逐卡检查**——8 卡机里哪一张不健康，报告上就是哪一张，不会被其余健康卡拉平均分掩盖。

适用于：上架验收、日常巡检、故障排查前的现场取证、运维周报。

## 功能特性

- **一条命令跑完 5 个阶段**：采集 → 解析 → 健康检查 → 报告 → 自动打开
- **逐卡巡检**：每张卡独立解析、独立评分，整机分取最差卡
- **健康检查 8 项**：温度、功耗、ECC、内核 Xid、Retired Pages、PCIe 链路能力、NVLink 带宽、P-State
- **有证据链**：从 `dmesg` 提取 NVRM Xid（79 掉卡 / 48 DBE 直接判定硬件故障）、从 `retired_pages.pending` 拿 RMA 依据，不再只靠温度猜
- **PCIe 能力对比**：GPU 能力（gpumax）与主机能力（hostmax）对比，抓出「卡支持 Gen5、插槽只给 Gen3」；当前值低于最大值只算空闲省电，不扣分
- **NVLink 带宽**：每卡每条链路速率，单条掉成 N/A 或明显低于同伴就是 lane 丢失/劣化
- **Xid 归属核对**：PCI 地址对不上任何 GPU 的 Xid（NVSwitch / PCIe 桥）单独列出，不硬塞给某张卡
- **ECC 分级**：区分本次上电（Volatile）与终身累计（Aggregate），避免历史错误永久告警
- **不把工况当故障**：满载贴 TDP、空闲卡 P8 都属正常，不扣分
- **测不到不等于健康**：全部指标读不到时健康分显示 `N/A`，并给出「有效指标 x/y」覆盖率
- **阈值可配置**：`thresholds.json` 支持按 GPU 型号覆盖（H100 与 A10 的温度墙不同）
- **外部命令全带超时**：GPU 掉卡时 `nvidia-smi` 会挂死，`collect.sh` 每条命令默认 30s 超时
- **退出码可用**：`--fail-on error` 可接入 cron / Ansible / CI 做巡检门禁
- **零第三方依赖**：解析与报告生成只用 Python 标准库

## 快速开始

### 在 GPU 服务器上

```bash
git clone https://github.com/beishangye/gpu-infra-probe.git
cd gpu-infra-probe
python3 run_probe.py    # 出 ./data/、./report_<时间戳>.html，并自动把结论写入 ./db/probe.db
```

没有任何第三方依赖，Python ≥ 3.8 即可。

### 没有 GPU 也能看报告长什么样

仓库自带一份 4 卡 A10 的样本数据（其中一张过热、一张有历史 ECC 错误）：

```bash
mkdir -p data && cp examples/sample_data/* data/
python3 run_probe.py --skip-collect
```

或者直接打开仓库里的 [`examples/demo_report.html`](examples/demo_report.html) 看渲染结果。

## 命令行参数

| 参数 | 说明 |
|------|------|
| `--skip-collect` | 跳过采集，复用 `data/` 下已有数据（改模板后重新出报告时用） |
| `--data-dir PATH` | 指定数据目录，默认 `./data` |
| `--output PATH` | 指定报告输出路径，默认 `./report_<时间戳>.html` |
| `--no-open` | 不自动打开浏览器（服务器 / SSH 环境必备） |
| `--fail-on {warn,error}` | 存在该级别及以上问题时以退出码 2 结束 |
| `--db PATH` | SQLite 路径，默认 `db/probe.db`；**每次巡检自动写入**，首次运行自动建表 |
| `--no-db` | 不写数据库，只出报告（只要一份报告、或跑测试时用） |

### 退出码

| 退出码 | 含义 |
|--------|------|
| `0` | 巡检完成，未触发 `--fail-on` |
| `1` | 流程失败（缺采集数据、解析失败、模板缺失等） |
| `2` | 巡检完成但存在 `--fail-on` 指定级别的问题 |

接 cron 的例子：

```bash
# 每天 08:00 巡检，有 error 就发邮件
0 8 * * * cd /opt/gpu-infra-probe && python3 run_probe.py --no-open --fail-on error \
          || mail -s "GPU 巡检异常 $(hostname)" ops@example.com < /dev/null
```

## 健康检查规则

每张卡从 100 分起算，每条 `error` 扣 20、`warn` 扣 5，最低 0；整机分取所有卡中的最低分。
**只有真正判过的项才参与计分**——一项都判不出来时，健康分显示 `N/A` 而不是 100。

| 检查项 | 数据来源 | 判定 | 计分 |
|--------|----------|------|------|
| 温度 | `GPU Current Temp` | ≤75°C 正常；75-82°C 警告；>82°C 异常（按型号可覆盖） | ✅ |
| 功耗 | `Power Draw` / `Power Limit` | 超过上限 2% 以上 → 警告；贴近上限 → 满载提示（正常） | ✅ |
| ECC 不可纠正 | `-q -d ECC` 的 Volatile / Aggregate | 本次上电 >0 → 异常；仅历史累计 >0 → 警告 | ✅ |
| ECC 可纠正 | 同上 | 本次上电 >0 → 警告；仅历史 → 提示 | ✅ |
| 内核 Xid | `dmesg` 的 `NVRM: Xid` | 79 / 48 / 62 / 94 / 95 等 → 异常；13 / 31 / 43 等 → 警告 | ✅ |
| Retired Pages | `retired_pages.pending` | `Yes` → 异常（需重启后再看，仍为 Yes 即 RMA） | ✅ |
| PCIe 宽度 | `Link Width` 的 Max 与 Current | x16→x8 → 警告（不会为省电降宽，掉了就是接触/插槽问题） | ✅ |
| PCIe 能力 | `pcie.link.gen.gpumax` vs `hostmax` | GPU 支持 Gen5、主机只给 Gen3 → 警告（插错槽 / 转接卡 / BIOS） | ✅ |
| NVLink 带宽 | `nvidia-smi nvlink -s` | 单条链路 N/A → 警告；掉 1/4 以上 → 异常；速率明显偏低 → 警告 | ✅ |
| P-State | `Performance State` | **仅展示，不参与评分**（空闲卡常态 P8） | ❌ |

> 三条容易踩的坑，这里都刻意避开了：
> ① 满载训练的卡 Power Draw 就是贴着 TDP，判成异常等于给每张干活的卡拉黑；
> ② 空闲卡停在 P8、PCIe 降到 Gen1，都是省电策略，不是故障；
> ③ 判定 PCIe 不能只比「当前 vs 最大」——那只能看出省电降速，看不出「平台给不够」。
>
> 它们都是**工况**，不是**健康度**。

ECC 数据读到了但字段不认识时，标记为 `warn`（"格式未识别"）而不是 `ok`——**查不出来不等于没问题**。
Xid 需要 root 才能读 `dmesg`，读不到时记 `N/A`，同样不算健康。

### 阈值配置

默认阈值写在 `health_check.py`，可通过仓库根目录的 [`thresholds.json`](thresholds.json) 覆盖，支持按型号名子串匹配：

```json
{
  "temp":        { "ok_max": 75, "warn_max": 82 },
  "power_ratio": { "full_load_from": 0.98, "alarm_over": 1.02 },
  "models": {
    "H100": { "temp": { "ok_max": 78, "warn_max": 85 } }
  }
}
```

`power_ratio` 不是健康阈值而是工况描述：达到 `full_load_from` 视为满载（仅提示），
超过 `alarm_over` 才说明实际功耗突破了 Power Limit。

## 产出物

| 文件 | 说明 |
|------|------|
| `data/gpu_info.json` | GPU 基础信息（型号 / UUID / 显存 / 驱动） |
| `data/gpu_detail.json` | 逐卡详情（温度 / 功耗 / P-State / PCIe / 显存），`gpus` 为数组 |
| `data/gpu_ecc.json` | 逐卡 ECC 计数（volatile / aggregate） |
| `data/gpu_events.json` | 逐卡 Xid 事件与 retired_pages 状态（含未归属事件） |
| `data/gpu_nvlink.json` | 逐卡 NVLink 链路数与速率（最小/最大 GB/s、异常链路） |
| `data/pcie_link_*.csv` | 原始 PCIe 能力：gpumax / hostmax / 宽度 |
| `data/gpu_topology.json` | 互联拓扑矩阵 |
| `data/health_report.json` | 逐卡评分 + 检查项 + 覆盖率 + 整机汇总（含 hostname） |
| `data/xid_*.log`、`data/gpu_retired_*.csv` | Xid 与 retired_pages 的原始采集 |
| `report_<时间戳>.html` | 最终报告，单文件、可离线归档 |
| `db/probe.db` | 巡检历史库，每次运行自动追加（`--no-db` 可关闭） |

## 数据存储（可选，SQLite）

HTML 报告是**快照**，只能回答"现在健康吗"，回答不了"是不是在变坏"。加一层 SQLite 之后，
每次巡检的结论会落成表，可以查趋势、翻历史、看"这次比上次新出了什么问题"。

```bash
python3 run_probe.py --no-open                    # 巡检：默认自动写入 db/probe.db，无需初始化
python3 db_query.py latest                        # 每台机最新一次，每卡一行
python3 db_query.py errors --limit 20             # 最近的 warn / error 明细
python3 db_query.py trend --uuid GPU-xxxxxxxx     # 单卡温度 / 功耗 / ECC 按天趋势
python3 db_query.py regress                       # 最近两次对比：新增或升级的问题

python3 run_probe.py --no-open --no-db            # 只要报告，不写库
python3 db_init.py --force                        # 需要清空重来：删库重建
```

库文件默认落在 `db/probe.db`（相对脚本目录，不受当前工作目录影响），第一次跑就会自动建表，
所以 `db_init.py` 只在你需要指定路径或清空重来时用。

| 表 | 一行代表什么 |
|----|--------------|
| `probe_run` | 一次巡检（主机名 / 采集时间 / 驱动版本 / 整机分 / 覆盖率） |
| `gpu_sample` | 某张卡在某次巡检里的数值快照（温度 / 功耗 / ECC / PCIe / Xid 计数） |
| `health_finding` | 一张卡的一项检查结论（`item` + `level` + `message`） |
| `xid_event` | 一条 Xid 事件，保留原始日志行 |

三条设计约定：

- **幂等**：`run_uid = sha1(hostname|collect_time|uuid 列表)`，同一份数据导两次仍然只有一行；
- **NULL 不是 0**：字段取不到时存 `NULL`，绝不写 0——0 会被下游读成"没有 ECC 错误"；
- **旁路**：入库失败只打印警告，不影响已经生成的报告；不想入库加 `--no-db` 即可。

保留与备份：

```bash
python3 db_writer.py --db db/probe.db --prune-keep 90   # 每台机只保留最近 90 次（子表跟随级联删除）
sqlite3 db/probe.db "VACUUM INTO 'backup.db'"           # 在线备份，不用停写、不会拷到半页
```

> 它不解决 7×24 采集与告警——那是 DCGM Exporter + Prometheus 的活；也不适合 200 台机器同时写一个库文件。
> 定位是"单机巡检的历史档案"，机群规模化时请换 PostgreSQL 或直接上时序库。

## 目录结构

```
gpu-infra-probe/
├── collect.sh                # 采集层：nvidia-smi / lspci / dmidecode / dmesg（全部带超时）
├── parse_basic.py            # 解析层：--query-gpu CSV
├── parse_detail.py           # 解析层：nvidia-smi -q，按 GPU 段逐卡解析
├── parse_ecc.py              # 解析层：ECC 计数（兼容新旧两种格式）
├── parse_events.py           # 解析层：内核 Xid 事件 + retired_pages（含归属核对）
├── parse_nvlink.py           # 解析层：NVLink 链路带宽
├── parse_topo.py             # 解析层：topo -m 矩阵
├── health_check.py           # 健康检查：逐卡评分 + 阈值 + 覆盖率
├── generate_report.py        # 报告生成：数据注入模板
├── report_template.html      # 报告模板（Bootstrap + ECharts）
├── run_probe.py              # 主入口
├── db_init.py                # 存储层：建库（执行 db/schema.sql）
├── db_writer.py              # 存储层：巡检结果入库（幂等、单事务、失败不阻断）
├── db_query.py               # 存储层：latest / runs / errors / trend / regress
├── db/schema.sql             # 表与视图定义
├── thresholds.json           # 阈值配置（可选）
├── docs/
│   ├── DESIGN.md             # 设计说明：数据流与取舍
│   └── 字段速查手册.md        # GPU 硬件字段含义速查
├── examples/
│   ├── demo_report.html      # 用样本数据渲染出的报告
│   └── sample_data/          # 4 卡 A10 样本数据（含 Xid 79、过热卡）
├── tests/                    # pytest 用例，CI 在 Python 3.8-3.13 上跑
└── .github/workflows/ci.yml  # 静态检查 + 多版本测试 + 端到端
```

## 开发

```bash
pip install -r requirements-dev.txt
pytest              # 71 个用例
ruff check .        # 静态检查
```

测试全部基于 `examples/sample_data/` 的固定样本，不依赖真实 GPU，因此在任何机器和 CI 上都能跑。

## 真机验证

不是"跑通样例就算"，是真的开了一台 GPU 云主机跑出来的。
下面这份是**首次上机**跑出的报告原件（1 张 A10、空载、驱动 580.126.09）：

![真机巡检报告](docs/images/real-a10-report.png)

<sub>报告原件：[`examples/real_a10_report_first_run.html`](examples/real_a10_report_first_run.html)，可直接用浏览器打开。</sub>

运行环境：

<img src="docs/images/ecs-a10-console.png" width="720" alt="阿里云 GPU 实例规格">

| 项 | 值 |
|----|----|
| 环境 | 阿里云 ECS（华东1 · 杭州），Alibaba Cloud Linux 4 LTS |
| 规格 | 8 vCPU / 30 GiB / **1 × NVIDIA A10 整卡**（23028 MiB） |
| 驱动 / CUDA | **580.126.09 / 13.0** |
| 采集方式 | `python3 run_probe.py --no-open`，无第三方依赖 |
| 首次结果 | **6 项中 4 项可判定**，95 分（就是上面那张报告） |

### 逐项对比

| 检查项 | 首次运行（v1.1.0） | 修复后（v1.2.1） |
|--------|--------------------|------------------|
| 温度 | ok 27°C | ok 26°C |
| 功耗 | ❌ N/A | ✅ 9.9W / 150W（7%） |
| ECC | ok 0/0 | ok 0/0 |
| Xid | ok 无记录 | ok 无记录 |
| Retired Pages | ❌ 状态未知 | ⚠️ 仍取不到，v1.2.2 已加 `-q` 段回退，待复验 |
| PCIe | ⚠️ `Gen4→Gen1` 误报降速 | ✅ 能力 Gen4 x16，当前 Gen1 属空闲省电 |
| P-State | info P8 | info P8 |
| **评分·覆盖率** | **95 分 · 4/6** | **100 分 · 5/6** |

### 真机才暴露的四个问题

样本数据（驱动 535）一个都测不出来，现在全部固化成回归用例：
[`tests/test_compat_580.py`](tests/test_compat_580.py) 直接拿真机 `nvidia-smi -q` 输出当 fixture。

- **功耗恒为 N/A**：R580 把 `Power Draw` 拆成 `Average / Instantaneous Power Draw`，
  `Power Limit` 改名 `Current Power Limit`，旧正则整行不匹配。现按优先级依次尝试，取瞬时值。
- **UUID 为空**：字段改名 `GPU UUID`，旧正则只认 `UUID` 开头 → 数据库按 UUID 查趋势会失效。
- **Retired Pages 取不到**：A10 + R580 上 `--query-gpu=retired_pages.pending` 返回 `[N/A]`，
  只有 `-q` 的 Retired Pages 段里有真值，需要回退。
- **PCIe 误报**：`Gen4→Gen1` 在空载时是 ASPM 省电，和 P-State 掉 P8 是一回事。
  只比「当前速率 vs 最大速率」会给每一台空闲机器扣 5 分——这种误报会让运维直接不看报告。
  现在只有链路**宽度**下降（x16→x8）才判异常。

### 第二个环境：H200 × 8

| 项 | 值 |
|----|----|
| 环境 | 8 × NVIDIA H200（143771 MiB / 卡），驱动 595.71.05 / CUDA 13.2，Ubuntu 24.04 |
| 结果 | 8 卡两两 `NV18` 全互联，每卡 18 条 NVLink 均 26.562 GB/s，7/7 项可判定 |

这台机器暴露了第五个真机问题：**`nvidia-smi topo -m` 的表头带 ANSI 下划线转义**
（`\x1b[4mGPU0`）。旧代码用 `strip().startswith('GPU0')` 找表头，因为开头是转义字符
匹配不上，于是把第一行**数据**当成了表头——8 张卡只认出 1 列、矩阵只剩 7 行，
拓扑图变成一堆孤立节点、一条连线都没有。

修了三处：
1. 解析前先剥离 ANSI 转义序列；
2. 表头判定改成「首列是 GPUx、第二列是链路类型」的那一行，上下不依赖转义；
3. CPU / NUMA Affinity 按表头里的**实际列位置**取——矩阵中间夹着 10 个 NIC 列，
   过去按「1 + GPU 列数」算，会把 NIC0 的值当成 CPU Affinity。

回归用例 [`tests/test_parse_topo_h200.py`](tests/test_parse_topo_h200.py)，样本就是那台机器
原样采集的输出（**故意保留转义字符**，否则测不出这个问题）。

### 拓扑之外的三个判据（v1.3.0）

同一台机器的数据还暴露出「只比当前值」不够，于是补了三项：

**① PCIe 能力对比**。原来只比「当前 vs 最大」，修掉空闲降速的误报后，又漏掉了
「卡支持 Gen5、插槽只给 Gen3」这种真降速。现在用
`pcie.link.gen.gpumax` 与 `pcie.link.gen.hostmax` 对比，**能力不够才报，省电降速不报**。

**② NVLink 带宽**。拓扑图只回答「两张卡之间有没有 NVLink」，`nvidia-smi nvlink -s`
才回答「连得宽不宽」。这张卡 18 条链路是否都起来、速率是否都到 26.562 GB/s、
单条掉成 N/A 还是整体劣化——都能判。

**③ Xid 归属核对**。`dmesg` 里的 Xid 是带 PCI 地址的，但**不是每条都属于某张 GPU**
——`05:00` 就是这台机器上的 NVSwitch 桥。过去的实现会把对不上卡的事件静默丢掉，
现在单独列进报告的「异常汇总」（标记为「整机」），并且照原样存进数据库
（`xid_event.gpu_index` 记 NULL），既不硬塞给某张卡，也不假装没发生。

### 这一轮学到的

- **评分 100 不代表测全了**：修复后评分是 100，但覆盖率是 5/6 —— 少的那项被 `na` 掩盖了。
  两个指标不能互相替代，这也是报告里同时展示覆盖率的原因。
- **报告是对外交付物，版本号必须对得上**：首次报告印着 `v1.1.0`，而代码已是 1.2.x，
  因为版本号散落在四处各写一遍。现在收敛到 `probe_version.py` 单一来源，并加了测试锁住。

## 已知局限

- 只支持 NVIDIA GPU；AMD / Intel 需要替换采集命令
- 读取内核 Xid 需要 root 权限：非 root 运行时该检查显示 `N/A`（不会当成健康），建议 `sudo python3 run_probe.py`
- vGPU 场景下温度 / 功耗 / ECC 通常读不到，报告会标 `N/A` 并把健康分置为 `N/A`，而不是给一个假的 100 分
- 报告图表依赖 CDN 的 Bootstrap / ECharts；内网环境无外网时图表会降级，但拓扑矩阵表格包含同样的信息
- 目前是单机单次快照：每台机器用 `--data-dir nodes/<host>` 各自落盘，没有跨机汇总，也没有历史趋势
  （单次快照无法回答「这条 ECC 是这次新长的还是一直都有」，暂用 Volatile / Aggregate 的语义差异近似判断）

## Roadmap

- [ ] 多机聚合：`--dir nodes/*/` 出一份机柜级汇总，只列异常卡
- [ ] 历史基线：`data/history.jsonl` 记录每次巡检，报告出趋势与 ECC 增量
- [ ] Prometheus exporter：`--serve-metrics` 暴露 `/metrics`，接入现有监控
- [ ] 报告资源本地化：内网环境把 CDN 资源内联
- [ ] 资产脱敏开关：对外发送报告时隐藏 UUID / 序列号

## License

[MIT](LICENSE)
