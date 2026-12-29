#!/usr/bin/env python3
"""在下游 Ubuntu 24.04 上按勾选组件跑现有的在线直装。不新写 apt 源。"""
import argparse
import importlib.util
import os
import secrets
import sys
from pathlib import Path


DIRECT_SECRET_FILE = Path("/etc/cict/secrets.env")
_SECRET_FIELDS = (
    ("CICT_DATABASE_PASSWORD", "db_password", 24),
    ("RABBITMQ_APP_PASSWORD", "rabbit_password", 24),
    ("RABBITMQ_ADMIN_PASSWORD", "rabbit_admin_password", 24),
    ("RUSTFS_ACCESS_KEY", "rustfs_access_key", 8),
    ("RUSTFS_SECRET_KEY", "rustfs_secret", 24),
)


def parse_kv(text):
    values = {}
    for line in str(text or "").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def load_or_create_direct_secrets(path=DIRECT_SECRET_FILE):
    """沿用 /etc/cict/secrets.env；缺的项才生成。不把密码打印出来。"""
    existing = parse_kv(path.read_text(encoding="utf-8")) if path.is_file() else {}
    file_map = {}
    engine_map = {}
    created = not path.is_file()
    for file_key, engine_key, nbytes in _SECRET_FIELDS:
        current = existing.get(file_key, "")
        if current:
            engine_map[engine_key] = current
            file_map[file_key] = current
        else:
            created = True
            value = secrets.token_hex(nbytes)
            engine_map[engine_key] = value
            file_map[file_key] = value
    if engine_map["rabbit_password"] == engine_map["rabbit_admin_password"]:
        engine_map["rabbit_admin_password"] = secrets.token_hex(24)
        file_map["RABBITMQ_ADMIN_PASSWORD"] = engine_map["rabbit_admin_password"]
        created = True
    if created:
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = ["# CICT 直装密码。请备份。不要提交，也不要抄进安装报告。"]
        lines.extend(f"{file_key}={file_map[file_key]}" for file_key, _engine_key, _nbytes in _SECRET_FIELDS)
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
        os.chmod(path, 0o600)
    return engine_map, created


def load_engine():
    path = Path(__file__).resolve().with_name("installer_engine.py")
    if not path.is_file():
        sys.exit(f"找不到 installer_engine.py: {path}")
    spec = importlib.util.spec_from_file_location("cict_installer_engine", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def main():
    parser = argparse.ArgumentParser(description="按组件执行 Ubuntu 24.04 在线直装")
    parser.add_argument("--profiles", required=True)
    parser.add_argument("--db-host", default="127.0.0.1")
    parser.add_argument("--db-port", default="3306")
    parser.add_argument("--mq-host", default="127.0.0.1")
    parser.add_argument("--mq-port", default="5672")
    parser.add_argument("--rustfs-upstream", default="http://127.0.0.1:9000")
    parser.add_argument("--server-name", default="cict-server")
    parser.add_argument("--app-jar", default="")
    parser.add_argument("--frontend", default="")
    parser.add_argument("--expect-os", default="", help="22.04 或 24.04，须与这台机器一致")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    profiles = args.profiles.strip()
    if args.expect_os and not args.dry_run:
        release = Path("/etc/os-release").read_text(encoding="utf-8") if Path("/etc/os-release").is_file() else ""
        if f'VERSION_ID="{args.expect_os}"' not in release and f"VERSION_ID={args.expect_os}" not in release:
            print(f"这台机器不是 Ubuntu {args.expect_os}，已停止在线直装。", file=sys.stderr)
            return 1
    if args.dry_run:
        print(f"组件: {profiles}")
        print(
            "将调用: "
            + " ".join(
                [
                    "run-online-direct.py",
                    "--profiles",
                    profiles,
                    "--db-host",
                    args.db_host,
                    "--db-port",
                    args.db_port,
                    "--mq-host",
                    args.mq_host,
                    "--mq-port",
                    args.mq_port,
                    "--rustfs-upstream",
                    args.rustfs_upstream,
                ]
            )
        )
        return 0

    engine = load_engine()
    deploy_app = bool(args.app_jar and args.frontend)
    secret_values, created = load_or_create_direct_secrets()
    print("密码文件: /etc/cict/secrets.env" + ("（本次新建）" if created else "（沿用已有）"))
    config = {
        "server_name": engine.clean_label(args.server_name or "cict-server"),
        "data_root": "/data/app",
        "backend_jar": args.app_jar,
        "frontend_path": args.frontend,
        "profiles": profiles,
        "db_host": args.db_host,
        "db_port": args.db_port,
        "mq_host": args.mq_host,
        "mq_port": args.mq_port,
        "rustfs_upstream": args.rustfs_upstream,
    }
    if deploy_app:
        try:
            config_checked, secret_map = engine.validate_payload(
                {
                    "server_name": config["server_name"],
                    "data_root": "/data/app",
                    "backend_jar": args.app_jar,
                    "frontend_path": args.frontend,
                    "db_password": secret_values["db_password"],
                    "rabbit_password": secret_values["rabbit_password"],
                    "rabbit_admin_password": secret_values["rabbit_admin_password"],
                    "rustfs_access_key": secret_values["rustfs_access_key"],
                    "rustfs_secret": secret_values["rustfs_secret"],
                },
                execute=True,
            )
        except engine.InstallError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        config.update(config_checked)
        config["profiles"] = profiles
        config["db_host"] = args.db_host
        config["db_port"] = args.db_port
        config["mq_host"] = args.mq_host
        config["mq_port"] = args.mq_port
        config["rustfs_upstream"] = args.rustfs_upstream
    else:
        secret_map = secret_values
        print("未同时提供 JAR 和前端，只装勾选的直装组件，不部署应用。")

    def log_callback(task_id, message, level="info"):
        print(f"[{task_id}] {message}")

    def progress_callback(task_id, value, message):
        print(f"[{task_id}] {value}% {message}")

    context = engine.InstallContext(config, secret_map, log_callback, progress_callback)
    try:
        tasks = engine.tasks_for_profiles(profiles, deploy_app)
    except engine.InstallError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print("在线直装任务: " + ",".join(tasks))
    for task_id in tasks:
        print(f"开始 {task_id}")
        try:
            engine.run_task(task_id, context)
        except engine.InstallError as exc:
            print(str(exc), file=sys.stderr)
            return 1
    print("Ubuntu 24.04 在线直装完成。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
