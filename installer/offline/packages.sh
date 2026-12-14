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
