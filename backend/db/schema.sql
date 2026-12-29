-- astock-v2 存储层 DDL（SQLite 方言）
--
-- 设计口径：
--   1) 只把「用户手写 / 不可重建 / 需要事务」的资产入库；raw/ snapshot/ cases/
--      profile/ charts/ 等大块不可变产物继续留文件。
--   2) 每张表都带 owner 列，为将来多用户预留；单用户时恒为 'default'。
--   3) payload 保存整行原始 JSON（ensure_ascii=False）。业务列是从 payload 抽出的
--      索引列，只用于查询与排序，不参与还原 —— 因此库读回的数据与文件逐字段等价，
--      不会因为「ORM 映射漏字段」而丢信息。
--   4) 所有主键都可幂等 UPSERT；realized 是只增台账，用 payload 指纹去重。
--
-- 表分组：
--   core 7 张  holdings / watchlist / stops / realized / tracking_plans /
--              tracking_periods / news_daily
--   补充 1 张  pnl_daily（实测发现 portfolio/pnl_daily.json 也是不可重建台账）
--   系统 3 张  job_runs（阶段 4 去重）/ job_defs（自定义 cron）/ schema_meta
-- schema 1.1 起加入 job_defs；全部用 CREATE TABLE IF NOT EXISTS，老库自动升级。

