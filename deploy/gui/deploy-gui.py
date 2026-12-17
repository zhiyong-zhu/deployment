#!/usr/bin/env python3
"""CICT 运维控制台（Web UI，部署向导的常驻升级版）。

单文件、仅依赖 Python 3 标准库（Ubuntu 24.04 自带 python3，离线可用）。
- 部署：浏览器中编辑配置/密码 → 调用 install.sh 完成安装/升级（引擎逻辑不复制）
- 运维：概览/改配置一键应用（docker compose up -d）/服务独立启停重启/前后端独立升级/看日志
- 数据：分别导出/导入 MariaDB、Redis 持久化、RabbitMQ 持久化、RustFS 桶 pike
- 自身：由 install.sh 安装为 systemd 服务 cict-ops 常驻；支持上传新版 .run 在线自更新
- 安全：只绑定 127.0.0.1:8788（远程走 SSH 隧道）；GUI/console.env 中的 SERVER_TOKEN
  作为访问令牌（X-Token 头或 ?token=），未配置时退化为无鉴权并打警告（仅限一次性向导场景）

用法:
  systemd 常驻: systemctl start cict-ops   （install.sh 已自动安装）
  手动在线模式（仓库 deploy/gui/）: sudo python3 deploy-gui.py
  手动离线模式（bundle 解压目录内）: sudo python3 deploy-gui.py
  然后浏览器访问 http://127.0.0.1:8788
"""
import importlib.util
import hashlib
import hmac
import http.client
import io
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import tarfile
import tempfile
import threading
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

import remote_install

PORT = 8788
SCRIPT_DIR = Path(__file__).resolve().parent
GITHUB_REPO = "zhiyong-zhu/deployment"
# 上传体大小上限（字节）：后端 JAR 2GB / 前端 zip 1GB / 控制台更新包 200MB / 数据导入 32GB
MAX_UPLOAD = {"backend": 2 << 30, "frontend": 1 << 30, "update": 200 << 20, "data": 32 << 30}

# ===== 模式与路径定位 =====
if (SCRIPT_DIR / "manifest.sha256").is_file():
    MODE = "offline"                       # bundle 根目录
    SRC = SCRIPT_DIR / "project"
    INSTALL_SH = SCRIPT_DIR / "install.sh"
    BUNDLE_TAG = (SCRIPT_DIR / "bundle-tag").read_text().strip() if (SCRIPT_DIR / "bundle-tag").is_file() else ""
    CONSOLE_VERSION_FILE = SCRIPT_DIR / "VERSION"
elif ((SCRIPT_DIR.parent) / "docker-compose.yml").is_file():
    MODE = "online"                        # 仓库 deploy/gui/ 或 /data/app/cict-ops/gui/
    SRC = SCRIPT_DIR.parent
    INSTALL_SH = SCRIPT_DIR.parent / "bundle" / "install.sh"
    BUNDLE_TAG = ""
    CONSOLE_VERSION_FILE = SCRIPT_DIR / "VERSION"
else:
    raise SystemExit("请在离线安装包目录、运维台目录或仓库 deploy/gui/ 下运行本程序")

CONSOLE_VERSION = CONSOLE_VERSION_FILE.read_text().strip() if CONSOLE_VERSION_FILE.is_file() else "dev"
# 访问令牌：GUI/console.env（install.sh 生成并保留）；缺失时无鉴权（临时向导可接受，常驻服务必须配）
SERVER_TOKEN = ""
_console_env = SCRIPT_DIR / "console.env"
if _console_env.is_file():
    try:
        for line in _console_env.read_text(encoding="utf-8").splitlines():
            m = re.match(r"^SERVER_TOKEN=(.+)$", line.strip())
            if m:
                SERVER_TOKEN = m.group(1).strip()
    except OSError:
        pass

DEFAULT_TARGET_BASE = "/data/app/cict-docker"
# install.sh 安装成功后会把部署路径记录到该文件（与命令行共用，升级/GUI 默认沿用上次路径）
STATE_FILE = Path("/etc/cict-docker/deploy.env")


def recorded_target():
    """读取 install.sh 记录的上次部署路径；目录里仍有部署文件才返回，否则回退默认值。"""
    try:
        for line in STATE_FILE.read_text(encoding="utf-8").splitlines():
            m = re.match(r"^TARGET_DIR=(.+)$", line.strip())
            if m:
                path = m.group(1).strip()
                if path.startswith("/") and (Path(path) / "docker-compose.yml").is_file():
                    return path
                return None
    except OSError:
        pass
    return None


def current_target(override=None):
    """每次请求实时解析目标目录（常驻进程不能只在 import 时算一次）。"""
    if override and override.startswith("/"):
        return override
    return recorded_target() or DEFAULT_TARGET_BASE


def read_state(key):
    try:
        for line in STATE_FILE.read_text(encoding="utf-8").splitlines():
            m = re.match(rf"^{re.escape(key)}=(.*)$", line.strip())
            if m:
                return m.group(1).strip()
    except OSError:
        pass
    return ""


def server_ip():
    try:
        out = subprocess.run(["hostname", "-I"], capture_output=True, text=True, timeout=5)
        return (out.stdout.strip().split() or [""])[0]
    except Exception:  # noqa: BLE001
        return ""


# 可编辑的配置文件（相对路径 → 界面标签）。读写的都是「部署目录」的副本——
# 这些文件要么是 bind mount（application.properties），要么 up -d 时同步进容器
EDITABLE_FILES = {
    "docker-compose.yml": "docker-compose.yml（服务编排）",
    "nginx/nginx.conf": "nginx.conf（Nginx 主配置）",
    "nginx/conf.d/cict.conf": "cict.conf（站点与 API 代理）",
    "mariadb/server.cnf": "server.cnf（MariaDB 调优）",
    "cict/application.properties": "application.properties（Spring Boot 后端）",
}
SECRET_KEYS = {
    "MARIADB_ROOT_PASSWORD", "MARIADB_PASSWORD", "REDIS_PASSWORD",
    "RABBITMQ_DEFAULT_PASS", "RABBITMQ_ADMIN_PASSWORD",
    "RUSTFS_ACCESS_KEY", "RUSTFS_SECRET_KEY",
}
FIELD_LABELS = {
    "MARIADB_ROOT_PASSWORD": "MariaDB root 密码",
    "MARIADB_DATABASE": "数据库名",
    "MARIADB_USER": "数据库用户",
    "MARIADB_PASSWORD": "数据库用户密码",
    "REDIS_PASSWORD": "Redis 密码",
    "RABBITMQ_DEFAULT_USER": "RabbitMQ 应用账号",
    "RABBITMQ_DEFAULT_PASS": "RabbitMQ 应用密码",
    "RABBITMQ_ADMIN_PASSWORD": "RabbitMQ 管理密码",
    "RUSTFS_ACCESS_KEY": "RustFS AccessKey",
    "RUSTFS_SECRET_KEY": "RustFS SecretKey",
    "JAVA_TOOL_OPTIONS": "JVM 参数",
    "CICT_TZ": "容器时区",
    "CICT_PUBLIC_S3_ENDPOINT": "S3 对外地址（预签 URL 用）",
    "COMPOSE_PROFILES": "本机组件（mariadb,rustfs,rabbitmq,app）",
    "CICT_DB_HOST": "数据库主机（本机填 mariadb，跨机填 IP）",
    "CICT_DB_PORT": "数据库端口（服务名时填 3306）",
    "CICT_MQ_HOST": "RabbitMQ 主机（本机填 rabbitmq，跨机填 IP）",
    "CICT_MQ_PORT": "RabbitMQ 端口（服务名时填 5672）",
    "CICT_RUSTFS_UPSTREAM": "Nginx /pike/ 上游",
    "NGINX_PORT": "Nginx 对外端口",
    "CICT_PORT": "后端 API 直连端口",
    "MARIADB_PORT": "MariaDB 直连端口",
    "ADMIN_BIND_ADDRESS": "RabbitMQ 管理端口绑定地址",
    "RABBITMQ_BIND_ADDRESS": "RabbitMQ AMQP 绑定地址",
    "RABBITMQ_PORT": "RabbitMQ AMQP 端口",
    "RABBITMQ_MGMT_PORT": "RabbitMQ 管理端口",
    "RUSTFS_BIND_ADDRESS": "RustFS 端口绑定地址",
    "RUSTFS_PORT": "RustFS S3 端口",
    "RUSTFS_CONSOLE_PORT": "RustFS 控制台端口",
    "CICT_IMAGE_TAG": "后端镜像版本",
}
# 保存 .env 前的取值校验（key → (说明, 校验函数)）：把线上踩过的坑在表单层拦住
ENV_VALIDATORS = {
    "CICT_PUBLIC_S3_ENDPOINT": (
        "必须以 http:// 或 https:// 开头，或留空（留空回落容器内地址）",
        lambda v: v == "" or v.startswith("http://") or v.startswith("https://")),
    "ADMIN_BIND_ADDRESS": ("IP 地址或留空", lambda v: v == "" or re.match(r"^\d+\.\d+\.\d+\.\d+$|^[0-9a-fA-F:]+$", v)),
    "RUSTFS_BIND_ADDRESS": ("IP 地址或留空", lambda v: v == "" or re.match(r"^\d+\.\d+\.\d+\.\d+$|^[0-9a-fA-F:]+$", v)),
    "NGINX_PORT": ("1-65535 端口号", lambda v: v.isdigit() and 1 <= int(v) <= 65535),
    "CICT_PORT": ("1-65535 端口号", lambda v: v.isdigit() and 1 <= int(v) <= 65535),
    "MARIADB_PORT": ("1-65535 端口号", lambda v: v.isdigit() and 1 <= int(v) <= 65535),
    "RABBITMQ_MGMT_PORT": ("1-65535 端口号", lambda v: v.isdigit() and 1 <= int(v) <= 65535),
    "RUSTFS_PORT": ("1-65535 端口号", lambda v: v.isdigit() and 1 <= int(v) <= 65535),
    "RUSTFS_CONSOLE_PORT": ("1-65535 端口号", lambda v: v.isdigit() and 1 <= int(v) <= 65535),
    "COMPOSE_PROFILES": (
        "逗号分隔，只能是 mariadb、rustfs、rabbitmq、app，或留空表示四个全开",
        lambda v: valid_profiles(v)),
    "CICT_DB_HOST": ("IP 或 compose 服务名", lambda v: valid_host(v)),
    "CICT_MQ_HOST": ("IP 或 compose 服务名", lambda v: valid_host(v)),
    "CICT_DB_PORT": ("1-65535 端口号", lambda v: v.isdigit() and 1 <= int(v) <= 65535),
    "CICT_MQ_PORT": ("1-65535 端口号", lambda v: v.isdigit() and 1 <= int(v) <= 65535),
    "RABBITMQ_PORT": ("1-65535 端口号", lambda v: v.isdigit() and 1 <= int(v) <= 65535),
    "RABBITMQ_BIND_ADDRESS": ("IP 地址或留空", lambda v: v == "" or re.match(r"^\d+\.\d+\.\d+\.\d+$|^[0-9a-fA-F:]+$", v)),
    "CICT_RUSTFS_UPSTREAM": (
        "必须以 http:// 或 https:// 开头",
        lambda v: v.startswith("http://") or v.startswith("https://")),
}


ALL_PROFILES = ("mariadb", "rustfs", "rabbitmq", "app")
PROFILE_BY_SERVICE = {
    "mariadb": "mariadb", "redis": "app", "rabbitmq": "rabbitmq",
    "rustfs": "rustfs", "cict": "app", "nginx": "app",
}
PROFILE_BY_CONTAINER = {
    "cict-mariadb": "mariadb", "cict-redis": "app", "cict-rabbitmq": "rabbitmq",
    "cict-rustfs": "rustfs", "cict-app": "app", "cict-nginx": "app",
}
_HOST_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")
_RUSTFS_SET = re.compile(r"(?m)^(\s*set\s+\$rustfs_s3\s+)\S+;")


def valid_profiles(value):
    if value == "":
        return True
    parts = [part.strip() for part in value.split(",") if part.strip()]
    allowed = set(ALL_PROFILES)
    return bool(parts) and len(parts) == len(set(parts)) and all(part in allowed for part in parts)


def valid_host(value):
    return value == "" or bool(_HOST_RE.match(value))


def enabled_profile_set(raw):
    """空值按四个全开。不认识的名字留在集合里，对应服务不会被当成已启用。"""
    text = (raw or "").strip()
    if not text:
        return set(ALL_PROFILES)
    return {part.strip() for part in text.split(",") if part.strip()}


def profiles_of(target_dir):
    return enabled_profile_set(target_env(target_dir).get("COMPOSE_PROFILES", ""))


def profile_enabled(profiles, name):
    return name in profiles


def service_enabled(profiles, service):
    return PROFILE_BY_SERVICE.get(service, "") in profiles


def rustfs_upstream_value(env):
    value = (env.get("CICT_RUSTFS_UPSTREAM") or "").strip() or "http://rustfs:9000"
    if not (value.startswith("http://") or value.startswith("https://")) or any(ch.isspace() for ch in value):
        raise ValueError(value)
    return value


def apply_rustfs_upstream(target_dir):
    """把 cict.conf 里 /pike/ 的上游写成 .env 的 CICT_RUSTFS_UPSTREAM。"""
    path = Path(target_dir) / "nginx" / "conf.d" / "cict.conf"
    if not path.is_file():
        return False
    upstream = rustfs_upstream_value(target_env(target_dir))
    text = path.read_text(encoding="utf-8")
    updated = text.replace("__CICT_RUSTFS_UPSTREAM__", upstream)
    updated, _count = _RUSTFS_SET.subn(lambda match: match.group(1) + upstream + ";", updated, count=1)
    if updated != text:
        path.write_text(updated, encoding="utf-8")
        return True
    return False


def parse_env(text):
    out = {}
    for line in text.splitlines():
        m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", line)
        if m:
            out[m.group(1)] = m.group(2)
    return out


def render_env(template, values, tag):
    """按模板顺序生成 .env：payload 中的值优先，未填的密码现场随机，tag 占位符替换。"""
    lines = []
    for line in template.splitlines():
        m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", line)
        if m and m.group(1) in values and values[m.group(1)] != "":
            line = f"{m.group(1)}={values[m.group(1)]}"
        rm = re.search(r"__RANDOM_HEX_(\d+)__", line)
        if rm:
            line = re.sub(r"__RANDOM_HEX_\d+__", secrets.token_hex(int(rm.group(1))), line)
        line = line.replace("__CICT_IMAGE_TAG__", tag)
        lines.append(line)
    return "\n".join(lines) + "\n"


def target_env(target):
    """读部署目录 .env；不存在返回空 dict。"""
    path = Path(target) / ".env"
    return parse_env(path.read_text(encoding="utf-8")) if path.is_file() else {}


# ===== 长任务（安装/应用/升级/服务操作共用一套输出流） =====
class Job:
    def __init__(self):
        self.lock = threading.Lock()
        self.lines = deque(maxlen=5000)
        self.running = False
        self.exit_code = None
        self.cmd = ""

    def start(self, cmd, cwd=None, label="task"):
        """启动子任务并流式收集输出；cwd 缺省为 install.sh 所在目录。"""
        with self.lock:
            if self.running:
                return False
            self.running = True
            self.exit_code = None
            self.cmd = " ".join(cmd) if isinstance(cmd, list) else str(cmd)

        def run():
            try:
                proc = subprocess.Popen(
                    cmd, cwd=str(cwd or INSTALL_SH.parent), stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT, text=True, bufsize=1, errors="replace")
                for line in proc.stdout:
                    with self.lock:
                        self.lines.append(line.rstrip("\n"))
                code = proc.wait()
                with self.lock:
                    self.exit_code = code
                    self.lines.append(f"[deploy-gui] {label} 退出码: {code}")
            except Exception as exc:  # noqa: BLE001
                with self.lock:
                    self.exit_code = 127
                    self.lines.append(f"[deploy-gui] 启动失败: {exc}")
            finally:
                with self.lock:
                    self.running = False

        threading.Thread(target=run, daemon=True).start()
        return True

    def start_fn(self, label, fn):
        """在后台线程跑 fn(append)。fn 返回退出码。"""
        with self.lock:
            if self.running:
                return False
            self.running = True
            self.exit_code = None
            self.cmd = label

        def append(line):
            with self.lock:
                self.lines.append(str(line))

        def run():
            try:
                code = fn(append)
                with self.lock:
                    self.exit_code = 0 if code is None else int(code)
                    self.lines.append(f"[deploy-gui] {label} 退出码: {self.exit_code}")
            except Exception as exc:  # noqa: BLE001
                with self.lock:
                    self.exit_code = 1
                    self.lines.append(f"[deploy-gui] {label} 失败: {exc}")
            finally:
                with self.lock:
                    self.running = False

        threading.Thread(target=run, daemon=True).start()
        return True


JOB = Job()
# 数据导出/导入会停库或整目录替换，与 compose 变更互斥
DATA_LOCK = threading.Lock()
# 跨请求的界面回显状态（Handler 实例每连接新建，不能放 self）
UI_STATE = {"app_jar": "", "frontend": ""}


def http_status(url, timeout=5):
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception:
        return None


def port_open(port, host="127.0.0.1"):
    try:
        with socket.create_connection((host, port), timeout=3):
            return True
    except OSError:
        return False


CONTAINERS = [
    ("cict-mariadb", True), ("cict-redis", True), ("cict-rabbitmq", True),
    ("cict-rustfs", False), ("cict-app", False), ("cict-nginx", False),
]

# 服务清单：compose 服务名 → 容器名 → 界面标签（日志/启停操作只接受这里的服务名）
SERVICES = [
    ("mariadb", "cict-mariadb", "MariaDB"),
    ("redis", "cict-redis", "Redis"),
    ("rabbitmq", "cict-rabbitmq", "RabbitMQ"),
    ("rustfs", "cict-rustfs", "RustFS"),
    ("cict", "cict-app", "CICT 后端"),
    ("nginx", "cict-nginx", "Nginx"),
]
SERVICE_NAMES = {svc for svc, _, _ in SERVICES}

# 直装 systemd 单元。只检查本机已经装上的单元，没装的不算故障。
DIRECT_UNITS = (
    ("mariadb", "mariadb", "MariaDB", 3306),
    ("redis", "redis", "Redis", 6379),
    ("rabbitmq", "rabbitmq-server", "RabbitMQ", 5672),
    ("nginx", "nginx", "Nginx", 80),
    ("rustfs", "rustfs", "RustFS", 9000),
    ("cict", "cict", "CICT 后端", 9090),
)


def _systemctl_show(unit):
    try:
        proc = subprocess.run(
            ["systemctl", "show", unit, "--property=LoadState,ActiveState,UnitFileState"],
            capture_output=True, text=True, timeout=8)
    except (OSError, subprocess.SubprocessError):
        return {}
    out = {}
    for line in (proc.stdout or "").splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            out[key] = value.strip()
    return out


def direct_unit_loaded(unit):
    info = _systemctl_show(unit)
    load = info.get("LoadState", "")
    file_state = info.get("UnitFileState", "")
    if load in ("", "not-found", "masked") and file_state in ("", "not-found", "masked"):
        return False
    return load == "loaded" or file_state not in ("", "not-found", "masked")


def loaded_direct_units():
    found = []
    for key, unit, label, port in DIRECT_UNITS:
        if direct_unit_loaded(unit):
            info = _systemctl_show(unit)
            found.append({
                "key": key, "unit": unit, "label": label, "port": port,
                "active": info.get("ActiveState", ""),
            })
    return found


def _container_running(name):
    try:
        out = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Status}}", name],
            capture_output=True, text=True, timeout=8)
    except (OSError, subprocess.SubprocessError):
        return False
    return out.returncode == 0 and out.stdout.strip() == "running"


def docker_in_use(target_dir):
    profiles = profiles_of(target_dir)
    for service, cname, _label in SERVICES:
        if service_enabled(profiles, service) and _container_running(cname):
            return True
    return False


def active_kinds(target_dir):
    """本机实际在跑的部署方式。没装上的那一种不参与健康检查。"""
    kinds = set()
    if docker_in_use(target_dir):
        kinds.add("docker")
    if loaded_direct_units():
        kinds.add("direct")
    return kinds


def installer_root():
    for parent in (SCRIPT_DIR, *SCRIPT_DIR.parents):
        if (parent / "installer" / "installer_engine.py").is_file():
            return parent / "installer"
    return None


def direct_sources():
    root = installer_root()
    offline = root / "offline" if root else None
    build = offline / "build-offline.sh" if offline else None
    install = offline / "install-offline.sh" if offline else None
    return {
        "engine": bool(root and (root / "installer_engine.py").is_file()),
        "build": str(build) if build and build.is_file() else "",
        "install": str(install) if install and install.is_file() else "",
        "install_dir": str(offline) if install and install.is_file() else "",
    }


def direct_verify():
    results = []
    loaded = {item["unit"]: item for item in loaded_direct_units()}
    if not loaded:
        return results
    results.append({"name": "检查方式", "ok": True, "detail": "直装 systemd（只检查已安装的单元）"})
    for _key, unit, label, port in DIRECT_UNITS:
        item = loaded.get(unit)
        if not item:
            continue
        active = item["active"] == "active"
        results.append({
            "name": f"{label} ({unit}.service)",
            "ok": active,
            "detail": item["active"] or "未知",
        })
        opened = port_open(port)
        results.append({
            "name": f"{label} 端口 :{port}",
            "ok": opened,
            "detail": "已监听" if opened else "未监听",
        })
    if "nginx" in loaded and loaded["nginx"]["active"] == "active":
        front = http_status("http://127.0.0.1/")
        results.append({"name": "直装前端页面 (:80)", "ok": front == 200, "detail": f"HTTP {front}"})
    return results


