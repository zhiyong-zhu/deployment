#!/usr/bin/env bash
# 在运维机（Ubuntu 22.04 或 24.04 amd64）上打包 CICT 直装离线包。
# --suite 决定目标系统：22.04（jammy）或 24.04（noble），不必和运维机版本相同。
# 下载用临时 apt 目录，不改这台机器自己的软件源。
# 产物：cict-direct-offline-<tag>.tar.gz + 同名 .sha256。
set +H
set +x
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

APP_JAR=""
FRONTEND=""
TAG=""
OUT_DIR="$SCRIPT_DIR/dist"
SUITE="24.04"
PLAN=0

usage() {
  cat <<'EOF'
用法: sudo ./build-offline.sh [选项]

在 Ubuntu 22.04 或 24.04 amd64 的运维机上执行。--suite 选择要打的目标系统，
可以和运维机自己的版本不同。Rocky 没有直装包，不要用这个脚本。

选项:
  --suite 22.04|24.04  目标系统（默认 24.04）
  --plan               只打印将要打的系统和安装脚本，不下载
  --app-jar PATH       后端 JAR（可选；不提供则离线包不含应用）
  --frontend PATH      前端 zip 或含 index.html 的目录（可选）
  --tag VERSION        包文件名中的版本标记（默认当天日期 YYYYMMDD）
  --out DIR            输出目录（默认 ./dist）
  -h, --help           显示本帮助

下载走临时 apt 目录，不改运维机自己的软件源，也不安装这些服务。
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
    --suite)
      [[ -n "${2:-}" && "${2:-}" != --* ]] || die "--suite 需要 22.04 或 24.04"
      SUITE=$2
      shift 2
      ;;
    --plan) PLAN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "未知参数: $1（见 --help）" ;;
  esac
done

[[ -n "$TAG" ]] || TAG="$(date +%Y%m%d)"
[[ "$TAG" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || die "非法版本标记: $TAG（只允许字母数字、点、下划线、连字符）"
case "$SUITE" in
  22.04) CODENAME=jammy; INSTALL_BASENAME=install-offline-2204.sh ;;
  24.04) CODENAME=noble; INSTALL_BASENAME=install-offline-2404.sh ;;
  *) die "直装离线包只支持 Ubuntu 22.04 和 24.04（当前 --suite=$SUITE）。Rocky 没有直装包，在线和离线都走 Docker。" ;;
esac
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
FIXED_INSTALL="$REPO_ROOT/deploy/gui/remote-scripts/$INSTALL_BASENAME"
# 便携控制台中 installer/ 与 remote-scripts/ 同级。
if [[ -f "$REPO_ROOT/remote-scripts/$INSTALL_BASENAME" ]]; then
  FIXED_INSTALL="$REPO_ROOT/remote-scripts/$INSTALL_BASENAME"
fi
if [[ "$PLAN" -eq 1 ]]; then
  printf 'suite=%s\ncodename=%s\ninstall_script=%s\ntag=%s\nout=%s\n' \
    "$SUITE" "$CODENAME" "$INSTALL_BASENAME" "$TAG" "$OUT_DIR"
  exit 0
fi
[[ -f "$SCRIPT_DIR/packages.sh" ]] || die "缺少 packages.sh"
[[ -f "$FIXED_INSTALL" ]] || die "缺少 $FIXED_INSTALL"
# shellcheck disable=SC1091
source "$SCRIPT_DIR/packages.sh"

[[ "$(id -u)" -eq 0 ]] || die "请使用 sudo 运行（需要在临时目录下载 deb）"
# shellcheck source=/dev/null
. /etc/os-release
[[ "${ID:-}" == "ubuntu" && ( "${VERSION_ID:-}" == "22.04" || "${VERSION_ID:-}" == "24.04" ) ]] \
  || die "运维机需要 Ubuntu 22.04 或 24.04 才能打包，当前为 ${PRETTY_NAME:-未知}"
[[ "$(dpkg --print-architecture)" == "amd64" ]] \
  || die "Team RabbitMQ 仓库只有 amd64 包，当前架构是 $(dpkg --print-architecture)"
log "在本机打包 Ubuntu $SUITE（$CODENAME）直装离线包"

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

# 临时 apt 根，只看目标系统的源。不写入 /etc/apt。
ISO="$(mktemp -d)"
trap 'rm -rf "$ISO"' EXIT
install -d -m 0755 \
  "$ISO/etc/apt/sources.list.d" "$ISO/etc/apt/preferences.d" "$ISO/etc/apt/keyrings" \
  "$ISO/var/lib/apt/lists/partial" "$ISO/var/cache/apt/archives/partial" "$ISO/var/lib/dpkg"
