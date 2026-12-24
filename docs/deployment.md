# 部署与升级指南

本文介绍 ChatGPT2API 的常见部署方式，以及后续升级项目时需要保留的数据和执行步骤。

## 部署前准备

服务器需要安装：

- Docker
- Docker Compose v2
- Git

首次部署前建议确认：

```bash
docker version
docker compose version
git --version
```

### 出站网络要求

| 目标 | 用途 | 必需性 |
| --- | --- | --- |
| `chatgpt.com` | 生图、编辑、账号刷新 | **必需** |
| `registry.npmjs.org` | 构建期装前端依赖 | **必需**（仅构建期） |
| `mirrors.aliyun.com/pypi` | 构建期装 Python 依赖（`uv.lock` 里锁的源） | **必需**（仅构建期） |
| `*.r2.cloudflarestorage.com` | 存图到 Cloudflare R2 | 用 R2 存储时必需 |
| `sentinel.openai.com` | 注册功能下载 sentinel sdk.js | 用注册功能时必需 |

> 容器**启动**阶段不需要外网：Python 依赖在构建期已装好（Dockerfile 的 CMD 带
> `--frozen --no-dev`，运行时不会再去同步依赖）。

项目核心持久化文件：

| 路径 | 作用 |
| --- | --- |
| `config.json` | 主配置、后台密钥、代理、图片、备份等配置 |
| `.env` | Docker compose 环境变量 |
| `data/` | 账号、日志、图片、任务记录等运行数据 |

升级和迁移时重点保留以上内容。

## 方式一：Docker 部署

```bash
git clone https://github.com/qll-yin/chatgpt2api.git
cd chatgpt2api

# 仓库里只提交脱敏的 config.example.json，先复制一份真实配置
cp config.example.json config.json
vi config.json          # 至少改掉 auth-key

# 环境变量：端口、数据库密码、存储后端都在这里配
cp .env.example .env
vi .env                 # 至少改掉 CHATGPT2API_AUTH_KEY 和 POSTGRES_PASSWORD
```

> ⚠️ **`docker-compose.yml` 不需要改** —— 所有可调项都走 `${VAR:-默认值}`，
> 只改 `.env`。`git pull` 升级不会覆盖 `.env`。
>
> `DATABASE_URL` 里的密码与 db 服务的 `POSTGRES_PASSWORD` 引用的是**同一个变量**，
> 所以改一处两边自动一致 —— 不会出现「连接串改了、容器密码没改」的认证失败。
>
> `.env` 里没有的值用 compose 的默认值兜底，所以不填也能跑（但密码是弱密码，
> 上线前务必改）。

需要个性化更多（比如连外部数据库）时，建一个 `docker-compose.override.yml`
（不进版本库，compose 会自动合并）：

```yaml
services:
  app:
    environment:
      DATABASE_URL: postgresql://user:password@external-host:5432/dbname
```

设置 `config.json` 中的 `auth-key`，或在 `.env` 中配置：

```yaml
environment:
  - CHATGPT2API_AUTH_KEY=your_secret_key
```

启动：

```bash
docker compose up -d --build
```

访问：

```text
http://localhost:3000
```

API 基础地址：

```text
http://localhost:3000/v1
```

查看日志：

```bash
docker logs -f chatgpt2api
```

停止：

```bash
docker compose down
```

## 方式二：源码运行

适合本地开发或临时调试。

后端：

```bash
git clone https://github.com/qll-yin/chatgpt2api.git
cd chatgpt2api
cp config.example.json config.json
uv sync
uv run main.py
```

前端开发服务：

```bash
cd web
bun install
bun run dev
```

源码方式运行时，后端默认读取项目根目录的 `config.json` 和 `data/`。

## 存储后端

默认使用 **Postgres**（`docker-compose.yml` 里已内置 db 容器，开箱即用）：

```text
STORAGE_BACKEND=postgres
DATABASE_URL=postgresql://chatgpt2api:chatgpt2api@db:5432/chatgpt2api
```

可选值：

| 值 | 说明 |
| --- | --- |
| `postgres` | PostgreSQL，默认方式；compose 里带 db 服务 |
| `sqlite` | 本地 SQLite，通常存放在 `data/accounts.db` |
| `json` | 本地 JSON 文件（账号数据用 `data/accounts.json`） |
| `git` | Git 私有仓库存储账号数据 |

