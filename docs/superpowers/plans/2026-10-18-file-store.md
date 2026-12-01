# File Store (v0.9.0) Implementation Plan

Spec: `docs/superpowers/specs/2026-10-18-file-store-design.md`. Pola yang ditiru: `services/load_balancer` (API + VIP port), `services/lb_worker` (netns + OVS internal port), `services/shared/haproxy_cfg.py` (render murni), `services/dns` + `tests/dns/test_dns_api.py` (API + test).

Aturan repo: `except Exception` wajib `# best-effort: <alasan>`; pakai `shared.proc.run`, bukan `subprocess`; regex validasi pakai `\Z`; handler pakai default Python biasa (bukan `Query()`); model baru wajib ada migrasi; docs Indonesia tanpa emoji, release notes Inggris. Jangan commit/push/tag tanpa persetujuan user.

Env test lokal: `$env:AUTH_SECRET_KEY='x'*32; $env:AUTH_ADMIN_PASSWORD='x'; $env:KEY_MANAGER_MASTER_KEY='x'*32; $env:REVOCATION_CHECK='false'; $env:STORAGE_LVM_DRIVER='true'`

## Task 1: Validasi akses (murni)

File: `services/shared/fs_validate.py`, `tests/file_store/test_fs_validate.py`

- `check_access(to: str, level: str) -> tuple[str, str]` mengembalikan `(cidr_normalized, level)`. `level` hanya `rw`/`ro`. `to` = IP atau CIDR (`ipaddress.ip_network(strict=False)`; IP tunggal jadi /32). Tolak: `0.0.0.0/0`, `::/0`, prefix IPv4 < 8, IPv6 (di luar lingkup), string kosong. Raise `ValueError`.
- `check_size(gb)`: int 1..1000 else `ValueError`.
- Test (RED dulu): `10.0.0.5` -> `10.0.0.5/32`; `10.0.0.0/24` ok; `0.0.0.0/0`, `10.0.0.0/7`, `::/0`, `abc`, level `admin`, size 0 semua ditolak.
- Jalankan: `python -m pytest tests/file_store/test_fs_validate.py -q -W ignore`

## Task 2: Render Ganesha (murni)

File: `services/shared/ganesha_cfg.py`, `tests/file_store/test_ganesha_cfg.py`

- `render(bind_ip: str, shares: list[dict]) -> str`. Tiap share `{"id","path","rules":[{"to","level"}]}`. Output: blok `NFS_CORE_PARAM { Protocols = 4; NFS_Port = 2049; Bind_addr = <ip>; Enable_NLM = false; Enable_RQUOTA = false; }`, `NFSV4 { Grace_Period = 10; }`, lalu satu `EXPORT` per share: `Export_Id` (stabil: angka dari urutan sort id), `Path`, `Pseudo = /<id>`, `Access_Type = None`, `Squash = Root_Squash`, `SecType = sys`, `FSAL { Name = VFS; }`, dan satu `CLIENT { Clients = <to>; Access_Type = RW|RO; }` per rule. Share tanpa rule = tanpa blok CLIENT (deny all). Tidak ada opsi `no_root_squash`.
- Test: tanpa rule -> tidak ada `CLIENT`; rw/ro -> `RW`/`RO`; selalu ada `Root_Squash` dan tidak ada `No_Root_Squash`; deterministik (dua kali render sama, urutan input diacak sama hasil).

## Task 3: Reconcile (murni)

File: `services/file_store_worker/app/plan.py`, `tests/file_store/test_plan.py`

- `plan(want: dict[str, dict], have: dict[str, dict]) -> list[tuple]` dengan aksi `("create", id)`, `("extend", id, size_gb)`, `("delete", id)`. `want` dari API (status `creating`/`extending`/`deleting`/`available`), `have` dari kondisi node (`{id: {"size_gb": n}}`).
- Aturan: want `deleting` -> delete (juga jika have kosong, agar API bisa menandai selesai); want `creating`/`available` dan tidak di have -> create; ukuran want > have -> extend; sisanya tidak ada aksi. Idempoten: panggil ulang dengan state sama = list kosong.
- Test untuk tiap aturan, ditambah idempoten.

## Task 4: Model + migrasi + registry

File: `services/file_store/app/__init__.py`, `services/file_store/app/main.py` (model dulu), `services/migrations/versions/file_store_0001_*.py`, `services/migrations/registry.py`

