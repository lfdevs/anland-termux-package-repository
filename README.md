# Anland: Termux Package Repository

Package Repository for [Anland: Termux](https://github.com/lfdevs/anland-termux).

## Add the repository

Run these commands as your **regular user** in Termux, or in a **root shell** on Debian or Ubuntu.

First, run **one** line for your system:

| System | Command |
| --- | --- |
| Termux | `apt_dir="$PREFIX/etc/apt"; distro=termux; suite=stable` |
| Debian 13 | `apt_dir=/etc/apt; distro=debian; suite=trixie` |
| Ubuntu 26.04 | `apt_dir=/etc/apt; distro=ubuntu; suite=resolute-updates` |

Then, in the **same** shell, add the source and its signing key:

```sh
base=https://anland-repo.lfdevs.com
keyring="$apt_dir/keyrings/anland-archive-keyring.gpg"
install -d -m 0755 "$apt_dir/keyrings" "$apt_dir/sources.list.d"
curl -fsSL "$base/keys/anland-archive-keyring.gpg" -o "$keyring"
chmod 0644 "$keyring"
printf 'deb [signed-by=%s] %s/%s %s anland-termux\n' \
    "$keyring" "$base" "$distro" "$suite" > "$apt_dir/sources.list.d/anland-termux.list"
apt update
```

## Prefer Anland packages

After `apt update` succeeds, run this in the **same** shell:

```sh
install -d -m 0755 "$apt_dir/preferences.d" &&
cat > "$apt_dir/preferences.d/anland-termux.pref" <<'EOF_PIN'
Package: *
Pin: origin "anland-repo.lfdevs.com"
Pin-Priority: 1001
EOF_PIN
```

Priority `1001` makes APT prefer Anland packages even when an official repository has a newer version. It also permits downgrading an already installed version.