> ⚠️ 运行态数据（生图任务状态、图片索引、标签、可编辑文件任务、**系统日志**、注册数据）
> **无论 `STORAGE_BACKEND` 是什么都会走数据库** —— `DATABASE_URL` 才是关键那项。
> 没配 `DATABASE_URL` 时回退到本地 SQLite：`sqlite:////app/data/chatgpt2api.db`。

**账号（号池）**：`STORAGE_BACKEND=postgres` 时账号存在 `accounts` 表里。
结构已从「`data` 一列存整个 JSON」拆成真列：

| 列 | 说明 |
| --- | --- |
| `access_token` | 唯一键 |
| `email` / `status` / `source_type` | 建了索引，可直接 SQL 筛选 |
| `type` | 订阅类型（free / Plus / Pro / Team…） |
| `quota` / `success` / `fail` / `invalid_count` | 数值列（`quota` 是「上次刷新快照 − 本地成功次数」，不是实时值，见 [账号额度说明](account-quota.md)） |
| `proxy` / `user_id` / `created_at` / `last_used_at` / `restore_at` / `default_model_slug` / `export_type` | 标量列 |
| `extra` | 冷字段 JSON（`limits_progress`、各种 refresh 错误时间等） |
| `data` | 完整 JSON 快照（老数据兜底 + 回滚用，新写入仍会填） |

索引：`access_token` 唯一索引、`email`、`status`、`source_type`、`(status, quota)` 复合索引。

- **补列 / 补索引在应用启动时自动完成**（纯 DDL，幂等，很快）
- **老数据回填**需要跑一次脚本（几十万行不适合卡在启动流程里）：

```bash
docker compose exec app python scripts/migrate_accounts_columns.py --dry-run   # 先看会动多少行
docker compose exec app python scripts/migrate_accounts_columns.py             # 真正回填
```

脚本幂等（只处理 `created_at IS NULL` 的老行）。**不跑也不会错** —— 未回填的行读的时候
会回退到 `data` 快照，字段一个不少；回填只是让列和索引可用。

从 `json` 切到 `postgres` 仍需先导数据，否则会看到空号池：

```bash
python scripts/migrate_storage.py --from json --to postgres
```

**日志**：`logs` 表存日志（`type` / `time_ts` / `account_email` 有索引），
日志页按账号邮箱筛选走的是 `account_email` 列。老版本留下的 `data/logs.jsonl`
会在升级后首次访问日志时**自动导入一次**（按 id 去重，可重复执行），导入进度记在
`data/.logs_db_imported`（已导入字节数）。文件很大时首次打开日志页会慢一次，之后就正常。
备份归档里仍然叫 `data/logs.jsonl`（从库里导出），恢复端格式不变。

**为什么默认 Postgres 而不是 SQLite**：运行态数据写入非常频繁，SQLite 在高并发写
+ WAL 模式下容易出现 `database is locked`；日均几万张图的量级下 Postgres 明显更稳。

换成 SQLite / JSON（不想多起一个容器）：

```yaml
environment:
  - STORAGE_BACKEND=sqlite
  - DATABASE_URL=sqlite:////app/data/chatgpt2api.db
# 并删掉 app.depends_on 里的 db，以及整个 db 服务
```

或者直接用现成的轻量版（SQLite，端口 8000）：

```bash
docker compose -f docker-compose.local.yml up -d --build
```

外部 PostgreSQL 示例：

```yaml
environment:
  - STORAGE_BACKEND=postgres
  - DATABASE_URL=postgresql://user:password@host:5432/dbname
```

## 图片存储（Cloudflare R2 / S3 兼容）

图片默认存在服务器本地 `data/images/`。要存到 Cloudflare R2：

1. R2 控制台 → 创建存储桶
2. R2 → 存储桶 → **S3 API 凭据** → 创建一份只对该桶有权限的凭据，
   拿到 `Access Key ID` / `Secret Access Key`，以及 Endpoint
   （`https://<AccountID>.r2.cloudflarestorage.com`）