CREATE TABLE IF NOT EXISTS schema_meta (
  key         TEXT PRIMARY KEY,
  value       TEXT NOT NULL,
  updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS holdings (
  owner       TEXT NOT NULL DEFAULT 'default',
  code        TEXT NOT NULL,
  name        TEXT,
  cost        REAL,
  quantity    REAL,
  payload     TEXT NOT NULL,
  updated_at  TEXT NOT NULL,
  PRIMARY KEY (owner, code)
);
CREATE INDEX IF NOT EXISTS ix_holdings_owner ON holdings(owner);

CREATE TABLE IF NOT EXISTS watchlist (
  owner       TEXT NOT NULL DEFAULT 'default',
  code        TEXT NOT NULL,
  name        TEXT,
  payload     TEXT NOT NULL,
  updated_at  TEXT NOT NULL,
  PRIMARY KEY (owner, code)
);
CREATE INDEX IF NOT EXISTS ix_watchlist_owner ON watchlist(owner);

-- stops 是一个整体对象（date / items / history），不是行数组，按 scope 存一份
CREATE TABLE IF NOT EXISTS stops (
  owner       TEXT NOT NULL DEFAULT 'default',
  scope       TEXT NOT NULL DEFAULT 'default',
  payload     TEXT NOT NULL,
  updated_at  TEXT NOT NULL,
  PRIMARY KEY (owner, scope)
);

-- 已清仓台账：只增不改，fingerprint = sha256(payload)[:32]
CREATE TABLE IF NOT EXISTS realized (
  owner        TEXT NOT NULL DEFAULT 'default',
  fingerprint  TEXT NOT NULL,
  code         TEXT,
  date         TEXT,
  payload      TEXT NOT NULL,
  updated_at   TEXT NOT NULL,
  PRIMARY KEY (owner, fingerprint)
);
CREATE INDEX IF NOT EXISTS ix_realized_code ON realized(owner, code);

-- 每日盈亏汇总：依赖当日快照，事后无法从行情重建，故入库
CREATE TABLE IF NOT EXISTS pnl_daily (
  owner       TEXT NOT NULL DEFAULT 'default',
  date        TEXT NOT NULL,
  payload     TEXT NOT NULL,
  updated_at  TEXT NOT NULL,
  PRIMARY KEY (owner, date)
);

CREATE TABLE IF NOT EXISTS tracking_plans (
  owner       TEXT NOT NULL DEFAULT 'default',
  code        TEXT NOT NULL,
  name        TEXT,
  status      TEXT,
  cad         TEXT,
  payload     TEXT NOT NULL,
  updated_at  TEXT NOT NULL,
  PRIMARY KEY (owner, code)
);
CREATE INDEX IF NOT EXISTS ix_plans_cad ON tracking_plans(owner, cad, status);

CREATE TABLE IF NOT EXISTS tracking_periods (
  owner       TEXT NOT NULL DEFAULT 'default',
  code        TEXT NOT NULL,
  date        TEXT NOT NULL,
  payload     TEXT NOT NULL,
  updated_at  TEXT NOT NULL,
  PRIMARY KEY (owner, code, date)
);
CREATE INDEX IF NOT EXISTS ix_periods_code_date ON tracking_periods(owner, code, date DESC);

CREATE TABLE IF NOT EXISTS news_daily (
  owner       TEXT NOT NULL DEFAULT 'default',
  date        TEXT NOT NULL,
  item_count  INTEGER,
  payload     TEXT NOT NULL,
  updated_at  TEXT NOT NULL,
  PRIMARY KEY (owner, date)
);

-- 阶段 4：同一交易日同一任务只跑一次，靠主键去重
--   pid：占位进程号。status='running' 且 pid 不是当前进程的，说明上个进程
--   还没来得及收尾就退出了（重启 / 被杀），属于孤儿占位，启动时必须回收，
--   否则这条行会让当天该任务被当成 duplicate 永久跳过。
CREATE TABLE IF NOT EXISTS job_runs (
  owner       TEXT NOT NULL DEFAULT 'default',
  job_type    TEXT NOT NULL,
  trade_date  TEXT NOT NULL,
  status      TEXT NOT NULL,
  started_at  TEXT,
  finished_at TEXT,
  detail      TEXT,
  pid         INTEGER,
  PRIMARY KEY (owner, job_type, trade_date)
);
CREATE INDEX IF NOT EXISTS ix_job_runs_type ON job_runs(owner, job_type, trade_date DESC);

-- 自定义调度定义：存可读 cron 与参数，不存 APScheduler 的 pickle job 对象。
-- 重启后由 scheduler.core 读表重建；改 handler 实现不会导致反序列化失败。
CREATE TABLE IF NOT EXISTS job_defs (
  owner       TEXT NOT NULL DEFAULT 'default',
  id          TEXT NOT NULL,
  job_type    TEXT NOT NULL,
  cron        TEXT NOT NULL,
  params      TEXT NOT NULL DEFAULT '{}',
  enabled     INTEGER NOT NULL DEFAULT 1,
  note        TEXT,
  updated_at  TEXT NOT NULL,
  PRIMARY KEY (owner, id)
);

-- 阶段2：用户私有小台账（自动交易配置 / 峰值 / 换仓提案 / 持仓备注）。
-- 这些原本是 portfolio/ 下的独立 JSON，多用户会互相覆盖；统一进这张 KV 表，
-- 由 repository 的请求级 owner 注入天然隔离。namespace 区分台账，payload 存整份对象。
CREATE TABLE IF NOT EXISTS owner_kv (
  owner       TEXT NOT NULL DEFAULT 'default',
  namespace   TEXT NOT NULL,
  payload     TEXT NOT NULL,
  updated_at  TEXT NOT NULL,
  PRIMARY KEY (owner, namespace)
);

-- 阶段 1：用户与认证。users 是**系统表**，全局唯一，不带 owner 列 —— 它本身就是
-- 判定「你是谁、你能看哪个 owner 的数据」的凭据来源，不能被数据 owner 隔离。
-- 每个用户通过 owner 列绑定到数据 owner：超管 admin 的 owner='default'（继承历史数据），
-- 普通用户默认 owner=username。token_ver 是吊销开关：改密/禁用/改角色时 +1，
-- 所有已签发的 token 因 ver 不匹配立即失效，无需维护 token 黑名单。
CREATE TABLE IF NOT EXISTS users (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  username        TEXT NOT NULL UNIQUE,
  display_name    TEXT,
  password_hash   TEXT NOT NULL,
  role            TEXT NOT NULL DEFAULT 'user',   -- admin | user
  owner           TEXT NOT NULL DEFAULT 'default', -- 该用户的数据归属
  token_ver       INTEGER NOT NULL DEFAULT 0,      -- 吊销版本号
  disabled        INTEGER NOT NULL DEFAULT 0,
  must_change_pw  INTEGER NOT NULL DEFAULT 0,      -- 首登强制改密
  created_at      TEXT NOT NULL,
  last_login_at   TEXT
);

-- 消息推送订阅：按 owner 隔离，单机模式落 owner='default'。
-- email_on / webhook_on 只有在用户点「发送测试」成功后才由服务端置 1，可随时手动关闭。
CREATE TABLE IF NOT EXISTS notify_subscriptions (
  owner        TEXT NOT NULL DEFAULT 'default',
  email        TEXT NOT NULL DEFAULT '',
  email_on     INTEGER NOT NULL DEFAULT 0,
  email_verified   INTEGER NOT NULL DEFAULT 0,
  webhook      TEXT NOT NULL DEFAULT '',
  webhook_type TEXT NOT NULL DEFAULT 'feishu',
  webhook_secret TEXT NOT NULL DEFAULT '',  -- 飞书「签名校验」秘钥，按 owner 隔离、只回显掩码
  webhook_on   INTEGER NOT NULL DEFAULT 0,
  webhook_verified INTEGER NOT NULL DEFAULT 0,
  mail_style   TEXT NOT NULL DEFAULT 'standard',  -- standard=今日买点速览 | privacy=今日理由速览（全 * 遮蔽）
  verified_at  TEXT,
  updated_at   TEXT NOT NULL,
  PRIMARY KEY (owner)
);

-- 推送去重日志：同一天同一 owner 同一通道最多发一次成功推送。
CREATE TABLE IF NOT EXISTS notify_log (
  day        TEXT NOT NULL,
  owner      TEXT NOT NULL DEFAULT 'default',
  channel    TEXT NOT NULL,
  status     TEXT NOT NULL,
  detail     TEXT,
  created_at TEXT NOT NULL,
  PRIMARY KEY (day, owner, channel)
);
