#!/bin/sh
# aq-build: build an APKBUILD directory on local disk and publish into ~/packages.
#
#   aq-build [--debug] [--checksum] [--repo NAME] DIR [-- ABUILD_ARGS...]
#   aq-build --repos       refresh /etc/apk/repositories with every local repo
#
# ~/packages is usually the host's shared/packages (9p), so results land on the host
# under packages/<repo>/<arch>/. Publishing is serialised per repo+arch with a mkdir
# lock, so several VMs can share the directory safely.
set -eu
ARCH=$(apk --print-arch)
PKGROOT=/home/dev/packages
LOCALREPO=/home/dev/.cache/aq-repo

update_repos() {
	tmp=$(mktemp)
	awk '/^# aq-local-begin/{s=1} !s{print} /^# aq-local-end/{s=0}' /etc/apk/repositories > "$tmp"
	{
		echo "# aq-local-begin"
		for d in "$PKGROOT"/*/; do
			r=${d%/}
			[ -f "$r/$ARCH/APKINDEX.tar.gz" ] && echo "$r"
		done
		echo "# aq-local-end"
		cat "$tmp"
	} | doas tee /etc/apk/repositories >/dev/null
	rm -f "$tmp"
}

if [ "${1:-}" = "--repos" ]; then
	update_repos
	exit 0
fi

DEBUG="" CHECKSUM="" REPO=""
while [ $# -gt 0 ]; do
	case "$1" in
	--debug) DEBUG=1 ;;
	--checksum) CHECKSUM=1 ;;
	--repo) REPO="$2"; shift ;;
	--) shift; break ;;
	-*) echo "aq-build: unknown option $1" >&2; exit 2 ;;
	*) if [ -z "${SRC:-}" ]; then SRC="$1"; else break; fi ;;
	esac
	shift
done
[ -n "${SRC:-}" ] || { echo "usage: aq-build [--debug] [--checksum] [--repo R] DIR [-- abuild args]" >&2; exit 2; }
[ "${1:-}" = "--" ] && shift
SRC=$(realpath "$SRC")
[ -f "$SRC/APKBUILD" ] || { echo "aq-build: no APKBUILD in $SRC" >&2; exit 1; }
pkg=$(basename "$SRC")
[ -n "$REPO" ] || REPO=$(basename "$(dirname "$SRC")")

W="/home/dev/build/$REPO/$pkg"
mkdir -p "$W"
rsync -a --delete --exclude=/src --exclude=/pkg "$SRC/" "$W/"
cd "$W"

rm -rf "${LOCALREPO:?}/$REPO"
export REPODEST="$LOCALREPO"
[ -n "$DEBUG" ] && export AQ_DEBUG=1
if [ -n "$CHECKSUM" ]; then
	abuild checksum
	cp APKBUILD "$SRC/APKBUILD"   # write updated checksums back to the source
fi
echo ">>> aq-build: $REPO/$pkg for $ARCH (in $W)"
doas apk update -q >/dev/null 2>&1 || echo ">>> aq-build: apk update failed" >&2
# shellcheck disable=SC2086  # AQ_ABUILD_FLAGS is a word list (-F inside an `aq box`)
abuild ${AQ_ABUILD_FLAGS:-} -r "$@"

built="$LOCALREPO/$REPO/$ARCH"
ls "$built"/*.apk >/dev/null 2>&1 || { echo "aq-build: no packages produced" >&2; exit 1; }

dest="$PKGROOT/$REPO/$ARCH"
mkdir -p "$dest"
lock="$PKGROOT/$REPO/.lock-$ARCH"
n=0
until mkdir "$lock" 2>/dev/null; do
	n=$((n + 1))
	[ $n -eq 1 ] && echo ">>> waiting for publish lock $lock"
	[ $n -gt 600 ] && { echo "aq-build: lock timeout (remove $lock if stale)" >&2; exit 1; }
	sleep 1
done
trap 'rmdir "$lock" 2>/dev/null || true' EXIT INT TERM
cp "$built"/*.apk "$dest/"
cd "$dest"
apk index --quiet --no-warnings -o APKINDEX.tar.gz.new --rewrite-arch "$ARCH" \
	--description "alpinequmer $REPO" ./*.apk
abuild-sign -q APKINDEX.tar.gz.new
mv -f APKINDEX.tar.gz.new APKINDEX.tar.gz
rmdir "$lock"
trap - EXIT INT TERM

update_repos
doas apk update -q >/dev/null 2>&1 || true
echo ">>> aq-build: published to $dest:"
for f in "$built"/*.apk; do echo "    $(basename "$f")"; done
