# 本地开发

[返回项目介绍](../README.md)

## Python 环境

Docker 使用 Python 3.11。复现镜像的 CPU 依赖时，建议使用 Linux x86_64 与 Python 3.11，并在仓库根目录执行：

```bash
python3.11 -m venv .venv
. .venv/bin/activate
python -m pip install --index-url https://pypi.org/simple \
  --find-links https://download.pytorch.org/whl/cpu/torch/ \
  -r requirements.txt -c constraints-cpu-py311.txt
python -m pip check
```

[CPU 约束](../constraints-cpu-py311.txt)适用于这个平台组合。其他平台需要自行验证对应的 CPU wheel 与依赖。首次使用 RAG 时，应用需要能获取固定 revision 的模型，或已有可用的模型缓存。

## 启动独立开发实例

在新终端中激活虚拟环境，创建专用开发数据库。下面的路径适用于在仓库根目录运行 Bash 的 Linux 环境：

```bash
mkdir -p tmp
export FLASK_SKIP_DOTENV=1
export FLASK_ENV=development
export DATABASE_URL="sqlite:///$(pwd)/tmp/dailydot-dev.sqlite"
export CELERY_ENABLED=false
flask --app app run --host 127.0.0.1 --port 5000
```

打开 [http://localhost:5000](http://localhost:5000)。空的开发 SQLite 由应用工厂创建表，用于浏览页面和调试业务。它不会建立完整的 Alembic 迁移历史。验证迁移时请使用下述临时 SQLite 验证工具，或按[部署指南](DEPLOYMENT.md)初始化独立 MySQL。使用已有 MySQL 开发库时，先确认 `DATABASE_URL`、备份数据并执行 `flask --app app db upgrade`。

开发时默认关闭异步任务。完整周报流程需要启用 Celery 并具备 Redis Broker、Worker 和共享业务数据库，推荐使用 Compose 验证。在线推荐、解析和 Agent 的可选变量见[部署配置](DEPLOYMENT.md)。已有数据的数据库不要执行 `reset_db()`，该函数会删除并重建表。

## 测试和评估

在专用环境中安装测试工具：

```bash
python -m pip install pytest pytest-cov
FLASK_ENV=testing TEST_DATABASE_PROFILE=sqlite-memory python -m pytest -q
python tools/verify_migrations.py
```

普通测试使用隔离的 SQLite 和受控替身。测试环境不要带入真实数据库 URL、API Key 或其他线上配置。迁移验证工具使用一次性 SQLite，真实 MySQL 集成有单独的测试准入配置，见 [CI 配置](../.github/workflows/ci.yml)。

仅需检查统计周报时：

```bash
python -m pytest -q tests/test_weekly_report_stats.py tests/test_async_weekly_report.py
```

有本地模型时可运行 `python scripts/eval_rag.py`，比较原始点积和余弦相似度。脚本会覆盖 [RAG 评估基线](RAG_EVAL_BASELINE.md)，请在独立工作副本中复现。
