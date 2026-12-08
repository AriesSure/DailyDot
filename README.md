<div align="center">
  <h1>DailyDot</h1>
  <p><strong>融合 RAG、AI Agent 与异步周报的智能习惯管理应用</strong></p>
  <p>
    <img src="https://img.shields.io/badge/Python-3.11-3776AB?logo=python&amp;logoColor=white" alt="Python 3.11">
    <img src="https://img.shields.io/badge/Flask-Web-000000?logo=flask&amp;logoColor=white" alt="Flask">
    <img src="https://img.shields.io/badge/MySQL-8.0.46-4479A1?logo=mysql&amp;logoColor=white" alt="MySQL 8.0.46">
    <img src="https://img.shields.io/badge/Redis-Broker-DC382D?logo=redis&amp;logoColor=white" alt="Redis">
    <img src="https://img.shields.io/badge/Celery-Worker-37814A?logo=celery&amp;logoColor=white" alt="Celery">
    <img src="https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&amp;logoColor=white" alt="Docker Compose">
    <img src="https://img.shields.io/badge/pytest-Testing-0A9EDC?logo=pytest&amp;logoColor=white" alt="pytest">
  </p>
</div>

## 项目简介

DailyDot 是一个基于 Flask 的个人习惯管理 Web 应用。你可以从「想开始规律运动」这样的目标出发，找到可尝试的习惯，把计划转成草稿，每天打卡，再用一份周报回顾过去一周。项目把 RAG 推荐、自然语言解析和只读 Agent 接入日常习惯管理。

## 核心功能

| 功能 | 可以做什么 |
| --- | --- |
| 习惯与打卡 | 创建、编辑和删除习惯，记录每日打卡及备注，回看历史 |
| Todo | 管理待办事项，更新完成状态 |
| 统计分析 | 查看习惯活动和待办统计 |
| 成就卡片 | 创建、编辑和保存个性化卡片 |
| AI 习惯推荐 | 描述一个目标，获取基于习惯模板的建议 |
| 自然语言解析 | 将一句计划转成习惯草稿，确认后保存 |
| AI Agent | 通过多轮 API 对话查询自己的习惯和打卡情况 |
| 报告 | 在页面生成异步统计周报，或访问同步 AI 报告 |

## 系统架构

```mermaid
flowchart LR
    Browser[浏览器或 API 客户端] --> Web[Flask Web]
    Web --> DB[(MySQL)]
    Web --> RAG[本地 RAG 检索]
    Web --> Agent[LangGraph Agent]
    RAG -->|推荐生成| LLM[LLM API]
    Agent -->|受限模型调用| LLM
    Agent --> Tools[只读业务工具]
    Tools --> DB
    Web -->|发送任务 ID| Redis[(Redis Broker)]
    Redis -->|分发任务| Worker[Celery Worker]
    Worker -->|读取统计并保存报告| DB
```

推荐与 Agent 各自接入模型。Agent 使用受限传输和只读工具，周报 Worker 使用独立的统计流程。

## 技术栈

| 类别 | 技术 |
| --- | --- |
| Web 与后端 | Python 3.11、Flask、Flask-Login、Jinja2、JavaScript |
| 数据与迁移 | SQLAlchemy、MySQL、SQLite、Alembic |
| AI 应用 | Sentence-Transformers、NumPy、LangGraph、LLM Function Calling |
| 异步任务 | Redis、Celery |
| 构建与验证 | Docker、Docker Compose、pytest、GitHub Actions |

## AI 能力与关键设计

### RAG 习惯推荐

Sentence-Transformers 将 38 条习惯模板编码为向量。系统用余弦相似度检索 Top-5，只有最高分达到 0.25 时，整次查询才进入推荐流程。通过门控后保留这批候选。模型未配置、调用失败或返回无法解析的建议时，页面可以展示向量检索所得的模板候选。

### Function Calling

例如，「每周一三五早上跑步」可以解析为结构化习惯草稿。后端校验工具名、字段类型、枚举、长度和额外字段，对无效结果返回错误。用户确认后由普通业务路由保存，记录归属来自 Flask-Login 的当前用户。

### LangGraph Agent

单 Agent 在模型决策和工具执行之间循环，把工具结果交还模型生成答复。会话记录持久化，工具范围只有习惯查询 `list_user_habits` 和打卡统计 `get_checkin_summary`，执行受身份绑定、调用预算和超时约束。RAG 推荐、习惯解析和周报由各自的入口提供。

### Redis + Celery 异步统计周报

提交时按上海时区固定上一完整自然周。Worker 根据该周期读取打卡记录，生成确定性 Markdown，并将状态、统计快照和报告保存到 MySQL。整个任务无需调用 LLM。页面轮询任务状态，刷新后可恢复当前任务或已生成的报告。

## RAG 检索评估

项目离线基线包含 **16 条查询**，其中 13 条相关查询用于计算 Hit@1，另有 3 条无关查询用于观察分数分布。

