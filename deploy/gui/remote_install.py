#!/usr/bin/env python3
"""下游安装：校验系统、方式和组件，拼出要在 SSH 对端执行的命令。

私钥只作为本机文件路径传给 ssh -i，不写入仓库，也不放进安装命令。
"""
import base64
import io
import json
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
# Rocky 没有直装包。在线和离线都走 Docker，不为它新写 dnf。
REJECTED = {
    ("rocky", "direct-offline"): "Rocky 没有直装包，在线和离线都走 Docker",
    ("rocky", "direct-online"): "Rocky 没有直装包，在线和离线都走 Docker",
}
EXPECT_OS = {"ubuntu-22.04": "22.04", "ubuntu-24.04": "24.04"}
BUILD_SUITES = {
    "ubuntu-22.04": ("22.04", "jammy", "install-offline-2204.sh"),
    "ubuntu-24.04": ("24.04", "noble", "install-offline-2404.sh"),
}
MANAGE_SERVICES = {
    "mariadb": {"unit": "mariadb", "compose": "mariadb", "kind": "mariadb"},
    "redis": {"unit": "redis", "compose": "redis", "kind": "redis"},
    "rabbitmq": {"unit": "rabbitmq-server", "compose": "rabbitmq", "kind": "rabbitmq"},
    "rustfs": {"unit": "rustfs", "compose": "rustfs", "kind": "rustfs"},
    "cict": {"unit": "cict", "compose": "cict", "kind": ""},
    "nginx": {"unit": "nginx", "compose": "nginx", "kind": ""},
}
MANAGE_ACTIONS = ("probe", "restart", "backup", "export", "update")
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
        "Rocky 加离线直装：拒绝。没有直装包，在线和离线都走 Docker。",
        "Rocky 加在线直装：拒绝。不为 Rocky 新写 dnf。",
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
    extract = ""
    if payload_b64:
        extract = f"""WORKDIR="$(mktemp -d /tmp/cict-remote.XXXXXX)"
base64 -d <<'B64' | tar -xzf - -C "$WORKDIR"
{payload_b64}
B64
cd "$WORKDIR"
"""
    return f"""if [[ "$(id -u)" -ne 0 && "${{CICT_REMOTE_DRY_RUN:-0}}" != 1 ]]; then
  exec sudo -n env CICT_REMOTE_DRY_RUN=0 bash -s
fi
set -euo pipefail
DRY="${{CICT_REMOTE_DRY_RUN:-0}}"
{extract}if [[ "$DRY" == 1 ]]; then
{syntax}
  printf '%s\\n' {quoted_preview}
  exit 0
fi
{invoke}
"""


def _address_args(payload, profiles):
    if "app" not in profiles:
        return [], ""
    # 多机部署先装依赖，IP 和密码随后再填。这里不要求页面手填地址。
    if _as_bool(payload.get("link_later")) and not str(payload.get("db_host") or "").strip():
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
            docker_mode = str(payload.get("docker_mode") or "online").strip()
            if docker_mode not in ("online", "offline"):
                return _err("Docker 请选择在线拉取或离线包")
            if app_jar and not tag:
                return _err("Docker 安装提供 JAR 时要填写版本号")
            if docker_mode == "offline":
                package_dir, err = _abs_path(payload.get("package_dir"), "Docker 离线包解压目录")
                if err:
                    return _err(err)
                pairs = []
                argv = [
                    "bash", f"{package_dir}/install.sh",
                    "--target-dir", target_dir, "--profiles", profile_text,
                ]
                preview_argv = [
                    "sudo", "bash", f"{package_dir}/install.sh",
                    "--target-dir", target_dir, "--profiles", profile_text,
                ]
                syntax = []
            else:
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
                syntax = ['  bash -n "$WORKDIR/bundle/install.sh"']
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
            expect_os = EXPECT_OS[os_id]
            argv = [
                "python3", "$WORKDIR/run-online-direct.py",
                "--expect-os", expect_os, "--profiles", profile_text,
            ]
            preview_argv = [
                "sudo", "python3", "run-online-direct.py",
                "--expect-os", expect_os, "--profiles", profile_text,
            ]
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
    script = _remote_script(_pack(pairs) if pairs else "", syntax, invoke, preview)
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
        "pending_link": "app" in profiles and _as_bool(payload.get("link_later")) and not address_args,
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


