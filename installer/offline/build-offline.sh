#!/usr/bin/env bash
# 在联网的 Ubuntu 24.04 amd64 上打包 CICT 直装离线包（不走 Docker）。
# 产物：cict-direct-offline-<tag>.tar.gz + 同名 .sha256。
# --app-jar / --frontend 可省略；省略时目标机仍可先装完运行环境。
set +H
set +x
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

APP_JAR=""
FRONTEND=""
TAG=""
OUT_DIR="$SCRIPT_DIR/dist"

usage() {
  cat <<'EOF'
用法: sudo ./build-offline.sh [选项]

在与目标机同架构、同系统版本的联网 Ubuntu 24.04 amd64 上执行。
下载 MariaDB 11.4、Redis 7.4.10 源码、RabbitMQ 4.3 / Erlang 27、
OpenJDK 17、Nginx 1.28.3 源码、RustFS 二进制及其 deb 依赖，打成一个离线包。

选项:
  --app-jar PATH     后端 JAR（可选；不提供则离线包不含应用）
  --frontend PATH    前端 zip 或含 index.html 的目录（可选，可只给 jar 或只给前端）
  --tag VERSION      包文件名中的版本标记（默认当天日期 YYYYMMDD）
  --out DIR          输出目录（默认 ./dist）
  -h, --help         显示本帮助

制包会在本机写入 MariaDB 11.4 与 Team RabbitMQ 的 apt 源（与部署文档 6.2 相同），
只下载 deb，不安装这些服务。
EOF
}

log() { printf '[build-direct-offline] %s\n' "$*"; }
die() { log "错误: $*" >&2; exit 1; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --app-jar)
      [[ -n "${2:-}" && "${2:-}" != --* ]] || die "--app-jar 需要路径"
      APP_JAR=$2
      shift 2
      ;;
    --frontend)
      [[ -n "${2:-}" && "${2:-}" != --* ]] || die "--frontend 需要路径"
      FRONTEND=$2
      shift 2
      ;;
    --tag)
      [[ -n "${2:-}" && "${2:-}" != --* ]] || die "--tag 需要版本标记"
      TAG=$2
      shift 2
      ;;
    --out)
      [[ -n "${2:-}" && "${2:-}" != --* ]] || die "--out 需要目录"
      OUT_DIR=$2
      shift 2
      ;;
    -h|--help) usage; exit 0 ;;
    *) die "未知参数: $1（见 --help）" ;;
  esac
done

