# Instance HA Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `ha-api` (port 8020) mendeteksi node compute mati lewat heartbeat, memfence iSCSI, lalu mengevakuasi VM yang ditandai HA.

**Architecture:** Compute-worker mengirim heartbeat ke `ha-api`. Thread monitor di `ha-api` menilai host (up, suspect, fenced), memfence lewat endpoint internal block-store, lalu memanggil `evacuate` compute yang sudah ada. Logika keputusan murni dipisah dari I/O supaya bisa diuji dengan Fake client.

**Tech Stack:** FastAPI, SQLAlchemy, Alembic, pytest dengan Fake API client (pola DBaaS), React/Cloudscape.

**Spec:** `docs/superpowers/specs/2026-10-19-instance-ha-design.md`

## Global Constraints

- Port 8020, registry key `ha`, migrasi `ha_0001`, unit `cloudx-ha-api`.
- Heartbeat 10 detik; host `suspect` bila `last_seen` lebih tua dari 60 detik; konfirmasi ulang setelah 30 detik; fencing gagal maksimal 3 kali; verifikasi evacuate 300 detik.
- Urutan fencing wajib: `forced_down=true`, lalu `fence` iSCSI, lalu `evacuate`. Fencing gagal = tidak ada evacuate.
- VM yang root atau volume datanya ada di host yang mati: `skipped`, tidak pernah dievakuasi.
- Endpoint internal hanya menerima `X-Internal-Token`. Token tidak boleh masuk log.
- Setiap `except Exception` butuh `# best-effort: <alasan>`. Layanan memakai `shared.proc.run`, bukan `subprocess`. Regex validasi memakai `\Z`.
- Dokumen berbahasa Indonesia tanpa emoji; release notes berbahasa Inggris di `docs/releases/unreleased-ha.md`, tanpa nomor versi.
- Jangan push, tag, atau rilis. Satu commit untuk fase ini, hanya setelah pengguna menyetujui. `docs/superpowers/*` tidak di-commit.
- Boleh mematikan service di compute-node dan storage-node untuk uji lab (izin pengguna). Jangan menyentuh jaringan `test-mini-*`.

## Review Focus

- Heartbeat hilang sebentar lalu kembali sebelum konfirmasi: tidak boleh ada fencing atau evacuate.
- Host mati tanpa VM terlindungi: hanya `forced_down`, tanpa fence.
- VM terlindungi yang volumenya di host mati bercampur dengan VM yang aman: yang aman tetap dievakuasi, yang lain `skipped`.
- Fence gagal pada satu volume: host tetap `suspect`, tidak ada evacuate, berhenti setelah 3 kali.
- Heartbeat kembali dari host `fenced`: status tidak berubah sampai operator `reset`.
- ha-api restart: semua host diberi `last_seen` baru agar tidak langsung dinilai mati.

## File Structure

- `services/shared/ha_logic.py`: fungsi murni keputusan (tanpa I/O).
- `services/ha/app/main.py`: model, API, internal heartbeat, thread monitor.
- `services/ha/app/monitor.py`: siklus monitor dengan `Api` client (compute, block-store, placement) yang bisa diganti Fake.
- `services/ha/migrations/versions/ha_0001_initial_schema.py`.
- `services/block_store/app/routers/volumes.py`: endpoint `POST /internal/fence`.
- `services/compute_worker/app/main.py`: thread heartbeat.
- `cli/cloudx_cli/commands/ha.py`; dashboard `Ha.jsx`; unit systemd; installer/config; docs.

---

### Task 1: Logika keputusan murni

**Files:**
- Create: `services/shared/ha_logic.py`
- Test: `tests/ha/test_ha_logic.py`

**Interfaces:**
- Produces:
  - `is_stale(last_seen: datetime, now: datetime, limit: int = 60) -> bool`
  - `partition(servers: list[dict], protected: set[str], dead_host: str, vol_hosts: dict[str, list[str | None]]) -> tuple[list[str], list[tuple[str, str]]]`: mengembalikan `(evacuate_ids, skipped[(id, alasan)])`. `servers` berisi `{"id","host","status"}`; `vol_hosts[server_id]` berisi host semua volume (root dan data). Server tak terlindungi atau bukan di `dead_host` diabaikan. Volume dengan host `None` atau sama dengan `dead_host` membuat server `skipped` ("volume on failed host" / "volume host unknown").
  - `next_state(state: str, stale: bool, confirmed: bool, fails: int) -> str`: `up`+stale -> `suspect`; `suspect`+tidak stale -> `up`; `suspect`+stale+confirmed -> `recovering` bila `fails < 3`, selain itu tetap `suspect`; `fenced`/`recovering` tidak berubah.

