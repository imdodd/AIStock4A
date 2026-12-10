# 更新日志（Changelog）

记录本项目的重要变更。按日期倒序、按主题分节；每节先说明改动动机与实现原理，再给出落地的关键文件，便于回溯「为什么这么改」而不只是「改了什么」。

## 2026-12-10

### 修复「立即执行」误报建仓 0 只：run 接口返回结构与预览对齐

生产反馈：试算（preview）能列出 8 只 A 档买点，但点「立即执行（真实写入）」后页面提示「建仓 0 只」，看着像没写进去。根因是两条路径的返回结构不一致——试算走服务进程内直接调用 `autotrade.buy_a_grade/check_and_sell(dry_run=True)`，返回 `{buy:{made,skipped}, sell:{sold,...}}`；而真实写入的 `POST /api/autotrade/run` 走 `h_autotrade` → 子进程 `jobs.autotrade_daily`，返回的是 `_subprocess` 的诊断字典 `{command, returncode, stdout_tail...}`，前端照 `d.buy.made` 读必然为空。子进程 stdout 的完整结果超 800 字符又会被 `stdout_tail` 截断，无法靠解析还原。

修法：`main.autotrade_run` 改为**同进程直接调用** `buy_a_grade/check_and_sell(dry_run=False)`，返回与 preview 一致的 `{buy, sell}` 结构并带 `ok/error`；主服务启动时已 `install_from_env()` 装好 db 钩子，写入同样落 SQLite，与子进程路径等价（受控实验已验证子进程真实建仓 8 只进「12-10买点」组）。前端 `runAutotrade` 按 `made/sold/skipped` 真实数量提示，区分「无交易/全部跳过/成功」三种情况，去掉原来无条件弹「已更新」的误报；手动执行为强制语义（总开关关时也执行），并在提示里注明。

验证：py_compile + 前端脚本语法通过；隔离目录受控实验确认写入真实落盘（持仓 11→19、8 只进组）；run 返回 `has_buy/has_sell=True` 字段链路打通。真实持仓/配置未被实验污染（仍关闭、11 只、12-10 组 0）。

### 自动交易（模拟记账）：A 档买点建仓 + 双条件止损

新增一个完整的「信号 → 建仓 → 每日止损」记账闭环，**只操作本地持仓账本、不接券商下单**。配置落在 `data/portfolio/autotrade.json`（总开关 `enabled` 默认关、每只金额 `amount_per_stock` 默认 50000、止损阈值 `stop_loss_pct` 默认 8 个百分点），独立于密钥白名单体系；配置界面最初挂在 `config.html`，随后按使用反馈拆为独立页面 `frontend/autotrade.html`（见下方「自动交易配置页独立」）。

公共逻辑 `backend/autotrade.py` 抽出三处复用点：关注池 `close`/`price` 双字段收盘价解析、清仓结转（`pnl.record_realized` + `store.remove`，db 档自动同步 SQLite）、峰值收益率持久化（独立 `autotrade_peaks.json`，不动 holdings 表结构）。`jobs/autotrade_daily.py` 编排两步：① 读当天 `focus_pool.json` 里 `date=今天 / type=buy / grade=A` 的买点，按收盘价整手买入（`floor(金额/股价/100)×100`，不足一手跳过），**已持有跳过**，分组 `MM-DD买点`（跨月不重名）；② 对**全部持仓**检查两个触发条件——现价 ≤ 成本×(1−阈值%)，或当前收益率 ≤ 持仓历史峰值收益率 − 阈值**个百分点**（如峰值 +20% 回撤到 +12% 即卖，首次建峰当天不触发），按收盘价清仓结转已实现。当天新建仓不在 ② 的 holdings.json 里、无当日价，止损自动跳过，符合「次日起盯止损」。

接入 `jobs/eod.py` ⑧ 盈亏快照之后为 ⑧b（`--skip-fetch` 离线重建时跳过，避免用旧关注池误建仓），调度器注册 `autotrade` handler，`main.py` 新增 `/api/autotrade/config|preview|run`（白名单参数范围校验）。验证：8 只 A 档买点识别与整手金额正确、两条止损判据边界（20%→12% 触发 / 12.1% 不触发）、非法参数 400、页面渲染与默认值回填全部通过；配置仍为默认关闭，未对真实持仓做任何写入。

