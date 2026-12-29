#!/usr/bin/env python3
"""下游安装：勾选、命令拼装、不匹配时拒绝。不在本机安装整套服务。"""
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

GUI_DIR = Path(__file__).resolve().parent
GUI_PATH = GUI_DIR / "deploy-gui.py"
spec = importlib.util.spec_from_file_location("deploy_gui", GUI_PATH)
gui = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gui)
remote = gui.remote_install

ENGINE_PATH = GUI_DIR.parents[1] / "installer" / "installer_engine.py"
engine_spec = importlib.util.spec_from_file_location("installer_engine", ENGINE_PATH)
engine = importlib.util.module_from_spec(engine_spec)
sys.modules["installer_engine"] = engine
engine_spec.loader.exec_module(engine)

DEPLOY = GUI_DIR.parent
SCRIPTS = GUI_DIR / "remote-scripts"
KEY_SENTINEL = "THIS-IS-NOT-A-KEY-MATERIAL"


def plan(extra=None, **kwargs):
    payload = {
        "host": "10.0.0.8",
        "port": "22",
        "user": "ubuntu",
        "key_path": "/tmp/cict-test-key",
        "os": "ubuntu-24.04",
        "method": "docker",
        "profiles": ["mariadb"],
    }
    payload.update(kwargs)
    if extra:
        payload.update(extra)
    return remote.plan(payload, DEPLOY, SCRIPTS, ENGINE_PATH)