3. 存储桶 → **公开访问** → 启用 `r2.dev` 域或绑定自定义域（拿到直链）
4. 后台「设置 → 图片存储」：

   - 勾选「启用远端图片存储」
   - 远端存储类型选 **Cloudflare R2 / S3 兼容**
   - 保存模式：`仅远端`（省磁盘）或 `本机 + 远端`
   - 填 Endpoint / Bucket / Access Key ID / Secret Access Key
   - 远端目录默认 `chatgpt2api/images`
   - 公开访问前缀填 `https://pub-xxxx.r2.dev`（或自定义域）
     → 之后返回的就是远端直链，**R2 出网流量免费**
     → 留空则走本应用 `/images/...` 代理（桶保持私有时用）
5. 点「测试连接」确认连通，再点「全量同步」把已有本地图片补传上去

### 远端过期清理

勾选「自动清理远端过期图片」并填保留天数（如 `1` = 保留 1 天）后保存，
应用会把一条生命周期规则**直接下发到桶上**：

```text
PUT /{bucket}?lifecycle
Rule: ID=chatgpt2api-expire, Filter.Prefix={远端目录}/, Expiration.Days={天数}
```

- 由 R2 服务端执行，不占应用资源、无扫描延迟，服务停了也照清
- R2 通常在过期时间后 24 小时内完成删除
- 只作用在远端目录前缀下，**桶上其它规则不受影响**
- 需要小时级精度时，另外打开「额外用应用侧扫描兜底」（会定时列桶扫描，桶大了较贵）
- 从 R2 切到 WebDAV 时，会自动把桶上残留的那条规则摘掉

### 密钥安全

`Secret Access Key` 与 `webdav_password` **明文存于 `config.json`**（该文件已在
`.gitignore` 与 `.dockerignore` 中排除，不会进镜像层）。建议：

- 只用**只有该桶权限**的 R2 凭据，不要用主账号 API Token
- `config.json` 权限收紧到 `600`
- 桶如果设公开读，图片内容本身没有访问控制 —— 内容敏感就别开公开读，留空「公开访问前缀」走应用代理

## 号池自动补充与批量注册

后台「注册管理」页内置批量注册能力，无需额外部署注册机：

- 邮箱来源：Remail 长效/短效订单、Outlook 邮箱池、CF 临时邮箱
- 代理池：静态/动态类型（**导入时可统一指定这批代理的类型**）、单代理注册配额上限、CF 拦截计数、IPv6 检测
- 批量参数：并发数、目标成功数（默认 5，设 1 = 只注册一个）、冷却时间、验证码超时、失败重试次数
- **注册使用代理**：注册时只挑代理池里的某一类代理（只用动态 / 只用静态 / 混合随机）
- **入池代理**：注册成功后账号进号池时绑哪个（携带静态代理 / 携带注册所用代理 / 不带代理）—— 动态代理永远不进号池
- **注册成功自动写入「号池管理」**（chatgpt2api 账号池）；注册用的是静态代理时，入池沿用同一条静态代理
- 号池自动补充：可用账号低于阈值时自动触发注册（守护进程内跑，不需要外部 HTTP 服务）

失败重试按**整个流程**算：一次「开始注册」= 一遍完整流程，失败后换一个出口 IP、
用同一个号从头再走一遍完整流程，连续 N 遍都失败才停掉这个 worker。
失败数按**号**统计（重试不重复计数），界面另外显示「共尝试 N 遍」。
点「停止」是**当前号跑完再停**：正在跑的那一遍会走完（成功照常入池，失败把号放回号池）。

前置条件：

- 容器能访问 `sentinel.openai.com`（注册时下载 sentinel sdk.js，缓存在 `data/sentinel_cache`）
- 配置了可用的邮箱来源与代理
- 选了「只用动态 / 只用静态」时，代理池里必须有对应类型的代理，否则注册会明确报错停下

## 升级前备份

升级前建议备份：

```bash
mkdir -p backups
tar -czf backups/chatgpt2api-$(date +%Y%m%d-%H%M%S).tgz config.json .env data
```

如果没有 `.env`，可以去掉：

```bash
tar -czf backups/chatgpt2api-$(date +%Y%m%d-%H%M%S).tgz config.json data
```

也可以在后台设置页配置 Cloudflare R2 备份，用于定时备份关键数据。

## 升级：普通 Docker 部署

进入项目目录：

```bash
cd chatgpt2api
```

备份：

```bash
mkdir -p backups
tar -czf backups/chatgpt2api-$(date +%Y%m%d-%H%M%S).tgz config.json .env data
```

拉取最新代码和镜像：

```bash
git pull
docker compose up -d --build
```

