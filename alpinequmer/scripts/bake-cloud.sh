#!/bin/sh
# Bake wrapper for official cloud images (run by cloud-init runcmd).
SRV="$1"
exec > /dev/console 2>&1
if wget -q -O /tmp/aq-sdk-setup.sh "$SRV/sdk-setup.sh" && sh /tmp/aq-sdk-setup.sh "$SRV"; then
	r=ok
else
	r=fail
fi
wget -q -O /dev/null --post-data="$r" "$SRV/done" || true
sync
poweroff
