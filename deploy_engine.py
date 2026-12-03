# -*- coding: utf-8 -*-
"""部署引擎（无 GUI 依赖）

从桌面版提取的核心逻辑：构建 / SSH 连接 / 增量上传 / 备份清空。
通过回调把日志与进度推送给上层（Flask SSE），通过 Event 支持取消。
"""
from __future__ import annotations

import datetime
import hashlib
import locale
import os
import shlex
import shutil
import signal
import stat
import subprocess
import threading
import time

import paramiko
from paramiko import RSAKey, Ed25519Key, ECDSAKey


class Cancelled(Exception):
    """用户主动取消任务。"""


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------
def file_sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def decode_output(data):
    if isinstance(data, str):
        return data
    for enc in ("utf-8", "gbk", locale.getpreferredencoding(False)):
        try:
            return data.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", "replace")


def human_size(num):
    for unit in ("B", "KB", "MB", "GB"):
        if num < 1024:
            return f"{num:.1f}{unit}" if unit != "B" else f"{num}B"
        num /= 1024
    return f"{num:.1f}TB"


def resolve_out_dir(cfg):
    out = (cfg.get("out_dir") or "").strip()
    if not out:
        raise RuntimeError("输出目录不能为空")
    return out if os.path.isabs(out) else os.path.join(cfg["project_dir"], out)


def load_private_key(path, passphrase):
    """自动识别 Ed25519 / RSA / ECDSA 私钥格式。"""
    errors = []
    for cls in (Ed25519Key, RSAKey, ECDSAKey):
        try:
            return cls.from_private_key_file(path, password=passphrase or None)
        except Exception as exc:  # noqa: BLE001 - 逐个尝试密钥类型
            errors.append(f"{cls.__name__}: {exc}")
    raise RuntimeError("私钥加载失败（格式错误或口令不正确）：" + errors[0])