- [ ] **Step 1: Tulis tes gagal** di `tests/ha/test_ha_logic.py`: `test_stale_boundary` (60 detik pas = tidak stale, 61 = stale), `test_partition_mixed` (satu server aman, satu volume di host mati, satu volume host `None`, satu tak terlindungi, satu di host lain), `test_next_state_matrix` (semua baris di atas, termasuk `fails=3` tetap `suspect`, heartbeat kembali dari `suspect` -> `up`, `fenced` tetap `fenced`).
- [ ] **Step 2: Jalankan** `python -m pytest tests/ha/test_ha_logic.py -q`; harapannya gagal (modul belum ada).
- [ ] **Step 3: Implementasikan** tiga fungsi di `ha_logic.py` sesuai antarmuka. Hanya stdlib.
- [ ] **Step 4: Jalankan lagi**; harapannya semua lulus.

### Task 2: ha-api (model, API, migrasi, registry)

**Files:**
- Create: `services/ha/__init__.py`, `services/ha/app/__init__.py`, `services/ha/app/main.py`, `services/ha/migrations/versions/ha_0001_initial_schema.py`, `etc/systemd/cloudx-ha-api.service`
- Modify: `services/migrations/registry.py` (tuple `("ha-api", ["DATABASE_URL"], "cloudx", "services.ha.app.main")`)
- Test: `tests/ha/test_ha_api.py`

**Interfaces:**
- Consumes: `shared.ha_logic` (Task 1). Pola `services/database/app/main.py` untuk auth, `require_schema`, `CurrentUser`, `visible_projects`/`owns`.
- Produces: model `Host` (`ha_hosts`: host pk, initiator_iqn, last_seen, state, fails int), `Protected` (`ha_protected`: server_id pk, project_id, created_at), `Recovery` (`ha_recoveries`: id, host, server_id, status, message, started_at, finished_at). Endpoint: `GET /hosts`, `POST /hosts/{host}/reset` (admin; state -> `up`, fails -> 0, last_seen sekarang), `GET /protected`, `PUT /protected/{server_id}` (422 bila volume di host server sendiri; memakai `Api.server_volume_hosts`), `DELETE /protected/{server_id}`, `GET /recoveries`, `POST /internal/heartbeat/{host}` (body `{initiator_iqn}`; upsert; menyentuh `last_seen`; host `fenced`/`recovering` hanya diperbarui `last_seen`, state tetap), `GET /health`. Saat startup: semua host `last_seen = now`.

- [ ] **Step 1: Tulis tes gagal** di `tests/ha/test_ha_api.py` (fixture seperti `tests/database`, `Fake` Api): `test_heartbeat_upserts_and_requires_token`, `test_heartbeat_does_not_unfence`, `test_protect_rejects_volume_on_own_host`, `test_protect_ok_and_tenant_isolation`, `test_reset_admin_only`, `test_startup_refreshes_last_seen`.
- [ ] **Step 2: Jalankan**; harapannya gagal.
- [ ] **Step 3: Implementasikan** `main.py`, migrasi idempotent, registry, unit systemd (salin pola `cloudx-database-api.service`, port 8020). Tambahkan `Api.server_volume_hosts(server_id) -> list[str | None]` di `monitor.py` bila Task 3 belum ada; pakai stub di Task 2 dan lengkapi di Task 3.
- [ ] **Step 4: Jalankan** `python -m pytest tests/ha tests/shared/test_migrations.py -q`; harapannya lulus.

### Task 3: Monitor dan pemulihan

**Files:**
- Create: `services/ha/app/monitor.py`
- Modify: `services/ha/app/main.py` (mulai thread monitor di startup, bukan saat import)
- Test: `tests/ha/test_ha_monitor.py`

