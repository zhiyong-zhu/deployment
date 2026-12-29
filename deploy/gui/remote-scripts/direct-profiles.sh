#!/usr/bin/env bash
# 在已解压的直装离线包目录里，调用已修复的安装脚本，只装勾选的组件。
# Ubuntu 24.04 用 install-offline-2404.sh（只认 24.04，不并入 22.04 脚本）。
# Ubuntu 22.04 用 install-offline-2204.sh（发布页上的脚本，单独保留）。
# 不重打离线 tar。deb 仍来自已解压的发布包；apt 安装仍走对应脚本里的 install_debs。
set -euo pipefail

PACKAGE_DIR=""
FIXED_SCRIPT=""
PROFILES=""
DB_HOST=""
DB_PORT=""
MQ_HOST=""
MQ_PORT=""
RUSTFS_UPSTREAM=""
REQUEST_JAR=""
REQUEST_FRONT=""
RELEASE_URL=""
DRY=0

log() { printf '[remote-direct] %s\n' "$*"; }
die() { log "错误: $*" >&2; exit 1; }

usage() {
  cat <<'EOF'
用法: sudo ./direct-profiles.sh --package-dir DIR --fixed-script PATH --profiles LIST [选项]

只装 --profiles 里的组件：mariadb、rustfs、rabbitmq、app。
app = Redis + 后端 + Nginx，不拆开。
装 app 时填写数据库、RabbitMQ、RustFS 地址。
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --package-dir) PACKAGE_DIR="${2:-}"; shift 2 ;;
    --fixed-script) FIXED_SCRIPT="${2:-}"; shift 2 ;;
    --profiles) PROFILES="${2:-}"; shift 2 ;;
    --db-host) DB_HOST="${2:-}"; shift 2 ;;
    --db-port) DB_PORT="${2:-}"; shift 2 ;;
    --mq-host) MQ_HOST="${2:-}"; shift 2 ;;
    --mq-port) MQ_PORT="${2:-}"; shift 2 ;;
    --rustfs-upstream) RUSTFS_UPSTREAM="${2:-}"; shift 2 ;;
    --app-jar) REQUEST_JAR="${2:-}"; shift 2 ;;
    --frontend) REQUEST_FRONT="${2:-}"; shift 2 ;;
    --release-url) RELEASE_URL="${2:-}"; shift 2 ;;
    --dry-run) DRY=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "未知参数: $1" ;;
  esac
done

profile_on() { [[ ",${PROFILES}," == *",$1,"* ]]; }

normalize_profiles() {
  local raw="${1// /}" seen="" p
  [[ -n "$raw" ]] || die "请至少勾选一个组件"
  local IFS=','
  local -a parts=()
  read -ra parts <<< "$raw"
  for p in "${parts[@]}"; do
    [[ -n "$p" ]] || continue
    case "$p" in
      mariadb|rustfs|rabbitmq|app) ;;
      *) die "未知组件: $p（可选 mariadb,rustfs,rabbitmq,app）" ;;
    esac
    [[ ",$seen," == *",$p,"* ]] && continue
    seen="${seen:+$seen,}$p"
  done
  [[ -n "$seen" ]] || die "请至少勾选一个组件"
  local ordered="" name
  for name in mariadb rustfs rabbitmq app; do
    profile_on() { [[ ",${seen}," == *",$1,"* ]]; }
    if profile_on "$name"; then
      ordered="${ordered:+$ordered,}$name"
    fi
  done
  PROFILES="$ordered"
  profile_on() { [[ ",${PROFILES}," == *",$1,"* ]]; }
}

normalize_profiles "$PROFILES"

if profile_on app; then
  [[ -n "$DB_HOST" && -n "$DB_PORT" && -n "$MQ_HOST" && -n "$MQ_PORT" && -n "$RUSTFS_UPSTREAM" ]] \
    || die "装 app 时要填写数据库地址、数据库端口、MQ 地址、MQ 端口和 RustFS 地址"
fi

