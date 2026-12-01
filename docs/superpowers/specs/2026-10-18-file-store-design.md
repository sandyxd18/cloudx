# File Store (setara Manila / AWS EFS), fase 1 dari 4

Bagian dari rencana empat fase: (1) file store, (2) container, (3) database as a service (backend VM dan container), (4) instance HA. Dokumen ini hanya fase 1. SMB/CIFS dibahas terpisah nanti.

## Tujuan

VM tenant dapat memasang share NFS dengan ACL per VM yang benar-benar berlaku (IP sumber asli, tanpa NAT). Setara fungsi inti Manila dan EFS. Fitur lanjutan sengaja ditunda.

## Yang dikerjakan (core)

- Share network: pilihan network+subnet tenant tempat storage node punya IP (mount target).
- Share NFSv4: buat, lihat, hapus, extend.
- Aturan akses per IP atau CIDR, level `rw` atau `ro`.
- API, worker, CLI `cloudx file-store`, halaman dashboard, dokumen, uji end-to-end di VM lab.

## Di luar fase ini

Snapshot, clone, shrink, kuota, SMB/CIFS, replikasi, share lintas storage node, NFSv3, Kerberos.

## Arsitektur

- `file-store-api` (controller, port 8017): FastAPI, tabel `fs_share_networks`, `fs_shares`, `fs_access_rules`, migrasi `file_store_0001`. Pola `load_balancer`.
- `file-store-worker` (storage node, root): polling `GET /internal/fs-agent/<host>` tiap 5 detik, rekonsiliasi idempoten. Pola `lb_worker`.
- Per share network, di storage node:
  - netns `qfs-<id>` berisi OVS internal port di `br-int` dengan `external_ids:iface-id` = port OVN. IP port itu adalah mount target. `ovn-controller` mengikat port ke chassis storage node.
  - satu proses NFS-Ganesha di dalam netns itu, NFSv4 saja (tanpa rpcbind, hanya port 2049), terikat ke IP port.
- Per share: LV `fs-<id>` di `vg-cloudx`, ext4, di-mount di `/var/lib/cloudx/fs/<id>`, di-export oleh Ganesha milik share network-nya.
- Konfigurasi Ganesha dirender dari state API oleh modul murni `shared/ganesha_cfg.py` (pola `haproxy_cfg.py`), divalidasi sebelum reload; yang gagal tidak menimpa konfigurasi lama.
- Port OVN dibuat API lewat networking-api (seperti VIP load balancer) dan dilepas saat share network dihapus.

## API

| Method | Path | Catatan |
|---|---|---|
| POST/GET/DELETE | `/share-networks` | body: `name`, `network`, `subnet`. Hapus ditolak 409 bila masih ada share |
| POST/GET/DELETE | `/shares` | body: `name`, `size_gb`, `share_network`. Respons memuat `export_location` = `<ip>:/<id>` |
| POST | `/shares/{id}/extend` | body: `size_gb` (harus lebih besar) |
| POST/GET/DELETE | `/shares/{id}/access` | body: `access_to` (IP/CIDR), `access_level` (`rw`/`ro`) |
| GET | `/internal/fs-agent/{host}` | untuk worker, `X-Internal-Token` |
| POST | `/internal/fs-agent/{host}/report` | worker melapor status dan IP |

- Visibilitas per project mengikuti `visible_projects`. Penulisan memakai `owns`.
- Status share: `creating`, `available`, `extending`, `deleting`, `error`. Status share network: `creating`, `active`, `error`.
- Hapus share otomatis menghapus aturan aksesnya. Hapus tetap bisa dari status `error`.

## Aliran dan error

- Create share: API menulis baris `creating`; worker membuat LV, mkfs, mount, menambah export, lalu melapor `available`. Gagal: bersihkan LV/mount setengah jadi, status `error` dengan pesan.
- Extend: `lvextend` lalu `resize2fs` online. Gagal: ukuran lama dipertahankan dan status kembali `available` dengan pesan.
- Worker mati: state tetap di API; saat hidup lagi worker merekonsiliasi dari nol (membuat yang kurang, membuang yang yatim).
- Aturan akses diterapkan lewat reload Ganesha (`SIGHUP`/`ganesha_mgr`), bukan restart, supaya sesi klien tidak putus.

## Keamanan

- Tanpa aturan akses, share menolak semua klien.
- `access_to` divalidasi sebagai IP atau CIDR. `0.0.0.0/0` dan `::/0` ditolak. Mask lebih lebar dari /8 ditolak.
- Squash: selalu `Root_Squash` di fase ini (root VM tidak menjadi root di share). Opsi `no_root_squash` tidak disediakan.
- Klien yang cocok hanya yang IP sumbernya sama dengan IP port VM di subnet tenant (tanpa NAT). Dibuktikan di lab dengan dua VM.
- Path export tidak pernah memuat input pengguna: hanya UUID share.

## Pengujian

- Unit murni: validasi akses, render Ganesha, fungsi rekonsiliasi (`plan(want, have)`).
- API: sqlite, pola `tests/dns/test_dns_api.py` (visibilitas antar project, 409, validasi, status).
- Lab, `scripts/test-file-store.sh` dengan VM nyata: dua VM di subnet yang sama, satu diizinkan dan satu tidak; mount, tulis/baca, extend saat ter-mount, hapus bersih tanpa sisa LV, netns, atau port.
- Risiko yang dibuktikan dengan bukti, bukan asumsi:
  1. Ganesha berjalan di netns tanpa rpcbind dan hanya di IP port.
  2. VM di compute node benar-benar menjangkau port yang diikat di storage node.
  3. ACL menolak VM yang tidak terdaftar (terbukti dengan mount yang benar-benar gagal, bukan hanya konfigurasi).
- Catatan lab: `vg-cloudx` di storage node 30 GB; share uji kecil (1 GB). Delapan LV lama 1 GB di compute tidak disentuh.

## Konfigurasi dan instalasi

- Kunci `.conf` (bukan env systemd): `file_store_api_url`, `file_store_host` (nama storage node), `file_store_mount_root`.
- Paket `nfs-ganesha`, `nfs-ganesha-vfs` dipasang `install-systemd.sh` hanya di node yang menjalankan worker. Unit: `cloudx-file-store-api` (controller), `cloudx-file-store-worker` (storage).
- `scripts/deploy-lab.ps1` dan `registry.py` ditambah entri `file_store`.

## Batasan yang dicatat di release notes

- Satu storage node, tanpa HA. Share dan Ganesha hilang dari jangkauan bila node mati.
- Kapasitas dibatasi `vg-cloudx`. Tanpa thin provisioning, tanpa kuota.
- NFSv4 saja. Bukan 1:1 dengan Manila (tanpa share type, share group, snapshot, mapping `manage`/`unmanage`) maupun EFS (tanpa throughput mode, lifecycle policy, access point).
- Aturan akses per IP/CIDR saja (tanpa `user`/`cert`/`cephx`).

## Pertanyaan terbuka

Tidak ada yang menghalangi. Satu keputusan default yang saya ambil: `Root_Squash` selalu aktif.
