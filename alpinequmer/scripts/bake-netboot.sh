#!/bin/sh
# Bake wrapper for arches without a cloud image. Runs from /etc/local.d in a diskless
# netboot system: installs Alpine onto /dev/vda (whole-disk ext4, no bootloader),
# runs sdk-setup.sh in a chroot and uploads the installed kernel + initramfs to the host.
SRV="@SRV@"
exec > /dev/console 2>&1
say() { echo "aq: $*"; wget -q -O /dev/null --post-data="$*" "$SRV/status" 2>/dev/null || true; }

run() {
	set -eux
	date -s "@$(wget -q -O- "$SRV/time")" || true
	wget -q -O /tmp/aq.env "$SRV/aq.env"
	# shellcheck source=/dev/null
	. /tmp/aq.env
	say "stage disk"
	apk add e2fsprogs
	mkfs.ext4 -q -F -L aqroot /dev/vda
	mkdir -p /mnt
	mount -t ext4 /dev/vda /mnt
	mkdir -p /mnt/etc/apk
	cp -a /etc/apk/keys /mnt/etc/apk/
	wget -q -O /mnt/etc/apk/repositories "$SRV/repositories"
	say "stage base system"
	apk --root /mnt --initdb -U add alpine-base
	mount --bind /dev /mnt/dev
	mount -t proc none /mnt/proc
	mount -t sysfs none /mnt/sys
	cp /etc/resolv.conf /mnt/etc/resolv.conf
	echo "/dev/vda / ext4 rw,relatime 0 1" > /mnt/etc/fstab
	say "stage kernel"
	# VMs need no firmware blobs and only a small initramfs
	mkdir -p /mnt/etc/mkinitfs
	echo 'features="base ext4 virtio"' > /mnt/etc/mkinitfs/mkinitfs.conf
	apk --root /mnt add "linux-$AQ_FLAVOR" linux-firmware-none e2fsprogs
	wget -q -O /mnt/tmp/sdk-setup.sh "$SRV/sdk-setup.sh"
	chroot /mnt /bin/sh /tmp/sdk-setup.sh "$SRV"
	say "stage upload kernel"
	# busybox wget posts files as C strings (stops at NUL), so send base64
	for f in vmlinuz initramfs; do
		base64 "/mnt/boot/$f-$AQ_FLAVOR" > "/tmp/$f.b64"
		wget -q -O /dev/null --post-file="/tmp/$f.b64" "$SRV/upload/$f.b64"
		rm -f "/tmp/$f.b64"
	done
	umount /mnt/sys /mnt/proc /mnt/dev
	umount /mnt
}

if (run); then r=ok; else r=fail; fi
wget -q -O /dev/null --post-data="$r" "$SRV/done" || true
sync
poweroff