### 自动交易保存接口修复：去掉误套的密钥本机硬校验

生产环境通过域名 + 反向代理访问时，保存自动交易配置报 403「配置接口只允许本机访问」。根因是 `autotrade_set_config` 误用了给写密钥接口设计的 `config_api._check_local(request)`——它只比对 `request.client.host`，经代理后是网关 IP 而非 127.0.0.1 就被拒；而 GET 接口无此校验，所以页面能加载、状态显示正常，唯独保存失败。该校验在 `main.py` 里仅此一处，其它写接口（持仓/分组/watchlist）都没有。自动交易参数只是开关/金额/阈值三个非密钥数值，访问边界应交由外层网关控制，故移除该校验（签名同步去掉 `request` 参数）。验证：带 `X-Forwarded-For` + 跨域 `Host` 头的保存请求返回 200，非法参数/未知字段仍 400，参数白名单未被削弱。

### 自动交易配置页独立：从密钥页拆出，主界面菜单直达

自动交易参数原先挤在 `config.html` 密钥页里，和 API Key 混在一起不好找。按反馈拆成独立页面 `frontend/autotrade.html`，走已有 `/static` 挂载，`/static/autotrade.html` 直达；`config.html` 移除对应卡片、脚本与初始化调用，仅保留页脚说明。主界面右上角「配置与运维」齿轮菜单新增「自动交易设置」入口（`data-page=autotrade.html`，沿用既有 suffix 透传逻辑），并补上第四个图标配色。

新页面沿用配置页同一套主题变量与明暗规则（首屏 localStorage、随后 `GET /api/ui/theme` 校准）。除原有保存/试算外，利用已有 `POST /api/autotrade/run` 增加「立即执行（真实写入）」按钮，执行前 confirm 提醒不可撤销。验证：两页脚本语法检查通过；临时服务实测两页与三个自动交易接口均 HTTP 200；真实浏览器截图确认新页面运行状态、参数、试算、风险提示完整显示，密钥页无自动交易残留。

### 小作文早报前端页签：早报可读、可复制、可直达分享

此前早报只落 md/json 文件，查看与转发都不方便。新增「小作文」页签把结构化早报与原文直接渲染到前端：后端 `backend/main.py` 新增 `/api/rumors/index|digest|raw` 三个只读接口（复用 `safe_slug` 校验日期、不传 date 读最新一期，raw 以 text/markdown 返回供浏览器直接打开复制，接口只读 rumor_digest 产物、不碰 news 事实层）；前端 `frontend/index.html` 新增统计卡、热度 Top3、按类别分区的未证实传闻、已辟谣/澄清与消息面事实分区、markdown 原文预览与一键复制全文，沿用现有主题变量与 mini-btn 样式。另支持 `#rumors` 形式的页签直达链接（如 `http://127.0.0.1:8000/#rumors`），方便把某个页签链接直接转发。接口与前端均已实测：index/digest/raw 三个 HTTP 200，非法日期按 400 拦截、缺失日期按 404 处理，页面渲染无溢出。

### 市场小作文采集 + 每日早报：传闻面独立通道（与事实层隔离）

新增「市场小作文」独立数据通道，与客观资讯（news_websearch）并列：每半小时多渠道搜传闻/段子/未证实消息，落 `inbox/rumors/` 审计副本；每天早上 8:30 汇总成去重、分真伪、按热度排序的早报（md + json），供观察市场情绪与发酵方向。传闻与事实严格隔离，绝不混进 news 事实层。

提取公共联网搜索调用层 `websearch_client.py`（DeepSeek `deepseek_web_search` 工具 → 合法 JSON → queries/sources/usage 审计），`news_websearch` 与 `rumor_collect` 共用一套，消除两处重复的 urllib/tool_calls 解析。`rumor_collect` 强约束：每条 `unverified=True`、必须有 url/source/time、数字逐字来自 sources、五类归档（宏观政策/行业板块/个股/资金情绪/监管）；`rumor_digest` 三档分流（未证实传闻 / 已辟谣回应 / 已证实事实降为消息面），标题相似+URL 归一去重，热度 Top3 单列，md 早报正文可直接转发。

