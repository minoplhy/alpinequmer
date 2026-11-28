#!/bin/sh
# Turn a fresh Alpine root into the alpinequmer SDK base. Runs as root, either on a
# booted cloud image (AQ_MODE=cloud) or chrooted into a fresh install (AQ_MODE=chroot).
# Usage: sdk-setup.sh http://10.0.2.2:PORT
set -eu
SRV="$1"
fetch() { wget -q -O "$2" "$SRV/$1"; }
say() { echo "aq: $*"; wget -q -O /dev/null --post-data="$*" "$SRV/status" 2>/dev/null || true; }

date -s "@$(wget -q -O- "$SRV/time")" >/dev/null 2>&1 || true
fetch aq.env /tmp/aq.env
# shellcheck source=/dev/null
. /tmp/aq.env   # AQ_MODE AQ_ARCH AQ_FLAVOR AQ_CONSOLE AQ_PACKAGER AQ_KEYNAME

say "stage repositories"
fetch repositories /etc/apk/repositories
apk update

say "stage upgrade"
apk upgrade -a

say "stage packages (core)"
fetch packages-core /tmp/aq-core
# shellcheck disable=SC2046
apk add $(cat /tmp/aq-core)

say "stage packages (optional)"
fetch packages-optional /tmp/aq-optional
# shellcheck disable=SC2013  # one package name per word
for p in $(cat /tmp/aq-optional); do
	if apk add -q "$p" >/dev/null 2>&1; then echo "  + $p"; else echo "  - $p (not available on $AQ_ARCH)"; fi
done

say "stage user"
# Cloud images ship a default 'alpine' user on uid 1000; dev takes that uid.
if id alpine >/dev/null 2>&1 && [ "$(id -u alpine)" = 1000 ]; then deluser --remove-home alpine || true; fi
id dev >/dev/null 2>&1 || adduser -D -u 1000 -s /bin/bash -g "alpinequmer dev" dev
addgroup dev abuild
addgroup dev wheel
echo dev:dev | chpasswd
mkdir -p /etc/doas.d /etc/sudoers.d
echo "permit nopass :wheel" > /etc/doas.d/aq.conf
echo "%wheel ALL=(ALL) NOPASSWD: ALL" > /etc/sudoers.d/aq
chmod 440 /etc/sudoers.d/aq

install -d -m 700 -o dev -g dev /home/dev/.ssh
fetch authorized_keys /home/dev/.ssh/authorized_keys
chown dev:dev /home/dev/.ssh/authorized_keys
chmod 600 /home/dev/.ssh/authorized_keys
mkdir -p /etc/ssh/sshd_config.d
printf 'PasswordAuthentication no\nUseDNS no\n' > /etc/ssh/sshd_config.d/aq.conf
grep -q '^Include /etc/ssh/sshd_config.d' /etc/ssh/sshd_config ||
	sed -i '1i Include /etc/ssh/sshd_config.d/*.conf' /etc/ssh/sshd_config

say "stage abuild key"
install -d -o dev -g dev /home/dev/.abuild
fetch abuild.rsa "/home/dev/.abuild/$AQ_KEYNAME"
fetch abuild.rsa.pub "/home/dev/.abuild/$AQ_KEYNAME.pub"
cp "/home/dev/.abuild/$AQ_KEYNAME.pub" /etc/apk/keys/
chmod 600 "/home/dev/.abuild/$AQ_KEYNAME"
cat > /home/dev/.abuild/abuild.conf <<EOF
PACKAGER="$AQ_PACKAGER"
MAINTAINER="\$PACKAGER"
PACKAGER_PRIVKEY="/home/dev/.abuild/$AQ_KEYNAME"
REPODEST="\${REPODEST:-/home/dev/packages}"
SRCDEST="/home/dev/distfiles"
export JOBS=\$(nproc)
export MAKEFLAGS=-j\$JOBS
export CCACHE_DIR=/home/dev/.ccache
# aq build --debug: keep symbols and split -dbg subpackages
if [ -n "\${AQ_DEBUG:-}" ]; then
	export DEFAULT_DBG=YesPlease
	export CFLAGS="\$CFLAGS -g -O1"
	export CXXFLAGS="\$CXXFLAGS -g -O1"
fi
EOF
for d in packages distfiles .ccache aports files build incoming .cache; do
	install -d -o dev -g dev "/home/dev/$d"
done
chown -R dev:dev /home/dev/.abuild

say "stage system"
if ! grep -q eth0 /etc/network/interfaces 2>/dev/null; then
	printf 'auto lo\niface lo inet loopback\n\nauto eth0\niface eth0 inet dhcp\n' > /etc/network/interfaces
fi
printf '9p\n9pnet_virtio\n' >> /etc/modules
if ! grep -q "^$AQ_CONSOLE::" /etc/inittab; then
	echo "$AQ_CONSOLE::respawn:/sbin/getty -L 115200 $AQ_CONSOLE vt100" >> /etc/inittab
fi
grep -qx "$AQ_CONSOLE" /etc/securetty 2>/dev/null || echo "$AQ_CONSOLE" >> /etc/securetty

if [ "$AQ_MODE" = chroot ]; then
	echo aqbase > /etc/hostname
	for s in devfs dmesg mdev hwdrivers; do rc-update add $s sysinit; done
	for s in modules sysctl hostname bootmisc syslog; do rc-update add $s boot; done
	case "$AQ_ARCH" in x86|x86_64) rc-update add hwclock boot ;; *) rc-update add swclock boot ;; esac
	for s in mount-ro killprocs savecache; do rc-update add $s shutdown; done
	# The kernel is booted from the host copy, so pin it: upgrading it in the guest
	# would leave the running kernel without matching modules.
	kv=$(awk -v p="linux-$AQ_FLAVOR" '$0=="P:"p{f=1;next} f&&/^V:/{print substr($0,3);exit}' /lib/apk/db/installed)
	[ -n "$kv" ] && apk add "linux-$AQ_FLAVOR=$kv"
fi
rc-update add networking boot
rc-update add sshd default
rc-update add local default

if fetch provision.sh /tmp/aq-provision.sh 2>/dev/null; then
	say "stage provision (user script)"
	chmod 755 /tmp/aq-provision.sh
	su -l dev -c "sh /tmp/aq-provision.sh"
fi

say "stage cleanup"
rm -rf /var/cache/apk/*
rm -f /etc/ssh/ssh_host_* /etc/machine-id
if [ "$AQ_MODE" = cloud ]; then
	touch /etc/cloud/cloud-init.disabled
	cloud-init clean --logs >/dev/null 2>&1 || true
fi
sync
say "stage setup complete"
