# 飞书多角色 Agent —— Docker 镜像
FROM python:3.11-slim

# 不写 .pyc、日志实时输出（便于 docker logs 查看）
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# 先装依赖，利用 Docker 层缓存
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 拷贝代码与角色配置（.env 不进镜像，用 env_file 注入）
COPY main.py ./
COPY src/ ./src/
COPY config/ ./config/

CMD ["python", "main.py"]
