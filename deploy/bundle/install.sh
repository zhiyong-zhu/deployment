#!/usr/bin/env bash
# CICT 一键安装脚本，两种模式共用同一文件：
#   离线模式（默认）：在 build-bundle.sh 产物的解压目录内执行，加载离线镜像
#   在线模式（--online）：在仓库 deploy/ 目录下执行，自动安装 Docker、拉取/构建镜像
# 幂等：重复执行保留已有 .env 密码与 data/ 数据，仅同步项目文件并重新拉起服务。
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET_DIR="/data/app/cict-docker"
# 上次部署记录（安装成功后写入，升级时不带 --target-dir 则自动沿用记录的路径）
STATE_FILE="/etc/cict-docker/deploy.env"
TARGET_DIR_EXPLICIT=0
ONLINE=0
ENV_ONLY=0
CONSOLE_ONLY=0
APP_JAR=""
FRONTEND=""
TAG=""
SKIP_ENGINE=0
FORCE_ENV=0
PROFILES_ARG=""
PROFILES_EXPLICIT=0
ACTIVE_PROFILES=""
DB_HOST=""
DB_PORT=""
MQ_HOST=""
MQ_PORT=""
RUSTFS_UPSTREAM=""
RABBIT_BIND=""
SKIP_TAG_SYNC=0
DOCKER_APT_MIRROR=""
REGISTRY_MIRRORS=""

log() { printf '[install] %s\n' "$*"; }
die() { log "错误: $*" >&2; exit 1; }

copy_gui_extra() {
  local src="$1" engine_root="$1/installer"
  if [[ ! -f "$engine_root/installer_engine.py" && "$ONLINE" -eq 1 ]]; then
    engine_root="$DEPLOY_DIR/../installer"
  fi
  if [[ -f "$engine_root/installer_engine.py" ]]; then
    mkdir -p "$CONSOLE_DIR/gui/installer/offline"
    install -m 0644 "$engine_root/installer_engine.py" "$CONSOLE_DIR/gui/installer/"
    if [[ -f "$engine_root/offline/build-offline.sh" ]]; then
      install -m 0755 "$engine_root/offline/"{build-offline.sh,install-offline.sh} "$CONSOLE_DIR/gui/installer/offline/"
      install -m 0644 "$engine_root/offline/"{packages.sh,README.md} "$CONSOLE_DIR/gui/installer/offline/"
    fi
  fi
  if [[ -f "$src/remote_install.py" ]]; then
    install -m 0644 "$src/remote_install.py" "$CONSOLE_DIR/gui/remote_install.py"
  fi
  if [[ -d "$src/remote-scripts" ]]; then
    mkdir -p "$CONSOLE_DIR/gui/remote-scripts"
    cp -a "$src/remote-scripts/." "$CONSOLE_DIR/gui/remote-scripts/"
  fi
}

# 本机组件。空字符串表示四个全开，与「不写 COMPOSE_PROFILES」相同。
normalize_profiles() {
  local raw="${1// /}"
  [[ -n "$raw" ]] || raw="mariadb,rustfs,rabbitmq,app"
  local IFS=','
  local -a parts=()
  read -ra parts <<< "$raw"
  local seen="" p
  for p in "${parts[@]}"; do
    [[ -n "$p" ]] || continue
    case "$p" in
      mariadb|rustfs|rabbitmq|app) ;;
      *) die "未知组件: $p（可选 mariadb,rustfs,rabbitmq,app）" ;;
    esac
    [[ ",$seen," == *",$p,"* ]] && continue
    seen="${seen:+$seen,}$p"
  done
  [[ -n "$seen" ]] || die "COMPOSE_PROFILES 不能为空"
  ACTIVE_PROFILES="$seen"
}

profile_enabled() {
  [[ ",$ACTIVE_PROFILES," == *",$1,"* ]]
}

apply_rustfs_upstream() {
  local conf="$TARGET_DIR/nginx/conf.d/cict.conf"
  [[ -f "$conf" ]] || return 0
  local upstream
  upstream="$(grep -E '^CICT_RUSTFS_UPSTREAM=' "$TARGET_DIR/.env" | head -1 | cut -d= -f2- || true)"
  [[ -n "$upstream" ]] || upstream="http://rustfs:9000"
  [[ "$upstream" =~ ^https?://[^[:space:]]+$ ]] || die "CICT_RUSTFS_UPSTREAM 必须以 http:// 或 https:// 开头: $upstream"
  python3 - "$conf" "$upstream" <<'PY'
import pathlib, re, sys
path, upstream = sys.argv[1], sys.argv[2]
file = pathlib.Path(path)
text = file.read_text(encoding="utf-8").replace("__CICT_RUSTFS_UPSTREAM__", upstream)
text, _ = re.subn(r"(?m)^(\s*set\s+\$rustfs_s3\s+)\S+;", lambda m: m.group(1) + upstream + ";", text, count=1)
file.write_text(text, encoding="utf-8")
PY
  log "Nginx /pike/ 上游: $upstream"
}

usage() {
  cat <<'USAGE'
用法（离线，默认）: 在离线安装包解压目录内执行
  sudo ./install.sh [选项]
  基础环境包后续补应用: sudo ./install.sh --app-jar <jar> --tag <版本号> [--frontend <zip或目录>]

用法（在线）: 在仓库 deploy/bundle/ 目录下执行
  sudo ./install.sh --online [选项]
  sudo ./install.sh --online --app-jar <jar> --frontend <zip或目录> --tag <唯一版本号> [选项]

选项:
  --console-only    只安装/更新运维控制台（cict-ops systemd 服务 + 访问令牌），不部署应用。
                    便携安装器 .run 不带参数时的默认动作：先装控制台，后续部署全在网页里完成
  --target-dir DIR   部署目录（默认 /data/app/cict-docker；未显式指定时自动沿用
                     /etc/cict-docker/deploy.env 记录的上次部署路径）
  --skip-engine     已安装 Docker 时跳过 Docker Engine 安装（离线模式跳过离线包安装，在线模式跳过官方源安装）
  --force-env       丢弃现有 .env 并重新生成随机密码（会与已有数据卷中的旧密码不一致，慎用）
  --profiles LIST   本机组件，逗号分隔：mariadb,rustfs,rabbitmq,app。
                    写入 .env 的 COMPOSE_PROFILES。不传则沿用已有 .env，仍没有则四个全开。
                    不含 app 时不部署后端和 Nginx
  --db-host HOST    装 app 时写入 CICT_DB_HOST（本机可填 mariadb，跨机填 IP）
  --db-port PORT    装 app 时写入 CICT_DB_PORT
  --mq-host HOST    装 app 时写入 CICT_MQ_HOST
  --mq-port PORT    装 app 时写入 CICT_MQ_PORT
  --rustfs-upstream URL
                    装 app 时写入 CICT_RUSTFS_UPSTREAM，须以 http:// 或 https:// 开头
  --rabbit-bind ADDR
                    写入 RABBITMQ_BIND_ADDRESS。别的机器要连这台队列时填 0.0.0.0
  --online          在线模式。--app-jar / --frontend 均可选：都不提供时只装 Docker 与
                    本机所选组件。含 app 时启动 Redis 和 Nginx，缺少前端时显示示例页
  --docker-apt-mirror BASE  指定 Docker apt 源基地址（如 https://mirrors.aliyun.com/docker-ce）。
                           默认自动探测：官方 → 阿里云 → 中科大 → 清华，用第一个可达的源
  --registry-mirror URL    Docker 镜像加速器，可多次传入。默认自动探测：Docker Hub 直连可用则
                           不配置，否则按 1ms → DaoCloud → 1Panel → rat.dev 顺序选第一个可用加速器
  -h, --help        显示本帮助
USAGE
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --target-dir) TARGET_DIR="${2:-}"; TARGET_DIR_EXPLICIT=1; shift 2 ;;
    --skip-engine) SKIP_ENGINE=1; shift ;;
    --force-env) FORCE_ENV=1; shift ;;
    --profiles) PROFILES_ARG="${2:-}"; PROFILES_EXPLICIT=1; shift 2 ;;
    --db-host) DB_HOST="${2:-}"; shift 2 ;;
    --db-port) DB_PORT="${2:-}"; shift 2 ;;
    --mq-host) MQ_HOST="${2:-}"; shift 2 ;;
    --mq-port) MQ_PORT="${2:-}"; shift 2 ;;
    --rustfs-upstream) RUSTFS_UPSTREAM="${2:-}"; shift 2 ;;
    --rabbit-bind) RABBIT_BIND="${2:-}"; shift 2 ;;
    --console-only) CONSOLE_ONLY=1; shift ;;
    --online) ONLINE=1; shift ;;
    --app-jar) APP_JAR="${2:-}"; shift 2 ;;
    --frontend) FRONTEND="${2:-}"; shift 2 ;;
    --tag) TAG="${2:-}"; shift 2 ;;
    --docker-apt-mirror) DOCKER_APT_MIRROR="${2:-}"; shift 2 ;;
    --registry-mirror) REGISTRY_MIRRORS="${REGISTRY_MIRRORS:+$REGISTRY_MIRRORS,}${2:-}"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) die "未知参数: $1（见 --help）" ;;
  esac
