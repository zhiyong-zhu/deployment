#!/usr/bin/env python3
"""下游安装：校验系统、方式和组件，拼出要在 SSH 对端执行的命令。

私钥只作为本机文件路径传给 ssh -i，不写入仓库，也不放进安装命令。
"""
import base64
import io
import re
import shlex
import subprocess
import tarfile
from pathlib import Path

PROFILES = ("mariadb", "rustfs", "rabbitmq", "app")
OS_LABELS = {
    "ubuntu-22.04": "Ubuntu 22.04",
    "ubuntu-24.04": "Ubuntu 24.04",
    "rocky": "Rocky",
}
METHOD_LABELS = {
    "direct-offline": "离线直装",
    "direct-online": "在线直装",
    "docker": "Docker",
}
# 没有现成安装器的组合直接拒绝，不为 Rocky 新写 apt/dnf。
REJECTED = {
    ("rocky", "direct-offline"): "Rocky 没有直装离线包，只支持 Docker",
    ("rocky", "direct-online"): "Rocky 不走 apt/dnf 直装，只支持 Docker",
    ("ubuntu-22.04", "direct-online"): "Ubuntu 22.04 没有在线直装，请用已发布的离线包或 Docker",
}
RELEASES = {
    "ubuntu-22.04": {
        "script": "install-offline-2204.sh",
        "page": "https://github.com/zhiyong-zhu/deployment/releases/tag/direct-offline-22045-20261212",
        "tar": "https://github.com/zhiyong-zhu/deployment/releases/download/direct-offline-22045-20261212/cict-direct-offline-22045-20261212.tar.gz",
    },
    "ubuntu-24.04": {
        "script": "install-offline-2404.sh",
        "page": "https://github.com/zhiyong-zhu/deployment/releases/tag/direct-offline-20261211",
        "tar": "https://github.com/zhiyong-zhu/deployment/releases/download/direct-offline-20261211/cict-direct-offline-20261211.tar.gz",
    },
}
DOCKER_RELATIVE = (
    "bundle/install.sh",
    "docker-compose.yml",
    ".env.example",
    "cict/Dockerfile",
    "cict/application.properties",
    "nginx/nginx.conf",
    "nginx/conf.d/cict.conf",
    "mariadb/server.cnf",
    "gui/deploy-gui.py",
    "gui/remote_install.py",
)

_USER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]{0,31}$")
_HOST_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")
_ABS_RE = re.compile(r"^/[A-Za-z0-9._/-]+$")
_TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def rejection_notes():
    return [
        "Rocky 加离线直装：拒绝。Rocky 没有直装离线包。",
        "Rocky 加在线直装：拒绝。不为 Rocky 新写 apt/dnf，只走 Docker。",
        "Ubuntu 22.04 加在线直装：拒绝。在线直装只认 Ubuntu 24.04，22.04 用已发布的离线包或 Docker。",
    ]


def _err(message):
    return {"ok": False, "error": message}


def _as_bool(value):
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def normalize_profiles(value):
    if isinstance(value, (list, tuple)):
        parts = [str(part).strip() for part in value if str(part).strip()]
    else:
        parts = [part.strip() for part in str(value or "").split(",") if part.strip()]
    if not parts:
        return None, "请至少勾选一个组件"
    if len(parts) != len(set(parts)) or any(part not in PROFILES for part in parts):
        return None, "组件只能是 mariadb、rustfs、rabbitmq、app。app 含 Redis、后端、Nginx，不拆开"
    ordered = [name for name in PROFILES if name in parts]
    return ordered, ""


def _port(value, label):
    text = str(value or "").strip()
    if not text.isdigit() or not 1 <= int(text) <= 65535:
        return None, f"{label}要填 1-65535 的端口"
    return text, ""


def _host(value, label):
    text = str(value or "").strip()
    if not _HOST_RE.match(text):
        return None, f"{label}不是合法主机名或 IP"
    return text, ""


def _abs_path(value, label):
    text = str(value or "").strip()
    if not _ABS_RE.match(text):
        return None, f"{label}要填绝对路径，且不能包含空格"
    return text, ""


def _pack(pairs):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for arcname, path in pairs:
            archive.add(path, arcname=arcname)
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def _need(path: Path, label: str):
    if not path.is_file():
        raise FileNotFoundError(f"缺少{label}: {path}")
    return path


def _remote_script(payload_b64, syntax_lines, command_lines, preview):
    syntax = "\n".join(syntax_lines)
    invoke = "\n".join(command_lines)
    quoted_preview = shlex.quote(preview)
    return f"""if [[ "$(id -u)" -ne 0 && "${{CICT_REMOTE_DRY_RUN:-0}}" != 1 ]]; then
  exec sudo -n env CICT_REMOTE_DRY_RUN=0 bash -s
fi
set -euo pipefail
DRY="${{CICT_REMOTE_DRY_RUN:-0}}"
WORKDIR="$(mktemp -d /tmp/cict-remote.XXXXXX)"
base64 -d <<'B64' | tar -xzf - -C "$WORKDIR"
{payload_b64}
B64
cd "$WORKDIR"
if [[ "$DRY" == 1 ]]; then
{syntax}
  printf '%s\\n' {quoted_preview}
  exit 0
fi
{invoke}
"""