def direct_service_rows():
    loaded = {item["unit"]: item for item in loaded_direct_units()}
    rows = []
    for key, unit, label, _port in DIRECT_UNITS:
        item = loaded.get(unit)
        if not item:
            rows.append({
                "service": key, "label": label, "container": f"{unit}.service",
                "state": "skipped", "health": "", "restarts": "", "uptime": "",
                "ports": [], "enabled": False, "actions": False,
            })
            continue
        running = item["active"] == "active"
        rows.append({
            "service": key, "label": label, "container": f"{unit}.service",
            "state": "running" if running else (item["active"] or "inactive"),
            "health": "", "restarts": "", "uptime": "", "ports": [],
            "enabled": True, "actions": False,
        })
    return rows


def _docker_verify(target_dir):
    results = []
    profiles = profiles_of(target_dir)
    for name, need_health in CONTAINERS:
        if PROFILE_BY_CONTAINER.get(name) not in profiles:
            continue
        try:
            out = subprocess.run(
                ["docker", "inspect", "-f",
                 "{{.State.Status}}|{{if .State.Health}}{{.State.Health.Status}}{{end}}", name],
                capture_output=True, text=True, timeout=10)
            state = out.stdout.strip()
        except Exception:
            state = ""
        ok = (state.split("|")[0:1] or [""])[0] == "running" and (
            (not need_health) or state.endswith("|healthy"))
        results.append({"name": name, "ok": ok, "detail": state.replace("|", " / ") or "容器不存在"})

    env = target_env(target_dir)
    if "app" in profiles:
        nginx_port = env.get("NGINX_PORT", "80")
        front = http_status(f"http://127.0.0.1:{nginx_port}/")
        results.append({"name": f"前端页面 (:{nginx_port})", "ok": front == 200, "detail": f"HTTP {front}"})
        api = http_status(f"http://127.0.0.1:{nginx_port}/api/auth/login")
        results.append({"name": "后端 API 探活", "ok": api is not None and api < 500, "detail": f"HTTP {api}（非 5xx 即在响应）"})
        for port, label in ((env.get("CICT_PORT", "9090"), "后端 API 直连端口"),):
            ok = port_open(int(port))
            results.append({"name": f"{label} (:{port} 对外)", "ok": ok, "detail": "已监听" if ok else "未监听"})
    if "rabbitmq" in profiles:
        port = int(env.get("RABBITMQ_MGMT_PORT", "15672") or "15672")
        results.append({"name": f"RabbitMQ 管理端口 (:{port} 仅本机)", "ok": port_open(port),
                        "detail": "监听 127.0.0.1" if port_open(port) else "未监听"})
    if "rustfs" in profiles:
        for port, label in ((env.get("RUSTFS_PORT", "9000"), "RustFS S3 端口"),
                            (env.get("RUSTFS_CONSOLE_PORT", "9001"), "RustFS 控制台端口")):
            opened = port_open(int(port))
            results.append({"name": f"{label} (:{port})", "ok": opened, "detail": "已监听" if opened else "未监听"})
    if "mariadb" in profiles:
        port = int(env.get("MARIADB_PORT", "3306") or "3306")
        opened = port_open(port)
        results.append({"name": f"MariaDB 直连端口 (:{port} 对外)", "ok": opened, "detail": "已监听" if opened else "未监听"})
    return results


def run_verify(target_dir):
    kinds = active_kinds(target_dir)
    results = []
    if "docker" in kinds:
        results.append({"name": "检查方式", "ok": True, "detail": "Docker（只检查 COMPOSE_PROFILES 里启用且已在跑的组件）"})
        results.extend(_docker_verify(target_dir))
    if "direct" in kinds:
        results.extend(direct_verify())
    if not kinds:
        results.append({
            "name": "部署方式",
            "ok": False,
            "detail": "尚未检测到正在运行的 Docker 容器或直装 systemd 单元",
        })
    return results


# ===== 服务状态 / 概览数据源 =====

def run_docker(args, timeout=10):
    """执行 docker 子命令；命令不存在/超时/其他异常返回 (None, 错误信息)。"""
    try:
        proc = subprocess.run(["docker", *args], capture_output=True, text=True,
                              timeout=timeout, errors="replace")
    except FileNotFoundError:
        return None, "未安装 Docker"
    except subprocess.SubprocessError as exc:
        return None, str(exc)
    return proc, ""


def human_uptime(started_at):
    try:
        started = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
        seconds = int((datetime.now(timezone.utc) - started).total_seconds())
    except ValueError:
        return ""
    days, rem = divmod(max(seconds, 0), 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        return f"{days} 天 {hours} 时"
    if hours:
        return f"{hours} 时 {minutes} 分"
    return f"{minutes} 分"


def get_services(target_dir):
    """容器状态 + docker port 映射 + 按本机 COMPOSE_PROFILES 做端口监听检测。"""
    env = target_env(target_dir)
    profiles = profiles_of(target_dir)
    version_proc, docker_error = run_docker(["--version"])
    docker_version = version_proc.stdout.strip() if version_proc and version_proc.returncode == 0 else ""
    # CLI 存在 ≠ 守护进程在跑：daemon 未启动时跳过逐容器查询，避免全部误报"容器不存在"
    daemon_ok = False
    if docker_version:
        proc, _ = run_docker(["version", "--format", "{{.Server.Version}}"])
        daemon_ok = bool(proc and proc.returncode == 0)
        if not daemon_ok:
            stderr_tail = proc.stderr.strip().splitlines()[-1:] if proc and proc.stderr else []
            docker_error = stderr_tail[0] if stderr_tail else "Docker 守护进程未运行"
    services = []
    for service, cname, label in SERVICES:
        enabled = service_enabled(profiles, service)
        state = health = restarts = started_at = ""
        ports = []
        if not enabled:
            services.append({
                "service": service, "label": label, "container": cname,
                "state": "skipped", "health": "", "restarts": "",
                "uptime": "", "ports": [], "enabled": False,
            })
            continue
        if daemon_ok:
            proc, _ = run_docker(["inspect", "-f",
                "{{.State.Status}}|{{if .State.Health}}{{.State.Health.Status}}{{end}}|{{.RestartCount}}|{{.State.StartedAt}}",
                cname])
            if proc and proc.returncode == 0 and proc.stdout.strip():
                state, health, restarts, started_at = (proc.stdout.strip().split("|") + ["", "", "", ""])[:4]
            proc, _ = run_docker(["port", cname])
            if proc and proc.returncode == 0:
                ports = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
        # 同一容器端口同时绑定 0.0.0.0 与 [::] 时只显示 IPv4 行
        ipv4 = [p for p in ports if "[::]" not in p]
        services.append({
            "service": service, "label": label, "container": cname,
            "state": state, "health": health, "restarts": restarts,
            "uptime": human_uptime(started_at) if state == "running" else "",
            "ports": ipv4 or ports,
            "enabled": True,
        })
    admin_bind = env.get("ADMIN_BIND_ADDRESS", "127.0.0.1")
    amqp_bind = env.get("RABBITMQ_BIND_ADDRESS", "127.0.0.1")
    rustfs_bind = env.get("RUSTFS_BIND_ADDRESS", "0.0.0.0")
    port_checks = []
    for name, key, default, bind, profile in (
            ("Nginx 对外端口", "NGINX_PORT", "80", "0.0.0.0", "app"),
            ("后端 API 直连端口", "CICT_PORT", "9090", "0.0.0.0", "app"),
            ("MariaDB 直连端口", "MARIADB_PORT", "3306", "0.0.0.0", "mariadb"),
            ("RabbitMQ AMQP 端口", "RABBITMQ_PORT", "5672", amqp_bind, "rabbitmq"),
            ("RabbitMQ 管理端口", "RABBITMQ_MGMT_PORT", "15672", admin_bind, "rabbitmq"),
            ("RustFS S3 端口", "RUSTFS_PORT", "9000", rustfs_bind, "rustfs"),
            ("RustFS 控制台端口", "RUSTFS_CONSOLE_PORT", "9001", rustfs_bind, "rustfs")):
        if profile not in profiles:
            continue
        try:
            port = int(env.get(key, default) or default)
        except ValueError:
            continue
        port_checks.append({"name": name, "port": port, "bind": bind, "ok": port_open(port)})
    kinds = active_kinds(target_dir)
    if kinds == {"direct"}:
        services = direct_service_rows()
        port_checks = [{
            "name": item["label"], "port": item["port"], "bind": "127.0.0.1",
            "ok": item["active"] == "active" and port_open(item["port"]),
        } for item in loaded_direct_units()]
    labels = {"docker": "Docker（COMPOSE_PROFILES）", "direct": "Ubuntu 直装（systemd）", "both": "Docker 与直装都在运行", "none": "尚未安装"}
    key = "both" if kinds == {"docker", "direct"} else (next(iter(kinds)) if kinds else "none")
    return {
        "ok": True,
        "docker": docker_version,
        "docker_error": docker_error,
        "target_dir": target_dir,
        "services": services,
        "port_checks": port_checks,
        "runtime": key,
        "runtime_label": labels[key],
    }


def get_overview(target_dir):
    """概览页：版本信息 + 服务/端口（复用 get_services）+ 访问地址总表。"""
    env = target_env(target_dir)
    profiles = profiles_of(target_dir)
    ip = server_ip() or "<服务器IP>"
    nginx_port = env.get("NGINX_PORT", "80")
    cict_port = env.get("CICT_PORT", "9090")
    mariadb_port = env.get("MARIADB_PORT", "3306")
    rustfs_port = env.get("RUSTFS_PORT", "9000")
    rustfs_console = env.get("RUSTFS_CONSOLE_PORT", "9001")
    rabbit_port = env.get("RABBITMQ_MGMT_PORT", "15672")
    s3_public = env.get("CICT_PUBLIC_S3_ENDPOINT", "")
    db_host = env.get("CICT_DB_HOST", "mariadb") or "mariadb"
    db_port = env.get("CICT_DB_PORT", "3306") or "3306"
    upstream = env.get("CICT_RUSTFS_UPSTREAM", "") or "http://rustfs:9000"
    urls = [
        {"name": "运维控制台（本程序）", "url": f"http://127.0.0.1:{PORT}", "note": "远程先建隧道 ssh -L 8788:127.0.0.1:8788"},
    ]
    if "app" in profiles:
        urls.insert(0, {"name": "Web 入口（前端）", "url": f"http://{ip}:{nginx_port}", "note": "浏览器统一入口"})
        urls.append({"name": "后端 API 直连", "url": f"http://{ip}:{cict_port}", "note": "绕过 nginx，供外部系统直连"})
    if "mariadb" in profiles:
        urls.append({"name": "MariaDB 直连", "url": f"{ip}:{mariadb_port}", "note": "账号密码见 .env 的 MARIADB_USER/MARIADB_PASSWORD"})
    elif "app" in profiles:
        urls.append({"name": "MariaDB（远程）", "url": f"{db_host}:{db_port}", "note": "本机未装数据库，地址来自 CICT_DB_HOST / CICT_DB_PORT"})
    if "rustfs" in profiles:
        urls.append({"name": "RustFS S3 API", "url": s3_public or f"http://{ip}:{rustfs_port}", "note": "预签 URL / 外部 S3 工具；AK/SK 见 .env"})
        urls.append({"name": "RustFS 控制台", "url": f"http://{ip}:{rustfs_console}", "note": "登录使用 .env 的 RUSTFS_ACCESS_KEY/SECRET_KEY"})
    elif "app" in profiles:
        urls.append({"name": "RustFS 上游", "url": upstream, "note": "本机未装文件服务，Nginx /pike/ 转发到 CICT_RUSTFS_UPSTREAM"})
        if s3_public:
            urls.append({"name": "S3 预签地址", "url": s3_public, "note": "浏览器直传使用 CICT_PUBLIC_S3_ENDPOINT，不要加 /pike 路径"})
    if "rabbitmq" in profiles:
        urls.append({"name": "RabbitMQ 管理", "url": f"http://127.0.0.1:{rabbit_port}", "note": "仅本机绑定，远程走 SSH 隧道"})
    if active_kinds(target_dir) == {"direct"}:
        urls = [{"name": "运维控制台（本程序）", "url": f"http://127.0.0.1:{PORT}", "note": "远程先建隧道 ssh -L 8788:127.0.0.1:8788"}]
        for item in loaded_direct_units():
            if item["key"] == "nginx":
                urls.insert(0, {"name": "Web 入口（直装）", "url": "http://127.0.0.1/", "note": "systemd nginx，只听本机"})
            elif item["key"] == "cict":
                urls.append({"name": "后端 API 直连", "url": "http://127.0.0.1:9090", "note": "systemd cict"})
            elif item["key"] == "mariadb":
                urls.append({"name": "MariaDB", "url": "127.0.0.1:3306", "note": "密码见 /etc/cict/secrets.env"})
            elif item["key"] == "rustfs":
                urls.append({"name": "RustFS", "url": "http://127.0.0.1:9000", "note": "控制台 9001，密钥见 /etc/cict/secrets.env"})
            elif item["key"] == "rabbitmq":
                urls.append({"name": "RabbitMQ 管理", "url": "http://127.0.0.1:15672", "note": "直装默认只听本机"})
    return {
        "ok": True,
        "console_version": CONSOLE_VERSION,
        "console_token_configured": bool(SERVER_TOKEN),
        "deploy": {
            "target_dir": target_dir,
            "image_tag": env.get("CICT_IMAGE_TAG", "-"),
            "last_install_at": read_state("LAST_INSTALL_AT") or "-",
            "mode": read_state("LAST_MODE") or "-",
        },
        "urls": urls,
        **get_services(target_dir),
    }


def get_logs(service, lines):
    containers = {svc: cname for svc, cname, _ in SERVICES}
    cname = containers.get(service)
    if not cname:
        return {"ok": False, "error": f"未知服务: {service}"}
    if not service_enabled(profiles_of(current_target()), service):
        return {"ok": False, "error": "本机未安装该组件"}
    lines = max(20, min(lines, 2000))
    try:
        # stderr 合并进 stdout：nginx 等服务的日志分写两个流，合并后按产生顺序交错便于阅读
        proc = subprocess.run(["docker", "logs", "--tail", str(lines), cname],
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, timeout=60, errors="replace")
    except FileNotFoundError:
        return {"ok": False, "error": "未安装 Docker"}
    except subprocess.SubprocessError as exc:
        return {"ok": False, "error": f"读取日志超时: {exc}"}
    output = proc.stdout or ""
    if proc.returncode != 0:
        detail = output.strip().splitlines()
        return {"ok": False, "error": detail[-1] if detail else f"docker logs 退出码 {proc.returncode}"}
    # 截断到 400KB，避免超长日志拖垮浏览器渲染
    return {"ok": True, "service": service, "container": cname, "log": output[-400000:]}


# ===== 部署目录配置文件读写（应用闭环） =====

def compose_validate(target_dir, nginx_changed=False):
    """docker compose config 预检 + nginx 配置预检；返回 (True, "") 或 (False, 错误文本)。"""
    proc, err = run_docker(["compose", "config", "--quiet"], timeout=30)
    if err:
        return False, f"docker compose 不可用: {err}"
    if proc.returncode != 0:
        return False, "docker compose config 校验失败:\n" + (proc.stdout + proc.stderr).strip()[-2000:]
    if nginx_changed:
        proc, err = run_docker(["compose", "run", "--rm", "--no-deps", "nginx", "nginx", "-t"], timeout=60)
        if err or not proc or proc.returncode != 0:
            detail = (proc.stdout + proc.stderr if proc else err or "").strip()[-2000:]
            return False, "nginx -t 语法校验失败:\n" + detail
    return True, ""


def target_files_read(target_dir):
    base = Path(target_dir)
    files = []
    for rel, label in EDITABLE_FILES.items():
        path = base / rel
        files.append({
            "path": rel, "label": label,
            "exists": path.is_file(),
            "content": path.read_text(encoding="utf-8", errors="replace") if path.is_file() else "",
        })
    return {"ok": True, "target_dir": target_dir, "files": files,
            "hint": "这些是部署目录的副本：application.properties 已挂载进容器，其余文件在「应用变更」(up -d) 时生效"}


def target_files_save(target_dir, files):
    base = Path(target_dir)
    if not (base / "docker-compose.yml").is_file():
        return {"ok": False, "error": f"{target_dir} 不是有效的部署目录（缺少 docker-compose.yml）"}
    saved, nginx_changed, compose_changed = [], False, False
    try:
        for rel, content in files.items():
            if rel not in EDITABLE_FILES:
                return {"ok": False, "error": f"不允许写入: {rel}"}
            path = base / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
            saved.append(rel)
            if rel.startswith("nginx/"):
                nginx_changed = True
            if rel == "docker-compose.yml":
                compose_changed = True
        if "nginx/conf.d/cict.conf" in saved:
            try:
                apply_rustfs_upstream(target_dir)
            except ValueError:
                return {"ok": False, "error": "CICT_RUSTFS_UPSTREAM 必须以 http:// 或 https:// 开头", "saved": saved}
        # 保存即预检：坏配置当场暴露，不带病进入 up -d
        if nginx_changed and "app" not in profiles_of(target_dir):
            nginx_changed = False
        if compose_changed or nginx_changed:
            ok, err = compose_validate(target_dir, nginx_changed=nginx_changed)
            if not ok:
                return {"ok": False, "error": err, "saved": saved,
                        "note": "文件已写入但校验未通过，请修正后再点「应用变更」"}
        return {"ok": True, "saved": saved}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc), "saved": saved}


def apply_changes(target_dir):
    """应用配置变更：docker compose up -d（只重建配置有变化的容器）。"""
    if DATA_LOCK.locked():
        return {"ok": False, "error": "数据导出或导入正在进行，请等它结束"}
    if JOB.running:
        return {"ok": False, "error": "已有任务在运行，请等它结束"}
    profiles = profiles_of(target_dir)
    try:
        upstream_changed = apply_rustfs_upstream(target_dir)
    except ValueError:
        return {"ok": False, "error": "CICT_RUSTFS_UPSTREAM 必须以 http:// 或 https:// 开头"}
    ok, err = compose_validate(target_dir, nginx_changed=upstream_changed and "app" in profiles)
    if not ok:
        return {"ok": False, "error": err}
    # best-effort 预览待重建容器（compose 2.19+ 支持 --dry-run，旧版忽略）
    preview = ""
    proc, _ = run_docker(["compose", "up", "-d", "--dry-run"], timeout=30)
    if proc and proc.returncode == 0:
        preview = "\n".join(l for l in proc.stdout.splitlines() if "Recreate" in l or "Create" in l)[:2000]
    # application.properties 是 bind mount：内容变更不会触发 up -d 重建容器，
    # 而 JVM 只在启动时读它 —— 文件 mtime 晚于容器启动时间就必须补一次 restart cict
    restart_cict = False
    props = Path(target_dir) / "cict" / "application.properties"
    proc = None
    if "app" in profiles:
        proc, _ = run_docker(["inspect", "-f", "{{.State.StartedAt}}", "cict-app"])
    if "app" in profiles and props.is_file() and proc and proc.returncode == 0 and proc.stdout.strip():
        try:
            started = datetime.fromisoformat(proc.stdout.strip().replace("Z", "+00:00"))
            restart_cict = datetime.fromtimestamp(props.stat().st_mtime, timezone.utc) > started
        except ValueError:
            restart_cict = False
    script = "docker compose up -d"
    if restart_cict:
        script += " && docker compose restart cict"
    script += " && docker compose ps"
    started = JOB.start(["bash", "-c", script], cwd=target_dir, label="apply (docker compose up -d)")
    note = "检测到 application.properties 有更新，将在 up -d 后自动重启 cict 使其生效" if restart_cict else ""
    return {"ok": started, "preview": preview or "（当前 compose 版本不支持 --dry-run 预览，已直接执行）", "note": note}


def service_action(target_dir, service, action):
    if service not in SERVICE_NAMES:
        return {"ok": False, "error": f"未知服务: {service}"}
    if not service_enabled(profiles_of(target_dir), service):
        return {"ok": False, "error": "本机未安装该组件"}
    if action not in ("start", "stop", "restart"):
        return {"ok": False, "error": f"不支持的操作: {action}"}
    if DATA_LOCK.locked():
        return {"ok": False, "error": "数据导出或导入正在进行，请等它结束"}
    if JOB.running:
        return {"ok": False, "error": "已有任务在运行，请等它结束"}
    started = JOB.start(["docker", "compose", action, service], cwd=target_dir,
                        label=f"{action} {service}")
    return {"ok": started, "note": "重启 cict 只重启 Java 进程，不会重读 .env；改 .env 后请用「应用变更」"}


# ===== 独立升级 =====

def backup_rotate(path, keep=3):
    """把现有文件备份为 <name>.bak-<ts>，只保留最近 keep 份。"""
    if not path.is_file():
        return
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    shutil.copy2(path, path.with_name(f"{path.name}.bak-{stamp}"))
    baks = sorted(path.parent.glob(f"{path.name}.bak-*"))
    for old in baks[:-keep]:
        old.unlink(missing_ok=True)


BACKEND_ENTRYPOINT = (
    'ENTRYPOINT ["java", "-jar", "/app/app.jar", '
    '"--spring.config.location=optional:classpath:/,optional:classpath:/config/,'
    'optional:file:/etc/cict/application.properties"]'
)


def ensure_backend_entrypoint(text):
    """换 jar 重建镜像时，让 /etc/cict/application.properties 压过 jar 内的数据库地址。"""
    if "optional:file:/etc/cict/application.properties" in text and "spring.config.location" in text:
        return text
    if re.search(r"^ENTRYPOINT\s+\[", text, flags=re.M):
        return re.sub(r"^ENTRYPOINT\s+\[.*\]\s*$", BACKEND_ENTRYPOINT, text, count=1, flags=re.M)
    return text.rstrip() + "\n" + BACKEND_ENTRYPOINT + "\n"


