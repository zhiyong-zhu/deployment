#!/usr/bin/env bash
# 在联网的 Ubuntu（与目标机同架构、同系统版本）上构建 CICT 离线安装包。
# 产物：cict-offline-bundle-<tag>.tar.gz + 同名 .sha256 校验文件。
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEPLOY_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

APP_JAR=""
FRONTEND=""
TAG=""
OUT_DIR="$SCRIPT_DIR/dist"
INCLUDE_ENGINE=1
ENGINE_DIR=""
ENV_ONLY=0
platform_opts=()

# 与 docker-compose.yml 保持一致的官方镜像清单
OFFICIAL_IMAGES=(
  "mariadb:11.4"
  "redis:7.4.10"
  "rabbitmq:4.3.4-management"
  "nginx:1.28.3"
  "eclipse-temurin:17-jre-jammy"
  "rustfs/rustfs:1.0.0-rc.2"
)

usage() {
  cat <<'USAGE'
用法: build-bundle.sh --app-jar <jar路径> --frontend <zip或目录> --tag <版本号> [选项]
      build-bundle.sh --env-only --tag <版本号> [选项]

制包参数:
  --env-only          仅打包全部 6 个基础镜像和部署环境，不含业务 JAR 和前端
  --app-jar PATH      后端 JAR 包（会被复制进 bundle，固定命名 app.jar）
  --frontend PATH     前端产物：包含 index.html 的 zip 或目录
  --tag VERSION       离线包版本，带业务包时也用作后端镜像标签

可选参数:
  --out DIR           输出目录（默认 ./dist）
  --engine-dir DIR    复用已有的 docker-offline 目录，校验后按其架构拉取镜像
  --skip-engine       不打包 Docker Engine 离线 deb 包（目标机已装 Docker 时使用）
  -h, --help          显示本帮助
USAGE
}

log() { printf '[build-bundle] %s\n' "$*"; }
die() { log "错误: $*" >&2; exit 1; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --app-jar) APP_JAR="${2:-}"; shift 2 ;;
    --frontend) FRONTEND="${2:-}"; shift 2 ;;
    --tag) TAG="${2:-}"; shift 2 ;;
    --out) OUT_DIR="${2:-}"; shift 2 ;;
    --env-only) ENV_ONLY=1; shift ;;
    --engine-dir) ENGINE_DIR="${2:?请指定 docker-offline 目录}"; shift 2 ;;
    --skip-engine) INCLUDE_ENGINE=0; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "未知参数: $1（见 --help）" ;;
  esac
done

if [[ "$ENV_ONLY" -eq 1 ]]; then
  [[ -z "$APP_JAR" && -z "$FRONTEND" ]] || die "--env-only 不能与 --app-jar 或 --frontend 一起使用"
else
  [[ -n "$APP_JAR" && -n "$FRONTEND" ]] || { usage >&2; die "请提供 --app-jar 和 --frontend，或使用 --env-only"; }
  [[ -f "$APP_JAR" ]] || die "JAR 文件不存在: $APP_JAR"
  [[ -e "$FRONTEND" ]] || die "前端产物不存在: $FRONTEND"
