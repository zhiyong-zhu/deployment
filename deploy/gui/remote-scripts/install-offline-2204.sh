#!/usr/bin/env bash
# CICT Ubuntu 22.04 直装离线部署（systemd，不走 Docker）。
# 在 build-offline.sh 产物的解压目录内用 sudo 执行。
# 没有 JAR / 前端时仍装完 MariaDB、Redis、RabbitMQ、JDK、Nginx、RustFS，应用可后补。
set +H
set +x
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

APP_JAR=""
FRONTEND=""
FORCE_SECRETS=0
SELF_TEST=0
SECRETS_CREATED=0
WORK=""

usage() {
  cat <<'EOF'
用法: 在直装离线包解压目录内执行
  sudo ./install-offline.sh [选项]

选项:
  --app-jar PATH     后端 JAR（可选）。未给出时使用包内 app/app.jar；都没有则跳过后端
  --frontend PATH    前端 zip 或含 index.html 的目录（可选）。未给出时使用包内 app/frontend
  --force-secrets    丢弃 /etc/cict/secrets.env 并重新生成密码（会改写已有数据库账号和 RabbitMQ 密码）
  --self-test        只跑脚本自测（内存参数、S3 签名、zip 路径），不改系统
  -h, --help         显示本帮助

缺 JAR 或前端不会失败：先装运行环境，之后在本目录重跑并带上 --app-jar / --frontend 即可补应用。
密码写在 /etc/cict/secrets.env（权限 600），不进入安装包，也不写入安装报告。
EOF
}

log() { printf '[direct-offline] %s\n' "$*"; }
die() { log "错误: $*" >&2; exit 1; }

cleanup() {
  if [[ -n "$WORK" && -d "$WORK" ]]; then
    rm -rf "$WORK"
  fi
}
trap cleanup EXIT

parse_args() {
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
      --force-secrets) FORCE_SECRETS=1; shift ;;
      --self-test) SELF_TEST=1; shift ;;
      -h|--help) usage; exit 0 ;;
      *) die "未知参数: $1（见 --help）" ;;
    esac
  done
}

mem_params() {
  local mem_mib="$1" buffer xmx xms
  buffer=$((mem_mib * 45 / 100))
  if ((buffer < 256)); then buffer=256; fi
  if ((buffer > 4096)); then buffer=4096; fi
  xmx=$((mem_mib * 25 / 100))
  if ((xmx < 512)); then xmx=512; fi
  if ((xmx > 4096)); then xmx=4096; fi
  xms=$((xmx / 2))
  if ((xms < 256)); then xms=256; fi
  if ((xms > 1024)); then xms=1024; fi
  printf '%s %s %s\n' "$buffer" "$xms" "$xmx"
}

