#!/usr/bin/env bash
# 构建及使用 Docker Engine 的平面 APT 仓库。构建端和安装端共用包清单及依赖策略。
set -euo pipefail

die() { echo "[docker-offline] $*" >&2; exit 1; }
[[ $# -eq 2 && ( "$1" == build || "$1" == install ) ]] \
  || die "用法: docker-offline.sh build|install <docker-offline 目录>"
mode="$1"
if [[ "$mode" == build ]]; then
  mkdir -p "$2"
  [[ -z "$(find "$2" -mindepth 1 -maxdepth 1 -print -quit)" ]] || die "请指定空的制包目录，避免混入旧版本 deb"
fi
cd "$2" || die "找不到 Docker 离线仓库: $2"
umask 022
work="$(mktemp -d /tmp/cict-docker-apt.XXXXXX)"
trap 'rm -rf "$work"' EXIT
chmod 0711 "$work"  # 让 _apt 可以进入索引和下载目录，保留 APT 自带的权限隔离。
packages=(docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin)
deps=(--no-install-recommends --no-install-suggests)
cache=(-o "Dir::Cache=$work/cache" -o "Dir::Cache::archives=$work/cache/archives")
mkdir -p "$work/cache/archives/partial" "$work/lists/partial" "$work/repo"

if [[ "$mode" == build ]]; then
  # 让 APT 自己处理虚拟包、替代依赖和版本约束。空状态文件避免漏掉制包机已安装的包。
  : > "$work/status"
  build_opts=(-o "Dir::State::status=$work/status" -o Debug::NoLocking=1)
  echo "[docker-offline] 下载 Docker Engine 及必要依赖..."
  apt-get "${cache[@]}" "${build_opts[@]}" "${deps[@]}" --download-only -y install "${packages[@]}" \
    || die "下载失败，请检查 Ubuntu 和 Docker 软件源及索引，执行 apt-get update 后重试"
  compgen -G "$work/cache/archives/*.deb" >/dev/null || die "APT 未下载到 deb 文件"
  mv "$work/cache/archives/"*.deb .
  dpkg-scanpackages . > Packages
  gzip -9c Packages > Packages.gz
  sha256sum ./*.deb Packages Packages.gz > docker-packages.sha256
else
  [[ "$(id -u)" -eq 0 ]] || die "安装 Docker Engine 需要 root 权限"
  sha256sum -c docker-packages.sha256 --quiet || die "Docker 离线包校验失败"
fi

# 老包只有 Packages.gz。只在临时目录中解压，不改原包，也不写 /etc/apt。
gzip -dc Packages.gz > "$work/repo/Packages"
[[ -s "$work/repo/Packages" ]] || die "Docker 离线索引为空"
if [[ "$mode" == install ]]; then
  # 原包可能解压在 /root 或私有家目录中。仅开放临时副本，不改原目录权限。
  cp --reflink=auto ./*.deb "$work/repo/"
  chmod 0644 "$work/repo/"*.deb
fi
printf 'deb [trusted=yes] file:%s/repo ./\n' "$work" > "$work/sources.list"
offline_opts=(
  "${cache[@]}"
  -o "Dir::Etc::sourcelist=$work/sources.list"
  -o Dir::Etc::sourceparts=-
  -o "Dir::State::lists=$work/lists"
  -o Acquire::Languages=none
  -o APT::Update::Error-Mode=any
)
if [[ "$mode" == build ]]; then
  offline_opts+=("${build_opts[@]}")
fi
apt-get "${offline_opts[@]}" update -qq
if [[ "$mode" == build ]]; then
  apt-get "${offline_opts[@]}" "${deps[@]}" --simulate install "${packages[@]}" >/dev/null \
    || die "仅使用包内仓库无法解析 Docker Engine 的全部依赖"
  echo "[docker-offline] 已验证离线仓库，共 $(grep -c '^Package: ' Packages) 个包"
else
  # 允许 APT 从唯一的 file: 源取本地 deb，不能使用 --no-download。
  DEBIAN_FRONTEND=noninteractive apt-get "${offline_opts[@]}" "${deps[@]}" install -y "${packages[@]}"
fi