def upgrade_backend(target_dir, temp_path, new_tag=""):
    """独立升级后端：校验 JAR → 备份 → 替换 → 重新构建镜像并重建 cict 容器。"""
    base = Path(target_dir)
    dockerfile = base / "cict" / "Dockerfile"
    props = base / "cict" / "application.properties"
    if not dockerfile.is_file():
        return {"ok": False, "error": f"{target_dir}/cict 不是有效的部署目录"}
    if not props.is_file():
        return {"ok": False, "error": "找不到 cict/application.properties，换 JAR 后无法使用其中的数据库地址"}
    if not zipfile.is_zipfile(temp_path):
        return {"ok": False, "error": "不是有效的 JAR 文件（zip 结构校验失败）"}
    dockerfile.write_text(ensure_backend_entrypoint(dockerfile.read_text(encoding="utf-8")), encoding="utf-8")
    jar = base / "cict" / "app.jar"
    jar.parent.mkdir(parents=True, exist_ok=True)
    backup_rotate(jar)
    shutil.copy2(temp_path, jar)
    os.chmod(jar, 0o644)
    if new_tag:
        if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]*$", new_tag):
            return {"ok": False, "error": f"非法版本标签: {new_tag}（JAR 已替换，请手工修正 .env 的 CICT_IMAGE_TAG）"}
        env_path = base / ".env"
        if env_path.is_file():
            text = env_path.read_text(encoding="utf-8")
            new = re.sub(r"^CICT_IMAGE_TAG=.*$", f"CICT_IMAGE_TAG={new_tag}", text, flags=re.M)
            if new != text:
                env_path.write_text(new, encoding="utf-8")
    if DATA_LOCK.locked():
        return {"ok": False, "error": "JAR 已替换，但数据导出或导入正在进行，未启动构建；请稍后手动执行「应用变更」"}
    if JOB.running:
        return {"ok": False, "error": "JAR 已替换，但有任务在运行，未启动构建；请稍后手动执行「应用变更」"}
    started = JOB.start(
        ["bash", "-c", "docker compose build cict && docker compose up -d --no-deps cict && docker compose ps cict"],
        cwd=target_dir, label="upgrade-backend")
    return {"ok": started, "note": "构建镜像约需 1-3 分钟，完成后 cict 容器自动重建"}


def upgrade_frontend(target_dir, temp_path):
    """独立升级前端：解压 zip → 定位 index.html → 就地同步 nginx/html（bind mount 实时生效）。"""
    base = Path(target_dir)
    html_dir = base / "nginx" / "html"
    if not (base / "docker-compose.yml").is_file():
        return {"ok": False, "error": f"{target_dir} 不是有效的部署目录"}
    tmp = Path(tempfile.mkdtemp(prefix="cict-fe-"))
    try:
        try:
            with zipfile.ZipFile(temp_path) as zf:
                zf.extractall(tmp)
        except zipfile.BadZipFile:
            return {"ok": False, "error": "不是有效的 zip 文件"}
        if (tmp / "index.html").is_file():
            src = tmp
        elif (tmp / "dist" / "index.html").is_file():
            src = tmp / "dist"
        else:
            return {"ok": False, "error": "压缩包内找不到 index.html（根目录或 dist/ 下）"}
        # 就地同步（清空内容后复制，不替换目录本身）：目录 inode 不变，
        # 运行中容器的 bind mount 才不会指向孤儿目录；并放开读权限（mktemp 的 700 会让 nginx 用户读不到）
        html_dir.mkdir(parents=True, exist_ok=True)
        for child in html_dir.iterdir():
            if child.is_dir():
                shutil.rmtree(child)
            else:
                child.unlink()
        count = 0
        for item in src.iterdir():
            if item.is_dir():
                shutil.copytree(item, html_dir / item.name)
                count += 1
            else:
                shutil.copy2(item, html_dir / item.name)
                count += 1
        subprocess.run(["chmod", "-R", "a+rX", str(html_dir)], check=False)
        if not (html_dir / "index.html").is_file():
            return {"ok": False, "error": "同步后 index.html 缺失（意外）"}
        return {"ok": True, "note": f"已同步 {count} 个文件/目录到 nginx/html，前端为 bind mount 实时生效，浏览器强刷（Ctrl+F5）即可"}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ===== 控制台自更新 =====

def console_root():
    return SCRIPT_DIR.parent


UPDATE_FILE_SET = [
    "gui/deploy-gui.py", "gui/VERSION", "bundle/install.sh",
    "docker-compose.yml", ".env.example",
    "cict/Dockerfile", "cict/application.properties",
    "nginx/nginx.conf", "nginx/conf.d/cict.conf", "mariadb/server.cnf",
]


def extract_run_payload(run_path, dest):
    """按 make-portable.sh 的 stub 协议解出 .run 内嵌的 deploy 树（PAYLOAD_START 行定位 + tar.gz）。"""
    data = Path(run_path).read_bytes()
    m = re.search(rb"^PAYLOAD_START=(\d+)$", data, re.M)
    if not m:
        raise ValueError("不是有效的 cict-installer.run（缺少 PAYLOAD_START 标记）")
    offset = 0
    for _ in range(int(m.group(1))):
        idx = data.find(b"\n", offset)
        if idx < 0:
            raise ValueError("安装器头部损坏")
        offset = idx + 1
    with tarfile.open(fileobj=io.BytesIO(data[offset:]), mode="r:gz") as tar:
        try:
            tar.extractall(dest, filter="data")     # Python 3.12+
        except TypeError:
            tar.extractall(dest)                    # 兼容旧版


def console_update_from(extracted, new_version):
    """把解包出的新版本文件覆盖进控制台目录（保留 console.env），并调度服务重启。"""
    root = console_root()
    copied = []
    for rel in UPDATE_FILE_SET:
        src = Path(extracted) / rel
        if not src.is_file():
            continue
        dst = root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        copied.append(rel)
    if "gui/deploy-gui.py" not in copied:
        raise ValueError("更新包中缺少 gui/deploy-gui.py，放弃更新")
    # 清掉旧字节码，避免解释器用到过期缓存
    shutil.rmtree(SCRIPT_DIR / "__pycache__", ignore_errors=True)
    restarted = False
    if Path("/etc/systemd/system/cict-ops.service").is_file():
        subprocess.Popen(["/bin/sh", "-c", "sleep 1.5; systemctl restart cict-ops"],
                         start_new_session=True)
        restarted = True
    note = "控制台服务将在 1-2 秒后自动重启，稍候刷新本页即可（访问令牌不变）" if restarted else \
        "已更新文件；当前控制台非 systemd 服务运行，请手动重启本程序后生效"
    return {"ok": True, "version": new_version, "copied": copied, "note": note}


def update_check():
    """查 GitHub Releases 最新版本；服务器不通外网时给出明确错误。"""
    url = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
    req = urllib.request.Request(url, headers={"User-Agent": "cict-ops-console"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode())
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"GitHub 不可达（{exc}）；内网环境请用「上传 .run 更新」"}
    asset = ""
    for a in data.get("assets", []):
        if a.get("name", "").endswith(".run"):
            asset = a.get("browser_download_url", "")
            break
    latest = data.get("tag_name", "")
    return {"ok": True, "current": CONSOLE_VERSION, "latest": latest, "asset_url": asset,
            "up_to_date": latest == CONSOLE_VERSION or CONSOLE_VERSION.startswith(f"{latest}-")}


def update_apply_github(asset_url):
    req = urllib.request.Request(asset_url, headers={"User-Agent": "cict-ops-console"})
    tmp = tempfile.NamedTemporaryFile(prefix="cict-update-", suffix=".run", delete=False)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp, tmp:
            shutil.copyfileobj(resp, tmp)
    except Exception as exc:  # noqa: BLE001
        os.unlink(tmp.name)
        return {"ok": False, "error": f"下载新版安装器失败: {exc}"}
    return update_apply_file(tmp.name)


def update_apply_file(run_path):
    dest = Path(tempfile.mkdtemp(prefix="cict-update-x-"))
    try:
        extract_run_payload(run_path, dest)
        if not (dest / "gui" / "deploy-gui.py").is_file() or not (dest / "docker-compose.yml").is_file():
            return {"ok": False, "error": "安装器内容不完整（缺 gui/deploy-gui.py 或 docker-compose.yml）"}
        new_version = (dest / "gui" / "VERSION").read_text().strip() if (dest / "gui" / "VERSION").is_file() else "?"
        return console_update_from(dest, new_version)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"更新失败: {exc}"}
    finally:
        shutil.rmtree(dest, ignore_errors=True)


# ===== 数据导出 / 导入 =====
# MariaDB 走逻辑备份（与部署文档 A.7 相同的 mariadb-dump，并加上 DROP DATABASE，导入才能覆盖同名库）。
# Redis / RabbitMQ 的持久化就是数据卷里的文件：停服务后打包，导入时整目录替换。
# Redis 编排打开了 appendonly，重启只认 AOF，所以不能只换 dump.rdb。
# RustFS 按现有用法只动存储桶 pike（path-style S3 + SigV4，区域 us-east-1，与 install.sh 创建桶一致），
# 不直接拷贝 data/rustfs 磁盘文件。

class DataError(Exception):
    pass


PIKE_BUCKET = "pike"
DATA_KIND_ORDER = ("mariadb", "redis", "rabbitmq", "rustfs")
VOLUME_KINDS = {
    "redis": {"service": "redis", "container": "cict-redis", "rel": "data/redis"},
    "rabbitmq": {"service": "rabbitmq", "container": "cict-rabbitmq", "rel": "data/rabbitmq"},
}
DATA_KINDS = {
    "mariadb": {
        "id": "mariadb",
        "label": "MariaDB 数据",
        "summary": (
            "从运行中的 MariaDB 做逻辑备份（mariadb-dump 全库，含例程、事件、触发器），"
            "对应数据卷 data/mariadb。导出不停止数据库。"
        ),
        "overwrite": (
            "导入会执行备份里的 DROP DATABASE 再重建，覆盖同名库的表、视图、例程、事件和触发器"
            "（包含 mysql 系统库里的账号与权限）。备份中没有的库不会删除。"
            "导入期间若 cict 后端在运行，会先停止，完成后重新启动。"
        ),
    },
    "redis": {
        "id": "redis",
        "label": "Redis 持久化",
        "summary": (
            "打包数据卷 data/redis 里的持久化文件。当前编排开启了 appendonly，Redis 重启时以 AOF 为准。"
            "导出前会停止 Redis，让持久化落盘后再打包，然后重新启动。"
        ),
        "overwrite": (
            "导入会停止 Redis，用备份完整替换数据目录 data/redis"
            "（目录里原有的 AOF/RDB 全部清掉，所有键变为备份中的内容），然后重新启动。"
            "依赖 Redis 的 cict 在此期间会报错。"
        ),
    },
    "rabbitmq": {
        "id": "rabbitmq",
        "label": "RabbitMQ 持久化",
        "summary": (
            "打包数据卷 data/rabbitmq（RabbitMQ 的 Mnesia 持久化，含持久化队列里的消息）。"
            "导出前会停止 RabbitMQ，打包完成后再启动。"
        ),
        "overwrite": (
            "导入会停止 RabbitMQ，用备份完整替换数据目录 data/rabbitmq，"
            "覆盖持久化消息、队列、交换机、绑定和用户数据，然后重新启动。"
            "请在当前这个容器上恢复；容器若被重建，节点名变化后这份持久化可能无法加载。"
        ),
    },
    "rustfs": {
        "id": "rustfs",
        "label": "RustFS 文件数据（桶 pike）",
        "summary": (
            "通过 S3 API（path-style，密钥用部署目录 .env 的 RUSTFS_ACCESS_KEY / RUSTFS_SECRET_KEY）"
            "导出存储桶 pike 里的全部对象。与安装器和后端配置一样只使用 pike 桶，不直接拷贝 data/rustfs 磁盘文件。"
        ),
        "overwrite": (
            "导入会把备份中的对象写回存储桶 pike（同名 key 被覆盖），并删除当前桶里有、备份里没有的对象。"
            "备份若是空桶，导入会清空 pike。其他桶、访问密钥，以及 pike 以外的数据不动。"
        ),
    },
}
_LAYOUT = {"mariadb": "sql", "redis": "volume", "rabbitmq": "volume", "rustfs": "s3"}
_MARIADB_DUMP_CMD = (
    'mariadb-dump -uroot -p"$MARIADB_ROOT_PASSWORD" '
    "--all-databases --single-transaction --routines --events --triggers "
    "--add-drop-database --default-character-set=utf8mb4"
)
_MARIADB_RESTORE_CMD = (
    'mariadb -uroot -p"$MARIADB_ROOT_PASSWORD" --binary-mode --default-character-set=utf8mb4'
)
_ARCHIVE_FILES = {"manifest.json", "dump.sql", "objects.json"}


def data_catalog():
    return {"ok": True, "kinds": [DATA_KINDS[kind] for kind in DATA_KIND_ORDER]}


def _tail(blob, limit=400):
    if not blob:
        return ""
    if isinstance(blob, bytes):
        blob = blob.decode("utf-8", "replace")
    lines = blob.strip().splitlines()
    return (lines[-1] if lines else "")[:limit]


def _run(cmd, cwd=None, timeout=120, stdin=None, stdout=None):
    try:
        return subprocess.run(
            list(cmd),
            cwd=str(cwd) if cwd else None,
            timeout=timeout,
            stdin=stdin,
            stdout=subprocess.PIPE if stdout is None else stdout,
            stderr=subprocess.PIPE,
            check=False,
        )
    except FileNotFoundError as exc:
        raise DataError("未找到 docker 命令") from exc
    except subprocess.TimeoutExpired as exc:
        raise DataError("命令执行超时") from exc


def _sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _base_manifest(kind, layout):
    return {
        "product": "cict-ops",
        "version": 1,
        "kind": kind,
        "layout": layout,
        "created_at": _now_iso(),
    }


def _require_target(target):
    target = str(target or "")
    base = Path(target)
    if not target.startswith("/"):
        raise DataError("部署目录必须是绝对路径")
    if not (base / "docker-compose.yml").is_file():
        raise DataError(f"{target} 不是有效的部署目录（缺少 docker-compose.yml）")
    return base


def _aws_encode(value):
    return quote(str(value), safe="-_.~")


def _canonical_query(query):
    if not query:
        return ""
    pairs = [(_aws_encode(key), _aws_encode(value)) for key, value in query.items()]
    pairs.sort()
    return "&".join(f"{key}={value}" for key, value in pairs)


def _canonical_header_block(headers):
    items = []
    for key, value in headers.items():
        name = key.lower().strip()
        cleaned = " ".join(str(value).strip().split())
        items.append((name, cleaned))
    items.sort()
    signed = ";".join(name for name, _ in items)
    block = "".join(f"{name}:{value}\n" for name, value in items)
    return block, signed


def sign_aws4(*, method, uri, query, headers, payload_hash, access_key, secret_key,
              amz_date, region="us-east-1", service="s3"):
    """返回 Authorization 头。headers 为参与签名的头（小写名），须含 x-amz-date。"""
    canonical_headers, signed = _canonical_header_block(headers)
    canonical_request = (
        f"{method}\n{uri}\n{_canonical_query(query)}\n"
        f"{canonical_headers}\n{signed}\n{payload_hash}"
    )
    date_stamp = amz_date[:8]
    scope = f"{date_stamp}/{region}/{service}/aws4_request"
    string_to_sign = (
        "AWS4-HMAC-SHA256\n"
        f"{amz_date}\n{scope}\n{hashlib.sha256(canonical_request.encode()).hexdigest()}"
    )
    key = hmac.new(("AWS4" + secret_key).encode(), date_stamp.encode(), hashlib.sha256).digest()
    key = hmac.new(key, region.encode(), hashlib.sha256).digest()
    key = hmac.new(key, service.encode(), hashlib.sha256).digest()
    key = hmac.new(key, b"aws4_request", hashlib.sha256).digest()
    signature = hmac.new(key, string_to_sign.encode(), hashlib.sha256).hexdigest()
    return (
        f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, "
        f"SignedHeaders={signed}, Signature={signature}"
    )


def _object_uri(key):
    if not isinstance(key, str) or key == "" or any(ch in key for ch in "\r\n\x00"):
        raise DataError("对象 key 非法")
    return f"/{PIKE_BUCKET}/" + "/".join(_aws_encode(part) for part in key.split("/"))


def _s3_error(status, payload):
    code = message = ""
    try:
        root = ET.fromstring(payload or b"")
    except ET.ParseError:
        root = None
    if root is not None:
        for el in root.iter():
            name = el.tag.split("}")[-1]
            if name == "Code" and el.text and not code:
                code = el.text.strip()
            elif name == "Message" and el.text and not message:
                message = el.text.strip()
    detail = ": ".join(part for part in (code, message) if part)
    return f"HTTP {status}" + (f"（{detail}）" if detail else "")


class S3Client:
    """访问本机 RustFS 的 path-style S3。签名与 install.sh 创建 pike 桶一致。"""

    def __init__(self, host, port, access_key, secret_key):
        self.host = host
        self.port = int(port)
        self.access_key = access_key
        self.secret_key = secret_key

    def host_header(self):
        if self.port == 80:
            return self.host
        return f"{self.host}:{self.port}"

    def request(self, method, uri, query=None, body=b"", content_type=None,
                body_path=None, payload_hash=None, dest_path=None, timeout=120):
        query = query or {}
        if body_path is not None:
            payload_hash = payload_hash or _sha256_file(body_path)
            length = Path(body_path).stat().st_size
            payload = None
        else:
            if isinstance(body, str):
                body = body.encode()
            payload = body
            payload_hash = hashlib.sha256(payload).hexdigest()
            length = len(payload)
        amz_date = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        signed_map = {
            "host": self.host_header(),
            "x-amz-content-sha256": payload_hash,
            "x-amz-date": amz_date,
        }
        if content_type:
            signed_map["content-type"] = content_type
        authorization = sign_aws4(
            method=method, uri=uri, query=query, headers=signed_map,
            payload_hash=payload_hash, access_key=self.access_key,
            secret_key=self.secret_key, amz_date=amz_date,
        )
        send = {
            "Host": signed_map["host"],
            "x-amz-date": amz_date,
            "x-amz-content-sha256": payload_hash,
            "Authorization": authorization,
        }
        if content_type:
            send["Content-Type"] = content_type
        target = uri + (("?" + _canonical_query(query)) if query else "")
        conn = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        try:
            conn.putrequest(method, target, skip_host=True, skip_accept_encoding=True)
            if method in ("PUT", "POST"):
                send["Content-Length"] = str(length)
            for key, value in send.items():
                conn.putheader(key, value)
            conn.endheaders()
            if body_path is not None:
                with open(body_path, "rb") as handle:
                    while True:
                        chunk = handle.read(1 << 20)
                        if not chunk:
                            break
                        conn.send(chunk)
            elif payload and method in ("PUT", "POST"):
                conn.send(payload)
            response = conn.getresponse()
            status = response.status
            headers = response.headers
            if dest_path is not None and status == 200:
                with open(dest_path, "wb") as out:
                    while True:
                        chunk = response.read(1 << 20)
                        if not chunk:
                            break
                        out.write(chunk)
                return status, b"", headers
            return status, response.read(1 << 20), headers
        except DataError:
            raise
        except OSError as exc:
            raise DataError(f"连接 RustFS 失败（{self.host}:{self.port}）: {exc}") from exc
        finally:
            conn.close()


def _rustfs_endpoint(env):
    port_text = env.get("RUSTFS_PORT") or "9000"
    if not port_text.isdigit() or not 1 <= int(port_text) <= 65535:
        raise DataError(f"RUSTFS_PORT 非法: {port_text}")
    bind = env.get("RUSTFS_BIND_ADDRESS") or "0.0.0.0"
    host = "127.0.0.1" if bind in ("0.0.0.0", "::", "") else bind
    return host, int(port_text)


def _pike_client(target):
    env = target_env(target)
    access_key = env.get("RUSTFS_ACCESS_KEY", "")
    secret_key = env.get("RUSTFS_SECRET_KEY", "")
    if not access_key or not secret_key:
        raise DataError("部署目录 .env 缺少 RUSTFS_ACCESS_KEY 或 RUSTFS_SECRET_KEY")
    host, port = _rustfs_endpoint(env)
    return S3Client(host, port, access_key, secret_key)


def _local_name(tag):
    return tag.split("}")[-1]


def _parse_list(payload):
    try:
        root = ET.fromstring(payload)
    except ET.ParseError as exc:
        raise DataError("RustFS 返回的对象列表无法解析") from exc
    keys = []
    truncated = False
    token = ""
    for el in list(root):
        name = _local_name(el.tag)
        if name == "Contents":
            key = ""
            for child in list(el):
                if _local_name(child.tag) == "Key":
                    key = child.text or ""
            if key:
                keys.append(key)
        elif name == "IsTruncated":
            truncated = (el.text or "").strip().lower() == "true"
        elif name == "NextContinuationToken" and el.text:
            token = el.text
    return keys, truncated, token


def _list_pike(client):
    keys = []
    token = ""
    seen = set()
    while True:
        query = {"list-type": "2", "max-keys": "1000"}
        if token:
            if token in seen:
                raise DataError("列举 pike 对象时分页没有前进")
            seen.add(token)
            query["continuation-token"] = token
        status, body, _headers = client.request("GET", f"/{PIKE_BUCKET}", query=query, timeout=120)
        if status != 200:
            raise DataError(f"列举存储桶 pike 失败: {_s3_error(status, body)}")
        page, truncated, token = _parse_list(body)
        keys.extend(page)
        if len(keys) > 1_000_000:
            raise DataError("pike 对象超过 100 万，已中止")
        if not truncated:
            return keys
        if not token:
            raise DataError("列举 pike 对象时缺少 continuation-token")