if [[ "$DRY" -eq 1 ]]; then
  printf '组件: %s\n' "$PROFILES"
  printf '固定脚本: %s\n' "$(basename "$FIXED_SCRIPT")"
  printf '发布包: %s\n' "$RELEASE_URL"
  printf 'deb:'
  printf ' ca-certificates openssl curl unzip'
  profile_on mariadb && printf ' apparmor-utils mariadb-server mariadb-client'
  profile_on rabbitmq && printf ' erlang-base rabbitmq-server'
  profile_on app && printf ' openjdk-17-jdk-headless build-essential'
  printf '\n'
  echo "将调用: install_debs"
  echo "将调用: assert_versions"
  profile_on mariadb && echo "将调用: install_mariadb"
  profile_on app && echo "将调用: install_redis"
  profile_on rabbitmq && echo "将调用: install_rabbitmq"
  profile_on app && echo "将调用: install_jdk"
  profile_on app && echo "将调用: install_nginx"
  profile_on rustfs && echo "将调用: install_rustfs"
  profile_on app && echo "将调用: write_backend_files"
  if profile_on app; then
    printf '地址: db=%s:%s mq=%s:%s rustfs=%s\n' "$DB_HOST" "$DB_PORT" "$MQ_HOST" "$MQ_PORT" "$RUSTFS_UPSTREAM"
  fi
  exit 0
fi

[[ "$(id -u)" -eq 0 ]] || die "请使用 sudo 运行"
[[ -n "$PACKAGE_DIR" && -d "$PACKAGE_DIR" ]] || die "离线包目录不存在: ${PACKAGE_DIR:-（空）}"
[[ -f "$FIXED_SCRIPT" ]] || die "找不到已修复的安装脚本: $FIXED_SCRIPT"
[[ -f "$PACKAGE_DIR/packages.sh" ]] || die "离线包里没有 packages.sh。请先解压已发布的离线包。"
[[ -f "$PACKAGE_DIR/manifest.sha256" ]] || die "离线包里没有 manifest.sha256"
[[ -d "$PACKAGE_DIR/deb-repo" ]] || die "离线包里没有 deb-repo"
log "发布包: ${RELEASE_URL:-（未注明）}"
log "使用已修复脚本: $(basename "$FIXED_SCRIPT")"
log "本机组件: $PROFILES"
install -m 0755 "$FIXED_SCRIPT" "$PACKAGE_DIR/cict-fixed-install.sh"

# shellcheck disable=SC1091
source "$PACKAGE_DIR/packages.sh"
# shellcheck disable=SC1091
source "$PACKAGE_DIR/cict-fixed-install.sh"

# 已发布的 24.04 包内 packages.sh 还没有这个函数。PR 5 的 install_debs 会调用它。
# 函数体与该分支 packages.sh 一致，不改 22.04 脚本，也不改 PR 5。
if ! declare -F prepare_offline_deb_repo >/dev/null; then
  prepare_offline_deb_repo() {
    local repo="$1"
    local relativize="${2:-0}"
    local tmp rel f base gz
    [[ -f "$repo/Packages.gz" ]] || return 0
    tmp="$(mktemp "${repo}/Packages.XXXXXX")"
    gzip -dc "$repo/Packages.gz" > "$tmp"
    if [[ "$relativize" == 1 ]]; then
      rel="$(mktemp "${repo}/Packages.rel.XXXXXX")"
      : > "$rel"
      while IFS= read -r f || [[ -n "$f" ]]; do
        case "$f" in
          "Filename: "*)
            f="${f#Filename: }"
            base="${f##*/}"
            printf 'Filename: ./%s\n' "$base" >> "$rel"
            ;;
          *)
            printf '%s\n' "$f" >> "$rel"
            ;;
        esac
      done < "$tmp"
      mv -f "$rel" "$tmp"
      gz="$(mktemp "${repo}/Packages.gz.XXXXXX")"
      gzip -9c "$tmp" > "$gz"
      chmod 644 "$gz"
      mv -f "$gz" "$repo/Packages.gz"
    fi
    chmod 644 "$tmp"
    mv -f "$tmp" "$repo/Packages"
  }
fi

ALL_PACKAGES=(ca-certificates openssl curl unzip)
if profile_on mariadb; then
  ALL_PACKAGES+=("${MARIADB_PACKAGES[@]}" apparmor-utils)
fi
if profile_on rabbitmq; then
  ALL_PACKAGES+=("${ERLANG_PACKAGES[@]}" "${RABBIT_PACKAGES[@]}")
fi
if profile_on app; then
  ALL_PACKAGES+=("${JDK_PACKAGES[@]}" build-essential gcc make pkg-config tcl libsystemd-dev \
    libpcre3 libpcre3-dev zlib1g zlib1g-dev libssl-dev)
fi