done

# ===== 运维控制台安装（幂等；--console-only 与完整安装的第 9 步共用） =====
CONSOLE_DIR="/data/app/cict-ops"
CONSOLE_TOKEN=""
install_console() {
  if [[ "$SCRIPT_DIR" == "$CONSOLE_DIR/bundle" && -f "$CONSOLE_DIR/gui/console.env" ]]; then
    # 常驻控制台发起安装时，源文件与目标文件相同，也不能重启正在执行任务的服务。
    CONSOLE_TOKEN="$(grep -E '^SERVER_TOKEN=' "$CONSOLE_DIR/gui/console.env" | cut -d= -f2-)"
    return 0
  fi
  log "安装运维控制台到 ${CONSOLE_DIR} ..."
  mkdir -p "$CONSOLE_DIR"/gui "$CONSOLE_DIR"/bundle \
           "$CONSOLE_DIR"/cict "$CONSOLE_DIR"/nginx/conf.d "$CONSOLE_DIR"/mariadb
  # 控制台使用 online 布局（gui/deploy-gui.py + bundle/install.sh + compose 树），
  # 离线模式从包根取 GUI/install.sh，在线模式从 deploy/ 取
  install -m 0644 "$SRC/docker-compose.yml" "$CONSOLE_DIR/"
  install -m 0644 "$SRC/.env.example" "$CONSOLE_DIR/"
  install -m 0644 "$SRC/cict/Dockerfile" "$CONSOLE_DIR/cict/"
  install -m 0644 "$SRC/cict/application.properties" "$CONSOLE_DIR/cict/"
  install -m 0644 "$SRC/nginx/nginx.conf" "$CONSOLE_DIR/nginx/"
  install -m 0644 "$SRC/nginx/conf.d/cict.conf" "$CONSOLE_DIR/nginx/conf.d/"
  install -m 0644 "$SRC/mariadb/server.cnf" "$CONSOLE_DIR/mariadb/"
  if [[ "$ONLINE" -eq 1 ]]; then
    install -m 0644 "$DEPLOY_DIR/gui/deploy-gui.py" "$CONSOLE_DIR/gui/"
    [[ -f "$DEPLOY_DIR/gui/VERSION" ]] && install -m 0644 "$DEPLOY_DIR/gui/VERSION" "$CONSOLE_DIR/gui/"
    copy_gui_extra "$DEPLOY_DIR/gui"
    install -m 0755 "$DEPLOY_DIR/bundle/install.sh" "$CONSOLE_DIR/bundle/"
  else
    install -m 0644 "$SCRIPT_DIR/deploy-gui.py" "$CONSOLE_DIR/gui/"
    copy_gui_extra "$SCRIPT_DIR"
    [[ -f "$SCRIPT_DIR/VERSION" ]] && install -m 0644 "$SCRIPT_DIR/VERSION" "$CONSOLE_DIR/gui/VERSION"
    install -m 0755 "$SCRIPT_DIR/install.sh" "$CONSOLE_DIR/bundle/"
  fi
  rm -rf "$CONSOLE_DIR/gui/__pycache__"
  # 访问令牌：首次生成，重装/升级保留（覆盖会踢掉所有已打开的浏览器会话）
  local CONSOLE_ENV="$CONSOLE_DIR/gui/console.env"
  if [[ ! -f "$CONSOLE_ENV" ]]; then
    printf 'SERVER_TOKEN=%s\n' "$(openssl rand -hex 16)" > "$CONSOLE_ENV"
    chmod 600 "$CONSOLE_ENV"
  fi
  CONSOLE_TOKEN="$(grep -E '^SERVER_TOKEN=' "$CONSOLE_ENV" | cut -d= -f2-)"
  cat > /etc/systemd/system/cict-ops.service <<UNIT
[Unit]
Description=CICT Ops Console (deploy-gui)
Documentation=https://github.com/zhiyong-zhu/deployment
After=network.target docker.service
Wants=docker.service

[Service]
Type=simple
ExecStart=/usr/bin/python3 ${CONSOLE_DIR}/gui/deploy-gui.py
WorkingDirectory=${CONSOLE_DIR}/gui
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
UNIT
  systemctl daemon-reload
  systemctl enable cict-ops >/dev/null 2>&1 || log "警告: cict-ops 开机自启设置失败"
  if systemctl is-active --quiet cict-ops; then
    systemctl restart cict-ops
    sleep 2
    if curl -sf -o /dev/null http://127.0.0.1:8788/; then
      log "运维控制台已更新并重启: http://127.0.0.1:8788/?token=${CONSOLE_TOKEN}"
    else
      log "警告: cict-ops 重启后未响应，请执行 journalctl -u cict-ops -n 50 排查"
    fi
  elif ss -lnt 2>/dev/null | grep -q ':8788 '; then
    log "检测到 8788 端口被其他进程占用（可能是手动运行的向导/控制台），跳过启动；"
    log "该进程退出后执行: systemctl start cict-ops"
  else
    systemctl start cict-ops
    sleep 2
    if systemctl is-active --quiet cict-ops && curl -sf -o /dev/null http://127.0.0.1:8788/; then
      log "运维控制台已启动: http://127.0.0.1:8788/?token=${CONSOLE_TOKEN}"
    else
      log "警告: cict-ops 启动异常，请执行 journalctl -u cict-ops -n 50 排查"
    fi
  fi
}

# ===== 模式确定与输入校验 =====
if [[ "$ONLINE" -eq 1 ]]; then
  DEPLOY_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
  [[ -f "$DEPLOY_DIR/docker-compose.yml" ]] || die "未找到部署文件目录（应在 deploy/bundle/ 下执行）"
  [[ -f "$DEPLOY_DIR/.env.example" ]] || die "缺少 $DEPLOY_DIR/.env.example"
  SRC="$DEPLOY_DIR"
else
  [[ -f "$SCRIPT_DIR/manifest.sha256" ]] || die "当前目录不是完整的离线安装包（缺少 manifest.sha256）；在线部署请使用 --online 模式"
  SRC="$SCRIPT_DIR/project"
  if [[ -f "$SCRIPT_DIR/bundle-mode" ]] && grep -qx env-only "$SCRIPT_DIR/bundle-mode"; then ENV_ONLY=1; fi