调度：`scheduler/handlers.py` 新增 `rumor_collect`/`rumor_digest` 两个 handler 与固定 job（采集 9:02-23:32 每半小时、含周末、错峰 2 分钟避开资讯检索；早报 8:30 整理前一日）。`scheduler/core.py` 修去重口径——半小时任务必须按 slot 去重（否则一天只跑一次），早报按 natural_day 去重（周末各自出一份，不用交易 key 互相判重）。实测：12-10 采集 8 条 → 去重 7 条（4 未证实 / 2 已辟谣 / 1 事实），早报产出正常。

## 2026-12-10

### 个股 K 线「断崖式割裂」：复权基准切换日的数据拼接 + 公共守门

仲景食品 09-11 收 24.81 → 09-14 开 17.00，一夜 -31.5%，而真实走势是 17.11 → 17.00（连续）。根因有两层：① 腾讯 qfq 在除权切换日自身口径不一致——除权前的历史已按新因子缩小，除权当日及之后却没缩；② 本地图表缓存判活只看日期，缓存只在尾部追加、老段仍是旧口径，于是把两段拼在一起。全量扫描 1274 只个股缓存，19 只在除权日有超涨跌停的等比跳空。

修复：`engines/chart.py` 新增公共 `fq_break_date()` / `price_limit()`，用「开盘与收盘同步等比跳空 + 超涨跌停上限 + 前后中枢永久位移 + 不回归」四条判据识别断层（区分涨停与除权，零联网）。`datasource/base.py` 新增公共 `clean_qfq_bars()`：主源抓回后自检，检出断层自动切 Tushare `daily × adj_factor` 自算 qfq（整段同源归一），正常股零额外开销。`main._build_chart` 与 `jobs/rebuild_chart_fq` 共用这套守门；`build_focus_pool` 写缓存前也自检，避免用脏数据覆盖修好的缓存。

新增 `jobs/rebuild_chart_fq.py`（--dry-run / --only / --precise），已自动备份后重建 19 只中招个股（均切 Tushare 源）。复核：仲景食品 09-11 收 17.11 → 09-14 收 16.90，全量缓存残留断层 0，接口 `/api/chart/sz300908` 返回正常。

## 2026-12-08

### 持仓分组：单分组归属 + 分组收益统计（当前 / 已清仓 / 历史 / 筛选）

持仓清单新增 `group` 字段，一只持仓归一组、留空归「未分组」。db 档无需改表结构（holdings 表 payload 透传）。后端 store 增加 clean_group/groups()，`add`/`update` 支持分组且 None 不误清、空串主动清空；删除持仓时把分组定格进已实现台账（`record_realized(group=...)`），老记录无 group 归未分组。pnl 新增 group_of/group_summary/group_history：`summarize()` 直接带各组盈亏，`stats()` 带按组逐日/逐月矩阵，每日 items 落盘时带 group。main 新增 `/api/holdings/groups`（当前持仓 + 已清仓 + 历史，按组拆解），HoldingIn/Patch 收 group。

前端：持仓表格加「分组」列（标签点一下就改组）、加入持仓弹窗可选分组、分组筛选 chips（点卡片/chip 只看该组）、分组收益卡（今日 / 持仓 / 已清仓 / 累计，红涨绿跌条）、可展开的分组历史盈亏按月表。隐私遮罩把自定义分组名一并改成「分组A/B…」代号，筛选前后同一只票代号不漂移。

口径：分组金额只统计填了数量的持仓，百分比按组内成本 / 昨市值；各组盈亏加总 = 整体盈亏（已验证）。

### 盈亏日历整月空白：CLI 写库接线补齐 + 历史回填

`STORAGE_READ=db` 下服务从 SQLite 读 `pnl_daily`，但 EOD 步骤 ⑧ `jobs/snapshot_pnl.py` 没装存储运行时，只写文件不回库；库里停在 11-20，页面 12 月日历 6 个交易日全空、统计行只有「已实现」金额。现在该 CLI 先 `env_loader.load_env()` 再 `storage_runtime.install_from_env()`（与 news_update / tracking_review 对齐）：手工补录也锁定 data-live 目录，`pnl.record` 写文件后整表同步回库。已按文件回填 pnl_daily 20 条、realized 17 条（顺带清掉测试标的残留），8 张资产表文件/库行数核对一致。日历接口复核：12 月 6 个交易日、每日合计 +¥214,481.57、上涨 5 天、明细齐全。