def plan_offline_build(payload, build_script):
    """运维机上打 Ubuntu 22.04 或 24.04 的直装离线包。Rocky 拒绝。"""
    os_id = str(payload.get("os") or "").strip()
    if os_id == "rocky":
        return _err("Rocky 没有直装包，在线和离线都走 Docker，不能在运维机上打直装离线包")
    if os_id not in BUILD_SUITES:
        return _err("离线包只为 Ubuntu 22.04 和 24.04 在运维机上打包")
    suite, codename, script_name = BUILD_SUITES[os_id]
    tag = str(payload.get("tag") or "").strip() or "manual"
    if not _TAG_RE.match(tag):
        return _err("版本号只能包含字母、数字、点、下划线和连字符")
    script_path = str(build_script)
    argv = ["bash", script_path, "--suite", suite, "--tag", tag]
    if _as_bool(payload.get("plan_only", True)):
        argv.append("--plan")
    preview = "sudo " + " ".join(shlex.quote(part) if _needs_quote(part) else part for part in argv[1:])
    return {
        "ok": True,
        "argv": argv,
        "command": preview,
        "suite": suite,
        "codename": codename,
        "install_script": script_name,
        "plan_only": _as_bool(payload.get("plan_only", True)),
    }


def _manage_body(service, action, target_dir):
    meta = MANAGE_SERVICES[service]
    unit = meta["unit"]
    compose = meta["compose"]
    target = target_dir
    return f"""
detect_installed() {{
  MODE=none
  HAVE=""
  TARGET_DIR={shlex.quote(target)}
  if [[ -f "$TARGET_DIR/docker-compose.yml" ]] && command -v docker >/dev/null 2>&1; then
    MODE=docker
    raw="$(grep -E '^COMPOSE_PROFILES=' "$TARGET_DIR/.env" 2>/dev/null | head -1 | cut -d= -f2- || true)"
    [[ -n "$raw" ]] || raw="mariadb,rustfs,rabbitmq,app"
    case ",$raw," in *,mariadb,*) HAVE="$HAVE mariadb" ;; esac
    case ",$raw," in *,rustfs,*) HAVE="$HAVE rustfs" ;; esac
    case ",$raw," in *,rabbitmq,*) HAVE="$HAVE rabbitmq" ;; esac
    case ",$raw," in *,app,*) HAVE="$HAVE redis cict nginx" ;; esac
  else
    enabled() {{
      local st
      st="$(systemctl is-enabled "$1" 2>/dev/null || true)"
      [[ "$st" == enabled || "$st" == static || "$st" == indirect ]]
    }}
    enabled mariadb && HAVE="$HAVE mariadb"
    enabled redis && HAVE="$HAVE redis"
    enabled rabbitmq-server && HAVE="$HAVE rabbitmq"
    enabled rustfs && HAVE="$HAVE rustfs"
    enabled cict && HAVE="$HAVE cict"
    enabled nginx && HAVE="$HAVE nginx"
    [[ -n "${{HAVE}}" ]] && MODE=direct
  fi
}}
has_service() {{ [[ " $HAVE " == *" $1 "* ]]; }}
json_state() {{
  python3 - "$MODE" "$HAVE" <<'PY'
import json, sys
mode, have = sys.argv[1], sys.argv[2]
services = [part for part in have.split() if part]
print("CICT_REMOTE_STATE " + json.dumps({{"mode": mode, "services": services}}, ensure_ascii=False))
PY
}}
detect_installed
if [[ "{action}" == probe ]]; then
  json_state
  exit 0
fi
has_service {shlex.quote(service)} || {{ echo "这台机器没有安装 {service}，不能{action}"; json_state; exit 1; }}
install -d -m 0700 /var/backups/cict
STAMP="$(date +%Y%m%d%H%M%S)"
OUT="/var/backups/cict/cict-{service}-$STAMP.tar.gz"
if [[ "$MODE" == docker ]]; then
  case "{action}" in
    restart)
      docker compose --project-directory "$TARGET_DIR" restart {compose}
      ;;
    update)
      docker compose --project-directory "$TARGET_DIR" pull {compose}
      docker compose --project-directory "$TARGET_DIR" up -d {compose}
      ;;
    backup|export)
      case "{service}" in
        mariadb)
          (
            set -a
            # shellcheck disable=SC1091
            . "$TARGET_DIR/.env"
            set +a
            docker compose --project-directory "$TARGET_DIR" exec -T mariadb \\
              sh -c 'mariadb-dump -uroot -p"$MARIADB_ROOT_PASSWORD" --all-databases --single-transaction --routines --events --triggers --add-drop-database --default-character-set=utf8mb4'
          ) > "/var/backups/cict/dump-$STAMP.sql"
          tar -C /var/backups/cict -czf "$OUT" "dump-$STAMP.sql"
          rm -f "/var/backups/cict/dump-$STAMP.sql"
          ;;
        *)
          if [[ -d "$TARGET_DIR/data/{compose}" ]]; then
            tar -C "$TARGET_DIR/data" -czf "$OUT" "{compose}"
          elif [[ -d "$TARGET_DIR/{compose}" ]]; then
            tar -C "$TARGET_DIR" -czf "$OUT" "{compose}"
          else
            echo "没有找到 {service} 的数据目录"
            exit 1
          fi
          ;;
      esac
      echo "CICT_BACKUP_PATH=$OUT"
      ;;
  esac
else
  case "{action}" in
    restart)
      systemctl restart {unit}
      ;;
    update)
      echo "当前已装版本:"
      dpkg-query -W mariadb-server rabbitmq-server openjdk-17-jdk-headless 2>/dev/null || true
      systemctl restart {unit}
      echo "直装软件包要换版本时，请在「下游安装」用相同组件再执行一次安装。"
      ;;
    backup|export)
      case "{service}" in
        mariadb)
          mariadb-dump --all-databases --single-transaction --routines --events --triggers --add-drop-database --default-character-set=utf8mb4 \\
            > "/var/backups/cict/dump-$STAMP.sql"
          tar -C /var/backups/cict -czf "$OUT" "dump-$STAMP.sql"
          rm -f "/var/backups/cict/dump-$STAMP.sql"
          ;;
        redis) tar -czf "$OUT" -C / var/lib/redis 2>/dev/null || tar -czf "$OUT" -C / data/app/redis ;;
        rabbitmq) tar -czf "$OUT" -C / var/lib/rabbitmq ;;
        rustfs) tar -czf "$OUT" -C / data/rustfs0 ;;
        cict) tar -czf "$OUT" -C / data/app/cict ;;
        nginx) tar -czf "$OUT" -C / data/app/nginx ;;
      esac
      echo "CICT_BACKUP_PATH=$OUT"
      ;;
  esac
fi
echo "已完成 {action} {service}（$MODE）"
"""


