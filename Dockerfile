FROM python:3.11-slim-bookworm

# 软件源可通过 --build-arg 覆盖：
#   本地构建（默认）走国内源；GitHub Actions 海外构建在 workflow 中传官方源参数
ARG APT_MIRROR=mirrors.aliyun.com
ARG PIP_INDEX=https://mirrors.aliyun.com/pypi/simple/
ARG NODE_BASE=https://registry.npmmirror.com/-/binary/node
ARG NPM_REGISTRY=https://registry.npmmirror.com

ENV TZ=Asia/Shanghai \
    DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    NODE_VERSION=22.22.2 \
    PNPM_VERSION=12.25.1 \
    PATH=/opt/node/bin:/usr/local/bin:$PATH

# 系统依赖 + 时区（海外构建时 APT_MIRROR=deb.debian.org，跳过替换直接用官方源）
RUN set -eux; \
    if [ "$APT_MIRROR" != "deb.debian.org" ]; then \
        for f in /etc/apt/sources.list /etc/apt/sources.list.d/*.list /etc/apt/sources.list.d/*.sources; do \
            [ -f "$f" ] && sed -i "s|deb.debian.org|$APT_MIRROR|g; s|security.debian.org|$APT_MIRROR|g" "$f"; \
        done; \
    fi; \
    apt-get update; \
    apt-get install -y --no-install-recommends ca-certificates curl xz-utils git openssh-client tzdata; \
    ln -snf /usr/share/zoneinfo/$TZ /etc/localtime; \
    echo $TZ > /etc/timezone; \
    rm -rf /var/lib/apt/lists/*

# Node.js 便携版
RUN set -eux; \
    mkdir -p /opt/node; \
    curl -fsSL "$NODE_BASE/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-x64.tar.xz" \
      | tar -xJ -C /opt/node --strip-components=1; \
    node -v; npm -v

# pnpm
RUN npm config set registry "$NPM_REGISTRY" \
 && npm install -g "pnpm@${PNPM_VERSION}" \
 && pnpm -v

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt -i "$PIP_INDEX"

COPY app.py deploy_engine.py entrypoint.sh ./
COPY templates/ ./templates/
RUN chmod +x /app/entrypoint.sh \
 && mkdir -p /app/data /app/work /projects

VOLUME ["/app/data", "/projects"]
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/api/health', timeout=3)" || exit 1

ENTRYPOINT ["/app/entrypoint.sh"]
