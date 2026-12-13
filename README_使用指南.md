# 足球量化研究全自动系统 V2.0 Auto（API-Football v3 专用版）

本程序将已审计冻结的 **V1.1 36位 Decimal 概率内核（方案A）**、**冻结四规则（T1 / M1严 / G1 / G2新）**、**五态90分钟结算引擎** 与 **API-Football v3 官方接口** 打通，实现 **零手动输入、零第三方依赖（无需 `pip install`）** 的全自动运行。

## 一、推荐部署方式：GitHub 云端全自动（电脑关机也自动跑）

只要 3 步，完全免费，每 3 小时自动抓取、赛前锁单、赛后90分钟结算并生成网页看板：

1. 在 GitHub 新建一个 **Private（私有）** 仓库，将本压缩包解压后的全部文件（含隐藏文件夹 `.github/workflows/auto_football.yml`）上传进去。
2. 进入仓库页面：`Settings` -> `Secrets and variables` -> `Actions` -> 点击 `New repository secret`。
   - Name 填写：`API_FOOTBALL_KEY`
   - Secret 粘贴你在 `dashboard.api-football.com`（`Account -> My Access`）里的 API Key。
3. 进入仓库的 `Actions` 标签页，启用工作流即可。此后系统每 3 小时自动运行一次，结果自动保存在 `reports/dashboard_report.html`、`reports/locked_signals.csv` 和 `vault/` 防篡改存证目录中。

## 二、本机双击运行（无需敲命令行）

1. 用记事本打开 `config.json`，把你的 API Key 填入 `"api_key"` 字段并保存。
2. Windows 用户直接双击 `start_windows.bat`；macOS 用户直接双击 `start_mac.command`。
3. 选 `3` 可先检测 API 密钥、剩余配额和赔率公司覆盖；选 `2` 进入后台全自动循环模式；选 `4` 无需密钥即可先跑一遍离线演示并自动弹出网页看板。

## 三、API-Football 数据边界说明（严格实证原则）

1. **M0 六家固定欧赔与方案 A**：内核严格只采用 `Bet365 / BetVictor / Interwetten / Ladbrokes / Pinnacle / William Hill` 的 1X2 与**直接 2.5 大小球盘口**（至少 2 家有效），非 2.5 线仅进入隔离的 `M1_Poisson` 列，绝不混入 M0 或四规则触发。
2. **平博初盘与 M1严**：API-Football 仅保留最近 7 天赔率且每 3 小时更新，系统会自动把每场比赛**首次捕获到的平博大小球主盘**记录为初盘快照，因此 `M1严` 可 100% 自动原生运行。
3. **皇冠（Crown）初盘边界**：API-Football 的常规赔率列表通常不包含皇冠（Crown/Singbet）。本程序默认开启 `"strict_crown_required": true`，**绝不会偷偷用其他公司冒充皇冠**——若接口无皇冠报价，需皇冠初盘的 `T1 / G1 / G2新` 会诚实标记为 `待核`（可通过 `manual_crown_overrides.csv` 补充，或在 `config.json` 中显式关闭 `strict_crown_required` 并指定 `"asian_proxy_bookmaker": "Pinnacle"` 开展带 `PROXY:Pinnacle` 标签的隔离对照实验，该实验样本不会混入严格 300 场里程碑）。
4. **90 分钟常规时间结算**：严格提取 API-Football `score.fulltime` 字段（仅在状态为 `FT / AET / PEN` 时结算），绝不把加时赛或点球大战进球混入结算。
5. **配额保护**：默认仅监控五大联赛 + 欧冠/欧联（`league_ids: [39, 140, 135, 78, 61, 2, 3]`），单日请求安全上限默认 `85` 次（适配 100 次/天免费档）；若你订阅了 Pro（7,500次/天）或更高套餐，可将 `league_ids` 改为 `[]`（监控全网赛事）并调高 `max_daily_requests`。