def plan_remote_manage(payload):
    """对下游实际装上的组件做重启、备份、导出或更新。"""
    action = str(payload.get("action") or "").strip()
    if action not in MANAGE_ACTIONS:
        return _err("请选择读取组件、重启、备份、导出或更新")
    service = str(payload.get("service") or "").strip()
    if action != "probe" and service not in MANAGE_SERVICES:
        return _err("只能管理已安装的 mariadb、redis、rabbitmq、rustfs、后端或 Nginx")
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
    target_dir, err = _abs_path(payload.get("target_dir") or "/data/app/cict-docker", "部署目录")
    if err:
        return _err(err)
    if action == "probe":
        preview = "读取这台机器实际安装的组件"
        body = _manage_body("mariadb", "probe", target_dir)
    else:
        meta = MANAGE_SERVICES[service]
        labels = {"restart": "重启", "backup": "备份", "export": "导出", "update": "更新"}
        preview = (
            f"{labels[action]} {service}。"
            f" Docker: docker compose --project-directory {target_dir} {action if action != 'restart' else 'restart'} {meta['compose']}。"
            f" 直装: systemctl restart {meta['unit']}。"
            "未安装该组件则拒绝。"
        )
        body = _manage_body(service, action, target_dir)
    script = _remote_script("", [], [body], preview)
    return {
        "ok": True,
        "summary": preview,
        "command": preview,
        "script": script,
        "host": host,
        "port": port,
        "user": user,
        "key_path": key_path,
        "dry_run": _as_bool(payload.get("dry_run")),
        "action": action,
        "service": service,
    }