assert_versions() {
  local ver
  if profile_on mariadb; then
    ver="$(dpkg-query -W -f '${Version}' mariadb-server)"
    [[ "$ver" == *11.4.* ]] || die "安装到的 MariaDB 不是 11.4（$ver）"
  fi
  if profile_on rabbitmq; then
    ver="$(dpkg-query -W -f '${Version}' rabbitmq-server)"
    [[ "$ver" == 4.3.* ]] || die "安装到的 RabbitMQ 不是 4.3（$ver）"
    ver="$(dpkg-query -W -f '${Version}' erlang-base)"
    [[ "$ver" == 1:27.* ]] || die "安装到的 Erlang 不是 27（$ver）"
  fi
  if profile_on app; then
    ver="$(dpkg-query -W -f '${Version}' openjdk-17-jdk-headless)"
    [[ -n "$ver" ]] || die "未安装 OpenJDK 17"
  fi
}

expose_mariadb() {
  sed -i 's/^bind-address=.*/bind-address=0.0.0.0/' /etc/mysql/mariadb.conf.d/server.cnf
  systemctl restart mariadb
  mariadb --protocol=socket <<SQL
CREATE USER IF NOT EXISTS 'cict'@'%' IDENTIFIED BY '${CICT_DATABASE_PASSWORD}';
ALTER USER 'cict'@'%' IDENTIFIED BY '${CICT_DATABASE_PASSWORD}';
GRANT ALL PRIVILEGES ON cict.* TO 'cict'@'%';
FLUSH PRIVILEGES;
SQL
  log "MariaDB 已监听 0.0.0.0。请在防火墙上限制来源。"
}

expose_rabbitmq() {
  sed -i 's/127\.0\.0\.1:5672/0.0.0.0:5672/g' /etc/rabbitmq/rabbitmq.conf
  systemctl restart rabbitmq-server
  log "RabbitMQ 已监听 0.0.0.0。请在防火墙上限制来源。"
}

expose_rustfs() {
  sed -i 's/127\.0\.0\.1:9000/0.0.0.0:9000/g' /etc/default/rustfs
  systemctl restart rustfs
  log "RustFS 已监听 0.0.0.0。请在防火墙上限制来源。"
}

apply_app_addresses() {
  python3 - "$DB_HOST" "$DB_PORT" "$MQ_HOST" "$MQ_PORT" "$RUSTFS_UPSTREAM" <<'PY'
import pathlib, sys
db_host, db_port, mq_host, mq_port, rustfs = sys.argv[1:6]
path = pathlib.Path("/etc/cict/application.properties")
text = path.read_text(encoding="utf-8")
repls = {
    "spring.datasource.url=": f"spring.datasource.url=jdbc:mariadb://{db_host}:{db_port}/cict",
    "spring.rabbitmq.host=": f"spring.rabbitmq.host={mq_host}",
    "spring.rabbitmq.port=": f"spring.rabbitmq.port={mq_port}",
    "pike.file.s3.endpoint=": f"pike.file.s3.endpoint={rustfs}",
}
out = []
for line in text.splitlines():
    for prefix, new in repls.items():
        if line.startswith(prefix):
            line = new
            break
    out.append(line)
path.write_text("\n".join(out) + "\n", encoding="utf-8")
PY
  log "app 地址: 数据库 ${DB_HOST}:${DB_PORT}，MQ ${MQ_HOST}:${MQ_PORT}，RustFS ${RUSTFS_UPSTREAM}"
}

export DEBIAN_FRONTEND=noninteractive
export NEEDRESTART_MODE=a
export APT_LISTCHANGES_FRONTEND=none
APP_JAR="$REQUEST_JAR"
FRONTEND="$REQUEST_FRONT"
DEPLOYED_FRONTEND=0
CICT_STARTED=0
install -d -m 0700 /var/log/cict-installer
preflight
if profile_on app; then
  resolve_app_inputs
fi
WORK="$(mktemp -d)"
install_debs
assert_versions
command -v openssl >/dev/null 2>&1 || die "生成密码需要 openssl"
load_secrets
if profile_on mariadb; then
  install_mariadb
  if ! profile_on app; then expose_mariadb; fi
fi
if profile_on app; then
  install_redis
fi
if profile_on rabbitmq; then
  install_rabbitmq
  if ! profile_on app; then expose_rabbitmq; fi
fi
if profile_on app; then
  install_jdk
  install_nginx
fi
if profile_on rustfs; then
  install_rustfs
  if ! profile_on app; then expose_rustfs; fi
fi
if profile_on app; then
  write_backend_files
  apply_app_addresses
  deploy_jar
  if [[ -n "$FRONTEND" ]]; then
    deploy_frontend
    systemctl reload nginx || systemctl restart nginx
  fi
  start_cict_if_present
fi
log "已按勾选装完: $PROFILES"