# ---------------------------------------------------------------------------
# 部署引擎
# ---------------------------------------------------------------------------
class DeployEngine:
    def __init__(self, log_cb=None, progress_cb=None, cancel_event=None):
        """log_cb(message, level) / progress_cb(value, text) / cancel_event: threading.Event"""
        self.log_cb = log_cb or (lambda msg, level: None)
        self.progress_cb = progress_cb or (lambda value, text: None)
        self.cancel_event = cancel_event or threading.Event()
        self.current_proc = None

    # ---- 回调与取消 ----
    def log(self, message, level="INFO"):
        self.log_cb(str(message), level)

    def progress(self, value, text=""):
        self.progress_cb(value, text)

    def check_cancel(self):
        if self.cancel_event.is_set():
            raise Cancelled()

    @staticmethod
    def _kill_proc(proc):
        try:
            if proc.poll() is not None:
                return
            if os.name == "nt":
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            else:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except OSError:
                    proc.terminate()
        except OSError:
            pass

    def cancel(self):
        self.cancel_event.set()
        if self.current_proc is not None:
            self._kill_proc(self.current_proc)

    # ---- 构建 ----
    def build(self, cfg):
        project = cfg["project_dir"]
        out = resolve_out_dir(cfg)

        if cfg.get("clean_out") and os.path.isdir(out):
            real_out, real_project = os.path.realpath(out), os.path.realpath(project)
            if real_out == real_project or not real_out.startswith(real_project + os.sep):
                raise RuntimeError("输出目录不在项目目录内，出于安全考虑拒绝清理：" + out)
            self.log("清理输出目录：" + out, "DIM")
            shutil.rmtree(out)

        cmd = (cfg.get("build_cmd") or "").strip()
        if not cmd:
            raise RuntimeError("构建命令不能为空")
        if not os.path.isdir(project):
            raise RuntimeError("项目目录不存在：" + project)

        self.log("执行构建：" + cmd, "CMD")
        self.log("工作目录：" + project, "DIM")
        if "vitepress" in cmd.lower() and shutil.which("git") is None:
            self.log("警告：未找到 git，VitePress 的 lastUpdated 可能构建失败", "WARN")

        t0 = time.monotonic()
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if os.name == "nt" else 0
        # Linux 容器内用 start_new_session 建立新进程组，便于整组终止
        popen_kwargs = dict(
            cwd=project, shell=True,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            bufsize=0,
        )
        if os.name == "nt":
            popen_kwargs["creationflags"] = flags
        else:
            popen_kwargs["start_new_session"] = True
        proc = subprocess.Popen(cmd, **popen_kwargs)
        self.current_proc = proc
        assert proc.stdout is not None
        for raw in iter(proc.stdout.readline, b""):
            self.check_cancel()
            line = decode_output(raw).rstrip("\r\n")
            if line.strip():
                self.log(line, "INFO")
        rc = proc.wait()
        self.current_proc = None
        self.check_cancel()
        if rc != 0:
            raise RuntimeError(f"构建失败（退出码 {rc}），请查看上方日志")
        if not os.path.isdir(out):
            raise RuntimeError("构建完成但未找到输出目录：" + out)
        count = sum(len(files) for _, _, files in os.walk(out))
        self.log(f"构建完成：{count} 个文件，耗时 {time.monotonic() - t0:.1f}s", "OK")
        self.progress(40, "构建完成，准备上传")

    # ---- SSH ----
    def _connect(self, cfg):
        host = (cfg.get("host") or "").strip()
        try:
            port = int(cfg.get("port") or 22)
        except (ValueError, TypeError) as exc:
            raise RuntimeError("端口必须是数字") from exc
        try:
            timeout = float(cfg.get("timeout") or 10)
        except (ValueError, TypeError) as exc:
            raise RuntimeError("超时必须是数字") from exc
        user = (cfg.get("username") or "").strip() or "root"
        self.log(f"正在连接 {user}@{host}:{port} …", "DIM")

        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        kwargs = dict(hostname=host, port=port, username=user, timeout=timeout,
                      allow_agent=False, look_for_keys=False, banner_timeout=20)
        if cfg.get("auth") == "key":
            key_path = (cfg.get("key_path") or "").strip()
            key_text = (cfg.get("key_text") or "").strip()
            if key_text:
                # Web 版：用户直接粘贴私钥内容，写入容器临时文件
                tmp = os.path.join("/app/work", f"key_{threading.get_ident()}.pem")
                os.makedirs(os.path.dirname(tmp), exist_ok=True)
                with open(tmp, "w", encoding="utf-8") as f:
                    f.write(key_text if key_text.endswith("\n") else key_text + "\n")
                os.chmod(tmp, 0o600)
                key_path = tmp
                self.log("使用粘贴的私钥内容认证", "DIM")
            else:
                self.log("使用私钥认证：" + key_path, "DIM")
            if not key_path:
                raise RuntimeError("请选择私钥文件或粘贴私钥内容")
            kwargs["pkey"] = load_private_key(key_path, cfg.get("passphrase"))
        else:
            kwargs["password"] = cfg.get("password")

        t0 = time.monotonic()
        try:
            client.connect(**kwargs)
        except Exception as exc:  # noqa: BLE001
            client.close()
            raise RuntimeError(f"SSH 连接失败：{exc}") from exc
        cost = int((time.monotonic() - t0) * 1000)
        self.log(f"SSH 握手成功，耗时 {cost} ms", "OK")
        return client

    def test_connection(self, cfg):
        client = self._connect(cfg)
        try:
            chan = client.get_transport().open_session()
            chan.settimeout(10)
            chan.exec_command("echo __BLOG_DEPLOY_OK__; whoami; uname -sm 2>/dev/null || ver")
            out = b""
            while True:
                while chan.recv_ready():
                    out += chan.recv(65536)
                if chan.exit_status_ready() and not chan.recv_ready():
                    break
                self.check_cancel()
                time.sleep(0.02)
            chan.close()
            text = out.decode("utf-8", "replace").strip()
            if "__BLOG_DEPLOY_OK__" not in text:
                raise RuntimeError("远端返回异常：" + (text or "<空>"))
            info = text.replace("__BLOG_DEPLOY_OK__", "").strip().replace("\n", " | ")
            self.log("连接测试成功，远端信息：" + info, "OK")
        finally:
            client.close()

    @staticmethod
    def _exec(client, cmd, timeout=30):
        _, out, err = client.exec_command(cmd, timeout=timeout)
        stdout = out.read().decode("utf-8", "replace")
        stderr = err.read().decode("utf-8", "replace")
        rc = out.channel.recv_exit_status()
        return rc, stdout.strip(), stderr.strip()

    # ---- 上传 ----
    def upload(self, cfg, out_dir, state, save_state_cb):
        files = []
        total_bytes = 0
        hashes = {}
        for root, dirs, names in os.walk(out_dir):
            dirs.sort()
            names.sort()
            for name in names:
                full = os.path.join(root, name)
                rel = os.path.relpath(full, out_dir).replace("\\", "/")
                files.append((full, rel))
                hashes[rel] = file_sha256(full)
                total_bytes += os.path.getsize(full)
        if not files:
            raise RuntimeError("输出目录为空：" + out_dir)

        remote = (cfg.get("remote_dir") or "").strip().rstrip("/")
        if not remote or remote == "/":
            raise RuntimeError("请指定具体的远程目录，不能是根目录 /")
        q = shlex.quote

        incremental = bool(cfg.get("incremental"))
        same_target = state.get("remote") == remote
        full_sync = (not incremental) or (incremental and not same_target)
        to_delete = []
        if incremental and same_target:
            prev = state.get("files", {})
            to_upload = [(full, rel) for full, rel in files
                         if rel not in prev or prev[rel] != hashes[rel]]
            to_delete = [rel for rel in prev if rel not in hashes]
            skipped = len(files) - len(to_upload)
            self.log(f"增量对比：新增/修改 {len(to_upload)}，本地已删 {len(to_delete)}，未变跳过 {skipped}", "INFO")
            if cfg.get("backup") or cfg.get("delete_remote"):
                self.log("增量模式已自动忽略「备份远端」「清空远端」，避免误删未变动文件", "WARN")
        else:
            to_upload = list(files)
            if incremental:
                self.log("首次增量上传（或远端目录已变更），本次全量上传并建立基线", "INFO")
                if cfg.get("backup") or cfg.get("delete_remote"):
                    self.log("本次为全量同步，「备份远端」「清空远端」设置将生效", "INFO")

        upload_bytes = sum(os.path.getsize(full) for full, _ in to_upload)
        self.log(f"待上传：{len(to_upload)} 个文件，共 {human_size(upload_bytes)}", "INFO")

        client = self._connect(cfg)
        sftp = None
        try:
            self.log("准备远程目录：" + remote, "DIM")
            rc, _, err = self._exec(client, f"mkdir -p {q(remote)}")
            if rc != 0:
                raise RuntimeError("创建远程目录失败：" + err)

            if cfg.get("backup") and full_sync:
                stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
                backup = remote + "_bak_" + stamp
                self.log("备份远端目录 → " + backup, "DIM")
                cmd = f'if [ -d {q(remote)} ]; then mv {q(remote)} {q(backup)}; fi && mkdir -p {q(remote)}'
                rc, _, err = self._exec(client, cmd)
                if rc != 0:
                    raise RuntimeError("备份失败：" + err)

            sftp = client.open_sftp()
            if cfg.get("delete_remote") and full_sync:
                self.log("清空远端旧文件…", "DIM")
                self._clear_remote(sftp, remote)

            if to_delete:
                self.log("删除远端多余文件：" + str(len(to_delete)), "DIM")
            for rel in to_delete:
                self.check_cancel()
                try:
                    sftp.remove(remote + "/" + rel)
                    self.log("删除 " + rel, "DIM")
                except IOError:
                    pass

            total = len(to_upload)
            for index, (full, rel) in enumerate(to_upload, 1):
                self.check_cancel()
                self._ensure_remote_dir(sftp, remote, rel)
                sftp.put(full, remote + "/" + rel)
                self.log(f"[{index}/{total}] {rel}", "UP")
                if total:
                    self.progress(round(40 + index / total * 60, 1), f"{index}/{total} 文件")

            post = (cfg.get("post_cmd") or "").strip()
            if post:
                self.log("执行上传后命令：" + post, "CMD")
                rc, stdout, stderr = self._exec(client, post, timeout=60)
                if stdout:
                    self.log(stdout, "INFO")
                if rc != 0:
                    self.log("命令返回非零状态码：" + stderr, "WARN")

            try:
                save_state_cb(remote, hashes)
            except RuntimeError as exc:
                self.log("基线保存失败（文件已上传成功）：" + str(exc), "WARN")
            mode = "增量" if incremental else "全量"
            self.log(f"上传完成（{mode}）：{total} 个文件，{human_size(upload_bytes)} → {remote}", "OK")
        finally:
            if sftp is not None:
                sftp.close()
            client.close()

    def _clear_remote(self, sftp, path):
        for attr in sftp.listdir_attr(path):
            self.check_cancel()
            child = path + "/" + attr.filename
            if stat.S_ISDIR(attr.st_mode):
                self._clear_remote(sftp, child)
                sftp.rmdir(child)
            else:
                sftp.remove(child)

    @staticmethod
    def _ensure_remote_dir(sftp, base, rel):
        current = base
        for part in rel.split("/")[:-1]:
            current += "/" + part
            try:
                info = sftp.stat(current)
                if not stat.S_ISDIR(info.st_mode):
                    raise RuntimeError("远程路径不是目录：" + current)
            except IOError:
                sftp.mkdir(current)

    # ---- 组合任务 ----
    def deploy(self, cfg, state, save_state_cb):
        self.build(cfg)
        out = resolve_out_dir(cfg)
        self.upload(cfg, out, state, save_state_cb)
        self.progress(100, "部署完成")
