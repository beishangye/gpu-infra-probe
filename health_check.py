#!/usr/bin/env python3
# gpu-infra-probe 健康检查模块
#
# 设计要点：
#   1. 逐卡检查、逐卡评分，整机分取「最差卡」——一台 8 卡机里 1 张过热就代表这台机器有风险，
#      不能被其余 7 张健康卡拉平均分掩盖。
#   2. 只有真正被判过的项（ok / warn / error）才参与评分。全部测不到时返回 None，
#      绝不把「测不到」当成「满分」。
#   3. P-State 是功耗状态不是健康指标（空闲卡常态 P8），只展示不评分。
#   4. 功耗不是健康指标：训练满载贴 TDP 是正常工作状态，只有超过 Power Limit 才算异常。
#   5. ECC 区分「本次上电(Volatile)」与「终身累计(Aggregate)」。
#   6. 判断不了的指标一律标 na / warn，绝不默认 ok。

import re
import sys
import json
from pathlib import Path

from parse_events import normalize_bus

DATA_DIR = Path(__file__).resolve().parent / "data"
THRESHOLDS_FILE = Path(__file__).resolve().parent / "thresholds.json"

DEFAULT_THRESHOLDS = {
    "temp": {"ok_max": 75, "warn_max": 82},
    # full_load_from：达到该比例视为满载（正常，仅提示）
    # alarm_over：超过该比例说明实际功耗突破了 Power Limit，才是异常
    "power_ratio": {"full_load_from": 0.98, "alarm_over": 1.02},
}

# 各卡温度墙不同，按型号名做子串匹配覆盖默认值
BUILTIN_MODEL_OVERRIDES = {
    "H100": {"temp": {"ok_max": 78, "warn_max": 85}},
    "H200": {"temp": {"ok_max": 78, "warn_max": 85}},
    "A100": {"temp": {"ok_max": 76, "warn_max": 83}},
    "A800": {"temp": {"ok_max": 76, "warn_max": 83}},
}

SCORE_PENALTY = {"error": 20, "warn": 5}

# 判过即计分的级别
JUDGED_LEVELS = ("ok", "warn", "error")

# 常见 Xid 的严重程度。error 级的都是硬件/驱动致命事件，
# 其中 48/62/63/79/94/95 基本等价于「这张卡要送修」。
XID_SEVERITY = {
    13: ("warn", "图形/计算引擎异常，多为应用触发"),
    31: ("warn", "GPU 内存页错误，多为非法访问"),
    32: ("warn", "Invalid PTE，多为非法内存访问"),
    43: ("warn", "GPU 停止处理命令，通常是应用超时被杀"),
    45: ("warn", "Robust Channel 错误"),
    74: ("warn", "NVLink 链路错误"),
    92: ("warn", "高带宽内存错误"),
    48: ("error", "显存双比特错误 DBE"),
    62: ("error", "内部微控制器错误"),
    63: ("error", "ECC 页退休失败"),
    64: ("error", "ECC 页退休失败"),
    79: ("error", "GPU 掉卡，已从 PCIe 总线消失"),
    94: ("error", "Contained ECC 错误"),
    95: ("error", "Uncontained ECC 错误"),
}


# ---------------------------------------------------------------------------
# 阈值加载
# ---------------------------------------------------------------------------
def load_thresholds(path=None):
    """读取 thresholds.json（可选），与内置默认值合并"""
    path = Path(path) if path else THRESHOLDS_FILE
    user_cfg = {}
    if path.exists():
        try:
            with open(path, 'r', encoding='utf-8') as f:
                user_cfg = json.load(f) or {}
        except (OSError, ValueError) as exc:
            print(f'[WARN] thresholds.json 读取失败，使用内置阈值：{exc}')

    cfg = {
        "temp": dict(DEFAULT_THRESHOLDS["temp"]),
        "power_ratio": dict(DEFAULT_THRESHOLDS["power_ratio"]),
        "models": dict(BUILTIN_MODEL_OVERRIDES),
    }
    cfg["temp"].update(user_cfg.get("temp", {}) or {})
    cfg["power_ratio"].update(user_cfg.get("power_ratio", {}) or {})
    for model, override in (user_cfg.get("models") or {}).items():
        merged = cfg["models"].get(model, {})
        cfg["models"][model] = {
            "temp": {**merged.get("temp", {}), **(override.get("temp") or {})},
            "power_ratio": {**merged.get("power_ratio", {}), **(override.get("power_ratio") or {})},
        }
    return cfg