fi
[[ -n "$TAG" ]] || die "--tag 必填"
[[ "$TAG" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || die "非法版本标签: $TAG（只允许字母数字、点、下划线、连字符）"

command -v docker >/dev/null 2>&1 || die "本机未安装 Docker"
docker info >/dev/null 2>&1 || die "Docker 守护进程未运行"
docker compose version >/dev/null 2>&1 || die "缺少 docker compose 插件"

if [[ "$FRONTEND" == *.zip ]]; then
  command -v unzip >/dev/null 2>&1 || die "解压前端 zip 需要 unzip（sudo apt install -y unzip）"
fi

if [[ -n "$ENGINE_DIR" ]]; then
  [[ "$INCLUDE_ENGINE" -eq 1 ]] || die "--engine-dir 与 --skip-engine 不能同时使用"
  [[ -f "$ENGINE_DIR/docker-packages.sha256" ]] || die "找不到 docker-packages.sha256"
elif [[ "$INCLUDE_ENGINE" -eq 1 ]]; then
  command -v dpkg-scanpackages >/dev/null 2>&1 \
    || die "打包 Docker Engine 需要 dpkg-dev（sudo apt install -y dpkg-dev）"
  command -v apt-get >/dev/null 2>&1 || die "打包 Docker Engine 需要 apt-get"
fi

mkdir -p "$OUT_DIR"
OUT_DIR="$(cd "$OUT_DIR" && pwd)"
log "输出目录: $OUT_DIR"
STAGE_ROOT="$(mktemp -d "$OUT_DIR/.staging.XXXXXX")"
trap 'rm -rf "$STAGE_ROOT"' EXIT
BUNDLE_DIR="$STAGE_ROOT/cict-offline-bundle"
mkdir -p "$BUNDLE_DIR"/{images,project/cict,project/nginx/conf.d,project/mariadb}

# 在拉取大镜像前检查软件源，并验证离线仓库的依赖能否独立解析。
if [[ "$INCLUDE_ENGINE" -eq 1 ]]; then
  install -m 0755 "$SCRIPT_DIR/docker-offline.sh" "$BUNDLE_DIR/"
  if [[ -n "$ENGINE_DIR" ]]; then
    log "复用 Docker Engine 离线仓库..."
    repo="$BUNDLE_DIR/docker-offline"
    mkdir "$repo"
    cp "$ENGINE_DIR/"{*.deb,Packages.gz,docker-packages.sha256} "$repo/"
    if [[ -f "$ENGINE_DIR/Packages" ]]; then cp "$ENGINE_DIR/Packages" "$repo/"; fi
    (cd "$repo" && sha256sum -c docker-packages.sha256 --quiet) || die "Docker Engine 离线仓库校验失败"
    arch="$(dpkg-deb -f "$repo"/docker-ce_*.deb Architecture)"
    [[ "$arch" == amd64 || "$arch" == arm64 ]] || die "不支持的离线仓库架构: $arch"
    platform_opts=(--platform "linux/$arch")
    printf '%s\n' "$arch" > "$BUNDLE_DIR/bundle-arch"
  else
    bash "$BUNDLE_DIR/docker-offline.sh" build "$BUNDLE_DIR/docker-offline"
  fi
else
  log "跳过 Docker Engine 打包（--skip-engine）"
fi

# ===== 1. 组装项目文件 =====
log "组装项目文件..."
install -m 0644 "$DEPLOY_DIR/docker-compose.yml" "$BUNDLE_DIR/project/"
if [[ "$ENV_ONLY" -eq 1 ]]; then
  install -m 0644 "$DEPLOY_DIR/.env.example" "$BUNDLE_DIR/project/.env.example"
else
  sed "s/__CICT_IMAGE_TAG__/$TAG/" "$DEPLOY_DIR/.env.example" > "$BUNDLE_DIR/project/.env.example"
fi
install -m 0644 "$DEPLOY_DIR/cict/Dockerfile" "$BUNDLE_DIR/project/cict/"
install -m 0644 "$DEPLOY_DIR/cict/application.properties" "$BUNDLE_DIR/project/cict/"
install -m 0644 "$DEPLOY_DIR/nginx/nginx.conf" "$BUNDLE_DIR/project/nginx/"
install -m 0644 "$DEPLOY_DIR/nginx/conf.d/cict.conf" "$BUNDLE_DIR/project/nginx/conf.d/"
install -m 0644 "$DEPLOY_DIR/mariadb/server.cnf" "$BUNDLE_DIR/project/mariadb/"
if [[ -d "$DEPLOY_DIR/db/init" ]]; then
  mkdir -p "$BUNDLE_DIR/project/db/init"
  cp -a "$DEPLOY_DIR/db/init/." "$BUNDLE_DIR/project/db/init/"
fi
if [[ "$ENV_ONLY" -eq 1 ]]; then
  printf 'env-only\n' > "$BUNDLE_DIR/bundle-mode"
else
  install -m 0644 "$APP_JAR" "$BUNDLE_DIR/project/cict/app.jar"

  if [[ "$FRONTEND" == *.zip ]]; then
    FRONTEND_TMP="$STAGE_ROOT/frontend"
    unzip -q "$FRONTEND" -d "$FRONTEND_TMP"
  else
    FRONTEND_TMP="$FRONTEND"
  fi
  if [[ -f "$FRONTEND_TMP/index.html" ]]; then
    FRONTEND_SOURCE="$FRONTEND_TMP"
  elif [[ -f "$FRONTEND_TMP/dist/index.html" ]]; then
    FRONTEND_SOURCE="$FRONTEND_TMP/dist"
  else
    die "前端产物中找不到 index.html: $FRONTEND"
  fi
  cp -a "$FRONTEND_SOURCE/." "$BUNDLE_DIR/project/nginx/html/"
  chmod -R a+rX "$BUNDLE_DIR/project/nginx/html"
fi

install -m 0755 "$SCRIPT_DIR/install.sh" "$BUNDLE_DIR/install.sh"
if [[ -f "$DEPLOY_DIR/gui/deploy-gui.py" ]]; then
  install -m 0755 "$DEPLOY_DIR/gui/deploy-gui.py" "$BUNDLE_DIR/deploy-gui.py"
fi
mkdir -p "$BUNDLE_DIR/installer"
install -m 0644 "$DEPLOY_DIR/../installer/installer_engine.py" "$BUNDLE_DIR/installer/"
if [[ -f "$DEPLOY_DIR/gui/remote_install.py" ]]; then
  install -m 0644 "$DEPLOY_DIR/gui/remote_install.py" "$BUNDLE_DIR/remote_install.py"
fi
if [[ -d "$DEPLOY_DIR/gui/remote-scripts" ]]; then
  mkdir -p "$BUNDLE_DIR/remote-scripts"
  cp -a "$DEPLOY_DIR/gui/remote-scripts/." "$BUNDLE_DIR/remote-scripts/"
fi
# 控制台版本标识（离线包根，与 deploy-gui.py 同级；install.sh 装控制台时读取）
CONSOLE_VERSION="${CICT_CONSOLE_VERSION:-$(git -C "$DEPLOY_DIR" describe --tags --always 2>/dev/null || true)}"
[[ -n "$CONSOLE_VERSION" ]] || CONSOLE_VERSION="$TAG"
printf '%s\n' "$CONSOLE_VERSION" > "$BUNDLE_DIR/VERSION"
printf '%s\n' "$TAG" > "$BUNDLE_DIR/bundle-tag"

# ===== 2. 构建后端镜像 =====
if [[ "$ENV_ONLY" -eq 0 ]]; then
  CICT_IMAGE="cict/backend:$TAG"
  log "构建后端镜像 $CICT_IMAGE ..."
  docker build "${platform_opts[@]}" -t "$CICT_IMAGE" "$BUNDLE_DIR/project/cict"
fi

# ===== 3. 拉取并导出全部镜像 =====
log "拉取并导出官方镜像..."
for image in "${OFFICIAL_IMAGES[@]}"; do
  docker pull "${platform_opts[@]}" "$image"
  filename="$(printf '%s' "$image" | tr '/:' '__').tar"
  docker save "${platform_opts[@]}" -o "$BUNDLE_DIR/images/$filename" "$image"
done
if [[ "$ENV_ONLY" -eq 0 ]]; then
  docker save "${platform_opts[@]}" -o "$BUNDLE_DIR/images/cict-backend.tar" "$CICT_IMAGE"
fi
printf '%s\n' "${OFFICIAL_IMAGES[@]}" > "$BUNDLE_DIR/images/base-images.txt"
(cd "$BUNDLE_DIR/images" && sha256sum ./*.tar > images.sha256)
log "镜像导出完成: $(ls "$BUNDLE_DIR/images"/*.tar | wc -l | tr -d ' ') 个 tar"

# ===== 4. 生成清单并打包 =====
log "生成校验清单..."
(
  cd "$BUNDLE_DIR"
  find . -type f ! -name manifest.sha256 -print0 | LC_ALL=C sort -z | xargs -0 sha256sum > manifest.sha256
)

log "压缩最终安装包..."
BUNDLE_TGZ="$OUT_DIR/cict-offline-bundle-$TAG.tar.gz"
(cd "$STAGE_ROOT" && tar -czf "$BUNDLE_TGZ" cict-offline-bundle)
(cd "$OUT_DIR" && sha256sum "$(basename "$BUNDLE_TGZ")" > "$(basename "$BUNDLE_TGZ")".sha256)

log "完成。产物："
ls -lh "$BUNDLE_TGZ" "$BUNDLE_TGZ.sha256"
log "目标机安装方式：解压后执行  sudo ./install.sh"