> `git pull` **不会覆盖** `.env` 和 `config.json`（都在 `.gitignore` 里），
> 也不会覆盖 `docker-compose.override.yml`（同样在 `.gitignore` 里）。
> 升级后配置依然生效。

查看状态：

```bash
docker compose ps
docker logs -f chatgpt2api
```

### 本次升级的注意事项

- **需要重新构建镜像**（代码有改动）：`docker compose up -d --build`。
- **`accounts` 表会在启动时自动补列 + 补索引**（纯 DDL、幂等、不影响现有数据）。
  老行的 `data` JSON 需要回填到新列才用得上索引，跑一次脚本即可（可不跑，不影响使用）：

  ```bash
  docker compose exec app python scripts/migrate_accounts_columns.py --dry-run
  docker compose exec app python scripts/migrate_accounts_columns.py
  ```

- **系统日志改为存数据库**（`logs` 表会自动创建）。老的 `data/logs.jsonl` 会在
  首次打开日志页时自动导入一次，导入进度记在 `data/.logs_db_imported`。
  文件很大时首次打开会慢一次，之后正常。
- **新增可选配置**（不配就用默认值）：`image_quota_wait_secs`（默认 15）、
  `fail_guard_enabled`（默认关）、`fail_guard_threshold`（默认 20）、
  `fail_guard_interval_minute`（默认 60）、`register_proxy_blacklist_secs`（默认 120）。
- **注册代理行为有变化（重要）**：被 CF 403 / 409 的代理会进**批次级黑名单**
  （TTL 默认 120 秒，适配动态住宅代理 3 分钟粘性），所有 worker 一起绕开。
  当这一批的可用代理**全部**在黑名单里，任务会**立刻停止**（`stopped`）并刷一次
  账号额度，不再有任何等待 —— 之后由「号池自动补充」下一轮重新拉起，
  手动批量注册也同样处理。停成 `stopped` 而不是 `paused` 是有意的：
  守护只认 `running / paused / waiting` 为在跑，`paused` 会让它一直跳过，
  永远不拉起新批次（1.11.6 的那个死锁）。
- **`image_account_concurrency` 的语义变了**：以前只限制「同时在途数」，现在还会
  受剩余额度约束（额度 1 的号同时只接 1 个请求）。日志里看到请求在等号属于正常排队。
- **日志按邮箱筛选能查到失败记录了**：以前失败日志的邮箱常为空（异常被
  `raise ... from exc` 包装后丢了属性），只按 `account_email` 列筛会整条漏掉。
  现在写入侧沿异常链找回邮箱，查询侧同时匹配 `detail` 全文 —— 老数据也能命中。
  `no available image quota` 这类「没用到账号」的失败仍然没有邮箱，属于正常。
- **新增「批量改绑代理」**（号池管理 → 批量操作栏）：输入原代理的完整 IP 和新代理的
  完整 IP，一次性把这批账号改绑过去；旁边「查询」可先看原代理挂了多少号。
- **额度刷新改为只打 `conversation/init` 单接口**：`/me`、`/accounts/check` 失败
  不再让整个刷新失败；手动刷新失败会在页面直接提示原因。套餐类型不再随刷新更新
  （入池默认按 `free` 记录）。
- **生图选号不再每张图远程校验额度**：只使用本地 `status / quota / 在途 / 冷却`，
  选号请求量大幅减少；额度由手动刷新、入池异步刷新与 watcher 更新。
- **`image_poll_timeout_secs` 只从生图阶段开始计时**：取号排队、上传、bootstrap、
  Sentinel、prepare 不再占用 95 秒预算；首页 bootstrap 解析结果缓存 6 小时。
