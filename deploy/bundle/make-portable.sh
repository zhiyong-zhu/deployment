#!/usr/bin/env bash
# 生成单文件便携安装器 cict-installer.run：
# 把 Docker 部署文件、运维控制台和直装引擎内嵌进一个自解压脚本。
# 不带 JAR/前端也能装本机选中的环境；组件用 --profiles（写入 COMPOSE_PROFILES）拆开。
# 离线部署仍使用 build-bundle.sh 产出的完整离线包，镜像体积不适合内嵌。
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEPLOY_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
OUT_DIR="$SCRIPT_DIR/dist"
OUT="$OUT_DIR/cict-installer.run"

mkdir -p "$OUT_DIR"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT

# 控制台版本标识：CI 用环境变量注入（tag 名），本地回退 git describe / 时间戳。
# 写入暂存目录的 gui/VERSION 随包发布；运维台据此显示版本与检查更新。
CONSOLE_VERSION="${CICT_CONSOLE_VERSION:-$(git -C "$DEPLOY_DIR" describe --tags --always 2>/dev/null || true)}"
[[ -n "$CONSOLE_VERSION" ]] || CONSOLE_VERSION="dev-$(date +%Y%m%d%H%M)"
mkdir -p "$STAGE/gui"
printf '%s\n' "$CONSOLE_VERSION" > "$STAGE/gui/VERSION"

# 按清单打包，避免把部署机的 .env、令牌、构建目录和测试文件装进安装器。
mkdir -p "$STAGE/gui/installer/offline"
cp "$DEPLOY_DIR/../installer/installer_engine.py" "$STAGE/gui/installer/"
cp "$DEPLOY_DIR/../installer/offline/"{build-offline.sh,install-offline.sh,packages.sh,README.md} "$STAGE/gui/installer/offline/"
payload=(
  .env.example docker-compose.yml bundle/install.sh cict/Dockerfile cict/application.properties
  nginx/nginx.conf nginx/conf.d/cict.conf mariadb/server.cnf
  gui/deploy-gui.py gui/remote_install.py gui/remote-scripts/run-online-direct.py
  gui/remote-scripts/{direct-profiles,install-offline-2204,install-offline-2404}.sh
)
if [[ -d "$DEPLOY_DIR/db/init" ]]; then payload+=(db/init); fi
COPYFILE_DISABLE=1 tar -czf "$STAGE/payload.tar.gz" -C "$DEPLOY_DIR" "${payload[@]}" \
  -C "$STAGE" gui/VERSION gui/installer

# 头部先以占位符渲染，统计行数后回填（只改内容不改行数，tail -n 偏移恒准）。
# 提取用 tail -n 而非 awk/sed：二进制负载必须按字节切分，文本工具在部分 locale 下会损坏字节。
HEADER="$STAGE/header.sh"
cat > "$HEADER" <<'HDR'
#!/usr/bin/env bash
# CICT 便携安装器（单文件自解压，内嵌全部部署文件与安装脚本）
#
# 默认   : sudo ./cict-installer.run
#          先安装/更新常驻运维控制台（cict-ops systemd 服务），随后按输出提示
#          在浏览器里完成部署与日常运维（http://127.0.0.1:8788/?token=...）
# 只装环境 : sudo ./cict-installer.run --online
#            不需要 JAR / 前端 zip。启动依赖和 Nginx 示例页，暂不启动后端。
# 拆分   : sudo ./cict-installer.run --online --profiles mariadb,rustfs
#            可选 mariadb、rustfs、rabbitmq、app。app = Redis + 后端 + Nginx。
#            不含 app 时不部署后端。含 app 但没给 JAR 时启动 Redis 和 Nginx。
# 一次装完: sudo ./cict-installer.run --online --app-jar <jar> --frontend <zip或目录> --tag <唯一版本号>
# 兼容   : sudo ./cict-installer.run --gui   （无 systemd 时的一次性向导模式）
# 其余参数与 deploy/bundle/install.sh 完全一致（--help 查看）
# 离线部署请使用 build-bundle.sh 产出的完整离线安装包（含镜像与 Engine 离线包）。
set -euo pipefail
PAYLOAD_START=__HCOUNT__
EXTRACT_DIR="$(mktemp -d)"
trap 'rm -rf "$EXTRACT_DIR"' EXIT
tail -n +"$((PAYLOAD_START + 1))" "$0" | tar -xzf - -C "$EXTRACT_DIR"
if [[ $# -eq 0 ]]; then
  echo "正在安装/更新运维控制台（cict-ops），应用部署稍后在浏览器中完成 ..."
  echo "当前用户: $(id -un)（需要 sudo/root 运行）"
  bash "$EXTRACT_DIR/bundle/install.sh" --online --console-only
  exit $?
fi
if [[ "${1:-}" = "--gui" ]]; then
  echo "（兼容模式）启动一次性 Web 向导: http://127.0.0.1:8788"
  echo "远程操作先建隧道: ssh -L 8788:127.0.0.1:8788 <用户>@<服务器IP>"
  echo "当前用户: $(id -un)（执行安装需要 sudo 启动本程序）"
  ( sleep 1
    xdg-open http://127.0.0.1:8788 >/dev/null 2>&1 \
      || open http://127.0.0.1:8788 >/dev/null 2>&1 \
      || true ) &
  python3 "$EXTRACT_DIR/gui/deploy-gui.py"
  GUI_STATUS=$?
  # 向导退出后的自动交接：安装期间 8788 被本向导占用，install.sh 装好的常驻控制台
  # cict-ops 当时无法启动——现在端口已释放，若服务已安装但未运行则自动拉起
  if command -v systemctl >/dev/null 2>&1 \
     && systemctl list-unit-files 2>/dev/null | grep -q '^cict-ops'; then
    if ! systemctl is-active --quiet cict-ops; then
      echo "检测到常驻控制台 cict-ops 未运行，自动接管端口 8788 ..."
      if systemctl start cict-ops; then
        echo "已启动 cict-ops。访问地址见安装完成输出，或: grep SERVER_TOKEN /data/app/cict-ops/gui/console.env"
      else
        echo "自动启动 cict-ops 失败，请手工执行: sudo systemctl start cict-ops"
      fi
    fi
  fi
  exit $GUI_STATUS
fi
exec bash "$EXTRACT_DIR/bundle/install.sh" "$@"
HDR

HEADER_LINES="$(wc -l < "$HEADER" | tr -d ' ')"
sed -i '' "s/__HCOUNT__/$HEADER_LINES/" "$HEADER" 2>/dev/null || sed -i "s/__HCOUNT__/$HEADER_LINES/" "$HEADER"

cat "$HEADER" "$STAGE/payload.tar.gz" > "$OUT"
chmod 0755 "$OUT"
(cd "$OUT_DIR" && sha256sum "$(basename "$OUT")" > "$(basename "$OUT")".sha256)

echo "便携安装器已生成: $OUT ($(du -h "$OUT" | cut -f1))"
ls -lh "$OUT" "$OUT.sha256"
