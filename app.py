# -*- coding: utf-8 -*-
"""博客构建部署助手 · Web 版

Flask + SSE 实时日志，复用 deploy_engine 的核心逻辑。
"""
from __future__ import annotations

import json
import os
import queue
import re
import threading
import time
from datetime import datetime

from flask import Flask, Response, jsonify, render_template, request, stream_with_context
from waitress import serve

from deploy_engine import Cancelled, DeployEngine

app = Flask(__name__)

# ---------------------------------------------------------------------------
# 路径与配置
# ---------------------------------------------------------------------------
DATA_DIR = os.environ.get("DATA_DIR", "/app/data")
WORK_DIR = os.environ.get("WORK_DIR", "/app/work")
PROJECTS_ROOT = os.environ.get("PROJECTS_ROOT", "/projects")
CONFIG_FILE = os.path.join(DATA_DIR, "config.json")
STATE_FILE = os.path.join(DATA_DIR, "state.json")
APP_PASSWORD = os.environ.get("APP_PASSWORD", "")


def _detect_container():
    """识别服务是否运行在 Docker 容器内。"""
    if os.path.exists("/.dockerenv"):
        return True
    try:
        with open("/proc/1/cgroup", "r", encoding="utf-8", errors="ignore") as fh:
            text = fh.read()
        return "docker" in text or "kubepods" in text
    except OSError:
        return False


IN_CONTAINER = _detect_container()

os.makedirs(DATA_DIR, exist_ok=True)
os.makedirs(WORK_DIR, exist_ok=True)
os.makedirs(PROJECTS_ROOT, exist_ok=True)

DEFAULTS = {
    "project_dir": "",
    "build_cmd": "pnpm build",
    "out_dir": "docs/.vitepress/dist",
    "clean_out": True,
    "host": "",
    "port": "22",
    "username": "root",
    "auth": "password",
    "password": "",
    "remember": False,
    "key_path": "",
    "key_text": "",
    "passphrase": "",
    "remote_dir": "/www/wwwroot/blog",
    "backup": True,
    "delete_remote": True,
    "post_cmd": "",
    "timeout": "10",
    "incremental": True,
}


def load_config():
    cfg = dict(DEFAULTS)
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            saved = json.load(f)
        if isinstance(saved, dict):
            for k, v in saved.items():
                if k in cfg:
                    cfg[k] = v
    except (OSError, ValueError):
        pass
    return cfg


def save_config(cfg):
    data = dict(cfg)
    if not data.get("remember"):
        data["password"] = ""
        data["key_text"] = ""
        data["passphrase"] = ""
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("files"), dict):
            return data
    except (OSError, ValueError):
        pass
    return {}


def save_state(remote, files_hash):
    data = {
        "remote": remote,
        "updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "files": files_hash,
    }
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


TASK_LABELS = {"test": "连接测试", "build": "仅构建", "deploy": "构建并上传"}


# ---------------------------------------------------------------------------
# 任务管理
# ---------------------------------------------------------------------------
class TaskManager:
    def __init__(self):
        self.lock = threading.Lock()
        self.q = queue.Queue()
        self.busy = False
        self.kind = ""
        self.engine = None
        self.thread = None
        self.started_at = None

    def log(self, message, level="INFO"):
        self.q.put({"type": "log", "message": str(message), "level": level,
                    "time": datetime.now().strftime("%H:%M:%S")})

    def progress(self, value, text=""):
        self.q.put({"type": "progress", "value": value, "text": text})

    def _worker(self, kind, cfg):
        engine = DeployEngine(
            log_cb=lambda msg, lvl: self.log(msg, lvl),
            progress_cb=lambda val, txt: self.progress(val, txt),
            cancel_event=threading.Event(),
        )
        self.engine = engine
        success = False
        try:
            if kind == "test":
                engine.test_connection(cfg)
                self.progress(100, "连接测试完成")
            elif kind == "build":
                engine.build(cfg)
                self.progress(100, "构建完成")
            else:
                engine.deploy(cfg, load_state(), save_state)
            success = True
        except Cancelled:
            self.log("任务已取消", "WARN")
        except Exception as exc:  # noqa: BLE001
            self.log("错误：" + str(exc), "ERROR")
        finally:
            self.q.put({"type": "done", "success": success})
            with self.lock:
                self.busy = False
                self.engine = None

    def start(self, kind, cfg):
        with self.lock:
            if self.busy:
                return False
            self.busy = True
            self.kind = kind
            self.started_at = datetime.now().strftime("%H:%M:%S")
            # 清空遗留消息
            while True:
                try:
                    self.q.get_nowait()
                except queue.Empty:
                    break
        self.thread = threading.Thread(target=self._worker, args=(kind, cfg), daemon=True)
        self.thread.start()
        return True

    def cancel(self):
        engine = self.engine
        if engine is None:
            return False
        engine.cancel()
        return True