def thresholds_for(gpu, cfg):
    """按 GPU 型号挑一组合适的阈值"""
    name = (gpu.get('product_name') or '').upper()
    for model, override in (cfg.get('models') or {}).items():
        if model.upper() in name:
            return {
                "temp": {**cfg["temp"], **override.get("temp", {})},
                "power_ratio": {**cfg["power_ratio"], **override.get("power_ratio", {})},
            }
    return {"temp": cfg["temp"], "power_ratio": cfg["power_ratio"]}


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------
def _is_na(value):
    if value is None:
        return True
    return str(value).strip().lower() in ('', 'n/a', '[n/a]', 'na', 'none', 'unknown')


def _parse_number(value):
    """'46 C' / '75.20 W' / '16x' -> float；解析不出返回 None"""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    m = re.search(r'-?\d+(?:\.\d+)?', str(value))
    return float(m.group(0)) if m else None


# ---------------------------------------------------------------------------
# 单项检查
# ---------------------------------------------------------------------------
def _check_temp(gpu, th):
    raw = gpu.get('gpu_current_temp')
    if _is_na(raw):
        return {'level': 'na', 'item': 'temp', 'msg': '温度 N/A（vGPU 或不支持读取）'}
    value = _parse_number(raw)
    if value is None:
        return {'level': 'na', 'item': 'temp', 'msg': f'温度无法解析: {raw}'}

    ok_max = th['temp']['ok_max']
    warn_max = th['temp']['warn_max']
    if value > warn_max:
        return {'level': 'error', 'item': 'temp',
                'msg': f'温度过高: {value:.1f}°C（阈值 {warn_max}°C）'}
    if value > ok_max:
        return {'level': 'warn', 'item': 'temp',
                'msg': f'温度偏高: {value:.1f}°C（阈值 {ok_max}°C）'}
    return {'level': 'ok', 'item': 'temp', 'msg': f'温度正常: {value:.1f}°C'}


def _check_power(gpu, th):
    """功耗本身不是健康指标。

    训练/推理满载时 Power Draw 贴着 Power Limit 是正常工况，
    判成异常会让每一张干活的卡都报错。只有两种情况值得说：
      1) 实际功耗超过设定上限（>2%）：Power Limit 配置或驱动异常
      2) 接近上限：给一条 info，提示需结合 SM 时钟判断是否降频
    """
    draw_raw = gpu.get('power_draw')
    limit_raw = gpu.get('power_limit')
    if _is_na(draw_raw) or _is_na(limit_raw):
        return {'level': 'na', 'item': 'power', 'msg': '功耗 N/A（vGPU 或不支持读取）'}

    draw = _parse_number(draw_raw)
    limit = _parse_number(limit_raw)
    if draw is None or not limit:
        return {'level': 'na', 'item': 'power', 'msg': f'功耗无法解析: {draw_raw}/{limit_raw}'}

    ratio = draw / limit
    text = f'{draw:.1f}W / {limit:.0f}W ({ratio * 100:.0f}%)'

    if ratio > th['power_ratio']['alarm_over']:
        return {'level': 'warn', 'item': 'power',
                'msg': f'功耗超过设定上限: {text}（检查 Power Limit 配置）'}
    if ratio >= th['power_ratio']['full_load_from']:
        return {'level': 'info', 'item': 'power',
                'msg': f'满载运行: {text}（正常，是否降频需结合 SM 时钟判断）'}
    return {'level': 'ok', 'item': 'power', 'msg': f'功耗正常: {text}'}


def _check_pstate(gpu):
    raw = gpu.get('performance_state')
    if _is_na(raw):
        return {'level': 'na', 'item': 'pstate', 'msg': 'P-State N/A'}
    # P-State 是功耗状态而非健康指标：空闲卡在 P8 是正常的，因此只展示不评分
    return {'level': 'info', 'item': 'pstate',
            'msg': f'P-State {str(raw).strip()}（功耗状态，不参与评分）'}