fi
if [[ "$CONSOLE_ONLY" -eq 0 && ( "$ONLINE" -eq 1 || "$ENV_ONLY" -eq 1 ) ]]; then
  [[ -z "$APP_JAR" || -f "$APP_JAR" ]] || die "JAR 文件不存在: $APP_JAR"
  [[ -z "$FRONTEND" || -e "$FRONTEND" ]] || die "前端产物不存在: $FRONTEND"
  if [[ -n "$TAG" && ! "$TAG" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
    die "版本标签不合法: $TAG"
  fi
fi

[[ "$(id -u)" -eq 0 ]] || die "请使用 sudo 运行（需要安装 Docker Engine 与写入 /data）"

# --console-only：只装/更新运维控制台即退出，应用部署在网页里完成（.run 的默认动作）
if [[ "$CONSOLE_ONLY" -eq 1 ]]; then
  command -v openssl >/dev/null 2>&1 || die "生成访问令牌需要 openssl"
  install_console
  cat <<EOF

==================== 运维控制台就绪 ====================
访问地址: http://127.0.0.1:8788/?token=${CONSOLE_TOKEN}
远程先建隧道: ssh -L 8788:127.0.0.1:8788 <用户>@<服务器IP>
后续步骤 : 全部在浏览器里完成——
  在「变更」页配置并保存 .env，在「部署」页执行安装，到「运行」页查看状态。
  JAR 和前端可以留空，先装环境。部署业务时再补 JAR、前端和版本号。
令牌文件 : $CONSOLE_DIR/gui/console.env （重装保留；忘记时查看该文件）
=======================================================
EOF
  exit 0
fi

# ===== 0. 环境预检 =====
if [[ "$ONLINE" -eq 0 ]]; then
  # 离线包内的脚本和 deb 在安装 Docker 前就要校验。
  log "校验安装包完整性..."
  (cd "$SCRIPT_DIR" && sha256sum -c manifest.sha256 --quiet) \
    || die "安装包校验失败，请重新传输并核对 .sha256 文件"
fi
. /etc/os-release
[[ "${ID:-}" = "ubuntu" && "${VERSION_ID:-}" = "24.04" ]] \
  || log "警告: 本安装包针对 Ubuntu 24.04 验证，当前系统 ${PRETTY_NAME:-未知}，继续执行但不承诺兼容"
if [[ "$ONLINE" -eq 0 && -f "$SCRIPT_DIR/bundle-arch" ]]; then
  [[ "$(cat "$SCRIPT_DIR/bundle-arch")" == "$(dpkg --print-architecture)" ]] || die "安装包架构与目标机不一致"
fi

AVAIL_GB="$(( $( { df -Pk /data 2>/dev/null || df -Pk /; } | awk 'NR==2{print $4}') / 1024 / 1024 ))"
[[ "${AVAIL_GB:-0}" -ge 30 ]] || log "警告: /data 可用空间约 ${AVAIL_GB:-?}GB，低于建议值 30GB"

# 复用上次部署路径：升级时忘带 --target-dir 会落到默认路径全新空部署（与旧数据分离），
# 因此未显式指定时沿用 STATE_FILE 记录的 TARGET_DIR；仅当记录目录仍有部署文件时复用，
# 目录已被清空则回退默认路径
if [[ "$TARGET_DIR_EXPLICIT" -ne 1 && -f "$STATE_FILE" ]]; then
  LAST_DIR="$(grep -E '^TARGET_DIR=' "$STATE_FILE" | head -1 | cut -d= -f2- || true)"
  if [[ -n "$LAST_DIR" && ( -f "$LAST_DIR/docker-compose.yml" || -f "$LAST_DIR/.env" ) ]]; then
    TARGET_DIR="$LAST_DIR"
    log "沿用上次部署路径 ${TARGET_DIR}（记录于 ${STATE_FILE}），如需更换请显式传 --target-dir"
  elif [[ -n "$LAST_DIR" ]]; then
    log "记录中的路径 $LAST_DIR 已无部署文件，本次使用默认路径 $TARGET_DIR"
  fi
fi

if [[ "$PROFILES_EXPLICIT" -eq 1 ]]; then
  normalize_profiles "$PROFILES_ARG"
elif [[ -f "$TARGET_DIR/.env" ]]; then
  normalize_profiles "$(grep -E '^COMPOSE_PROFILES=' "$TARGET_DIR/.env" | head -1 | cut -d= -f2- || true)"
else
  normalize_profiles ""
fi
log "本机组件: $ACTIVE_PROFILES"
if [[ "$ONLINE" -eq 1 || "$ENV_ONLY" -eq 1 ]]; then
  if profile_enabled app; then
    if [[ -n "$APP_JAR" ]]; then
      [[ -n "$TAG" && "$TAG" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || die "升级后端必须提供合法版本标签 --tag"
    else
      log "未提供 JAR：不启动业务容器。Nginx 会起来；没有前端时用示例页。"
    fi
  else
    log "本机不含 app，不部署后端和 Nginx，忽略 JAR/前端"
    APP_JAR=""
    FRONTEND=""
  fi
fi

mkdir -p "$TARGET_DIR"
REPORT="$TARGET_DIR/install-report.txt"
exec > >(tee -a "$REPORT") 2>&1
log "安装模式: $([[ "$ONLINE" -eq 1 ]] && echo 在线 || echo 离线)；安装报告: $REPORT"

# ===== 1. Docker Engine =====
install_engine_online() {
  log "从 Docker apt 源安装 Docker Engine..."
  # apt 网络操作统一加超时与重试：源连接挂死时 30 秒内失败并重试，而不是无限等待
  local apt_opts=(-o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30 -o Acquire::Retries=2)
  apt-get update "${apt_opts[@]}"
  apt-get install -y "${apt_opts[@]}" ca-certificates curl
  install -m 0755 -d /etc/apt/keyrings
  # 仓库路径按发行版区分（ubuntu/debian），codename 取自当前系统
  . /etc/os-release
  DISTRO_ID="${ID:-ubuntu}"
  DISTRO_CODENAME="${VERSION_CODENAME:-}"
  # 国内网络下官方源常被重置或传输挂死：按 官方 → 阿里云 → 中科大 → 清华 顺序尝试，
  # 以"索引下载成功"为选定标准（GPG 探测可达不代表索引/包能正常下载），失败自动换源
  if [[ -n "$DOCKER_APT_MIRROR" ]]; then
    CANDIDATES=("$DOCKER_APT_MIRROR")
  else
    CANDIDATES=(
      "https://download.docker.com"
      "https://mirrors.aliyun.com/docker-ce"
      "https://mirrors.ustc.edu.cn/docker-ce"
      "https://mirrors.tuna.tsinghua.edu.cn/docker-ce"
    )
  fi
  CHOSEN=""
  for base in "${CANDIDATES[@]}"; do
    log "尝试 Docker apt 源: $base（$DISTRO_ID/$DISTRO_CODENAME）"
    if ! curl -fsSL --connect-timeout 8 --retry 1 "${base}/linux/${DISTRO_ID}/gpg" -o /etc/apt/keyrings/docker.asc; then
      log "该源不可达，尝试下一个..."
      continue
    fi
    chmod a+r /etc/apt/keyrings/docker.asc
    echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] $base/linux/$DISTRO_ID \
$DISTRO_CODENAME stable" > /etc/apt/sources.list.d/docker.list
    if apt-get update "${apt_opts[@]}"; then
      CHOSEN="$base"
      break
    fi
    log "该源索引下载失败/超时，尝试下一个..."
  done
  [[ -n "$CHOSEN" ]] || die "所有 Docker apt 源均不可用。请检查网络，或用 --docker-apt-mirror 指定可用的源基地址"
  log "使用 Docker apt 源: $CHOSEN/linux/$DISTRO_ID"
  apt-get install -y "${apt_opts[@]}" docker-ce docker-ce-cli containerd.io \
    docker-buildx-plugin docker-compose-plugin
  systemctl enable --now docker
}

install_engine_offline() {
  [[ -f "$SCRIPT_DIR/docker-offline.sh" && -f "$SCRIPT_DIR/docker-offline/docker-packages.sha256" ]] \
    || die "bundle 未包含 Docker Engine 离线包，请去掉 --skip-engine 重新制包或手工安装 Docker"
  bash "$SCRIPT_DIR/docker-offline.sh" install "$SCRIPT_DIR/docker-offline"
  systemctl enable --now docker
}

if ! command -v docker >/dev/null 2>&1; then
  [[ "$SKIP_ENGINE" -eq 1 ]] && die "未安装 Docker 且指定了 --skip-engine"
  if [[ "$ONLINE" -eq 1 ]]; then install_engine_online; else install_engine_offline; fi
  # 与文档 3.5 一致：把发起安装的用户加入 docker 组（重新登录后免 sudo；docker 组等同 root 权限，仅授予受信任运维用户）
  if [[ -n "${SUDO_USER:-}" && "${SUDO_USER}" != "root" ]] && ! id -nG "$SUDO_USER" | grep -qw docker; then
    usermod -aG docker "$SUDO_USER"
    log "已将 $SUDO_USER 加入 docker 组（重新登录后 docker 命令免 sudo）"
  fi
else
  log "Docker 已安装: $(docker --version)"
  systemctl is-active --quiet docker || systemctl start docker
fi
docker compose version >/dev/null 2>&1 || die "缺少 docker compose 插件"

# 镜像源探测与测速（仅在线模式）：Docker Hub 直连与各公共加速器逐一探测并测速，
# 打印对比后选用响应最快者写入 REGISTRY_MIRRORS；直连最快则不配置加速器。
# Registry v2 协议端点 /v2/ 返回 200（匿名）或 401（要求认证）都视为存活。
probe_registry_mirrors() {
  if ! command -v curl >/dev/null 2>&1; then
    apt-get install -y -qq curl >/dev/null 2>&1 || { log "警告: 无 curl 且安装失败，跳过镜像源探测"; return; }
  fi
  # 输出 "HTTP状态码 响应总秒数"
  probe_v2() {
    curl -s -o /dev/null -w '%{http_code} %{time_total}' --connect-timeout 6 "$1/v2/" 2>/dev/null || echo "000 0"
  }
  # 对存活源测速两次取较快一次，输出毫秒整数；两次均失败输出空。
  # 注意必须显式 return 0：本函数在赋值语句的命令替换中调用，源不可达时若以
  # 非零退出，set -e 会误杀整个安装脚本
  mirror_latency_ms() {
    local out code t best=""
    for _ in 1 2; do
      out="$(probe_v2 "$1")"
      code="${out%% *}" t="${out##* }"
      [[ "$code" = "200" || "$code" = "401" ]] || continue
      if [[ -z "$best" ]] || awk -v a="$t" -v b="$best" 'BEGIN{exit !(a<b)}'; then best="$t"; fi
    done
    if [[ -n "$best" ]]; then awk -v t="$best" 'BEGIN{printf "%d", t*1000}'; fi
    return 0
  }
  if [[ -n "$REGISTRY_MIRRORS" ]]; then
    local out code
    out="$(probe_v2 "${REGISTRY_MIRRORS%%,*}")"
    code="${out%% *}"
    if [[ "$code" = "200" || "$code" = "401" ]]; then
      log "镜像加速器探测可达: $REGISTRY_MIRRORS"
    else
      log "警告: 指定的镜像加速器探测不可达，仍按指定值配置（内部源可能不支持匿名探测）"
    fi
    return
  fi
  local m ms summary fastest
  local -a rows=()
  ms="$(mirror_latency_ms https://registry-1.docker.io)"
  if [[ -n "$ms" ]]; then
    rows+=("Docker Hub 直连|$ms|")
  else
    log "镜像源检测: Docker Hub 直连不可用"
  fi
  for m in "https://docker.1ms.run" "https://docker.m.daocloud.io" \
           "https://docker.1panel.live" "https://hub.rat.dev"; do
    ms="$(mirror_latency_ms "$m")"
    if [[ -n "$ms" ]]; then
      rows+=("$m|$ms|$m")
    else
      log "镜像源 $m 不可达，跳过"
    fi
  done
  if [[ "${#rows[@]}" -eq 0 ]]; then
    log "警告: 所有镜像源均不可达，后续拉取镜像可能失败；可用 --registry-mirror 指定内部镜像源"
    return
  fi
  summary="$(printf '%s\n' "${rows[@]}" | LC_ALL=C sort -t'|' -k2 -n | awk -F'|' '{printf "%s(%sms), ", $1, $2}')"
  fastest="$(printf '%s\n' "${rows[@]}" | LC_ALL=C sort -t'|' -k2 -n | head -1 | cut -d'|' -f3)"
  log "镜像源测速对比: ${summary%, }"
  if [[ -z "$fastest" ]]; then
    log "镜像源检测: Docker Hub 直连最快，不配置加速器"
  else
    REGISTRY_MIRRORS="$fastest"
    log "镜像源检测: 使用加速器 $fastest（响应最快）"
  fi
}

if [[ "$ONLINE" -eq 1 ]]; then
  probe_registry_mirrors
fi

# Docker 守护进程配置：合并日志轮转与镜像加速器。
# 显式传入 --registry-mirror 时覆盖已有加速器（用于更换失效地址）；未传入时保留现有配置。
DAEMON_UPDATED="$(python3 - "$REGISTRY_MIRRORS" <<'PYEOF'
import json, os, sys
path = "/etc/docker/daemon.json"
cfg = {}
if os.path.exists(path):
    try:
        cfg = json.load(open(path))
    except Exception:
        cfg = {}
changed = False
if "log-driver" not in cfg:
    cfg["log-driver"] = "json-file"
    cfg["log-opts"] = {"max-size": "50m", "max-file": "5"}
    changed = True
mirrors = [m.strip() for m in (sys.argv[1] or "").split(",") if m.strip()]
if mirrors and cfg.get("registry-mirrors") != mirrors:
    cfg["registry-mirrors"] = mirrors
    changed = True
if changed:
    with open(path, "w") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)
    print("updated")
else:
    print("noop")
PYEOF
)"
if [[ "$DAEMON_UPDATED" = "updated" ]]; then
  log "已更新 /etc/docker/daemon.json（日志轮转${REGISTRY_MIRRORS:+ + 镜像加速器}）"
  systemctl restart docker
else
  log "/etc/docker/daemon.json 无需修改（已包含日志轮转与加速器配置）"
fi

# ===== 2. 离线模式：校验并加载镜像 =====
if [[ "$ONLINE" -eq 0 ]]; then
  log "校验并加载离线镜像..."
  (cd "$SCRIPT_DIR/images" && sha256sum -c images.sha256 --quiet) || die "镜像校验失败"
  for image_tar in "$SCRIPT_DIR"/images/*.tar; do
    log "加载 $(basename "$image_tar") ..."
    docker load -i "$image_tar"
  done
  if [[ -f "$SCRIPT_DIR/images/base-images.txt" ]]; then
    while IFS= read -r image; do
      arch="$(docker image inspect --format '{{.Architecture}}' "$image")" || die "未加载镜像 $image"
      [[ "$arch" == "$(dpkg --print-architecture)" ]] || die "镜像 $image 的架构 $arch 与目标机不一致"
    done < "$SCRIPT_DIR/images/base-images.txt"
  fi
fi

# ===== 3. 项目文件来源（两种模式在此统一；--app-jar/--frontend 可只给其一） =====
if [[ "$ONLINE" -eq 1 || "$ENV_ONLY" -eq 1 ]]; then
  SRC_APP_JAR="$APP_JAR"
  # 前端产物解压/定位（未提供 --frontend 时跳过，保留部署目录现有前端）
  if [[ -n "$FRONTEND" ]]; then
    FRONTEND_TMP="$(mktemp -d)"
    if [[ "$FRONTEND" == *.zip ]]; then
      if command -v unzip >/dev/null; then
        unzip -q "$FRONTEND" -d "$FRONTEND_TMP"
      else
        python3 -m zipfile -e "$FRONTEND" "$FRONTEND_TMP"
      fi
    else
      FRONTEND_TMP="$FRONTEND"
    fi
    if [[ -f "$FRONTEND_TMP/index.html" ]]; then
      SRC_HTML="$FRONTEND_TMP"
    elif [[ -f "$FRONTEND_TMP/dist/index.html" ]]; then
      SRC_HTML="$FRONTEND_TMP/dist"
    else
      die "前端产物中找不到 index.html: $FRONTEND"
    fi
  fi
  # 不含 app 时不部署后端，标签只为了让 compose 能解析镜像名，不覆盖已有值。
  # 有 JAR 用本次 --tag；否则沿用已有 .env；都没有则用 pending（仅装依赖环境）。
  if ! profile_enabled app; then
    BUNDLE_TAG="$(grep -E '^CICT_IMAGE_TAG=' "$TARGET_DIR/.env" 2>/dev/null | cut -d= -f2 || true)"
    [[ -n "$BUNDLE_TAG" && "$BUNDLE_TAG" != *"__"* ]] || BUNDLE_TAG="unused"
    SKIP_TAG_SYNC=1
  elif [[ -n "$APP_JAR" ]]; then
    BUNDLE_TAG="$TAG"
  else
    BUNDLE_TAG="$(grep -E '^CICT_IMAGE_TAG=' "$TARGET_DIR/.env" 2>/dev/null | cut -d= -f2 || true)"
    if [[ -z "$BUNDLE_TAG" || "$BUNDLE_TAG" == *__* ]]; then
      BUNDLE_TAG="pending"
      log "未提供后端 JAR，CICT_IMAGE_TAG 暂用 pending；补 JAR 时请带 --app-jar --tag 重跑"
    fi
  fi
else
  SRC="$SCRIPT_DIR/project"
  SRC_APP_JAR="$SRC/cict/app.jar"
  SRC_HTML="$SRC/nginx/html"
  BUNDLE_TAG="$(cat "$SCRIPT_DIR/bundle-tag")"
fi

log "同步项目文件到 $TARGET_DIR ..."
mkdir -p "$TARGET_DIR"/cict "$TARGET_DIR"/nginx/conf.d "$TARGET_DIR"/mariadb \
         "$TARGET_DIR"/data/{mariadb,redis,rabbitmq,rustfs} \
         "$TARGET_DIR"/logs/{cict,nginx,rustfs}
install -m 0644 "$SRC/docker-compose.yml" "$TARGET_DIR/"
install -m 0644 "$SRC/.env.example" "$TARGET_DIR/"
install -m 0644 "$SRC/cict/Dockerfile" "$TARGET_DIR/cict/"
install -m 0644 "$SRC/cict/application.properties" "$TARGET_DIR/cict/"
if [[ -n "$SRC_APP_JAR" ]]; then
  install -m 0644 "$SRC_APP_JAR" "$TARGET_DIR/cict/app.jar.new"
  mv -f "$TARGET_DIR/cict/app.jar.new" "$TARGET_DIR/cict/app.jar"
fi
install -m 0644 "$SRC/nginx/nginx.conf" "$TARGET_DIR/nginx/"
install -m 0644 "$SRC/nginx/conf.d/cict.conf" "$TARGET_DIR/nginx/conf.d/"
if [[ -n "${SRC_HTML:-}" ]]; then
  # 就地同步前端（清空内容后复制，不替换目录本身）：
  # 目录 inode 保持不变，运行中容器的 bind mount 才不会指向已删除的孤儿目录（症状: 宿主机文件正常但容器 500）
  mkdir -p "$TARGET_DIR/nginx/html"
  find "$TARGET_DIR/nginx/html" -mindepth 1 -delete
  cp -a "$SRC_HTML/." "$TARGET_DIR/nginx/html/"
  # mktemp -d 产生的 700 权限会被 cp -a 带入，容器内 nginx 用户不可读 → try_files 循环 → 500
  [[ -f "$TARGET_DIR/nginx/html/index.html" ]] || die "前端目录缺少 index.html，请检查 --frontend 产物"
  chmod -R a+rX "$TARGET_DIR/nginx/html"
fi
EXAMPLE_PAGE=0
if profile_enabled app && [[ -z "${SRC_HTML:-}" ]] \
   && [[ ! -f "$TARGET_DIR/nginx/html/index.html" ]]; then
  mkdir -p "$TARGET_DIR/nginx/html"
  cat > "$TARGET_DIR/nginx/html/index.html" <<'EOF'
<!DOCTYPE html>
<html lang="zh"><head><meta charset="utf-8"><title>CICT 环境已就绪</title>
<style>body{font-family:system-ui,"PingFang SC","Microsoft YaHei",sans-serif;margin:48px auto;max-width:640px;color:#1f2937;line-height:1.7}h1{font-size:22px}</style>
</head><body>
<h1>环境已装好，等待部署前端</h1>
<p>Nginx 已启动。当前显示示例页，正式前端尚未部署。</p>
<p>请在运维控制台上传前端 zip 或用 --frontend 重新安装。</p>
</body></html>
EOF
  chmod a+rX "$TARGET_DIR/nginx/html" "$TARGET_DIR/nginx/html/index.html"
  EXAMPLE_PAGE=1
  log "未提供前端，已写入示例页。"
fi
if [[ -n "${FRONTEND_TMP:-}" && "$FRONTEND_TMP" != "$FRONTEND" ]]; then
  rm -rf "$FRONTEND_TMP"
fi
install -m 0644 "$SRC/mariadb/server.cnf" "$TARGET_DIR/mariadb/"
# 数据库初始化脚本（可选）：放入 deploy/db/init/*.sql，首次初始化数据卷时由 MariaDB 镜像自动执行
if [[ -d "$SRC/db/init" ]]; then
  mkdir -p "$TARGET_DIR/db/init"
  cp -a "$SRC/db/init/." "$TARGET_DIR/db/init/"
fi

# ===== 4. .env 密码管理 =====
if [[ ! -f "$TARGET_DIR/.env" || "$FORCE_ENV" -eq 1 ]]; then
  command -v openssl >/dev/null 2>&1 || die "生成随机密码需要 openssl"
  log "生成随机密码并写入 .env ..."
  old_umask="$(umask)"
  umask 077
  : > "$TARGET_DIR/.env"
  while IFS= read -r line; do
    if [[ "$line" =~ ^COMPOSE_PROFILES= ]]; then
      line="COMPOSE_PROFILES=$ACTIVE_PROFILES"
    fi
    if [[ "$line" =~ __RANDOM_HEX_([0-9]+)__ ]]; then
      n="${BASH_REMATCH[1]}"
      line="${line//__RANDOM_HEX_${n}__/$(openssl rand -hex "$n")}"
    fi
    line="${line//__CICT_IMAGE_TAG__/$BUNDLE_TAG}"
    printf '%s\n' "$line" >> "$TARGET_DIR/.env"
  done < "$SRC/.env.example"
  chmod 600 "$TARGET_DIR/.env"
  umask "$old_umask"
  log "密码仅保存在 $TARGET_DIR/.env（权限 600），请立即备份到密码管理系统"
else
  if [[ "$SKIP_TAG_SYNC" -eq 1 ]]; then
    log "保留现有 .env（本机不含 app，不改镜像版本标签）"
  else
    log "保留现有 .env，同步镜像版本标签为 $BUNDLE_TAG"
    sed -i "s/^CICT_IMAGE_TAG=.*/CICT_IMAGE_TAG=$BUNDLE_TAG/" "$TARGET_DIR/.env"
  fi
  if [[ "$PROFILES_EXPLICIT" -eq 1 ]]; then
    if grep -qE '^COMPOSE_PROFILES=' "$TARGET_DIR/.env"; then
      sed -i "s|^COMPOSE_PROFILES=.*|COMPOSE_PROFILES=$ACTIVE_PROFILES|" "$TARGET_DIR/.env"
    else
      printf 'COMPOSE_PROFILES=%s\n' "$ACTIVE_PROFILES" >> "$TARGET_DIR/.env"
    fi
    log "已按 --profiles 写入 COMPOSE_PROFILES=$ACTIVE_PROFILES"
  fi
  # 存量部署补齐 .env.example 新增的变量（保留已有值不动）：
  # 否则新增配置项（如 CICT_PUBLIC_S3_ENDPOINT）永远到不了已有 .env，对应功能静默失效
  local_env_key() { grep -E "^$1=" "$TARGET_DIR/.env" >/dev/null 2>&1 && return 0 || return 1; }
  while IFS= read -r ex_line || [[ -n "$ex_line" ]]; do
    [[ "$ex_line" =~ ^([A-Za-z_][A-Za-z0-9_]*)= ]] || continue
    ex_key="${BASH_REMATCH[1]}"
    if ! local_env_key "$ex_key"; then
      if [[ "$ex_line" =~ __RANDOM_HEX_([0-9]+)__ ]]; then
        n="${BASH_REMATCH[1]}"
        ex_line="${ex_line//__RANDOM_HEX_${n}__/$(openssl rand -hex "$n")}"
      fi
      ex_line="${ex_line//__CICT_IMAGE_TAG__/$BUNDLE_TAG}"
      printf '%s\n' "$ex_line" >> "$TARGET_DIR/.env"
      log "已补齐 .env 缺失变量: $ex_key"
    fi
  done < "$SRC/.env.example"
  chmod 600 "$TARGET_DIR/.env"
fi

apply_env_override() {
  local key="$1" value="$2"
  [[ -n "$value" ]] || return 0
  python3 - "$TARGET_DIR/.env" "$key" "$value" <<'PY'
import pathlib, sys
path, key, value = sys.argv[1:]
file = pathlib.Path(path)
lines = file.read_text(encoding="utf-8").splitlines()
out, found = [], False
for line in lines:
    if line.startswith(key + "="):
        out.append(f"{key}={value}")
        found = True
    else:
        out.append(line)
if not found:
    out.append(f"{key}={value}")
file.write_text("\n".join(out) + "\n", encoding="utf-8")
PY
  log "已写入 $key"
}

if [[ -n "$DB_HOST$DB_PORT$MQ_HOST$MQ_PORT$RUSTFS_UPSTREAM" ]] && ! profile_enabled app; then
  log "本机不含 app，忽略数据库 / MQ / RustFS 地址"
else
  [[ -z "$DB_HOST" || "$DB_HOST" =~ ^[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$ ]] || die "CICT_DB_HOST 不合法: $DB_HOST"
  [[ -z "$MQ_HOST" || "$MQ_HOST" =~ ^[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$ ]] || die "CICT_MQ_HOST 不合法: $MQ_HOST"
  [[ -z "$DB_PORT" || "$DB_PORT" =~ ^[0-9]+$ ]] || die "CICT_DB_PORT 不合法: $DB_PORT"
  [[ -z "$MQ_PORT" || "$MQ_PORT" =~ ^[0-9]+$ ]] || die "CICT_MQ_PORT 不合法: $MQ_PORT"
  [[ -z "$RUSTFS_UPSTREAM" || "$RUSTFS_UPSTREAM" =~ ^https?://[^[:space:]]+$ ]] || die "CICT_RUSTFS_UPSTREAM 必须以 http:// 或 https:// 开头"
  apply_env_override CICT_DB_HOST "$DB_HOST"
  apply_env_override CICT_DB_PORT "$DB_PORT"
  apply_env_override CICT_MQ_HOST "$MQ_HOST"
  apply_env_override CICT_MQ_PORT "$MQ_PORT"
  apply_env_override CICT_RUSTFS_UPSTREAM "$RUSTFS_UPSTREAM"
fi
if [[ -n "$RABBIT_BIND" ]]; then
  [[ "$RABBIT_BIND" =~ ^[0-9.]+$ || "$RABBIT_BIND" =~ ^[0-9A-Fa-f:]+$ ]] || die "RABBITMQ_BIND_ADDRESS 不合法: $RABBIT_BIND"
  apply_env_override RABBITMQ_BIND_ADDRESS "$RABBIT_BIND"
fi

# ===== 5. 目录属主 =====
# 只授权项目文件。data/ 下数据目录的属主由容器自管理（MariaDB=mysql 用户、RabbitMQ=rabbitmq 用户），
# 严禁递归 chown 整个部署目录：数据目录被改成部署用户后守护进程报 errno 13
# （症状: show tables 报 Can't read dir of './cict/'，Liquibase 建表全部失败）
RUN_USER="${SUDO_USER:-root}"
RUN_GROUP="$(id -gn "$RUN_USER")"
chown -R "$RUN_USER:$RUN_GROUP" \
  "$TARGET_DIR"/cict "$TARGET_DIR"/nginx "$TARGET_DIR"/mariadb \
  "$TARGET_DIR"/db "$TARGET_DIR"/logs/nginx 2>/dev/null || true
for f in "$TARGET_DIR/.env" "$TARGET_DIR/.env.example" \
         "$TARGET_DIR/docker-compose.yml" "$TARGET_DIR/install-report.txt"; do
  [[ -e "$f" ]] && chown "$RUN_USER:$RUN_GROUP" "$f"
done
# Dockerfile 中后端用户固定为 UID/GID 10001
chown -R 10001:10001 "$TARGET_DIR/logs/cict"
# RustFS 官方镜像以非 root 用户运行（本版本为 UID 10001），数据与日志目录必须允许其写入，
# 否则启动时报 Permission denied 并进入重启循环。优先从镜像 Config.User 读取实际 UID。
if profile_enabled rustfs; then
  RUSTFS_IMAGE="$(grep -E '^    image: *rustfs/rustfs:' "$TARGET_DIR/docker-compose.yml" | awk '{print $2}' | head -1)"
  RUSTFS_UID="$(docker image inspect "${RUSTFS_IMAGE:-rustfs/rustfs:1.0.0-rc.2}" --format '{{.Config.User}}' 2>/dev/null || true)"
  case "$RUSTFS_UID" in ''|*[!0-9]*) RUSTFS_UID="10001" ;; esac
  log "RustFS 容器运行用户 UID: $RUSTFS_UID，授权其数据与日志目录"
  chown -R "$RUSTFS_UID:$RUSTFS_UID" "$TARGET_DIR/data/rustfs" "$TARGET_DIR/logs/rustfs"
fi

# ===== 6. 启动服务 =====
cd "$TARGET_DIR"
log "校验 Compose 配置..."
docker compose config --quiet

# 是否具备后端（有 JAR 可构建，或已有 app.jar + 对应镜像）。不具备时只拉起依赖服务。
HAVE_BACKEND=0
if [[ "$ONLINE" -eq 0 && "$ENV_ONLY" -eq 0 ]]; then
  HAVE_BACKEND=1
elif [[ -n "$APP_JAR" ]]; then
  HAVE_BACKEND=1
elif [[ -f "$TARGET_DIR/cict/app.jar" ]] \
     && docker image inspect "cict/backend:$BUNDLE_TAG" >/dev/null 2>&1; then
  HAVE_BACKEND=1
elif [[ -f "$TARGET_DIR/cict/app.jar" ]]; then
  log "有 app.jar 但无镜像 cict/backend:$BUNDLE_TAG，本次只拉起依赖服务；补后端请带 --app-jar --tag 重跑"
else
  log "未提供后端 JAR，不启动业务容器。依赖服务和 Nginx 仍会安装。"
fi

# 在线模式：始终拉取官方依赖镜像；提供 --app-jar 时再拉基础镜像并构建后端。
# 离线模式镜像已在第 2 步 docker load 载入。
if [[ "$ONLINE" -eq 1 ]]; then
  # 镜像拉取直接消费 Docker API 的 NDJSON 进度流。不能靠 docker pull 的输出做进度：
  # 非 TTY 下它只打印层状态变化、不输出逐层百分比；且镜像源连接挂死时 docker 会无限等待。
  # 改为：每 10 秒聚合输出一行真实进度；近零吞吐时中断并最多重试 3 次。
  PULL_PARSER="$(mktemp /tmp/pull-parser.XXXXXX.py)"
  cat >"$PULL_PARSER" <<'PYEOF'
import json, sys, time
image = sys.argv[1]
last, cur, tot, done = 0.0, {}, {}, False
for line in sys.stdin:
    try:
        ev = json.loads(line)
    except Exception:
        continue
    if "error" in ev:
        print("[install] 拉取 %s 失败: %s" % (image, ev["error"]), flush=True)
        sys.exit(1)
    status, lid = ev.get("status", ""), ev.get("id", "")
    if status == "Downloading":
        d = ev.get("progressDetail") or {}
        if "current" in d and "total" in d:
            cur[lid], tot[lid] = d["current"], d["total"]
            now = time.time()
            if now - last >= 10:
                last = now
                c, t = sum(cur.values()), sum(tot.values())
                print("[install] 拉取进度: %.1fMB / %.1fMB（%.0f%%）" % (c/1e6, t/1e6, (c/t*100 if t else 0)), flush=True)
        continue
    if lid:
        print("%s: %s" % (lid, status), flush=True)
    elif status:
        print(status, flush=True)
    if status.startswith("Status"):
        done = True
print("[install] 拉取完成: %s" % image if done else "[install] 拉取 %s 的进度流提前结束" % image, flush=True)
sys.exit(0 if done else 1)
PYEOF
  docker_pull_progress() {
    local image="$1" name tag attempt
    name="${image%:*}"; tag="${image##*:}"
    [[ "$name" = "$image" ]] && tag="latest"
    for attempt in 1 2 3; do
      [[ "$attempt" -gt 1 ]] && log "重试拉取 $image（第 $attempt/3 次）..."
      if curl -sN --max-time 3600 --speed-limit 64 --speed-time 180 \
           --unix-socket /var/run/docker.sock \
           -X POST "http://localhost/images/create?fromImage=${name}&tag=${tag}" \
           | python3 "$PULL_PARSER" "$image"; then
        return 0
      fi
      sleep 3
    done
    return 1
  }
  mapfile -t OFFICIAL_IMAGES < <(docker compose config --images | grep -v '^cict/backend' || true)
  log "拉取官方镜像 ${OFFICIAL_IMAGES[*]-（无）} ..."
  for img in "${OFFICIAL_IMAGES[@]}"; do
    docker_pull_progress "$img" || die "拉取 $img 失败（已重试 3 次），可重跑安装器继续"
  done
  if [[ -n "$APP_JAR" ]]; then
    BASE_IMAGE="$(sed -n 's/^FROM[[:space:]]\{1,\}\([^[:space:]]\{1,\}\).*/\1/p' "$TARGET_DIR/cict/Dockerfile" | head -1)"
    if [[ -n "$BASE_IMAGE" ]]; then
      log "拉取后端基础镜像 $BASE_IMAGE ..."
      docker_pull_progress "$BASE_IMAGE" \
        || die "拉取基础镜像 $BASE_IMAGE 失败（已重试 3 次），可重跑安装器继续（已下载的层不会重复下载）"
    fi
    BUILD_LOG="$(mktemp /tmp/cict-build.XXXXXX)"
    log "构建后端镜像 cict/backend:$BUNDLE_TAG ..."
    docker compose build cict >"$BUILD_LOG" 2>&1 &
    BUILD_PID=$!
    ELAPSED=0
    while kill -0 "$BUILD_PID" 2>/dev/null; do
      sleep 15
      ELAPSED=$((ELAPSED + 15))
      LAST_PROGRESS="$(grep -oE '[0-9.]+[kMG]?B */ *[0-9.]+[kMG]?B' "$BUILD_LOG" 2>/dev/null | tail -1 || true)"
      if [[ -n "$LAST_PROGRESS" ]]; then
        log "构建进行中 ${ELAPSED}s（最近下载进度: $LAST_PROGRESS）"
      else
        log "构建进行中 ${ELAPSED}s ..."
      fi
    done
    if ! wait "$BUILD_PID"; then
      tail -n 40 "$BUILD_LOG" || true
      die "后端镜像构建失败，完整日志: $BUILD_LOG"
    fi
    log "后端镜像构建完成（约 ${ELAPSED}s，日志: $BUILD_LOG）"
  fi
fi

# 离线模式只使用已加载的镜像。基础环境包可以在断网后补传业务 JAR。
up_opts=()
run_opts=()
if [[ "$ONLINE" -eq 0 ]]; then
  up_opts=(--pull never --no-build)
  run_opts=(--pull never)
  if [[ "$ENV_ONLY" -eq 1 && -n "$APP_JAR" ]]; then
    log "用包内 JRE 离线构建后端镜像 cict/backend:$BUNDLE_TAG ..."
    docker build --pull=false --network none -t "cict/backend:$BUNDLE_TAG" "$TARGET_DIR/cict"
  fi
fi

# 没有可用后端时仍启动 Redis 和 Nginx，不启动业务容器 cict。
apply_rustfs_upstream
if profile_enabled app; then
  log "校验 Nginx 语法..."
  docker compose run "${run_opts[@]}" --rm --no-deps nginx nginx -t
fi

START_SERVICES=()
profile_enabled mariadb && START_SERVICES+=(mariadb)
profile_enabled rabbitmq && START_SERVICES+=(rabbitmq)
profile_enabled rustfs && START_SERVICES+=(rustfs)
if profile_enabled app; then
  START_SERVICES+=(redis)
  if [[ "$HAVE_BACKEND" -eq 1 ]]; then
    START_SERVICES+=(cict nginx)
  else
    log "没有可用后端，不启动业务容器 cict"
  fi
fi
log "启动本机服务: ${START_SERVICES[*]-（无）}"
docker compose up -d "${up_opts[@]}" "${START_SERVICES[@]}"
# conf.d 是目录 bind mount，其内容更新不会触发 compose 重建容器：
# 显式强制重建 nginx，确保加载的是本轮刚同步的配置而非残留旧配置。
# 没有业务容器时用 --no-deps，避免 compose 把 cict 一起拉起来。
if profile_enabled app && [[ "$HAVE_BACKEND" -eq 1 ]]; then
  docker compose up -d "${up_opts[@]}" --force-recreate nginx
elif profile_enabled app; then
  docker compose up -d "${up_opts[@]}" --no-deps --force-recreate nginx
fi

EXPECT_CONTAINERS=()
HEALTH_CONTAINERS=()
profile_enabled mariadb && EXPECT_CONTAINERS+=(cict-mariadb) && HEALTH_CONTAINERS+=(cict-mariadb)
if profile_enabled app; then
  EXPECT_CONTAINERS+=(cict-redis)
  HEALTH_CONTAINERS+=(cict-redis)
  if [[ "$HAVE_BACKEND" -eq 1 ]]; then
    EXPECT_CONTAINERS+=(cict-app cict-nginx)
  else
    EXPECT_CONTAINERS+=(cict-nginx)
  fi
fi
profile_enabled rabbitmq && EXPECT_CONTAINERS+=(cict-rabbitmq) && HEALTH_CONTAINERS+=(cict-rabbitmq)
profile_enabled rustfs && EXPECT_CONTAINERS+=(cict-rustfs)

log "等待服务就绪..."
READY=0
FAIL_FAST=""
for _ in $(seq 1 60); do
  ok=1
  for name in "${EXPECT_CONTAINERS[@]}"; do
    state="$(docker inspect -f '{{.State.Status}}' "$name" 2>/dev/null || echo missing)"
    [[ "$state" = "running" ]] || ok=0
    # 重启循环 = 确定性崩溃，继续等待没有意义，快速失败
    if [[ "$state" = "restarting" ]]; then
      rc="$(docker inspect -f '{{.RestartCount}}' "$name" 2>/dev/null || echo 0)"
      if [[ "${rc:-0}" -ge 3 ]]; then
        FAIL_FAST="$name（已重启 $rc 次）"
        break 2
      fi
    fi
  done
  for name in "${HEALTH_CONTAINERS[@]}"; do
    [[ "$(docker inspect -f '{{.State.Health.Status}}' "$name" 2>/dev/null || echo none)" = "healthy" ]] || ok=0
  done
  # cict 容器无 healthcheck，用端口探测确认 Spring Boot 已真正监听 9090（容器 running ≠ 应用就绪）
  if [[ "$HAVE_BACKEND" -eq 1 && "$ok" -eq 1 ]] && profile_enabled app; then
    docker exec cict-app bash -c 'exec 3<>/dev/tcp/127.0.0.1/9090' 2>/dev/null || ok=0
  fi
  if [[ "$ok" -eq 1 ]]; then READY=1; break; fi
  sleep 5
done
docker compose ps
if [[ "$READY" -ne 1 ]]; then
  log "以下服务未就绪，打印最近日志辅助排障："
  for name in "${EXPECT_CONTAINERS[@]}"; do
    state="$(docker inspect -f '{{.State.Status}}' "$name" 2>/dev/null || echo missing)"
    health="$(docker inspect -f '{{.State.Health.Status}}' "$name" 2>/dev/null || true)"
    if [[ "$state" = "running" && ( -z "$health" || "$health" = "healthy" ) ]]; then
      continue
    fi
    log "===== $name（状态: $state${health:+，健康: $health}）最近 30 行日志 ====="
    docker logs --tail 30 "$name" 2>&1 || true
  done
  [[ -n "$FAIL_FAST" ]] && die "服务处于确定性重启循环: $FAIL_FAST，详见上方日志"
  die "部分服务未在 5 分钟内就绪，详见上方日志；完整日志: docker compose logs <服务>"
fi

env_val() { grep -E "^$1=" "$TARGET_DIR/.env" | cut -d= -f2; }

# 空库检测：应用不会自动建表，空库将导致启动即崩溃（典型报错 Table 'cict.sys_dict_data' doesn't exist）
if profile_enabled mariadb; then
  TABLE_COUNT="$(docker compose exec -T mariadb sh -c 'mariadb -uroot -p"$MARIADB_ROOT_PASSWORD" -N -B -e "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema=DATABASE()" cict' 2>/dev/null || echo -1)"
  if [[ "${TABLE_COUNT:-"-1"}" = "0" ]]; then
    log "提示: cict 数据库当前为空。应用集成了 Liquibase，首次成功启动时会自动建表；"
    log "      若启动仍报 Table ... doesn't exist，通常是 MariaDB 数据目录属主被破坏（errno 13，见第 5 步说明）或版本未带自动建表（此时按部署指南“数据库初始化”手工导入）"
  fi
fi

# ===== 7. 创建 RabbitMQ 管理账号（仅本机有队列时） =====
if profile_enabled rabbitmq; then
  log "配置 RabbitMQ 管理账号..."
  admin_ok=0
  for _ in $(seq 1 6); do
    if docker compose exec -T rabbitmq sh -c '
      rabbitmqctl set_user_tags "$RABBITMQ_DEFAULT_USER" &&
      if ! rabbitmqctl list_users --silent | awk "{print \$1}" | grep -qx cict_admin; then
        rabbitmqctl add_user cict_admin "$RABBITMQ_ADMIN_PASSWORD"
      fi &&
      rabbitmqctl set_user_tags cict_admin administrator &&
      rabbitmqctl set_permissions -p / cict_admin ".*" ".*" ".*"
    '; then admin_ok=1; break; fi
    sleep 10
  done
  [[ "$admin_ok" -eq 1 ]] || log "警告: RabbitMQ 管理账号创建未完成，请按部署指南 3.9 手工执行"
fi

# ===== 8. 创建 RustFS pike 存储桶（仅本机有 RustFS；打本机 127.0.0.1，不走管理口绑定地址） =====
if profile_enabled rustfs; then
  RUSTFS_PORT_V="$(env_val RUSTFS_PORT)"; RUSTFS_PORT_V="${RUSTFS_PORT_V:-9000}"
  BUCKET_CODE="$(curl -s -o /dev/null -w '%{http_code}' --aws-sigv4 aws:amz:us-east-1:s3 \
    --user "$(env_val RUSTFS_ACCESS_KEY):$(env_val RUSTFS_SECRET_KEY)" \
    -X PUT "http://127.0.0.1:${RUSTFS_PORT_V}/pike" || echo 000)"
  case "$BUCKET_CODE" in
    200) log "已创建 RustFS 存储桶 pike" ;;
    409) log "RustFS 存储桶 pike 已存在，跳过" ;;
    *) log "警告: 创建 pike 桶返回 HTTP $BUCKET_CODE，请按部署指南 3.10 手工创建" ;;
  esac
fi

# ===== 9. 安装/更新运维控制台（幂等；实现见文件头部的 install_console 函数） =====
install_console

# ===== 10. 记录部署状态并输出安装报告 =====
# 记录本次部署路径与版本：后续升级不带 --target-dir 时自动沿用（见第 0 步的复用逻辑）
install -d -m 0755 "$(dirname "$STATE_FILE")"
cat > "$STATE_FILE" <<STATEEOF
# CICT Docker 部署记录（install.sh 自动维护；升级未显式传 --target-dir 时沿用 TARGET_DIR）
TARGET_DIR=$TARGET_DIR
LAST_MODE=$([[ "$ONLINE" -eq 1 ]] && echo online || echo offline)
LAST_BUNDLE_TAG=$BUNDLE_TAG
LAST_INSTALL_AT=$(date '+%Y-%m-%d %H:%M:%S %z')
STATEEOF
log "已记录部署路径到 ${STATE_FILE}（下次升级不带 --target-dir 时自动沿用）"

SERVER_IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
NGINX_PORT="$(env_val NGINX_PORT)"; NGINX_PORT="${NGINX_PORT:-80}"
CICT_PORT_V="$(env_val CICT_PORT)"; CICT_PORT_V="${CICT_PORT_V:-9090}"
MARIADB_PORT_V="$(env_val MARIADB_PORT)"; MARIADB_PORT_V="${MARIADB_PORT_V:-3306}"
RUSTFS_PORT_V="$(env_val RUSTFS_PORT)"; RUSTFS_PORT_V="${RUSTFS_PORT_V:-9000}"
{
  echo
  if profile_enabled app && [[ "$HAVE_BACKEND" -eq 1 ]]; then
    echo "==================== CICT 安装完成 ===================="
  else
    echo "==================== 依赖环境已就绪 ===================="
  fi
  echo "本机组件      : $ACTIVE_PROFILES"
  if profile_enabled app && [[ "$HAVE_BACKEND" -eq 1 ]]; then
    echo "访问地址      : http://${SERVER_IP:-<服务器IP>}:${NGINX_PORT}"
    echo "后端 API 直连 : http://${SERVER_IP:-<服务器IP>}:${CICT_PORT_V}（绕过 nginx，供外部系统直连）"
    echo "后端镜像版本  : $BUNDLE_TAG"
  elif profile_enabled app; then
    echo "本次未启动业务容器（未提供 --app-jar，或没有可用的后端镜像）。"
    if [[ "$EXAMPLE_PAGE" -eq 1 ]]; then
      echo "示例页        : http://${SERVER_IP:-<服务器IP>}:${NGINX_PORT} （不是正式前端）"
    else
      echo "Nginx         : http://${SERVER_IP:-<服务器IP>}:${NGINX_PORT}"
    fi
    echo "下一步补应用包（会保留本次 .env、示例页以外的已有前端，以及数据卷）:"
    if [[ "$ENV_ONLY" -eq 1 ]]; then
      echo "  sudo ./install.sh --app-jar <jar> --frontend <zip或目录> --tag <唯一版本号>"
    else
      echo "  sudo ./install.sh --online --app-jar <jar> --frontend <zip或目录> --tag <唯一版本号>"
    fi
  fi
  echo "运维控制台    : http://127.0.0.1:8788/?token=${CONSOLE_TOKEN}"
  echo "                 （远程先建隧道: ssh -L 8788:127.0.0.1:8788 <用户>@${SERVER_IP:-<服务器IP>}）"
  if profile_enabled mariadb; then
    echo "数据库直连    : ${SERVER_IP:-<服务器IP>}:${MARIADB_PORT_V}（账号与密码见 .env 的 MARIADB_USER/MARIADB_PASSWORD）"
  fi
  if profile_enabled rustfs; then
    echo "RustFS        : http://${SERVER_IP:-<服务器IP>}:${RUSTFS_PORT_V}  控制台端口见 RUSTFS_CONSOLE_PORT"
  fi
  echo "密码文件      : $TARGET_DIR/.env （权限 600，含全部随机密码，请立即备份）"
  echo
  echo "跨机时把提供服务那台机器的账号原样抄到应用机：MARIADB_DATABASE/USER/PASSWORD 与 RUSTFS_ACCESS_KEY/SECRET_KEY。"
  echo "队列若留在应用机，RabbitMQ 密码由应用机自己生成。浏览器预签地址是 CICT_PUBLIC_S3_ENDPOINT，不要在拆机后留空。"
  echo "日常运维优先使用运维控制台。命令行: cd $TARGET_DIR 后 docker compose ps / logs -f <服务名>"
  echo "后续升级不带 --target-dir 时沿用 ${STATE_FILE} 记录的路径；换组件用 --profiles。"
  echo "======================================================="
}
log "安装完成。"
