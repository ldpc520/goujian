# 博客构建部署助手 · Docker Web 版

浏览器访问的构建部署工具，内置 Node.js 22 + pnpm 12，客户端无需安装任何软件。
核心逻辑（构建、SSH/SFTP、增量上传、备份清空）与桌面版一致。

**Docker Hub 镜像**：`ken01982/goujian:latest`

## 目录结构

```
.
├── .github/workflows/docker-publish.yml  # 推送 main 时自动构建并推送镜像到 Docker Hub
├── Dockerfile            # 镜像定义（python:3.11-slim + Node 22 + pnpm 12）
├── docker-compose.yml    # 启动配置（端口、数据卷、项目卷）
├── requirements.txt      # Flask / waitress / paramiko
├── entrypoint.sh         # 容器入口
├── app.py                # Flask 服务、任务调度、SSE 日志、目录浏览
├── deploy_engine.py      # 无 GUI 的核心部署引擎
└── templates/index.html  # Web 界面（宝塔绿 + 暗色侧栏）
```

## 一、自动构建镜像（GitHub Actions）

代码上传到 `main` 分支后会自动构建镜像并推送到 Docker Hub。首次使用需在仓库配置两个 Secrets：

1. 打开 `https://github.com/ldpc520/goujian/settings/secrets/actions`
2. 点击 **New repository secret**，添加：

| Secret 名称 | 值 |
|---|---|
| `DOCKERHUB_USERNAME` | `ken01982` |
| `DOCKERHUB_TOKEN` | Docker Hub 的 Access Token（在 Docker Hub → Account Settings → Security → New Access Token 生成） |

3. 配置完成后，推送代码到 `main`，或在 Actions 页面手动点 **Run workflow**。
4. 构建日志可在 Actions 页查看；成功后 Docker Hub 会出现 `ken01982/goujian:latest` 与带 commit sha 的标签。

> Dockerfile 已参数化软件源：GitHub Actions 海外构建使用官方源，本地构建默认走国内源，两者都能正常构建。

## 二、本地构建（可选）

```bash
docker build -t ken01982/goujian:latest .
```

国内网络默认走阿里云/npmmirror 源。若需强制官方源：

```bash
docker build \
  --build-arg APT_MIRROR=deb.debian.org \
  --build-arg PIP_INDEX=https://pypi.org/simple/ \
  --build-arg NODE_BASE=https://nodejs.org/dist \
  --build-arg NPM_REGISTRY=https://registry.npmjs.org \
  -t ken01982/goujian:latest .
```

## 三、运行容器

### 方式 A：直接拉取镜像

```bash
docker run -d --name blog-deploy \
  -p 8080:8080 \
  -v ./data:/app/data \
  -v ./projects:/projects \
  -e APP_PASSWORD=你的密码 \
  -e TZ=Asia/Shanghai \
  --restart unless-stopped \
  ken01982/goujian:latest
```

### 方式 B：docker compose

```bash
mkdir -p data projects
# 把博客项目放到 projects/ 下，例如 projects/myblog/
docker compose up -d
```

若博客项目在宿主机其他位置，修改 `docker-compose.yml` 的挂载：

```yaml
volumes:
  - ./data:/app/data
  - D:/blogs:/projects      # Windows 宿主机路径
```

访问 `http://服务器IP:8080`。

## 四、使用流程

1. 在「项目与构建」中点「浏览…」，对话框顶部按**运行方式**切换：

   **A. 本机运行（双击 `启动本机版.bat`）— 与软件版一样直接选目录**
   - **本地磁盘**：浏览**你这台 Windows 电脑**的真实磁盘（从 C:\、D:\ 开始），选中目录后填入真实绝对路径，直接构建。服务端就在本机，因此能看到本地磁盘，行为与桌面软件版完全一致。
   - **项目卷**：浏览脚本同目录下的 `projects\` 文件夹。
   - 也可直接在输入框粘贴本地绝对路径（如 `D:\blog\myblog`）。

   **B. Docker 运行 — 无法直接浏览本机磁盘**
   - **项目卷**：浏览容器内 `/projects`。推荐在 `docker-compose.yml` 中把宿主机博客目录挂载进来（如 `- D:/blogs/myblog:/projects/myblog`），然后在「项目卷」里选择——这是 Docker 下最接近"选本地目录"的方式，且改代码即时生效。
   - **上传本地项目**：点方块选择你电脑上的项目文件夹，浏览器逐文件上传到项目卷（自动跳过 `node_modules` / `.git` 等大目录），完成后自动填入项目目录。适合一次性、项目不大的场景。
   - **本地磁盘**标签在 Docker 下点击会给出明确提示：容器看不到宿主机磁盘，请改用挂载或上传。

   > 为什么 Docker 下不能像软件版那样选目录？软件版运行在你电脑上，能读本地磁盘；Docker 服务端运行在隔离容器内，只能看到容器文件系统。同时浏览器安全模型也禁止网页读取本地绝对路径。这是两层硬限制，因此 Docker 下只能通过**挂载**或**上传**把本地项目送入容器。
2. 填写 SSH 连接信息（密码或粘贴私钥内容）；
3. 填写远程目录与部署选项；
4. 先「测试连接」，确认成功后再「构建并上传」；
5. 日志与进度实时显示，可随时「停止」。

## 配置说明

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `APP_PASSWORD` | 空 | 访问密码，留空不启用认证；建议设置 |
| `PROJECTS_ROOT` | `/projects` | 容器内项目根目录 |
| `DATA_DIR` | `/app/data` | 配置与增量基线目录 |
| `TZ` | `Asia/Shanghai` | 时区 |

## 数据持久化

| 宿主机路径 | 容器路径 | 内容 |
|---|---|---|
| `./data/config.json` | `/app/data/config.json` | 配置（未勾选记住凭据时密码/私钥不落盘） |
| `./data/state.json` | `/app/data/state.json` | 增量上传哈希基线 |
| `./projects` | `/projects` | 博客项目源码 |

## 安全提示

- 建议设置 `APP_PASSWORD`，避免部署接口暴露在公网；
- 「记住凭据」会把密码与私钥明文写入 `data/config.json`，请控制该目录权限；
- 容器使用 `AutoAddPolicy` 接受远端主机密钥，适用于可信内网环境。