**Interfaces:**
- Consumes: Task 1 dan 2. Compute: `GET /internal/servers`, `PUT /os-services/{host}` (`{"forced_down": true}`, header `X-Internal-Token`), `POST /servers/{id}/evacuate`, `GET /servers/{id}`. Block-store: `GET /internal/volumes/{id}` (field `host`), `POST /internal/fence`.
- Produces: kelas `Api` dengan `servers()`, `server_volume_hosts(sid)`, `force_down(host)`, `fence(iqn, volume_ids)`, `evacuate(sid)`, `server_status(sid)`; fungsi `cycle(db, api, now)` yang menjalankan satu siklus (dipanggil thread tiap 10 detik); konstanta `CONFIRM = 30`, `VERIFY = 300`, `POLL`, agar tes memakai nilai kecil.

- [ ] **Step 1: Tulis tes gagal** (Fake `Api`, jam disuntikkan lewat argumen `now`): `test_blip_no_action`, `test_dead_host_no_protected_only_force_down`, `test_mixed_partition_evacuates_safe_only`, `test_force_down_before_fence_before_evacuate` (urutan panggilan di Fake), `test_fence_failure_no_evacuate_and_stops_after_3`, `test_no_iqn_skipped`, `test_evacuate_not_active_marks_failed`, `test_fenced_host_ignored_after_heartbeat_returns`.
- [ ] **Step 2: Jalankan**; harapannya gagal.
- [ ] **Step 3: Implementasikan** `cycle` memakai `ha_logic`; satu `Recovery` per server; `Api` memakai `requests` dengan token internal dan timeout 10 detik; `best-effort` di setiap tangkapan luas.
- [ ] **Step 4: Jalankan** `python -m pytest tests/ha -q`; harapannya lulus.

### Task 4: Fence di block-store dan heartbeat di compute-worker

**Files:**
- Modify: `services/block_store/app/routers/volumes.py` (tambah `POST /internal/fence`, `InternalAuth`), `services/compute_worker/app/main.py` (thread heartbeat di `main()`, bersama `sync_power_states_loop`)
- Test: `tests/block_store/test_fence.py` (cari lokasi test block_store yang ada), `tests/compute_worker/` (tes fungsi heartbeat tunggal)

**Interfaces:**
- Produces: `POST /internal/fence` body `{"initiator_iqn": str, "volume_ids": [str]}`. Untuk tiap volume memanggil RPC `unexport_volume` ke worker pemilik (`clients.cast_to_worker` tidak cukup karena tanpa hasil; gunakan `RPCClient.call` bila ada, jika tidak ada gunakan cast lalu verifikasi lewat `GET` ACL; baca `shared/rpc.py` dulu dan pilih yang mengembalikan hasil). Respons `{"results": {volume_id: "ok"|"error: ..."}}`; HTTP 200 meski sebagian gagal. Compute-worker: `send_heartbeat() -> None` memanggil `POST {HA_API_URL}/internal/heartbeat/{COMPUTE_HOST}` dengan `{initiator_iqn: iscsi.initiator_iqn()}`; kegagalan hanya `log.debug`. `HA_API_URL` default `http://127.0.0.1:8020`.

- [ ] **Step 1: Tulis tes gagal**: fence memanggil unexport untuk setiap volume dan melaporkan kegagalan per volume; `send_heartbeat` tidak melempar saat ha-api mati.
- [ ] **Step 2: Jalankan**; harapannya gagal.
- [ ] **Step 3: Implementasikan** keduanya. Bila RPC dengan hasil tidak tersedia, jelaskan pilihan di komentar `ponytail:` dan laporkan ke pengguna sebelum lanjut.
- [ ] **Step 4: Jalankan** tes tersebut dan `python -m pytest tests/block_store tests/compute_worker -q`; harapannya lulus.

### Task 5: CLI

**Files:**
- Create: `cli/cloudx_cli/commands/ha.py`, `tests/cli/test_ha.py`
- Modify: `cli/cloudx_cli/common.py` (`DEFAULT_URLS['ha']` = 8020), `cli/cloudx_cli/main.py` (impor)

**Interfaces:** `cloudx ha hosts | reset HOST | protect SERVER | unprotect SERVER | protected | recoveries`. Ikuti `commands/database.py`.

