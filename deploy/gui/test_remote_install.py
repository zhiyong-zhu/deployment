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
        self.assertIn("⑦ 下游安装", page)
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
        self.assertIn("数据库地址", page)
        self.assertIn("runRemote", page)
        self.assertIn("onclick=\"runManage(\\''+act+'\\',\\''+svc+'\\')\"", page)
        self.assertNotIn("runManage(\\\\''", page)
        self.assertIn("CICT_DOWNLOAD=(\\S+)", page)
        self.assertNotIn("CICT_DOWNLOAD=(\\\\S+)", page)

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
        self.assertIn("⑦ 下游安装", page)
        self.assertIn("在下游执行安装", page)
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
        self.addCleanup(lambda: os.kill(int((work / "sshd.pid").read_text()), 15)
                        if (work / "sshd.pid").is_file() else None)


if __name__ == "__main__":
    unittest.main()