def _bucket_exists(client):
    status, body, _headers = client.request(
        "GET", f"/{PIKE_BUCKET}", query={"list-type": "2", "max-keys": "1"}, timeout=60)
    if status == 200:
        return True
    if status == 404:
        return False
    raise DataError(f"访问存储桶 pike 失败: {_s3_error(status, body)}")


def _ensure_bucket(client):
    if _bucket_exists(client):
        return
    status, body, _headers = client.request("PUT", f"/{PIKE_BUCKET}", body=b"", timeout=60)
    if status not in (200, 409):
        raise DataError(f"创建存储桶 pike 失败: {_s3_error(status, body)}")


def _safe_content_type(value):
    value = (value or "application/octet-stream").split(";")[0].strip().lower()
    if not re.fullmatch(r"[a-z0-9!#$&^_.+-]+/[a-z0-9!#$&^_.+-]+", value):
        return "application/octet-stream"
    return value


def _service_was_running(container):
    proc = _run(["docker", "inspect", "-f", "{{.State.Running}}", container], timeout=20)
    if proc.returncode == 0:
        return (proc.stdout or b"").strip() == b"true"
    err = (proc.stderr or b"").decode("utf-8", "replace").lower()
    if "no such object" in err or "no such container" in err:
        return False
    raise DataError(f"无法查询容器 {container}: {_tail(proc.stderr or proc.stdout)}")


def _with_service_stopped(target, service, container, work):
    """服务在跑就先停，work 结束后再拉起。没在跑则只执行 work。"""
    running = _service_was_running(container)
    if running:
        proc = _run(["docker", "compose", "stop", service], cwd=target, timeout=180)
        if proc.returncode != 0:
            raise DataError(f"停止 {service} 失败: {_tail(proc.stderr or proc.stdout)}")
    try:
        result = work()
    except Exception as exc:
        if running:
            proc = _run(["docker", "compose", "start", service], cwd=target, timeout=180)
            if proc.returncode != 0:
                raise DataError(
                    f"{exc}；且重新启动 {service} 失败: {_tail(proc.stderr or proc.stdout)}"
                ) from exc
        raise
    if running:
        proc = _run(["docker", "compose", "start", service], cwd=target, timeout=180)
        if proc.returncode != 0:
            raise DataError(
                f"数据已处理，但重新启动 {service} 失败: {_tail(proc.stderr or proc.stdout)}。请到服务页手动启动"
            )
    return result


def _chown_tree(path, uid, gid):
    try:
        os.chown(path, uid, gid)
        for root, dirs, files in os.walk(path):
            for name in list(dirs) + list(files):
                os.chown(os.path.join(root, name), uid, gid)
    except OSError as exc:
        raise DataError(f"无法设置数据目录属主（控制台需要 root 运行）: {exc}") from exc


def replace_volume(dest: Path, src: Path):
    """用 src 的内容替换 dest，并保留 dest 原有的属主。"""
    if not src.is_dir():
        raise DataError("备份里没有数据目录")
    if not dest.parent.is_dir():
        raise DataError(f"找不到上级目录 {dest.parent}")
    if dest.exists() and not dest.is_dir():
        raise DataError(f"{dest} 不是目录")
    if dest.exists():
        uid, gid = dest.stat().st_uid, dest.stat().st_gid
    else:
        uid, gid = dest.parent.stat().st_uid, dest.parent.stat().st_gid
    staging = dest.parent / f".{dest.name}.staging-import"
    backup = dest.parent / f".{dest.name}.bak-import"
    if staging.exists():
        shutil.rmtree(staging)
    if backup.exists():
        shutil.rmtree(backup)
    shutil.copytree(src, staging, symlinks=False)
    try:
        _chown_tree(staging, uid, gid)
        if dest.exists():
            dest.rename(backup)
        staging.rename(dest)
    except Exception:
        if not dest.exists() and backup.exists():
            backup.rename(dest)
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        raise
    if backup.exists():
        shutil.rmtree(backup, ignore_errors=True)


def _tree_fingerprint(root: Path):
    files = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        current = Path(dirpath)
        for name in dirnames:
            path = current / name
            if path.is_symlink():
                raise DataError(f"数据目录含符号链接，已中止: {path.name}")
        for name in filenames:
            path = current / name
            if path.is_symlink():
                raise DataError(f"数据目录含符号链接，已中止: {path.name}")
            files.append((path.relative_to(root).as_posix(), _sha256_file(path)))
    files.sort()
    digest = hashlib.sha256()
    for rel, file_hash in files:
        digest.update(rel.encode("utf-8"))
        digest.update(b"\0")
        digest.update(file_hash.encode("ascii"))
        digest.update(b"\n")
    return digest.hexdigest(), len(files)


def _add_bytes(tar, arcname, data):
    info = tarfile.TarInfo(arcname)
    info.size = len(data)
    info.mtime = int(datetime.now(timezone.utc).timestamp())
    info.mode = 0o644
    tar.addfile(info, io.BytesIO(data))


def _add_dir(tar, arcname):
    info = tarfile.TarInfo(arcname.rstrip("/") + "/")
    info.type = tarfile.DIRTYPE
    info.mode = 0o755
    info.mtime = int(datetime.now(timezone.utc).timestamp())
    tar.addfile(info)


def _add_manifest(tar, manifest):
    raw = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode()
    _add_bytes(tar, "manifest.json", raw)


def _add_tree(tar, src: Path, prefix: str):
    for dirpath, dirnames, filenames in os.walk(src):
        dirnames.sort()
        filenames.sort()
        current = Path(dirpath)
        kept = []
        for name in dirnames:
            path = current / name
            if path.is_symlink():
                raise DataError(f"数据目录含符号链接，已中止: {path.name}")
            kept.append(name)
        dirnames[:] = kept
        rel = current.relative_to(src).as_posix()
        if rel != ".":
            _add_dir(tar, f"{prefix}/{rel}")
        for name in filenames:
            path = current / name
            if path.is_symlink():
                raise DataError(f"数据目录含符号链接，已中止: {path.name}")
            tar.add(path, arcname=f"{prefix}/{path.relative_to(src).as_posix()}", recursive=False)


def _dump_looks_valid(path: Path):
    size = path.stat().st_size
    if size < 32:
        return False
    with path.open("rb") as handle:
        head = handle.read(8192)
        handle.seek(max(0, size - 4096))
        tail = handle.read()
    if b"Dump completed" in tail:
        return True
    return b"CREATE DATABASE" in head or b"MariaDB dump" in head or b"MySQL dump" in head


def _check_member(member):
    name = member.name.replace("\\", "/")
    if name.startswith("/") or name.startswith("../"):
        raise DataError("压缩包路径非法")
    stripped = name[2:] if name.startswith("./") else name
    parts = [part for part in stripped.split("/") if part]
    if not parts or any(part == ".." for part in parts):
        raise DataError("压缩包路径非法")
    if member.issym() or member.islnk() or member.isdev() or member.isfifo():
        raise DataError("压缩包含链接或特殊文件，已拒绝")
    rel = "/".join(parts)
    if rel in _ARCHIVE_FILES:
        if not member.isfile():
            raise DataError("压缩包结构非法")
        return
    if rel in ("volume", "objects"):
        if not member.isdir():
            raise DataError("压缩包结构非法")
        return
    if rel.startswith("volume/") or rel.startswith("objects/"):
        if member.isdir() or member.isfile():
            return
        raise DataError("压缩包结构非法")
    raise DataError(f"压缩包含未预期的内容: {rel}")


def _extract_archive(archive_path, dest: Path):
    try:
        tar = tarfile.open(archive_path, "r:gz")
    except tarfile.TarError as exc:
        raise DataError("不是有效的备份压缩包") from exc
    with tar:
        members = tar.getmembers()
        total = 0
        for member in members:
            _check_member(member)
            if member.isfile():
                total += member.size
                if total > MAX_UPLOAD["data"]:
                    raise DataError("备份解压后超过大小上限")
        try:
            tar.extractall(dest, members=members, filter="data")
        except TypeError:
            tar.extractall(dest, members=members)
    manifest_path = dest / "manifest.json"
    if not manifest_path.is_file():
        raise DataError("压缩包缺少 manifest.json")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise DataError("manifest.json 无法解析") from exc
    if manifest.get("product") != "cict-ops" or manifest.get("version") != 1:
        raise DataError("不是本控制台支持的备份文件")
    if manifest.get("kind") not in DATA_KINDS or manifest.get("layout") != _LAYOUT.get(manifest.get("kind")):
        raise DataError("备份类型无法识别")
    return manifest


def _export_filename(kind):
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"cict-{kind}-{stamp}.tar.gz"


def _export_mariadb(target, dest_tar):
    base = _require_target(target)
    if not _service_was_running("cict-mariadb"):
        raise DataError("MariaDB 未在运行，无法导出。请先在服务页启动 mariadb")
    fd, name = tempfile.mkstemp(prefix="cict-mariadb-", suffix=".sql")
    os.close(fd)
    sql = Path(name)
    try:
        with sql.open("wb") as out:
            proc = _run(
                ["docker", "compose", "exec", "-T", "mariadb", "sh", "-c", _MARIADB_DUMP_CMD],
                cwd=base, timeout=3600, stdout=out,
            )
        if proc.returncode != 0:
            raise DataError(f"mariadb-dump 失败: {_tail(proc.stderr or proc.stdout)}")
        if not _dump_looks_valid(sql):
            raise DataError("mariadb-dump 没有产出有效的 SQL 备份")
        manifest = _base_manifest("mariadb", "sql")
        manifest["payload"] = "dump.sql"
        manifest["payload_sha256"] = _sha256_file(sql)
        with tarfile.open(dest_tar, "w:gz") as tar:
            _add_manifest(tar, manifest)
            tar.add(sql, arcname="dump.sql", recursive=False)
    finally:
        sql.unlink(missing_ok=True)


def _import_mariadb(target, extract: Path, manifest):
    sql = extract / "dump.sql"
    if not sql.is_file():
        raise DataError("备份中缺少 dump.sql")
    if _sha256_file(sql) != manifest.get("payload_sha256"):
        raise DataError("备份校验失败（dump.sql 与 manifest 不一致）")
    base = _require_target(target)
    if not _service_was_running("cict-mariadb"):
        raise DataError("MariaDB 未在运行，无法导入。请先在服务页启动 mariadb")
    cict_running = _service_was_running("cict-app")

    def work():
        with sql.open("rb") as handle:
            proc = _run(
                ["docker", "compose", "exec", "-T", "mariadb", "sh", "-c", _MARIADB_RESTORE_CMD],
                cwd=base, timeout=3600, stdin=handle,
            )
        if proc.returncode != 0:
            raise DataError(f"mariadb 导入失败: {_tail(proc.stderr or proc.stdout)}")

    _with_service_stopped(base, "cict", "cict-app", work)
    if cict_running:
        return "已用备份覆盖同名数据库，并重新启动 cict"
    return "已用备份覆盖同名数据库"


def _export_volume(target, kind, dest_tar):
    base = _require_target(target)
    spec = VOLUME_KINDS[kind]
    root = base / spec["rel"]
    if not root.is_dir():
        raise DataError(f"找不到 {spec['rel']}，请确认这项数据目录已经初始化")

    def work():
        digest, count = _tree_fingerprint(root)
        manifest = _base_manifest(kind, "volume")
        manifest["volume"] = spec["rel"]
        manifest["payload_sha256"] = digest
        manifest["file_count"] = count
        with tarfile.open(dest_tar, "w:gz") as tar:
            _add_manifest(tar, manifest)
            _add_dir(tar, "volume")
            _add_tree(tar, root, "volume")

    _with_service_stopped(base, spec["service"], spec["container"], work)


def _import_volume(target, kind, extract: Path, manifest):
    base = _require_target(target)
    spec = VOLUME_KINDS[kind]
    if manifest.get("volume") != spec["rel"]:
        raise DataError("备份与目标数据目录不一致")
    src = extract / "volume"
    if not src.is_dir():
        if manifest.get("file_count") == 0:
            src.mkdir()
        else:
            raise DataError("备份中缺少数据目录")
    digest, count = _tree_fingerprint(src)
    if digest != manifest.get("payload_sha256") or count != manifest.get("file_count"):
        raise DataError("备份校验失败（持久化文件与 manifest 不一致）")
    dest = base / spec["rel"]

    def work():
        replace_volume(dest, src)

    _with_service_stopped(base, spec["service"], spec["container"], work)
    return f"已用备份替换 {spec['rel']}，并重新处理 {spec['service']} 的运行状态"


def _export_rustfs(target, dest_tar):
    _require_target(target)
    client = _pike_client(target)
    if not _bucket_exists(client):
        raise DataError("存储桶 pike 不存在。安装完成时会自动创建；也可按部署文档手工创建后再导出")
    keys = _list_pike(client)
    records = []
    with tarfile.open(dest_tar, "w:gz") as tar:
        for index, key in enumerate(keys, start=1):
            fd, name = tempfile.mkstemp(prefix="cict-obj-")
            os.close(fd)
            obj_path = Path(name)
            try:
                status, body, headers = client.request(
                    "GET", _object_uri(key), dest_path=str(obj_path), timeout=600)
                if status != 200:
                    raise DataError(f"下载对象失败 {key}: {_s3_error(status, body)}")
                digest = _sha256_file(obj_path)
                content_type = _safe_content_type(headers.get("Content-Type") if headers else "")
                member = f"objects/{index:06d}"
                tar.add(obj_path, arcname=member, recursive=False)
                records.append({
                    "key": key,
                    "member": member,
                    "size": obj_path.stat().st_size,
                    "content_type": content_type,
                    "sha256": digest,
                })
            finally:
                obj_path.unlink(missing_ok=True)
        raw = (json.dumps(records, ensure_ascii=False) + "\n").encode()
        manifest = _base_manifest("rustfs", "s3")
        manifest["bucket"] = PIKE_BUCKET
        manifest["object_count"] = len(records)
        manifest["payload_sha256"] = hashlib.sha256(raw).hexdigest()
        _add_bytes(tar, "objects.json", raw)
        _add_manifest(tar, manifest)


def _member_file(extract: Path, member):
    if not re.fullmatch(r"objects/\d{6}", member or ""):
        raise DataError("备份对象清单非法")
    path = (extract / member).resolve()
    if path.parent != (extract / "objects").resolve() or not path.is_file():
        raise DataError("备份对象路径非法")
    return path


def _import_rustfs(target, extract: Path, manifest):
    if manifest.get("bucket") != PIKE_BUCKET:
        raise DataError("备份不是存储桶 pike")
    meta_path = extract / "objects.json"
    if not meta_path.is_file():
        raise DataError("备份中缺少 objects.json")
    raw = meta_path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != manifest.get("payload_sha256"):
        raise DataError("备份校验失败（objects.json 与 manifest 不一致）")
    try:
        objects = json.loads(raw.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise DataError("objects.json 无法解析") from exc
    if not isinstance(objects, list) or len(objects) != manifest.get("object_count"):
        raise DataError("备份校验失败（对象数量与 manifest 不一致）")
    _require_target(target)
    client = _pike_client(target)
    _ensure_bucket(client)
    seen = set()
    for obj in objects:
        if not isinstance(obj, dict):
            raise DataError("备份对象清单非法")
        key = obj.get("key")
        if key in seen:
            raise DataError(f"备份中有重复对象: {key}")
        path = _member_file(extract, obj.get("member"))
        if path.stat().st_size != obj.get("size") or _sha256_file(path) != obj.get("sha256"):
            raise DataError(f"对象校验失败: {key}")
        status, body, _headers = client.request(
            "PUT", _object_uri(key), body_path=str(path), payload_hash=obj.get("sha256"),
            content_type=_safe_content_type(obj.get("content_type")), timeout=600,
        )
        if status not in (200, 204):
            raise DataError(f"写回对象失败 {key}: {_s3_error(status, body)}")
        seen.add(key)
    removed = 0
    for key in _list_pike(client):
        if key in seen:
            continue
        status, body, _headers = client.request("DELETE", _object_uri(key), timeout=120)
        if status not in (200, 204, 404):
            raise DataError(f"删除多余对象失败 {key}: {_s3_error(status, body)}")
        removed += 1
    return f"已把 {len(seen)} 个对象写回存储桶 pike（同名 key 已覆盖），并删除备份中不存在的 {removed} 个对象"


def export_data(target, kind):
    if kind not in DATA_KIND_ORDER:
        return None, None, "未知的数据类型"
    if JOB.running:
        return None, None, "已有任务在运行，请等它结束"
    if not DATA_LOCK.acquire(blocking=False):
        return None, None, "已有数据导出或导入在进行"
    path = None
    try:
        fd, name = tempfile.mkstemp(prefix=f"cict-{kind}-", suffix=".tar.gz")
        os.close(fd)
        path = Path(name)
        if kind == "mariadb":
            _export_mariadb(target, path)
        elif kind in VOLUME_KINDS:
            _export_volume(target, kind, path)
        else:
            _export_rustfs(target, path)
        return path, _export_filename(kind), None
    except DataError as exc:
        if path is not None:
            path.unlink(missing_ok=True)
        return None, None, str(exc)
    except Exception as exc:  # noqa: BLE001
        if path is not None:
            path.unlink(missing_ok=True)
        return None, None, f"导出失败: {exc}"
    finally:
        DATA_LOCK.release()


def import_data(target, kind, upload_path):
    if kind not in DATA_KIND_ORDER:
        return {"ok": False, "error": "未知的数据类型"}
    if JOB.running:
        return {"ok": False, "error": "已有任务在运行，请等它结束"}
    if not DATA_LOCK.acquire(blocking=False):
        return {"ok": False, "error": "已有数据导出或导入在进行"}
    extract = None
    try:
        extract = Path(tempfile.mkdtemp(prefix="cict-import-"))
        manifest = _extract_archive(upload_path, extract)
        if manifest.get("kind") != kind:
            other = DATA_KINDS[manifest["kind"]]["label"]
            return {"ok": False, "error": f"这个文件是{other}的备份，不能导入到{DATA_KINDS[kind]['label']}"}
        if kind == "mariadb":
            note = _import_mariadb(target, extract, manifest)
        elif kind in VOLUME_KINDS:
            note = _import_volume(target, kind, extract, manifest)
        else:
            note = _import_rustfs(target, extract, manifest)
        return {"ok": True, "note": note, "overwrite": DATA_KINDS[kind]["overwrite"]}
    except DataError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"导入失败: {exc}"}
    finally:
        if extract is not None:
            shutil.rmtree(extract, ignore_errors=True)
        DATA_LOCK.release()