def _address_args(payload, profiles):
    if "app" not in profiles:
        return [], ""
    db_host, err = _host(payload.get("db_host"), "数据库地址")
    if err:
        return None, err
    db_port, err = _port(payload.get("db_port"), "数据库端口")
    if err:
        return None, err
    mq_host, err = _host(payload.get("mq_host"), "MQ 地址")
    if err:
        return None, err
    mq_port, err = _port(payload.get("mq_port"), "MQ 端口")
    if err:
        return None, err
    rustfs = str(payload.get("rustfs_upstream") or "").strip()
    if not (rustfs.startswith("http://") or rustfs.startswith("https://")) or any(ch.isspace() for ch in rustfs):
        return None, "RustFS 地址要以 http:// 或 https:// 开头"
    args = [
        "--db-host", db_host, "--db-port", db_port,
        "--mq-host", mq_host, "--mq-port", mq_port,
        "--rustfs-upstream", rustfs,
    ]
    return args, ""


def _optional_path(payload, key, label):
    raw = str(payload.get(key) or "").strip()
    if not raw:
        return "", ""
    return _abs_path(raw, label)


def plan(payload, deploy_dir, scripts_dir, engine_path):
    """返回 ok、给人看的 command，以及送到 SSH 标准输入的 script。"""
    os_id = str(payload.get("os") or "").strip()
    method = str(payload.get("method") or "").strip()
    if os_id not in OS_LABELS:
        return _err("请选择系统：Ubuntu 22.04、Ubuntu 24.04 或 Rocky")
    if method not in METHOD_LABELS:
        return _err("请选择安装方式：离线直装、在线直装或 Docker")
    rejected = REJECTED.get((os_id, method))
    if rejected:
        return _err(rejected)
    profiles, err = normalize_profiles(payload.get("profiles"))
    if err:
        return _err(err)
    host, err = _host(payload.get("host"), "主机")
    if err:
        return _err(err)
    port, err = _port(payload.get("port") or "22", "SSH 端口")
    if err:
        return _err(err)
    user = str(payload.get("user") or "").strip()
    if not _USER_RE.match(user):
        return _err("用户名只能包含字母、数字、下划线和连字符")
    key_path = str(payload.get("key_path") or "").strip()
    if not key_path.startswith("/") or "\n" in key_path or "\r" in key_path:
        return _err("私钥要填这台运维机上的绝对路径，不要把密钥内容贴进页面或写进仓库")
    address_args, err = _address_args(payload, profiles)
    if err:
        return _err(err)
    app_jar, err = _optional_path(payload, "app_jar", "JAR 路径")
    if err:
        return _err(err)
    frontend, err = _optional_path(payload, "frontend", "前端路径")
    if err:
        return _err(err)
    tag = str(payload.get("tag") or "").strip()
    if tag and not _TAG_RE.match(tag):
        return _err("版本号只能包含字母、数字、点、下划线和连字符")
    profile_text = ",".join(profiles)
    dry_run = _as_bool(payload.get("dry_run"))
    deploy_dir = Path(deploy_dir)
    scripts_dir = Path(scripts_dir)

    try:
        if method == "docker":
            target_dir, err = _abs_path(payload.get("target_dir") or "/data/app/cict-docker", "部署目录")
            if err:
                return _err(err)
            if app_jar and not tag:
                return _err("Docker 安装提供 JAR 时要填写版本号")
            pairs = [(_rel, _need(deploy_dir / _rel, _rel)) for _rel in DOCKER_RELATIVE]
            for name in ("direct-profiles.sh", "install-offline-2204.sh", "install-offline-2404.sh", "run-online-direct.py"):
                pairs.append((f"gui/remote-scripts/{name}", _need(scripts_dir / name, name)))
            argv = [
                "bash", "$WORKDIR/bundle/install.sh", "--online",
                "--target-dir", target_dir, "--profiles", profile_text,
            ]
            preview_argv = [
                "sudo", "bash", "bundle/install.sh", "--online",
                "--target-dir", target_dir, "--profiles", profile_text,
            ]
            argv.extend(address_args)
            preview_argv.extend(address_args)
            if "rabbitmq" in profiles:
                argv.extend(["--rabbit-bind", "0.0.0.0"])
                preview_argv.extend(["--rabbit-bind", "0.0.0.0"])
            if app_jar:
                argv.extend(["--app-jar", app_jar, "--tag", tag])
                preview_argv.extend(["--app-jar", app_jar, "--tag", tag])
            if frontend:
                argv.extend(["--frontend", frontend])
                preview_argv.extend(["--frontend", frontend])
            syntax = ['  bash -n "$WORKDIR/bundle/install.sh"']
            invoke = [" ".join(_quote_remote(argv))]
        elif method == "direct-offline":
            package_dir, err = _abs_path(payload.get("package_dir"), "离线包解压目录")
            if err:
                return _err(err)
            release = RELEASES[os_id]
            fixed_name = release["script"]
            pairs = [
                ("direct-profiles.sh", _need(scripts_dir / "direct-profiles.sh", "direct-profiles.sh")),
                (fixed_name, _need(scripts_dir / fixed_name, fixed_name)),
            ]
            argv = [
                "bash", "$WORKDIR/direct-profiles.sh",
                "--package-dir", package_dir,
                "--fixed-script", f"$WORKDIR/{fixed_name}",
                "--profiles", profile_text,
                "--release-url", release["tar"],
            ]
            preview_argv = [
                "sudo", "bash", "direct-profiles.sh",
                "--package-dir", package_dir,
                "--fixed-script", fixed_name,
                "--profiles", profile_text,
                "--release-url", release["tar"],
            ]
            argv.extend(address_args)
            preview_argv.extend(address_args)
            if app_jar:
                argv.extend(["--app-jar", app_jar])
                preview_argv.extend(["--app-jar", app_jar])
            if frontend:
                argv.extend(["--frontend", frontend])
                preview_argv.extend(["--frontend", frontend])
            syntax = [
                '  bash -n "$WORKDIR/direct-profiles.sh"',
                f'  bash -n "$WORKDIR/{fixed_name}"',
            ]
            invoke = [" ".join(_quote_remote(argv))]
        else:
            if bool(app_jar) != bool(frontend):
                return _err("在线直装要同时填写 JAR 和前端路径，或两者都留空（只装勾选的组件）")
            pairs = [
                ("run-online-direct.py", _need(scripts_dir / "run-online-direct.py", "run-online-direct.py")),
                ("installer_engine.py", _need(Path(engine_path), "installer_engine.py")),
            ]
            argv = ["python3", "$WORKDIR/run-online-direct.py", "--profiles", profile_text]
            preview_argv = ["sudo", "python3", "run-online-direct.py", "--profiles", profile_text]
            if "app" in profiles:
                argv.extend(address_args)
                preview_argv.extend(address_args)
            if app_jar:
                argv.extend(["--app-jar", app_jar, "--frontend", frontend])
                preview_argv.extend(["--app-jar", app_jar, "--frontend", frontend])
            syntax = ['  python3 -m py_compile "$WORKDIR/run-online-direct.py" "$WORKDIR/installer_engine.py"']
            invoke = [" ".join(_quote_remote(argv))]
    except FileNotFoundError as exc:
        return _err(str(exc))

    preview = " ".join(shlex.quote(part) if _needs_quote(part) else part for part in preview_argv)
    script = _remote_script(_pack(pairs), syntax, invoke, preview)
    summary = f"{OS_LABELS[os_id]} / {METHOD_LABELS[method]} / {profile_text}"
    return {
        "ok": True,
        "summary": summary,
        "command": preview,
        "script": script,
        "host": host,
        "port": port,
        "user": user,
        "key_path": key_path,
        "dry_run": dry_run,
        "os": os_id,
        "method": method,
        "profiles": profiles,
    }