valid_secret() { [[ "$1" =~ ^[A-Za-z0-9._!@#%+=:-]{16,128}$ ]]; }
valid_key() { [[ "$1" =~ ^[A-Za-z0-9]{16,64}$ ]]; }
gen_secret() { openssl rand -hex 24; }
gen_key() { openssl rand -hex 16; }

read_kv() {
  local key="$1" file="$2" val
  [[ -f "$file" ]] || return 0
  val="$(awk -F= -v k="$key" '$1==k {sub(/^[^=]*=/,""); print; exit}' "$file")"
  val="${val%\"}"
  val="${val#\"}"
  printf '%s' "$val"
}

redact() {
  local s="$1" key val
  for key in CICT_DATABASE_PASSWORD RABBITMQ_APP_PASSWORD RABBITMQ_ADMIN_PASSWORD RUSTFS_ACCESS_KEY RUSTFS_SECRET_KEY; do
    val="${!key:-}"
    if [[ -n "$val" ]]; then
      s="${s//${val}/[REDACTED]}"
    fi
  done
  printf '%s\n' "$s"
}

reject_zip_slip() {
  local zip="$1" name
  while IFS= read -r name; do
    case "$name" in
      /*|..|../*|*/..|*/../*) return 1 ;;
    esac
  done < <(unzip -Z1 "$zip")
}

frontend_root() {
  local src="$1"
  if [[ -f "$src/index.html" ]]; then
    printf '%s\n' "$src"
    return 0
  fi
  if [[ -f "$src/dist/index.html" ]]; then
    printf '%s\n' "$src/dist"
    return 0
  fi
  return 1
}

hmac_hex() {
  local key_hex="$1" msg="$2"
  printf '%s' "$msg" | openssl dgst -sha256 -mac HMAC -macopt "hexkey:${key_hex}" -binary \
    | LC_ALL=C od -An -tx1 | tr -d ' \n'
}

s3_authorization() {
  local bucket="$1" ak="$2" sk="$3" amz_date="$4"
  local host="127.0.0.1:9000"
  local payload_hash="e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
  local date_stamp="${amz_date:0:8}" canonical canonical_hash scope sts
  local k_date k_region k_service k_signing signature
  canonical="$(printf 'PUT\n/%s\n\nhost:%s\nx-amz-content-sha256:%s\nx-amz-date:%s\n\nhost;x-amz-content-sha256;x-amz-date\n%s' \
    "$bucket" "$host" "$payload_hash" "$amz_date" "$payload_hash")"
  canonical_hash="$(printf '%s' "$canonical" | openssl dgst -sha256 | awk '{print $NF}')"
  scope="${date_stamp}/us-east-1/s3/aws4_request"
  sts="$(printf 'AWS4-HMAC-SHA256\n%s\n%s\n%s' "$amz_date" "$scope" "$canonical_hash")"
  k_date="$(printf '%s' "$date_stamp" | openssl dgst -sha256 -mac HMAC -macopt "key:AWS4${sk}" -binary | LC_ALL=C od -An -tx1 | tr -d ' \n')"
  k_region="$(hmac_hex "$k_date" "us-east-1")"
  k_service="$(hmac_hex "$k_region" "s3")"
  k_signing="$(hmac_hex "$k_service" "aws4_request")"
  signature="$(printf '%s' "$sts" | openssl dgst -sha256 -mac HMAC -macopt "hexkey:${k_signing}" | awk '{print $NF}')"
  printf 'AWS4-HMAC-SHA256 Credential=%s/%s, SignedHeaders=host;x-amz-content-sha256;x-amz-date, Signature=%s\n' \
    "$ak" "$scope" "$signature"
}

s3_put_code() {
  local bucket="$1" ak="$2" sk="$3" amz_date auth
  amz_date="$(date -u +%Y%m%dT%H%M%SZ)"
  auth="$(s3_authorization "$bucket" "$ak" "$sk" "$amz_date")"
  curl -s -o /dev/null -w '%{http_code}' --max-time 15 -X PUT \
    -H "Authorization: ${auth}" \
    -H "x-amz-content-sha256: e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855" \
    -H "x-amz-date: ${amz_date}" \
    -H "Host: 127.0.0.1:9000" \
    -H "Content-Length: 0" \
    "http://127.0.0.1:9000/${bucket}" || true
}

wait_port() {
  local host="$1" port="$2" timeout="$3" i
  for ((i = 0; i < timeout; i++)); do
    if timeout 1 bash -c "echo >/dev/tcp/${host}/${port}" 2>/dev/null; then
      return 0
    fi
    sleep 1
  done
  return 1
}

ensure_user() {
  local user="$1" home="$2"
  if id -u "$user" >/dev/null 2>&1; then
    return 0
  fi
  useradd --system --home "$home" --shell /usr/sbin/nologin "$user"
}

sha256_of() { sha256sum "$1" | awk '{print $1}'; }

fail_service() {
  local svc="$1" out
  out="$(journalctl -u "$svc" -n 40 --no-pager --output=cat 2>/dev/null || true)"
  printf '%s\n' "$(redact "$out")" >&2
  die "$svc 启动失败"
}

write_secrets() {
  local tmp old_umask
  install -d -m 0750 /etc/cict
  old_umask="$(umask)"
  umask 077
  tmp="$(mktemp /etc/cict/secrets.env.XXXXXX)"
  {
    printf '%s\n' "# CICT 直装密码。请备份到密码管理系统。不要提交，也不要抄进安装报告。"
    printf 'CICT_DATABASE_PASSWORD=%s\n' "$CICT_DATABASE_PASSWORD"
    printf 'RABBITMQ_APP_PASSWORD=%s\n' "$RABBITMQ_APP_PASSWORD"
    printf 'RABBITMQ_ADMIN_PASSWORD=%s\n' "$RABBITMQ_ADMIN_PASSWORD"
    printf 'RUSTFS_ACCESS_KEY=%s\n' "$RUSTFS_ACCESS_KEY"
    printf 'RUSTFS_SECRET_KEY=%s\n' "$RUSTFS_SECRET_KEY"
  } > "$tmp"
  chmod 600 "$tmp"
  mv -f "$tmp" /etc/cict/secrets.env
  umask "$old_umask"
}

load_secrets() {
  local db rabbit ak sk admin
  if [[ "$FORCE_SECRETS" -eq 0 && -f /etc/cict/secrets.env ]]; then
    CICT_DATABASE_PASSWORD="$(read_kv CICT_DATABASE_PASSWORD /etc/cict/secrets.env)"
    RABBITMQ_APP_PASSWORD="$(read_kv RABBITMQ_APP_PASSWORD /etc/cict/secrets.env)"
    RABBITMQ_ADMIN_PASSWORD="$(read_kv RABBITMQ_ADMIN_PASSWORD /etc/cict/secrets.env)"
    RUSTFS_ACCESS_KEY="$(read_kv RUSTFS_ACCESS_KEY /etc/cict/secrets.env)"
    RUSTFS_SECRET_KEY="$(read_kv RUSTFS_SECRET_KEY /etc/cict/secrets.env)"
    SECRETS_CREATED=0
    log "复用已有 /etc/cict/secrets.env"
  else
    SECRETS_CREATED=1
    if [[ "$FORCE_SECRETS" -eq 1 ]]; then
      log "按 --force-secrets 重新生成密码（会改写已有数据库账号和 RabbitMQ 密码）"
      db="" rabbit="" ak="" sk=""
    else
      db="$(read_kv CICT_DATABASE_PASSWORD /etc/cict/cict.conf)"
      rabbit="$(read_kv RABBITMQ_APP_PASSWORD /etc/cict/cict.conf)"
      ak="$(read_kv RUSTFS_ACCESS_KEY /etc/default/rustfs)"
      sk="$(read_kv RUSTFS_SECRET_KEY /etc/default/rustfs)"
      [[ -n "$ak" ]] || ak="$(read_kv RUSTFS_ACCESS_KEY /etc/cict/cict.conf)"
      [[ -n "$sk" ]] || sk="$(read_kv RUSTFS_SECRET_KEY /etc/cict/cict.conf)"
      log "首次记录密码；能从现有配置读到的项会沿用"
    fi
    if valid_secret "${db:-}"; then CICT_DATABASE_PASSWORD="$db"; else CICT_DATABASE_PASSWORD="$(gen_secret)"; fi
    if valid_secret "${rabbit:-}"; then RABBITMQ_APP_PASSWORD="$rabbit"; else RABBITMQ_APP_PASSWORD="$(gen_secret)"; fi
    if valid_key "${ak:-}"; then RUSTFS_ACCESS_KEY="$ak"; else RUSTFS_ACCESS_KEY="$(gen_key)"; fi
    if valid_secret "${sk:-}"; then RUSTFS_SECRET_KEY="$sk"; else RUSTFS_SECRET_KEY="$(gen_secret)"; fi
    admin="$(gen_secret)"
    while [[ "$admin" == "$RABBITMQ_APP_PASSWORD" ]]; do
      admin="$(gen_secret)"
    done
    RABBITMQ_ADMIN_PASSWORD="$admin"
    write_secrets
    log "密码已写入 /etc/cict/secrets.env（权限 600）"
  fi
  valid_secret "$CICT_DATABASE_PASSWORD" || die "数据库密码无效。请检查 /etc/cict/secrets.env，或使用 --force-secrets"
  valid_secret "$RABBITMQ_APP_PASSWORD" || die "RabbitMQ 应用密码无效。请检查 /etc/cict/secrets.env，或使用 --force-secrets"
  valid_secret "$RABBITMQ_ADMIN_PASSWORD" || die "RabbitMQ 管理密码无效。请检查 /etc/cict/secrets.env，或使用 --force-secrets"
  valid_key "$RUSTFS_ACCESS_KEY" || die "RustFS Access Key 无效。请检查 /etc/cict/secrets.env，或使用 --force-secrets"
  valid_secret "$RUSTFS_SECRET_KEY" || die "RustFS Secret Key 无效。请检查 /etc/cict/secrets.env，或使用 --force-secrets"
  [[ "$RABBITMQ_APP_PASSWORD" != "$RABBITMQ_ADMIN_PASSWORD" ]] || die "RabbitMQ 应用账号与管理账号不能使用相同密码"
}

offline_apt_opts() {
  local list="$1" empty="$2"
  # 只使用包内 file: 源。Acquire::Languages=none 不再请求 Translation-en。
  # APT::Sandbox::User=root：包若解压在 /root（mode 700）下，_apt 无法进入；
  # 不修改 /root 本身的权限。
  OFFLINE_APT_OPTS=(
    -o "Dir::Etc::sourcelist=${list}"
    -o "Dir::Etc::sourceparts=${empty}"
    -o "APT::Get::List-Cleanup=0"
    -o "APT::Install-Recommends=false"
    -o "Acquire::AllowInsecureRepositories=true"
    -o "Acquire::Languages=none"
    -o "APT::Sandbox::User=root"
    -o "Dpkg::Options::=--force-confdef"
    -o "Dpkg::Options::=--force-confold"
  )
}


# 包内旧 packages.sh 会把 Filename 写成绝对路径。apt 会把仓库目录再拼一次，
# 取包路径变成「仓库目录 + 绝对路径」。这里改成 ./文件名，不依赖 packages.sh 的行为。
normalize_offline_deb_repo() {
  local repo="$1"
  local tmp rel f base gz
  [[ -f "$repo/Packages.gz" ]] || return 0
  tmp="$(mktemp "${repo}/Packages.XXXXXX")"
  gzip -dc "$repo/Packages.gz" > "$tmp"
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
  chmod 644 "$gz" "$tmp"
  mv -f "$gz" "$repo/Packages.gz"
  mv -f "$tmp" "$repo/Packages"
}

install_debs() {
  local empty list repo
  # 只规范化临时副本，原包及其校验清单在重装后仍然有效。
  repo="$(mktemp -d "$WORK/deb-repo.XXXXXX")"
  cp "$SCRIPT_DIR/deb-repo/Packages.gz" "$repo/"
  ln -s "$SCRIPT_DIR"/deb-repo/*.deb "$repo/"
  normalize_offline_deb_repo "$repo"
  empty="$(mktemp -d "$WORK/apt-parts.XXXXXX")"
  list="$(mktemp "$WORK/sources.XXXXXX")"
  printf 'deb [trusted=yes] file:%s ./\n' "$repo" > "$list"
  offline_apt_opts "$list" "$empty"
  log "从离线仓库安装 deb（不访问网络源）..."
  apt-get "${OFFLINE_APT_OPTS[@]}" update
  # 不能加 --no-download。那个开关让 apt 不去 file: 仓库取 deb，
  # dpkg 只会拿到文件名，报 Pathname to install is not absolute。
  apt-get "${OFFLINE_APT_OPTS[@]}" install -y "${ALL_PACKAGES[@]}"
  hash -r || true
}

assert_versions() {
  local ver
  ver="$(dpkg-query -W -f '${Version}' mariadb-server)"
  [[ "$ver" == *11.4.* ]] || die "安装到的 MariaDB 不是 11.4（$ver）"
  ver="$(dpkg-query -W -f '${Version}' rabbitmq-server)"
  [[ "$ver" == 4.3.* ]] || die "安装到的 RabbitMQ 不是 4.3（$ver）"
  ver="$(dpkg-query -W -f '${Version}' erlang-base)"
  [[ "$ver" == 1:27.* ]] || die "安装到的 Erlang 不是 27（$ver）"
  ver="$(dpkg-query -W -f '${Version}' openjdk-17-jdk-headless)"
  [[ -n "$ver" ]] || die "未安装 OpenJDK 17"
}

write_mariadb_cnf() {
  sed "s/__BUFFER__/${BUFFER_MIB}M/" > /etc/mysql/mariadb.conf.d/server.cnf <<'EOF'
[mysqld]
datadir=/data/db/mysql
lower_case_table_names=1
performance_schema=1
bind-address=127.0.0.1
skip-name-resolve=ON
log_bin_trust_function_creators=1
max_sp_recursion_depth=10
character-set-server=utf8mb4
collation-server=utf8mb4_general_ci
init_connect='SET NAMES utf8mb4 COLLATE utf8mb4_general_ci'
skip-character-set-client-handshake
transaction_isolation=READ-COMMITTED
back_log=1000
max_connections=500
thread_cache_size=100
thread_stack=256K
table_open_cache=8192
table_definition_cache=8192
max_allowed_packet=64M
binlog_cache_size=1M
max_heap_table_size=128M
tmp_table_size=64M
read_buffer_size=1M
read_rnd_buffer_size=1M
join_buffer_size=1M
innodb_buffer_pool_size=__BUFFER__
innodb_log_file_size=512M
innodb_flush_log_at_trx_commit=1
innodb_io_capacity=2000
log-bin=mysql-bin
binlog_format=row
binlog_expire_logs_seconds=259200
slow_query_log=OFF
long_query_time=2
innodb_ft_min_token_size=4
ft_min_word_len=4
EOF
  chmod 644 /etc/mysql/mariadb.conf.d/server.cnf
}

write_apparmor() {
  local profile="" p
  for p in /etc/apparmor.d/usr.sbin.mariadbd /etc/apparmor.d/usr.sbin.mysqld; do
    if [[ -f "$p" ]]; then
      profile="$p"
      break
    fi
  done
  [[ -n "$profile" ]] || return 0
  install -d /etc/apparmor.d/local
  cat > "/etc/apparmor.d/local/$(basename "$profile")" <<'EOF'
/data/db/mysql/ r,
/data/db/mysql/** rwk,
EOF
  if [[ -d /sys/kernel/security/apparmor/profiles ]]; then
    apparmor_parser -r "$profile"
  else
    log "警告: AppArmor 未启用，跳过规则加载"
  fi
}

wait_mariadb() {
  local i
  for i in $(seq 1 60); do
    if mariadb --protocol=socket -Nse 'SELECT 1' >/dev/null 2>&1; then
      return 0
    fi
    sleep 1
  done
  fail_service mariadb
}

apply_db_users() {
  local sql out rc
  sql="DELETE FROM mysql.global_priv WHERE User='';
DROP DATABASE IF EXISTS test;
CREATE DATABASE IF NOT EXISTS cict CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci;
CREATE USER IF NOT EXISTS 'cict'@'127.0.0.1' IDENTIFIED BY '${CICT_DATABASE_PASSWORD}';
ALTER USER 'cict'@'127.0.0.1' IDENTIFIED BY '${CICT_DATABASE_PASSWORD}';
GRANT ALL PRIVILEGES ON cict.* TO 'cict'@'127.0.0.1';
FLUSH PRIVILEGES;"
  set +e
  out="$(mariadb --protocol=socket 2>&1 <<<"$sql")"
  rc=$?
  set -e
  if [[ "$rc" -ne 0 ]]; then
    printf '%s\n' "$(redact "$out")" >&2
    die "创建 MariaDB 业务库失败"
  fi
}

install_mariadb() {
  local target="/data/db/mysql" initialized=0 line mode dir
  if [[ -d "$target/mysql" ]]; then
    initialized=1
    if [[ -f /etc/mysql/mariadb.conf.d/server.cnf ]]; then
      chmod 644 /etc/mysql/mariadb.conf.d/server.cnf
      systemctl restart mariadb
    else
      systemctl start mariadb
    fi
    wait_mariadb
    line="$(mariadb --protocol=socket -Nse 'SELECT @@lower_case_table_names, @@datadir;')"
    mode="${line%%[[:space:]]*}"
    dir="${line#*[[:space:]]}"
    dir="${dir%/}"
    if [[ "$mode" != "1" || "$(readlink -f "$dir")" != "$(readlink -f "$target")" ]]; then
      die "现有 MariaDB 数据目录与安装基线不兼容：lower_case_table_names=${mode:-未知}, datadir=${dir:-未知}。该参数无法对已初始化的数据目录原地修改，本脚本不会删除数据。请备份后移走 /data/db/mysql，再重新执行。"
    fi
    log "保留已初始化的 MariaDB 数据目录"
  elif [[ -d "$target" && -n "$(find "$target" -mindepth 1 -print -quit)" ]]; then
    die "MariaDB 目标目录 /data/db/mysql 非空，拒绝覆盖未识别的文件"
  fi
  systemctl stop mariadb
  install -d -o mysql -g mysql -m 0750 "$target"
  chown -R mysql:mysql "$target"
  write_apparmor
  install -d /etc/mysql/mariadb.conf.d
  write_mariadb_cnf
  if [[ "$initialized" -eq 0 ]]; then
    log "以 lower_case_table_names=1 初始化 MariaDB"
    mariadb-install-db \
      --user=mysql \
      --datadir="$target" \
      --auth-root-authentication-method=socket \
      --skip-test-db \
      --lower-case-table-names=1
  fi
  systemctl enable mariadb
  systemctl restart mariadb
  wait_mariadb
  apply_db_users
  log "MariaDB 已就绪（innodb_buffer_pool_size=${BUFFER_MIB}M）"
}

compile_redis() {
  local archive="$SCRIPT_DIR/sources/redis/redis-${REDIS_VERSION}.tar.gz" src
  [[ "$(sha256_of "$archive")" == "$REDIS_SHA256" ]] || die "Redis 源码校验失败"
  if [[ -x /data/app/redis/bin/redis-server ]] \
    && /data/app/redis/bin/redis-server --version 2>/dev/null | grep -q "v=${REDIS_VERSION}"; then
    log "Redis ${REDIS_VERSION} 已安装，跳过编译"
    return 0
  fi
  src="$WORK/redis-src"
  rm -rf "$src"
  mkdir -p "$src"
  tar -xzf "$archive" -C "$src"
  [[ -d "$src/redis-${REDIS_VERSION}" ]] || die "Redis 源码目录不存在"
  # Redis 7.4 的 threads_mngr.c 会 #include <jemalloc/jemalloc.h>。
  # Ubuntu 22.04 默认没有这个头文件，编译直接失败。开发包打进离线 deb 仓库。
  if [[ ! -f /usr/include/jemalloc/jemalloc.h ]]; then
    local runtime="" dev="" f
    shopt -s nullglob
    for f in "$SCRIPT_DIR"/deb-repo/libjemalloc2_*.deb "$SCRIPT_DIR"/deb-repo/libjemalloc-dev_*.deb; do
      case "$(basename "$f")" in
        libjemalloc2_*) runtime=$f ;;
        libjemalloc-dev_*) dev=$f ;;
      esac
    done
    shopt -u nullglob
    [[ -n "$dev" ]] || die "编译 Redis 需要 jemalloc/jemalloc.h。离线包 deb-repo 里要有 libjemalloc-dev"
    if [[ -n "$runtime" ]]; then
      dpkg -i "$runtime" "$dev"
    else
      dpkg -i "$dev"
    fi
    [[ -f /usr/include/jemalloc/jemalloc.h ]] || die "已安装 libjemalloc-dev，仍找不到 jemalloc/jemalloc.h"
    log "已从离线包安装 libjemalloc-dev"
  fi
  log "编译 Redis ${REDIS_VERSION}..."
  make -C "$src/redis-${REDIS_VERSION}" -j "$JOBS" USE_SYSTEMD=yes
  make -C "$src/redis-${REDIS_VERSION}" USE_SYSTEMD=yes install PREFIX=/data/app/redis
  rm -rf "$src"
}

install_redis() {
  compile_redis
  ensure_user redis /nonexistent
  install -d -o redis -g redis -m 0750 /data/app/redis/data /data/app/redis/logs /etc/redis
  chown -R redis:redis /data/app/redis
  cat > /etc/redis/redis.conf <<'EOF'
bind 127.0.0.1 ::1
protected-mode yes
port 6379
daemonize no
supervised systemd
dir /data/app/redis/data
logfile "/data/app/redis/logs/redis.log"
pidfile /run/redis/redis-server.pid
appendonly yes
EOF
  chown root:redis /etc/redis/redis.conf
  chmod 640 /etc/redis/redis.conf
  cat > /etc/systemd/system/redis.service <<'EOF'
[Unit]
Description=Redis In-Memory Data Store
After=network.target

[Service]
Type=notify
User=redis
Group=redis
RuntimeDirectory=redis
RuntimeDirectoryMode=0750
ExecStart=/data/app/redis/bin/redis-server /etc/redis/redis.conf
ExecStop=/data/app/redis/bin/redis-cli shutdown
Restart=always
LimitNOFILE=10032

[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
  systemctl enable redis
  systemctl reset-failed redis || true
  systemctl restart redis || fail_service redis
  if ! /data/app/redis/bin/redis-cli ping | grep -qx PONG; then
    fail_service redis
  fi
  log "Redis 已就绪"
}

rabbit_has() {
  rabbitmqctl list_users --silent 2>/dev/null | awk '{print $1}' | grep -qx "$1"
}

wait_rabbit() {
  local i
  for i in $(seq 1 60); do
    if rabbitmq-diagnostics -q ping >/dev/null 2>&1; then
      return 0
    fi
    sleep 2
  done
  fail_service rabbitmq-server
}

ensure_rabbit_user() {
  local user="$1" pass="$2"
  shift 2
  if rabbit_has "$user"; then
    if [[ "$SECRETS_CREATED" -eq 1 || "$FORCE_SECRETS" -eq 1 ]]; then
      rabbitmqctl change_password "$user" "$pass" >/dev/null
      log "已把 RabbitMQ 用户 $user 的密码同步为 secrets.env 中的值"
    else
      log "RabbitMQ 用户 $user 已存在，保留其密码"
    fi
  else
    rabbitmqctl add_user "$user" "$pass" >/dev/null
    log "已创建 RabbitMQ 用户 $user"
  fi
  if [[ "$#" -gt 0 ]]; then
    rabbitmqctl set_user_tags "$user" "$@"
  fi
  rabbitmqctl set_permissions -p / "$user" ".*" ".*" ".*" >/dev/null
}

install_rabbitmq() {
  systemctl enable rabbitmq-server
  systemctl restart rabbitmq-server || fail_service rabbitmq-server
  wait_rabbit
  rabbitmq-plugins enable rabbitmq_management
  ensure_rabbit_user cict "$RABBITMQ_APP_PASSWORD"
  ensure_rabbit_user cict_admin "$RABBITMQ_ADMIN_PASSWORD" administrator
  if rabbit_has guest; then
    rabbitmqctl delete_user guest >/dev/null
    log "已删除 RabbitMQ guest 账号"
  fi
  cat > /etc/rabbitmq/rabbitmq.conf <<'EOF'
listeners.tcp.default = 127.0.0.1:5672
management.tcp.ip = 127.0.0.1
management.tcp.port = 15672
EOF
  chown root:rabbitmq /etc/rabbitmq/rabbitmq.conf
  chmod 644 /etc/rabbitmq/rabbitmq.conf
  systemctl restart rabbitmq-server || fail_service rabbitmq-server
  wait_rabbit
  log "RabbitMQ 已就绪"
}

install_jdk() {
  local arch
  arch="$(dpkg --print-architecture)"
  cat > /etc/profile.d/java.sh <<EOF
export JAVA_HOME=/usr/lib/jvm/java-17-openjdk-${arch}
export PATH=\$JAVA_HOME/bin:\$PATH
EOF
  local out
  out="$(java -version 2>&1 || true)"
  [[ "$out" == *17.* ]] || die "未检测到 Java 17: $out"
  log "JDK 17 已就绪"
}

compile_nginx() {
  local archive="$SCRIPT_DIR/sources/nginx/nginx-${NGINX_VERSION}.tar.gz" src
  [[ "$(sha256_of "$archive")" == "$NGINX_SHA256" ]] || die "Nginx 源码校验失败"
  if [[ -x /data/app/nginx/sbin/nginx ]] \
    && /data/app/nginx/sbin/nginx -v 2>&1 | grep -q "nginx/${NGINX_VERSION}"; then
    log "Nginx ${NGINX_VERSION} 已安装，跳过编译"
    return 0
  fi
  src="$WORK/nginx-src"
  rm -rf "$src"
  mkdir -p "$src"
  tar -xzf "$archive" -C "$src"
  [[ -d "$src/nginx-${NGINX_VERSION}" ]] || die "Nginx 源码目录不存在"
  log "编译 Nginx ${NGINX_VERSION}..."
  (
    cd "$src/nginx-${NGINX_VERSION}"
    ./configure --prefix=/data/app/nginx --with-http_ssl_module
    make -j "$JOBS"
    make install
  )
  rm -rf "$src"
}

install_nginx() {
  compile_nginx
  ensure_user www-data /var/www
  install -d /data/app/nginx/html /data/app/nginx/conf/conf.d /data/app/nginx/logs
  cat > /data/app/nginx/conf/nginx.conf <<'EOF'
user www-data;
worker_processes auto;
error_log /data/app/nginx/logs/error.log warn;
pid /data/app/nginx/logs/nginx.pid;

events {
    worker_connections 10240;
}

http {
    include mime.types;
    default_type application/octet-stream;
    gzip on;
    gzip_comp_level 6;
    gzip_min_length 1k;
    gzip_proxied any;
    gzip_vary on;
    gzip_types text/plain text/css application/json application/javascript application/xml application/xml+rss image/svg+xml;
    include conf.d/*.conf;
}
EOF
  cat > /data/app/nginx/conf/conf.d/cict.conf <<'EOF'
server {
    listen 80 default_server;
    server_name _;
    root /data/app/nginx/html;
    index index.html;

    location /api/ {
        proxy_pass http://127.0.0.1:9090/;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_connect_timeout 60s;
        proxy_read_timeout 120s;
    }

    location / {
        try_files $uri /index.html;
    }

    location ~* \.(ico|jpg|jpeg|png|gif|svg|css|js|woff|woff2|ttf|eot)$ {
        expires 30d;
        access_log off;
    }
}
EOF
  rm -f /data/app/nginx/conf/conf.d/frontend.conf /data/app/nginx/conf/conf.d/backend.conf
  cat > /etc/systemd/system/nginx.service <<'EOF'
[Unit]
Description=The NGINX HTTP and reverse proxy server
After=network-online.target
Wants=network-online.target

[Service]
Type=forking
PIDFile=/data/app/nginx/logs/nginx.pid
ExecStartPre=/data/app/nginx/sbin/nginx -t -q -g 'daemon on; master_process on;'
ExecStart=/data/app/nginx/sbin/nginx -g 'daemon on; master_process on;'
ExecReload=/data/app/nginx/sbin/nginx -s reload
ExecStop=/data/app/nginx/sbin/nginx -s quit
LimitNOFILE=65535
PrivateTmp=true

[Install]
WantedBy=multi-user.target
EOF
  /data/app/nginx/sbin/nginx -t
  systemctl daemon-reload
  systemctl enable nginx
  systemctl reset-failed nginx || true
  systemctl restart nginx || fail_service nginx
  log "Nginx 已就绪"
}

install_rustfs_binary() {
  local archive expected actual member tmp
  shopt -s nullglob
  local zips=( "$SCRIPT_DIR"/sources/rustfs/rustfs-linux-*-musl-*.zip )
  shopt -u nullglob
  [[ "${#zips[@]}" -eq 1 ]] || die "离线包中的 RustFS 压缩包数量异常（${#zips[@]}）"
  archive="${zips[0]}"
  expected="$(awk -v name="$(basename "$archive")" '{f=$NF; sub(/^\*/,"",f); if (f==name) {print $1; exit}}' \
    "$SCRIPT_DIR/sources/rustfs/SHA256SUMS")"
  [[ -n "$expected" ]] || die "SHA256SUMS 中未找到 $(basename "$archive")"
  actual="$(sha256_of "$archive")"
  [[ "$actual" == "$expected" ]] || die "RustFS 校验失败"
  unzip -t -q "$archive" >/dev/null
  reject_zip_slip "$archive" || die "RustFS 压缩包包含非法路径"
  member="$(unzip -Z1 "$archive" | awk -F/ '$NF=="rustfs" {print; exit}')"
  [[ -n "$member" ]] || die "RustFS 压缩包中未找到 rustfs 二进制"
  tmp="$(mktemp "$WORK/rustfs.XXXXXX")"
  unzip -p "$archive" "$member" > "$tmp"
  chmod 755 "$tmp"
  mv -f "$tmp" /usr/local/bin/rustfs
}

create_pike_bucket() {
  local i code=""
  for i in $(seq 1 30); do
    code="$(s3_put_code pike "$RUSTFS_ACCESS_KEY" "$RUSTFS_SECRET_KEY")"
    if [[ "$code" == "200" || "$code" == "409" ]]; then
      log "RustFS 存储桶 pike 已就绪"
      return 0
    fi
    log "RustFS 尚未就绪（HTTP ${code:-无}），${i}/30"
    sleep 2
  done
  die "创建 RustFS 存储桶 pike 失败（最后 HTTP ${code:-无}）"
}

install_rustfs() {
  install_rustfs_binary
  ensure_user rustfs /nonexistent
  install -d -o rustfs -g rustfs -m 0750 /data/rustfs0 /var/log/rustfs
  cat > /etc/default/rustfs <<EOF
RUSTFS_ACCESS_KEY=${RUSTFS_ACCESS_KEY}
RUSTFS_SECRET_KEY=${RUSTFS_SECRET_KEY}
RUSTFS_VOLUMES="/data/rustfs0"
RUSTFS_ADDRESS="127.0.0.1:9000"
RUSTFS_CONSOLE_ADDRESS="127.0.0.1:9001"
RUSTFS_CONSOLE_ENABLE=true
RUSTFS_CORS_ALLOWED_ORIGINS="*"
RUSTFS_CONSOLE_CORS_ALLOWED_ORIGINS="*"
RUST_LOG=error
RUSTFS_OBS_LOG_DIRECTORY="/var/log/rustfs/"
EOF
  chown root:rustfs /etc/default/rustfs
  chmod 640 /etc/default/rustfs
  cat > /etc/systemd/system/rustfs.service <<'EOF'
[Unit]
Description=RustFS Object Storage Server
Documentation=https://rustfs.com/docs/
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=rustfs
Group=rustfs
WorkingDirectory=/data/rustfs0
EnvironmentFile=-/etc/default/rustfs
ExecStart=/usr/local/bin/rustfs ${RUSTFS_VOLUMES}
LimitNOFILE=1048576
LimitNPROC=32768
TasksMax=infinity
Restart=always
RestartSec=10s
OOMScoreAdjust=-1000
SendSIGKILL=no
TimeoutStartSec=30s
TimeoutStopSec=30s
NoNewPrivileges=true
ProtectSystem=full
ProtectHome=true
PrivateTmp=true
PrivateDevices=true
ProtectClock=true
ProtectKernelTunables=true
ProtectKernelModules=true
ProtectControlGroups=true
RestrictSUIDSGID=true
RestrictRealtime=true
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
  systemctl enable rustfs
  systemctl reset-failed rustfs || true
  systemctl restart rustfs || fail_service rustfs
  wait_port 127.0.0.1 9000 45 || fail_service rustfs
  create_pike_bucket
  log "RustFS 已就绪"
}

write_backend_files() {
  ensure_user cict /data/app/cict
  install -d -o cict -g cict -m 0755 /data/app/cict /data/app/cict/releases /data/app/cict/logs
  install -d -o root -g cict -m 0750 /etc/cict
  chown root:cict /etc/cict
  cat > /etc/cict/cict.conf <<EOF
JAVA_OPTS="-Xms${XMS}m -Xmx${XMX}m"
CICT_DATABASE_PASSWORD=${CICT_DATABASE_PASSWORD}
RABBITMQ_APP_PASSWORD=${RABBITMQ_APP_PASSWORD}
RUSTFS_ACCESS_KEY=${RUSTFS_ACCESS_KEY}
RUSTFS_SECRET_KEY=${RUSTFS_SECRET_KEY}
EOF
  chown root:cict /etc/cict/cict.conf
  chmod 640 /etc/cict/cict.conf
  cat > /etc/cict/application.properties <<'EOF'
pike.api.white-list[0]=/api/generator/**
pike.api.white-list[1]=/ssoLogin/sso/social-callback/**
pike.api.white-list[2]=/ssoLogin/auth-binding/**
pike.api.white-list[3]=/py
pike.api.white-list[4]=/api/v1/**
pike.api.white-list[5]=/webhook/trigger/**
pike.api.white-list[6]=/brand-config/public
pike.api.white-list[7]=/brand-config/asset/**
pike.api.white-list[8]=/auth/login
autocrud.base-packages=com.polelink
spring.datasource.url=jdbc:mariadb://127.0.0.1:3306/cict
spring.datasource.username=cict
spring.datasource.password=${CICT_DATABASE_PASSWORD}
spring.quartz.properties.org.quartz.jobStore.tablePrefix=qrtz_
spring.redis.host=127.0.0.1
spring.redis.port=6379
spring.rabbitmq.host=127.0.0.1
spring.rabbitmq.port=5672
spring.rabbitmq.username=cict
spring.rabbitmq.password=${RABBITMQ_APP_PASSWORD}
pike.file.s3.endpoint=http://127.0.0.1:9000
pike.file.s3.bucket=pike
pike.file.s3.accessKey=${RUSTFS_ACCESS_KEY}
pike.file.s3.secretKey=${RUSTFS_SECRET_KEY}
logging.file.path=/data/app/cict/logs
logging.file.name=/data/app/cict/logs/cict.log
server.address=127.0.0.1
server.port=9090
EOF
  chown root:cict /etc/cict/application.properties
  chmod 640 /etc/cict/application.properties
  cat > /etc/systemd/system/cict.service <<'EOF'
[Unit]
Description=CICT Java Application
Wants=network-online.target mariadb.service redis.service rabbitmq-server.service rustfs.service
After=network-online.target mariadb.service redis.service rabbitmq-server.service rustfs.service
StartLimitIntervalSec=300
StartLimitBurst=3

[Service]
Type=simple
User=cict
Group=cict
EnvironmentFile=/etc/cict/cict.conf
WorkingDirectory=/data/app/cict
ExecStart=/bin/sh -c 'exec java $JAVA_OPTS -jar /data/app/cict/current.jar --spring.config.additional-location=/etc/cict/application.properties'
StandardOutput=journal
StandardError=journal
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
  log "JVM 参数 -Xms${XMS}m -Xmx${XMX}m"
}

deploy_jar() {
  local base release target
  [[ -n "$APP_JAR" ]] || return 0
  base="$(basename "$APP_JAR")"
  base="$(printf '%s' "$base" | tr -c 'A-Za-z0-9._-' '-')"
  [[ "$base" == *.jar ]] || base="${base}.jar"
  release="$(date +%Y%m%d%H%M%S)-${base}"
  target="/data/app/cict/releases/${release}"
  install -o cict -g cict -m 0644 "$APP_JAR" "$target"
  ln -sfn "releases/${release}" /data/app/cict/current.jar.new
  mv -Tf /data/app/cict/current.jar.new /data/app/cict/current.jar
  log "已部署后端 $release"
}

stage_frontend_dir() {
  local src="$1" root tmp
  if [[ -d "$src" ]]; then
    frontend_root "$src" || die "前端目录中未找到 index.html 或 dist/index.html: $src"
    return 0
  fi
  [[ "${src,,}" == *.zip ]] || die "前端路径必须是目录或 zip: $src"
  unzip -t -q "$src" >/dev/null 2>&1 || die "无法读取前端 zip: $src"
  reject_zip_slip "$src" || die "前端 zip 包含非法路径: $src"
  tmp="$(mktemp -d "$WORK/frontend.XXXXXX")"
  unzip -q "$src" -d "$tmp"
  if ! root="$(frontend_root "$tmp")"; then
    die "前端 zip 中未找到 index.html 或 dist/index.html: $src"
  fi
  printf '%s\n' "$root"
}

deploy_frontend() {
  local root
  [[ -n "$FRONTEND" ]] || return 0
  if [[ -d "$FRONTEND" ]]; then
    root="$(frontend_root "$FRONTEND")" || die "前端目录中未找到 index.html 或 dist/index.html: $FRONTEND"
  else
    root="$(stage_frontend_dir "$FRONTEND")" || die "整理前端失败: $FRONTEND"
  fi
  [[ -n "$root" && "$root" != "/" && -f "$root/index.html" ]] || die "整理后的前端目录无效"
  rsync -a --delete --chown=root:www-data --chmod=D755,F644 "${root}/" /data/app/nginx/html/
  runuser -u www-data -- test -r /data/app/nginx/html/index.html
  DEPLOYED_FRONTEND=1
  log "已部署前端到 /data/app/nginx/html"
}

start_cict_if_present() {
  if [[ ! -L /data/app/cict/current.jar && ! -f /data/app/cict/current.jar ]]; then
    log "未部署后端 JAR，不启动 cict。后补: sudo $SCRIPT_DIR/install-offline.sh --app-jar <jar>"
    return 0
  fi
  systemctl enable cict
  systemctl reset-failed cict || true
  systemctl restart cict || fail_service cict
  if ! wait_port 127.0.0.1 9090 90; then
    systemctl stop cict || true
    fail_service cict
  fi
  CICT_STARTED=1
  log "CICT 后端已监听 127.0.0.1:9090"
}

resolve_app_inputs() {
  if [[ -z "$APP_JAR" && -s "$SCRIPT_DIR/app/app.jar" ]]; then
    APP_JAR="$SCRIPT_DIR/app/app.jar"
    log "使用离线包内的后端 JAR"
  fi
  if [[ -z "$FRONTEND" && -f "$SCRIPT_DIR/app/frontend/index.html" ]]; then
    FRONTEND="$SCRIPT_DIR/app/frontend"
    log "使用离线包内的前端文件"
  fi
  if [[ -n "$APP_JAR" ]]; then
    [[ -s "$APP_JAR" && "${APP_JAR,,}" == *.jar ]] || die "后端不是非空 .jar 文件: $APP_JAR"
  else
    log "未提供后端 JAR，将只安装运行环境"
  fi
  if [[ -n "$FRONTEND" ]]; then
    [[ -e "$FRONTEND" ]] || die "前端路径不存在: $FRONTEND"
  else
    log "未提供前端，将只安装运行环境"
  fi
}

accept() {
  local svc port ip="127.0.0.1"
  for svc in mariadb redis rabbitmq-server nginx rustfs; do
    systemctl is-active --quiet "$svc" || die "服务未运行: $svc"
    log "服务正常: $svc"
  done
  /data/app/redis/bin/redis-cli ping | grep -qx PONG || die "Redis 未响应 PONG"
  mariadb --protocol=socket -Nse 'SELECT 1' >/dev/null
  rabbitmq-diagnostics -q ping
  for port in 80 3306 5672 6379 9000 9001 15672; do
    wait_port "$ip" "$port" 5 || die "端口 $port 未监听"
  done
  if [[ "$CICT_STARTED" -eq 1 ]]; then
    systemctl is-active --quiet cict || die "服务未运行: cict"
    wait_port "$ip" 9090 5 || die "端口 9090 未监听"
    log "服务正常: cict"
  else
    log "验收跳过后端：未部署 JAR"
  fi
  if [[ -f /data/app/nginx/html/index.html ]]; then
    curl -fsS -o /dev/null --max-time 10 http://127.0.0.1/ || die "Nginx 首页访问失败"
    log "首页可访问"
  else
    log "验收跳过首页：未部署前端"
  fi
}

print_summary() {
  local ip
  ip="$(hostname -I 2>/dev/null | awk '{print $1}')"
  [[ -n "$ip" ]] || ip="<服务器IP>"
  cat <<EOF

==================== 直装离线安装完成 ====================
MariaDB      : 127.0.0.1:3306  库 cict  账号 cict
Redis        : 127.0.0.1:6379
RabbitMQ     : 127.0.0.1:5672  应用账号 cict  管理账号 cict_admin
RustFS       : 127.0.0.1:9000  桶 pike    控制台 127.0.0.1:9001
Nginx        : http://${ip}/
后端         : $( [[ "$CICT_STARTED" -eq 1 ]] && echo "127.0.0.1:9090" || echo "未部署 JAR，未启动" )
前端         : $( [[ "$DEPLOYED_FRONTEND" -eq 1 || -f /data/app/nginx/html/index.html ]] && echo "已放到 /data/app/nginx/html" || echo "未部署" )
密码文件     : /etc/cict/secrets.env （权限 600，请立即备份；安装报告不含密码）
安装报告     : /var/log/cict-installer/direct-offline-report.txt
后补应用     : sudo $SCRIPT_DIR/install-offline.sh --app-jar <jar> --frontend <zip或目录>
防火墙       : 未启用 UFW。SSH 端口确认后，按需放行 80/tcp
=========================================================
EOF
}

preflight() {
  [[ "$(id -u)" -eq 0 ]] || die "请使用 sudo 运行"
  [[ "$SCRIPT_DIR" != *" "* ]] || die "离线包路径不能包含空格: $SCRIPT_DIR"
  # shellcheck source=/dev/null
  . /etc/os-release
  [[ "${ID:-}" == "ubuntu" && "${VERSION_ID:-}" == "22.04" ]] \
    || die "需要 Ubuntu 22.04，当前为 ${PRETTY_NAME:-未知}"
  local arch
  arch="$(dpkg --print-architecture)"
  [[ "$arch" == "amd64" ]] || die "RabbitMQ 软件源仅支持 amd64，检测到 ${arch}"
  [[ -f "$SCRIPT_DIR/manifest.sha256" ]] || die "当前目录不是直装离线包（缺少 manifest.sha256）。请先解压 build-offline.sh 的产物，在解压目录内执行。"
  [[ -d "$SCRIPT_DIR/deb-repo" ]] || die "缺少 deb-repo"
  [[ -f "$SCRIPT_DIR/sources/redis/redis-${REDIS_VERSION}.tar.gz" ]] || die "缺少 Redis 源码包"
  [[ -f "$SCRIPT_DIR/sources/nginx/nginx-${NGINX_VERSION}.tar.gz" ]] || die "缺少 Nginx 源码包"
  log "校验离线包..."
  (cd "$SCRIPT_DIR" && sha256sum -c manifest.sha256) || die "离线包校验失败，请重新解压原包"
  install -d /data /data/app
  local avail_kb avail_gb
  avail_kb="$(df -Pk /data | awk 'NR==2 {print $4}')"
  avail_gb=$((avail_kb / 1024 / 1024))
  ((avail_gb >= 12)) || die "/data 可用空间约 ${avail_gb}GB，低于 12GB"
  local pagesize pages
  pagesize="$(getconf PAGE_SIZE)"
  pages="$(getconf _PHYS_PAGES)"
  MEM_MIB=$((pagesize * pages / 1024 / 1024))
  if ((MEM_MIB < 3584)); then
    log "警告: 内存低于 4GB，将采用较小的 MariaDB/JVM 参数"
  fi
  read -r BUFFER_MIB XMS XMX < <(mem_params "$MEM_MIB")
  JOBS="$(nproc 2>/dev/null || echo 2)"
  if ((JOBS > 4)); then JOBS=4; fi
  if ((JOBS < 1)); then JOBS=1; fi
  if ! command -v systemctl >/dev/null 2>&1; then
    die "需要 systemd"
  fi
}

run_self_test() {
  command -v openssl >/dev/null 2>&1 || die "自测需要 openssl"
  command -v python3 >/dev/null 2>&1 || die "自测需要 python3"
  command -v unzip >/dev/null 2>&1 || die "自测需要 unzip"
  local got
  got="$(mem_params 16384)"
  [[ "$got" == "4096 1024 4096" ]] || die "内存参数自测失败（16GB）: $got"
  got="$(mem_params 2048)"
  [[ "$got" == "921 256 512" ]] || die "内存参数自测失败（2GB）: $got"
  got="$(mem_params 512)"
  [[ "$got" == "256 256 512" ]] || die "内存参数自测失败（512MB）: $got"
  local auth expected
  auth="$(s3_authorization pike AKIAIOSFODNN7EXAMPLE wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY 20130524T000000Z)"
  expected="$(python3 - <<'PY'
import hashlib, hmac
bucket, ak, sk, amz_date = "pike", "AKIAIOSFODNN7EXAMPLE", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", "20130524T000000Z"
host = "127.0.0.1:9000"
payload_hash = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
canonical = (
    f"PUT\n/{bucket}\n\nhost:{host}\n"
    f"x-amz-content-sha256:{payload_hash}\n"
    f"x-amz-date:{amz_date}\n\n"
    f"host;x-amz-content-sha256;x-amz-date\n{payload_hash}"
)
canonical_hash = hashlib.sha256(canonical.encode()).hexdigest()
date_stamp = amz_date[:8]
scope = f"{date_stamp}/us-east-1/s3/aws4_request"
sts = f"AWS4-HMAC-SHA256\n{amz_date}\n{scope}\n{canonical_hash}"
def sign(key, msg):
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()
key = sign(("AWS4" + sk).encode(), date_stamp)
key = sign(key, "us-east-1")
key = sign(key, "s3")
key = sign(key, "aws4_request")
signature = hmac.new(key, sts.encode(), hashlib.sha256).hexdigest()
print(f"AWS4-HMAC-SHA256 Credential={ak}/{scope}, SignedHeaders=host;x-amz-content-sha256;x-amz-date, Signature={signature}")
PY
)"
  [[ "$auth" == "$expected" ]] || die "S3 签名自测失败"
  local tmp
  tmp="$(mktemp -d)"
  python3 - "$tmp" <<'PY'
import sys, zipfile
from pathlib import Path
root = Path(sys.argv[1])
good = root / "good.zip"
with zipfile.ZipFile(good, "w") as zf:
    zf.writestr("dist/index.html", "ok")
bad = root / "bad.zip"
with zipfile.ZipFile(bad, "w") as zf:
    zf.writestr("../evil.txt", "no")
PY
  reject_zip_slip "$tmp/good.zip" || die "正常 zip 被误拒"
  if reject_zip_slip "$tmp/bad.zip"; then
    die "非法 zip 路径未被拒绝"
  fi
  local unpacked
  unpacked="$(mktemp -d)"
  unzip -q "$tmp/good.zip" -d "$unpacked"
  [[ "$(frontend_root "$unpacked")" == "$unpacked/dist" ]] || die "前端目录识别失败"
  rm -rf "$tmp" "$unpacked"

  # shellcheck disable=SC1091
  source "$SCRIPT_DIR/packages.sh"
  local repo mode joined
  repo="$(mktemp -d)"
  printf 'Package: dummy\nVersion: 1\nFilename: ./dummy.deb\nSize: 0\n' | gzip -c > "$repo/Packages.gz"
  normalize_offline_deb_repo "$repo"
  [[ -f "$repo/Packages" ]] || die "只有 Packages.gz 时未生成 Packages"
  mode="$(python3 -c 'import os, sys; print(format(os.stat(sys.argv[1]).st_mode & 0o777, "o"))' "$repo/Packages")"
  [[ "$mode" == "644" ]] || die "Packages 权限是 ${mode}，应为 644"
  grep -qx "Filename: ./dummy.deb" "$repo/Packages" || die "相对 Filename 被改坏: $(cat "$repo/Packages")"
  gzip -dc "$repo/Packages.gz" | grep -qx "Filename: ./dummy.deb" || die "Packages.gz 仍不是相对路径"
  printf 'Package: dummy2\nFilename: other.deb\n' | gzip -c > "$repo/Packages.gz"
  normalize_offline_deb_repo "$repo"
  grep -qx "Filename: ./other.deb" "$repo/Packages" || die "未给 Filename 补上 ./"
  printf 'Package: dummy3\nFilename: /already/abs.deb\n' | gzip -c > "$repo/Packages.gz"
  normalize_offline_deb_repo "$repo"
  grep -qx "Filename: ./abs.deb" "$repo/Packages" || die "绝对路径 Filename 未收成 ./文件名: $(cat "$repo/Packages")"
  gzip -dc "$repo/Packages.gz" | grep -qx "Filename: ./abs.deb" || die "Packages.gz 仍保留绝对路径"
  offline_apt_opts /tmp/cict-sources.list /tmp/cict-empty
  joined=" ${OFFLINE_APT_OPTS[*]} "
  [[ "$joined" == *"Acquire::Languages=none"* ]] || die "未关闭 apt 翻译索引"
  [[ "$joined" == *"APT::Sandbox::User=root"* ]] || die "未把 apt 沙箱用户设为 root"
  [[ "$joined" == *"Dir::Etc::sourcelist=/tmp/cict-sources.list"* ]] || die "apt 源未限制在本地清单"
  rm -rf "$repo"
  log "自测通过"
}

main() {
  parse_args "$@"
  if [[ "$SELF_TEST" -eq 1 ]]; then
    run_self_test
    exit 0
  fi
  [[ -f "$SCRIPT_DIR/packages.sh" ]] || die "缺少 packages.sh"
  # shellcheck disable=SC1091
  source "$SCRIPT_DIR/packages.sh"
  export DEBIAN_FRONTEND=noninteractive
  export NEEDRESTART_MODE=a
  export APT_LISTCHANGES_FRONTEND=none
  [[ "$(id -u)" -eq 0 ]] || die "请使用 sudo 运行"
  DEPLOYED_FRONTEND=0
  CICT_STARTED=0
  install -d -m 0700 /var/log/cict-installer
  local report="/var/log/cict-installer/direct-offline-report.txt"
  touch "$report"
  chmod 600 "$report"
  exec > >(tee -a "$report") 2>&1
  printf '\n===== %s =====\n' "$(date '+%Y-%m-%d %H:%M:%S %z')"
  log "安装报告: $report"
  preflight
  resolve_app_inputs
  WORK="$(mktemp -d)"
  install_debs
  assert_versions
  command -v openssl >/dev/null 2>&1 || die "生成密码需要 openssl"
  command -v unzip >/dev/null 2>&1 || die "需要 unzip"
  if [[ -n "$FRONTEND" && ! -d "$FRONTEND" ]]; then
    stage_frontend_dir "$FRONTEND" >/dev/null
  fi
  load_secrets
  install_mariadb
  install_redis
  install_rabbitmq
  install_jdk
  install_nginx
  install_rustfs
  write_backend_files
  deploy_jar
  if [[ -n "$FRONTEND" ]]; then
    deploy_frontend
    systemctl reload nginx || systemctl restart nginx
  fi
  start_cict_if_present
  accept
  print_summary
  log "未启用 UFW。确认 SSH 端口后，按网络策略手工放行 80/tcp。"
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  main "$@"
fi