# ===== HTTP 服务 =====
HTML = r"""<!DOCTYPE html>
<html lang="zh"><head><meta charset="utf-8">
<title>CICT 运维控制台</title>
<style>
 body{font-family:system-ui,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;margin:0;background:#f4f6f8;color:#1f2937;padding-bottom:46px}
 header{background:#111827;color:#fff;padding:14px 24px;display:flex;gap:12px;align-items:center;flex-wrap:wrap}
 header h1{font-size:17px;margin:0;font-weight:600}
 .badge{font-size:12px;padding:2px 10px;border-radius:10px;background:#374151}
 .badge.ok{background:#059669}.badge.warn{background:#b45309}
 nav{display:flex;gap:4px;padding:0 24px;background:#fff;border-bottom:1px solid #e5e7eb}
 nav button{border:none;background:none;padding:12px 18px;font-size:14px;cursor:pointer;color:#6b7280;border-bottom:2px solid transparent}
 nav button.active{color:#111827;border-bottom-color:#2563eb;font-weight:600}
 main{padding:24px;max-width:1060px;margin:0 auto}
 .card{background:#fff;border:1px solid #e5e7eb;border-radius:8px;padding:20px;margin-bottom:16px}
 .card h2{font-size:15px;margin:0 0 14px;color:#111827}
 .grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:12px}
 .field label{display:block;font-size:12px;color:#6b7280;margin-bottom:4px}
 .field input{width:100%;box-sizing:border-box;padding:7px 9px;border:1px solid #d1d5db;border-radius:6px;font-size:13px;font-family:inherit}
 .field input.bad{border-color:#dc2626;background:#fef2f2}
 .field .row{display:flex;gap:6px}
 .mini{font-size:12px;padding:6px 10px;border:1px solid #d1d5db;background:#f9fafb;border-radius:6px;cursor:pointer;white-space:nowrap}
 .mini:hover{background:#eff6ff;border-color:#93c5fd}
 .mini.danger{color:#b91c1c}
 .btn{padding:9px 20px;border:none;border-radius:6px;background:#2563eb;color:#fff;font-size:14px;cursor:pointer}
 .btn:disabled{background:#9ca3af;cursor:not-allowed}
 .btn.green{background:#059669}.btn.orange{background:#ea580c}
 select{padding:7px 9px;border:1px solid #d1d5db;border-radius:6px;font-size:13px;background:#fff;color:#1f2937;font-family:inherit}
 pre#svclog{background:#0b1021;color:#d1fae5;font-size:12px;line-height:1.55;padding:14px;border-radius:8px;
   height:420px;overflow-y:auto;white-space:pre-wrap;word-break:break-all}
 table{width:100%;border-collapse:collapse;font-size:13px}
 td,th{padding:8px 10px;border-bottom:1px solid #e5e7eb;text-align:left;vertical-align:top}
 .st{font-weight:700}.st.ok{color:#059669}.st.bad{color:#dc2626}
 details{margin-top:14px}summary{cursor:pointer;font-size:13px;color:#374151}
 textarea{width:100%;box-sizing:border-box;font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12px;
   min-height:180px;padding:8px;border:1px solid #d1d5db;border-radius:6px}
 textarea.mod{border-color:#f59e0b;background:#fffbeb}
 .hint{font-size:12px;color:#6b7280;margin-top:10px;line-height:1.7}
 .machine{border:1px solid #e5e7eb;border-radius:8px;padding:14px;margin:12px 0;background:#fafafa}
 .machine h3{font-size:14px;margin:0 0 10px}
 #rm-hint{white-space:pre-wrap}
 #fleet-bar{display:flex;gap:10px;align-items:center;flex-wrap:wrap;padding:10px 24px;background:#fff;border-bottom:1px solid #e5e7eb}
 #fleet-summary{font-size:13px;color:#374151;flex:1;min-width:240px;line-height:1.6}
 .steps{display:flex;gap:8px;flex-wrap:wrap;margin:0 0 14px;padding:0;list-style:none}
 .steps li{font-size:13px;background:#eff6ff;color:#1e3a8a;border-radius:999px;padding:4px 10px}
 .warnbox{background:#fffbeb;border:1px solid #fcd34d;color:#92400e;font-size:12px;padding:8px 12px;border-radius:6px;margin-top:10px;display:none}
 .warnbox.show{display:block}
 #drawer{position:fixed;left:0;right:0;bottom:0;background:#111827;color:#e5e7eb;z-index:40}
 #drawer .bar{display:flex;gap:10px;align-items:center;padding:8px 24px;cursor:pointer;font-size:13px}
 #drawer pre{background:#0b1021;color:#d1fae5;font-size:12px;line-height:1.5;padding:12px 24px;height:240px;
   overflow-y:auto;white-space:pre-wrap;word-break:break-all;margin:0}
 .up{border:2px dashed #d1d5db;border-radius:8px;padding:14px;font-size:13px;color:#374151;margin-bottom:10px}
 .up input[type=file]{font-size:12px}
 #gate{position:fixed;inset:0;background:rgba(17,24,39,.85);z-index:99;display:none;align-items:center;justify-content:center}
 #gate .box{background:#fff;border-radius:10px;padding:28px;width:340px}
 #toast{position:fixed;bottom:60px;right:24px;background:#111827;color:#fff;padding:10px 18px;border-radius:8px;font-size:13px;display:none;z-index:50}
 a{color:#2563eb}
</style></head><body>
<header><h1>CICT 运维控制台</h1>
 <span class="badge" id="mode"></span><span class="badge" id="root"></span>
 <span class="badge" id="token-state"></span>
 <span class="badge" id="ver" style="margin-left:auto"></span></header>
<nav><button class="active" data-tab="deploy">① 部署</button>
 <button data-tab="run">② 运行</button>
 <button data-tab="data">③ 数据</button>
 <button data-tab="change">④ 变更</button></nav>
<div id="fleet-bar">
 <button class="btn" id="add-machine" type="button" onclick="addMachine()">添加机器</button>
 <div id="fleet-summary">先添加机器。一台把 MariaDB、RustFS、RabbitMQ、app 都勾上就是全套；多台就按机器拆开。部署时用 hostname -I 识别每台 IP，密码从 /etc/cict/secrets.env 或部署目录 .env 回读到装 app 的机器，不用手填。</div>
</div>
<main>

<section id="tab-deploy">
 <ol class="steps"><li>1. 添加机器</li><li>2. 勾选组件和安装方式</li><li>3. 按清单部署</li></ol>
 <div class="card"><h2>要安装的机器</h2>
  <div class="hint">点上方「添加机器」。每台填写主机、SSH 用户、私钥、系统、安装方式和组件。组件仍是 MariaDB、RustFS、RabbitMQ、app。app 含 Redis、后端和 Nginx，不拆开。一台四个都勾上就是全套。Docker 在线时 JAR 和前端 zip 可以留空：先装 MariaDB、Redis、RabbitMQ、RustFS 和 Nginx，Nginx 放示例页，不启动业务容器。部署时 SSH 执行 <code>hostname -I</code>，取第一个非回环 IPv4，当作数据库、队列和 RustFS 的地址，不用手填。密码写在 <code>/etc/cict/secrets.env</code>（直装）或部署目录 <code>.env</code>（Docker），再自动读回来写到装 app 的那台。同一台 Docker 用 mariadb、rabbitmq、rustfs 服务名。私钥只填本机路径。</div>
  <div id="rm-machines"></div>
  <div style="display:flex;gap:10px;flex-wrap:wrap;margin-top:12px">
   <button class="btn" onclick="runRemote(true)">查看将执行的命令</button>
   <button class="btn orange" id="act-deploy" onclick="runRemote(false)">按清单部署</button>
  </div>
  <div class="hint" id="rm-hint">Ubuntu 22.04 和 24.04 都可以在线直装、离线直装或 Docker。22.04 在线按 jammy 软件源安装。Rocky 没有直装包，在线和离线都走 Docker。</div>
 </div>
 <div class="card"><h2>只在这台运维机上用 Docker 安装</h2>
  <div class="grid" id="online-box" style="display:none"></div>
  <label style="font-size:13px"><input type="checkbox" id="skip-engine"> 已安装 Docker，跳过 Engine 安装（--skip-engine）</label>
  <div class="grid" style="margin-top:12px">
   <div class="field"><label>Docker apt 源基地址（留空自动探测）</label>
    <input id="k:docker_apt_mirror" type="text" placeholder="https://mirrors.aliyun.com/docker-ce"></div>
   <div class="field"><label>镜像加速器（留空自动探测）</label>
    <input id="k:registry_mirror" type="text" placeholder="https://<你的镜像加速地址>"></div>
  </div><br>
  <button class="btn orange" onclick="runInstall()">执行安装/升级</button>
  <span class="hint" id="runstate" style="display:inline;margin-left:12px"></span>
  <div class="hint">与命令行重跑 install.sh 等价：保留已有密码与数据。JAR 和前端 zip 都不是必填。留空时先装 MariaDB、Redis、RabbitMQ、RustFS 和 Nginx，Nginx 放示例页，不启动业务容器。之后再补 JAR、前端和版本号重跑。本机组件在「变更」页的 <code>COMPOSE_PROFILES</code>。</div>
 </div>
 <div class="card"><h2>只在这台运维机上直装</h2>
  <div class="field" style="max-width:420px"><label>直装方式</label>
   <select id="direct-mode" onchange="toggleDirect()">
    <option value="online">在线：本机联网直装</option>
    <option value="offline">离线：用已解压的 installer/offline 包执行 install-offline.sh</option>
    <option value="offline-build">离线制包：在联网机器上执行 build-offline.sh</option>
   </select></div>
  <div class="grid" id="direct-fields"></div>
  <button class="btn orange" onclick="runDirect()">执行直装</button>
  <div class="hint" id="direct-hint"></div>
 </div>
 <div class="card"><h2>在本机打直装离线包</h2>
  <div class="hint">在这台运维机上打包，不必换成目标系统。可选 Ubuntu 22.04 或 24.04。Rocky 不在这里打。打包使用临时 apt 目录，不改本机软件源。产物在 <code>installer/offline/dist/</code>。</div>
  <div class="grid">
   <div class="field"><label>要打的系统</label>
    <select id="pk-os">
     <option value="ubuntu-22.04">Ubuntu 22.04</option>
     <option value="ubuntu-24.04" selected>Ubuntu 24.04</option>
    </select></div>
   <div class="field"><label>版本标记</label><input id="pk-tag" type="text" placeholder="20261214" autocomplete="off"></div>
  </div>
  <div style="display:flex;gap:10px;flex-wrap:wrap;margin-top:12px">
   <button class="btn" onclick="runPack(true)">查看打包计划</button>
   <button class="btn orange" onclick="runPack(false)">在本机开始打包</button>
  </div>
  <div class="hint" id="pk-hint">22.04 打出来的包使用 install-offline-2204.sh；24.04 使用修好的 install-offline-2404.sh。</div>
 </div>
</section>

<section id="tab-run" style="display:none">
 <div class="card"><h2>本机状态</h2><div class="grid" id="ov-deploy"></div>
  <div style="display:flex;gap:10px;margin-top:14px;flex-wrap:wrap">
   <button class="btn" id="act-refresh" onclick="refreshRun()">刷新状态</button>
   <button class="btn" onclick="doVerify()">健康验证</button>
   <span class="hint" id="docker-info" style="display:inline;margin:0"></span></div>
  <table id="vtab" style="margin-top:14px;display:none"><thead><tr><th>检查项</th><th style="width:80px">状态</th><th>详情</th></tr></thead><tbody></tbody></table>
 </div>
 <div class="card"><h2>访问地址总表</h2><table id="ov-urls"><thead><tr><th>名称</th><th>地址</th><th>说明</th></tr></thead><tbody></tbody></table></div>
 <div class="card"><h2>服务状态</h2>
  <table id="stab"><thead><tr><th>服务</th><th>容器</th><th style="width:90px">状态</th><th>健康</th><th>重启</th><th>已运行</th><th>端口映射</th></tr></thead><tbody></tbody></table>
  <table id="ptab" style="margin-top:10px"><thead><tr><th>端口检测</th><th>地址</th><th style="width:90px">状态</th></tr></thead><tbody></tbody></table>
  <div class="hint">显示"容器不存在"表示尚未安装或容器未创建。</div></div>
 <div class="card"><h2>本机服务</h2>
  <div style="display:flex;gap:12px;align-items:center;flex-wrap:wrap">
   <button class="btn" onclick="loadServices()">立即刷新</button>
   <button class="btn green" onclick="applyChanges()">应用配置变更</button>
   <label style="font-size:13px"><input type="checkbox" id="auto-refresh" onchange="toggleAuto()"> 每 5 秒自动刷新</label>
  </div>
  <table id="ctab" style="margin-top:14px"><thead><tr><th>服务</th><th>容器</th><th style="width:90px">状态</th><th>健康</th><th>重启</th><th>已运行</th><th style="width:230px">操作</th></tr></thead><tbody></tbody></table>
  <div class="hint">「重启」= <code>docker compose restart</code>（Java 进程重启，<b>不重读 .env</b>）；改配置后请到「变更」页点「应用变更」。
   启停只作用于本机启用的组件。没写进 COMPOSE_PROFILES 的显示为「本机未安装」，不会当成故障。</div>
  <table id="ptab2" style="margin-top:10px"><thead><tr><th>端口检测</th><th>地址</th><th style="width:90px">状态</th></tr></thead><tbody></tbody></table>
 </div>
 <div class="card"><h2>本机日志</h2>
  <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
   <select id="log-svc"></select>
   <select id="log-lines"><option>100</option><option selected>300</option><option>1000</option><option>2000</option></select>
   <button class="btn" onclick="loadLogs()">加载日志</button>
   <label style="font-size:13px"><input type="checkbox" id="log-follow" onchange="toggleFollow()"> 跟随（每 2 秒刷新）</label>
   <span class="hint" id="log-meta"></span>
  </div>
  <pre id="svclog" style="margin-top:12px">选择服务后点击"加载日志"。</pre>
  <div class="hint">来自 <code>docker logs --tail</code>（最多 2000 行），只读。跟随模式 = 每 2 秒重新拉取尾部。</div>
 </div>
 <div class="card"><h2>重启一台已装好的机器</h2>
  <div class="hint">选上面清单里的一台，读取它实际装了的组件，再重启。备份、导出在「数据」，更新在「变更」。</div>
  <div class="field" style="max-width:420px"><label>机器</label><select class="machine-pick" id="rm-manage-pick"></select></div>
  <button class="btn" onclick="probeRemote()">读取已装组件</button>
  <div class="manage-box" data-actions="restart" style="margin-top:12px"></div>
 </div>
</section>

<section id="tab-data" style="display:none">
 <div class="card"><h2>本机数据</h2>
  <button class="btn" id="act-export" onclick="loadDataKinds()">导出本机数据</button>
  <div class="hint">分别取出 MariaDB 数据、Redis 持久化、RabbitMQ 持久化、RustFS 桶 pike 的文件。
   四类分开导出、分开导入，文件是本页生成的 .tar.gz，不能交叉导入。导入会覆盖下面黄框里写明的内容，请先导出一份当前数据。</div>
 </div>
 <div id="data-cards"></div>
 <div class="card"><h2>从一台机器备份或导出</h2>
  <div class="hint">选清单里的一台。备份写在那台机器的 <code>/var/backups/cict/</code>；导出会再把文件取回这台运维机。本机上面的导出导入不走 SSH。</div>
  <div class="field" style="max-width:420px"><label>机器</label><select class="machine-pick"></select></div>
  <button class="btn" onclick="probeRemote()">读取已装组件</button>
  <div class="manage-box" data-actions="backup,export" style="margin-top:12px"></div>
 </div>
</section>

<section id="tab-change" style="display:none">
 <div class="card"><h2>本机部署参数（写入 .env）</h2>
  <div class="hint">多机部署的数据库、队列和 RustFS 地址不用在这里填，部署时按 hostname -I 写到装 app 的机器。这里改的是本机 Docker 的 .env。</div>
  <div class="grid" id="params"></div></div>
 <div class="card"><h2>密码（留空的项保持现有值不动）</h2>
  <div class="grid" id="secrets"></div>
  <button class="mini" onclick="fillRandomAll()">全部生成随机值</button>
  <button class="mini" onclick="toggleShow()">显示/隐藏密码</button>
  <div class="warnbox" id="dollar-warn">密码包含 $：Compose 的 .env 中需写成 $$，建议改用随机十六进制值</div>
  <div class="warnbox" id="env-invalid"></div>
 </div>
 <div class="card"><h2>部署目录配置文件（docker-compose / nginx / application.properties）</h2>
  <div id="tfiles"></div>
  <button class="btn" onclick="saveTargetFiles()">保存配置文件</button>
  <div class="hint">保存会先做 <code>docker compose config</code> / <code>nginx -t</code> 校验；改完还需要点下方「应用变更」让容器重建。</div>
 </div>
 <div class="card"><h2>应用变更</h2>
  <button class="btn green" id="act-apply" onclick="applyChanges()">应用变更（docker compose up -d）</button>
  <div class="hint">会重建配置有变化的容器（改 .env / 端口 / application.properties 后点这里）。
   注意：<b>重启容器不会重读 .env</b>——改 .env 必须走「应用变更」。任务输出见页面底部抽屉。</div>
 </div>
 <button class="btn" onclick="saveEnv()">保存 .env</button>
 <div class="hint">保存 .env 只写文件（权限 600），不重建容器；要生效点「应用变更」。</div>
 <div class="card needs-app"><h2>独立升级后端（JAR）</h2>
  <div class="up">选择新的后端 JAR 文件（Spring Boot 可执行 jar）：
   <input type="file" id="jar-file" accept=".jar"></div>
  <div class="field" style="max-width:420px"><label>新版本标签（写入镜像 tag，留空则用日期时间自动生成）</label>
   <input id="jar-tag" type="text" placeholder="如 20261111-1"></div>
  <button class="btn" onclick="upgradeBackend()">上传并升级后端</button>
  <div class="hint">流程：替换 <code>&lt;部署目录&gt;/cict/app.jar</code>（旧包自动备份，保留 3 份）→ 重建镜像 → 重建 cict 容器。构建约 1-3 分钟，输出见底部抽屉。</div>
 </div>
 <div class="card needs-app"><h2>独立升级前端</h2>
  <div class="up">选择前端产物 zip（根目录或 dist/ 下需含 index.html）：
   <input type="file" id="fe-file" accept=".zip"></div>
  <button class="btn" onclick="upgradeFrontend()">上传并升级前端</button>
  <div class="hint">同步到 <code>nginx/html</code>（bind mount 实时生效，无需重启）；完成后浏览器 Ctrl+F5 强刷。</div>
 </div>
 <div class="card"><h2>更新本控制台</h2>
  <div class="hint" id="upd-state">当前版本: <b id="upd-cur"></b></div>
  <div style="display:flex;gap:10px;margin-top:10px;flex-wrap:wrap">
   <button class="btn" onclick="updateCheck()">检查更新（GitHub）</button>
   <button class="btn green" id="upd-github-btn" style="display:none" onclick="updateApplyGithub()">一键更新到最新版</button>
  </div>
  <div class="up" style="margin-top:14px">内网/离线环境：上传新版 cict-installer.run 自更新：
   <input type="file" id="run-file" accept=".run">
   <button class="btn" onclick="updateApplyUpload()">上传并更新</button></div>
  <div class="hint">更新只覆盖控制台自身文件（gui/bundle/compose 模板），不动部署目录、.env 密码与访问令牌。</div>
 </div>
 <div class="card"><h2>更新一台已装好的机器上的组件</h2>
  <div class="hint">选清单里的一台，读取已装组件后再更新。Docker 会 pull 并重建该服务；直装要换版本时，回到「部署」用相同组件再装一次。</div>
  <div class="field" style="max-width:420px"><label>机器</label><select class="machine-pick"></select></div>
  <button class="btn" onclick="probeRemote()">读取已装组件</button>
  <div class="manage-box" data-actions="update" style="margin-top:12px"></div>
 </div>
</section>

</main>
<div id="drawer"><div class="bar" onclick="toggleDrawerBody()">
 <b>任务输出</b><span id="job-state" class="hint" style="color:#9ca3af;margin:0"></span>
 <span style="margin-left:auto" id="drawer-caret">收起 ▲</span></div>
 <pre id="joblog" style="display:none"></pre></div>
<div id="gate"><div class="box"><h3 style="margin:0 0 10px;font-size:15px">访问令牌</h3>
 <div class="field"><label>请输入 install.sh 输出的 token（或用带 ?token= 的 URL 访问）</label>
 <input id="gate-input" type="password"></div>
 <button class="btn" style="margin-top:10px" onclick="saveGateToken()">进入</button></div></div>
<div id="toast"></div>
<script>
let CFG=null, logFrom=0, timer=null, svcTimer=null, followTimer=null;
const $=id=>document.getElementById(id);
const TOKEN_KEY='cict_ops_token';
const qs=new URLSearchParams(location.search);
if(qs.get('token'))localStorage.setItem(TOKEN_KEY,qs.get('token'));
function tk(){return localStorage.getItem(TOKEN_KEY)||''}
function showGate(){$('gate').style.display='flex'}
function saveGateToken(){localStorage.setItem(TOKEN_KEY,$('gate-input').value.trim());location.search='';location.reload()}
async function api(path,opts={}){
 const headers=Object.assign({},opts.headers||{});
 if(tk())headers['X-Token']=tk();
 const r=await fetch(path,Object.assign({},opts,{headers:headers}));
 if(r.status===401){showGate();throw new Error('unauthorized')}
 return r}
function toast(m,ok=true){const t=$('toast');t.textContent=m;t.style.background=ok?'#059669':'#dc2626';t.style.display='block';setTimeout(()=>t.style.display='none',3200)}
const RANDOM_BYTES={MARIADB_ROOT_PASSWORD:24,MARIADB_PASSWORD:24,REDIS_PASSWORD:24,RABBITMQ_DEFAULT_PASS:24,RABBITMQ_ADMIN_PASSWORD:24,RUSTFS_ACCESS_KEY:16,RUSTFS_SECRET_KEY:32};
function rnd(n){const a=new Uint8Array(n);crypto.getRandomValues(a);return[...a].map(b=>b.toString(16).padStart(2,'0')).join('')}
const PAGES=['deploy','run','data','change'];
function showTab(name){
 if(PAGES.indexOf(name)<0) name='deploy';
 document.querySelectorAll('nav button').forEach(b=>b.classList.toggle('active', b.dataset.tab===name));
 PAGES.forEach(t=>{const el=$('tab-'+t); if(el) el.style.display=t===name?'':'none';});
 document.documentElement.dataset.page=name;
 if(name==='run'){loadOverview();loadServices();}
 if(name==='data')loadDataKinds();
}
function refreshRun(){loadOverview();loadServices();}
document.querySelectorAll('nav button').forEach(b=>b.onclick=()=>showTab(b.dataset.tab));
function field(k,label,val,secret){return `<div class="field"><label>${label}</label><div class="row">
 <input id="k:${k}" type="${secret?'password':'text'}" value="${String(val).replace(/"/g,'&quot;')}" autocomplete="off">
 ${secret?`<button class="mini" onclick="fillRandom('${k}')">随机</button>`:''}</div></div>`}
function fillRandom(k){$('k:'+k).value=rnd(RANDOM_BYTES[k]||24);bindInputs()}
function fillRandomAll(){for(const k in RANDOM_BYTES)fillRandom(k)}
function toggleShow(){document.querySelectorAll('#secrets input').forEach(i=>i.type=i.type==='password'?'text':'password')}
function collect(){const o={};document.querySelectorAll('input[id^="k:"]').forEach(i=>o[i.id.slice(2)]=i.value.trim());return o}
function bindInputs(){
 const has$=Object.values(collect()).some(v=>v.includes('$'));$('dollar-warn').style.display=has$?'block':'none';
 const bad=[];
 const RULES={CICT_PUBLIC_S3_ENDPOINT:v=>v===''||/^https?:\/\//.test(v),
  CICT_RUSTFS_UPSTREAM:v=>/^https?:\/\/\S+$/.test(v),
  COMPOSE_PROFILES:profilesRule,
  CICT_DB_HOST:hostRule,CICT_MQ_HOST:hostRule,
  CICT_DB_PORT:portRule,CICT_MQ_PORT:portRule,RABBITMQ_PORT:portRule,
  RABBITMQ_BIND_ADDRESS:v=>v===''||/^(\d+\.){3}\d+$|^[0-9a-fA-F:]+$/.test(v),
  NGINX_PORT:portRule,CICT_PORT:portRule,MARIADB_PORT:portRule,RABBIT_MGMT:portRule,
  RABBITMQ_MGMT_PORT:portRule,RUSTFS_PORT:portRule,RUSTFS_CONSOLE_PORT:portRule};
 function hostRule(v){return v===''||/^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$/.test(v)}
 function profilesRule(v){if(v==='')return true;const parts=v.split(',').map(s=>s.trim()).filter(Boolean);
  const ok=['mariadb','rustfs','rabbitmq','app'];
  return parts.length>0&&new Set(parts).size===parts.length&&parts.every(p=>ok.includes(p))}
 function portRule(v){return /^\d+$/.test(v)&&+v>0&&+v<65536}
 for(const k in RULES){const el=$('k:'+k);if(!el)continue;
  if(RULES[k](el.value.trim())){el.classList.remove('bad')}else{el.classList.add('bad');bad.push(k)}}
 $('env-invalid').style.display=bad.length?'block':'none';
 $('env-invalid').textContent=bad.length?('以下配置项取值不合法（红框标注，保存 .env 会被拒绝）: '+bad.join(', ')):''}
async function load(){
 CFG=await (await api('/api/config')).json();
 $('mode').textContent=CFG.mode==='online'?'在线模式':'离线模式';
 $('mode').className='badge '+(CFG.mode==='online'?'ok':'warn');
 $('root').textContent=CFG.is_root?'root 运行':'非 root（无法执行安装）';
 $('root').className='badge '+(CFG.is_root?'ok':'warn');
 $('token-state').textContent=CFG.token_configured?'已启用令牌':'未启用令牌';
 $('token-state').className='badge '+(CFG.token_configured?'ok':'warn');
 $('ver').textContent='控制台 '+CFG.console_version;
 $('upd-cur').textContent=CFG.console_version;
 const p=$('params'),s=$('secrets');p.innerHTML='';s.innerHTML='';
 for(const[k,label,val]of CFG.params){if(k==='CICT_IMAGE_TAG')continue;
  p.insertAdjacentHTML('beforeend',field(k,label,val,false));}
 for(const[k,label,val]of CFG.secrets){s.insertAdjacentHTML('beforeend',field(k,label,val,true));}
 if(CFG.mode==='online'){const o=$('online-box');o.style.display='grid';
  o.innerHTML=field('app_jar','后端 JAR（可选，留空不启动业务容器）',CFG.app_jar||'',false)
   +field('frontend','前端 zip 或目录（可选，留空则用示例页）',CFG.frontend||'',false)
   +field('tag','版本号（只有填写了 JAR 才要填）',CFG.tag||'',false);}
 const enabled=CFG.service_enabled||{};
 $('log-svc').innerHTML=[['mariadb','MariaDB'],['redis','Redis'],['rabbitmq','RabbitMQ'],
  ['rustfs','RustFS'],['cict','CICT 后端'],['nginx','Nginx']].map(([v,l])=>
  `<option value="${v}">${l}${enabled[v]===false?'（本机未安装）':''}</option>`).join('');
 document.querySelectorAll('.needs-app').forEach(el=>{el.style.display=CFG.has_app?'':'none'});
 toggleDirect();
 bindInputs();loadTargetFiles();loadDataKinds();refreshJob();if(!timer)startPoll();}
function toggleDirect(){
 const mode=$('direct-mode').value;
 const box=$('direct-fields');
 const hint=$('direct-hint');
 const src=(CFG&&CFG.direct)||{};
 if(mode==='online'){
  box.innerHTML=field('direct_server','服务器名（写入主机标识）','cict-server',false)
   +field('direct_jar','后端 JAR 路径（服务器上的路径，留空=只装环境）','',false)
   +field('direct_frontend','前端路径（zip 或含 index.html 的目录，与 JAR 同时留空或同时填写）','',false);
  hint.textContent='在线直装走仓库 installer/installer_engine.py 里的 Ubuntu 24.04 步骤。'
   +(src.engine?' 已找到直装引擎。':' 当前目录找不到 installer/installer_engine.py。')
   +' 密码写在 /etc/cict/secrets.env，不出现在日志里。';
 }else if(mode==='offline'){
  box.innerHTML=field('direct_package','离线包解压目录（里面要有 install-offline.sh）','',false)
   +field('direct_jar','后端 JAR 路径（可选）','',false)
   +field('direct_frontend','前端路径（可选）','',false);
  hint.textContent='离线安装执行该目录里的 install-offline.sh。缺 JAR 或前端也会把 MariaDB、Redis、RabbitMQ、JDK、Nginx、RustFS 装完。'
   +(src.install?(' 仓库里的脚本在 '+src.install+'，目标机要填解压后的目录。'):'');
 }else{
  box.innerHTML=field('direct_tag','离线包版本号','2.1.2',false)
   +field('direct_jar','打进包里的 JAR（可选）','',false)
   +field('direct_frontend','打进包里的前端（可选）','',false);
  hint.textContent='离线制包执行 build-offline.sh，需要这台机器能联网。'
   +(src.build?(' 脚本: '+src.build):' 当前找不到 build-offline.sh。');
 }
}
async function runDirect(){
 const mode=$('direct-mode').value;
 const v=collect();
 const body={direct_mode:mode,server_name:v.direct_server||'',package_dir:v.direct_package||'',
  app_jar:v.direct_jar||'',frontend:v.direct_frontend||'',tag:v.direct_tag||''};
 const r=await(await api('/api/direct',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})).json();
 if(!r.ok)return toast('无法启动: '+r.error,false);
 toast(r.note||'直装已启动');logFrom=0;$('joblog').textContent='';openDrawer();startPoll()}
let DATA_KINDS=[];
async function loadDataKinds(){
 const r=await(await api('/api/data/kinds')).json();
 if(!r.ok)return;
 DATA_KINDS=r.kinds;
 const box=$('data-cards'); box.innerHTML='';
 for(const k of r.kinds){
  box.insertAdjacentHTML('beforeend', `<div class="card"><h2>${k.label}</h2>
   <div class="hint">${k.summary}</div>
   <div class="warnbox show"><b>导入会覆盖：</b>${k.overwrite}</div>
   <div style="display:flex;gap:10px;flex-wrap:wrap;margin-top:12px;align-items:center">
    <button class="btn" id="ex-${k.id}" onclick="exportData('${k.id}')">导出</button>
    <div class="up" style="margin:0;flex:1">导入本页导出的 .tar.gz：
     <input type="file" id="im-${k.id}" accept=".gz,.tgz,application/gzip"></div>
    <button class="btn orange" id="imbtn-${k.id}" onclick="importData('${k.id}')">导入并覆盖</button>
   </div></div>`)}}
async function exportData(kind){
 const btn=$('ex-'+kind); btn.disabled=true;
 toast('正在导出，数据量大时请稍候');
 try{
  const r=await api('/api/data/export?kind='+encodeURIComponent(kind));
  const ct=r.headers.get('Content-Type')||'';
  if(!r.ok||ct.includes('application/json')){
   const j=await r.json(); toast(j.error||'导出失败', false); return}
  const blob=await r.blob();
  let name='cict-'+kind+'.tar.gz';
  const m=/filename="([^"]+)"/.exec(r.headers.get('Content-Disposition')||'');
  if(m)name=m[1];
  const a=document.createElement('a');
  a.href=URL.createObjectURL(blob); a.download=name; document.body.appendChild(a); a.click(); a.remove();
  setTimeout(()=>URL.revokeObjectURL(a.href), 2000);
  toast('已开始下载 '+name);
 }catch(e){ toast('导出失败', false) }
 finally{ btn.disabled=false }}
async function importData(kind){
 const input=$('im-'+kind);
 const f=input.files[0]; if(!f)return toast('请先选择备份文件', false);
 const meta=DATA_KINDS.find(k=>k.id===kind);
 const warn=meta?meta.overwrite:'导入会覆盖现有数据';
 if(!confirm(warn+String.fromCharCode(10)+String.fromCharCode(10)+'确定导入并覆盖？此操作不能自动撤销。'))return;
 const btn=$('imbtn-'+kind); btn.disabled=true;
 toast('正在导入，请勿关闭页面');
 try{
  const r=await(await api('/api/data/import?kind='+encodeURIComponent(kind),{method:'POST',body:f})).json();
  if(!r.ok)return toast('导入失败: '+r.error, false);
  toast(r.note||'导入完成');
  input.value='';
 }catch(e){ toast('导入失败', false) }
 finally{ btn.disabled=false }}
async function saveEnv(){
 if(document.querySelectorAll('input.bad').length)return toast('有红框标注的不合法取值，请先修正',false);
 const body={target_dir:collect().target_dir||'',values:collect()};
 const r=await(await api('/api/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})).json();
 if(!r.ok)return toast('保存失败: '+r.error,false);
 toast('已保存 .env'+(r.warnings?'，警告: '+r.warnings:'')+'；要点生效请到②配置页底部或④服务页点「应用变更」')}
let TFILES={};
async function loadTargetFiles(){
 const r=await(await api('/api/target-files')).json();if(!r.ok)return;
 const box=$('tfiles');box.innerHTML='';TFILES={};
 for(const f of r.files){
  TFILES[f.path]=f.content;
  box.insertAdjacentHTML('beforeend',
   `<details><summary>${f.label}${f.exists?'':'（文件不存在，新建）'}</summary>
    <textarea id="tf:${f.path}" oninput="markMod('${f.path}')">${f.content.replace(/</g,'&lt;')}</textarea></details>`)}}
function markMod(p){const ta=$('tf:'+p);ta.classList.toggle('mod',ta.value!==TFILES[p])}
async function saveTargetFiles(){
 const files={};const changed=[];
 document.querySelectorAll('textarea[id^="tf:"]').forEach(t=>{const p=t.id.slice(3);
  if(t.value!==TFILES[p]){files[p]=t.value;changed.push(p)}});
 if(!changed.length)return toast('没有检测到改动');
 if(!confirm('将写入以下文件:\n'+changed.join('\n')+'\n确认保存?'))return;
 const r=await(await api('/api/target-files',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({target_dir:'',files:files})})).json();
 if(!r.ok)return toast('保存失败: '+String(r.error).split('\n')[0],false);
 toast('配置文件已保存'+(r.saved?(' ('+r.saved.join(', ')+')'):'')+(r.note?'；'+r.note:''));
 loadTargetFiles()}
async function applyChanges(){
 if(!confirm('应用变更将执行 docker compose up -d，重建配置有变化的容器（其余容器不受影响）。继续?'))return;
 const r=await(await api('/api/apply',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'})).json();
 if(!r.ok)return toast('无法应用: '+String(r.error).split('\n')[0],false);
 toast('已启动应用变更'+(r.preview?('\n'+r.preview):''));logFrom=0;$('joblog').textContent='';openDrawer();startPoll()}
async function runInstall(){
 const v=collect();
 const body={skip_engine:$('skip-engine').checked,target_dir:v.target_dir||'',
  app_jar:v.app_jar||'',frontend:v.frontend||'',tag:v.tag||'',
  docker_apt_mirror:v.docker_apt_mirror||'',registry_mirror:v.registry_mirror||''};
 const r=await(await api('/api/install',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})).json();
 if(!r.ok)return toast('无法启动: '+r.error,false);
 toast('安装/升级已启动');logFrom=0;$('joblog').textContent='';openDrawer();startPoll()}
async function upgradeBackend(){
 const f=$('jar-file').files[0];if(!f)return toast('请先选择 JAR 文件',false);
 const tag=$('jar-tag').value.trim();
 const r=await(await api('/api/upgrade/backend?tag='+encodeURIComponent(tag),{method:'POST',body:f})).json();
 if(!r.ok)return toast('升级失败: '+r.error,false);
 toast('JAR 已上传，开始构建镜像');logFrom=0;$('joblog').textContent='';openDrawer();startPoll()}
async function upgradeFrontend(){
 const f=$('fe-file').files[0];if(!f)return toast('请先选择前端 zip',false);
 toast('上传同步中...',true);
 const r=await(await api('/api/upgrade/frontend',{method:'POST',body:f})).json();
 toast(r.ok?r.note:'失败: '+r.error,r.ok)}
async function updateCheck(){
 $('upd-state').textContent='检查中...';
 const r=await(await api('/api/update/check')).json();
 if(!r.ok){$('upd-state').textContent='检查失败: '+r.error;$('upd-github-btn').style.display='none';return}
 $('upd-state').innerHTML=r.up_to_date?('当前版本 <b>'+r.current+'</b> 已是最新（'+r.latest+'）')
  :('当前版本 <b>'+r.current+'</b>，最新版本 <b>'+r.latest+'</b>');
 $('upd-github-btn').style.display=r.up_to_date?'none':'inline-block';
 $('upd-github-btn').dataset.url=r.asset_url||''}
async function updateApplyGithub(){
 const url=$('upd-github-btn').dataset.url;if(!url)return toast('未获取到下载地址，请先检查更新',false);
 const r=await(await api('/api/update/apply',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({mode:'github',url:url})})).json();
 if(!r.ok)return toast('更新失败: '+r.error,false);
 toast(r.note);setTimeout(()=>location.reload(),4000)}
async function updateApplyUpload(){
 const f=$('run-file').files[0];if(!f)return toast('请先选择 cict-installer.run',false);
 toast('上传更新包中...',true);
 const r=await(await api('/api/update/apply',{method:'POST',body:f})).json();
 if(!r.ok)return toast('更新失败: '+r.error,false);
 toast(r.note);setTimeout(()=>location.reload(),5000)}
function startPoll(){if(timer)clearInterval(timer);timer=setInterval(refreshJob,1200)}
async function refreshJob(){
 let s;try{s=await(await api('/api/status?since='+logFrom)).json()}catch(e){return}
 if(s.lines.length){const log=$('joblog');s.lines.forEach(l=>log.textContent+=l+'\n');log.scrollTop=log.scrollHeight;logFrom+=s.lines.length}
 const st=s.running?'运行中...':(s.exit_code===null?'空闲':(s.exit_code===0?'已完成 ✓':'失败（退出码 '+s.exit_code+'）'));
 $('job-state').textContent=st;
 $('runstate').textContent=s.running?'任务运行中...':st;
 if(!s.running&&timer&&followTimer===null){clearInterval(timer);timer=null}
 const all=$('joblog').textContent||'';
 const mark=all.match(/CICT_REMOTE_STATE (\{.*\})/);
 if(mark){try{renderManage(JSON.parse(mark[1]))}catch(e){}}
 const dl=all.match(/CICT_DOWNLOAD=(\S+)/);
 if(dl && !s.running && $('joblog').dataset.dl!==dl[1]){
  $('joblog').dataset.dl=dl[1];
  let href=dl[1];
  if(tk()) href+=(href.indexOf('?')>=0?'&':'?')+'token='+encodeURIComponent(tk());
  const a=document.createElement('a'); a.href=href; a.download=''; document.body.appendChild(a); a.click(); a.remove();
 }}
function openDrawer(){$('drawer').classList.add('open');$('joblog').style.display='block';$('drawer-caret').textContent='收起 ▲'}
function toggleDrawerBody(){const p=$('joblog');const show=p.style.display==='none';p.style.display=show?'block':'none';$('drawer-caret').textContent=show?'收起 ▲':'展开 ▼'}
const MONO='font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12px';
async function doVerify(){
 const r=await(await api('/api/verify',{method:'POST'})).json();
 $('vtab').style.display='table';const tb=$('vtab').querySelector('tbody');tb.innerHTML='';
 for(const c of r.results)tb.insertAdjacentHTML('beforeend',
  `<tr><td>${c.name}</td><td class="st ${c.ok?'ok':'bad'}">${c.ok?'✓ 通过':'✗ 失败'}</td><td>${c.detail}</td></tr>`)}
async function loadOverview(){
 let r;try{r=await(await api('/api/overview')).json()}catch(e){return}
 $('docker-info').textContent=r.docker?(r.docker_error?r.docker+' — '+r.docker_error:r.docker):('Docker 不可用: '+(r.docker_error||''));
 $('ov-deploy').innerHTML=
  `<div class="field"><label>部署目录</label><input type="text" value="${r.deploy.target_dir}" readonly></div>
   <div class="field"><label>后端镜像版本</label><input type="text" value="${r.deploy.image_tag}" readonly></div>
   <div class="field"><label>上次安装时间</label><input type="text" value="${r.deploy.last_install_at}" readonly></div>
   <div class="field"><label>上次安装模式</label><input type="text" value="${r.deploy.mode}" readonly></div>
   <div class="field"><label>本机检查</label><input type="text" value="${r.runtime_label||''}" readonly></div>`;
 const ut=$('ov-urls').querySelector('tbody');ut.innerHTML='';
 for(const u of r.urls)ut.insertAdjacentHTML('beforeend',
  `<tr><td>${u.name}</td><td style="${MONO}"><a href="${u.url}" target="_blank">${u.url}</a></td><td>${u.note}</td></tr>`);
 renderServiceTables(r)}
function renderServiceTables(r){
 const missing=r.docker&&r.docker_error?'无法查询':'容器不存在';
 const stateCell=s=>{if(s.enabled===false)return '<td class="st">本机未安装</td>';
  const run=s.state==='running';
  return `<td class="st ${run?'ok':'bad'}">${run?'运行中':(s.state||missing)}</td>`};
 const tb=$('ctab')?$('ctab').querySelector('tbody'):null;if(tb){tb.innerHTML='';
  for(const s of r.services){
   const actions=s.enabled===false||s.actions===false?'-':`<button class="mini" onclick="svcAction('${s.service}','start')">启动</button>
     <button class="mini danger" onclick="svcAction('${s.service}','stop')">停止</button>
     <button class="mini" onclick="svcAction('${s.service}','restart')">重启</button>`;
   tb.insertAdjacentHTML('beforeend',
   `<tr><td>${s.label}</td><td style="${MONO}">${s.container}</td>
    ${stateCell(s)}
    <td>${s.health||'-'}</td><td>${s.restarts||'-'}</td><td>${s.uptime||'-'}</td>
    <td>${actions}</td></tr>`)}}
 for(const id of ['stab','ptab','ptab2']){const el=$(id);if(!el)continue;
  if(el.id==='stab'){const t=el.querySelector('tbody');t.innerHTML='';
   for(const s of r.services){
    t.insertAdjacentHTML('beforeend',
    `<tr><td>${s.label}</td><td style="${MONO}">${s.container}</td>
     ${stateCell(s)}
     <td>${s.health||'-'}</td><td>${s.restarts||'-'}</td><td>${s.uptime||'-'}</td>
     <td style="${MONO}">${s.enabled===false?'-':(s.ports.length?s.ports.join('<br>'):'-')}</td></tr>`)}}
  else{const t=el.querySelector('tbody');t.innerHTML='';
   for(const p of r.port_checks)t.insertAdjacentHTML('beforeend',
    `<tr><td>${p.name}</td><td style="${MONO}">${p.bind}:${p.port}</td>
     <td class="st ${p.ok?'ok':'bad'}">${p.ok?'监听中':'未监听'}</td></tr>`)}}}
async function loadServices(){
 let r;try{r=await(await api('/api/services')).json()}catch(e){return}
 $('docker-info').textContent=r.docker?(r.docker_error?r.docker+' — '+r.docker_error:r.docker):('Docker 不可用: '+(r.docker_error||''));
 renderServiceTables(r)}
async function svcAction(svc,act){
 const zh={start:'启动',stop:'停止',restart:'重启'}[act];
 if(act==='stop'&&!confirm(`确认停止 ${svc}？依赖它的服务会报错。`))return;
 if(act==='restart'&&!confirm(`确认重启 ${svc}？（改 .env 后重启不生效，需「应用配置变更」）`))return;
 const r=await(await api('/api/service-action',{method:'POST',headers:{'Content-Type':'application/json'},
  body:JSON.stringify({service:svc,action:act})})).json();
 if(!r.ok)return toast('操作失败: '+r.error,false);
 toast(zh+' '+svc+' 已发起');logFrom=0;$('joblog').textContent='';openDrawer();startPoll();
 setTimeout(loadServices,3000)}
function toggleAuto(){
 if($('auto-refresh').checked){loadServices();svcTimer=setInterval(loadServices,5000)}
 else if(svcTimer){clearInterval(svcTimer);svcTimer=null}}
async function loadLogs(){
 const svc=$('log-svc').value||'mariadb',lines=$('log-lines').value;
 $('log-meta').textContent='加载中...';$('svclog').textContent='';
 const r=await(await api('/api/logs?service='+encodeURIComponent(svc)+'&lines='+lines)).json();
 if(!r.ok){$('svclog').textContent='加载失败: '+r.error;$('log-meta').textContent='';return}
 $('svclog').textContent=r.log||'（暂无日志输出）';
 $('log-meta').textContent=r.container+' 最近 '+lines+' 行';
 $('svclog').scrollTop=$('svclog').scrollHeight}
function toggleFollow(){
 if($('log-follow').checked){loadLogs();followTimer=setInterval(loadLogs,2000)}
 else if(followTimer){clearInterval(followTimer);followTimer=null}}
const MACHINE_KEY='cict_ops_machines';
function defaultMachine(partial){
 const base={host:'',port:'22',user:'',key:'',os:'ubuntu-24.04',method:'docker',docker_mode:'online',
  profiles:{mariadb:true,rustfs:true,rabbitmq:true,app:true},
  package_dir:'',target_dir:'/data/app/cict-docker',jar:'',frontend:'',tag:''};
 return Object.assign(base, partial||{});
}
function loadStoredMachines(){
 try{
  const raw=JSON.parse(localStorage.getItem(MACHINE_KEY)||'');
  if(Array.isArray(raw)&&raw.length) return raw.map(item=>defaultMachine(item));
 }catch(e){}
 return null;
}
let MACHINES=loadStoredMachines()||[defaultMachine()];
function esc(s){return String(s==null?'':s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}
function opt(value,label,current){return '<option value="'+value+'"'+(value===current?' selected':'')+'>'+label+'</option>'}
function machineHtml(m){
 const profiles=m.profiles||{};
 const box=(name,label)=>'<label style="margin-right:14px"><input type="checkbox" data-profile="'+name+'"'+(profiles[name]?' checked':'')+'> '+label+'</label>';
 return '<div class="grid">'
  +'<div class="field"><label>主机</label><input data-f="host" type="text" value="'+esc(m.host)+'" placeholder="10.0.0.8" autocomplete="off"></div>'
  +'<div class="field"><label>端口</label><input data-f="port" type="text" value="'+esc(m.port||'22')+'" autocomplete="off"></div>'
  +'<div class="field"><label>SSH 用户</label><input data-f="user" type="text" value="'+esc(m.user)+'" placeholder="ubuntu" autocomplete="off"></div>'
  +'<div class="field"><label>私钥路径（本机文件）</label><input data-f="key" type="text" value="'+esc(m.key)+'" placeholder="/root/.ssh/id_ed25519" autocomplete="off"></div>'
  +'<div class="field"><label>系统</label><select data-f="os">'
  +opt('ubuntu-22.04','Ubuntu 22.04',m.os)+opt('ubuntu-24.04','Ubuntu 24.04',m.os)+opt('rocky','Rocky',m.os)
  +'</select></div>'
  +'<div class="field"><label>安装方式</label><select data-f="method">'
  +opt('direct-offline','离线直装',m.method)+opt('direct-online','在线直装',m.method)+opt('docker','Docker',m.method)
  +'</select></div>'
  +'<div class="field rm-docker-mode"><label>Docker 来源</label><select data-f="docker_mode">'
  +opt('online','在线拉取镜像',m.docker_mode||'online')+opt('offline','使用已解压的 Docker 离线包',m.docker_mode||'online')
  +'</select></div></div>'
  +'<div style="margin:12px 0">'+box('mariadb','MariaDB')+box('rustfs','RustFS')+box('rabbitmq','RabbitMQ')
  +box('app','app（Redis + 后端 + Nginx）')+'</div>'
  +'<div class="grid rm-offline"><div class="field"><label class="rm-offline-label">下游上的离线包解压目录</label>'
  +'<input data-f="package_dir" type="text" value="'+esc(m.package_dir)+'" placeholder="/opt/cict-direct-offline" autocomplete="off"></div></div>'
  +'<div class="grid rm-docker"><div class="field"><label>下游部署目录</label>'
  +'<input data-f="target_dir" type="text" value="'+esc(m.target_dir||'/data/app/cict-docker')+'" autocomplete="off"></div></div>'
  +'<div class="grid rm-app-fields">'
  +'<div class="field"><label>下游上的 JAR（可选，留空不启动业务容器）</label><input data-f="jar" type="text" value="'+esc(m.jar)+'" placeholder="留空即可" autocomplete="off"></div>'
  +'<div class="field"><label>前端 zip 或目录（可选，留空则用示例页）</label><input data-f="frontend" type="text" value="'+esc(m.frontend)+'" placeholder="留空即可" autocomplete="off"></div>'
  +'<div class="field"><label>版本号（只有填写了 JAR 才要填）</label><input data-f="tag" type="text" value="'+esc(m.tag)+'" placeholder="2.1.2" autocomplete="off"></div>'
  +'</div>';
}
function readMachines(){
 const cards=[...document.querySelectorAll('#rm-machines .machine')];
 if(!cards.length) return MACHINES.slice();
 return cards.map(card=>{
  const v=name=>{const el=card.querySelector('[data-f="'+name+'"]');return el?el.value:'';};
  const on=name=>{const el=card.querySelector('[data-profile="'+name+'"]');return !!(el&&el.checked);};
  return {host:v('host').trim(),port:v('port').trim()||'22',user:v('user').trim(),key:v('key').trim(),
   os:v('os'),method:v('method'),docker_mode:v('docker_mode')||'online',
   profiles:{mariadb:on('mariadb'),rustfs:on('rustfs'),rabbitmq:on('rabbitmq'),app:on('app')},
   package_dir:v('package_dir').trim(),target_dir:v('target_dir').trim()||'/data/app/cict-docker',
   jar:v('jar').trim(),frontend:v('frontend').trim(),tag:v('tag').trim()};
 });
}
function toggleMachine(card){
 const method=card.querySelector('[data-f="method"]').value;
 const dockerMode=card.querySelector('[data-f="docker_mode"]').value;
 const dockerOff=method==='docker'&&dockerMode==='offline';
 card.querySelector('.rm-offline').style.display=(method==='direct-offline'||dockerOff)?'':'none';
 const label=card.querySelector('.rm-offline-label');
 if(label) label.textContent=dockerOff?'下游上的 Docker 离线包解压目录':'下游上的离线包解压目录';
 card.querySelector('.rm-docker').style.display=method==='docker'?'':'none';
 card.querySelector('.rm-docker-mode').style.display=method==='docker'?'':'none';
 const app=card.querySelector('[data-profile="app"]');
 card.querySelector('.rm-app-fields').style.display=app&&app.checked?'':'none';
}
function renderMachines(){
 const box=$('rm-machines');
 if(!box) return;
 const pick=$('rm-manage-pick');
 const prev=pick?pick.value:'0';
 box.innerHTML='';
 MACHINES.forEach((m,i)=>{
  const card=document.createElement('div');
  card.className='machine';
  card.innerHTML='<h3>机器 '+(i+1)+'</h3>'+machineHtml(m)
   +(MACHINES.length>1?'<button type="button" class="mini" data-remove>移出这台</button>':'');
  box.appendChild(card);
  card.querySelectorAll('select,input').forEach(el=>el.addEventListener('change',()=>toggleMachine(card)));
  const rm=card.querySelector('[data-remove]');
  if(rm) rm.onclick=()=>removeMachine(i);
  toggleMachine(card);
 });
 const picks=[...document.querySelectorAll('.machine-pick')];
 const options=MACHINES.map((m,i)=>'<option value="'+i+'">机器 '+(i+1)+(m.host?' '+esc(m.host):'')+'</option>').join('');
 picks.forEach(el=>{
  const keep=el===pick?prev:el.value;
  el.innerHTML=options;
  if(keep && [...el.options].some(o=>o.value===keep)) el.value=keep;
  el.onchange=()=>{document.querySelectorAll('.machine-pick').forEach(other=>{other.value=el.value;});};
 });
 const summary=$('fleet-summary');
 if(summary){
  const bits=MACHINES.map((m,i)=>{
   const names={mariadb:'MariaDB',rustfs:'RustFS',rabbitmq:'RabbitMQ',app:'app'};
   const comps=['mariadb','rustfs','rabbitmq','app'].filter(n=>m.profiles&&m.profiles[n]).map(n=>names[n]);
   return '机器'+(i+1)+(m.host?' '+m.host:'')+(comps.length?'（'+comps.join('、')+'）':'');
  });
  summary.textContent=bits.join(' · ')+'。部署时用 hostname -I 识别 IP，密码从 /etc/cict/secrets.env 或部署目录 .env 回读到装 app 的机器，不用手填。';
 }
 try{localStorage.setItem(MACHINE_KEY, JSON.stringify(MACHINES));}catch(e){}
}
function addMachine(){
 showTab('deploy');
 MACHINES=readMachines();
 const prev=MACHINES[MACHINES.length-1]||{};
 MACHINES.push({host:'',port:'22',user:prev.user||'',key:prev.key||'',os:prev.os||'ubuntu-24.04',
  method:prev.method||'docker',docker_mode:prev.docker_mode||'online',
  profiles:{mariadb:false,rustfs:false,rabbitmq:false,app:false},
  package_dir:'',target_dir:prev.target_dir||'/data/app/cict-docker',jar:'',frontend:'',tag:''});
 renderMachines();
}
function removeMachine(index){
 MACHINES=readMachines();
 if(MACHINES.length<2) return;
 MACHINES.splice(index,1);
 renderMachines();
}
async function runRemote(dry){
 MACHINES=readMachines();
 const machines=MACHINES.map(m=>({
  host:m.host,port:m.port,user:m.user,key_path:m.key,os:m.os,method:m.method,
  docker_mode:m.docker_mode,profiles:['mariadb','rustfs','rabbitmq','app'].filter(name=>m.profiles[name]),
  package_dir:m.package_dir,target_dir:m.target_dir,app_jar:m.jar,frontend:m.frontend,tag:m.tag
 }));
 const r=await(await api('/api/remote-install',{method:'POST',headers:{'Content-Type':'application/json'},
  body:JSON.stringify({machines:machines,dry_run:dry})})).json();
 if(!r.ok)return toast(r.error||'未能开始',false);
 toast(dry?'已生成部署计划，命令见下方和任务输出':'已按机器清单开始安装');
 if(r.command) $('rm-hint').textContent=r.command;
 logFrom=0;$('joblog').textContent='';openDrawer();startPoll();
}
function sshFields(){
 MACHINES=readMachines();
 const visible=[...document.querySelectorAll('.machine-pick')].find(el=>{
  const section=el.closest('section');
  return section && section.style.display!=='none';
 });
 const pick=visible||document.querySelector('.machine-pick');
 let idx=pick?Number(pick.value):0;
 if(!Number.isInteger(idx)||idx<0||idx>=MACHINES.length) idx=0;
 const m=MACHINES[idx]||{};
 return {host:m.host||'',port:m.port||'22',user:m.user||'',key_path:m.key||'',
  target_dir:m.target_dir||'/data/app/cict-docker'};
}
async function runPack(planOnly){
 const body={os:$('pk-os').value,tag:$('pk-tag').value.trim(),plan_only:planOnly};
 const r=await(await api('/api/remote-pack',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})).json();
 if(!r.ok)return toast(r.error||'未能打包',false);
 $('pk-hint').textContent=r.command||r.summary||'已开始';
 toast(planOnly?'打包计划见任务输出':'已在本机开始打包');
 logFrom=0;$('joblog').textContent='';openDrawer();startPoll();
}
async function probeRemote(){
 const body=Object.assign(sshFields(),{action:'probe'});
 const r=await(await api('/api/remote-manage',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})).json();
 if(!r.ok)return toast(r.error||'未能读取',false);
 toast('正在读取已装组件');logFrom=0;$('joblog').textContent='';openDrawer();startPoll();
}
async function runManage(action, service){
 const zh={restart:'重启',backup:'备份',export:'导出',update:'更新'}[action];
 const body=Object.assign(sshFields(),{action:action,service:service});
 const r=await(await api('/api/remote-manage',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})).json();
 if(!r.ok)return toast(r.error||'未能开始',false);
 toast(zh+' '+service+' 已发起');logFrom=0;$('joblog').textContent='';openDrawer();startPoll();
}
function renderManage(state){
 const boxes=[...document.querySelectorAll('.manage-box')];
 if(!boxes.length) return;
 const names={mariadb:'MariaDB',redis:'Redis',rabbitmq:'RabbitMQ',rustfs:'RustFS',cict:'后端',nginx:'Nginx'};
 boxes.forEach(box=>{
  if(!state||!state.services||!state.services.length){box.textContent='这台机器没有检测到已安装的组件。';return}
  const allow=(box.dataset.actions||'restart,backup,export,update').split(',');
  let html='<div class="hint">检测到 '+state.mode+'：'+state.services.map(s=>names[s]||s).join('、')+'</div>';
  state.services.forEach(svc=>{
   if(!names[svc])return;
   html+='<div style="margin:8px 0"><b>'+names[svc]+'</b> ';
   ['restart','backup','export','update'].forEach(act=>{
    if(allow.indexOf(act)<0)return;
    const zh={restart:'重启',backup:'备份',export:'导出',update:'更新'}[act];
    html+='<button class="btn" style="margin-right:6px" onclick="runManage(\''+act+'\',\''+svc+'\')">'+zh+'</button>';
   });
   html+='</div>';
  });
  box.innerHTML=html;
 });
}
renderMachines();
showTab(qs.get('page')||'deploy');
document.documentElement.dataset.opsReady='1';
load();
</script></body></html>"""

