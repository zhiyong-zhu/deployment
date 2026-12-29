# CICT 一键安装脚本（在线 / 离线）

主路线（Docker Compose）的一键交付工具。`install.sh` 是同一个脚本、两种模式：

| 模式 | 命令 | 执行位置 | 行为 |
|------|------|---------|------|
| 在线（仅环境） | `sudo ./install.sh --online` | 仓库 `deploy/bundle/` 下 | 装 Docker Engine、拉官方镜像、启动 MariaDB、Redis、RabbitMQ、RustFS 和 Nginx 示例页 |
| 在线（完整） | `sudo ./install.sh --online --app-jar <jar> --frontend <zip或目录> --tag <版本>` | 同上 | 在上一行基础上构建后端并启动全部服务；jar/zip 也可稍后补上再重跑 |
| 离线 | `sudo ./install.sh` | `build-bundle.sh` 产物的解压目录内 | 校验 manifest → 离线装 Docker Engine（本地 deb 仓库）→ 加载镜像 tar |

两种模式共用的后续步骤：同步项目文件到部署目录 → 生成随机密码 `.env`（600 权限）→ `compose up -d`（或缺应用包时只起依赖服务）→ 健康等待 → 创建 RabbitMQ 管理账号 → 输出验收报告。脚本幂等：保留 `.env` 与数据卷，重跑即升级。

## Windows 本机（Docker Desktop，仅开发/演示）

`install.cmd` / `install.ps1` 给已经装好 Docker Desktop 的 Windows 开发机用，不安装 Docker Engine，也不安装 Linux 上的运维控制台。生产环境仍用上面的 `install.sh`。

```bat
cd deploy\bundle
install.cmd
install.cmd -AppJar D:\pkg\cict.jar -Frontend D:\pkg\dist.zip -Tag 2.1.2
```

不带 JAR/zip 时只装依赖环境；也可以把 JAR 和前端 zip 拖到 `install.cmd` 上做完整部署。同目录如果只有一个 `.jar` 和一个 `.zip`，双击时会直接用它们。参数名同时接受 `-AppJar` 和 `--app-jar`。

- 默认目录 `C:\cict-docker`（写不了就落到用户目录）。成功后记在 `%LOCALAPPDATA%\cict-docker\deploy.env`，下次不带 `-TargetDir` 会沿用
- 重跑保留 `.env` 和 `data\`。换后端时 `-Tag` 必须是新版本号
- Docker 可用内存低于 12GB 时自动降低 MariaDB / JVM 内存；`-LowMemory` 可强制这样做
- Hub 拉不动时按响应时间试公共镜像加速，拉下来再打回原始镜像名，不改 Docker Desktop 的引擎配置
- 80 端口被非 Docker 程序占用时，首次安装改用 8080

## 单文件便携安装器（在线部署）

`make-portable.sh` 把 Docker 配置、运维控制台和直装脚本内嵌为一个自解压可执行 `dist/cict-installer.run`。不带 JAR 和前端也能装环境；用 `--profiles` 选择本机组件（写入 `COMPOSE_PROFILES`）。

```bash
./make-portable.sh
sudo ./dist/cict-installer.run                       # 不带参数：只装运维控制台
sudo ./dist/cict-installer.run --online              # 不带 jar/zip：四个组件的依赖环境
sudo ./dist/cict-installer.run --online --profiles mariadb,rustfs
sudo ./dist/cict-installer.run --online --profiles rabbitmq,app
sudo ./dist/cict-installer.run --online --app-jar <jar> --frontend <zip> --tag <版本>
```

`--profiles` 取值：`mariadb`、`rustfs`、`rabbitmq`、`app`（Redis + 后端 + Nginx）。不含 `app` 不部署后端。首次安装含 `app` 但没给 JAR 时启动 Redis 和 Nginx，保留现有前端或显示示例页。参数与 `install.sh` 完全一致。离线部署不适用（GB 级镜像不内嵌），仍使用 `build-bundle.sh` 的完整离线包。已生成的文件在 `deploy/bundle/dist/cict-installer.run`。

## 图形界面（可选）

`deploy-gui.py`（单文件、仅 Python 3 标准库）提供 Web 向导：界面编辑参数/密码 → 一键调用 `install.sh` → 实时日志 → 逐项验证。在线模式在仓库 `deploy/gui/` 下启动，离线模式在 bundle 解压目录内启动（制包时自动打入）：

```bash
sudo python3 deploy-gui.py          # 浏览器（经 SSH 隧道）访问 http://127.0.0.1:8788
```

详见 `deploy/gui/README.md`。向导只是安装脚本的执行外壳，部署逻辑仍以 `install.sh` 为单一事实源。

制包脚本：

| 脚本 | 执行位置 | 作用 |
|------|---------|------|
| `build-bundle.sh` | 联网的 Ubuntu（与目标机同架构、同系统版本） | 拉取/构建全部镜像并导出 tar、下载 Docker Engine 离线 deb 包、组装项目文件，生成带 sha256 清单的完整离线安装包 |
| `docker-offline.sh` | 联网制包机和离线目标机 | 由制包和安装脚本调用，统一处理 Docker Engine 的必需依赖、仓库索引和校验 |

## 制包（联网机器）

只装基础环境时，在与目标机同版本、同架构的 Ubuntu 上运行以下命令。

```bash
sudo apt-get update --error-on=any
cd deploy/bundle
./build-bundle.sh --env-only --tag env-ubuntu-24.04-amd64
```

基础环境包包含 Docker Engine 及其依赖和 6 个镜像。MariaDB、Redis、RabbitMQ、RustFS 和 Nginx 默认启动，Eclipse Temurin 17 JRE 用于后续在断网机器上构建后端。包里没有业务 JAR 和前端，首次安装会生成示例页。版本标签只是文件名的一部分，不能用来切换架构。

如需复用已校验的 Engine 仓库，在制包命令中加 `--engine-dir /path/to/docker-offline`。脚本从 Docker CE 的 deb 读取架构，按该架构拉取、导出镜像。此选项要求 Docker 支持 `docker save --platform`，不能同时使用 `--skip-engine`。

同时提供业务后端和前端时，改用以下命令。

```bash
sudo apt-get update --error-on=any
cd deploy/bundle
./build-bundle.sh \
  --app-jar /path/to/cict-dist-2.1.2.jar \
  --frontend /path/to/dist.zip \
  --tag 2.1.2