def scp_argv(host, port, user, key_path, remote_path, local_path, ssh_bin="ssh"):
    scp = "scp" if ssh_bin == "ssh" else ssh_bin
    return [
        scp, "-i", str(key_path), "-P", str(port),
        "-o", "BatchMode=yes",
        "-o", "IdentitiesOnly=yes",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "UserKnownHostsFile=/tmp/cict-ops-known-hosts",
        f"{user}@{host}:{remote_path}",
        str(local_path),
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


_SECRET_VALUE_RE = re.compile(r"^[A-Za-z0-9._!@#%+=:-]{16,128}$")
_CANONICAL_SECRETS = (
    ("db_password", ("CICT_DATABASE_PASSWORD", "MARIADB_PASSWORD")),
    ("rabbit_password", ("RABBITMQ_APP_PASSWORD", "RABBITMQ_DEFAULT_PASS")),
    ("rabbit_admin", ("RABBITMQ_ADMIN_PASSWORD",)),
    ("rustfs_access", ("RUSTFS_ACCESS_KEY",)),
    ("rustfs_secret", ("RUSTFS_SECRET_KEY", "RUSTFS_SECRET")),
)
_LINK_COMPONENTS = ("mariadb", "rustfs", "rabbitmq")


def first_ipv4(text):
    """取 hostname -I 一类输出里的第一个非回环 IPv4。"""
    for token in str(text or "").replace(",", " ").split():
        parts = token.split(".")
        if len(parts) != 4:
            continue
        if any(not part.isdigit() or not 0 <= int(part) <= 255 for part in parts):
            continue
        if token.startswith("127."):
            continue
        return token
    return ""


def read_env_text(text):
    values = {}
    for line in str(text or "").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def secrets_from_files(files):
    """按路径顺序合并密码。前面的文件优先。返回 (secrets, 来源说明)。"""
    merged = {}
    used = []
    for path, text in files.items():
        vals = read_env_text(text)
        if not vals:
            continue
        hit = False
        for canon, names in _CANONICAL_SECRETS:
            if merged.get(canon):
                continue
            for name in names:
                if vals.get(name):
                    merged[canon] = vals[name]
                    hit = True
                    break
        if hit:
            used.append(path)
    return merged, "、".join(used)


def redact(text, values):
    out = str(text)
    for value in values:
        if value and len(str(value)) >= 8:
            out = out.replace(str(value), "[已隐藏]")
    return out


def _root_script(body):
    return f"""if [[ "$(id -u)" -ne 0 ]]; then
  exec sudo -n bash -s
fi
set -euo pipefail
{body}
"""


def discover_script(target_dir):
    """在下游打印 IP 和密码文件正文。调用方只把不含密码的行写进任务日志。"""
    target = str(target_dir or "/data/app/cict-docker").rstrip("/")
    env_path, err = _abs_path(target + "/.env", "部署目录")
    if err:
        env_path = "/data/app/cict-docker/.env"
    quoted_env = shlex.quote(env_path)
    return _root_script(f"""
ip=""
for cand in $(hostname -I 2>/dev/null || true); do
  case "$cand" in
    127.*|*:*) ;;
    *.*.*.*) ip="$cand"; break ;;
  esac
done
printf 'CICT_MACHINE_IP=%s\\n' "$ip"
dump() {{
  printf 'CICT_FILE_BEGIN %s\\n' "$1"
  if [[ -f "$1" ]]; then
    cat -- "$1"
  else
    printf 'CICT_FILE_MISSING\\n'
  fi
  printf '%s\\n' CICT_FILE_END
}}
dump /etc/cict/secrets.env
dump /etc/cict/cict.conf
dump /etc/default/rustfs
dump {quoted_env}
""")


def parse_discover_output(lines):
    """从发现脚本的输出取出 IP 和密码。public 里不包含密码。"""
    ip = ""
    files = {}
    current = None
    buf = []
    public = []
    for raw in lines:
        line = str(raw).rstrip("\n")
        if line.startswith("CICT_MACHINE_IP="):
            ip = first_ipv4(line.split("=", 1)[1])
            public.append(f"识别到 IP {ip}" if ip else "这台机器没有识别到可用的 IPv4")
            continue
        if line.startswith("CICT_FILE_BEGIN "):
            current = line.split(" ", 1)[1].strip()
            buf = []
            continue
        if line == "CICT_FILE_END" and current:
            body = "" if buf == ["CICT_FILE_MISSING"] else "\n".join(buf)
            files[current] = body
            current = None
            buf = []
            continue
        if current is not None:
            buf.append(line)
            continue
        public.append(line)
    secrets, source = secrets_from_files(files)
    if source:
        public.append("密码来自 " + source)
    return {"ip": ip, "secrets": secrets, "source": source, "public": public, "files": files}


def resolve_endpoints(machines, ips):
    """根据每台机器的组件和识别到的 IP，算出 app 要连的地址。

    同一台 Docker 用 compose 服务名；同一台直装用 127.0.0.1；
    不在同一台时用那台机器识别到的 IPv4。
    """
    providers = {}
    app_indexes = []
    for index, machine in enumerate(machines):
        profiles = list(machine.get("profiles") or [])
        for name in profiles:
            if name in providers:
                return None, f"{name} 只能装在一台机器上"
            providers[name] = index
        if "app" in profiles:
            app_indexes.append(index)
    if len(app_indexes) > 1:
        return None, "app 只能装在一台机器上"
    if not app_indexes:
        return {"app_index": None, "providers": providers, "endpoints": None, "remote_secrets": []}, ""
    app_index = app_indexes[0]
    missing = [name for name in _LINK_COMPONENTS if name not in providers]
    if missing:
        return None, "装 app 时清单里要有 " + "、".join(missing) + "。可以勾在同一台，不用手填地址"
    app = machines[app_index]
    remote = []

    def locate(component, docker_name, direct_host, port):
        src = providers[component]
        if src == app_index:
            if app.get("method") == "docker":
                return docker_name, port
            return direct_host, port
        ip = first_ipv4(ips.get(src) or "")
        if not ip:
            return None, None
        remote.append(component)
        return ip, port

    db_host, db_port = locate("mariadb", "mariadb", "127.0.0.1", "3306")
    if not db_host:
        return None, "没有识别到装 MariaDB 那台机器的 IP"
    mq_host, mq_port = locate("rabbitmq", "rabbitmq", "127.0.0.1", "5672")
    if not mq_host:
        return None, "没有识别到装 RabbitMQ 那台机器的 IP"
    rust_src = providers["rustfs"]
    if rust_src == app_index:
        rustfs = "http://rustfs:9000" if app.get("method") == "docker" else "http://127.0.0.1:9000"
    else:
        rust_ip = first_ipv4(ips.get(rust_src) or "")
        if not rust_ip:
            return None, "没有识别到装 RustFS 那台机器的 IP"
        rustfs = f"http://{rust_ip}:9000"
        remote.append("rustfs")
    public = ""
    rust_ip = first_ipv4(ips.get(rust_src) or "")
    if rust_ip:
        public = f"http://{rust_ip}:9000"
    return {
        "app_index": app_index,
        "providers": providers,
        "endpoints": {
            "db_host": db_host,
            "db_port": db_port,
            "mq_host": mq_host,
            "mq_port": mq_port,
            "rustfs_upstream": rustfs,
            "public_s3": public,
        },
        "remote_secrets": remote,
    }, ""


def needs_expose(step, providers, app_index):
    """在线直装默认只听 127.0.0.1。组件要给另一台 app 用时才放开。"""
    if step.get("method") != "direct-online" or app_index is None:
        return False
    if step.get("index") == app_index:
        return False
    return any(
        name in step.get("profiles", []) and providers.get(name) == step.get("index")
        for name in _LINK_COMPONENTS
    )


def expose_direct_script(profiles):
    selected = [name for name in _LINK_COMPONENTS if name in profiles]
    joined = ",".join(selected)
    return _root_script(f"""
python3 - {shlex.quote(joined)} <<'PY'
import pathlib, re, subprocess, sys
want = set(filter(None, sys.argv[1].split(",")))
def read_env(path):
    vals = {{}}
    file = pathlib.Path(path)
    if not file.is_file():
        return vals
    for line in file.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        vals[key.strip()] = value.strip().strip("'").strip('"')
    return vals
secrets = read_env("/etc/cict/secrets.env")
if "mariadb" in want:
    path = pathlib.Path("/etc/mysql/mariadb.conf.d/server.cnf")
    if path.is_file():
        text = path.read_text(encoding="utf-8")
        replaced, count = re.subn(r"(?m)^bind-address\\s*=.*$", "bind-address=0.0.0.0", text)
        if count == 0:
            replaced = text.rstrip() + "\\nbind-address=0.0.0.0\\n"
        path.write_text(replaced, encoding="utf-8")
    subprocess.run(["systemctl", "restart", "mariadb"], check=True)
    password = secrets.get("CICT_DATABASE_PASSWORD", "")
    if not re.fullmatch(r"[A-Za-z0-9._!@#%+=:-]{{16,128}}", password):
        sys.exit("数据库密码不能从 /etc/cict/secrets.env 读出，没有放开远程账号")
    sql = (
        "CREATE USER IF NOT EXISTS 'cict'@'%' IDENTIFIED BY '" + password + "';\\n"
        "ALTER USER 'cict'@'%' IDENTIFIED BY '" + password + "';\\n"
        "GRANT ALL PRIVILEGES ON cict.* TO 'cict'@'%';\\n"
        "FLUSH PRIVILEGES;\\n"
    )
    subprocess.run(["mariadb", "--protocol=socket"], input=sql, text=True, check=True)
    print("MariaDB 已监听 0.0.0.0")
if "rabbitmq" in want:
    path = pathlib.Path("/etc/rabbitmq/rabbitmq.conf")
    if path.is_file():
        path.write_text(path.read_text(encoding="utf-8").replace("127.0.0.1", "0.0.0.0"), encoding="utf-8")
    subprocess.run(["systemctl", "restart", "rabbitmq-server"], check=True)
    print("RabbitMQ 已监听 0.0.0.0")
if "rustfs" in want:
    path = pathlib.Path("/etc/default/rustfs")
    if path.is_file():
        text = path.read_text(encoding="utf-8")
        text = text.replace("127.0.0.1:9000", "0.0.0.0:9000").replace("127.0.0.1:9001", "0.0.0.0:9001")
        path.write_text(text, encoding="utf-8")
    subprocess.run(["systemctl", "restart", "rustfs"], check=True)
    print("RustFS 已监听 0.0.0.0")
print("已按机器 IP 放开: " + ",".join(sorted(want)))
PY
""")


def apply_link_script(link):
    """把识别到的地址和读回的密码写到装 app 的机器。脚本正文只放 base64，任务日志不记录它。"""
    secrets = dict(link.get("secrets") or {})
    for key, value in secrets.items():
        if not _SECRET_VALUE_RE.fullmatch(str(value)):
            raise ValueError("读回的密码含有不能写入配置的字符，已停止，没有把密码写进日志")
    payload = {
        "method": link.get("method") or "",
        "target_dir": link.get("target_dir") or "/data/app/cict-docker",
        "endpoints": link.get("endpoints") or {},
        "secrets": secrets,
        "public_s3": link.get("public_s3") or "",
    }
    blob = base64.b64encode(json.dumps(payload).encode("utf-8")).decode("ascii")
    return _root_script(f"""
export CICT_LINK_B64={shlex.quote(blob)}
python3 - <<'PY'
import base64, json, os, pathlib, subprocess, sys
spec = json.loads(base64.b64decode(os.environ.pop("CICT_LINK_B64")))
method = spec["method"]
target = spec["target_dir"]
endpoints = spec.get("endpoints") or {{}}
secrets = spec.get("secrets") or {{}}
public_s3 = spec.get("public_s3") or ""

def upsert(path, mapping):
    file = pathlib.Path(path)
    lines = file.read_text(encoding="utf-8").splitlines() if file.is_file() else []
    out, seen = [], set()
    for line in lines:
        if "=" in line and not line.startswith("#"):
            key = line.split("=", 1)[0]
            if key in mapping and mapping[key] != "":
                out.append(key + "=" + mapping[key])
                seen.add(key)
                continue
        out.append(line)
    for key, value in mapping.items():
        if key not in seen and value != "":
            out.append(key + "=" + value)
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text("\\n".join(out) + "\\n", encoding="utf-8")
    os.chmod(file, 0o600)

if method == "docker":
    mapping = {{}}
    if endpoints.get("db_host"):
        mapping["CICT_DB_HOST"] = endpoints["db_host"]
        mapping["CICT_DB_PORT"] = endpoints.get("db_port") or "3306"
    if endpoints.get("mq_host"):
        mapping["CICT_MQ_HOST"] = endpoints["mq_host"]
        mapping["CICT_MQ_PORT"] = endpoints.get("mq_port") or "5672"
    if endpoints.get("rustfs_upstream"):
        mapping["CICT_RUSTFS_UPSTREAM"] = endpoints["rustfs_upstream"]
    if secrets.get("db_password"):
        mapping["MARIADB_PASSWORD"] = secrets["db_password"]
    if secrets.get("rabbit_password"):
        mapping["RABBITMQ_DEFAULT_PASS"] = secrets["rabbit_password"]
    if secrets.get("rustfs_access"):
        mapping["RUSTFS_ACCESS_KEY"] = secrets["rustfs_access"]
    if secrets.get("rustfs_secret"):
        mapping["RUSTFS_SECRET_KEY"] = secrets["rustfs_secret"]
    if public_s3:
        mapping["CICT_PUBLIC_S3_ENDPOINT"] = public_s3
    env_path = pathlib.Path(target) / ".env"
    upsert(env_path, mapping)
    conf = pathlib.Path(target) / "nginx" / "conf.d" / "cict.conf"
    upstream = mapping.get("CICT_RUSTFS_UPSTREAM") or ""
    if conf.is_file() and upstream:
        text = conf.read_text(encoding="utf-8").replace("__CICT_RUSTFS_UPSTREAM__", upstream)
        import re
        text, _ = re.subn(r"(?m)^(\\s*set\\s+\\$rustfs_s3\\s+)\\S+;", lambda m: m.group(1) + upstream + ";", text, count=1)
        conf.write_text(text, encoding="utf-8")
        print("已更新 Nginx 的 RustFS 上游")
    result = subprocess.run(["docker", "compose", "--project-directory", target, "up", "-d"], check=False)
    if result.returncode != 0:
        sys.exit(result.returncode)
    print("已把地址和密码写入部署目录 .env，并重新加载容器")
else:
    mapping = {{}}
    if secrets.get("db_password"):
        mapping["CICT_DATABASE_PASSWORD"] = secrets["db_password"]
    if secrets.get("rabbit_password"):
        mapping["RABBITMQ_APP_PASSWORD"] = secrets["rabbit_password"]
    if secrets.get("rabbit_admin"):
        mapping["RABBITMQ_ADMIN_PASSWORD"] = secrets["rabbit_admin"]
    if secrets.get("rustfs_access"):
        mapping["RUSTFS_ACCESS_KEY"] = secrets["rustfs_access"]
    if secrets.get("rustfs_secret"):
        mapping["RUSTFS_SECRET_KEY"] = secrets["rustfs_secret"]
    if mapping:
        upsert("/etc/cict/cict.conf", mapping)
        upsert("/etc/cict/secrets.env", mapping)
    props = pathlib.Path("/etc/cict/application.properties")
    if props.is_file() and endpoints:
        text = props.read_text(encoding="utf-8")
        repls = {{}}
        if endpoints.get("db_host"):
            repls["spring.datasource.url="] = "spring.datasource.url=jdbc:mariadb://%s:%s/cict" % (
                endpoints["db_host"], endpoints.get("db_port") or "3306")
        if endpoints.get("mq_host"):
            repls["spring.rabbitmq.host="] = "spring.rabbitmq.host=" + endpoints["mq_host"]
            repls["spring.rabbitmq.port="] = "spring.rabbitmq.port=" + (endpoints.get("mq_port") or "5672")
        if endpoints.get("rustfs_upstream"):
            repls["pike.file.s3.endpoint="] = "pike.file.s3.endpoint=" + endpoints["rustfs_upstream"]
        out = []
        for line in text.splitlines():
            for prefix, new in repls.items():
                if line.startswith(prefix):
                    line = new
                    break
            out.append(line)
        props.write_text("\\n".join(out) + "\\n", encoding="utf-8")
        print("已更新应用配置里的数据库、队列和 RustFS 地址")
    if pathlib.Path("/etc/systemd/system/cict.service").is_file():
        subprocess.run(["systemctl", "restart", "cict"], check=False)
        print("已重启应用")
print("密码已写到装 app 的机器，日志不含密码")
PY
unset CICT_LINK_B64
""")


def _prepare_machine(raw, index):
    if not isinstance(raw, dict):
        return None, f"第 {index + 1} 台机器的内容不对"
    payload = dict(raw)
    payload["port"] = str(payload.get("port") or "22").strip()
    payload["target_dir"] = str(payload.get("target_dir") or "/data/app/cict-docker").strip()
    profiles, err = normalize_profiles(payload.get("profiles"))
    if err:
        return None, f"第 {index + 1} 台：{err}"
    payload["profiles"] = profiles
    method = str(payload.get("method") or "").strip()
    if method not in METHOD_LABELS:
        return None, f"第 {index + 1} 台：请选择安装方式：离线直装、在线直装或 Docker"
    os_id = str(payload.get("os") or "").strip()
    if os_id not in OS_LABELS:
        return None, f"第 {index + 1} 台：请选择系统：Ubuntu 22.04、Ubuntu 24.04 或 Rocky"
    rejected = REJECTED.get((os_id, method))
    if rejected:
        return None, f"第 {index + 1} 台：{rejected}"
    return payload, ""


def plan_fleet(body, deploy_dir, scripts_dir, engine_path):
    """多台机器一份计划。app 的地址此时能确定的就写上，跨机的留到部署时识别 IP。"""
    incoming = (body or {}).get("machines")
    if not isinstance(incoming, list) or not incoming:
        return _err("请先添加机器")
    if len(incoming) > 8:
        return _err("一次最多添加 8 台机器")
    dry = _as_bool((body or {}).get("dry_run"))
    prepared = []
    providers = {}
    for index, raw in enumerate(incoming):
        payload, err = _prepare_machine(raw, index)
        if err:
            return _err(err)
        for name in payload["profiles"]:
            if name in providers:
                return _err(f"{name} 只能装在一台机器上")
            providers[name] = index
        payload["dry_run"] = dry
        prepared.append(payload)
    app_index = providers.get("app")
    if app_index is not None:
        missing = [name for name in _LINK_COMPONENTS if name not in providers]
        if missing:
            return _err("装 app 时清单里要有 " + "、".join(missing) + "。可以勾在同一台，不用手填地址")
    shape = [
        {"profiles": item["profiles"], "method": item["method"], "host": item.get("host")}
        for item in prepared
    ]
    cross = False
    local_endpoints = None
    if app_index is not None:
        cross = any(providers[name] != app_index for name in _LINK_COMPONENTS)
        if not cross:
            resolved, err = resolve_endpoints(shape, {})
            if err:
                return _err(err)
            local_endpoints = resolved["endpoints"]
    order = [index for index in range(len(prepared)) if index != app_index]
    if app_index is not None:
        order.append(app_index)
    steps = []
    for index in order:
        payload = dict(prepared[index])
        if index == app_index and local_endpoints:
            payload.update({
                "db_host": local_endpoints["db_host"],
                "db_port": local_endpoints["db_port"],
                "mq_host": local_endpoints["mq_host"],
                "mq_port": local_endpoints["mq_port"],
                "rustfs_upstream": local_endpoints["rustfs_upstream"],
            })
        elif index == app_index and cross:
            payload["link_later"] = True
        planned = plan(payload, deploy_dir, scripts_dir, engine_path)
        if not planned["ok"]:
            return _err(f"第 {index + 1} 台：{planned['error']}")
        planned["index"] = index
        planned["title"] = f"第 {index + 1} 台 {planned['host']}"
        steps.append(planned)
    lines = []
    for step in steps:
        lines.append(f"{step['title']}：{step['summary']}")
        lines.append(step["command"])
        if step.get("pending_link"):
            lines.append("这台装 app。数据库、队列和 RustFS 的地址在部署时按各机器识别到的 IP 填上。")
    if app_index is not None:
        lines.append("密码从 /etc/cict/secrets.env 读取；没有这个文件时读部署目录 .env，再写到装 app 的机器。日志不写密码。")
    elif prepared:
        lines.append("清单里没有 app，只安装勾选的组件。")
    return {
        "ok": True,
        "dry_run": dry,
        "steps": steps,
        "providers": providers,
        "app_index": app_index,
        "cross": cross,
        "machines": prepared,
        "shape": shape,
        "summary": "；".join(step["summary"] for step in steps),
        "command": "\n".join(lines),
    }