: > "$ISO/var/lib/dpkg/status"
UBUNTU_KEY="/usr/share/keyrings/ubuntu-archive-keyring.gpg"
[[ -f "$UBUNTU_KEY" ]] || die "缺少 Ubuntu 归档密钥 $UBUNTU_KEY"
cat > "$ISO/etc/apt/sources.list" <<EOF
deb [arch=amd64 signed-by=${UBUNTU_KEY}] http://archive.ubuntu.com/ubuntu ${CODENAME} main universe
deb [arch=amd64 signed-by=${UBUNTU_KEY}] http://archive.ubuntu.com/ubuntu ${CODENAME}-updates main universe
deb [arch=amd64 signed-by=${UBUNTU_KEY}] http://security.ubuntu.com/ubuntu ${CODENAME}-security main universe
EOF
MDB_MIRROR="https://mirrors.aliyun.com/mariadb/repo/11.4/ubuntu"
if ! probe "${MDB_MIRROR}/dists/${CODENAME}/Release"; then
  log "阿里云 MariaDB 镜像不可达，改用官方源"
  MDB_MIRROR="https://deb.mariadb.org/11.4/ubuntu"
fi
probe "${MDB_MIRROR}/dists/${CODENAME}/Release" || die "MariaDB 11.4 ${CODENAME} 软件源不可达"
download "https://mariadb.org/mariadb_release_signing_key.asc" "$ISO/mariadb.asc"
gpg --batch --yes --dearmor --output "$ISO/etc/apt/keyrings/mariadb.gpg" "$ISO/mariadb.asc"
printf 'deb [arch=amd64 signed-by=%s] %s %s main\n' \
  "$ISO/etc/apt/keyrings/mariadb.gpg" "$MDB_MIRROR" "$CODENAME" \
  > "$ISO/etc/apt/sources.list.d/mariadb.list"
download "https://keys.openpgp.org/vks/v1/by-fingerprint/0A9AF2115F4687BD29803A206B73A36E6026DFCA" "$ISO/rabbit.asc"
gpg --batch --yes --dearmor --output "$ISO/etc/apt/keyrings/rabbitmq.gpg" "$ISO/rabbit.asc"
cat > "$ISO/etc/apt/sources.list.d/rabbitmq.list" <<EOF
deb [arch=amd64 signed-by=${ISO}/etc/apt/keyrings/rabbitmq.gpg] https://deb1.rabbitmq.com/rabbitmq-erlang/ubuntu/${CODENAME} ${CODENAME} main
deb [arch=amd64 signed-by=${ISO}/etc/apt/keyrings/rabbitmq.gpg] https://deb2.rabbitmq.com/rabbitmq-erlang/ubuntu/${CODENAME} ${CODENAME} main
deb [arch=amd64 signed-by=${ISO}/etc/apt/keyrings/rabbitmq.gpg] https://deb1.rabbitmq.com/rabbitmq-server/ubuntu/${CODENAME} ${CODENAME} main
deb [arch=amd64 signed-by=${ISO}/etc/apt/keyrings/rabbitmq.gpg] https://deb2.rabbitmq.com/rabbitmq-server/ubuntu/${CODENAME} ${CODENAME} main
EOF
cat > "$ISO/etc/apt/preferences.d/rabbitmq" <<'EOF'
Package: erlang*
Pin: version 1:27.*
Pin-Priority: 1000

Package: rabbitmq-server
Pin: version 4.3.*
Pin-Priority: 1000
EOF
ISO_OPTS=(
  -o "Dir=${ISO}"
  -o "Dir::Etc::sourcelist=${ISO}/etc/apt/sources.list"
  -o "Dir::Etc::sourceparts=${ISO}/etc/apt/sources.list.d"
  -o "Dir::Etc::preferencesparts=${ISO}/etc/apt/preferences.d"
  -o "Dir::State=${ISO}/var/lib/apt"
  -o "Dir::State::status=${ISO}/var/lib/dpkg/status"
  -o "Dir::Cache=${ISO}/var/cache/apt"
  -o APT::Architecture=amd64
  -o APT::Get::List-Cleanup=0
  -o Acquire::Retries=3
)
log "配置 ${CODENAME} 的临时 apt（不改本机软件源）..."
apt-get "${ISO_OPTS[@]}" update

candidate() {
  apt-cache "${ISO_OPTS[@]}" policy "$1" | awk '/Candidate:/{print $2; exit}'
}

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
mapfile -t PKG_NAMES < <(apt-cache "${ISO_OPTS[@]}" depends --recurse --no-recommends --no-suggests \
  --no-conflicts --no-breaks --no-replaces --no-enhances "${ALL_PACKAGES[@]}" \
  | grep -E '^[A-Za-z0-9]' | sort -u)
RESOLVED=()
for pkg in "${PKG_NAMES[@]}"; do
  if apt-cache "${ISO_OPTS[@]}" show "$pkg" >/dev/null 2>&1; then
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
    apt-get "${ISO_OPTS[@]}" download "${batch[@]}"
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

install -m 0755 "$FIXED_INSTALL" "$BUNDLE_DIR/install-offline.sh"
install -m 0644 "$SCRIPT_DIR/packages.sh" "$BUNDLE_DIR/packages.sh"
install -m 0644 "$SCRIPT_DIR/README.md" "$BUNDLE_DIR/README.md"
printf '%s\n' "$TAG" > "$BUNDLE_DIR/bundle-tag"
cat > "$BUNDLE_DIR/versions.txt" <<EOF
ubuntu=${SUITE}
codename=${CODENAME}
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