- Tabel: `fs_share_networks` (id, name, project_id, network_id, subnet_id, port_id, port_name, ip, mac, prefix, gateway, switch, host, status, created_at), `fs_shares` (id, name, project_id, share_network_id FK, size_gb, status, host, created_at; unique `(project_id, name)`), `fs_access_rules` (id, share_id FK, to_cidr, level, created_at; unique `(share_id, to_cidr)`).
- Salin gaya migrasi DNS (`dns_0001`). Tambah entri `file_store` di registry.
- Cek: `python -m pytest tests/shared/test_migrations.py -q -W ignore` hijau (tidak ada drift).

## Task 5: file-store-api

File: `services/file_store/app/main.py`, `tests/file_store/test_file_store_api.py`

Port 8017, `load_service_config("file-store-api")`, kunci `.conf`: `networking_api_url`, `file_store_host`, `file_store_mount_root`. Helper `_net()` dan `_allocate_port()` salin pola `load_balancer` (`device_owner="cloudx:fileshare"`, nama port `fs-<uuid>`), `_release_port`. Scope proyek: `owns`/`visible_projects` dari `shared.domain` seperti DNS. Host = `file_store_host` (satu node, lingkup v0.9.0).

Endpoint (JWT lewat `CurrentUser`):
- `POST /share-networks {name, network_id, subnet_id?}` -> alokasi port, status `creating`, 201.
- `GET /share-networks`, `GET /share-networks/{id}`; `DELETE` -> 409 jika masih ada share; selain itu lepas port lalu hapus baris, status ditandai `deleting` dulu jika worker perlu bersih-bersih (netns). Aturan sederhana: tandai `deleting`, worker membersihkan lalu memanggil `POST /internal/fs-agent/{host}/report`, API lepas port + hapus baris.
- `POST /shares {name, size_gb, share_network_id}` (network harus `active`, else 409) status `creating`; `GET /shares`, `GET /shares/{id}` (sertakan `export_location` = `<ip>:/<id>`); `POST /shares/{id}/extend {size_gb}` (harus lebih besar, status `available`, else 409) -> `extending`; `DELETE` dari status apa pun kecuali `deleting` -> `deleting`.
- `POST /shares/{id}/access {to, level}` (pakai `check_access`, ValueError -> 422; duplikat -> 409), `GET /shares/{id}/access`, `DELETE /shares/{id}/access/{rule_id}`.
- Quota: tidak ada (di luar lingkup).

Endpoint internal (`InternalAuth`):
- `GET /internal/fs-agent/{host}` -> `{"share_networks":[{id,port_name,mac,ip,prefix,gateway,status}], "shares":[{id,share_network_id,size_gb,status,rules:[{to,level}]}]}`.
- `POST /internal/fs-agent/{host}/report {share_networks:{id:status}, shares:{id:status}}` -> set status; share/network yang dilaporkan `deleted` dihapus (network: lepas port juga).

Test (sqlite, pola `tests/dns/test_dns_api.py`): alur share-network -> share -> access -> extend -> delete; network dengan share = 409; `0.0.0.0/0` = 422; duplikat rule = 409; extend lebih kecil = 409; proyek lain tidak melihat share; agent GET lalu report mengubah status `creating`->`available`.

## Task 6: file-store-worker

File: `services/file_store_worker/app/main.py`, `etc/systemd/cloudx-file-store-worker.service`

Pola `lb_worker`: `load_service_config("file-store-worker")`, loop 5 detik, `sh()` lewat `shared.proc.run`. Jangan beri `except Exception` tanpa komentar `# best-effort`.
- Netns `qfs-<id8>` + OVS internal port di `br-int` (iface-id = `port_name`, mac, ip/prefix, route default) = `ensure_netns` pola LB.
- Satu proses `ganesha.nfsd` per netns: config ditulis ke `<state>/<netid>/ganesha.conf` hanya jika hash berubah; validasi dulu (tulis ke file `.new`, jalankan `ganesha.nfsd -f .new -C`/dry-parse; gagal -> pertahankan config lama dan lapor error); jalankan `ip netns exec ... ganesha.nfsd -f ... -p pid`; perubahan ACL = `kill -HUP` (reload), bukan restart. Tanpa rpcbind.
- Share: `lvcreate -L<size>G -n fs-<id> vg-cloudx`, `mkfs.ext4`, mount di `<mount_root>/<id>`, root dir share diberi mode 0777 (akses sebenarnya dikendalikan ACL IP + Root_Squash); tandai `# ponytail: 0777, UID mapping per share bila perlu`. Extend: `lvextend -L<size>G` + `resize2fs`. Delete: hentikan export (reload tanpa share), `umount`, `lvremove -f`.
- Setiap tick: GET agent, hitung `have` dari `lvs`/`findmnt`, `plan()`, jalankan aksi, POST report (hanya perubahan status). Error satu share jadi `error` untuk share itu, tidak menjatuhkan loop.
- Unit systemd: root, `After=network.target`, `ExecStart` seperti `cloudx-lb-worker.service`.

