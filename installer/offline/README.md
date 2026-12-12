# CICT Ubuntu 24.04 直装离线包

在不使用 Docker 的 Ubuntu 24.04 上，把部署文档第 5–6 章的直装步骤收成两个脚本：

| 脚本 | 在哪台机器上跑 | 做什么 |
|------|----------------|--------|
| `build-offline.sh` | 联网的 Ubuntu 24.04 amd64 | 下载 deb、Redis/Nginx 源码、RustFS 二进制，打成一个离线包 |
| `install-offline.sh` | 离线的 Ubuntu 24.04 amd64 | 用这个包装完 MariaDB、Redis、RabbitMQ、OpenJDK、Nginx、RustFS，并在有应用包时部署后端和前端 |

图形安装器（`installer/` 根目录的二进制）仍然只做在线安装。Docker 主路线仍使用 `deploy/bundle/`。

## 组件

与第 6 章和 `installer/installer_engine.py` 一致：

| 组件 | 版本 | 安装方式 |
|------|------|----------|
| MariaDB | 11.4 | deb，数据目录 `/data/db/mysql`，`lower_case_table_names=1` |
| Redis | 7.4.10 | 源码编译到 `/data/app/redis` |
| RabbitMQ / Erlang | 4.3 / 27 | deb |
| OpenJDK | 17（headless） | deb |
| Nginx | 1.28.3 | 源码编译到 `/data/app/nginx` |
| RustFS | 1.0.0-rc.2 | MUSL 二进制，`/usr/local/bin/rustfs` |

配置文件（监听地址、systemd 单元、按内存计算的 MariaDB buffer pool 和 JVM 堆）与在线安装器相同。密码在目标机第一次安装时生成，写入 `/etc/cict/secrets.env`（权限 600），不放进离线包，也不写入安装报告。

## 打包

在与目标机同架构、同系统版本的联网 Ubuntu 24.04 amd64 上：

```bash
cd installer/offline
sudo ./build-offline.sh --tag 2.1.2
```

JAR 和前端可以一起打进包，也可以都省略，或只给其中一个：

```bash
sudo ./build-offline.sh \
  --app-jar /path/to/cict.jar \
  --frontend /path/to/dist.zip \
  --tag 2.1.2
```

`--frontend` 接受 zip，或包含 `index.html`（也可以在 `dist/index.html`）的目录。

产物在 `installer/offline/dist/`：

- `cict-direct-offline-<tag>.tar.gz`
- `cict-direct-offline-<tag>.tar.gz.sha256`

制包会在这台机器上写入 MariaDB 11.4 与 Team RabbitMQ 的 apt 源（与第 6.2 节相同），只下载 deb，不安装这些服务。需要能访问：

- `mirrors.aliyun.com`（不通则改用 `deb.mariadb.org`）
- `deb.mariadb.org` / `mariadb.org`（签名密钥）
- `deb1.rabbitmq.com`、`deb2.rabbitmq.com`、`keys.openpgp.org`
- `download.redis.io`、`nginx.org`、`github.com`

## 部署

把两个文件拷到离线的 Ubuntu 24.04 amd64 上：

```bash
sha256sum -c cict-direct-offline-<tag>.tar.gz.sha256
tar -xzf cict-direct-offline-<tag>.tar.gz
cd cict-direct-offline
sudo ./install-offline.sh
```

重复执行会保留 `/data/db/mysql`、RustFS 数据和 `/etc/cict/secrets.env`，并重新套用配置。已有 JAR 时会重启 `cict`。

安装报告：`/var/log/cict-installer/direct-offline-report.txt`（不含密码）。

脚本不启用 UFW，避免锁死非标准 SSH 端口。确认 SSH 端口后，按网络策略手工放行 `80/tcp`。MariaDB、Redis、RabbitMQ、RustFS 和后端默认只听 `127.0.0.1`。

索引里的 `Filename` 必须是 `./xxx.deb`。apt 会把 `file:` 仓库目录和 `Filename` 拼在一起；如果 `Filename` 已经是绝对路径，取包路径会变成「仓库目录 + 绝对路径」，报 `File not found`。安装不能加 `--no-download`，否则 apt 不去本地仓库取 deb，dpkg 只会拿到文件名。也不要 `apt install ./*.deb`：仓库里有互相冲突的可选包（`make` 与 `make-guile`、`cron` 与 `bcron` 等），只能按脚本里的包名安装。

已经解压、并且索引曾被改成绝对路径的包，在解压目录的上一级路径是 `/home` 时，先补一条软链接再安装：

```bash
sudo ln -sfn /home /home/testuser/cict-direct-offline/deb-repo/home
sudo ./install-offline.sh
```

软链接让被拼出来的路径重新指回真正的 deb。更新后的脚本会在安装前把 `Filename` 收成 `./文件名`，新包不需要这条软链接。

## 没有 JAR / 前端

缺 JAR、缺前端，或两者都缺，安装都会成功：先把运行环境装完。包内如果有 `app/app.jar` 或 `app/frontend/index.html`，不带参数就会用它们。

事后补应用（在解压目录里）：

```bash
sudo ./install-offline.sh --app-jar /path/to/cict.jar --frontend /path/to/dist.zip
```

只补其中一项也可以。显式传入的路径必须真实存在；路径写错会失败，没有提供则跳过对应的那一项。

升级应用同样是换新的 JAR 或前端后再跑一遍。回滚后端时，把 `current.jar` 指回 `/data/app/cict/releases/` 里的旧文件，再 `sudo systemctl restart cict`。

`--force-secrets` 会丢掉已记录的密码并改写数据库账号和 RabbitMQ 密码。只有确定要轮换时才用。
