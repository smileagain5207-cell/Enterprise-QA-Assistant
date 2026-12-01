FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    TZ=Asia/Shanghai

# 国内网络可传 --build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
ARG PIP_INDEX_URL=https://pypi.org/simple
ENV PIP_INDEX_URL=${PIP_INDEX_URL}

WORKDIR /app

COPY pyproject.toml ./

# 先装依赖，利用镜像层缓存（从 pyproject.toml 生成需求清单）
# 包含 `compute` 可选依赖（docker SDK）：执行层要创建兄弟容器，镜像里必须有它
RUN python -c "import tomllib; p = tomllib.load(open('pyproject.toml','rb'))['project']; deps = list(p['dependencies']) + list(p['optional-dependencies']['compute']); open('/tmp/requirements.txt','w').write('\n'.join(deps))" \
 && python -m pip install -r /tmp/requirements.txt

# 需要「本地向量模型兜底」(EMBEDDING_PROVIDER=local) 时取消注释，约 +500MB：
# RUN python -m pip install "fastembed>=0.3.0"

COPY app ./app
COPY migrations ./migrations

RUN mkdir -p /data/uploads

EXPOSE 8000
# 单进程：所有 IO 都是异步的，1 个 worker 足以支撑百人并发；
# 也让 LLM_CONCURRENCY 信号量语义精确（多进程会变成 N 倍并发）。
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--proxy-headers"]
