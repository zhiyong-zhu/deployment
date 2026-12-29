#!/usr/bin/env python3
"""运维控制台数据导出/导入测试。不依赖 Docker 或 RustFS。"""
import importlib.util
import io
import json
import shutil
import subprocess
import tarfile
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

GUI_PATH = Path(__file__).resolve().with_name("deploy-gui.py")
spec = importlib.util.spec_from_file_location("deploy_gui", GUI_PATH)
gui = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gui)

DUMP = (
    b"-- MariaDB dump 10.19  Distrib 10.11\n"
    b"CREATE DATABASE `cict`;\n"
    b"-- Dump completed on 2026-12-11 00:00:00\n"
)
SECRET = "SUPER_SECRET_DB_PASSWORD"


class Proc:
    def __init__(self, code=0, out=b"", err=b""):
        self.returncode = code
        self.stdout = out
        self.stderr = err


def xml_escape(text):
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


class PikeStore:
    def __init__(self):
        self.objects = {}
        self.bucket = False
        self.page_size = 1000
        self.mode = "ok"
        self.queries = []
        self.auth_seen = False


class PikeHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def _store(self):
        return self.server.store

    def _read_body(self):
        length = int(self.headers.get("Content-Length", "0") or 0)
        return self.rfile.read(length) if length else b""

    def _send(self, code, body=b"", content_type="application/xml"):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if data:
            self.wfile.write(data)

    def _key(self):
        path = urlparse(self.path).path
        prefix = "/pike/"
        if not path.startswith(prefix):
            return None
        return unquote(path[len(prefix):])

    def do_GET(self):
        store = self._store()
        if self.headers.get("Authorization"):
            store.auth_seen = True
        parsed = urlparse(self.path)
        if parsed.path.rstrip("/") == "/pike" and "list-type=2" in parsed.query:
            if not store.bucket:
                self._send(404, b"<Error><Code>NoSuchBucket</Code><Message>missing</Message></Error>")
                return
            query = parse_qs(parsed.query)
            store.queries.append(query)
            if store.mode == "loop":
                self._send(200, (
                    "<?xml version=\"1.0\"?><ListBucketResult "
                    "xmlns=\"http://s3.amazonaws.com/doc/2006-03-01/\">"
                    "<IsTruncated>true</IsTruncated>"
                    "<NextContinuationToken>again</NextContinuationToken>"
                    "</ListBucketResult>"
                ))
                return
            keys = sorted(store.objects)
            token = (query.get("continuation-token") or [""])[0]
            start = keys.index(token) + 1 if token else 0
            page = keys[start:start + store.page_size]
            truncated = start + store.page_size < len(keys)
            parts = [
                "<?xml version=\"1.0\"?><ListBucketResult "
                "xmlns=\"http://s3.amazonaws.com/doc/2006-03-01/\">"
            ]
            for key in page:
                body, _ctype = store.objects[key]
                parts.append(f"<Contents><Key>{xml_escape(key)}</Key><Size>{len(body)}</Size></Contents>")
            parts.append(f"<IsTruncated>{'true' if truncated else 'false'}</IsTruncated>")
            if truncated and page:
                parts.append(f"<NextContinuationToken>{xml_escape(page[-1])}</NextContinuationToken>")
            parts.append("</ListBucketResult>")
            self._send(200, "".join(parts))
            return
        key = self._key()
        if key is None or key not in store.objects:
            self._send(404, b"<Error><Code>NoSuchKey</Code><Message>missing</Message></Error>")
            return
        body, content_type = store.objects[key]
        self._send(200, body, content_type)

    def do_PUT(self):
        store = self._store()
        body = self._read_body()
        if urlparse(self.path).path.rstrip("/") == "/pike":
            store.bucket = True
            self._send(200, b"")
            return
        key = self._key()
        store.objects[key] = (body, self.headers.get("Content-Type") or "application/octet-stream")
        self._send(200, b"")

    def do_DELETE(self):
        store = self._store()
        key = self._key()
        if key in store.objects:
            del store.objects[key]
        self._send(204, b"")


