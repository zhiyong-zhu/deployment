# CICT 运维控制台（Web UI）

单文件、仅依赖 Python 3 标准库的部署与运维控制台。**职责边界**：UI 只负责配置编辑、动作触发与结果展示；全部部署动作由 `deploy/bundle/install.sh` 完成，本程序不复制部署逻辑，install.sh 的幂等/密码/校验行为对 UI 完全一致。

## 启动

**推荐方式：`.run` 便携安装器（v1.6.0 起的默认流程）**——不带参数运行时先安装/更新常驻控制台（cict-ops systemd 服务，目录 `/data/app/cict-ops`），脚本随即退出并打印带令牌的访问地址，应用部署与日常运维全部在浏览器里完成：

```bash
sudo ./cict-installer.run          # 装好控制台即退出，按输出提示打开浏览器
```

等价的命令行入口：`sudo ./install.sh --online --console-only`（幂等，重跑即更新控制台自身）。兼容入口 `sudo ./cict-installer.run --gui` 保留一次性向导模式（无 systemd 的环境用）。

手动运行（仓库或安装包内）：

```bash
sudo python3 deploy/gui/deploy-gui.py    # 在线模式（deploy/gui/ 下）
sudo python3 deploy-gui.py               # 离线模式（bundle 解压目录内）
```

浏览器访问 `http://127.0.0.1:8788/?token=<令牌>`（令牌在安装完成输出与 `gui/console.env`）。远程操作先建 SSH 隧道：

```bash
ssh -L 8788:127.0.0.1:8788 <用户>@<服务器IP>
```

## 界面（七个页签）

页面按两条路径组织，不再拆成七个互不相干的页。

1. **① 部署**：点「添加机器」，每台填主机、SSH 用户、私钥、系统、安装方式和组件（mariadb、rustfs、rabbitmq、app；app 含 Redis、后端、Nginx）。一台四个都勾就是全套。然后「按清单部署」。部署时用 `hostname -I` 识别每台 IPv4，不手填数据库、MQ、RustFS 地址；密码从 `/etc/cict/secrets.env` 或部署目录 `.env` 读回，写到装 app 的那台。Ubuntu 22.04 和 24.04 都可以在线直装、离线直装或 Docker。Rocky 没有直装包，在线和离线都走 Docker。同一页可以只在这台运维机上跑 install.sh 或直装，也可以打 22.04 / 24.04 直装离线包。私钥填本机文件路径，不写入仓库。
2. **② 运行**：本机状态、健康验证、访问地址、服务启停重启、端口、容器日志。也可以选一台已添加的机器，读取已装组件后重启。
3. **③ 数据**：本机分别导出、导入四类持久化数据。MariaDB 为 `mariadb-dump` 全库（导入按 `DROP DATABASE` 覆盖同名库）；Redis / RabbitMQ 在停服务后打包 `data/redis`、`data/rabbitmq`，导入整目录替换（Redis 含 AOF）；RustFS 只通过 S3 API 读写存储桶 `pike`（与安装器和 `pike.file.s3.bucket` 一致），导入覆盖同名对象并删除备份中没有的对象。远程备份写在那台机器的 `/var/backups/cict/`，导出再取回运维机。
4. **④ 变更**：本机 `.env` 和配置文件、**应用变更**（`docker compose up -d`；重启容器不会重读 `.env`）、后端 JAR / 前端升级、控制台自更新，以及对已装机器上组件的更新。多机地址不在这里手填。

同一页的「在本机打直装离线包」可以在运维机上打 Ubuntu 22.04 或 24.04 的包（临时 apt 目录，不改本机软件源）。也可以继续用已发布的包：22.04 是 [direct-offline-22045-20261212](https://github.com/zhiyong-zhu/deployment/releases/tag/direct-offline-22045-20261212)，安装脚本是 `install-offline-2204.sh`；24.04 是 [direct-offline-20261211](https://github.com/zhiyong-zhu/deployment/releases/tag/direct-offline-20261211)，安装脚本是修好的 24.04 `install-offline.sh`。两份脚本分开，不并进只认 24.04 的那份。下游解压后，在安装表单里填解压目录。

管理已装服务：先填好 SSH，点「读取已装组件」。每个实际装上的组件旁边有「重启」「备份」「导出」「更新」。Docker 的更新会 pull 并重建该服务；直装换版本请再用相同组件执行一次安装。备份留在下游 `/var/backups/cict/`，导出再取回运维机。

使用顺序：在「部署」添加机器并勾选组件，点「查看将执行的命令」确认，再点「按清单部署」。地址和密码由部署过程填写，不用手抄。装完后到「运行」看状态和重启，到「数据」做导出备份，到「变更」改配置或升级。输出在底部任务抽屉。

所有长任务（安装/应用/升级/服务操作/下游安装）共用底部"任务输出"抽屉实时滚动，显示退出码。

## 自更新

控制台文件位于 `/data/app/cict-ops`（布局同 deploy/）。更新只覆盖控制台自身文件（gui/bundle/compose 模板），不动部署目录、`.env` 密码与访问令牌；更新后 systemd 服务自动重启。版本号来自发布 tag（make-portable.sh 打包时写入 `gui/VERSION`）。内网环境用"上传 .run 更新"。

## 安全边界

- 只绑定 `127.0.0.1:8788`，不对外监听；远程一律走 SSH 隧道
- **访问令牌**：`gui/console.env` 的 `SERVER_TOKEN`（安装时随机生成），所有 `/api/*` 校验 `X-Token` 头或 `?token=`；未配置时退化为无鉴权（仅限一次性安装向导场景，常驻服务必须配置）
- 以 root 运行（控制 docker 与写部署目录所需）；容器日志和「数据」页导出的备份都可能包含业务数据，不要把隧道或备份文件转发给不可信网络
- 密码只写入 `.env`（600），不进入安装报告与日志