tasks = TaskManager()


# ---------------------------------------------------------------------------
# 认证（可选）
# ---------------------------------------------------------------------------
@app.before_request
def check_auth():
    if not APP_PASSWORD:
        return None
    # 静态页面与登录接口放行
    if request.path in ("/api/login", "/login"):
        return None
    auth = request.authorization
    if auth and auth.password == APP_PASSWORD:
        return None
    if request.path.startswith("/api/"):
        return jsonify(ok=False, error="需要认证"), 401
    return Response("需要认证", 401,
                    {"WWW-Authenticate": 'Basic realm="Blog Deploy"'})


# ---------------------------------------------------------------------------
# 路由
# ---------------------------------------------------------------------------
@app.route("/")
def index():
    return render_template("index.html", projects_root=PROJECTS_ROOT,
                           in_container=IN_CONTAINER)


@app.route("/api/health")
def health():
    return jsonify(ok=True, service="blog-deploy")


@app.route("/api/config")
def api_get_config():
    return jsonify(ok=True, config=load_config())


@app.route("/api/config", methods=["POST"])
def api_save_config():
    data = request.get_json(silent=True) or {}
    try:
        save_config(data)
        return jsonify(ok=True)
    except OSError as exc:
        return jsonify(ok=False, error=str(exc)), 500


@app.route("/api/tasks", methods=["POST"])
def api_start_task():
    data = request.get_json(silent=True) or {}
    kind = data.get("kind", "deploy")
    if kind not in TASK_LABELS:
        return jsonify(ok=False, error="未知任务类型"), 400
    cfg = data.get("config") or load_config()
    if kind in ("test", "deploy") and not (cfg.get("host") or "").strip():
        return jsonify(ok=False, error="请先填写主机地址"), 400
    if not tasks.start(kind, cfg):
        return jsonify(ok=False, error="已有任务运行中"), 409
    return jsonify(ok=True, label=TASK_LABELS[kind])


@app.route("/api/tasks/cancel", methods=["POST"])
def api_cancel_task():
    return jsonify(ok=tasks.cancel())


@app.route("/api/status")
def api_status():
    return jsonify(busy=tasks.busy, kind=tasks.kind, started=tasks.started_at)


@app.route("/api/events")
def api_events():
    """SSE 实时推送日志、进度与任务状态。"""
    def gen():
        yield "data: " + json.dumps({"type": "connected"}, ensure_ascii=False) + "\n\n"
        last_beat = time.monotonic()
        while True:
            try:
                item = tasks.q.get(timeout=1.0)
                yield "data: " + json.dumps(item, ensure_ascii=False) + "\n\n"
                last_beat = time.monotonic()
            except queue.Empty:
                if time.monotonic() - last_beat > 15:
                    yield ": keepalive\n\n"
                    last_beat = time.monotonic()
    # 注意：不能设置 Connection 头，waitress 会按 PEP 3333 拒绝 hop-by-hop 头
    return Response(stream_with_context(gen()), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache",
                             "X-Accel-Buffering": "no"})


def _windows_drives():
    """返回本机可用盘符根路径列表（仅 Windows 有意义）。"""
    drives = []
    try:
        import ctypes
        mask = ctypes.windll.kernel32.GetLogicalDrives()
        for i in range(26):
            if mask & (1 << i):
                drives.append(chr(ord("A") + i) + ":\\")
    except Exception:
        for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
            p = letter + ":\\"
            if os.path.isdir(p):
                drives.append(p)
    return drives


