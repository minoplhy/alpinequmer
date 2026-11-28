# aq-sync: per-start guest configuration, piped to `doas sh -s` over ssh.
# aq prepends: AQ_HOSTNAME AQ_MOUNTS AQ_LAN_IP AQ_LAN_IF and installs /usr/local/bin/aq-build.
set -eu
: "${AQ_LAN_IF:=eth1}"

# --- repair files a hard power-off left padded with NUL bytes (ext4 delayed
# allocation); busybox mount can't parse such an fstab, so no shares would mount
for f in /etc/fstab /etc/hosts /etc/network/interfaces /etc/apk/repositories; do
	if [ -f "$f" ] && [ "$(tr -cd '\000' < "$f" | wc -c)" -gt 0 ]; then
		tr -d '\000' < "$f" > /tmp/aq-clean && cat /tmp/aq-clean > "$f"
		rm -f /tmp/aq-clean
		echo "aq-sync: repaired NUL bytes in $f" >&2
	fi
done

# --- clock (several emulated arches have no RTC driver at boot)
date -s "@$AQ_EPOCH" >/dev/null 2>&1 || true

# --- hostname
if [ "$(cat /etc/hostname 2>/dev/null)" != "$AQ_HOSTNAME" ]; then
	echo "$AQ_HOSTNAME" > /etc/hostname
	hostname "$AQ_HOSTNAME"
fi
sed -i '/# aq-host$/d' /etc/hosts
echo "127.0.1.1 $AQ_HOSTNAME # aq-host" >> /etc/hosts

# --- 9p shares
modprobe 9pnet_virtio 2>/dev/null || true
modprobe 9p 2>/dev/null || true
sed -i '/# aq-managed$/d' /etc/fstab
for m in $AQ_MOUNTS; do
	tag=${m%%=*}
	rest=${m#*=}
	path=${rest%:*}
	mode=${rest##*:}
	mkdir -p "$path"
	echo "$tag $path 9p trans=virtio,version=9p2000.L,msize=1048576,$mode,nofail 0 0 # aq-managed" >> /etc/fstab
	if ! mountpoint -q "$path"; then
		mount "$path" || echo "aq-sync: failed to mount $tag on $path" >&2
	fi
done

# --- inter-VM LAN
awk '/^# aq-lan-begin/{s=1} !s{print} /^# aq-lan-end/{s=0}' /etc/network/interfaces > /tmp/aq-if
if [ -n "$AQ_LAN_IP" ]; then
	printf '# aq-lan-begin\nauto %s\niface %s inet static\n\taddress %s\n# aq-lan-end\n' \
		"$AQ_LAN_IF" "$AQ_LAN_IF" "$AQ_LAN_IP" >> /tmp/aq-if
	ip link set "$AQ_LAN_IF" up
	ip addr flush dev "$AQ_LAN_IF"
	ip addr add "$AQ_LAN_IP" dev "$AQ_LAN_IF"
fi
cat /tmp/aq-if > /etc/network/interfaces
rm -f /tmp/aq-if

# --- grow root filesystem to the disk size
root=$(awk '$2=="/"{print $1}' /proc/mounts | tail -1)
case "$root" in
/dev/vda) resize2fs /dev/vda >/dev/null 2>&1 || true ;;
/dev/vda[0-9]*)
	if growpart /dev/vda "${root#/dev/vda}" >/dev/null 2>&1; then
		resize2fs "$root" >/dev/null 2>&1 || true
	fi
	;;
esac

# --- local package repos
su dev -c "/usr/local/bin/aq-build --repos" || true
# the bake empties /var/cache/apk, so fetch the package indexes again
apk update -q >/dev/null 2>&1 || echo "aq-sync: apk update failed" >&2
# flush the files we just rewrote, so a later hard stop can't corrupt them
sync
echo "aq-sync: ok"
