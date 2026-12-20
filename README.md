# GPT Team Manager

> **全员 Owner 工作空间池 · 5 阶段席位最大化收敛 · Codex OAuth 凭证矩阵 · 5h/7d 实时额度监控 · Sub2API 自动入库**

[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-22C55E.svg)](LICENSE)
[![Tests](https://img.shields.io/badge/Tests-38%20passed-06B6D4.svg)](#运行测试)

**GPT Team Manager** 是一套面向 ChatGPT Team 多工作空间场景的**纯协议自动化号池管理与 Codex OAuth 凭证最大化工作台**。  
无需浏览器自动化，基于纯 HTTP/TLS 协议 + 智能代理健康路由，将多个 Team 工作空间按 `Workspace ID` 统一编排：全员自动升为 `account-owner`，跨空间贪心填满每一个付费席位，自动接码提取每个 `(账号 × 付费空间)` 的独立 Codex OAuth 凭证，并实时监控 `5h / 7d` 额度、一键同步至 [Sub2API](https://github.com/maile456/sub2api-pool-healer)。

---

## 核心特性

### 1. 按 Workspace ID 统一调度 · 全员 Owner · 仅保留防踢锁
- 摒弃传统“母号/子号”强耦合模型：同一工作空间下支持多个登录入口热备（`入口 2/2 在线`），任一入口过期自动切换/续期。
- 新成员自动接受邀请并立刻升为 **`account-owner`**，同时提供 **防踢保护锁** 与 **最后一个可用 Owner 入口强保护（`last_owner_protected`）**，避免工作空间失联。
- 支持工作空间成员实时查看、号池归属标注、手动踢拉成员以及 **`🧹 清理待接邀请`**，且子号接受邀请失败（如 `workspace_paid_seat_capacity_exhausted`）时自动撤回刚发出的邀请，绝不留僵尸待接占坑。

### 2. 四角色状态机与 5 阶段席位最大化收敛引擎 (`SeatReconciler`)
每个导入账号按统一领域模型（`src/domain.py`）确定性划分为 4 类角色：

| 角色 | 含义 | 自动收敛策略 |
|---|---|---|
| 🟢 **产能号 (`worker`)** | Web 登录正常 + 已过 Codex OAuth / 接码 | 核心高价值账号，跨空间优先拉满全部付费空位，产出 `账号 × 空间` 凭证矩阵 |
| 🟠 **空间中转号 (`donor`)** | Web 正常、自带付费空间，但 OAuth 触发 `email_otp_required` | **自动换血交接**：拉入产能号升 Owner 接管空间后自行退出腾位（满员死锁时先踢非受保护废号破局） |
| 🟡 **待探测 (`pending`)** | 新导入或遇到 429/代理瞬时波动 | 默认不换 2FA 先 Web 探活查自带空间，自动过滤 Free 个人空间 |
| 🔴 **废号 (`dead`)** | 密码错误、账号封禁或无法登录 | 自动隔离，支持一键「🧹 清理废号」安全踢出并删除（保底空间最后入口） |

**5 阶段全自动收敛闭环（`🚀 一键最大化`）**：
```text
① 探活查席位（默认不换 2FA，过滤 Free）
   ↓
② 中转号换血交接 → 拉产能号升 Owner 接管 → 中转号退位腾坑
   ↓
②.5 自动清理在线空间僵尸待接邀请，释放真实空余席位
   ↓
③ 全局贪心拉满空余席位（产能号优先 + 负载均衡 + 实时同步防超发）
   ↓
④ 按 (账号 × 付费空间) 收割全空间 Codex OAuth（遇手机验证自动推接码机）
   ↓
⑤ 检测全空间 5h / 7d 实时 Codex 额度（可选自动推 Sub2API）
```

### 3. 灵活拆分与勾选精准执行
- **一键最大化** 与 **分步工具** 并存：支持单步执行 `仅探活查席位` / `换血退位` / `拉满空位` / `取全空间凭证` / `测全额度` / `仅换 2FA` / `清理废号`。
- **勾选专属操作条**：勾选任意账号即弹出专属操作条，支持对已选账号精准执行 `▶ 全流程`、`🔍 探活查席位`、`🧩 拉入空位升Owner`、`📱 仅接码拿凭证`、`🔑 取全空间凭证`、`📊 测额度`、`🔒 仅换 2FA`、`🚀 推 Sub2`、`🚫 踢席位`。
- **单空间单测额度**：每个空间的 `5h / 7d` 额度卡片内置 `测` 按钮，一键单测指定空间额度。

### 4. Sub2API 多分组无缝对接与 409 自动关联
- 1 份付费空间 Codex OAuth 凭证 = 1 条独立入库记录（按 `邮箱 (workspace前8位)` 命名），自动排除 `Free`、`废号` 与 `中转号`。
- 支持 `SUB2_GROUP_IDS` 逗号分隔同时推送多个分组（如 `2,10`），工具栏提供 **`自动推 Sub2API`** 可选开关。
- 遇到 `HTTP 409`（Sub2API 同账号已存在）时自动反查已有账号 ID，无缝刷新 OAuth Token 并同步最新分组。

### 5. 智能代理健康路由与工程加固
- 内置 `ProxyHealthRouter`（LRU 轮转 + 失败自动冷却 + 429/网络波动自动换线重试）与链式代理管理。
- 进程内线程锁 + 原子替换写入 `config.json`，调度器与收敛引擎互斥防并发踩踏，内嵌 WebView 友好异步弹窗（零原生 `confirm/prompt`），安全响应头与可选 `WEBUI_PASSWORD` / `API_TOKEN` 双认证。

### 6. Sub2API 账号自愈

管理界面的「Sub2 自愈」支持同步远端诊断结果、勾选修复、停止任务及定时巡检。复用已有 Sub2API 地址、管理密钥、代理和本地账号材料，无需启动第二个服务。

- **同邮箱多空间整组跳过**：检查远端凭证与本地有效席位；单空间账号也必须匹配远端 ID、邮箱与 Workspace ID。未明确绑定的重复记录不自动处理。
- 普通认证失效先刷新现有凭证，确认刷新凭证失效后才使用账密及 2FA 定向登录原空间。限流、额度不足、封禁、普通网络错误不触发重新登录，不修改 2FA。
- **Team 凭证明确撤销**：仅当诊断、刷新、推送前测额度或推送后的验活明确返回 `token_revoked` 时，重新登录；登录要求手机验证且接码模式允许时才调用现有接码服务。随后只读查询付费空间、席位和实时成员，确认邮箱及目标空间身份后重新获取该空间 OAuth，更新原 Sub2 账号并验活。同邮箱多付费空间跳过；不邀请、不补席位、不升 Owner。每次撤销事件最多执行两轮完整修复，后续轮次间隔至少 15 分钟，达到上限后不再自动重登，保留当前测额度或验活阶段并提示人工检查；次数和恢复阶段在重启后保留。Plus 账号不进入 Team 查询或接码分支；其推送前测额度明确确认撤销时，进入独立的定向登录流程，每次事件最多重登两次。
- 只更新原远端账号的凭证，保留分组和优先级。默认保持远端停用状态；可在「Sub2 自愈」勾选「自愈成功后启用调度」并保存（`SUB2_HEAL_ENABLE_SCHEDULING=0`，默认关闭）。开启后，手动 Team/Plus 自愈及自动巡检仅在凭证更新、验活通过并再次确认身份后启用原账号的调度，回读确认成功后才计为自愈成功。启用失败保留「待验证」，15 分钟后重试验活和启用，不重复已成功的登录或凭证更新。保存开关、同步诊断不会批量启用原本正常的账号。远端删除、本地删除、踢出的账号不会恢复，不进行邀请、升权或删号。
- **推送前测额度**：新凭证先保存，再使用该凭证和精确空间 ID 测额度，将返回的实际 `plan_type` 写入本地及 Sub2 推送内容；不把 `chatgptteamplan` 硬编码为 `business`。手动、自动、补推和自愈均遵循这一顺序。测额度失败保留凭证并暂停推送；成功测得零额度仍可推送，不触发重登或改变远端停用状态。
- 新凭证和重试阶段原子保存。测额度或回写失败等待 15 分钟后复用已保存凭证；验活超时或未返回明确完成结果保留「待验证」，只重试验活，不重复登录或测额度。验活请求明确使用 `gpt-6-sol`，不依赖 Sub2API 的默认测试模型。
- 自愈与业务批处理互斥，避免删除、推送与凭证轮换相互覆盖。停止会阻止后续步骤，正在进行的网络请求需要返回或超时后才完全结束。
- 定时巡检默认关闭；设置持久化至 `.env`：`SUB2_AUTO_PATROL=0`、`SUB2_PATROL_INTERVAL=300`（60–3600 秒）、`SUB2_HEAL_CONCURRENCY=3`（1–8）。手动自愈只处理明确勾选的记录，空选择不会执行全量。
- **筛选后勾选**：可按「登录失效」等状态、邮箱、远端 ID 或工作空间筛选；全选仅包含当前可见且可处理的账号，隐藏项自动取消勾选。
- **手动补推缺失账号**：点击「同步诊断」后切换「本地未推送」，勾选后点「推送已选缺失」。按完整远端列表核对邮箱，已有邮箱不重复新建或覆盖；补推前再次核对。仅推送本地有效且凭证完整的单空间账号，本地已删除、踢出及同邮箱多空间账号跳过。成功后更新本地远端 ID。自动巡检不会补推；远端手动删除的账号只有在此明确勾选时才会重建。
- **校验并修复映射**：同步诊断后，在「映射冲突」中勾选账号。只有旧远端 ID 已明确不存在、远端邮箱与精确 Workspace ID 唯一匹配，且实时成员查询确认该账号仍是对应空间的有效成员时，才更新本地绑定。若全员账号主映射已经等于当前唯一远端记录，只修复对应空间席位的旧绑定并保留主映射；主映射指向其他远端记录仍需人工核对。读取成员使用该空间现有入口，最多尝试三个入口，不刷新凭证或重新登录；无法核验则保留原绑定。远端重复记录保留原绑定，多余记录标记跳过；同邮箱多空间、本地已删除或踢出的账号仍跳过。此操作不创建或更新远端账号，不进行验活推理。
- 映射修复只处理明确勾选的远端 ID，自动巡检不会执行。修复前在 `logs/sub2-mapping-repair/<run_id>/before.json` 保存只含映射字段的备份，结果写入同目录 `results.json`；备份不包含密码、2FA 或 Token。`sub2_mapping_audit` 原子记录旧 ID、新 ID 和主账号字段是否同步更新，不保存 Token。`GET /api/sub2/healer/mapping-audit?run_id=<run_id>` 可读取审计记录。运维需要回滚时，先暂停业务，通过 `AccountDB.rollback_sub2_mapping(audit_id, source)` 逐条条件回滚；身份或绑定已变化、已删除或踢出时返回 `False`，不会覆盖后续改动。不要用整库恢复覆盖上线后业务数据。

更新会自动新增 `sub2_heal_records` 表，并兼容添加 `recovery_code`、`recovery_attempts`、`recovery_credential_hash` 字段，保存诊断、冷却、撤销修复次数、恢复阶段和凭证版本摘要，不在该表保存 Token。重试绑定原席位及凭证版本，期间身份或凭证被替换则停止续推。部署前备份现有数据库与配置；通过 aaPanel 更新并重启本项目即可，不需要改动 Nginx 或增加缓存。上游工作流来源与 MIT 声明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

---

## 快速开始

### 1. 环境准备
需要 **Python 3.10+**。

```bash
git clone https://github.com/maile456/GPT-team-manager.git
cd GPT-team-manager
python -m venv .venv

# Linux / macOS
source .venv/bin/activate
# Windows (PowerShell)
.\.venv\Scripts\Activate.ps1

pip install -r requirements.txt
```

### 2. 配置 `.env`
```bash
cp .env.example .env
```
按需编辑 `.env`（常用项如下）：

| 变量名 | 说明 | 默认值 |
|---|---|---|
| `HOST` / `PORT` | WebUI 监听地址与端口 | `127.0.0.1` / `5040` |
| `WEBUI_PASSWORD` | WebUI 登录密码（公网部署强烈建议设置） | 空（免登录） |
| `API_TOKEN` | API 访问令牌（`Authorization: Bearer ...` 或 `X-API-Key`） | 空 |
| `PROXY_POOL` | 代理池（JSON 数组或逗号分隔） | `[]` |
| `AUTO_REBIND_2FA` | 探活时是否默认换绑 2FA（建议 `0` 降低风控） | `0` |
| `SMS_API_BASE` / `SMS_AUTH_CODE` | 接码机 HTTP 接口地址与鉴权码 | `http://127.0.0.1:5015` |
| `SUB2API_API_BASE` / `SUB2API_API_KEY` | Sub2API 管理后台地址与 Admin API Key | 空 |
| `SUB2_GROUP_IDS` | Sub2API 目标分组 ID（逗号分隔支持多分组，如 `2,10`） | 空 |

### 3. 启动 Web 工作台
```bash
python app.py
# 或使用 Waitress 生产启动：
python web.py
```
启动后访问 `http://127.0.0.1:5040`（健康检查端点：`GET /health`）。

---

## 项目结构

```text
GPT-team-manager/
├── app.py                     # 主入口（CLI & Web 启动）
├── web.py                     # 生产 WSGI 启动脚本
├── src/
│   ├── domain.py              # AccountKind 四角色领域模型与付费空间判定
│   ├── db.py                  # SQLite WAL 持久化（账号池、矩阵凭证、工作空间快照）
│   ├── reconciler.py          # SeatReconciler 5 阶段席位最大化收敛引擎
│   ├── matrix_engine.py       # 跨空间贪心填坑、中转号换血交接、矩阵收割与测额
│   ├── scheduler.py           # 单号/批量流水线调度器
│   ├── auto_manager.py        # 后台定时巡检守护线程
│   ├── team_bridge.py         # Team 成员管理、邀请自动接受与失败撤回、清理待接
│   ├── sub2_bridge.py         # Sub2API 入库、多分组同步与 409 自动关联更新
│   ├── sms_bridge.py          # 接码机 HTTP 桥接
│   ├── rebind_service.py      # Web 登录、自带空间发现与 2FA 换绑
│   ├── webapp.py              # Flask WebUI、SSE 实时推送与 REST API
│   └── services/
│       └── proxy_service.py   # 统一代理换线重试服务
├── teamctl/                   # 纯协议 OpenAI Auth / Team API / Sentinel PoW / ProxyRouter
├── templates/index.html       # 单页控制台模板
├── static/                    # 前端脚本与深色主题样式（api.js / app.js / app.css）
├── tests/                     # 单元测试套件（test_workbench / test_reconciler / test_proxy）
├── PROTOCOL.md                # 协议接口与交互说明
├── TRACE.md                   # Web 登录与会话链路说明
└── USAGE.md                   # teamctl CLI 使用手册
```

---

## 对接接码机（codex-auto-sms-receiver）

本项目原生对接开源接码机 [**codex-auto-sms-receiver**](https://github.com/maile456/codex-auto-sms-receiver)——当账号首次获取 Codex OAuth 触发 OpenAI 手机验证（`add_phone`）时，会自动将账号推送至接码机完成手机接码并取回 `access_token / refresh_token`。

### 1. 部署并启动接码机
按 [codex-auto-sms-receiver](https://github.com/maile456/codex-auto-sms-receiver) 文档完成部署（默认监听 `5015` 端口，推荐与本项目部署在同一台服务器，通过内网 `http://127.0.0.1:5015` 通信）。

### 2. 配置对接参数（任选 `.env` 或 WebUI 配置页）

**方式一：编辑 `.env`**
```env
# 接码机 HTTP 服务地址（同机部署直接填 127.0.0.1:5015；跨机填对应 IP:端口）
SMS_API_BASE=http://127.0.0.1:5015
# 接码机鉴权码（如果接码机开启了认证，填对应的 AUTH_CODE；未开启则留空）
SMS_AUTH_CODE=
# 触发模式：
#   auto_on_phone（推荐）：先走纯协议 OAuth，仅遇手机验证(add_phone)时自动转接码机
#   always：每次拿凭证直接走接码机
#   disabled：关闭接码机，仅走纯协议
SMS_MODE=auto_on_phone
# 单次等待接码完成超时时间（秒）
SMS_TIMEOUT=180
```

**方式二：WebUI 可视化配置**
1. 打开顶部标签 **`自动引擎与配置`** → 找到 **「📱 接码机桥接配置」** 卡片；
2. 填入 **接码机地址（`SMS_API_BASE`）**、**鉴权码（`SMS_AUTH_CODE`）**，触发策略选 **`仅遇手机验证触发 (auto_on_phone)`**；
3. 点击 **`测试接码机连通`**，确认返回在线后点击 **`保存配置`**，顶部状态栏会显示绿灯 **`接码机已配`**。

---

## Plus 账号池

顶部「Plus 账号池」单独管理个人 Plus 账号。导入格式沿用 `邮箱----密码----2FA`；支持搜索、筛选、勾选、编辑材料、获取凭证、测额度、推送 Sub2API 和自愈选中账号。所有批量按钮只处理明确选中的账号，空选择会拒绝执行。

- 独立保存在 SQLite 的 `plus_accounts` 表，不进入 Team 账号、席位或入口表；不查席位、不邀请、不升 Owner、不踢人、不跨空间补位。
- 获取凭证后严格校验邮箱、个人账号 ID 和 `plan_type=plus`。凭证未确认属于 Plus 时不会保存或推送；已绑定的个人账号 ID 不会被其他 ID 覆盖。
- 手动推送先读取完整远端列表：同邮箱唯一且个人账号 ID、Plus 类型一致则更新原账号；确实不存在才创建。重复邮箱和身份冲突会停止，不按邮箱盲目覆盖。
- Plus 自愈复用「Sub2 自愈」的诊断、定时巡检、停止与互斥机制。优先刷新，确定刷新凭证失效才重新登录；回写后验活。不会自动重建远端已删除账号，也不会改变原账号的停用状态、分组或优先级。同邮箱多空间继续跳过自愈。
- 本地删除 Plus 账号后清除敏感材料并保留删除标记，阻止自动恢复；不删除远端 Sub2API 账号。明确重新导入可恢复本地管理，需要重新取得凭证。
- 密码、2FA、Token 不返回列表接口。任务错误会脱敏；需要额外邮箱/手机验证时显示失败原因，由用户补充验证，不绕过验证。

## 运行测试

```bash
python -m pytest -v
```

---

## systemd 后台部署示例（Linux）

```ini
[Unit]
Description=GPT Team Manager
After=network.target

[Service]
Type=simple
WorkingDirectory=/opt/gpt-team-manager
ExecStart=/opt/gpt-team-manager/.venv/bin/python app.py
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
```

---

## 相关项目

- [codex-auto-sms-receiver](https://github.com/maile456/codex-auto-sms-receiver) — OpenAI Codex 自动手机接码与 OAuth 取证服务（本项目原生对接）
- [gpt-2fa-porter](https://github.com/maile456/gpt-2fa-porter) — OpenAI 账号 2FA 批量换绑工具
- [sub2api-pool-healer](https://github.com/maile456/sub2api-pool-healer) — Sub2API 号池自动巡检、多空间建池与 401 重登自愈工具

---

## 免责声明

本项目仅供技术研究与自有合法工作空间的自动化运维管理使用。请遵守相关服务条款与当地法律法规，妥善保管您的账号凭证与 API Key，切勿将 `.env`、`config/`、`data/` 等敏感文件上传至公开仓库。

## License

[MIT](LICENSE)