@app.route("/api/upload", methods=["POST"])
def api_upload():
    """把浏览器所选本地文件夹上传到项目卷。

    前端用 <input webkitdirectory> 选择本地目录，逐个文件带 relative path 上传，
    服务端按相对路径还原到 PROJECTS_ROOT/<folder>/ 下，避免路径穿越。
    """
    folder = (request.form.get("folder") or "").strip()
    rel = (request.form.get("rel") or "").strip()
    if not folder or not rel:
        return jsonify(ok=False, error="缺少文件夹或相对路径"), 400

    # 文件夹名只允许安全字符，防止 ../ 与绝对路径注入
    if not re.fullmatch(r"[A-Za-z0-9_\-\u4e00-\u9fff]+", folder):
        return jsonify(ok=False, error="文件夹名含非法字符"), 400

    base = os.path.realpath(PROJECTS_ROOT)
    # rel 形如 "package.json" 或 "docs/.vitepress/config.mts"，逐段严格校验
    raw_parts = rel.replace("\\", "/").split("/")
    if (any(p in ("", ".", "..") for p in raw_parts)
            or rel.startswith("/") or re.match(r"^[A-Za-z]:", rel)):
        return jsonify(ok=False, error="相对路径含非法段"), 400
    parts = raw_parts
    if not parts:
        return jsonify(ok=False, error="相对路径无效"), 400
    dest_dir = os.path.realpath(os.path.join(base, folder))
    dest = os.path.realpath(os.path.join(dest_dir, *parts))
    if dest != dest_dir and not dest.startswith(dest_dir + os.sep):
        return jsonify(ok=False, error="路径超出允许范围"), 403

    f = request.files.get("file")
    if f is None or not f.filename:
        return jsonify(ok=False, error="缺少文件内容"), 400
    try:
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        f.save(dest)
    except OSError as exc:
        return jsonify(ok=False, error=str(exc)), 500
    return jsonify(ok=True, path=dest)


@app.route("/api/browse")
def api_browse():
    """浏览目录。

    scope=projects（默认）：限定在项目卷 PROJECTS_ROOT 之内，防目录穿越。
    scope=local：浏览运行服务的那台机器上的本地文件系统（Windows 从盘符开始，Linux 从 / 开始）。
    """
    scope = request.args.get("scope", "projects")
    rel = request.args.get("path", "")

    if scope == "local":
        # 容器内无法看到宿主机磁盘，明确告知用户，避免误以为在选本机目录
        if IN_CONTAINER:
            return jsonify(ok=False, error="服务运行在 Docker 容器内，看不到本机磁盘。"
                           "请在 docker-compose 中把宿主机目录挂载到 /projects，"
                           "再用「项目卷」选择；或改用「上传本地项目」。"), 403
        # 本地磁盘模式：Windows 顶层先列出盘符
        if os.name == "nt" and not rel:
            drives = _windows_drives()
            return jsonify(ok=True, current="", current_display="此电脑（选择磁盘）",
                           parent=None, is_root=True, scope=scope,
                           dirs=[{"name": d.rstrip("\\"), "path": d} for d in drives],
                           file_count=0, markers={})
        default_root = os.path.expanduser("~") if os.name == "nt" else "/"
        target = os.path.realpath(rel or default_root)
        base = None
    else:
        # 项目卷模式（原有行为）：限定在 PROJECTS_ROOT 内
        base = os.path.realpath(PROJECTS_ROOT)
        target = os.path.realpath(os.path.join(base, rel)) if rel else base
        if target != base and not target.startswith(base + os.sep):
            return jsonify(ok=False, error="路径超出允许范围"), 403

    if not os.path.isdir(target):
        return jsonify(ok=False, error="目录不存在"), 404

    dirs = []
    files = []
    try:
        for name in sorted(os.listdir(target)):
            full = os.path.join(target, name)
            if os.path.isdir(full):
                dirs.append({"name": name, "path": full})
            else:
                files.append(name)
    except OSError as exc:
        return jsonify(ok=False, error=str(exc)), 500

    # 计算上级：项目卷模式用真实路径；本地模式 Windows 盘符根返回 __ROOT__ 表示回到盘符列表
    if base:
        parent = os.path.realpath(os.path.dirname(target)) if target != base else None
    else:
        p = os.path.realpath(os.path.dirname(target))
        if os.name == "nt":
            is_drive_root = len(target) == 3 and target[1] == ":"
            parent = "__ROOT__" if is_drive_root else (p if p != target else None)
        else:
            parent = None if p == target else p

    # 识别 VitePress 项目特征
    markers = {"has_package": os.path.isfile(os.path.join(target, "package.json")),
               "has_vitepress": os.path.isdir(os.path.join(target, "docs", ".vitepress"))}
    return jsonify(ok=True, current=target, current_display=target, parent=parent,
                   dirs=dirs, file_count=len(files), markers=markers, scope=scope)


if __name__ == "__main__":
    serve(app, host="0.0.0.0", port=8080, threads=8)
