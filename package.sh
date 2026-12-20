#!/bin/bash
# 构建 LitheZones 的 amd64 deb（dpkg-deb 方式，与 LitheScape 的 package.sh 统一）。
#
# 版本号单一来源：packaging/control 的 Version 字段。
#   注意分窗的历史版本字符串是 0.7.04 这种带前导零的格式，与 Cargo.toml 的
#   0.7.4 不同，历史 deb 命名一律以 control 为准，所以这里不能照搬壁纸从
#   Cargo.toml 读版本。
#
# 产物存放约定（与 LitheScape 统一）：
#   发布仓库保持「纯源码、零产物」；.deb 一律输出到开发目录 ../dde-layout-rs/。
#   需要传参指定其它输出目录时：./package.sh [输出目录]
#
#   本脚本是唯一一份，发布仓库与开发目录共用（开发目录用转发脚本调用），
#   避免两份副本漂移。源码与编译产物位置自动探测，从哪个目录调用都能工作。
#   暂存树用 mktemp 建在 .build-tmp/ 下，打完（含中途失败）即删，仓库不落产物。
set -e
HERE="$(cd "$(dirname "$0")" && pwd)"

REPO_ROOT="$HERE"
DEV_ROOT="$(dirname "$HERE")/dde-layout-rs"

# 源码根与二进制探测：可能分别在发布仓库或开发目录，取 mtime 最新的那份二进制，
# 避免把旧二进制打进新版本。
SRC_ROOT=""
BINARY=""
BINARY_MTIME=0
for cand in "$REPO_ROOT" "$DEV_ROOT"; do
    [ -f "$cand/packaging/control" ] || continue
    [ -z "$SRC_ROOT" ] && SRC_ROOT="$cand"
    if [ -f "$cand/target/release/lithezones" ]; then
        mtime=$(stat -c %Y "$cand/target/release/lithezones" 2>/dev/null || echo 0)
        if [ "$mtime" -gt "$BINARY_MTIME" ]; then
            BINARY_MTIME="$mtime"
            BINARY="$cand/target/release/lithezones"
        fi
    fi
done
[ -n "$SRC_ROOT" ] || { echo "找不到源码根目录（packaging/control）"; exit 1; }
[ -n "$BINARY" ] || { echo "找不到编译产物，请先运行 cargo build --release"; exit 1; }
echo "==> 源码根: $SRC_ROOT"
echo "==> 使用编译产物: $BINARY ($(date -d "@$BINARY_MTIME" '+%F %T'))"
cd "$SRC_ROOT"

VERSION=$(awk -F: '/^Version:/ {gsub(/^[ \t]+|[ \t]+$/, "", $2); print $2; exit}' packaging/control)
[ -n "$VERSION" ] || { echo "无法从 packaging/control 读取版本号"; exit 1; }
echo "==> 打包版本: $VERSION"

# 临时暂存树：打完即删，不在仓库/开发目录留下资源副本。
TMP_BASE="$SRC_ROOT/.build-tmp"
mkdir -p "$TMP_BASE"
WORK=$(mktemp -d -p "$TMP_BASE" "package-${VERSION}-XXXXXX")
cleanup() { [ -d "$WORK" ] && /usr/bin/rm -rf "$WORK"; }
trap cleanup EXIT

DATA="$WORK/data"
CTRL="$WORK/ctrl"
mkdir -p "$DATA" "$CTRL"

# ---------------- data ----------------
install -D -m 755 "$BINARY" "$DATA/usr/bin/lithezones"
install -D -m 644 packaging/lithezones.desktop "$DATA/usr/share/applications/lithezones.desktop"
install -D -m 644 packaging/copyright "$DATA/usr/share/doc/lithezones/copyright"
# changelog 需 gzip 成 changelog.Debian.gz（gzip -n 令 mtime=0，与旧打包脚本一致）。
mkdir -p "$DATA/usr/share/doc/lithezones"
gzip -n -9 -c packaging/changelog > "$DATA/usr/share/doc/lithezones/changelog.Debian.gz"
chmod 644 "$DATA/usr/share/doc/lithezones/changelog.Debian.gz"

# 托盘状态图标：hicolor 9 个尺寸 × 深浅两色
for size in 14 16 22 24 32 48 64 96 128; do
    for theme in dark light; do
        install -D -m 644 "assets/argb/status-${theme}-${size}.png" \
            "$DATA/usr/share/icons/hicolor/${size}x${size}/apps/dde-layout-status-${theme}.png"
    done
done
# 应用图标：hicolor + bloom 各 7 个尺寸（deepin V25 默认 bloom 主题，必须同时装）
for size in 16 24 32 48 64 96 128; do
    install -D -m 644 "assets/app-icons/lithezones-${size}.png" \
        "$DATA/usr/share/icons/hicolor/${size}x${size}/apps/lithezones.png"
    install -D -m 644 "assets/app-icons/lithezones-${size}.png" \
        "$DATA/usr/share/icons/bloom/apps/${size}/lithezones.png"
done
# 可缩放图标
for name in dde-layout-status-dark.svg dde-layout-status-light.svg lithezones.svg; do
    install -D -m 644 "assets/$name" "$DATA/usr/share/icons/hicolor/scalable/apps/$name"
done

# 面板程序与 vendor 依赖（Pillow 为 cp312 ABI）
install -D -m 644 share/panel.py "$DATA/usr/share/lithezones/panel.py"
install -D -m 644 share/lithezones-panel.png "$DATA/usr/share/lithezones/lithezones-panel.png"
mkdir -p "$DATA/usr/share/lithezones/vendor"
# 受限环境会拦截 utime 系统调用，cp -a 保留时间戳会失败（vendor 100+ 文件必踩），
# 用 --no-preserve=timestamps 只复制内容，权限随后统一 chmod。
cp -R --no-preserve=timestamps share/vendor/. "$DATA/usr/share/lithezones/vendor/"
find "$DATA/usr/share/lithezones/vendor" -type f -exec chmod 644 {} +

# ---------------- control ----------------
install -D -m 644 packaging/control "$CTRL/DEBIAN/control"
# 同步版本号（control 是版本源，这里仅防止手工改动漂移）
sed -i "s/^Version:.*/Version: $VERSION/" "$CTRL/DEBIAN/control"
install -D -m 755 packaging/postinst "$CTRL/DEBIAN/postinst"
[ -f packaging/prerm ] && install -D -m 755 packaging/prerm "$CTRL/DEBIAN/prerm"

# 合并成一棵 deb 树后交给 dpkg-deb
ROOT_TREE="$WORK/root"
mkdir -p "$ROOT_TREE"
cp -R --no-preserve=timestamps "$DATA/." "$ROOT_TREE/"
cp -R --no-preserve=timestamps "$CTRL/." "$ROOT_TREE/"

OUT_DIR="${1:-$DEV_ROOT}"
mkdir -p "$OUT_DIR"
OUT_DIR="$(cd "$OUT_DIR" && pwd)"
DEB="$OUT_DIR/lithezones_${VERSION}_amd64.deb"
# -Zgzip：与本项目的历史 deb 一致（1.22 默认改成 xz，deepin 老安装器兼容性差）。
dpkg-deb --build -Zgzip --root-owner-group "$ROOT_TREE" "$DEB"
echo "==> 已生成 $DEB"
dpkg-deb -I "$DEB"

# SHA256 校验文件（更新器校验用），与 deb 同目录、同文件名加 .sha256 后缀。
(cd "$OUT_DIR" && sha256sum "lithezones_${VERSION}_amd64.deb" > "lithezones_${VERSION}_amd64.deb.sha256")
echo "==> 已生成 $DEB.sha256"