- **生图账号级冷却**：上游无图文本会先分类——额度不足（15/30/60/120 分钟）与频率限流（3/6/15/30 分钟）给账号记冷却，冷却中的号不参与选号；内容政策/用户提示词拒绝不冷却、不记账号失败。冷却状态保存在内存中（重启清空），失败后异步校准一次真实额度；冷却阶梯按错误类型分别计数（额度/限流/超时互不叠加），自动移除限流账号时会清理残留冷却字段。文案中的恢复时间只用于内部计算冷却，**不会返回给接口调用方**：单请求连续多个账号返回额度/限流无图文本（逐个冷却、最多换 5 个账号；文本先以 progress 增量流出的情况同样会换号重试，失败尝试的输出会被整体丢弃）时返回 503 `image_pool_busy`（可重试）；只有号池确实没有「正常且 quota>0」的候选才返回 429 `no available image quota`；上游原文只会在内容政策（400）和技术故障（502）响应中出现。无数据迁移。
- **号池管理新增冷却等待展示**：`GET /api/accounts` 每个账号新增内存态字段 `image_cooldown_remaining_secs` / `image_cooldown_until_at` / `image_cooldown_kind` / `image_cooldown_reason` / `image_cooldown_streak`（重启清空，不影响持久化）；前端账号列表显示冷却剩余时间、释放时刻与原因，顶部新增「冷却等待释放」统计和「可用情况」筛选，且「可调度额度」只统计未冷却的账号。支持手动解除冷却（行内按钮 / 批量操作 → `POST /api/accounts/cooldown/clear`）。无数据迁移。
- **生图「暂时没空槽位」改为 503 可重试**：`no available image quota`（429 `insufficient_quota`）只在池里确实没有「状态正常且 quota>0」的账号时返回；有候选但全在冷却/在途占满/排队超时、或单请求连续多个账号返回额度/限流无图文本时，返回 `503 image_pool_busy`（message `image quota is temporarily busy, please retry later`），避免下游把临时繁忙误判成额度耗尽而停止调用。冷却到期后按正常并发重新调度（不再限制单并发探活）。无数据迁移。
- **`no available image quota` 诊断**：该 429 失败会额外写 `image_no_available_quota` 服务端日志，并在调用失败详情的 `pool_diagnostics` 里记录池状态快照（总账号、状态分布、正常有额度/零额度数、冷却数、按请求 plan/source 过滤后的匹配数）。用于排查「界面看着正常账号很多却报没额度」是零额度、冷却还是模型过滤（如 codex 模型只匹配 codex 来源的 Plus/Team/Pro 号）。无数据迁移。
- **图片任务续轮询使用原账号**：`image_tasks` 新增可选列 `account_email`（启动自动补列），失败任务记录生成账号邮箱；`resume-poll` 用该账号的 `access_token` 与代理创建 backend 继续查询上游会话（旧任务无邮箱时退回可用文本号），并返回更新后的 running 任务。无数据迁移。
- **`/v1/responses` 流式生图错误处理**：流式生图先取首个输出再发 `response.created`，首包前失败返回对应 HTTP 错误（400/503/502 等）；已开始 SSE 后在生成阶段失败改为输出 `response.failed` 事件（含 error code/message）。无数据迁移。
- **多图生成部分失败与错误保留**：多图全部失败时保留原异常的状态码/错误类型/错误码/参数与诊断；串行模式与并行模式一致，单张失败不丢弃其它成功图片。无数据迁移。
- **自动移除限流账号归还代理名额**：`mark_image_result` / `update_account` 自动移除账号时清理内存态并在锁外释放静态代理绑定名额。无数据迁移。
- **生图无图文本分类补充**：英文 `reached ... limit` 仅匹配含 image/daily 等额度语境，不再把消息限流误判为额度不足；补充无「图片/图像」关键词的额度文案及「生图过于频繁 / 已被限流」限流文案。
- **生图重试不再被 progress 阻断**：轮询超时、并发限流、token 刷新、TLS/连接超时、文本回复重试均不再因本轮已产出 progress 事件而放弃换号重试（失败尝试输出会被整体丢弃）；503 busy 附 `pool_diagnostics`，全部候选冷却时不再空等 `image_quota_wait_secs`。
- **上传 429 与生图限流分轨冷却**：带参考图请求在 `/backend-api/files*` 上传返回 429（`upload_protection_limit_exceeded`、`文件上传上限` 等）记独立的「上传冷却」（5→15→30→60 分钟，优先使用文案/结构化重置时间/Retry-After），只影响 `need_upload` 的选号，纯文生图仍可用该号；上传保护 429 不再在文件请求层内部重试。上传冷却字段 `upload_cooldown_until` / `upload_cooldown_streak` / `upload_cooldown_reason` 落库保存。上传 429 不计入账号 `fail`（`count_fail=False`），避免失败保护把仍可文生图的号标异常；下载接口（含 `/download`）429 不视为上传限流；blob PUT 的 `image_upload` context 一并识别；codex 模型参考图内联 data URL 发送、不走文件上传，不参与上传冷却选号/清冷。额度无图文本正则收紧，`提示词长度超出了本次生成允许的长度上限` 这类输入校验文案不再误判为 `quota`。
- **单号每日生图软上限**：`image_account_daily_limit`（默认 0 不限制）按北京时间自然日统计每号成功生图数；达上限账号当天不参与生图选号（次日 00:00 自动重置），不改 `status` / `quota`，不影响文本对话与手动刷新额度；`list_accounts` 返回当日成功数/上限/是否受限及上传冷却字段。
- **账号表新列与索引**：accounts 表新增 `daily_image_date` / `daily_image_count` / `upload_cooldown_until` / `upload_cooldown_streak` / `upload_cooldown_reason` 真列，启动自动补列；新增 `ix_accounts_status_daily(status, daily_image_date, daily_image_count)`、`ix_accounts_status_upload_cooldown(status, upload_cooldown_until)` 两个复合索引（启动自动补建）；旧数据无需手动迁移。
- **号池删除/导入接口返回内存态字段**：`delete_accounts` / `add_account_payloads` 的 `items` 改为 `list_accounts()`，保留 `image_inflight` 与 `image_cooldown_*`，修复筛选冷却账号后单条删除导致剩余冷却账号从列表消失的问题。无数据迁移。
- **生图超时诊断**：最终超时会额外写 `image_timeout_diagnostics` 日志，并在调用失败日志详情的 `timeout_summary` / `timeout_diagnostics` 里记录原因归类和各阶段耗时。纯新增日志字段，无数据迁移。
- **新增可选配置**：`single_image_prompt_enabled`（默认开）、
  `single_image_prompt_suffix`（默认「只生成 1 张」提示词）、
  `single_image_hard_limit`（默认开）。可在「系统设置 → 基础设置」里修改。
