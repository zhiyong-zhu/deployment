#!/usr/bin/env bash
# 直装离线包的版本与 deb 清单。由 build-offline.sh 与 install-offline.sh source。
# 版本与校验值对齐 installer/installer_engine.py；deb 名称对齐部署文档第 6 章。
# shellcheck disable=SC2034

REDIS_VERSION=7.4.10
REDIS_SHA256=669ab6689b5e7d0c479e8d526ccbadae36b69a11370742ffe23822b9df8d85ba
NGINX_VERSION=1.28.3
NGINX_SHA256=2c96a946bfb0882a21744ed429770a2123ae1828c7c48665092993ddee91a918
RUSTFS_VERSION=1.0.0-rc.2

BASE_PACKAGES=(
  wget curl unzip tar build-essential gcc make pkg-config net-tools
  ca-certificates gnupg rsync ufw openssl
  tcl libsystemd-dev
  libpcre3 libpcre3-dev zlib1g zlib1g-dev libssl-dev
  apparmor-utils apt-transport-https
  libjemalloc-dev
)
MARIADB_PACKAGES=(mariadb-server mariadb-client)
JDK_PACKAGES=(openjdk-17-jdk-headless)
ERLANG_PACKAGES=(
  erlang-base erlang-asn1 erlang-crypto erlang-eldap erlang-ftp erlang-inets
  erlang-mnesia erlang-os-mon erlang-parsetools erlang-public-key
  erlang-runtime-tools erlang-snmp erlang-ssl erlang-syntax-tools erlang-tftp
  erlang-tools erlang-xmerl
)
RABBIT_PACKAGES=(rabbitmq-server)

ALL_PACKAGES=(
  "${BASE_PACKAGES[@]}"
  "${MARIADB_PACKAGES[@]}"
  "${JDK_PACKAGES[@]}"
  "${ERLANG_PACKAGES[@]}"
  "${RABBIT_PACKAGES[@]}"
)

# 从 Packages.gz 写出未压缩的 Packages，权限 644。
# relativize 为 1 时，把 Filename 收成 ./文件名，并写回 Packages.gz。
# apt 的 file: 源会把仓库 URI 和 Filename 直接拼接。Filename 若是绝对路径，
# 取包路径会变成「仓库目录 + 绝对路径」，报 File not found。
# 相对路径 ./xxx.deb 时，apt 把 deb 复制到 /var/cache/apt/archives/，dpkg 拿到绝对路径。
# apt 优先读 Packages.gz，所以两份索引都要改。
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
