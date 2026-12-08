# DailyDot

DailyDot 是一个 Python 习惯管理与 AI 辅助应用：管理习惯、打卡和 Todo，查看统计，保存成就卡片；通过 RAG 推荐习惯，用只读 Agent 查询自己的数据，并生成同步 AI 报告或异步统计周报。

## 技术与架构

- Python 3.11、Flask、Flask-Login / Flask-WTF、SQLAlchemy 2、Alembic。
- MySQL 8.0.46 保存业务数据；SQLite 用于隔离测试及开发。
- CPU-only PyTorch、Sentence-Transformers、NumPy；38 条习惯模板使用余弦检索和相关性门控。
- LangGraph Agent、受控 DeepSeek Transport、持久化多轮会话和只读工具。
- Redis Broker + Celery Worker；不使用 Celery Result Backend。

```mermaid
flowchart LR
  Browser[浏览器] --> Web[Flask Web]
  Web --> DB[(MySQL)]
  Web --> RAG[RAG 检索]
  Web --> Agent[LangGraph / 只读工具]
  RAG --> LLM[LLM API]
  Agent --> LLM
  Agent --> DB
  Web --> Redis[(Redis Broker)]
  Redis --> Worker[Celery Worker]
  Worker --> DB
```

## 功能与边界

| 功能 | 入口 / 说明 |
|---|---|
| 习惯、打卡、Todo | 登录后首页与 MyHabits；数据按用户隔离 |
| 成就卡片 | `/cards/new`、`/cards/stack`；可保存无外部图片的普通卡片 |
| RAG 推荐 | 首页 AI Recommend，`POST /ai/recommend`；缺 Key 时使用候选降级，不能算真实 LLM 验收 |
| Agent | `/agent/conversations`、`/agent/conversations/<id>/messages` 和 `/history`；当前提供 HTTP API，没有独立聊天页面 |
| 同步 AI 报告 | `/ai/report?type=weekly&tone=coach`；请求内调用旧 LLMClient，未配置或失败时统计降级 |
| 异步统计周报 | `/ai/report/weekly`；上海时区上一完整周一至周日，不调用 LLM |

异步周报：创建 ReportTask 并提交数据库 → 发送 task_id 到 Redis → Worker 用条件更新和 execution_token 领取 → 查询指定期间统计 → 生成确定性 Markdown → MySQL 保存结果 → 页面轮询。重复请求依赖用户/request_id 唯一约束；Redis 不是权威结果存储。数据库状态为 pending/running/completed/failed/interrupted，HTTP 成功状态展示为 succeeded。

统计的是数据库打卡记录，不是现实活动次数。无记录不等于未完成活动，不以习惯数乘7虚构目标或完成率。统计快照在 Worker 采集时产生，任务周期在提交时固定。

## 环境变量

真实 `.env`、密码和 Key 不纳入 Git 或镜像，不在报告或日志中打印。`.env.example` 仅列示变量，里面的弱示例值不能用于生产。

| 变量 | 用途 |
|---|---|
| `FLASK_ENV` | development / production |
| `SECRET_KEY` | production 必须提供足够长的随机密钥；禁止示例默认值 |
| `DATABASE_URL` | 原生运行时的 SQLAlchemy URL；Compose 根据专用 MySQL 密码构造 |
| `MYSQL_ROOT_PASSWORD`、`MYSQL_PASSWORD` | Compose 必填；本地生成独立密码，不复用真实数据库凭据 |
| `CELERY_ENABLED` | 独立 Web 默认 false；true 时必须提供有效 Redis URL |
| `REDIS_URL` | 明确的 redis:// 或 rediss:// Broker；无 memory/localhost 隐式回退 |
| `LLM_API_KEY` | 只提供给需要在线模型的 Web，异步统计 Worker 不需要 |
| `LLM_BASE_URL` | 默认 `https://api.deepseek.com`；正式 Agent 仅支持已批准的官方地址 |
| `LLM_MODEL` | 旧 RAG / 同步报告，默认 `deepseek-chat` |
| `AGENT_LLM_MODEL` | 正式 Agent 固定 `deepseek-flash`，不能任意替换 |
| `PEXELS_API_KEY` | 可选图片提供方；不影响无图片卡片或统计周报 |

不要关闭 TLS 校验或放宽 GuardedTransport；在线测试需要有效账户、额度及官方服务可达。多轮对话传同一个 conversation_id，每次新问题使用新的32位十六进制 request_id，并通过 history 接口读回。API 使用登录会话和 CSRF，不能从浏览器外绕过用户归属。

## 本地开发

推荐 Linux x86_64 / Python 3.11。`constraints-cpu-py311.txt` 是该平台已验收的107包精确约束，不是跨平台通用锁文件。

```bash
python3.11 -m venv .venv
. .venv/bin/activate
python -m pip install --index-url https://pypi.org/simple \
  --find-links https://download.pytorch.org/whl/cpu/torch/ \
  -r requirements.txt -c constraints-cpu-py311.txt
python -m pip check
```

在自己的开发环境设置 `FLASK_ENV=development` 和独立 `DATABASE_URL`，配置好数据库后执行：

```bash
flask --app app db upgrade
flask --app app run --host 127.0.0.1 --port 5000
```

不要将开发数据库指向生产数据库。迁移前确认目标并备份；本项目保留 Revision/哈希/完整 Schema 安全验证，未知状态会拒绝，不能用 create_all 或修改历史 Migration 绕过。当前最新 Revision 为 `b731e2c490af`。

## Docker 启动

