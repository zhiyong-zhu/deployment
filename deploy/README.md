# CICT Docker Compose 部署目录（主路线）

本目录是 Docker 主路线的部署文件实物，与 `deployment-guide.md` 第 3、4 章一一对应：

```
deploy/
├── docker-compose.yml          # 编排主文件（服务、健康检查、网络、端口）
├── .env.example                # 环境变量模板（install.sh 生成随机密码）
├── cict/
│   ├── Dockerfile              # 后端镜像（eclipse-temurin 17，UID 10001）
│   └── application.properties  # Spring Boot 配置（地址使用 Compose 服务名）
├── nginx/
│   ├── nginx.conf
│   └── conf.d/cict.conf        # 前端站点 + /api/ 反向代理
├── mariadb/server.cnf          # MariaDB 11.4 调优配置
├── bundle/                     # 一键安装脚本（install.sh 在线/离线 + build-bundle.sh 制包）
└── gui/                        # 部署向导 Web UI（单文件标准库，install.sh 的图形外壳）
```

## 在线部署

目标机（Ubuntu 24.04 amd64，可联网）克隆仓库后：

```bash
cd deploy
# 只装 Docker 与依赖服务（MariaDB/Redis/RabbitMQ/RustFS），应用包以后再补
sudo ./bundle/install.sh --online
# 或带上产物一次装完
sudo ./bundle/install.sh --online --app-jar <jar> --frontend <zip或目录> --tag <唯一版本号>
```

自动完成：Docker Engine 安装、日志轮转、目录与随机密码 `.env`、官方镜像拉取；有 JAR 时再构建后端并拉起全部服务。幂等，重跑即升级（换新 tag）。

## Windows 本机（Docker Desktop，仅开发/演示）

不安装 Docker，也不作为生产路径。本机已安装 Docker Desktop（Linux 容器 / WSL2）时，在 `deploy\bundle`：

```bat
install.cmd
install.cmd -AppJar D:\pkg\cict.jar -Frontend D:\pkg\dist.zip -Tag 2.1.2
```

不带 JAR/zip 时只装依赖环境。默认部署到 `C:\cict-docker`。Docker 可用内存低于 12GB 时自动把 MariaDB buffer pool 降到 1G、JVM 降到 `-Xmx1536m`。80 端口被占用时改用 8080。详见 [bundle/README.md](./bundle/README.md)。

## 离线部署（推荐走一键包）

在联网机器上执行：

```bash
cd bundle
./build-bundle.sh --app-jar <jar> --frontend <zip或目录> --tag <唯一版本号>
```

目标机解压安装包后 `sudo ./install.sh`，详见 [bundle/README.md](./bundle/README.md)。