def _needs_quote(part):
    return part != shlex.quote(part)


def _quote_remote(argv):
    """$WORKDIR 保持给远端 shell 展开，其余参数加引号。"""
    quoted = []
    for part in argv:
        if part.startswith("$WORKDIR"):
            quoted.append(part)
        else:
            quoted.append(shlex.quote(part))
    return quoted


def ssh_argv(host, port, user, key_path, dry_run=False, ssh_bin="ssh"):
    remote = ["bash", "-s"]
    if dry_run:
        remote = ["env", "CICT_REMOTE_DRY_RUN=1", "bash", "-s"]
    return [
        ssh_bin,
        "-i", str(key_path),
        "-p", str(port),
        "-o", "BatchMode=yes",
        "-o", "IdentitiesOnly=yes",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "UserKnownHostsFile=/tmp/cict-ops-known-hosts",
        "-o", "ConnectTimeout=20",
        f"{user}@{host}",
        *remote,
    ]


def stream_ssh(argv, script, append):
    proc = subprocess.Popen(
        argv,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    assert proc.stdin is not None and proc.stdout is not None
    try:
        proc.stdin.write(script)
        proc.stdin.close()
        for line in proc.stdout:
            append(line.rstrip("\n"))
        return proc.wait()
    finally:
        proc.stdout.close()
        if not proc.stdin.closed:
            proc.stdin.close()
