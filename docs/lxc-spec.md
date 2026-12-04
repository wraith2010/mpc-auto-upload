# Container spec: CT 111

> **Rebuilt document.** The original `lxc-spec.md` wasn't available when this
> repo was set up. The settings below marked **load-bearing** come from the
> project brief. Values marked `TODO(confirm)` are placeholders. Check them
> against the live container (`pct config 111` on the host) and update this file.

## Summary

| Setting | Value | Why |
|---|---|---|
| CT ID | 111 | |
| Type | **unprivileged** | No root on the host if the container is compromised. Uploads use OAuth creds, ffmpeg parses untrusted media. |
| OS | Debian 13 (trixie) | Ships Python 3.13 and a current ffmpeg from the main archive. |
| Service account | `svcupload` (system user, no shell) | The pipeline never runs as root. |
| Cores | `TODO(confirm)` | ffmpeg x264 uses every core it gets; `cpuunits` (below) keeps that polite. |
| Memory | `TODO(confirm)` | Detection holds a block of the similarity matrix in RAM (a few hundred MB for a long pre-roll); x264 at 1080p needs ~1–2 GB. |
| Root disk | `TODO(confirm)` (small) | OS, venv, config, credentials, `state.json`. **Backed up.** |
| **`cpuunits`** | **`50`** | **Load-bearing.** Half the default weight (100), so a render yields CPU to the other guests on the host under contention and still uses idle CPU freely. |
| **Data mount** | **`mp0: <storage>:<vol>,mp=/srv/video,backup=0`** | **Load-bearing.** Recordings plus scratch renders run to hundreds of GB. `backup=0` keeps them out of the nightly vzdump. |
| **NAS share** | **`mp1: /mnt/nas/mpcstream,mp=/mnt/mpcstream,backup=0`** | OBS records to `//192.168.1.200/mpcstream`; the host mounts it (CIFS, uid/gid mapped to `svcupload`) and binds it in. The app watches `/mnt/mpcstream`. |
| Features | `nesting=1` `TODO(confirm)` | Lets systemd's sandboxing options in the unit (`ProtectSystem`, `PrivateTmp`, …) set up mount namespaces inside an unprivileged CT. |
| Network | outbound HTTPS to Google APIs | No inbound ports needed. |

## Example `pct` configuration

```text
# /etc/pve/lxc/111.conf (illustrative: storage names, sizes, cores are placeholders)
arch: amd64
hostname: service-upload
ostype: debian
unprivileged: 1
features: nesting=1
cores: 4                                  # TODO(confirm)
memory: 4096                              # TODO(confirm)
cpuunits: 50                              # load-bearing: do not raise
rootfs: local-lvm:vm-111-disk-0,size=8G   # TODO(confirm)
mp0: tank:subvol-111-disk-1,mp=/srv/video,backup=0,size=500G   # TODO(confirm) storage/size; backup=0 is load-bearing
mp1: /mnt/nas/mpcstream,mp=/mnt/mpcstream,backup=0                # the NAS share OBS records to
net0: name=eth0,bridge=vmbr0,ip=dhcp      # TODO(confirm)
```

## What lives where, and why

| Path | On | Backed up | Contents |
|---|---|---|---|
| `/mnt/mpcstream` | NAS share (bind mount) | no | OBS recordings arrive here; moved out once uploaded |
| `/srv/video/work` | data mount | no | Scratch renders, deleted after upload |
| `/srv/video/done` | data mount | no | Originals after successful upload (prune manually or with a cron job) |
| `/srv/video/assets` | data mount | no | `intro.mp4` (keep a copy elsewhere) |
| `/var/lib/service-upload/state.json` | rootfs | **yes** | Per-recording stages and YouTube video IDs |
| `/var/lib/service-upload/{client_secrets,token}.json` | rootfs | **yes** | OAuth credentials, mode 600, owner `svcupload` |
| `/etc/service-upload/config.yaml` | rootfs | **yes** | Live config |

`state.json` lives on the rootfs on purpose. It's the record of what has
already been uploaded. Losing it with an unbacked-up mount could cause
duplicate uploads, so it belongs on storage that is backed up.

## Unprivileged UID mapping

In an unprivileged CT, container uid *N* is host uid *100000 + N* by default.
If the data mount's directory is created on the host, chown it to the mapped
uid of `svcupload` (`id -u svcupload` inside the CT, plus 100000), or the
service won't be able to write. `deploy/install.sh` warns when it can't chown
`/srv/video/*`.