def _check_pcie(gpu):
    """PCIe 链路检查

    这里必须把两件事分开，否则会误报：
      - 宽度（x16 → x8）：不会为了省电而降，掉了基本是金手指 / 插槽 / 转接卡问题 → warn
      - 速率（Gen4 → Gen1）：GPU 空闲时会主动降速省电（ASPM），和 P-State 掉 P8 一样正常

    真机（阿里云 A10 / 驱动 580）上空载就是 Gen4→Gen1、宽度 x16 不变。
    只比「当前 vs 最大」会给每一台空闲机器扣 5 分，这是不可接受的误报。
    """
    gen_max = _parse_number(gpu.get('pcie_gen_max'))
    gen_cur = _parse_number(gpu.get('pcie_gen_current'))
    width_max = _parse_number(gpu.get('link_width_max'))
    width_cur = _parse_number(gpu.get('link_width_current'))

    if gen_max is None and width_max is None:
        return {'level': 'na', 'item': 'pcie', 'msg': 'PCIe 链路信息 N/A'}

    gen_text = f'Gen{gen_cur:.0f}' if gen_cur is not None else 'Gen?'
    width_text = f'x{width_cur:.0f}' if width_cur is not None else 'x?'
    gen_max_text = f'Gen{gen_max:.0f}' if gen_max is not None else 'Gen?'
    width_max_text = f'x{width_max:.0f}' if width_max is not None else 'x?'

    if width_cur is not None and width_max is not None and width_cur < width_max:
        return {'level': 'warn', 'item': 'pcie',
                'msg': f'PCIe 链路宽度下降: {width_max_text}→{width_text}（检查金手指与插槽）'}

    # 能力对比：卡本身支持 Gen5、但主机/槽位只给到 Gen3 —— 这是真降速，
    # 不是省电。只有 --query-gpu 的 gpumax / hostmax 能看出来，
    # 因为 -q 里的「Max」是协商后的结果，平台给多少它就是多少。
    gen_gpumax = _parse_number(gpu.get('pcie_gen_gpumax'))
    gen_hostmax = _parse_number(gpu.get('pcie_gen_hostmax'))
    if gen_gpumax is not None and gen_hostmax is not None and gen_gpumax > gen_hostmax:
        return {'level': 'warn', 'item': 'pcie',
                'msg': f'PCIe 能力受限: GPU 支持 Gen{gen_gpumax:.0f}，'
                       f'主机/插槽只给 Gen{gen_hostmax:.0f}（检查插槽、转接卡、BIOS 设置）'}

    if gen_cur is not None and gen_max is not None and gen_cur < gen_max:
        return {'level': 'ok', 'item': 'pcie',
                'msg': f'PCIe 链路能力 {gen_max_text} {width_max_text}'
                       f'（当前 {gen_text}，空闲省电降速，属正常）'}

    return {'level': 'ok', 'item': 'pcie', 'msg': f'PCIe 链路正常: {gen_text} {width_text}'}


