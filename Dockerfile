FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# 转发核心 + 控制台后端（漏一个模块容器起来就 ImportError）
COPY main.py config.py rewriter.py ws_proxy.py run.py ./
COPY runtime.py admin.py probe.py ./
COPY static/ ./static/

# 想让控制台的改动跨重启保留：把 STATE_PATH 指到挂载卷里，例如
#   docker run -v $PWD/data:/data -e STATE_PATH=/data/rp_state.json ...
RUN mkdir -p /data

# Railway 会注入 PORT；本地可 docker run -e PORT=8080 -p 8080:8080
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s \
  CMD python -c "import os,urllib.request as u;u.urlopen('http://127.0.0.1:'+os.environ.get('PORT','8080')+'/healthz',timeout=4).read()"

CMD ["python", "run.py"]
