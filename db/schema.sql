-- gpu-infra-probe 存储层：SQLite 3
--
-- 设计原则
--   1. 原始采集文件（data/*.txt）仍然是唯一证据，数据库只存"结构化结论"，不存原文；
--   2. 一次巡检 = 一个 probe_run，一张卡 = 一条 gpu_sample，一条检查结论 = 一条 health_finding；
--   3. 所有字段可 NULL —— GPU 型号不同、vGPU、无 root 权限都会导致字段取不到，
--      用 NULL 表达"没测到"，绝不用 0 冒充。
--   4. 幂等键 run_uid，同一份数据重复导入不会产生重复行。

PRAGMA journal_mode = WAL;   -- 写不阻塞读：cron 写入时仍可以查询
PRAGMA foreign_keys = ON;

-- ---------------------------------------------------------------------------
-- 一次巡检（一台机器、一个时间点）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS probe_run (
    run_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    run_uid         TEXT    NOT NULL UNIQUE,          -- sha1(hostname|collect_time|uuid列表)
    hostname        TEXT    NOT NULL,
    collect_time    TEXT    NOT NULL,                 -- 'YYYY-MM-DD HH:MM:SS'，采集机本地时间
    tool_version    TEXT,
    driver_version  TEXT,
    cuda_version    TEXT,
    gpu_count       INTEGER NOT NULL DEFAULT 0,
    score           INTEGER,                          -- 整机分（取最差卡），测不到时为 NULL
    coverage_judged INTEGER,                          -- 有效指标项数
    coverage_total  INTEGER,                          -- 应判定项数
    data_dir        TEXT,                             -- 本次原始数据目录，便于回溯
    report_path     TEXT,                             -- 本次 HTML 报告路径
    inserted_at     TEXT    NOT NULL DEFAULT (datetime('now', 'localtime'))
);

CREATE INDEX IF NOT EXISTS idx_run_host_time ON probe_run(hostname, collect_time DESC);

-- ---------------------------------------------------------------------------
-- 每张卡在每个时间点的数值快照（趋势分析全靠这张表）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS gpu_sample (
    sample_id             INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id                INTEGER NOT NULL REFERENCES probe_run(run_id) ON DELETE CASCADE,
    gpu_index             INTEGER NOT NULL,
    gpu_uuid              TEXT,                       -- 跨机器唯一，趋势查询的主键
    pci_bus_id            TEXT,
    product_name          TEXT,
    mem_total_mib         INTEGER,
    mem_used_mib          INTEGER,
    temp_c                REAL,
    power_draw_w          REAL,
    power_limit_w         REAL,
    power_ratio           REAL,                       -- draw/limit，满载≈1.0 属正常
    pstate                TEXT,
    pcie_gen_max          INTEGER,
    pcie_gen_cur          INTEGER,
    pcie_width_max        INTEGER,
    pcie_width_cur        INTEGER,
    ecc_vol_correctable   INTEGER,                    -- 本次上电
    ecc_vol_uncorrectable INTEGER,
    ecc_agg_correctable   INTEGER,                    -- 终身累计
    ecc_agg_uncorrectable INTEGER,
    retired_pending       TEXT,                       -- Yes/No，Yes 是 RMA 硬证据
    xid_count             INTEGER DEFAULT 0,
    xid_error_count       INTEGER DEFAULT 0,          -- 其中被判为 error 级的条数
    health_score          INTEGER,
    health_level          TEXT,                       -- ok/warn/error/unknown
    coverage_judged       INTEGER,
    coverage_total        INTEGER,
    UNIQUE (run_id, gpu_index)                        -- 同一 run 里一张卡只能有一行
);

CREATE INDEX IF NOT EXISTS idx_sample_uuid_time ON gpu_sample(gpu_uuid, sample_id);
CREATE INDEX IF NOT EXISTS idx_sample_bus ON gpu_sample(pci_bus_id);

-- ---------------------------------------------------------------------------
-- 检查结论明细（7 项 × 每张卡）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS health_finding (
    finding_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id     INTEGER NOT NULL REFERENCES probe_run(run_id) ON DELETE CASCADE,
    gpu_index  INTEGER NOT NULL,
    item       TEXT    NOT NULL,                      -- temp/power/ecc/xid/retired/pcie/pstate
    level      TEXT    NOT NULL,                      -- ok/info/na/warn/error
    message    TEXT
);

CREATE INDEX IF NOT EXISTS idx_finding_run ON health_finding(run_id, gpu_index);
CREATE INDEX IF NOT EXISTS idx_finding_level ON health_finding(level);

-- ---------------------------------------------------------------------------
-- Xid 事件明细：硬件故障的第一手证据，必须保留 raw 原文
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS xid_event (
    event_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id     INTEGER NOT NULL REFERENCES probe_run(run_id) ON DELETE CASCADE,
    gpu_index  INTEGER,
    pci_bus    TEXT,                                  -- 归一化后的 'bus:device'，如 '09:00'
    xid_code   INTEGER NOT NULL,
    event_time TEXT,
    raw        TEXT
);

CREATE INDEX IF NOT EXISTS idx_xid_code ON xid_event(xid_code);

-- ---------------------------------------------------------------------------
-- 视图：每台机器「最新一次」的每卡状态（没巡检过的机器不出现）
-- ---------------------------------------------------------------------------
CREATE VIEW IF NOT EXISTS v_gpu_latest AS
SELECT s.*, r.hostname, r.collect_time
FROM gpu_sample s
JOIN probe_run r ON r.run_id = s.run_id
WHERE r.run_id = (
    SELECT p.run_id FROM probe_run p
    WHERE p.hostname = r.hostname
    ORDER BY p.collect_time DESC, p.run_id DESC
    LIMIT 1
);

-- 视图：所有需要人看的结论（warn / error）
CREATE VIEW IF NOT EXISTS v_attention AS
SELECT r.hostname,
       r.collect_time,
       f.gpu_index,
       f.item,
       f.level,
       f.message
FROM health_finding f
JOIN probe_run r ON r.run_id = f.run_id
WHERE f.level IN ('warn', 'error');