def _check_nvlink(entry, expected_links=None):
    """NVLink 链路带宽检查

    拓扑图只回答「两张卡之间有没有 NVLink」；这里回答「连得宽不宽」。
    H200 每卡 18 条、每条 26.562 GB/s，某条掉成 N/A 或明显低于同伴，
    就是 lane 丢失 / 链路劣化的直接证据。
    """
    if not entry:
        return {'level': 'na', 'item': 'nvlink',
                'msg': 'NVLink 数据 N/A（单卡 / vGPU / 该卡不支持 NVLink）'}

    links = entry.get('link_count') or 0
    if links == 0:
        return {'level': 'na', 'item': 'nvlink', 'msg': '该卡无 NVLink 链路'}

    down = entry.get('down_links') or []
    slow = entry.get('slow_links') or []
    top = entry.get('max_gbs')
    low = entry.get('min_gbs')
    speed_text = f'{low:.3f}~{top:.3f} GB/s' if low is not None and top is not None else 'N/A'

    if len(down) >= max(3, links // 4):
        return {'level': 'error', 'item': 'nvlink',
                'msg': f'{len(down)}/{links} 条 NVLink 不可用（{speed_text}），'
                       f'互联能力显著下降，需检查链路与 NVSwitch'}

    if down:
        return {'level': 'warn', 'item': 'nvlink',
                'msg': f'{len(down)}/{links} 条 NVLink 不可用（{speed_text}），'
                       f'数据会绕路，带宽下降需关注'}

    if slow:
        return {'level': 'warn', 'item': 'nvlink',
                'msg': f'{len(slow)}/{links} 条 NVLink 速率偏低（{speed_text}），疑似 lane 劣化'}

    if expected_links and links < expected_links:
        return {'level': 'warn', 'item': 'nvlink',
                'msg': f'链路数 {links} 少于同机其他卡（{expected_links}），疑似部分 lane 未起来'}

    return {'level': 'ok', 'item': 'nvlink',
            'msg': f'{links} 条链路均正常，速率 {speed_text}'}


def _check_ecc(ecc):
    """ecc 结构来自 parse_ecc：{'volatile': {...}, 'aggregate': {...}}"""
    if not ecc:
        return {'level': 'na', 'item': 'ecc', 'msg': 'ECC 无数据（vGPU / 不支持 ECC / 采集失败）'}

    vol = ecc.get('volatile') or {}
    agg = ecc.get('aggregate') or {}
    if not (vol.get('parsed') or agg.get('parsed')):
        return {'level': 'warn', 'item': 'ecc',
                'msg': 'ECC 段存在但格式未识别，未计入评分（请检查驱动版本）'}

    vol_u = vol.get('uncorrectable', 0) or 0
    agg_u = agg.get('uncorrectable', 0) or 0
    vol_c = vol.get('correctable', 0) or 0
    agg_c = agg.get('correctable', 0) or 0

    if vol_u > 0:
        return {'level': 'error', 'item': 'ecc',
                'msg': f'ECC 不可纠正错误（本次上电）{vol_u}，显存可能已损坏，建议下线检修'}
    if agg_u > 0:
        return {'level': 'warn', 'item': 'ecc',
                'msg': f'ECC 不可纠正错误（历史累计）{agg_u}，本次上电未复现，建议跟进 RMA'}
    if vol_c > 0:
        return {'level': 'warn', 'item': 'ecc', 'msg': f'ECC 可纠正错误（本次上电）{vol_c}，持续观察'}
    if agg_c > 0:
        return {'level': 'info', 'item': 'ecc', 'msg': f'ECC 可纠正错误（历史累计）{agg_c}，无需处理'}
    return {'level': 'ok', 'item': 'ecc', 'msg': 'ECC 无错误'}


def _check_xid(events):
    """Xid 是判断 GPU 硬件故障最直接的证据，来自内核日志"""
    if not events:
        return {'level': 'na', 'item': 'xid',
                'msg': 'Xid 未采集（dmesg 通常需要 root 权限）'}
    if not events.get('xid_available'):
        return {'level': 'na', 'item': 'xid', 'msg': '内核日志不可读（dmesg 需要 root 权限）'}

    items = events.get('xid') or []
    if not items:
        return {'level': 'ok', 'item': 'xid', 'msg': '内核日志无 Xid 记录'}

    errors = [e for e in items if XID_SEVERITY.get(e.get('xid'), ('warn', ''))[0] == 'error']
    if errors:
        latest = errors[-1]
        code = latest.get('xid')
        detail = XID_SEVERITY.get(code, ('error', '未知 Xid'))[1]
        when = latest.get('time') or '时间未知'
        return {'level': 'error', 'item': 'xid',
                'msg': f'Xid {code}（{detail}）出现 {len(errors)} 次，最近一次 {when}，需硬件排查'}

    latest = items[-1]
    code = latest.get('xid')
    detail = XID_SEVERITY.get(code, ('warn', '未知 Xid'))[1]
    return {'level': 'warn', 'item': 'xid',
            'msg': f'Xid {code} 出现 {len(items)} 次（{detail}），非硬件故障但需关注'}


def _check_retired(events, gpu=None):
    """retired_pages.pending = Yes 表示有显存页被退休待处理，是 RMA 的硬证据

    数据有两个来源：--query-gpu 的 CSV（parse_events），以及 -q 的 "Retired Pages" 段。
    R580 + A10 实测 --query-gpu 会返回 [N/A]，只有 -q 里还有值，所以要能回退。
    """
    pending_raw = events.get('retired_pending') if events else None
    if _is_na(pending_raw) and gpu:
        pending_raw = gpu.get('retired_pending')
    if _is_na(pending_raw):
        return {'level': 'na', 'item': 'retired', 'msg': 'Retired Pages 状态未知'}

    pending = str(pending_raw).strip().lower()
    if pending in ('yes', 'true', '1'):
        return {'level': 'error', 'item': 'retired',
                'msg': '存在待处理退休显存页（retired_pages.pending = Yes），重启后仍为 Yes 需 RMA'}
    if pending in ('no', 'false', '0'):
        return {'level': 'ok', 'item': 'retired', 'msg': '无待处理退休页'}
    return {'level': 'na', 'item': 'retired',
            'msg': f'Retired Pages 值无法识别: {pending_raw}'}


# ---------------------------------------------------------------------------
# 评分与汇总
# ---------------------------------------------------------------------------
def check_health(gpu, ecc=None, thresholds=None, events=None, nvlink=None, peer_link_count=None):
    """对单张卡执行全部检查，返回 checks 列表

    thresholds 为 None 时按 GPU 型号自动挑选阈值（H100 的温度墙与 A10 不同）。
    """
    if thresholds is None:
        thresholds = thresholds_for(gpu, load_thresholds())
    th = thresholds
    return [
        _check_temp(gpu, th),
        _check_power(gpu, th),
        _check_ecc(ecc),
        _check_xid(events),
        _check_retired(events, gpu),
        _check_pcie(gpu),
        _check_nvlink(nvlink, peer_link_count),
        _check_pstate(gpu),
    ]


def calc_health_score(checks):
    """只按「真正判过的项」计分

    一条 ok/warn/error 都没有时返回 None——测不到不等于健康，
    vGPU 这类只能读到 P-State 的场景必须显示 N/A，而不是 100。
    """
    judged = [c for c in checks if c['level'] in JUDGED_LEVELS]
    if not judged:
        return None
    score = 100
    for check in judged:
        score -= SCORE_PENALTY.get(check['level'], 0)
    return max(0, score)


def check_coverage(checks):
    """有效指标覆盖率

    total 固定为「应当判定的项数」（排除只展示的 P-State），judged 为真正给出结论的项数。
    这样不同卡的分母一致：分母相同才能一眼看出「这张卡有几项没验到」。
    """
    scorable = [c for c in checks if c['item'] != 'pstate']
    judged = sum(1 for c in scorable if c['level'] in JUDGED_LEVELS)
    return {'judged': judged, 'total': len(scorable)}


def _as_gpu_list(detail):
    """兼容旧版单卡结构的 gpu_detail.json"""
    gpus = detail.get('gpus')
    if gpus:
        return gpus
    if detail.get('gpu_current_temp') or detail.get('performance_state'):
        legacy = dict(detail)
        legacy.setdefault('index', 0)
        legacy.setdefault('pci_bus_id', None)
        return [legacy]
    return []


def _events_for(events_map, bus_id):
    """按 PCI bus 取该卡的 Xid / retired 信息"""
    if not events_map:
        return None
    return events_map.get(normalize_bus(bus_id))


def _machine_findings(unassigned_xid=None, total_xid=None):
    """整机级结论：不属于任何单张卡，但要出现在报告里

    Xid 的 PCI 地址如果对不上任何 GPU，说明事件来自 NVSwitch / PCIe 桥。
    以前这类事件会被静默丢掉，既看不出织网有问题，也没法解释「为什么这条 Xid
    没归到任何一张卡上」。现在单独列出来。
    """
    findings = []
    items = unassigned_xid or []
    if items:
        codes = sorted({e.get('xid') for e in items if e.get('xid') is not None})
        buses = sorted({e.get('pci') for e in items if e.get('pci')})
        level = 'error' if any(XID_SEVERITY.get(c, ('warn', ''))[0] == 'error' for c in codes) else 'warn'
        findings.append({
            'level': level,
            'item': 'xid_unassigned',
            'msg': (f'{len(items)} 条 Xid 的 PCI 地址不属于任何 GPU'
                    f'（PCI {", ".join(buses)}；Xid {", ".join(str(c) for c in codes)}），'
                    f'多为 NVSwitch / PCIe 桥事件，已排除在单卡评分外，建议结合 lspci 排查'),
        })
    elif total_xid:
        findings.append({
            'level': 'info',
            'item': 'xid_scope',
            'msg': f'Xid 归属核对通过：{total_xid} 条事件全部匹配到具体 GPU（PCI 地址一致）',
        })
    return findings


def _load_nvlink_map(data_dir, gpus):
    """读取 gpu_nvlink.json，按 GPU index 建索引"""
    path = data_dir / 'gpu_nvlink.json'
    if not path.exists():
        return {}
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except (OSError, ValueError) as exc:
        print(f'[WARN] gpu_nvlink.json 读取失败，NVLink 检查将标记为 N/A：{exc}')
        return {}

    by_uuid = {g.get('uuid'): g for g in gpus if g.get('uuid')}
    result = {}
    for item in data.get('gpus') or []:
        entry = dict(item)
        # index 对不上时按 UUID 兜底（多卡机 index 与 nvlink 输出一致，通常用不上）
        index = entry.get('index')
        if index is None and entry.get('uuid') in by_uuid:
            index = by_uuid[entry['uuid']].get('index')
        if index is not None:
            result[index] = entry
    return result


def run_health_check(detail, ecc_map=None, events_map=None, thresholds=None,
                     nvlink_map=None, unassigned_xid=None, total_xid=None):
    """逐卡检查并汇总，返回整机报告

    unassigned_xid：PCI 地址对不上任何 GPU 的 Xid 事件（多为 NVSwitch / PCIe 桥），
    必须单独列出来，既不能塞给某张卡，也不能悄悄丢掉。
    """
    cfg = thresholds or load_thresholds()
    ecc_map = ecc_map or {}
    nvlink_map = nvlink_map or {}
    gpus = _as_gpu_list(detail)

    if not gpus:
        return {
            'score': None,
            'gpu_count': 0,
            'summary': {'error': 0, 'warn': 0, 'info': 0, 'ok': 0, 'na': 0},
            'coverage': {'judged': 0, 'total': 0},
            'gpus': [],
            'checks': [],
            'machine_checks': [],
            'worst_gpu': None,
        }

    gpu_reports = []
    summary = {'error': 0, 'warn': 0, 'info': 0, 'ok': 0, 'na': 0}
    flat_checks = []
    # 同机最健康的卡有几条链路，作为「链路数是否偏少」的参照
    peer_links = max((v.get('link_count') or 0 for v in nvlink_map.values()), default=0) or None

    for gpu in gpus:
        bus_id = gpu.get('pci_bus_id')
        gpu_index = gpu.get('index')
        checks = check_health(
            gpu,
            ecc=ecc_map.get(bus_id),
            thresholds=thresholds_for(gpu, cfg),
            events=_events_for(events_map, bus_id),
            nvlink=nvlink_map.get(gpu_index),
            peer_link_count=peer_links,
        )
        for check in checks:
            summary[check['level']] = summary.get(check['level'], 0) + 1
            flat_checks.append(dict(check, gpu_index=gpu.get('index')))

        gpu_reports.append({
            'index': gpu.get('index'),
            'pci_bus_id': bus_id,
            'product_name': gpu.get('product_name'),
            'score': calc_health_score(checks),
            'coverage': check_coverage(checks),
            'checks': checks,
        })

    scored = [g for g in gpu_reports if g['score'] is not None]
    overall = min(g['score'] for g in scored) if scored else None
    worst = min(scored, key=lambda g: g['score']) if scored else None

    # 整机覆盖率取「最差卡」的覆盖率，避免用健康卡的数据掩盖测不到的卡
    if worst:
        coverage = worst['coverage']
    elif gpu_reports:
        coverage = gpu_reports[0]['coverage']
    else:
        coverage = check_coverage([])

    machine_checks = _machine_findings(unassigned_xid, total_xid)
    for check in machine_checks:
        summary[check['level']] = summary.get(check['level'], 0) + 1

    return {
        'score': overall,
        'gpu_count': len(gpu_reports),
        'summary': summary,
        'coverage': coverage,
        'gpus': gpu_reports,
        'checks': flat_checks,
        'machine_checks': machine_checks,
        'worst_gpu': {'index': worst['index'], 'pci_bus_id': worst['pci_bus_id']} if worst else None,
    }


def build_events_map(events_data, gpus):
    """把 parse_events 产出的数据按 PCI bus 归并到每张卡"""
    if not events_data:
        return {}

    xid_available = bool(events_data.get('xid_available'))
    by_bus = {}
    for event in events_data.get('events') or []:
        by_bus.setdefault(event.get('pci'), []).append(event)
    retired = events_data.get('retired') or {}

    events_map = {}
    for gpu in gpus:
        bus = normalize_bus(gpu.get('pci_bus_id'))
        if not bus:
            continue
        events_map[bus] = {
            'xid_available': xid_available,
            'xid': by_bus.get(bus, []),
            'retired_pending': retired.get(bus),
        }
    return events_map


def unassigned_xid(events_data, gpus):
    """挑出 PCI 地址对不上任何 GPU 的 Xid 事件（多为 NVSwitch / PCIe 桥）"""
    if not events_data:
        return []
    gpu_buses = {normalize_bus(g.get('pci_bus_id')) for g in gpus}
    gpu_buses.discard(None)
    return [e for e in (events_data.get('events') or []) if e.get('pci') not in gpu_buses]


def _load_events_raw(data_dir):
    """读取 gpu_events.json 原文（需要全量事件才能做归属核对）"""
    path = data_dir / 'gpu_events.json'
    if not path.exists():
        return {}
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f) or {}
    except (OSError, ValueError) as exc:
        print(f'[WARN] gpu_events.json 读取失败：{exc}')
        return {}