- **批量注册入池改为逐号异步刷额度**：每个账号入池后立刻后台刷新，不再等整批
  注册完成；批量结束只兜底补刷尚未刷到的号。手动「导入到号池」仍为同步刷新。
- **定时 watcher 精简**：不再每 5 分钟刷新全部正常账号，只刷限流号、临期
  access_token 和零额度正常号。
- **生图 401 识别修复 + n=1 截断前移**：上游 401 的 `token invalidated (...)`
  文案现在能正确识别并触发刷新 token 重试；`n=1` 硬截断提前到下载/落盘前，
  多余图片不再下载、也不会残留孤儿文件。纯行为修复，无数据迁移。
  只做**完整匹配**（`1.2.3.4` 不会命中 `1.2.3.45`），新代理必须是代理池里的静态代理，
  绑定名额整批原子占用（不够就一个都不改）。纯功能，无数据迁移。
- 回滚到旧版本时，`accounts.data` 仍然保留完整 JSON，旧代码只读 `data` 也能跑；
  `logs` 表旧版本不会读（日志页会退回读 `data/logs.jsonl`，那份文件仍在）。

## 升级：源码运行

```bash
cd chatgpt2api
git pull
uv sync
```

如果需要重新构建前端静态产物：

```bash
cd web
bun install
bun run build
```

然后按你的进程管理方式重启后端服务。

## 回滚

如果升级后需要回滚代码：

```bash
git log --oneline -n 20
git checkout <旧版本commit>
```

Docker 部署：

```bash
docker compose up -d --build
```

如果需要恢复数据：

```bash
tar -xzf backups/你的备份文件.tgz
```

恢复数据前建议先停止容器，避免运行中写入覆盖：

```bash
docker compose down
```


## 常用维护命令

查看容器：

```bash
docker compose ps
```

查看主服务日志：

```bash
docker logs -f chatgpt2api
```

重启普通部署：

```bash
docker compose restart
```

清理未使用镜像：

```bash
docker image prune
```

账号表拆列回填（幂等，可反复跑；先 `--dry-run` 看行数）：

```bash
docker compose exec app python scripts/migrate_accounts_columns.py --dry-run
docker compose exec app python scripts/migrate_accounts_columns.py
```

存储后端之间搬账号（例如 `json` → `postgres`）：

```bash
docker compose exec app python scripts/migrate_storage.py --from json --to postgres
```

不要直接删除 `data/`、`config.json`、`.env`，除非已经确认有可用备份。