- [ ] **Step 1: Tulis tes** (satu tes yang menjalankan `protect` dan `hosts` dengan HTTP palsu, `sys.path` ke `cli/`). Gagal dulu.
- [ ] **Step 2-4: Implementasikan dan jalankan** `python -m pytest tests/cli/test_ha.py -q`.

### Task 6: Dashboard

**Files:**
- Create: `services/dashboard/frontend/src/pages/HighAvailability.jsx`
- Modify: `api.js`, `App.jsx`, `components/Layout.jsx`, `services/dashboard/app/main.py` (`HA_API_URL`, `("/api/ha", HA_API_URL)`)

**Interfaces:** Halaman dengan tabel host (state, last_seen, tombol Reset untuk host `fenced`), tabel VM terlindungi (tambah dan hapus), tabel pemulihan. Ikuti `Databases.jsx`. Item menu "High availability" di bagian Compute.

- [ ] **Step 1: Implementasikan** halaman dan penyambungan.
- [ ] **Step 2: Jalankan** `npm.cmd test` dan `npm.cmd run build` di `services/dashboard/frontend`; harapannya lulus; lalu `git checkout -- services/dashboard/frontend/package-lock.json`.

### Task 7: Installer, konfigurasi, deploy

**Files:** `scripts/install-systemd.sh` (tambah `ha-api`), `etc/cloudx/cloudx.conf.sample` (`ha_api_url = http://127.0.0.1:8020`), `scripts/deploy-lab.ps1` bila perlu.

- [ ] **Step 1:** Edit file. **Step 2:** `python -m pytest tests/scripts -q` bila ada tes installer; harapannya lulus.

### Task 8: Bukti di lab

**Prasyarat:** catat VM yang berjalan di tiap node (`virsh list --all`) sebelum mematikan apa pun. Pastikan `ha_api_url` ada di `cloudx.conf` worker compute dan storage.

- [ ] **Step 1: Deploy** (`scripts/deploy-lab.ps1 -Dashboard`), migrasi `ha`, salin dan aktifkan `cloudx-ha-api` di controller (hati-hati: file `cloudx.conf` tidak berakhir newline; tambah baris dengan `printf '\n...'`).
- [ ] **Step 2: Siapkan:** unggah image (CirrOS sudah ada). Buat VM dengan root volume dan satu volume data. Tentukan host volume lewat API; pilih kombinasi di mana VM di satu node dan volumenya di node lain. Lindungi VM lewat `PUT /protected/{id}`.
- [ ] **Step 3: Bukti positif:** hentikan `cloudx-compute-worker` dan `libvirtd` di node VM. Dalam kira-kira 100 detik: `ha_hosts` menjadi `fenced`, `forced_down` aktif, ACL LIO pada volume VM hilang untuk initiator node mati, VM `ACTIVE` di node lain, `ha_recoveries` berstatus `done`. Catat apakah sesi iSCSI yang masih terbuka benar-benar terputus (`targetcli sessions` di storage). Bila tidak, tambahkan logout paksa pada tugas ini dan ulangi.
- [ ] **Step 4: Bukti negatif:** VM terlindungi yang volumenya di node yang dimatikan: `skipped` dengan alasan, tidak dievakuasi.
- [ ] **Step 5: Bukti blip:** hentikan worker 20 detik lalu nyalakan; tidak ada tindakan.
- [ ] **Step 6: Pulihkan:** nyalakan layanan, `PUT /os-services/{host}` `forced_down=false`, `POST /ha/hosts/{host}/reset`; host kembali `up`. Hapus semua VM, volume, dan data uji; pastikan tidak ada sisa ACL.

### Task 9: Dokumen dan penutupan

**Files:** `docs/ha.md`, `docs/releases/unreleased-ha.md`.

- [ ] **Step 1:** Tulis `docs/ha.md` (Indonesia): arsitektur, urutan fencing, batas, konfigurasi, CLI, hasil uji lab. Release notes (Inggris): Highlights, Upgrading, Limitations (hanya host monitor, tanpa fencing power, VM berroot lokal tidak dipulihkan, pemulihan node manual, tanpa prioritas).
- [ ] **Step 2:** Jalankan suite penuh dan ruff (perintah di bagian konteks proyek); harapannya hijau.
- [ ] **Step 3:** Minta persetujuan pengguna, lalu satu commit untuk fase 4. Jangan push, tag, atau rilis.