class DataTransferTest(unittest.TestCase):
    def setUp(self):
        self._run = gui._run
        self._token = gui.SERVER_TOKEN
        self._job = gui.JOB.running
        gui.SERVER_TOKEN = ""
        gui.JOB.running = False
        self.calls = []
        self.running = {}
        self.restored = b""
        self.fail_stop = False
        self.fail_start = False
        self.marker = None
        self.dump_bytes = DUMP
        self.dump_code = 0
        self.dump_err = b""

    def tearDown(self):
        gui._run = self._run
        gui.SERVER_TOKEN = self._token
        gui.JOB.running = self._job
        if gui.DATA_LOCK.locked():
            gui.DATA_LOCK.release()

    def use_fake_docker(self):
        def fake(cmd, cwd=None, timeout=None, stdin=None, stdout=None):
            cmd = list(cmd)
            self.calls.append(cmd)
            text = " ".join(cmd)
            if len(cmd) >= 2 and cmd[1] == "inspect":
                flag = self.running.get(cmd[-1], False)
                if flag is None:
                    return Proc(1, b"", f"Error: No such object: {cmd[-1]}\n".encode())
                return Proc(0, b"true\n" if flag else b"false\n")
            if len(cmd) >= 4 and cmd[1:3] == ["compose", "stop"]:
                if self.fail_stop:
                    return Proc(1, b"", b"stop failed\n")
                if self.marker is not None:
                    self.marker.parent.mkdir(parents=True, exist_ok=True)
                    self.marker.write_text("after-stop")
                return Proc(0)
            if self.fail_start and len(cmd) >= 4 and cmd[1:3] == ["compose", "start"]:
                return Proc(1, b"", b"start failed\n")
            if "mariadb-dump" in text:
                if stdout is not None:
                    stdout.write(self.dump_bytes)
                return Proc(self.dump_code, None, self.dump_err)
            if "mariadb -uroot" in text:
                self.restored = stdin.read() if stdin is not None else b""
                return Proc(0)
            return Proc(0)

        gui._run = fake

    def make_target(self):
        root = Path(tempfile.mkdtemp(prefix="cict-target-"))
        self.addCleanup(shutil.rmtree, root, True)
        (root / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
        (root / "data").mkdir()
        (root / ".env").write_text(
            f"MARIADB_ROOT_PASSWORD={SECRET}\nREDIS_PASSWORD={SECRET}\n"
            f"RABBITMQ_DEFAULT_PASS={SECRET}\n",
            encoding="utf-8",
        )
        return root

    def command_blob(self):
        return "\n".join(" ".join(cmd) for cmd in self.calls)

    def test_catalog_describes_overwrite(self):
        catalog = gui.data_catalog()
        kinds = {item["id"]: item for item in catalog["kinds"]}
        self.assertEqual(list(kinds), ["mariadb", "redis", "rabbitmq", "rustfs"])
        self.assertIn("DROP DATABASE", kinds["mariadb"]["overwrite"])
        self.assertIn("mysql 系统库", kinds["mariadb"]["overwrite"])
        self.assertIn("data/redis", kinds["redis"]["overwrite"])
        self.assertIn("AOF", kinds["redis"]["summary"])
        self.assertIn("data/rabbitmq", kinds["rabbitmq"]["overwrite"])
        self.assertIn("持久化消息", kinds["rabbitmq"]["overwrite"])
        self.assertIn("pike", kinds["rustfs"]["overwrite"])
        self.assertIn("同名 key", kinds["rustfs"]["overwrite"])
        self.assertIn("删除", kinds["rustfs"]["overwrite"])
        self.assertIn("不直接拷贝 data/rustfs", kinds["rustfs"]["summary"])
        self.assertEqual(gui.PIKE_BUCKET, "pike")

    def test_sigv4_matches_aws_get_example(self):
        payload = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        auth = gui.sign_aws4(
            method="GET",
            uri="/test.txt",
            query={},
            headers={
                "host": "examplebucket.s3.amazonaws.com",
                "range": "bytes=0-9",
                "x-amz-content-sha256": payload,
                "x-amz-date": "20130524T000000Z",
            },
            payload_hash=payload,
            access_key="AKIDEXAMPLE",
            secret_key="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
            amz_date="20130524T000000Z",
        )
        self.assertIn(
            "Signature=f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41",
            auth,
        )
        self.assertEqual(
            gui._canonical_query({
                "max-keys": "1000",
                "list-type": "2",
                "continuation-token": "a/b c",
            }),
            "continuation-token=a%2Fb%20c&list-type=2&max-keys=1000",
        )

    def test_mariadb_export_and_import_roundtrip_without_password_on_cmdline(self):
        self.use_fake_docker()
        root = self.make_target()
        self.running["cict-mariadb"] = True
        self.running["cict-app"] = True
        path, filename, err = gui.export_data(str(root), "mariadb")
        self.assertIsNone(err, err)
        self.addCleanup(path.unlink, missing_ok=True)
        self.assertTrue(filename.startswith("cict-mariadb-"))
        self.assertNotIn(SECRET, self.command_blob())
        self.assertIn("--single-transaction", self.command_blob())
        self.assertIn("--add-drop-database", self.command_blob())
        self.assertIn('"$MARIADB_ROOT_PASSWORD"', self.command_blob())
        self.calls.clear()
        result = gui.import_data(str(root), "mariadb", str(path))
        self.assertTrue(result["ok"], result)
        self.assertIn("DROP DATABASE", result["overwrite"])
        self.assertIn("重新启动 cict", result["note"])
        self.assertEqual(self.restored, DUMP)
        self.assertNotIn(SECRET, self.command_blob())
        stop = next(i for i, cmd in enumerate(self.calls) if cmd[1:4] == ["compose", "stop", "cict"])
        restore = next(i for i, cmd in enumerate(self.calls) if "mariadb -uroot" in " ".join(cmd))
        start = next(i for i, cmd in enumerate(self.calls) if cmd[1:4] == ["compose", "start", "cict"])
        self.assertLess(stop, restore)
        self.assertLess(restore, start)

    def test_mariadb_import_leaves_stopped_backend_stopped(self):
        self.use_fake_docker()
        root = self.make_target()
        self.running["cict-mariadb"] = True
        self.running["cict-app"] = False
        path, _name, err = gui.export_data(str(root), "mariadb")
        self.assertIsNone(err, err)
        self.addCleanup(path.unlink, missing_ok=True)
        self.calls.clear()
        result = gui.import_data(str(root), "mariadb", str(path))
        self.assertTrue(result["ok"], result)
        self.assertNotIn("重新启动 cict", result["note"])
        self.assertFalse(any(cmd[1:3] == ["compose", "stop"] for cmd in self.calls))

    def test_mariadb_export_requires_running_server(self):
        self.use_fake_docker()
        root = self.make_target()
        self.running["cict-mariadb"] = False
        _path, _name, err = gui.export_data(str(root), "mariadb")
        self.assertIn("未在运行", err)
        self.dump_bytes = b"not a dump"
        self.running["cict-mariadb"] = True
        _path, _name, err = gui.export_data(str(root), "mariadb")
        self.assertIn("没有产出有效", err)
        self.dump_bytes = DUMP
        self.dump_code = 1
        self.dump_err = b"Access denied for user\n"
        _path, _name, err = gui.export_data(str(root), "mariadb")
        self.assertIn("Access denied", err)

    def _volume_roundtrip(self, kind, rel, container):
        self.use_fake_docker()
        root = self.make_target()
        volume = root / rel
        volume.mkdir()
        (volume / "keep.txt").write_text("original", encoding="utf-8")
        nested = volume / "nested"
        nested.mkdir()
        (nested / ".hidden").write_text("cookie", encoding="utf-8")
        self.running[container] = True
        self.marker = volume / "stopped.txt"
        path, filename, err = gui.export_data(str(root), kind)
        self.assertIsNone(err, err)
        self.addCleanup(path.unlink, missing_ok=True)
        self.assertTrue(filename.startswith(f"cict-{kind}-"))
        with tarfile.open(path) as tar:
            names = tar.getnames()
        self.assertIn("volume/stopped.txt", names)
        self.assertIn("volume/nested/.hidden", names)
        stop = next(i for i, cmd in enumerate(self.calls) if cmd[1:4] == ["compose", "stop", kind])
        start = next(i for i, cmd in enumerate(self.calls) if cmd[1:4] == ["compose", "start", kind])
        self.assertLess(stop, start)
        (volume / "keep.txt").write_text("mutated", encoding="utf-8")
        (volume / "extra.txt").write_text("gone", encoding="utf-8")
        owner = volume.stat().st_uid
        self.calls.clear()
        self.marker = None
        result = gui.import_data(str(root), kind, str(path))
        self.assertTrue(result["ok"], result)
        self.assertIn(rel, result["overwrite"])
        self.assertEqual((volume / "keep.txt").read_text(encoding="utf-8"), "original")
        self.assertEqual((nested / ".hidden").read_text(encoding="utf-8"), "cookie")
        self.assertFalse((volume / "extra.txt").exists())
        self.assertEqual(volume.stat().st_uid, owner)
        self.assertTrue(any(cmd[1:4] == ["compose", "stop", kind] for cmd in self.calls))
        self.assertTrue(any(cmd[1:4] == ["compose", "start", kind] for cmd in self.calls))
        self.assertNotIn(SECRET, self.command_blob())

    def test_redis_persistence_roundtrip_replaces_directory(self):
        self._volume_roundtrip("redis", "data/redis", "cict-redis")

    def test_rabbitmq_persistence_roundtrip_keeps_dotfiles(self):
        self._volume_roundtrip("rabbitmq", "data/rabbitmq", "cict-rabbitmq")

    def test_volume_export_without_container_and_rejects_symlink(self):
        self.use_fake_docker()
        root = self.make_target()
        volume = root / "data" / "redis"
        volume.mkdir()
        (volume / "keep.txt").write_text("cold", encoding="utf-8")
        self.running["cict-redis"] = None
        path, _name, err = gui.export_data(str(root), "redis")
        self.assertIsNone(err, err)
        self.addCleanup(path.unlink, missing_ok=True)
        self.assertFalse(any(cmd[1:3] == ["compose", "stop"] for cmd in self.calls))
        (volume / "link").symlink_to("keep.txt")
        self.running["cict-redis"] = True
        self.calls.clear()
        _path, _name, err = gui.export_data(str(root), "redis")
        self.assertIn("符号链接", err)
        self.assertTrue(any(cmd[1:4] == ["compose", "start", "redis"] for cmd in self.calls))

    def test_empty_redis_import_wipes_existing_files(self):
        self.use_fake_docker()
        root = self.make_target()
        volume = root / "data" / "redis"
        volume.mkdir()
        self.running["cict-redis"] = False
        path, _name, err = gui.export_data(str(root), "redis")
        self.assertIsNone(err, err)
        self.addCleanup(path.unlink, missing_ok=True)
        (volume / "keep.txt").write_text("wipe-me", encoding="utf-8")
        result = gui.import_data(str(root), "redis", str(path))
        self.assertTrue(result["ok"], result)
        self.assertFalse((volume / "keep.txt").exists())

    def test_stop_and_start_failures(self):
        self.use_fake_docker()
        root = self.make_target()
        volume = root / "data" / "redis"
        volume.mkdir()
        (volume / "keep.txt").write_text("x", encoding="utf-8")
        self.running["cict-redis"] = True
        self.fail_stop = True
        _path, _name, err = gui.export_data(str(root), "redis")
        self.assertIn("停止 redis 失败", err)
        self.assertFalse(any(cmd[1:3] == ["compose", "start"] for cmd in self.calls))
        self.fail_stop = False
        self.fail_start = True
        _path, _name, err = gui.export_data(str(root), "redis")
        self.assertIn("重新启动 redis 失败", err)

    def test_rejects_wrong_kind_traversal_symlink_and_bad_hash(self):
        self.use_fake_docker()
        root = self.make_target()
        volume = root / "data" / "redis"
        volume.mkdir()
        (volume / "keep.txt").write_text("original", encoding="utf-8")
        self.running["cict-redis"] = False
        path, _name, err = gui.export_data(str(root), "redis")
        self.assertIsNone(err, err)
        self.addCleanup(path.unlink, missing_ok=True)
        wrong = gui.import_data(str(root), "mariadb", str(path))
        self.assertFalse(wrong["ok"])
        self.assertIn("Redis 持久化", wrong["error"])
        self.assertIn("MariaDB", wrong["error"])

        outside = root / "escaped.txt"
        bad = root / "bad.tar.gz"
        with tarfile.open(bad, "w:gz") as tar:
            payload = b"pwn"
            info = tarfile.TarInfo("../escaped.txt")
            info.size = len(payload)
            tar.addfile(info, io.BytesIO(payload))
        denied = gui.import_data(str(root), "redis", str(bad))
        self.assertFalse(denied["ok"])
        self.assertIn("路径非法", denied["error"])
        self.assertFalse(outside.exists())

        linked = root / "link.tar.gz"
        with tarfile.open(linked, "w:gz") as tar:
            info = tarfile.TarInfo("volume/link")
            info.type = tarfile.SYMTYPE
            info.linkname = "/tmp"
            tar.addfile(info)
        denied = gui.import_data(str(root), "redis", str(linked))
        self.assertFalse(denied["ok"])
        self.assertIn("链接", denied["error"])

        tampered = root / "tampered.tar.gz"
        with tarfile.open(path) as src, tarfile.open(tampered, "w:gz") as dst:
            for member in src.getmembers():
                if member.name == "manifest.json":
                    manifest = json.loads(src.extractfile(member).read().decode())
                    manifest["payload_sha256"] = "0" * 64
                    raw = (json.dumps(manifest) + "\n").encode()
                    info = tarfile.TarInfo("manifest.json")
                    info.size = len(raw)
                    dst.addfile(info, io.BytesIO(raw))
                else:
                    extracted = src.extractfile(member) if member.isfile() else None
                    dst.addfile(member, extracted)
        denied = gui.import_data(str(root), "redis", str(tampered))
        self.assertFalse(denied["ok"])
        self.assertIn("校验失败", denied["error"])
        self.assertEqual((volume / "keep.txt").read_text(encoding="utf-8"), "original")

    def test_unknown_kind_and_busy_lock(self):
        _path, _name, err = gui.export_data("/tmp", "s3")
        self.assertEqual(err, "未知的数据类型")
        gui.JOB.running = True
        _path, _name, err = gui.export_data("/tmp", "redis")
        self.assertIn("任务", err)
        gui.JOB.running = False
        self.assertTrue(gui.DATA_LOCK.acquire(blocking=False))
        try:
            blocked = gui.service_action("/tmp", "redis", "stop")
        finally:
            gui.DATA_LOCK.release()
        self.assertFalse(blocked["ok"])
        self.assertIn("数据导出或导入", blocked["error"])

    def start_pike(self):
        store = PikeStore()
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), PikeHandler)
        httpd.store = store
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(httpd.shutdown)
        self.addCleanup(httpd.server_close)
        return store, httpd.server_address[1]

    def write_rustfs_env(self, root, port):
        (root / ".env").write_text(
            "RUSTFS_BIND_ADDRESS=127.0.0.1\n"
            f"RUSTFS_PORT={port}\n"
            "RUSTFS_ACCESS_KEY=AKIATEST\n"
            "RUSTFS_SECRET_KEY=secretsecretsecret1\n",
            encoding="utf-8",
        )

    def test_rustfs_pike_roundtrip_overwrites_and_deletes(self):
        store, port = self.start_pike()
        root = self.make_target()
        self.write_rustfs_env(root, port)
        _path, _name, err = gui.export_data(str(root), "rustfs")
        self.assertIn("不存在", err)

        client = gui.S3Client("127.0.0.1", port, "AKIATEST", "secretsecretsecret1")
        status, _body, _headers = client.request("PUT", "/pike", body=b"")
        self.assertEqual(status, 200)
        samples = {
            "a&b": (b"one", "text/plain"),
            "dir/file name.txt": (b"two-bytes", "application/octet-stream"),
        }
        for key, (body, content_type) in samples.items():
            status, _body, _headers = client.request(
                "PUT", gui._object_uri(key), body=body, content_type=content_type)
            self.assertEqual(status, 200, key)
        store.page_size = 1
        path, filename, err = gui.export_data(str(root), "rustfs")
        self.assertIsNone(err, err)
        self.addCleanup(path.unlink, missing_ok=True)
        self.assertTrue(filename.startswith("cict-rustfs-"))
        self.assertTrue(store.auth_seen)
        listed = [query for query in store.queries if (query.get("max-keys") or [""])[0] == "1000"]
        self.assertGreaterEqual(len(listed), 2)
        self.assertIn("continuation-token", listed[1])

        store.objects["a&b"] = (b"changed", "text/plain")
        store.objects["only-live"] = (b"extra", "text/plain")
        result = gui.import_data(str(root), "rustfs", str(path))
        self.assertTrue(result["ok"], result)
        self.assertIn("pike", result["overwrite"])
        self.assertIn("删除备份中不存在的 1 个对象", result["note"])
        self.assertEqual(store.objects["a&b"][0], b"one")
        self.assertEqual(store.objects["dir/file name.txt"][0], b"two-bytes")
        self.assertNotIn("only-live", store.objects)
        self.assertTrue(store.objects["a&b"][1].startswith("text/plain"))

    def test_empty_pike_import_clears_bucket_and_can_recreate_it(self):
        store, port = self.start_pike()
        root = self.make_target()
        self.write_rustfs_env(root, port)
        store.bucket = True
        path, _name, err = gui.export_data(str(root), "rustfs")
        self.assertIsNone(err, err)
        self.addCleanup(path.unlink, missing_ok=True)
        store.objects["leftover"] = (b"x", "text/plain")
        result = gui.import_data(str(root), "rustfs", str(path))
        self.assertTrue(result["ok"], result)
        self.assertEqual(store.objects, {})

        store.bucket = False
        store.objects.clear()
        client = gui.S3Client("127.0.0.1", port, "AKIATEST", "secretsecretsecret1")
        client.request("PUT", "/pike", body=b"")
        client.request("PUT", gui._object_uri("kept"), body=b"keep-me", content_type="text/plain")
        full, _name, err = gui.export_data(str(root), "rustfs")
        self.assertIsNone(err, err)
        self.addCleanup(full.unlink, missing_ok=True)
        store.bucket = False
        store.objects.clear()
        result = gui.import_data(str(root), "rustfs", str(full))
        self.assertTrue(result["ok"], result)
        self.assertTrue(store.bucket)
        self.assertEqual(store.objects["kept"][0], b"keep-me")

    def test_pike_listing_loop_is_rejected(self):
        store, port = self.start_pike()
        root = self.make_target()
        self.write_rustfs_env(root, port)
        store.bucket = True
        store.mode = "loop"
        _path, _name, err = gui.export_data(str(root), "rustfs")
        self.assertIn("分页没有前进", err)

    def test_ops_page_script_parses(self):
        """页面脚本必须能被解析。管理按钮的引号写在原始字符串里，多一个反斜杠会在打开页面时报 Unexpected string。"""
        page = gui.PAGE
        script = page.split("<script>", 1)[1].split("</script>", 1)[0]
        button = next(line.strip() for line in script.splitlines() if "html+=" in line and "runManage" in line)
        download = next(line.strip() for line in script.splitlines() if "CICT_DOWNLOAD" in line and ".match(" in line)
        self.assertEqual(
            button,
            "html+='<button class=\"btn\" style=\"margin-right:6px\" "
            "onclick=\"runManage(\\''+act+'\\',\\''+svc+'\\')\">'+zh+'</button>';",
        )
        self.assertEqual(download, "const dl=all.match(/CICT_DOWNLOAD=(\\S+)/);")
        node = shutil.which("node")
        if node is None:
            return
        with tempfile.NamedTemporaryFile("w", suffix=".js") as handle:
            handle.write(script)
            handle.flush()
            checked = subprocess.run([node, "--check", handle.name], capture_output=True, text=True)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        expected = (
            '<button class="btn" style="margin-right:6px" '
            "onclick=\"runManage('restart','mariadb')\">重启</button>"
        )
        harness = (
            "const all='before\\nCICT_DOWNLOAD=/api/remote-download?id=abc123\\nafter';\n"
            + download + "\n"
            + "if(!dl||dl[1]!=='/api/remote-download?id=abc123'){console.error(JSON.stringify(dl));process.exit(1)}\n"
            + "let html='';const act='restart',svc='mariadb',zh='重启';\n"
            + button + "\n"
            + "if(html!==" + json.dumps(expected) + "){console.error(html);process.exit(2)}\n"
        )
        ran = subprocess.run([node, "-e", harness], capture_output=True, text=True)
        self.assertEqual(ran.returncode, 0, ran.stderr or ran.stdout)

    def test_http_page_and_api(self):
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), gui.Handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(httpd.shutdown)
        self.addCleanup(httpd.server_close)
        port = httpd.server_address[1]
        base = f"http://127.0.0.1:{port}"

        with urllib.request.urlopen(base + "/", timeout=5) as resp:
            page = resp.read().decode()
        self.assertIn("③ 数据", page)
        self.assertIn("MariaDB 数据", page)
        self.assertIn("Redis 持久化", page)
        self.assertIn("RabbitMQ 持久化", page)
        self.assertIn("桶 pike", page)
        self.assertIn("importData", page)

        with urllib.request.urlopen(base + "/api/data/kinds", timeout=5) as resp:
            catalog = json.loads(resp.read().decode())
        self.assertEqual([item["id"] for item in catalog["kinds"]], list(gui.DATA_KIND_ORDER))

        with urllib.request.urlopen(base + "/api/data/export?kind=nope", timeout=5) as resp:
            body = json.loads(resp.read().decode())
        self.assertFalse(body["ok"])

        request = urllib.request.Request(
            base + "/api/data/import?kind=redis", data=b"not-a-gzip", method="POST")
        with urllib.request.urlopen(request, timeout=5) as resp:
            body = json.loads(resp.read().decode())
        self.assertFalse(body["ok"])
        self.assertIn("不是有效的备份压缩包", body["error"])

        gui.SERVER_TOKEN = "token-1"
        try:
            urllib.request.urlopen(base + "/api/data/kinds", timeout=5)
        except urllib.error.HTTPError as exc:
            with exc:
                self.assertEqual(exc.code, 401)
        else:
            self.fail("缺少令牌时应该拒绝")


if __name__ == "__main__":
    unittest.main()