[[ -n "$TAG" ]] || TAG="$(date +%Y%m%d)"
[[ "$TAG" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || die "非法版本标记: $TAG（只允许字母数字、点、下划线、连字符）"
[[ -f "$SCRIPT_DIR/packages.sh" ]] || die "缺少 packages.sh"
[[ -f "$SCRIPT_DIR/install-offline.sh" ]] || die "缺少 install-offline.sh"
# shellcheck disable=SC1091
source "$SCRIPT_DIR/packages.sh"

[[ "$(id -u)" -eq 0 ]] || die "请使用 sudo 运行（需要写入 apt 源并下载 deb）"
# shellcheck source=/dev/null
. /etc/os-release
[[ "${ID:-}" == "ubuntu" && "${VERSION_ID:-}" == "24.04" ]] \
  || die "制包机必须是 Ubuntu 24.04，当前为 ${PRETTY_NAME:-未知}"
[[ "$(dpkg --print-architecture)" == "amd64" ]] \
  || die "Team RabbitMQ 的 noble 仓库只有 amd64 包，当前架构是 $(dpkg --print-architecture)"

if [[ -n "$APP_JAR" ]]; then
  [[ -f "$APP_JAR" && "${APP_JAR,,}" == *.jar ]] || die "后端不是 .jar 文件: $APP_JAR"
fi
if [[ -n "$FRONTEND" ]]; then
  [[ -e "$FRONTEND" ]] || die "前端路径不存在: $FRONTEND"
fi

export DEBIAN_FRONTEND=noninteractive
export NEEDRESTART_MODE=a
export APT_LISTCHANGES_FRONTEND=none

log "安装制包工具..."
apt-get update -o Acquire::Retries=3
apt-get install -y --no-install-recommends ca-certificates curl wget gnupg dpkg-dev unzip tar openssl

download() {
  local url="$1" dest="$2"
  curl -fL --retry 5 --retry-delay 2 --retry-all-errors --connect-timeout 20 -o "$dest" "$url"
}

probe() {
  curl -fsL --retry 2 --connect-timeout 15 --max-time 30 -o /dev/null -r 0-64 "$1"
}

setup_mariadb_repo() {
  local mirror="https://mirrors.aliyun.com/mariadb/repo/11.4/ubuntu"
  if ! probe "${mirror}/dists/noble/Release"; then
    log "阿里云 MariaDB 镜像不可达，改用官方源"
    mirror="https://deb.mariadb.org/11.4/ubuntu"
  fi
  probe "${mirror}/dists/noble/Release" || die "MariaDB 11.4 软件源不可达: $mirror"
  install -d -m 0755 /etc/apt/keyrings
  local asc
  asc="$(mktemp)"
  download "https://mariadb.org/mariadb_release_signing_key.asc" "$asc"
  rm -f /etc/apt/keyrings/mariadb-keyring.gpg
  gpg --batch --yes --dearmor --output /etc/apt/keyrings/mariadb-keyring.gpg "$asc"
  rm -f "$asc"
  printf 'deb [arch=amd64 signed-by=/etc/apt/keyrings/mariadb-keyring.gpg] %s noble main\n' "$mirror" \
    > /etc/apt/sources.list.d/mariadb.list
  log "MariaDB 源: $mirror"
}

setup_rabbit_repo() {
  local asc
  asc="$(mktemp)"
  download "https://keys.openpgp.org/vks/v1/by-fingerprint/0A9AF2115F4687BD29803A206B73A36E6026DFCA" "$asc"
  rm -f /usr/share/keyrings/com.rabbitmq.team.gpg
  gpg --batch --yes --dearmor --output /usr/share/keyrings/com.rabbitmq.team.gpg "$asc"
  rm -f "$asc"
  cat > /etc/apt/sources.list.d/rabbitmq.list <<'EOF'
deb [arch=amd64 signed-by=/usr/share/keyrings/com.rabbitmq.team.gpg] https://deb1.rabbitmq.com/rabbitmq-erlang/ubuntu/noble noble main
deb [arch=amd64 signed-by=/usr/share/keyrings/com.rabbitmq.team.gpg] https://deb2.rabbitmq.com/rabbitmq-erlang/ubuntu/noble noble main
deb [arch=amd64 signed-by=/usr/share/keyrings/com.rabbitmq.team.gpg] https://deb1.rabbitmq.com/rabbitmq-server/ubuntu/noble noble main
deb [arch=amd64 signed-by=/usr/share/keyrings/com.rabbitmq.team.gpg] https://deb2.rabbitmq.com/rabbitmq-server/ubuntu/noble noble main
EOF
  cat > /etc/apt/preferences.d/rabbitmq <<'EOF'
Package: erlang*
Pin: version 1:27.*
Pin-Priority: 1000

Package: rabbitmq-server
Pin: version 4.3.*
Pin-Priority: 1000
EOF
}

candidate() {
  apt-cache policy "$1" | awk '/Candidate:/{print $2; exit}'
}

log "配置 MariaDB 11.4 与 RabbitMQ apt 源..."
setup_mariadb_repo
setup_rabbit_repo
apt-get update -o Acquire::Retries=3

mdb="$(candidate mariadb-server)"
rbq="$(candidate rabbitmq-server)"
erl="$(candidate erlang-base)"
[[ "$mdb" == *11.4.* ]] || die "MariaDB 候选版本不是 11.4（当前 ${mdb:-无}）"
[[ "$rbq" == 4.3.* ]] || die "RabbitMQ 候选版本不是 4.3（当前 ${rbq:-无}）"
[[ "$erl" == 1:27.* ]] || die "Erlang 候选版本不是 1:27（当前 ${erl:-无}）"
log "将下载 MariaDB $mdb、RabbitMQ $rbq、Erlang $erl"

mkdir -p "$OUT_DIR"
STAGE_ROOT="$OUT_DIR/staging"
BUNDLE_DIR="$STAGE_ROOT/cict-direct-offline"
rm -rf "$STAGE_ROOT"
mkdir -p "$BUNDLE_DIR/deb-repo" "$BUNDLE_DIR/sources/redis" "$BUNDLE_DIR/sources/nginx" "$BUNDLE_DIR/sources/rustfs" "$BUNDLE_DIR/app"

log "展开并下载 deb 依赖..."
mapfile -t PKG_NAMES < <(apt-cache depends --recurse --no-recommends --no-suggests \
  --no-conflicts --no-breaks --no-replaces --no-enhances "${ALL_PACKAGES[@]}" \
  | grep -E '^[A-Za-z0-9]' | sort -u)
RESOLVED=()
for pkg in "${PKG_NAMES[@]}"; do
  if apt-cache show "$pkg" >/dev/null 2>&1; then
    RESOLVED+=("$pkg")
  else
    log "跳过非实包: $pkg"
  fi
done
((${#RESOLVED[@]} > 0)) || die "没有可下载的 deb"
log "下载 ${#RESOLVED[@]} 个 deb 到本地仓库..."
batch=()
flush_debs() {
  ((${#batch[@]} > 0)) || return 0
  (
    cd "$BUNDLE_DIR/deb-repo"
    apt-get download -o Acquire::Retries=3 "${batch[@]}"
  )
  batch=()
}
for pkg in "${RESOLVED[@]}"; do
  batch+=("$pkg")
  if ((${#batch[@]} >= 40)); then
    flush_debs
  fi
done
flush_debs

require_version() {
  local name="$1" expect="$2" deb ver
  deb="$(find "$BUNDLE_DIR/deb-repo" -maxdepth 1 -name "${name}_*.deb" -print -quit)"
  [[ -n "$deb" ]] || die "离线仓库缺少 $name"
  ver="$(dpkg-deb -f "$deb" Version)"
  # 右侧有意使用通配，例如 *11.4.* 与 4.3.*
  # shellcheck disable=SC2254
  case "$ver" in
    $expect) log "已收录 $name $ver" ;;
    *) die "$name 版本为 $ver，需要匹配 $expect" ;;
  esac
}

require_version mariadb-server '*11.4.*'
require_version rabbitmq-server '4.3.*'
require_version erlang-base '1:27.*'
require_version openjdk-17-jdk-headless '*'

log "生成本地 apt 索引..."
(
  cd "$BUNDLE_DIR/deb-repo"
  dpkg-scanpackages . /dev/null | gzip -9c > Packages.gz
)
# 同时留下未压缩 Packages。Filename 保持 ./文件名，安装时不再改成绝对路径。
prepare_offline_deb_repo "$BUNDLE_DIR/deb-repo" 0

sha256_of() { sha256sum "$1" | awk '{print $1}'; }

log "下载 Redis ${REDIS_VERSION} 与 Nginx ${NGINX_VERSION} 源码..."
download "https://download.redis.io/releases/redis-${REDIS_VERSION}.tar.gz" \
  "$BUNDLE_DIR/sources/redis/redis-${REDIS_VERSION}.tar.gz"
actual="$(sha256_of "$BUNDLE_DIR/sources/redis/redis-${REDIS_VERSION}.tar.gz")"
[[ "$actual" == "$REDIS_SHA256" ]] || die "Redis 源码校验失败: $actual"
download "https://nginx.org/download/nginx-${NGINX_VERSION}.tar.gz" \
  "$BUNDLE_DIR/sources/nginx/nginx-${NGINX_VERSION}.tar.gz"
actual="$(sha256_of "$BUNDLE_DIR/sources/nginx/nginx-${NGINX_VERSION}.tar.gz")"
[[ "$actual" == "$NGINX_SHA256" ]] || die "Nginx 源码校验失败: $actual"

log "下载 RustFS ${RUSTFS_VERSION}..."
RUSTFS_ARCHIVE="rustfs-linux-x86_64-musl-v${RUSTFS_VERSION}.zip"
download "https://github.com/rustfs/rustfs/releases/download/${RUSTFS_VERSION}/${RUSTFS_ARCHIVE}" \
  "$BUNDLE_DIR/sources/rustfs/${RUSTFS_ARCHIVE}"
download "https://github.com/rustfs/rustfs/releases/download/${RUSTFS_VERSION}/SHA256SUMS" \
  "$BUNDLE_DIR/sources/rustfs/SHA256SUMS"
expected="$(awk -v name="$RUSTFS_ARCHIVE" '{f=$NF; sub(/^\*/,"",f); if (f==name) {print $1; exit}}' \
  "$BUNDLE_DIR/sources/rustfs/SHA256SUMS")"
[[ -n "$expected" ]] || die "SHA256SUMS 中未找到 ${RUSTFS_ARCHIVE}"
actual="$(sha256_of "$BUNDLE_DIR/sources/rustfs/${RUSTFS_ARCHIVE}")"
[[ "$actual" == "$expected" ]] || die "RustFS 校验失败: $actual"

reject_zip_slip() {
  local zip="$1" name
  while IFS= read -r name; do
    case "$name" in
      /*|..|../*|*/..|*/../*) return 1 ;;
    esac
  done < <(unzip -Z1 "$zip")
}

stage_frontend() {
  local src="$1" dest="$2" root tmp
  mkdir -p "$dest"
  if [[ -d "$src" ]]; then
    if [[ -f "$src/index.html" ]]; then
      root="$src"
    elif [[ -f "$src/dist/index.html" ]]; then
      root="$src/dist"
    else
      die "前端目录中未找到 index.html 或 dist/index.html: $src"
    fi
    cp -a "$root/." "$dest/"
    return 0
  fi
  [[ "${src,,}" == *.zip ]] || die "前端路径必须是目录或 zip: $src"
  unzip -t -q "$src" >/dev/null 2>&1 || die "无法读取前端 zip: $src"
  reject_zip_slip "$src" || die "前端 zip 包含非法路径: $src"
  tmp="$(mktemp -d)"
  unzip -q "$src" -d "$tmp"
  if [[ -f "$tmp/index.html" ]]; then
    root="$tmp"
  elif [[ -f "$tmp/dist/index.html" ]]; then
    root="$tmp/dist"
  else
    rm -rf "$tmp"
    die "前端 zip 中未找到 index.html 或 dist/index.html: $src"
  fi
  cp -a "$root/." "$dest/"
  rm -rf "$tmp"
}

JAR_STATE="no"
FE_STATE="no"
if [[ -n "$APP_JAR" ]]; then
  install -m 0644 "$APP_JAR" "$BUNDLE_DIR/app/app.jar"
  JAR_STATE="yes"
  log "已放入后端 JAR"
else
  log "未提供 --app-jar，离线包不含后端"
fi
if [[ -n "$FRONTEND" ]]; then
  stage_frontend "$FRONTEND" "$BUNDLE_DIR/app/frontend"
  [[ -f "$BUNDLE_DIR/app/frontend/index.html" ]] || die "整理后的前端目录缺少 index.html"
  chmod -R a+rX "$BUNDLE_DIR/app/frontend"
  FE_STATE="yes"
  log "已放入前端文件"
else
  log "未提供 --frontend，离线包不含前端"
fi
cat > "$BUNDLE_DIR/app/contents.txt" <<EOF
jar=$JAR_STATE
frontend=$FE_STATE
缺 jar 或前端时，目标机执行 sudo ./install-offline.sh 仍会装完运行环境。
后补应用: sudo ./install-offline.sh --app-jar <jar> --frontend <zip或目录>
EOF

install -m 0755 "$SCRIPT_DIR/install-offline.sh" "$BUNDLE_DIR/install-offline.sh"
install -m 0644 "$SCRIPT_DIR/packages.sh" "$BUNDLE_DIR/packages.sh"
install -m 0644 "$SCRIPT_DIR/README.md" "$BUNDLE_DIR/README.md"
printf '%s\n' "$TAG" > "$BUNDLE_DIR/bundle-tag"
cat > "$BUNDLE_DIR/versions.txt" <<EOF
redis=${REDIS_VERSION}
nginx=${NGINX_VERSION}
rustfs=${RUSTFS_VERSION}
mariadb=11.4
rabbitmq=4.3
erlang=27
jdk=17
EOF

log "生成校验清单..."
manifest_tmp="$(mktemp)"
(
  cd "$BUNDLE_DIR"
  find . -type f -print0 | LC_ALL=C sort -z | xargs -0 sha256sum > "$manifest_tmp"
)
mv "$manifest_tmp" "$BUNDLE_DIR/manifest.sha256"

BUNDLE_TGZ="$OUT_DIR/cict-direct-offline-${TAG}.tar.gz"
log "压缩 $BUNDLE_TGZ ..."
tar -C "$STAGE_ROOT" -czf "$BUNDLE_TGZ" cict-direct-offline
(
  cd "$OUT_DIR"
  sha256sum "$(basename "$BUNDLE_TGZ")" > "$(basename "$BUNDLE_TGZ").sha256"
)
rm -rf "$STAGE_ROOT"

log "完成。产物："
ls -lh "$BUNDLE_TGZ" "$BUNDLE_TGZ.sha256"
log "目标机: sha256sum -c $(basename "$BUNDLE_TGZ").sha256 && tar -xzf $(basename "$BUNDLE_TGZ") && cd cict-direct-offline && sudo ./install-offline.sh"
if [[ "$JAR_STATE" == "no" || "$FE_STATE" == "no" ]]; then
  log "包内应用不完整（jar=$JAR_STATE frontend=$FE_STATE）。目标机缺的部分可在安装时或安装后用 --app-jar / --frontend 补上。"
fi