```

产物在 `deploy/bundle/dist/`：`cict-offline-bundle-<tag>.tar.gz` 与同名 `.sha256`。

要求：

- 已按部署指南 3.5 安装 Docker Engine 与 compose 插件（制包机同时充当镜像拉取与后端镜像构建机）
- `unzip`、`dpkg-dev`（打包 Engine 离线包时需要）
- `--tag` 每次发布必须唯一，禁止复用旧 tag 或 latest
- 目标机已装 Docker 时可加 `--skip-engine` 减小体积

密码不进安装包：`.env` 中的密码占位符由目标机上的 `install.sh` 用 `openssl rand` 现场生成，制包与传输环节全程不接触明文密码。

## 安装（目标机）

在线环境（见上表）。离线环境：

```bash
sha256sum -c cict-offline-bundle-<tag>.tar.gz.sha256   # 先核对整包
tar -xzf cict-offline-bundle-<tag>.tar.gz
cd cict-offline-bundle
sudo ./install.sh
```

- 默认部署到 `/data/app/cict-docker`，可用 `--target-dir` 覆盖；安装成功后部署路径、模式与镜像版本记录到 `/etc/cict-docker/deploy.env`，之后升级不带 `--target-dir` 时自动沿用上次路径
- 幂等：重复执行保留已有 `.env` 与 `data/` 数据，只同步项目文件并重新拉起服务，因此也用于**离线升级**（换新包重跑即可）；`.env.example` 新增的变量（如直连端口 `CICT_PORT`/`MARIADB_PORT`）会自动补齐到已有 `.env`
- 安装日志与验收输出写入 `<部署目录>/install-report.txt`（不含密码）

## 离线升级后端

使用 `--env-only` 生成的包可以直接补装业务。保留解压目录，将业务文件放到包外，在原包目录执行以下命令。

```bash
sudo ./install.sh --app-jar /path/to/cict.jar --tag 2.1.2 --frontend /path/to/dist.zip
```

后端镜像从已导入的 JRE 在本机构建。只换前端时仅传 `--frontend`，只换后端时传 `--app-jar` 和新 `--tag`。保留原有的密码和数据卷。离线模式启动服务时禁止 Compose 拉取镜像或自动构建。

对于已包含业务的完整包，升级方法如下。

按上文用新 JAR、新 `--tag` 重新制包并重跑 `install.sh` 即可；等价于部署指南 4.5 的手工流程。回滚 = 用旧 tag 的包重跑。

## 设计说明

- 基础镜像列表见包内 `images/base-images.txt`，版本应与 `deploy/docker-compose.yml` 和 `deploy/cict/Dockerfile` 一致
- `manifest.sha256` 覆盖 bundle 内全部文件；`images.sha256`、`docker-packages.sha256` 在各自子目录内二次校验
- 制包时 APT 按空的已安装包清单解析依赖，生成 `Packages` 和 `Packages.gz`，然后只用包内索引模拟安装。制包和安装都跳过推荐包及建议包
- 安装时只使用临时的 `file:` 软件源、索引和缓存，不修改系统软件源。安装脚本会将 deb 和解压的索引临时复制到 `/tmp`，请预留相应空间
- 旧包只有 `Packages.gz` 时，新版 `docker-offline.sh install` 会在临时目录解压。旧包内的 `install.sh` 不会自动更新，建议用新版脚本重新制包。若旧包缺少必需的 deb，必须重新制包或补齐依赖后重新生成校验清单

## 回归测试

在装有 Docker、Python 3 和 `dpkg-dev` 的 Ubuntu 上执行 `bash deploy/bundle/test-docker-offline.sh`。测试使用本地 APT 测试仓库，在禁用网络的临时容器中安装测试包。默认使用 `ubuntu:24.04`，可用 `TEST_UBUNTU_IMAGE` 指定本地 Ubuntu 24.04 镜像。
