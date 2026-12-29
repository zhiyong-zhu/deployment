#!/usr/bin/env bash
# Ubuntu 回归测试。用本地 HTTP 仓库制包，只在无网络的临时容器里安装测试 deb。
set -euo pipefail
script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
work="$(mktemp -d)"
cleanup() {
  if [[ -n "${server:-}" ]]; then kill "$server" 2>/dev/null || true; fi
  rm -rf "$work"
}
trap cleanup EXIT
cd "$work"
mkdir -p repo pkg/DEBIAN lists/partial cache stub web

# 5 个入口包、40 个依赖和 1 个可选包。制包机可以已装 Docker。
for name in docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin \
            docker-ce-rootless-extras test-dep-{01..40}; do
  cat > pkg/DEBIAN/control <<EOF
Package: $name
Version: 1.0
Architecture: all
Maintainer: Test <test@example.org>
Description: Offline APT test
EOF
  if [[ "$name" == docker-ce ]]; then
    printf 'Depends: %s\nRecommends: docker-ce-rootless-extras\n' \
      "$(printf '%s\n' test-dep-{01..40} | paste -sd, -)" >> pkg/DEBIAN/control
  fi
  dpkg-deb --build --root-owner-group pkg "repo/$name.deb" >/dev/null
done
(cd repo && dpkg-scanpackages . > Packages)
python3 - <<'PY' &
import functools, http.server, pathlib
class Handler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass
handler = functools.partial(Handler, directory="repo")
with http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
    pathlib.Path("port").write_text(str(server.server_port))
    server.serve_forever()
PY
server=$!
for _ in {1..50}; do [[ -s port ]] && break; sleep 0.1; done
echo "deb [trusted=yes] http://127.0.0.1:$(cat port) ./" > sources.list
cat > apt.conf <<EOF
Dir::Etc::sourcelist "$work/sources.list";
Dir::Etc::sourceparts "-";
Dir::State::lists "$work/lists";
Dir::Cache "$work/cache";
EOF
APT_CONFIG="$work/apt.conf" apt-get update -qq

# 只替代应用镜像操作，制包、APT、校验与解包都走真实流程。
cat > stub/docker <<'EOF'
#!/bin/bash
if [[ "$1" == save ]]; then printf '%s\n' "$4" > "$3"; fi
EOF
chmod +x stub/docker
touch app.jar web/index.html
build() {
  PATH="$work/stub:$PATH" APT_CONFIG="$work/apt.conf" bash "$script_dir/build-bundle.sh" \
    --app-jar app.jar --frontend web --out dist "$@"
}
build --tag test
(cd dist && sha256sum -c ./*.sha256)
tar -xzf dist/cict-offline-bundle-test.tar.gz
bundle="$work/cict-offline-bundle"
(cd "$bundle" && sha256sum -c manifest.sha256 --quiet)
(
  cd "$bundle/docker-offline"
  gzip -dc Packages.gz | cmp - Packages
  [[ "$(grep -c '^Package: ' Packages)" == 45 ]]
  if grep -qx 'Package: docker-ce-rootless-extras' Packages; then exit 1; fi
)

for format in current legacy; do
  docker run --rm -i --network none -v "$bundle:/bundle:ro" "${TEST_UBUNTU_IMAGE:-ubuntu:24.04}" \
    bash -es -- "$format" <<'CONTAINER'
set -uo pipefail
cp -a /bundle/docker-offline "/root/test repo"
cd "/root/test repo"
if [[ "$1" == legacy ]]; then
  rm Packages
  sha256sum ./*.deb Packages.gz > docker-packages.sha256
fi
sha256sum /etc/apt/sources.list.d/* > /tmp/before
bash /bundle/docker-offline.sh install .
dpkg-query -W -f='${Status}\n' 'test-dep-*' docker-ce docker-ce-cli containerd.io \
  docker-buildx-plugin docker-compose-plugin | grep -cx 'install ok installed' | grep -qx 45
sha256sum /etc/apt/sources.list.d/* | cmp /tmp/before -
sha256sum -c docker-packages.sha256 --quiet
echo broken >> Packages.gz
if bash /bundle/docker-offline.sh install . > /tmp/log 2>&1; then exit 1; fi
grep -q 'Docker 离线包校验失败' /tmp/log
CONTAINER
done

build --tag skip --skip-engine
tar -tzf dist/cict-offline-bundle-skip.tar.gz > files
if grep -q '/docker-offline' files; then exit 1; fi
if build --tag conflict --env-only; then exit 1; fi
PATH="$work/stub:$PATH" APT_CONFIG="$work/apt.conf" bash "$script_dir/build-bundle.sh" \
  --env-only --tag environment --out dist
mkdir environment
tar -xzf dist/cict-offline-bundle-environment.tar.gz -C environment
(
  cd environment/cict-offline-bundle
  sha256sum -c manifest.sha256 --quiet
  grep -qx env-only bundle-mode
  grep -qx 'CICT_IMAGE_TAG=__CICT_IMAGE_TAG__' project/.env.example
  [[ ! -e project/cict/app.jar && ! -e project/nginx/html && ! -e images/cict-backend.tar ]]
  [[ "$(wc -l < images/images.sha256)" == 6 ]]
  for image in mariadb:11.4 redis:7.4.10 rabbitmq:4.3.4-management nginx:1.28.3 \
               eclipse-temurin:17-jre-jammy rustfs/rustfs:1.0.0-rc.2; do
    grep -Fxq "$image" images/base-images.txt
    grep -Fxq "$image" "images/${image//[\/:]/_}.tar"
  done
)
mv web/index.html web/keep
if build --tag invalid --skip-engine; then exit 1; fi
test -f web/keep
echo 'Docker 离线制包与断网安装回归测试通过'