PAGE = HTML


DIRECT_SECRET_FILE = Path("/etc/cict/secrets.env")
ONLINE_DIRECT_TASKS = (
    "preflight", "repositories", "packages", "mariadb", "redis",
    "rabbitmq", "jdk", "nginx", "rustfs", "backend", "acceptance",
)


def _write_secret_file(values):
    DIRECT_SECRET_FILE.parent.mkdir(parents=True, exist_ok=True)
    lines = [f"{key}={value}" for key, value in values.items()]
    DIRECT_SECRET_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(DIRECT_SECRET_FILE, 0o600)


def _direct_secrets():
    """沿用已有 /etc/cict/secrets.env；没有则生成一份，不把密码写进任务日志。"""
    if DIRECT_SECRET_FILE.is_file():
        saved = parse_env(DIRECT_SECRET_FILE.read_text(encoding="utf-8"))
        needed = ("DB_PASSWORD", "RABBIT_PASSWORD", "RABBIT_ADMIN_PASSWORD",
                  "RUSTFS_ACCESS_KEY", "RUSTFS_SECRET")
        if all(saved.get(key) for key in needed):
            return saved, False
    created = {
        "DB_PASSWORD": secrets.token_hex(24),
        "RABBIT_PASSWORD": secrets.token_hex(24),
        "RABBIT_ADMIN_PASSWORD": secrets.token_hex(24),
        "RUSTFS_ACCESS_KEY": secrets.token_hex(8),
        "RUSTFS_SECRET": secrets.token_hex(24),
    }
    _write_secret_file(created)
    return created, True