## 2026-12-07

### 板块变更「今天没有」的假象：补数后必须重建下游快照

`h_sector_kline_retry` 18:30（或 watchdog 补跑）把板块 K 线补到当日后，`sectors.json` / `transitions.json` 仍停在 15:30 的快照，页面显示「今天没有板块变更」，而按新 K 线重算却有 6 条阶段转折——这是数据层更新、快照层未跟进造成的口径撕裂。现在补数成功且确实写入 `klines.json` 时，handler 会接着跑一次 `jobs.build_snapshot`（零增量时跳过，避免无谓重建）。同时在 `build_snapshot` 尾部回写 `sectors_meta.json` 的 stage/sub/rs60/dev30/dev250/slope/dist52：此前该静态元数据是页面在板块无 K 线时的兜底来源，一旦过期就会出现「页面 S4 / 重算 S2」。回写只针对本次算出阶段的板块，原子替换。

## 2026-12-03

### 板块 K 线量纲断层：从「事后告警」改为「单一权威源 + 入库拦截」

申万二级板块的静态种子与申万官方指数、东财 BK 不是同一套量纲（乘用车种子 3100、官方 12613；工程机械种子 1970、官方 19191）。`fetch_sector_klines` 按日期把增量合并进种子历史，序列在 11-17 / 11-18 出现量纲断层，124 个板块中 106 个中招，阶段判定被整体带偏（真值 S4 被算成 S2）。旧修复逻辑「剔除少数派段后不足 60 根就保留原样」只告警不修，断层永久留库；18:30 补数后又不重建快照，页面与重算永远对不上。

本次新增 `jobs/rebuild_sector_klines_tushare.py`，用 Tushare `sw_daily` 按 pt 代码后六位直接映射申万指数，整段重建 124 个板块的 900 根日 K，写盘前校验无跳空并自动备份；`fetch_sector_klines` 全量模式改为优先 Tushare 申万指数、不再拿脏种子拼历史，并在 merge 前增加同日值偏离 25% 的拒写闸门（实测注入 10 倍错口径数据被整批拦截）。重建后立即重跑 `build_snapshot`，并同步 `sectors_meta.json` 的过期阶段。注意：修正口径后阶段分布变为 S4=102 / S2=11 / S1=11，此前大量 S2 是脏数据压低 MA250 造成的假象，不是新回归。

### 板块成分股：东财熔断时切 Tushare

`/api/market/flow/sector` 原先只走东财 clist，熔断且无缓存时直接 502。新增 `datasource/tushare.py::sector_members()`：`dc_member` 必须同时传 `ts_code` 与 `trade_date`（只传 ts_code 会返回 8000 行全量），配合按交易日一次拉全市场的 `daily` / `moneyflow` 补齐价格、涨跌幅与主力净额，单位换算为东财口径。接口失败后先切 Tushare 再降级缓存，前端标注「Tushare 盘后口径」。

## 2026-12-02

### 资金雷达：把「板块资金净流入」变成可解释的选股线索

过去每天只能看到零散的板块涨幅，无法回答三个问题：钱流向了哪个板块、这个板块里谁最强、为什么涨。本次新增一条完整的归因链路：

`engines/flow_radar.py` 汇总板块资金流、强势股名单、当日资讯与个股阶段，对每只强势股做理由分级——`hard`（有明确公告/产业事件催化）、`soft`（行业层面的间接催化）、`flow`（纯资金驱动）、`headwind`（资金流入但存在反向因素）。找不到消息时不编造理由，明确写「资金驱动·无明确催化」，避免把猜测当成事实。理由里保留完整信息字段（`source`、`summary`、`impact_note`、`sources`、`keywords`、`stocks`、`codes`），前端点击即可查看来源与原文。