def _load_events_map(data_dir, detail):
    """读取 gpu_events.json 并归并到每张卡"""
    events_path = data_dir / 'gpu_events.json'
    if not events_path.exists():
        return {}

    try:
        with open(events_path, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except (OSError, ValueError) as exc:
        print(f'[WARN] gpu_events.json 读取失败，Xid 检查将标记为 N/A：{exc}')
        return {}

    return build_events_map(data, _as_gpu_list(detail))


def main(data_dir=None):
    """读取 gpu_detail.json + gpu_ecc.json + gpu_events.json，写出 health_report.json"""
    data_dir = Path(data_dir) if data_dir else DATA_DIR

    detail_path = data_dir / 'gpu_detail.json'
    if not detail_path.exists():
        print(f'[ERROR] 未找到 {detail_path}，请先执行 parse_detail.py')
        return False
    with open(detail_path, 'r', encoding='utf-8') as f:
        detail = json.load(f)

    ecc_map = {}
    ecc_path = data_dir / 'gpu_ecc.json'
    if ecc_path.exists():
        try:
            with open(ecc_path, 'r', encoding='utf-8') as f:
                for item in (json.load(f).get('gpus') or []):
                    ecc_map[item.get('pci_bus_id')] = item
        except (OSError, ValueError) as exc:
            print(f'[WARN] gpu_ecc.json 读取失败，ECC 检查将标记为 N/A：{exc}')

    gpus = _as_gpu_list(detail)
    events_map = _load_events_map(data_dir, detail)
    events_raw = _load_events_raw(data_dir)
    total_xid = len(events_raw.get('events') or [])
    unassigned = unassigned_xid(events_raw, gpus)
    nvlink_map = _load_nvlink_map(data_dir, gpus)

    report = run_health_check(detail, ecc_map, events_map,
                              nvlink_map=nvlink_map,
                              unassigned_xid=unassigned,
                              total_xid=total_xid)

    # 带上主机名，多机汇总时不会串台
    meta_path = data_dir / 'latest_meta.json'
    if meta_path.exists():
        try:
            with open(meta_path, 'r', encoding='utf-8') as f:
                report['hostname'] = (json.load(f) or {}).get('hostname')
        except (OSError, ValueError):
            pass

    out_path = data_dir / 'health_report.json'
    with open(out_path, 'w', encoding='utf-8') as f:
        json.dump(report, f, indent=2, ensure_ascii=False)

    score = report['score']
    worst = report['worst_gpu']
    tail = f"（最差卡：GPU{worst['index']}）" if worst else ''
    coverage = report.get('coverage') or {}
    if report['gpu_count']:
        tail += f"（有效指标 {coverage.get('judged', 0)}/{coverage.get('total', 0)} 项）"
    print(f"健康评分: {score if score is not None else 'N/A'} / 100{tail}")
    for gpu in report['gpus']:
        gpu_score = gpu['score'] if gpu['score'] is not None else 'N/A'
        cov = gpu.get('coverage') or {}
        print(f"  GPU{gpu['index']} [{gpu_score}] 有效指标 {cov.get('judged', 0)}/{cov.get('total', 0)}")
        for check in gpu['checks']:
            if check['level'] in ('error', 'warn'):
                print(f"      [{check['level'].upper():5s}] {check['msg']}")
    for check in report.get('machine_checks') or []:
        if check['level'] in ('error', 'warn'):
            print(f"  [{check['level'].upper():5s}] {check['msg']}")
    print(f'  -> JSON 已写出: {out_path}')
    return True


if __name__ == '__main__':
    sys.exit(0 if main() else 1)