def _run_online_direct(append, server_name, jar_path, frontend_path):
    root = installer_root()
    if root is None:
        append("找不到 installer/installer_engine.py。请在仓库里打开运维页，或把 installer 目录放在控制台能找到的位置。")
        return 1
    spec = importlib.util.spec_from_file_location("cict_installer_engine", root / "installer_engine.py")
    installer_engine = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(installer_engine)

    secret_values, created = _direct_secrets()
    append("密码文件: /etc/cict/secrets.env" + ("（本次新建）" if created else "（沿用已有）"))
    payload = {
        "server_name": server_name or "cict-server",
        "data_root": "/data/app",
        "backend_jar": jar_path,
        "frontend_path": frontend_path,
        "db_password": secret_values["DB_PASSWORD"],
        "rabbit_password": secret_values["RABBIT_PASSWORD"],
        "rabbit_admin_password": secret_values["RABBIT_ADMIN_PASSWORD"],
        "rustfs_access_key": secret_values["RUSTFS_ACCESS_KEY"],
        "rustfs_secret": secret_values["RUSTFS_SECRET"],
    }
    deploy_app = bool(jar_path and frontend_path)
    try:
        config, secret_map = installer_engine.validate_payload(payload, execute=deploy_app)
    except installer_engine.InstallError as exc:
        append(str(exc))
        return 1
    if not deploy_app:
        config = {
            "server_name": installer_engine.clean_label(server_name or "cict-server"),
            "data_root": "/data/app",
            "backend_jar": "",
            "frontend_path": "",
        }
        secret_map = {
            "db_password": secret_values["DB_PASSWORD"],
            "rabbit_password": secret_values["RABBIT_PASSWORD"],
            "rabbit_admin_password": secret_values["RABBIT_ADMIN_PASSWORD"],
            "rustfs_access_key": secret_values["RUSTFS_ACCESS_KEY"],
            "rustfs_secret": secret_values["RUSTFS_SECRET"],
        }
        append("未提供 JAR 和前端，只装直装运行环境，不部署应用。")

    def log_callback(task_id, message, level="info"):
        append(f"[{task_id}] {message}")

    def progress_callback(task_id, value, message):
        append(f"[{task_id}] {value}% {message}")

    context = installer_engine.InstallContext(config, secret_map, log_callback, progress_callback)
    tasks = [name for name in ONLINE_DIRECT_TASKS if deploy_app or name not in ("backend", "acceptance")]
    for task_id in tasks:
        append(f"开始 {task_id}")
        try:
            installer_engine.run_task(task_id, context)
        except installer_engine.InstallError as exc:
            append(str(exc))
            return 1
    append("Ubuntu 直装（在线）完成。")
    return 0