`jobs/flow_radar.py` 负责落盘 `radar/flow-radar-{date}.json`，支持 `--date` 指定日期与 `--offline` 离线补跑；调度器在每交易日 15:55 自动执行。前端新增「资金雷达」标签页，展示板块净流入排行、板块内强势股及其 5min 承接图，强势股下钻严格按快照日期取数，解决「雷达涨幅与 5min 图对不上」的问题。

### 数据源治理：腾讯优先 + 东财熔断按接口族分桶

东财对无 cookie 的高频抓取会在 TLS 层直接掐连接，一旦触发旧版的「整域名熔断」，同域名的 5min K 线会一起停摆，导致「明日关注」全池 pending。本次做两件事：

一是把 5min K 线（`engine_m5.py`）、evidence 分时（`datasource/evidence.py`）、ETF 日 K（`datasource/etfwatch.py`）统一改为腾讯优先、东财兜底；腾讯 mock 数据不编造换手率，缺失时留空而不是填假值。二是把熔断粒度从「域名」细化到「域名|接口族」（kline / fflow / clist / trends / snapshot），某个冷门接口抖动不再连坐主力接口；限速仍按域名族合并计数，避免多个子域名各自 2/s 叠加成 16/s 反而招来封禁。`/api/upstream/status` 同步暴露 `buckets`，一眼定位是哪个接口的哪条链路被封。

### 调度稳定性：EOD 超时不再留僵尸进程

此前 EOD 任务超时后，`subprocess.run(timeout=)` 只杀直接子进程，真正的 Python 进程及其 LLM 请求继续在后台跑；watchdog 又重复补跑同一任务，多个进程叠加把上游越撞越死。本次 `_subprocess()` 改为独立进程组，超时用 Windows `taskkill /T /F /PID`（POSIX 用 `killpg`）连进程树一起清理，并给返回结构加上 `timeout` / `tree_killed` 标记。同时在 `scheduler/state.py` 与 `core.py` 增加 `failed_recently()`，对刚失败的任务在冷静期内跳过 catchup/watchdog 自动补跑；人工 `reset_run` 不受限制，保留手动干预能力。

### 成本控制：研报巡检改增量，常驻池三天一次

此前 DeepSeek 一天消耗约 10 元，主要来自研报巡检每天对全池重复生成。本次把巡检改为本地 TTL + 公告指纹粗筛/精查：只有公告指纹发生变化才重建档案，无变化的直接复用；常驻池从「每天全量」改为「3 天一次 + 当日异动触发」（异动口径 `MOVE_PCT_TRIGGER=8`、`TURNOVER_TRIGGER=20`，常量口径 `RESIDENT_TTL_DAYS=3`），并加快照新鲜度保护与 402 余额不足的连续 3 次快速熔断。按 dry-run 测算，常驻池由 26 只降到 8 只，巡检 TTL 到期数为 0，研报调用预计从约 94 次降到 8~13 次。

### 前端体验

资金雷达右栏增加滚动，强势股点击后在 5min 图上高亮当前个股并显示名称、代码、日期与收盘涨幅对照；「相关资讯」支持点击查看来源与正文；「明日关注」「异动」页面补齐个股基础信息并修复左右栏高度不一致、无滚动条的问题。滚动条改用 9px 常显样式，表头 sticky。

## 2026-11-30

### 擒龙与明日关注：首板低吸关注池 + 5min 承接判定

从当日涨停池派生首板低吸池（`engine_watchlist.py`），剔除一字板、秒板、连板、ST 与北交所标的；支持手动剔除与恢复，删除名单用 sidecar 落盘，重建池不会让已删股票「复活」。新增温斯坦阶段列与 T+1 10:00 批量判定、盘中自动轮询（`live_scan`），不再需要人工逐个点击。

新增 `engine_m5.py` 做 5min 承接判定，口径改为「相对昨收」，早盘杀跌后走高开回补的走豁免逻辑。明日关注表格增加阶段徽标、行内删除、标签筛选与左右等高内部滚动。同期还补充了 ETF 资金流/份额回补、换手率回补、美联储日历注册与持仓笔记，`news_websearch.py` 的抓取与证据校验也做了增强。

> 本条为开源版本次同步时一并补齐的内容；V2 仓库此前已包含该提交。