正式 Dockerfile 固定 Python 3.11 基础摘要，多阶段构建；使用 CPU-only constraints，runtime 不安装编译工具。模型 `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2` 固定 revision `e8f8c211226b894fcb81acc59f3b34ba3efd5f42`，缓存随镜像交付。首次构建需要官方依赖和模型网络访问；失败不应通过替换模型或放宽源解决。

正式 Compose 包含 web、db、redis、celery-worker 及三个数据卷。MySQL/Redis 镜像已固定摘要，默认不发布数据库/Broker端口；Redis AOF everysec 不保证绝对不丢消息。Web/Worker使用同一应用镜像；Worker prefork/concurrency=1，不继承 Web HTTP 健康探针。

准备**项目外**环境文件，填入合成或专用凭据，并使用独立 project name。仅本机演示时，使用项目外 override 将 Web 端口限定为 `127.0.0.1:5000:5000`；正式文件本身使用 `5000:5000`，不要直接在公网运行弱演示账户。

```bash
docker compose --project-name YOUR_PROJECT --env-file /outside/deploy.env \
  -f docker-compose.yml -f /outside/compose.override.yml build web
docker compose --project-name YOUR_PROJECT --env-file /outside/deploy.env \
  -f docker-compose.yml -f /outside/compose.override.yml up -d db redis
# 确认两个数据服务健康后，再执行受控迁移：
docker compose --project-name YOUR_PROJECT --env-file /outside/deploy.env \
  -f docker-compose.yml -f /outside/compose.override.yml \
  run --no-deps web flask --app app db upgrade
docker compose --project-name YOUR_PROJECT --env-file /outside/deploy.env \
  -f docker-compose.yml -f /outside/compose.override.yml up -d web celery-worker
```

若无需 override，删去对应 `-f` 参数；仍需自行控制网络暴露。迁移不会在 Gunicorn/Worker启动时自动执行。查看 `compose ps` 和 Worker Ready 日志；暂停应用可用同组参数 `stop web celery-worker`，不要用 `down -v` 删除数据。

当前本机演示项目 `dailydot-final-22a2a1d4be` 使用项目外 override、合成凭据、独立卷及localhost端口；这些私人路径和密钥文件不属于仓库部署配置。不要照抄其他人的环境文件或依赖本机镜像标签作为可从Registry下载的发行版。

## 演示数据

当前本地演示已通过项目外一次性 ORM 脚本追加五个样例用户，amy有六项习惯、近30天合成打卡和八项Todo。数据不会随日期自动滚动；密码通过本地交付记录获取，不应将演示密码用于公网。

**不要对需要保留数据的数据库调用 `app.debug_utils.reset_db()`：它先 drop_all/create_all，会破坏现有数据或迁移结构。** 此函数不是安全seed。若要重建演示样例，应在专用数据库用经过审核的仅追加脚本，先检查用户名/邮箱冲突、保留现有密码、记录日期去重并验证旧数据，禁止读取真实用户数据。仓库没有新增seed服务或初始化接口。

## 核心测试

在已安装测试工具的隔离环境执行；不要把真实 DATABASE_URL / API Key 带入测试：

```bash
python -B -m pytest -q -p no:cacheprovider \
  tests/test_weekly_report_stats.py tests/test_async_weekly_report.py
python -B -m pytest -q -p no:cacheprovider \
  tests/test_cards.py tests/test_card_image_security.py
python -B -m pytest -q -p no:cacheprovider \
  tests/test_llm_transport.py tests/test_llm_client.py tests/test_manual_agent_online_smoke.py
```

普通测试走隔离SQLite/Fake模型，不代表真实 MySQL 或在线 LLM。真实 MySQL Migration CI 必须使用已有显式 profile、opt-in、专用目标和安全入口，不能把任意 URL 加到白名单。`python tools/verify_migrations.py` 仅运行固定的一次性 SQLite 迁移验证。

## 验收状态与限制

已实际验收：Python3.11/Linux CPU-only依赖及固定模型禁网加载；真实MySQL8.0.46迁移/ReportTask；Redis及正式Celery Worker；异步统计周报提交、MySQL保存、浏览器展示和刷新恢复；合成账户登录、打卡、Todo操作。本轮还实际完成了普通无图片卡片编辑/保存、英语RAG真实推荐、Agent两轮工具查询及刷新历史、同步报告真实模型调用。Agent当前没有聊天页面，采用正式HTTP API提交并在浏览器刷新history端点确认持久化。不能把这些有限Smoke结果解释成全面模型准确性或生产可靠性验收。

- Agent为有边界的只读工具循环，不是任意代码执行器，也不直接创建用户习惯。
- DB提交与消息投递之间存在崩溃窗口；无Outbox、Beat、自动扫描或长期running任务抢占恢复。
- 无exactly-once、高可用Redis、多Worker压力或公网生产容量保证。
- **旧同步LLM报告存在已复现的统计口径缺陷**：以今天减7天再包含起日，可能纳入8个日期；缺少结束日期上界，且以习惯数乘7计算完成率。本轮出现 `Missed=-1`，真实模型引用了该值。同步报告仅证明调用链可用，不能视为统计准确性通过；演示自然周事实请用 `/ai/report/weekly`。本轮未修改旧统计服务。
- 日常首页部分日期沿用服务端date.today；周报显式使用上海自然周。
- 第三方图片服务、LLM额度/网络和CDN依赖可能不可用；测试未覆盖的路径必须另行验收。
- 不提交 `.env`、本地数据库、IDE配置、模型/向量缓存、日志或项目外验收证据。