| 检索策略 | Hit@1（相关查询） |
| --- | ---: |
| 原始点积 | 53.8%（7/13） |
| 余弦相似度 | 61.5%（8/13） |

余弦相似度消除了向量长度对分数的影响，并在这组查询中多命中一条，因此作为项目检索策略。0.25 是基线支持的初始门槛，评估结果适用于这组项目样例。查看[基线报告](docs/RAG_EVAL_BASELINE.md)和[评估脚本](scripts/eval_rag.py)。

## 关键设计取舍

- **模型产出与业务写入分离。** 自然语言解析只返回草稿，实际写入沿用认证和业务校验。
- **任务状态以 MySQL 为准。** Redis 负责消息传递。同一用户的 `request_id` 用于提交幂等，条件更新（CAS）负责并发领取，执行令牌保护结果写入。
- **CPU 模型可随镜像部署。** 固定模型 revision 和 Linux CPU 依赖，镜像内预置模型缓存。本地向量索引使用带指纹校验的 NPZ 缓存。

## API 概览

| 方法与路径 | 用途 |
| --- | --- |
| `POST /ai/recommend` | 根据目标推荐习惯 |
| `POST /ai/parse-habit` | 将文本解析为习惯草稿 |
| `GET / POST /agent/conversations` | 列出或创建 Agent 会话 |
| `POST /agent/conversations/<cid>/messages` | 向会话发送消息 |
| `GET /agent/conversations/<cid>/history` | 读取会话历史 |
| `GET /ai/report` | 同步生成 AI 报告 |
| `GET /ai/report/weekly` | 打开异步统计周报页面 |
| `POST /ai/report/tasks` | 提交周报任务 |
| `GET /ai/report/tasks/<task_id>` | 查询任务状态和报告 |
| `GET /cards/new` | 打开成就卡片编辑页 |

上述入口需要登录，相关写请求使用 CSRF 保护。

## 快速开始

推荐在 Linux x86_64 容器环境中使用 Docker Compose。从仓库根目录复制 [.env.example](.env.example) 为 `.env`，设置自己生成的 `SECRET_KEY`、`MYSQL_ROOT_PASSWORD` 和 `MYSQL_PASSWORD`。在线 AI 功能可另配 `LLM_API_KEY`。首次构建需要下载依赖和固定版本的模型。

```bash
docker compose build web
docker compose up -d --wait db redis
docker compose run --rm --no-deps web flask --app app db upgrade
docker compose up -d web celery-worker
```

迁移成功后，访问 [http://localhost:5000](http://localhost:5000)，注册后即可创建习惯。Compose 默认将 Web 端口发布到宿主机，若仅供本机访问，请使用[部署指南](docs/DEPLOYMENT.md)中的回环地址配置。

本地开发可使用 Python 3.11、独立 SQLite 和 Flask 开发服务器。安装命令与配置见[开发指南](docs/DEVELOPMENT.md)。体验浏览器和 Worker 联动的周报流程时，使用完整 Compose 服务。

## 测试与验证

**自动化覆盖**包括登录和资源归属、习惯与打卡、Todo、迁移和事务、RAG 检索与缓存、工具参数校验、Agent 会话，以及异步任务幂等、领取和状态流转。仓库的 GitHub Actions 配置包含 SQLite 测试和面向符合条件事件的独立 MySQL 集成任务。

**运行周报相关测试：**

```bash
python -m pytest -q tests/test_weekly_report_stats.py tests/test_async_weekly_report.py
```

**集成验证**覆盖 MySQL 迁移和持久化、Redis 与 Celery Worker 联动、浏览器周报提交及刷新恢复、CPU 模型离线加载，以及真实 LLM 推荐和 Agent 多轮工具调用。LLM 验收验证的是调用链连通性。

## 当前限制

- Agent 通过 HTTP API 使用，目前没有独立聊天页面。
- 异步周报按实际打卡记录生成统计。旧同步 AI 报告存在已知日期范围与完成率口径缺陷，回顾上一完整自然周请使用异步周报。
- 数据库提交与消息投递之间存在故障窗口。目前没有 Outbox、自动扫描或长时间运行任务恢复机制，也没有 exactly-once 保证。
- 多 Worker 压力测试和生产高可用尚未验收。在线 LLM 与第三方图片服务依赖外部服务可用性。

## 项目结构

```text
DailyDot/
├── app/
│   ├── blueprints/       # Web 路由和 HTTP API
│   ├── services/         # 习惯、打卡与统计业务
│   ├── ai/               # RAG、模型接入与报告
│   ├── agent/            # LangGraph 工作流、工具和会话
│   ├── models.py         # SQLAlchemy 数据模型
│   └── tasks.py          # Celery 任务入口
├── migrations/           # Alembic 数据库迁移
├── scripts/              # RAG 评估脚本
├── tests/                # 自动化测试
├── docs/                 # 开发、部署和评估文档
├── Dockerfile
├── docker-compose.yml
└── requirements.txt
```

项目使用 [MIT License](LICENSE)。