Tidak ada unit test worker selain `plan()`; perilaku nyata dibuktikan di lab (Task 9).

## Task 7: Konfigurasi, installer, deploy

File: `etc/cloudx/cloudx.conf.sample`, `etc/systemd/cloudx-file-store-api.service`, `scripts/install-systemd.sh`, `scripts/deploy-lab.ps1`

- Sample: `file_store_api_url = http://127.0.0.1:8017`, `file_store_host = <storage node name>`, `file_store_mount_root = /var/lib/cloudx/fs`.
- Installer: unit API di controller, unit worker di storage; `apt install nfs-ganesha nfs-ganesha-vfs` hanya di node worker file-store.
- Deploy: tambah layanan ke daftar; jangan restart unit API di node worker (ikuti aturan yang ada). Unit baru di-copy + enable manual pada deploy pertama.

## Task 8: CLI + dashboard + docs

- CLI: `cli/cloudx_cli/commands/file_store.py` (`share-network create/list/delete`, `share create/list/show/extend/delete`, `share access add/list/remove`), daftarkan di `main.py` dan URL map `common.py`. Test CLI (set `sys.path` ke `cli/` di dalam file test).
- Dashboard: halaman `FileStore.jsx` (daftar share, buat, extend, hapus, kelola aturan akses), rute di `App.jsx`, menu di `Layout.jsx`, fungsi di `api.js`, proxy `/file-store/*` di `services/dashboard/app/main.py`. Ikuti `Dns.jsx`. `npm.cmd test` tetap hijau; build; `git checkout -- services/dashboard/frontend/package-lock.json` setelah npm install.
- Docs: `docs/file-store.md` (Indonesia, tanpa emoji; batasan: NFSv4 saja, satu node, tanpa snapshot/quota/SMB, Root_Squash selalu aktif, mode 0777 root share) dan baris di tabel parity roadmap ("bukan 1:1"). Release notes `docs/release-notes/v0.9.0.md` (Inggris, daftar limitation; klaim soal Manila diverifikasi ke docs OpenStack).

## Task 9: Bukti di lab (tiga risiko)

File: `scripts/test-file-store.sh`

Deploy ke 3 node via `scripts/deploy-lab.ps1`, jalankan migrasi (`cd /tmp; sudo -u cloudx /opt/cloudx/venv/bin/cloudx-db-migrate file_store`), enable unit baru. Skrip membuat share-network di `private-net`, share 1 GB, dua VM cirros (satu diizinkan, satu tidak), lalu membuktikan dengan output nyata:
1. Ganesha jalan di netns tanpa rpcbind dan listen di IP port (`ss -ltn` dalam netns).
2. VM di compute node mount NFSv4 dari storage node, tulis/baca file.
3. VM yang tidak terdaftar gagal mount (kegagalan nyata), setelah rule ditambah baru berhasil, setelah dihapus gagal lagi.
4. Extend 1 -> 2 GB saat masih mounted (`df` naik), delete share bersih (LV hilang, mount hilang), delete share-network bersih (netns + port OVS hilang, port OVN hilang).
Jika cirros tidak punya klien NFSv4, pakai image lain yang sudah ada atau laporkan ke user sebelum mengubah image.

## Task 10: Verifikasi akhir

- Full suite: `python -m pytest tests --ignore=tests/scripts --ignore=tests/live -q -W ignore` (~6 menit) hijau.
- Lint: `ruff check services cli tests --select F401,F811,F821,F841 --exclude "node_modules,migrations/versions"`.
- Tunjukkan hasil ke user dan minta persetujuan eksplisit sebelum commit/push/tag/release (satu commit untuk fase ini; `docs/superpowers/*` tetap untracked).
