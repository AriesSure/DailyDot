# Docker Compose 部署

[返回项目介绍](../README.md) · [本地开发](DEVELOPMENT.md)

## 配置

使用 Docker Compose v2 和 Linux x86_64 容器。复制 [.env.example](../.env.example) 到自己的本地配置文件，替换必填项的示例值。Compose 可读取仓库根目录的 `.env`，也可用 `docker compose --env-file <路径>` 指定仓库外文件。选择后，在所有命令中沿用同一组参数和同一项目名。

| 变量 | 用途 |
| --- | --- |
| `SECRET_KEY` | Compose 必填。生产应用要求至少 32 字符且拒绝已知示例值，请使用独立随机值 |
| `MYSQL_ROOT_PASSWORD`、`MYSQL_PASSWORD` | Compose 必填，分别用于数据库管理用户和应用用户。建议使用独立随机十六进制字符串，适配当前的数据库 URL 拼接 |
| `FLASK_ENV` | Compose 固定为 `production`。独立运行可使用 `development` |
| `DATABASE_URL` | 独立运行时的数据库连接。Compose 从应用数据库密码和内部服务名构造 |
| `CELERY_ENABLED`、`REDIS_URL` | Compose 自动启用 Celery 并使用内部 Redis。独立启用时须提供合法的 Redis Broker URL |
| `LLM_API_KEY` | 可选，由 Web 使用。统计周报 Worker 无需提供 |
| `LLM_BASE_URL` | Web 模型 API 地址，默认 `https://api.deepseek.com`，正式 Agent 使用该官方地址 |
| `LLM_MODEL`、`AGENT_LLM_MODEL` | 旧推荐和同步报告默认 `deepseek-chat`，正式 Agent 固定 `deepseek-flash` |
| `PEXELS_API_KEY` | 可选，用于第三方卡片图片服务 |

正式 Compose 将 5000 端口发布到宿主机。若部署仅用于本机体验，可使用支持 `!override` 语法的 Compose，并另建覆盖文件：

```yaml
services:
  web:
    ports: !override
      - "127.0.0.1:5000:5000"
```

在以下命令的 `docker compose` 后加上 `-f docker-compose.yml -f <覆盖文件路径>`。可先用 `docker compose config -q` 校验配置而不输出变量值。

## 构建、迁移和启动

在仓库根目录运行。现有数据库在迁移前应确认目标并备份。

```bash
docker compose build web
docker compose up -d --wait db redis
docker compose run --rm --no-deps web flask --app app db upgrade
docker compose up -d web celery-worker
docker compose ps
docker compose logs --tail=100 celery-worker
```

[Dockerfile](../Dockerfile)采用多阶段构建和 CPU 依赖约束。首次构建需要访问依赖源和模型源。固定 revision 的 `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2` 缓存随镜像交付，容器内的 `HF_HOME` 为 `/opt/dailydot/huggingface`。

Web 使用 Gunicorn 并提供 HTTP 健康检查。Worker 与 Web 使用同一应用镜像，入口为 `celery -A celery_app:celery worker --loglevel=info --pool=prefork --concurrency=1`。检查 Worker 日志中的 Redis 连接与 ready 状态。Worker 未配置独立健康检查。迁移通过上面的一次性命令执行。

## 网络、数据和停止

[Compose 文件](../docker-compose.yml)中的 MySQL 和 Redis 使用内部服务名通信，默认不发布宿主机端口。三个命名卷分别保存 MySQL 数据、Redis 数据与卡片图片。Redis 使用 AOF 每秒刷盘，MySQL 保存周报的权威状态与结果。

暂停服务使用 `docker compose stop`，恢复使用 `docker compose up -d`。需要保留数据时避免执行 `docker compose down -v`。
