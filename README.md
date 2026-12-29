# CICT Deployment

- [部署文档](./deployment-guide.md)
- [Docker 主路线：部署文件与一键安装](./deploy/)（推荐，含 Web UI 部署向导）
- [Ubuntu 直装安装器](./installer/README.md)（备选路线；图形安装器在线，离线用 [installer/offline](./installer/offline/README.md)）

## 推荐部署形态

Windows 宿主机（Hyper-V / VMware 虚拟机，见部署文档第 2 章）或实体 Ubuntu 24.04 服务器 + Docker Compose，见部署文档第 1 章选型说明。

## 一键安装（Docker 主路线）

在线部署（目标机直接联网）。可先只装环境，再补应用包：

```bash
cd deploy
sudo ./bundle/install.sh --online
# 或一次装完：
sudo ./bundle/install.sh --online --app-jar <jar> --frontend <zip或目录> --tag <唯一版本号>
```

Windows 本机开发（已安装 Docker Desktop，不是生产路径）：双击 `deploy/bundle/install.cmd` 可只装依赖环境；带上 JAR/zip 则一次装完：

```bat
cd deploy\bundle
install.cmd
install.cmd -AppJar D:\pkg\cict.jar -Frontend D:\pkg\dist.zip -Tag 2.1.2
```

单文件便携安装器（不带 JAR/前端也能装环境，`--profiles` 拆开组件）：

```bash
cd deploy/bundle && ./make-portable.sh
sudo ./dist/cict-installer.run --online
sudo ./dist/cict-installer.run --online --profiles mariadb,rustfs
sudo ./dist/cict-installer.run --online --app-jar <jar> --frontend <zip> --tag <唯一版本号>
```

离线部署（联网机器制包，与目标机同架构同系统版本，已装 Docker、unzip、dpkg-dev）：

```bash
cd deploy/bundle
# 先装基础环境，包含六个基础镜像
./build-bundle.sh --env-only --tag env-ubuntu-24.04-amd64
# 或同时打包前后端
./build-bundle.sh --app-jar <jar> --frontend <zip或目录> --tag <唯一版本号>
```

目标机安装（幂等，重复执行即离线升级）：

```bash
sha256sum -c cict-offline-bundle-<tag>.tar.gz.sha256
tar -xzf cict-offline-bundle-<tag>.tar.gz
cd cict-offline-bundle && sudo ./install.sh
```

详见 [deploy/bundle/README.md](./deploy/bundle/README.md)。密码不进安装包，由目标机安装时随机生成。

## CI（GitHub Actions）

`.github/workflows/build.yml`：`deploy/` 有改动时自动执行语法检查、compose 编排校验、部署向导冒烟测试，并构建 `cict-installer.run` 上传为构建产物；推送 `v*` 标签时自动把便携安装器发布到 GitHub Release。

## Ubuntu 直装安装器（备选路线）

图形安装器（在线）：

```bash
cd installer
./build-binary-native.sh
./package.sh
```

生成的单文件二进制和 tar 包位于 `installer/dist/`。目标 Ubuntu 不需要安装 Python；构建机需要 Python、pip 和 PyInstaller，或者使用 `./build-binary.sh` 通过 Docker 构建。

直装离线包（不走 Docker，systemd）。联网的 Ubuntu 24.04 amd64 上打包，JAR 和前端可省略：

```bash
cd installer/offline
sudo ./build-offline.sh --app-jar <jar> --frontend <zip或目录> --tag <版本>
```

离线目标机：

```bash
sha256sum -c cict-direct-offline-<tag>.tar.gz.sha256
tar -xzf cict-direct-offline-<tag>.tar.gz
cd cict-direct-offline && sudo ./install-offline.sh
```

没有 JAR 或前端时，`install-offline.sh` 仍会装完 MariaDB、Redis、RabbitMQ、JDK、Nginx 和 RustFS。详见 [installer/offline/README.md](./installer/offline/README.md)。