class RemotePlanTest(unittest.TestCase):
    def test_page_lists_profiles_methods_and_os(self):
        page = gui.PAGE
        self.assertIn("① 部署", page)
        self.assertIn("MariaDB", page)
        self.assertIn("RustFS", page)
        self.assertIn("RabbitMQ", page)
        self.assertIn("Redis + 后端 + Nginx", page)
        self.assertIn("离线直装", page)
        self.assertIn("在线直装", page)
        self.assertIn("Docker", page)
        self.assertIn("Ubuntu 22.04", page)
        self.assertIn("Ubuntu 24.04", page)
        self.assertIn("Rocky", page)
        self.assertIn("添加机器", page)
        self.assertIn("id=\"add-machine\"", page)
        self.assertNotIn("id=\"rm-db-host\"", page)
        self.assertNotIn("id=\"rm-mq-host\"", page)
        self.assertNotIn("id=\"rm-rustfs\"", page)
        self.assertIn("不用手填", page)
        self.assertIn("JAR 和前端 zip 可以留空", page)
        self.assertIn("不启动业务容器", page)
        self.assertIn("示例页", page)
        self.assertNotIn("含 app 时才需要 JAR", page)
        self.assertNotIn("在线模式需要提供 JAR", page)
        empty_opts, empty_err = gui.online_install_options({}, True, "")
        self.assertEqual(empty_err, "")
        self.assertEqual(empty_opts, ["--online"])
        with_jar, jar_err = gui.online_install_options(
            {"app_jar": "/opt/cict.jar", "frontend": "/opt/dist.zip", "tag": "2.1.2"}, True, "")
        self.assertEqual(jar_err, "")
        self.assertEqual(with_jar, ["--online", "--app-jar", "/opt/cict.jar", "--tag", "2.1.2", "--frontend", "/opt/dist.zip"])
        missing_tag, tag_err = gui.online_install_options({"app_jar": "/opt/cict.jar"}, True, "")
        self.assertIn("版本号", tag_err)
        self.assertIsNone(missing_tag)
        self.assertIn("/etc/cict/secrets.env", page)
        self.assertIn("runRemote", page)
        self.assertIn("onclick=\"runManage(\\''+act+'\\',\\''+svc+'\\')\"", page)
        self.assertNotIn("runManage(\\\\''", page)
        self.assertIn("CICT_DOWNLOAD=(\\S+)", page)
        self.assertNotIn("CICT_DOWNLOAD=(\\\\S+)", page)

    def test_jar_upgrade_keeps_external_datasource_config(self):
        dockerfile = (DEPLOY / "cict" / "Dockerfile").read_text(encoding="utf-8")
        compose = (DEPLOY / "docker-compose.yml").read_text(encoding="utf-8")
        needle = "optional:file:/etc/cict/application.properties"
        self.assertIn(needle, dockerfile)
        self.assertIn("spring.config.location", dockerfile)
        self.assertIn(needle, compose)
        self.assertIn("SPRING_DATASOURCE_URL: jdbc:mariadb://${CICT_DB_HOST:-mariadb}:${CICT_DB_PORT:-3306}/${MARIADB_DATABASE:-cict}", compose)
        self.assertIn('--spring.datasource.url="$$SPRING_DATASOURCE_URL"', compose)
        self.assertNotIn("jdbc:mariadb://localhost:3306", compose)
        old = 'ENTRYPOINT ["java", "-jar", "/app/app.jar", "--spring.config.additional-location=/etc/cict/application.properties"]\n'
        updated = gui.ensure_backend_entrypoint("FROM scratch\n" + old)
        self.assertIn(needle, updated)
        self.assertNotIn("spring.config.additional-location", updated)
        self.assertEqual(gui.ensure_backend_entrypoint(updated), updated)

    def test_docker_online_without_jar_or_frontend_still_plans(self):
        result = plan(
            os="ubuntu-24.04", method="docker", profiles=["mariadb", "rustfs", "rabbitmq", "app"],
            db_host="10.0.0.2", db_port="3306", mq_host="10.0.0.3", mq_port="5672",
            rustfs_upstream="http://10.0.0.4:9000",
        )
        self.assertTrue(result["ok"], result.get("error"))
        self.assertIn("--online", result["command"])
        self.assertNotIn("--app-jar", result["command"])
        self.assertNotIn("--frontend", result["command"])
        script = (DEPLOY / "bundle" / "install.sh").read_text(encoding="utf-8")
        self.assertIn("环境已装好，等待部署前端", script)
        self.assertIn('docker compose up -d "${up_opts[@]}" --no-deps --force-recreate nginx', script)
        self.assertNotIn("在线模式需要提供 JAR", script)

    def test_docker_offline_uses_loaded_images_and_local_build_only(self):
        script = (DEPLOY / "bundle" / "install.sh").read_text(encoding="utf-8")
        self.assertIn('if [[ "$ONLINE" -eq 0 ]]; then\n  up_opts=(--pull never --no-build)', script)
        self.assertIn('run_opts=(--pull never)', script)
        self.assertIn('docker build --pull=false --network none', script)
        for line in script.splitlines():
            if line.strip().startswith("docker compose up "):
                self.assertIn('"${up_opts[@]}"', line)

    def test_rejects_mismatched_os_and_method(self):
        cases = [
            ("rocky", "direct-offline", "都走 Docker"),
            ("rocky", "direct-online", "都走 Docker"),
        ]
        for os_id, method, needle in cases:
            result = plan(os=os_id, method=method, profiles=["mariadb"])
            self.assertFalse(result["ok"], (os_id, method, result))
            self.assertIn(needle, result["error"])
            self.assertNotIn("install.sh", result["error"])

    def test_rejects_empty_profile_and_app_without_addresses(self):
        empty = plan(profiles=[])
        self.assertFalse(empty["ok"])
        self.assertIn("至少勾选", empty["error"])
        missing = plan(profiles=["app"])
        self.assertFalse(missing["ok"])
        self.assertIn("数据库地址", missing["error"])

    def test_docker_command_installs_only_selected_profiles(self):
        result = plan(
            os="rocky", method="docker", profiles=["rabbitmq", "app"],
            db_host="10.0.0.2", db_port="3306",
            mq_host="10.0.0.3", mq_port="5672",
            rustfs_upstream="http://10.0.0.4:9000",
        )
        self.assertTrue(result["ok"], result.get("error"))
        command = result["command"]
        self.assertIn("bundle/install.sh", command)
        self.assertIn("--online", command)
        self.assertIn("--profiles rabbitmq,app", command)
        self.assertIn("--db-host 10.0.0.2", command)
        self.assertIn("--mq-host 10.0.0.3", command)
        self.assertIn("--rustfs-upstream http://10.0.0.4:9000", command)
        self.assertIn("--rabbit-bind 0.0.0.0", command)
        self.assertNotIn("install-offline", command)
        self.assertNotIn("mariadb", command.split("--profiles", 1)[1].split()[0])
        self.assertNotIn(KEY_SENTINEL, result["script"])
        self.assertIn("--profiles rabbitmq,app", result["script"])

    def test_ubuntu_2204_offline_uses_published_package_and_2204_script(self):
        result = plan(
            os="ubuntu-22.04", method="direct-offline", profiles=["mariadb"],
            package_dir="/opt/cict-direct-offline",
        )
        self.assertTrue(result["ok"], result.get("error"))
        self.assertIn("install-offline-2204.sh", result["command"])
        self.assertIn("direct-offline-22045-20261212", result["command"])
        self.assertIn("cict-direct-offline-22045-20261212.tar.gz", result["command"])
        self.assertNotIn("install-offline-2404.sh", result["command"])
        self.assertNotIn("direct-offline-20261211", result["command"])
        self.assertIn("--profiles mariadb", result["command"])

    def test_ubuntu_2404_offline_uses_fixed_2404_script_and_addresses(self):
        result = plan(
            os="ubuntu-24.04", method="direct-offline", profiles=["app"],
            package_dir="/opt/cict-direct-offline",
            db_host="10.1.0.2", db_port="3307",
            mq_host="10.1.0.3", mq_port="5672",
            rustfs_upstream="http://10.1.0.4:9000",
        )
        self.assertTrue(result["ok"], result.get("error"))
        self.assertIn("install-offline-2404.sh", result["command"])
        self.assertIn("direct-offline-20261211", result["command"])
        self.assertNotIn("install-offline-2204.sh", result["command"])
        self.assertIn("--db-host 10.1.0.2", result["command"])
        self.assertIn("--rustfs-upstream http://10.1.0.4:9000", result["command"])

    def test_ubuntu_2204_online_uses_jammy_like_2404(self):
        result = plan(os="ubuntu-22.04", method="direct-online", profiles=["mariadb", "app"],
                      db_host="10.2.0.2", db_port="3306", mq_host="10.2.0.3", mq_port="5672",
                      rustfs_upstream="http://10.2.0.4:9000")
        self.assertTrue(result["ok"], result.get("error"))
        self.assertIn("run-online-direct.py", result["command"])
        self.assertIn("--expect-os 22.04", result["command"])
        self.assertIn("--profiles mariadb,app", result["command"])
        self.assertIn("--db-host 10.2.0.2", result["command"])
        noble = plan(os="ubuntu-24.04", method="direct-online", profiles=["mariadb"])
        self.assertTrue(noble["ok"], noble.get("error"))
        self.assertIn("--expect-os 24.04", noble["command"])
        self.assertEqual(engine.ubuntu_codename("22.04"), "jammy")
        self.assertEqual(engine.ubuntu_codename("24.04"), "noble")
        jammy = engine.mariadb_repo_line("jammy") + engine.rabbitmq_repo_lines("jammy")
        self.assertIn("jammy", jammy)
        self.assertNotIn("noble", jammy)
        self.assertIn("deb.mariadb.org/11.4/ubuntu jammy", jammy)

    def test_offline_pack_plan_and_rocky_refusal(self):
        build = DEPLOY.parent / "installer" / "offline" / "build-offline.sh"
        packed = remote.plan_offline_build({"os": "ubuntu-22.04", "tag": "t1", "plan_only": True}, build)
        self.assertTrue(packed["ok"], packed.get("error"))
        self.assertEqual(packed["codename"], "jammy")
        self.assertEqual(packed["install_script"], "install-offline-2204.sh")
        self.assertIn("--suite 22.04", packed["command"])
        self.assertIn("--plan", packed["command"])
        noble = remote.plan_offline_build({"os": "ubuntu-24.04", "plan_only": True}, build)
        self.assertEqual(noble["codename"], "noble")
        self.assertEqual(noble["install_script"], "install-offline-2404.sh")
        denied = remote.plan_offline_build({"os": "rocky", "plan_only": True}, build)
        self.assertFalse(denied["ok"])
        self.assertIn("都走 Docker", denied["error"])
        proc = subprocess.run(["bash", str(build), "--plan", "--suite", "22.04", "--tag", "t1"],
                              check=False, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("codename=jammy", proc.stdout)
        self.assertIn("install_script=install-offline-2204.sh", proc.stdout)
        proc = subprocess.run(["bash", str(build), "--plan", "--suite", "24.04"],
                              check=False, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("codename=noble", proc.stdout)

    def test_remote_manage_commands_follow_installed_service(self):
        common = {"host": "10.0.0.8", "port": "22", "user": "ubuntu", "key_path": "/tmp/cict-test-key"}
        restart = remote.plan_remote_manage({**common, "action": "restart", "service": "mariadb"})
        self.assertTrue(restart["ok"], restart.get("error"))
        self.assertIn("systemctl restart mariadb", restart["script"])
        self.assertIn('docker compose --project-directory "$TARGET_DIR" restart mariadb', restart["script"])
        self.assertIn("没有安装 mariadb", restart["script"])
        self.assertNotIn(KEY_SENTINEL, restart["script"])
        update = remote.plan_remote_manage({**common, "action": "update", "service": "redis"})
        self.assertIn('docker compose --project-directory "$TARGET_DIR" pull redis', update["script"])
        self.assertIn('up -d redis', update["script"])
        backup = remote.plan_remote_manage({**common, "action": "backup", "service": "rabbitmq"})
        self.assertIn("CICT_BACKUP_PATH=", backup["script"])
        self.assertIn("var/lib/rabbitmq", backup["script"])
        exported = remote.plan_remote_manage({**common, "action": "export", "service": "rustfs"})
        self.assertIn("data/rustfs0", exported["script"])
        unknown = remote.plan_remote_manage({**common, "action": "restart", "service": "postgres"})
        self.assertFalse(unknown["ok"])
        proc = subprocess.run(["bash", "-n"], input=restart["script"], check=False, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_ubuntu_2404_online_direct_filters_tasks(self):
        result = plan(
            os="ubuntu-24.04", method="direct-online", profiles=["mariadb", "rustfs"],
        )
        self.assertTrue(result["ok"], result.get("error"))
        self.assertIn("run-online-direct.py", result["command"])
        self.assertIn("--profiles mariadb,rustfs", result["command"])
        self.assertNotIn("install-offline", result["command"])
        tasks = engine.tasks_for_profiles("mariadb,rustfs", False)
        self.assertIn("mariadb", tasks)
        self.assertIn("rustfs", tasks)
        self.assertNotIn("rabbitmq", tasks)
        self.assertNotIn("redis", tasks)
        self.assertNotIn("nginx", tasks)
        self.assertNotIn("backend", tasks)
        packages = engine._packages_for_profiles({"mariadb"})
        self.assertIn("mariadb-server", packages)
        self.assertNotIn("rabbitmq-server", packages)
        self.assertNotIn("openjdk-17-jdk", packages)
        props = engine.cict_properties({
            "db_host": "10.9.0.2", "db_port": "3306",
            "mq_host": "10.9.0.3", "mq_port": "5672",
            "rustfs_upstream": "http://10.9.0.4:9000",
        })
        self.assertIn("jdbc:mariadb://10.9.0.2:3306/cict", props)
        self.assertIn("spring.rabbitmq.host=10.9.0.3", props)
        self.assertIn("pike.file.s3.endpoint=http://10.9.0.4:9000", props)
        self.assertIn("${CICT_DATABASE_PASSWORD}", props)

    def test_offline_wrapper_dry_run_skips_unselected_components(self):
        script = SCRIPTS / "direct-profiles.sh"
        proc = subprocess.run(
            ["bash", str(script), "--dry-run", "--profiles", "mariadb",
             "--fixed-script", str(SCRIPTS / "install-offline-2204.sh"),
             "--package-dir", "/opt/cict-direct-offline",
             "--release-url", remote.RELEASES["ubuntu-22.04"]["tar"]],
            check=False, capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = proc.stdout
        self.assertIn("将调用: install_mariadb", text)
        self.assertIn("mariadb-server", text)
        self.assertNotIn("将调用: install_rabbitmq", text)
        self.assertNotIn("将调用: install_redis", text)
        self.assertNotIn("将调用: install_nginx", text)
        self.assertNotIn("将调用: install_rustfs", text)
        self.assertNotIn("rabbitmq-server", text)
        self.assertIn("install-offline-2204.sh", text)

    def test_shell_scripts_parse(self):
        for path in SCRIPTS.glob("*.sh"):
            proc = subprocess.run(["bash", "-n", str(path)], check=False, capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, f"{path}: {proc.stderr}")
        install = DEPLOY / "bundle" / "install.sh"
        proc = subprocess.run(["bash", "-n", str(install)], check=False, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_fleet_one_machine_fills_local_addresses(self):
        result = remote.plan_fleet({
            "dry_run": True,
            "machines": [{
                "host": "10.0.0.8", "port": "22", "user": "ubuntu", "key_path": "/tmp/cict-test-key",
                "os": "ubuntu-24.04", "method": "docker",
                "profiles": ["mariadb", "rustfs", "rabbitmq", "app"],
            }],
        }, DEPLOY, SCRIPTS, ENGINE_PATH)
        self.assertTrue(result["ok"], result.get("error"))
        self.assertFalse(result["cross"])
        self.assertIn("--db-host mariadb", result["command"])
        self.assertIn("--mq-host rabbitmq", result["command"])
        self.assertIn("--rustfs-upstream http://rustfs:9000", result["command"])
        self.assertIn("--profiles mariadb,rustfs,rabbitmq,app", result["command"])
        direct = remote.resolve_endpoints(
            [{"profiles": ["mariadb", "rustfs", "rabbitmq", "app"], "method": "direct-online", "host": "10.0.0.8"}],
            {0: "10.8.0.8"},
        )
        self.assertEqual(direct[1], "")
        self.assertEqual(direct[0]["endpoints"]["db_host"], "127.0.0.1")
        self.assertEqual(direct[0]["endpoints"]["rustfs_upstream"], "http://127.0.0.1:9000")
        self.assertEqual(direct[0]["remote_secrets"], [])

    def test_fleet_reads_ip_and_secrets_without_hand_filled_addresses(self):
        result = remote.plan_fleet({
            "machines": [
                {"host": "10.0.0.2", "user": "ubuntu", "key_path": "/tmp/cict-test-key",
                 "os": "ubuntu-24.04", "method": "docker", "profiles": ["mariadb"]},
                {"host": "10.0.0.3", "user": "ubuntu", "key_path": "/tmp/cict-test-key",
                 "os": "ubuntu-22.04", "method": "direct-online", "profiles": ["rabbitmq"]},
                {"host": "10.0.0.4", "user": "ubuntu", "key_path": "/tmp/cict-test-key",
                 "os": "ubuntu-24.04", "method": "direct-offline", "profiles": ["rustfs"],
                 "package_dir": "/opt/cict-direct-offline"},
                {"host": "10.0.0.8", "user": "ubuntu", "key_path": "/tmp/cict-test-key",
                 "os": "ubuntu-24.04", "method": "docker", "profiles": ["app"]},
            ],
        }, DEPLOY, SCRIPTS, ENGINE_PATH)
        self.assertTrue(result["ok"], result.get("error"))
        self.assertTrue(result["cross"])
        pending = [step for step in result["steps"] if step.get("pending_link")]
        self.assertEqual(len(pending), 1)
        self.assertNotIn("--db-host", pending[0]["command"])
        self.assertIn("--expect-os 22.04", result["command"])
        resolved, err = remote.resolve_endpoints(
            result["shape"], {0: "10.1.0.2", 1: "10.1.0.3", 2: "10.1.0.4", 3: "10.8.0.8"})
        self.assertEqual(err, "")
        self.assertEqual(resolved["endpoints"]["db_host"], "10.1.0.2")
        self.assertEqual(resolved["endpoints"]["mq_host"], "10.1.0.3")
        self.assertEqual(resolved["endpoints"]["rustfs_upstream"], "http://10.1.0.4:9000")
        self.assertEqual(resolved["remote_secrets"], ["mariadb", "rabbitmq", "rustfs"])
        self.assertTrue(remote.needs_expose(
            {"method": "direct-online", "index": 1, "profiles": ["rabbitmq"]},
            resolved["providers"], resolved["app_index"]))
        self.assertFalse(remote.needs_expose(
            {"method": "docker", "index": 0, "profiles": ["mariadb"]},
            resolved["providers"], resolved["app_index"]))

    def test_fleet_rejects_duplicates_empty_list_and_app_without_components(self):
        empty = remote.plan_fleet({"machines": []}, DEPLOY, SCRIPTS, ENGINE_PATH)
        self.assertFalse(empty["ok"])
        self.assertIn("添加机器", empty["error"])
        duplicate = remote.plan_fleet({"machines": [
            {"host": "10.0.0.2", "user": "ubuntu", "key_path": "/tmp/k", "os": "ubuntu-24.04",
             "method": "docker", "profiles": ["mariadb"]},
            {"host": "10.0.0.3", "user": "ubuntu", "key_path": "/tmp/k", "os": "ubuntu-24.04",
             "method": "docker", "profiles": ["mariadb"]},
        ]}, DEPLOY, SCRIPTS, ENGINE_PATH)
        self.assertFalse(duplicate["ok"])
        self.assertIn("只能装在一台", duplicate["error"])
        alone = remote.plan_fleet({"machines": [
            {"host": "10.0.0.8", "user": "ubuntu", "key_path": "/tmp/k", "os": "ubuntu-24.04",
             "method": "docker", "profiles": ["app"]},
        ]}, DEPLOY, SCRIPTS, ENGINE_PATH)
        self.assertFalse(alone["ok"])
        self.assertIn("mariadb", alone["error"])
        rocky = remote.plan_fleet({"machines": [
            {"host": "10.0.0.8", "user": "ubuntu", "key_path": "/tmp/k", "os": "rocky",
             "method": "direct-online", "profiles": ["mariadb"]},
        ]}, DEPLOY, SCRIPTS, ENGINE_PATH)
        self.assertFalse(rocky["ok"])
        self.assertIn("都走 Docker", rocky["error"])

    def test_discover_output_keeps_passwords_out_of_the_log(self):
        secret = "a" * 24
        rabbit = "b" * 24
        access = "c" * 16
        rust = "d" * 32
        parsed = remote.parse_discover_output([
            "CICT_MACHINE_IP=127.0.0.1 10.9.0.2",
            "CICT_FILE_BEGIN /etc/cict/secrets.env",
            f"CICT_DATABASE_PASSWORD={secret}",
            f"RABBITMQ_APP_PASSWORD={rabbit}",
            "CICT_FILE_END",
            "CICT_FILE_BEGIN /data/app/cict-docker/.env",
            f"RUSTFS_ACCESS_KEY={access}",
            f"RUSTFS_SECRET_KEY={rust}",
            "MARIADB_PASSWORD=should-not-win",
            "CICT_FILE_END",
            "普通日志",
        ])
        self.assertEqual(parsed["ip"], "10.9.0.2")
        self.assertEqual(parsed["secrets"]["db_password"], secret)
        self.assertEqual(parsed["secrets"]["rabbit_password"], rabbit)
        self.assertEqual(parsed["secrets"]["rustfs_access"], access)
        self.assertEqual(parsed["secrets"]["rustfs_secret"], rust)
        public = "\n".join(parsed["public"])
        for hidden in (secret, rabbit, access, rust, "should-not-win"):
            self.assertNotIn(hidden, public)
        self.assertIn("/etc/cict/secrets.env", parsed["source"])
        self.assertIn("普通日志", public)
        self.assertEqual(remote.first_ipv4("127.0.0.1 fe80::1 172.16.0.9"), "172.16.0.9")
        self.assertEqual(remote.redact(f"密码是 {secret}", [secret]), "密码是 [已隐藏]")

        script = remote.apply_link_script({
            "method": "docker",
            "target_dir": "/data/app/cict-docker",
            "endpoints": {
                "db_host": "10.9.0.2", "db_port": "3306",
                "mq_host": "10.9.0.3", "mq_port": "5672",
                "rustfs_upstream": "http://10.9.0.4:9000",
            },
            "secrets": {
                "db_password": secret, "rabbit_password": rabbit,
                "rustfs_access": access, "rustfs_secret": rust,
            },
            "public_s3": "http://10.9.0.4:9000",
        })
        self.assertNotIn(secret, script)
        self.assertNotIn(rabbit, script)
        checked = subprocess.run(["bash", "-n"], input=script, text=True, capture_output=True)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        python = script.split("python3 - <<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
        compile(python, "apply_link.py", "exec")
        expose = remote.expose_direct_script(["mariadb", "rabbitmq", "rustfs"])
        checked = subprocess.run(["bash", "-n"], input=expose, text=True, capture_output=True)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        compile(expose.split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0], "expose.py", "exec")
        discover = remote.discover_script("/data/app/cict-docker")
        checked = subprocess.run(["bash", "-n"], input=discover, text=True, capture_output=True)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertIn("/etc/cict/secrets.env", discover)
        with self.assertRaises(ValueError):
            remote.apply_link_script({
                "method": "direct-online",
                "secrets": {"db_password": "bad password value!!"},
            })

    def test_online_direct_writes_secrets_file_and_reuses_it(self):
        spec = importlib.util.spec_from_file_location(
            "run_online_direct", SCRIPTS / "run-online-direct.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        root = Path(tempfile.mkdtemp(prefix="cict-secrets-"))
        self.addCleanup(shutil.rmtree, root, True)
        path = root / "secrets.env"
        values, created = module.load_or_create_direct_secrets(path)
        self.assertTrue(created)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        text = path.read_text(encoding="utf-8")
        self.assertIn("CICT_DATABASE_PASSWORD=", text)
        self.assertNotIn(values["db_password"], "日志")
        again, created_again = module.load_or_create_direct_secrets(path)
        self.assertFalse(created_again)
        self.assertEqual(again["db_password"], values["db_password"])
        self.assertNotEqual(again["rabbit_password"], again["rabbit_admin_password"])


    def test_fleet_configures_credentials_before_starting_backend(self):
        with tempfile.TemporaryDirectory() as tmp:
            key = Path(tmp) / "key"
            key.touch()
            target = Path(tmp) / "app"
            target.mkdir()
            env = target / ".env"
            env.write_text("REDIS_PASSWORD=keep\nCICT_PUBLIC_S3_ENDPOINT=https://files.example\n")
            common = {"user": "ubuntu", "key_path": str(key), "os": "ubuntu-24.04", "method": "docker"}
            machines = [
                dict(common, host="10.1.0.1", profiles=["app"], app_jar="/opt/app.jar",
                     tag="test", target_dir=str(target)),
                dict(common, host="10.1.0.2", profiles=["mariadb", "rustfs", "rabbitmq"]),
            ]
            secret = "a" * 32
            logs, commands = [], []

            def fake_ssh(argv, script, append):
                if "CICT_FILE_BEGIN" in script:
                    self.assertNotIn("dump /etc/cict", script)
                    for line in ["CICT_MACHINE_IP=10.1.0.2", "CICT_FILE_BEGIN /srv/.env",
                                 "MARIADB_PORT=3307", "RABBITMQ_PORT=5673", "RUSTFS_PORT=9010",
                                 "MARIADB_PASSWORD=" + secret, "RABBITMQ_DEFAULT_PASS=" + "b" * 32,
                                 "RUSTFS_ACCESS_KEY=" + "c" * 16, "RUSTFS_SECRET_KEY=" + "d" * 32,
                                 "CICT_FILE_END"]:
                        append(line)
                else:
                    commands.append(script.splitlines()[-1])
                    if "--app-jar" in commands[-1]:
                        # 只执行写配置的前置段，不调用真实安装器。
                        prefix, command = script.rsplit("bash $WORKDIR/bundle/install.sh", 1)
                        self.assertIn("--db-host 10.1.0.2 --db-port 3307", command)
                        self.assertIn("--mq-port 5673", command)
                        self.assertIn("--rustfs-upstream http://10.1.0.2:9010", command)
                        self.assertNotIn("docker compose up", script)
                        self.assertNotIn(secret, script)
                        subprocess.run(["bash"], input="python3 - <<'PY'\n" + prefix.split(
                            "python3 - <<'PY'\n", 1)[1], text=True, check=True)
                        append("token link /?token=abcdef1234")
                        append("db=" + secret)
                return 0

            def run(_, fn):
                self.assertEqual(fn(logs.append), 0)
                return True

            with mock.patch.object(gui.JOB, "start_fn", run), mock.patch.object(remote, "stream_ssh", fake_ssh):
                result = gui.start_fleet({"machines": machines})
            self.assertTrue(result["ok"], result)
            self.assertEqual(len(commands), 2)
            self.assertIn("--app-jar", commands[-1])
            self.assertNotIn(secret, str(result) + str(logs))
            self.assertNotIn("abcdef1234", str(logs))
            current = gui.target_env(target)
            self.assertEqual(current["MARIADB_PASSWORD"], secret)
            self.assertEqual(current["RABBITMQ_DEFAULT_PASS"], "b" * 32)
            self.assertEqual(current["REDIS_PASSWORD"], "keep")
            self.assertEqual(current["CICT_PUBLIC_S3_ENDPOINT"], "https://files.example")
            self.assertEqual(env.stat().st_mode & 0o777, 0o600)

    def test_env_only_save_and_apply_do_not_require_backend(self):
        with tempfile.TemporaryDirectory() as target:
            result = gui.Handler.save_config(None, {"target_dir": target, "values": {"COMPOSE_PROFILES": "app"}})
            self.assertTrue(result["ok"], result)
            self.assertEqual(gui.target_env(target)["CICT_IMAGE_TAG"], "pending")
            self.assertIsNone(gui.online_install_options({"app_jar": "/opt/app.jar"}, True, "pending")[0])
            with mock.patch.object(gui, "compose_validate", return_value=(True, "")), \
                 mock.patch.object(gui, "run_docker", return_value=(None, "")), \
                 mock.patch.object(gui.JOB, "start", return_value=True) as start:
                self.assertTrue(gui.apply_changes(target)["ok"])
            command = start.call_args.args[0][-1]
            self.assertIn("up -d redis", command)
            self.assertIn("--no-deps nginx", command)
            self.assertNotIn(" cict", command)
            self.assertNotIn("mariadb", command)

    def test_direct_secrets_are_shared_across_old_and_new_consoles(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "secrets.env"
            path.write_text("DB_PASSWORD=" + "a"*32 + "\nRABBIT_PASSWORD=" + "b"*32 + "\n")
            with mock.patch.object(gui, "DIRECT_SECRET_FILE", path):
                saved, _ = gui._direct_secrets()
                self.assertEqual(saved["db_password"], "a"*32)
                self.assertEqual(saved["rabbit_password"], "b"*32)
                script = remote.apply_link_script({"method": "direct-offline", "secrets": {"db_password": "c"*32}})
                script = script.replace("load(overrides=values)", "load(pathlib.Path('secrets.env'), overrides=values)")
                shutil.copy(SCRIPTS / "run-online-direct.py", tmp)
                subprocess.run(["bash"], input=script, text=True, check=True, cwd=tmp)
                again, changed = gui._direct_secrets()
                self.assertFalse(changed)
                self.assertEqual(again, dict(saved, db_password="c"*32))

    def test_direct_acceptance_only_checks_local_services(self):
        context = engine.InstallContext({"profiles": "app"}, {}, lambda *_: None, lambda *_: None)
        with mock.patch.object(engine, "run_command") as run, \
             mock.patch.object(engine, "port_open", return_value=True) as ports, \
             mock.patch.object(engine.urllib.request, "urlopen") as response:
            response.return_value.__enter__.return_value.status = 200
            engine.task_acceptance(context, "acceptance")
        self.assertEqual({call.args[1] for call in ports.call_args_list}, {6379, 80, 9090})
        self.assertNotIn("mariadb", str(run.call_args_list))
        self.assertNotIn("rabbitmq", str(run.call_args_list))

    def test_fleet_preserves_local_admin_bindings_and_custom_entrypoint(self):
        script = remote.expose_direct_script(["rabbitmq", "rustfs"])
        self.assertNotIn("0.0.0.0:9001", script)
        self.assertNotIn('.replace("127.0.0.1", "0.0.0.0")', script)
        custom = 'ENTRYPOINT ["/usr/local/bin/start.sh"]\n'
        self.assertEqual(gui.ensure_backend_entrypoint(custom), custom)
        self.assertNotIn("--spring.datasource.password=", (DEPLOY / "docker-compose.yml").read_text())


class RemoteSshTest(unittest.TestCase):
    def test_gui_ssh_executes_selected_command_without_installing(self):
        work = Path(tempfile.mkdtemp(prefix="cict-ssh-"))
        self.addCleanup(shutil.rmtree, work, True)
        subprocess.run(["ssh-keygen", "-t", "ed25519", "-f", str(work / "host"), "-N", "", "-q"], check=True)
        subprocess.run(["ssh-keygen", "-t", "ed25519", "-f", str(work / "user"), "-N", "", "-q"], check=True)
        home = work / "home"
        (home / ".ssh").mkdir(parents=True)
        shutil.copy(work / "user.pub", home / ".ssh" / "authorized_keys")
        os.chmod(home, 0o700)
        os.chmod(home / ".ssh", 0o700)
        os.chmod(home / ".ssh" / "authorized_keys", 0o600)
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        config = work / "sshd_config"
        config.write_text(
            f"Port {port}\nListenAddress 127.0.0.1\nHostKey {work / 'host'}\n"
            f"PidFile {work / 'sshd.pid'}\n"
            f"AuthorizedKeysFile {home / '.ssh' / 'authorized_keys'}\n"
            "PasswordAuthentication no\nKbdInteractiveAuthentication no\n"
            "UsePAM no\nPermitRootLogin no\nStrictModes no\nPrintMotd no\n"
            "Subsystem sftp internal-sftp\n",
            encoding="utf-8",
        )
        log = work / "sshd.log"
        proc = subprocess.Popen(["/usr/sbin/sshd", "-f", str(config), "-E", str(log)])
        self.addCleanup(proc.terminate)
        for _ in range(50):
            if (work / "sshd.pid").is_file():
                break
            time.sleep(0.05)
        else:
            self.fail(log.read_text(encoding="utf-8", errors="replace"))

        httpd = gui.ThreadingHTTPServer(("127.0.0.1", 0), gui.Handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(httpd.shutdown)
        self.addCleanup(httpd.server_close)
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        with urllib.request.urlopen(base + "/", timeout=5) as resp:
            page = resp.read().decode()
        self.assertIn("① 部署", page)
        self.assertIn("按清单部署", page)
        self.assertIn("② 运行", page)
        self.assertIn("③ 数据", page)
        self.assertIn("④ 变更", page)
        self.assertIn("刷新状态", page)
        self.assertIn("导出本机数据", page)
        self.assertIn("应用变更", page)
        self.assertIn("在本机打直装离线包", page)
        self.assertIn("读取已装组件", page)
        self.assertIn("runManage", page)

        denied = json.dumps({
            "os": "rocky", "method": "direct-offline", "profiles": ["mariadb"],
            "host": "127.0.0.1", "port": port, "user": "ubuntu",
            "key_path": str(work / "user"),
        }).encode()
        request = urllib.request.Request(
            base + "/api/remote-install", data=denied,
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(request, timeout=5) as resp:
            body = json.loads(resp.read().decode())
        self.assertFalse(body["ok"])
        self.assertIn("都走 Docker", body["error"])

        accepted = json.dumps({
            "os": "ubuntu-24.04", "method": "docker", "profiles": ["mariadb"],
            "host": "127.0.0.1", "port": str(port), "user": os.environ.get("USER", "ubuntu"),
            "key_path": str(work / "user"), "dry_run": True,
            "target_dir": "/data/app/cict-docker",
        }).encode()
        request = urllib.request.Request(
            base + "/api/remote-install", data=accepted,
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(request, timeout=5) as resp:
            body = json.loads(resp.read().decode())
        self.assertTrue(body["ok"], body)
        self.assertIn("--profiles mariadb", body["command"])
        self.assertNotIn("install-offline", body["command"])
        deadline = time.time() + 30
        exit_code = None
        lines = []
        while time.time() < deadline:
            with urllib.request.urlopen(base + "/api/status?since=0", timeout=5) as resp:
                status = json.loads(resp.read().decode())
            lines = status["lines"]
            if not status["running"] and status["exit_code"] is not None:
                exit_code = status["exit_code"]
                break
            time.sleep(0.1)
        text = "\n".join(lines)
        self.assertEqual(exit_code, 0, text)
        self.assertIn("--online", text)
        self.assertIn("--profiles mariadb", text)
        self.assertNotIn("rabbitmq", text.split("--profiles mariadb", 1)[-1])

        seen = len(lines)
        fleet = json.dumps({
            "dry_run": True,
            "machines": [{
                "host": "127.0.0.1", "port": str(port), "user": os.environ.get("USER", "ubuntu"),
                "key_path": str(work / "user"), "os": "ubuntu-24.04", "method": "docker",
                "profiles": ["mariadb", "rustfs", "rabbitmq", "app"],
                "target_dir": "/data/app/cict-docker",
            }],
        }).encode()
        request = urllib.request.Request(
            base + "/api/remote-install", data=fleet,
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(request, timeout=5) as resp:
            body = json.loads(resp.read().decode())
        self.assertTrue(body["ok"], body)
        self.assertIn("--db-host mariadb", body["command"])
        self.assertNotIn("rm-db-host", body["command"])
        fleet_text = ""
        deadline = time.time() + 40
        while time.time() < deadline:
            with urllib.request.urlopen(base + f"/api/status?since={seen}", timeout=5) as resp:
                status = json.loads(resp.read().decode())
            fleet_text = "\n".join(status["lines"])
            if "按机器部署 退出码:" in fleet_text and not status["running"]:
                break
            time.sleep(0.1)
        self.assertIn("按机器部署 退出码: 0", fleet_text, fleet_text)
        self.assertIn("--profiles mariadb,rustfs,rabbitmq,app", fleet_text)
        self.assertIn("--db-host mariadb", fleet_text)
        self.addCleanup(lambda: os.kill(int((work / "sshd.pid").read_text()), 15)
                        if (work / "sshd.pid").is_file() else None)


class PageBrowserTest(unittest.TestCase):
    def test_headless_chrome_opens_each_page_without_syntax_error(self):
        chrome = shutil.which("google-chrome") or shutil.which("google-chrome-stable")
        if chrome is None:
            self.skipTest("没有 google-chrome")
        httpd = gui.ThreadingHTTPServer(("127.0.0.1", 0), gui.Handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(httpd.shutdown)
        self.addCleanup(httpd.server_close)
        base = f"http://127.0.0.1:{httpd.server_address[1]}/"
        pages = {
            "deploy": ("添加机器", "按清单部署"),
            "run": ("刷新状态", "加载日志"),
            "data": ("导出本机数据",),
            "change": ("应用变更", "检查更新"),
        }
        # 页面会轮询任务状态，Chrome 写出 DOM 后仍不退出。
        for name, needles in pages.items():
            work = Path(tempfile.mkdtemp(prefix=f"cict-dom-{name}-"))
            self.addCleanup(shutil.rmtree, work, True)
            dom_path = work / "dom.html"
            err_path = work / "dom.err"
            with dom_path.open("w", encoding="utf-8") as out, err_path.open("w", encoding="utf-8") as err:
                proc = subprocess.Popen(
                    [chrome, "--headless=new", "--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage",
                     "--timeout=8000", "--dump-dom", base + "?page=" + name],
                    stdout=out, stderr=err,
                )
                deadline = time.time() + 12
                while time.time() < deadline:
                    if proc.poll() is not None:
                        break
                    text = dom_path.read_text(encoding="utf-8", errors="replace") if dom_path.stat().st_size else ""
                    if "data-ops-ready" in text and f'data-page="{name}"' in text:
                        break
                    time.sleep(0.2)
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
            dom = dom_path.read_text(encoding="utf-8", errors="replace")
            err_text = err_path.read_text(encoding="utf-8", errors="replace")
            combined = dom + err_text
            self.assertIn("data-ops-ready", dom, name)
            self.assertIn(f'data-page="{name}"', dom, name)
            for needle in needles:
                self.assertIn(needle, dom, name)
            self.assertNotIn("SyntaxError", combined, name)
            self.assertNotIn("Unexpected token", combined, name)


if __name__ == "__main__":
    unittest.main()