def start_direct(payload):
    if os.geteuid() != 0:
        return {"ok": False, "error": "直装需要用 sudo/root 运行运维页"}
    if DATA_LOCK.locked():
        return {"ok": False, "error": "数据导出或导入正在进行，请等它结束"}
    if JOB.running:
        return {"ok": False, "error": "已有任务在运行"}
    mode = (payload.get("direct_mode") or "").strip()
    jar_path = (payload.get("app_jar") or "").strip()
    frontend_path = (payload.get("frontend") or "").strip()
    if jar_path and not Path(jar_path).is_file():
        return {"ok": False, "error": f"JAR 不存在: {jar_path}"}
    if frontend_path and not Path(frontend_path).exists():
        return {"ok": False, "error": f"前端路径不存在: {frontend_path}"}
    root = installer_root()
    if mode == "online":
        if bool(jar_path) != bool(frontend_path):
            return {"ok": False, "error": "在线直装要同时填写 JAR 和前端路径，或两者都留空（只装环境）"}
        started = JOB.start_fn(
            "direct-online",
            lambda append: _run_online_direct(append, payload.get("server_name") or "", jar_path, frontend_path),
        )
        return {"ok": started, "note": "在线直装已开始，输出在底部抽屉"}
    if mode == "offline":
        package_dir = Path((payload.get("package_dir") or "").strip()).expanduser()
        script = package_dir / "install-offline.sh"
        if not script.is_file():
            bundled = (root / "offline" / "install-offline.sh") if root else None
            return {"ok": False, "error": f"离线包目录里没有 install-offline.sh: {package_dir}"
                    + (f"。仓库里的脚本在 {bundled}" if bundled else "")}
        cmd = [str(script)]
        if jar_path:
            cmd += ["--app-jar", jar_path]
        if frontend_path:
            cmd += ["--frontend", frontend_path]
        started = JOB.start(cmd, cwd=package_dir, label="direct-offline")
        return {"ok": started, "cmd": " ".join(cmd)}
    if mode == "offline-build":
        script = (root / "offline" / "build-offline.sh") if root else None
        if script is None or not script.is_file():
            return {"ok": False, "error": "找不到 installer/offline/build-offline.sh。制包需要在仓库的联网 Ubuntu 24.04 上做。"}
        tag = (payload.get("tag") or "").strip()
        if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]*$", tag or ""):
            return {"ok": False, "error": "离线制包需要版本号，例如 2.1.2"}
        cmd = [str(script), "--tag", tag]
        if jar_path:
            cmd += ["--app-jar", jar_path]
        if frontend_path:
            cmd += ["--frontend", frontend_path]
        started = JOB.start(cmd, cwd=script.parent, label="direct-offline-build")
        return {"ok": started, "cmd": " ".join(cmd)}
    return {"ok": False, "error": "请选择在线直装、离线安装或离线制包"}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):  # 静默访问日志
        pass

    # ---- 基础响应 ----
    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path, filename):
        data_path = Path(path)
        size = data_path.stat().st_size
        self.send_response(200)
        self.send_header("Content-Type", "application/gzip")
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        with data_path.open("rb") as handle:
            try:
                shutil.copyfileobj(handle, self.wfile, length=1 << 20)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _remote_download(self, query):
        token = (query.get("id") or [""])[0]
        path = REMOTE_DOWNLOADS.get(token)
        if path is None or not Path(path).is_file():
            self._json({"ok": False, "error": "导出文件不存在或已下载过期"}, 404)
            return
        self._send_file(path, Path(path).name)
        Path(path).unlink(missing_ok=True)
        REMOTE_DOWNLOADS.pop(token, None)

    def _export_download(self, query):
        kind = (query.get("kind") or [""])[0]
        target = current_target((query.get("target_dir") or [None])[0])
        path, filename, err = export_data(target, kind)
        if err:
            self._json({"ok": False, "error": err})
            return
        try:
            self._send_file(path, filename)
        finally:
            Path(path).unlink(missing_ok=True)

    def _forbidden(self):
        self._json({"error": "unauthorized: 缺少或错误的访问令牌（X-Token 头或 ?token=）"}, 401)

    def _check_token(self):
        if not SERVER_TOKEN:
            return True
        supplied = self.headers.get("X-Token", "")
        if not supplied:
            query = parse_qs(urlparse(self.path).query)
            supplied = (query.get("token") or [""])[0]
        return bool(supplied) and secrets.compare_digest(supplied, SERVER_TOKEN)

    def stream_body_to_file(self, cap):
        """把请求体流式写入临时文件（大文件不进内存）；返回 (path, None) 或 (None, 错误)。"""
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            return None, "非法的 Content-Length"
        if length <= 0:
            return None, "空请求体"
        if length > cap:
            return None, f"文件过大（{length >> 20}MB，上限 {cap >> 20}MB）"
        tmp = tempfile.NamedTemporaryFile(prefix="cict-upload-", delete=False)
        try:
            remaining = length
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 1 << 20))
                if not chunk:
                    break
                tmp.write(chunk)
                remaining -= len(chunk)
            if remaining > 0:
                return None, "请求体不完整"
            tmp.close()
            return tmp.name, None
        except Exception as exc:  # noqa: BLE001
            tmp.close()
            os.unlink(tmp.name)
            return None, str(exc)

    def read_json_body(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            length = 0
        return json.loads(self.rfile.read(length) or b"{}")

    # ---- 路由 ----
    def do_GET(self):
        path = urlparse(self.path).path
        query = parse_qs(urlparse(self.path).query)
        if path == "/":
            body = PAGE.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif not self._check_token():
            self._forbidden()
        elif path == "/api/config":
            self._json(self.get_config())
        elif path == "/api/overview":
            self._json(get_overview(current_target((query.get("target_dir") or [None])[0])))
        elif path.startswith("/api/status"):
            try:
                since = int((query.get("since") or ["0"])[0] or 0)
            except ValueError:
                since = 0
            with JOB.lock:
                lines = list(JOB.lines)[since:]
                self._json({"running": JOB.running, "exit_code": JOB.exit_code, "lines": lines})
        elif path.startswith("/api/services"):
            self._json(get_services(current_target((query.get("target_dir") or [None])[0])))
        elif path.startswith("/api/logs"):
            try:
                lines = int((query.get("lines") or ["300"])[0])
            except ValueError:
                lines = 300
            self._json(get_logs((query.get("service") or [""])[0], lines))
        elif path == "/api/target-files":
            self._json(target_files_read(current_target((query.get("target_dir") or [None])[0])))
        elif path == "/api/update/check":
            self._json(update_check())
        elif path == "/api/remote-download":
            self._remote_download(query)
        elif path == "/api/data/kinds":
            self._json(data_catalog())
        elif path == "/api/data/export":
            self._export_download(query)
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        path = urlparse(self.path).path
        query = parse_qs(urlparse(self.path).query)
        if not self._check_token():
            # 上传请求的 body 也要消费掉，避免连接错位
            try:
                length = int(self.headers.get("Content-Length", 0))
                while length > 0:
                    chunk = self.rfile.read(min(length, 1 << 20))
                    if not chunk:
                        break
                    length -= len(chunk)
            except Exception:  # noqa: BLE001
                pass
            self._forbidden()
            return

        if path == "/api/config":
            self._json(self.save_config(self.read_json_body()))
        elif path == "/api/verify":
            self._json({"results": run_verify(current_target((query.get("target_dir") or [None])[0]))})
        elif path == "/api/target-files":
            payload = self.read_json_body()
            target = payload.get("target_dir") or current_target()
            self._json(target_files_save(target, payload.get("files", {})))
        elif path == "/api/apply":
            payload = self.read_json_body()
            self._json(apply_changes(payload.get("target_dir") or current_target()))
        elif path == "/api/service-action":
            payload = self.read_json_body()
            self._json(service_action(payload.get("target_dir") or current_target(),
                                      payload.get("service", ""), payload.get("action", "")))
        elif path == "/api/install":
            self._json(self.start_install(self.read_json_body()))
        elif path == "/api/remote-install":
            self._json(start_remote(self.read_json_body()))
        elif path == "/api/remote-pack":
            self._json(start_remote_pack(self.read_json_body()))
        elif path == "/api/remote-manage":
            self._json(start_remote_manage(self.read_json_body()))
        elif path == "/api/direct":
            self._json(start_direct(self.read_json_body()))
        elif path == "/api/upgrade/backend":
            tag = (query.get("tag") or [""])[0]
            target = current_target((query.get("target_dir") or [None])[0])
            temp, err = self.stream_body_to_file(MAX_UPLOAD["backend"])
            if err:
                self._json({"ok": False, "error": err})
                return
            try:
                if not tag:
                    tag = datetime.now().strftime("%Y%m%d-%H%M%S")
                self._json(upgrade_backend(target, temp, new_tag=tag))
            finally:
                os.unlink(temp)
        elif path == "/api/upgrade/frontend":
            target = current_target((query.get("target_dir") or [None])[0])
            temp, err = self.stream_body_to_file(MAX_UPLOAD["frontend"])
            if err:
                self._json({"ok": False, "error": err})
                return
            try:
                self._json(upgrade_frontend(target, temp))
            finally:
                os.unlink(temp)
        elif path == "/api/update/apply":
            content_type = self.headers.get("Content-Type", "")
            if "application/json" in content_type:
                payload = self.read_json_body()
                if payload.get("mode") == "github":
                    self._json(update_apply_github(payload.get("url", "")))
                else:
                    self._json({"ok": False, "error": "未知更新模式"})
            else:
                temp, err = self.stream_body_to_file(MAX_UPLOAD["update"])
                if err:
                    self._json({"ok": False, "error": err})
                    return
                try:
                    self._json(update_apply_file(temp))
                finally:
                    os.unlink(temp)
        elif path == "/api/data/import":
            kind = (query.get("kind") or [""])[0]
            target = current_target((query.get("target_dir") or [None])[0])
            temp, err = self.stream_body_to_file(MAX_UPLOAD["data"])
            if err:
                self._json({"ok": False, "error": err})
                return
            try:
                self._json(import_data(target, kind, temp))
            finally:
                os.unlink(temp)
        else:
            self._json({"error": "not found"}, 404)

    # ---- 业务 ----
    def get_config(self):
        target = current_target()
        template = (SRC / ".env.example").read_text()
        env = parse_env(template)
        target_env_path = Path(target) / ".env"
        if target_env_path.is_file():
            env.update({k: v for k, v in parse_env(target_env_path.read_text()).items()})
        params, secrets = [], []
        for k, v in env.items():
            label = FIELD_LABELS.get(k, k)
            (secrets if k in SECRET_KEYS else params).append([k, label, v])
        params.insert(0, ["target_dir", "部署目录", target])
        profiles = enabled_profile_set(env.get("COMPOSE_PROFILES", ""))
        return {
            "mode": MODE, "is_root": os.geteuid() == 0 if hasattr(os, "geteuid") else True,
            "bundle_tag": BUNDLE_TAG, "params": params, "secrets": secrets,
            "console_version": CONSOLE_VERSION, "token_configured": bool(SERVER_TOKEN),
            "app_jar": UI_STATE["app_jar"],
            "frontend": UI_STATE["frontend"],
            "tag": "",
            "has_app": "app" in profiles,
            "service_enabled": {svc: service_enabled(profiles, svc) for svc, _, _ in SERVICES},
            "direct": direct_sources(),
        }

    def save_config(self, payload):
        warnings = []
        values = payload.get("values", {})
        target = payload.get("target_dir") or current_target()
        if not target.startswith("/"):
            return {"ok": False, "error": "部署目录必须是绝对路径"}
        # 取值校验：把线上踩过的坑拦在保存前
        for key, (desc, check) in ENV_VALIDATORS.items():
            val = values.get(key)
            if val is not None and not check(val):
                return {"ok": False, "error": f"{key} 取值不合法: {desc}（当前: {val!r}）"}
        for k, v in values.items():
            if k in SECRET_KEYS and "$" in v:
                warnings.append(f"{k} 含 $")
        existing = target_env(target)
        needs_app = "app" in enabled_profile_set(values.get("COMPOSE_PROFILES", ""))
        tag = values.get("tag") or existing.get("CICT_IMAGE_TAG") or BUNDLE_TAG \
            or parse_env((SRC / ".env.example").read_text()).get("CICT_IMAGE_TAG", "")
        if not needs_app and not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]*$", tag or ""):
            tag = "unused"
        if MODE == "online" and not existing and needs_app and not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]*$", tag or ""):
            return {"ok": False, "error": "首次部署需要有效的唯一版本号"}
        try:
            template = (SRC / ".env.example").read_text()
            content = render_env(template, values, tag)
            target_dir = Path(target)
            target_dir.mkdir(parents=True, exist_ok=True)
            env_path = target_dir / ".env"
            env_path.write_text(content, encoding="utf-8")
            os.chmod(env_path, 0o600)
            # 记住 JAR/前端路径，安装页回显
            UI_STATE["app_jar"] = values.get("app_jar", "")
            UI_STATE["frontend"] = values.get("frontend", "")
            return {"ok": True, "warnings": "；".join(warnings)}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}

    def start_install(self, payload):
        if os.geteuid() != 0:
            return {"ok": False, "error": "本程序未以 sudo/root 运行，install.sh 需要 root"}
        if DATA_LOCK.locked():
            return {"ok": False, "error": "数据导出或导入正在进行，请等它结束"}
        if JOB.running:
            return {"ok": False, "error": "已有任务在运行"}
        target = payload.get("target_dir") or current_target()
        cmd = [str(INSTALL_SH), "--target-dir", target]
        if payload.get("skip_engine"):
            cmd.append("--skip-engine")
        values = target_env(target)
        needs_app = "app" in profiles_of(target)
        if MODE == "online":
            extra, err = online_install_options(payload, needs_app, values.get("CICT_IMAGE_TAG", ""))
            if err:
                return {"ok": False, "error": err}
            cmd.extend(extra)
        if not INSTALL_SH.is_file():
            return {"ok": False, "error": f"找不到 {INSTALL_SH}"}
        if payload.get("docker_apt_mirror"):
            cmd += ["--docker-apt-mirror", payload["docker_apt_mirror"]]
        if payload.get("registry_mirror"):
            cmd += ["--registry-mirror", payload["registry_mirror"]]
        return {"ok": JOB.start(cmd, label="install.sh"), "cmd": " ".join(cmd)}


def online_install_options(payload, needs_app, existing_tag=""):
    """在线 Docker 安装的附加参数。JAR 和前端都可以不填。"""
    app_jar = (payload.get("app_jar") or "").strip()
    frontend = (payload.get("frontend") or "").strip()
    tag = (payload.get("tag") or existing_tag or "").strip()
    if needs_app and app_jar and not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]*$", tag or ""):
        return None, "填写了 JAR 就要写版本号（tag）"
    extra = ["--online"]
    if needs_app and app_jar:
        extra += ["--app-jar", app_jar, "--tag", tag]
    if needs_app and frontend:
        extra += ["--frontend", frontend]
    return extra, ""


def remote_layout():
    """在线模式从仓库 deploy/ 取文件；离线包把脚本放在包根。"""
    if MODE == "online":
        return SRC, SCRIPT_DIR / "remote-scripts", SRC.parent / "installer" / "installer_engine.py"
    return SRC, SCRIPT_DIR / "remote-scripts", SCRIPT_DIR / "installer_engine.py"


def start_fleet(payload):
    """按页面上的机器清单安装。先装依赖，识别 IP、读回密码，再配到装 app 的那台。"""
    if DATA_LOCK.locked():
        return {"ok": False, "error": "数据导出或导入正在进行，请等它结束"}
    if JOB.running:
        return {"ok": False, "error": "已有任务在运行"}
    deploy_dir, scripts_dir, engine = remote_layout()
    planned = remote_install.plan_fleet(payload or {}, deploy_dir, scripts_dir, engine)
    if not planned["ok"]:
        return planned
    for step in planned["steps"]:
        if not Path(step["key_path"]).expanduser().is_file():
            return {"ok": False, "error": "找不到私钥文件。填写这台运维机上的路径，不要把密钥写进仓库"}
    ssh_bin = os.environ.get("CICT_SSH_BIN", "ssh")

    def fn(append):
        ips = {}
        found = {}
        sources = {}
        hidden = []

        def say(line):
            append(remote_install.redact(line, hidden))

        def run_ssh(machine, script, dry_run):
            argv = remote_install.ssh_argv(
                machine["host"], machine.get("port") or "22", machine["user"],
                Path(machine["key_path"]).expanduser(), dry_run=dry_run, ssh_bin=ssh_bin,
            )
            return remote_install.stream_ssh(argv, script, say)

        def run_step(step):
            say(f"{step['title']}：{step['summary']}")
            say(step["command"])
            return run_ssh(step, step["script"], step["dry_run"])

        def discover(index):
            machine = planned["machines"][index]
            target = machine.get("target_dir") or "/data/app/cict-docker"
            lines = []

            def collect(line):
                lines.append(line)

            code = remote_install.stream_ssh(
                remote_install.ssh_argv(
                    machine["host"], machine.get("port") or "22", machine["user"],
                    Path(machine["key_path"]).expanduser(), dry_run=False, ssh_bin=ssh_bin,
                ),
                remote_install.discover_script(target),
                collect,
            )
            parsed = remote_install.parse_discover_output(lines)
            for line in parsed["public"]:
                say(line)
            if code != 0:
                return code
            if parsed["ip"]:
                ips[index] = parsed["ip"]
            if parsed["secrets"]:
                found[index] = parsed["secrets"]
                hidden.extend(parsed["secrets"].values())
            if parsed["source"]:
                sources[index] = parsed["source"]
            return 0

        for step in planned["steps"]:
            if step.get("pending_link") and not planned["dry_run"]:
                continue
            code = run_step(step)
            if code != 0:
                return code
            if planned["dry_run"]:
                continue
            code = discover(step["index"])
            if code != 0:
                return code
            if remote_install.needs_expose(step, planned["providers"], planned["app_index"]):
                say(f"{step['title']}：组件要给另一台机器用，按本机 IP 放开监听")
                code = run_ssh(step, remote_install.expose_direct_script(step["profiles"]), False)
                if code != 0:
                    return code

        if planned["dry_run"]:
            say("正式部署时会识别每台机器的 IP，并从 /etc/cict/secrets.env 或部署目录 .env 读取密码，写到装 app 的机器。日志不写密码。")
            return 0
        if planned["app_index"] is None:
            say("清单里没有 app，不需要回写地址和密码。")
            return 0

        resolved, err = remote_install.resolve_endpoints(planned["shape"], ips)
        if err:
            say(err)
            return 1
        endpoints = resolved["endpoints"]
        say(
            f"数据库 {endpoints['db_host']}:{endpoints['db_port']}，"
            f"队列 {endpoints['mq_host']}:{endpoints['mq_port']}，RustFS {endpoints['rustfs_upstream']}"
        )
        app_index = planned["app_index"]
        if planned["cross"]:
            payload = dict(planned["machines"][app_index])
            payload.update({
                "db_host": endpoints["db_host"],
                "db_port": endpoints["db_port"],
                "mq_host": endpoints["mq_host"],
                "mq_port": endpoints["mq_port"],
                "rustfs_upstream": endpoints["rustfs_upstream"],
                "dry_run": False,
            })
            payload.pop("link_later", None)
            app_plan = remote_install.plan(payload, deploy_dir, scripts_dir, engine)
            if not app_plan["ok"]:
                say(app_plan["error"])
                return 1
            app_plan["index"] = app_index
            app_plan["title"] = f"第 {app_index + 1} 台 {app_plan['host']}"
            app_plan["dry_run"] = False
            code = run_step(app_plan)
            if code != 0:
                return code
            if any(name in app_plan["profiles"] for name in ("mariadb", "rustfs", "rabbitmq")):
                code = discover(app_index)
                if code != 0:
                    return code

        secrets = {}
        labels = {
            "db_password": "数据库",
            "rabbit_password": "队列",
            "rustfs_access": "RustFS",
            "rustfs_secret": "RustFS",
        }
        for component, keys in (
            ("mariadb", ("db_password",)),
            ("rabbitmq", ("rabbit_password",)),
            ("rustfs", ("rustfs_access", "rustfs_secret")),
        ):
            if component not in resolved["remote_secrets"]:
                continue
            src = resolved["providers"][component]
            got = found.get(src) or {}
            for key in keys:
                if not got.get(key):
                    say(f"没有从第 {src + 1} 台读到{labels[key]}密码。已查看 /etc/cict/secrets.env 和部署目录 .env。")
                    return 1
                secrets[key] = got[key]
            say(f"已从第 {src + 1} 台读取{labels[keys[0]]}密码，来源 {sources.get(src, '密码文件')}，内容不写入日志。")

        app_machine = planned["machines"][app_index]
        method = app_machine["method"]
        public_s3 = (endpoints.get("public_s3") or "") if method == "docker" else ""
        if not secrets and not public_s3:
            say("组件和 app 在同一台，密码已在本机生成，无需抄写。")
            return 0
        try:
            script = remote_install.apply_link_script({
                "method": method,
                "target_dir": app_machine.get("target_dir") or "/data/app/cict-docker",
                "endpoints": endpoints,
                "secrets": secrets,
                "public_s3": public_s3,
            })
        except ValueError as exc:
            say(str(exc))
            return 1
        say("正在把地址和密码写到装 app 的机器并重新加载。密码不写入日志。")
        code = run_ssh(app_machine, script, False)
        if code != 0:
            return code
        say("部署完成。")
        return 0

    if not JOB.start_fn("按机器部署", fn):
        return {"ok": False, "error": "已有任务在运行"}
    return {"ok": True, "summary": planned["summary"], "command": planned["command"]}


def start_remote(payload):
    if isinstance((payload or {}).get("machines"), list):
        return start_fleet(payload)
    if DATA_LOCK.locked():
        return {"ok": False, "error": "数据导出或导入正在进行，请等它结束"}
    if JOB.running:
        return {"ok": False, "error": "已有任务在运行"}
    deploy_dir, scripts_dir, engine = remote_layout()
    planned = remote_install.plan(payload or {}, deploy_dir, scripts_dir, engine)
    if not planned["ok"]:
        return planned
    key = Path(planned["key_path"]).expanduser()
    if not key.is_file():
        return {"ok": False, "error": "找不到私钥文件。填写这台运维机上的路径，不要把密钥写进仓库"}
    argv = remote_install.ssh_argv(
        planned["host"], planned["port"], planned["user"], key,
        dry_run=planned["dry_run"], ssh_bin=os.environ.get("CICT_SSH_BIN", "ssh"),
    )
    script = planned["script"]
    preview = planned["command"]
    summary = planned["summary"]

    def fn(append):
        append(summary)
        append(preview)
        return remote_install.stream_ssh(argv, script, append)

    if not JOB.start_fn("下游安装", fn):
        return {"ok": False, "error": "已有任务在运行"}
    return {"ok": True, "summary": summary, "command": preview}


REMOTE_DOWNLOADS = {}


def _remember_download(path):
    token = secrets.token_hex(8)
    REMOTE_DOWNLOADS[token] = Path(path)
    return token


def start_remote_pack(payload):
    if MODE != "online":
        return {"ok": False, "error": "打包需要在带 installer/offline 的运维机仓库里运行"}
    build = SRC.parent / "installer" / "offline" / "build-offline.sh"
    if not build.is_file():
        return {"ok": False, "error": f"找不到 {build}"}
    planned = remote_install.plan_offline_build(payload or {}, build)
    if not planned["ok"]:
        return planned
    if JOB.running:
        return {"ok": False, "error": "已有任务在运行"}
    argv = list(planned["argv"])
    if not planned["plan_only"] and hasattr(os, "geteuid") and os.geteuid() != 0:
        argv = ["sudo", "-n", *argv]

    def fn(append):
        append(planned["command"])
        proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        assert proc.stdout is not None
        try:
            for line in proc.stdout:
                append(line.rstrip("\n"))
            return proc.wait()
        finally:
            proc.stdout.close()

    if not JOB.start_fn("本机打包", fn):
        return {"ok": False, "error": "已有任务在运行"}
    return {"ok": True, "summary": planned["install_script"], "command": planned["command"],
            "codename": planned["codename"]}


def start_remote_manage(payload):
    if DATA_LOCK.locked():
        return {"ok": False, "error": "数据导出或导入正在进行，请等它结束"}
    if JOB.running:
        return {"ok": False, "error": "已有任务在运行"}
    planned = remote_install.plan_remote_manage(payload or {})
    if not planned["ok"]:
        return planned
    key = Path(planned["key_path"]).expanduser()
    if not key.is_file():
        return {"ok": False, "error": "找不到私钥文件。填写这台运维机上的路径，不要把密钥写进仓库"}
    argv = remote_install.ssh_argv(
        planned["host"], planned["port"], planned["user"], key,
        dry_run=planned["dry_run"], ssh_bin=os.environ.get("CICT_SSH_BIN", "ssh"),
    )
    script = planned["script"]
    action = planned["action"]

    def fn(append):
        append(planned["command"])
        lines = []

        def collect(line):
            lines.append(line)
            append(line)

        code = remote_install.stream_ssh(argv, script, collect)
        if action == "export" and code == 0 and not planned["dry_run"]:
            remote_path = next((line.split("=", 1)[1].strip() for line in lines if line.startswith("CICT_BACKUP_PATH=")), "")
            if not remote_path.startswith("/var/backups/cict/cict-") or ".." in remote_path:
                append("导出路径不在 /var/backups/cict")
                return 1
            local_dir = Path(tempfile.mkdtemp(prefix="cict-remote-export-"))
            local = local_dir / Path(remote_path).name
            scp = remote_install.scp_argv(
                planned["host"], planned["port"], planned["user"], key, remote_path, local,
                ssh_bin=os.environ.get("CICT_SSH_BIN", "ssh"),
            )
            proc = subprocess.run(scp, capture_output=True, text=True)
            if proc.returncode != 0 or not local.is_file():
                append((proc.stderr or proc.stdout or "取回导出文件失败").strip())
                return proc.returncode or 1
            token = _remember_download(local)
            append(f"CICT_DOWNLOAD=/api/remote-download?id={token}")
        return code

    if not JOB.start_fn("远程管理", fn):
        return {"ok": False, "error": "已有任务在运行"}
    return {"ok": True, "summary": planned["summary"], "command": planned["command"]}


def main():
    print(f"CICT 运维控制台 | 模式: {MODE} | 版本: {CONSOLE_VERSION} | http://127.0.0.1:{PORT}")
    print("远程使用请先建立 SSH 隧道: ssh -L 8788:127.0.0.1:8788 <用户>@<服务器IP>")
    if not SERVER_TOKEN:
        # .run 向导从 mktemp 临时目录运行：无令牌是预期（一次性、仅本机绑定），
        # 安装完成后 install.sh 会自动部署带令牌的常驻服务 cict-ops，这里不该吓人；
        # 常驻目录（/data/app/cict-ops 或仓库 checkout）缺令牌才是真正需要处理的
        if str(SCRIPT_DIR).startswith("/tmp"):
            print("提示: 一次性安装向导未启用访问令牌（仅本机可用）。"
                  "完成安装后将自动部署带访问令牌的常驻控制台 cict-ops")
        else:
            print("警告: 未配置访问令牌（gui/console.env 缺失）。"
                  "常驻运行必须配置: printf 'SERVER_TOKEN=%s\\n' \"$(openssl rand -hex 16)\" > gui/console.env && chmod 600 gui/console.env")
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    server.serve_forever()


if __name__ == "__main__":
    main()
