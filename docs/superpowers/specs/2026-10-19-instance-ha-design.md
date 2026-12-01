# Instance HA (setara Masakari) - desain

Fase 4. Memulihkan VM yang dilindungi secara otomatis saat node compute mati, dengan fencing iSCSI sebelum evacuate. Setara fitur dasar Masakari (host monitor + host recovery), bukan 1:1.

## Tujuan dan batas

- Tujuan: node compute mati, VM yang ditandai HA hidup lagi di node lain tanpa risiko dua penulis pada disk yang sama.
- Termasuk: heartbeat host, deteksi dengan konfirmasi, fencing iSCSI, evacuate otomatis, verifikasi, log pemulihan, API, CLI `cloudx ha`, halaman dashboard.
- Tidak termasuk: monitor proses dan monitor VM, fencing BMC/power, prioritas evacuate, HA untuk VM yang root volume-nya ada di node yang mati, pemulihan node otomatis.

## Komponen

- `ha-api` (controller, port 8020, registry `ha`, migrasi `ha_0001`). Satu proses dengan satu thread monitor. Tidak ada worker baru.
- Tabel:
  - `ha_hosts(host pk, initiator_iqn, last_seen, state)`: state `up`, `suspect`, `fenced`, `recovering`.
  - `ha_protected(server_id pk, project_id, created_at)`.
  - `ha_recoveries(id, host, server_id, status, message, started_at, finished_at)`: status `pending`, `running`, `done`, `failed`, `skipped`.
- Compute-worker: thread heartbeat 10 detik ke `POST /internal/heartbeat/{host}` (header `X-Internal-Token`, body `{initiator_iqn}`). Gagal kirim hanya dicatat, tidak menghentikan worker.
- Block-store: endpoint internal baru `POST /internal/fence {initiator_iqn, volume_ids}` yang meminta block-store-worker pemilik tiap LV menjalankan `unexport` yang sudah ada. Hasil per volume dikembalikan; satu gagal = fencing gagal.
- Compute: memakai `PUT /os-services/{host}` (`forced_down`) dan `POST /servers/{id}/evacuate` yang sudah ada. Tidak ada perubahan.

## Alur

1. Monitor memeriksa tiap 10 detik. Host `up` yang `last_seen` lebih tua dari 60 detik menjadi `suspect`.
2. Host `suspect` diperiksa ulang 30 detik kemudian. Heartbeat kembali: kembali `up`. Masih hilang: lanjut.
3. Ambil VM terlindungi di host itu (compute `GET /internal/servers`). Tanpa VM terlindungi: host ditandai `fenced` (forced_down saja) dan selesai.
4. Pra-cek per VM: host penyimpan root volume dan volume data (field `host` di block-store) harus bukan host yang mati. Yang gagal pra-cek dicatat `skipped` dengan alasan; VM lain tetap diproses.
5. Fencing, urutan wajib: (a) `forced_down=true` di compute; (b) `fence` semua volume VM yang lolos pra-cek memakai `initiator_iqn` host. Bila (a) atau (b) gagal: host tetap `suspect`, tidak ada evacuate, event error, dicoba lagi pada siklus berikutnya (maks 3 kali, lalu berhenti sampai operator turun tangan).
6. Evacuate tiap VM yang lolos, satu per satu. Verifikasi status `ACTIVE` dalam 5 menit; gagal = `failed` dan event.
7. Host menjadi `fenced`. Heartbeat yang kembali tidak mengubah apa pun: operator harus menjalankan `PUT /os-services/{host}` dengan `forced_down=false`, lalu `POST /hosts/{host}/reset` di ha-api.

Host tanpa `initiator_iqn` yang pernah dilaporkan tidak bisa difence, jadi tidak pernah dievakuasi otomatis (event dan `skipped`).

## API (`/ha`)

- `GET /hosts`, `POST /hosts/{host}/reset` (admin).
- `GET /protected`, `PUT /protected/{server_id}`, `DELETE /protected/{server_id}`: pemilik server atau admin. Pendaftaran ditolak 422 bila root volume atau volume data ada di host VM sendiri.
- `GET /recoveries` (admin: semua, lainnya: proyek sendiri).
- Internal: `POST /internal/heartbeat/{host}`.

## Keamanan

- Endpoint internal hanya menerima `X-Internal-Token`. Tidak ada token di log.
- `fence` hanya dari ha-api (internal token). Pencabutan ACL tidak bisa dipicu dari API pengguna.
- Evacuate dijalankan dengan identitas internal (admin), tetapi hanya untuk server yang ada di `ha_protected`.

## Risiko yang harus dibuktikan di lab

- Mencabut ACL LIO benar-benar memutus sesi iSCSI yang masih terbuka dari node yang hang. Bila tidak, fencing harus ditambah (logout paksa di target).
- Evacuate dari node compute yang mati bekerja ketika VM punya volume data tambahan.
- Pengujian mematikan `cloudx-compute-worker` dan `libvirtd` di compute-node dan storage-node secara bergantian disetujui pengguna. Sebelum mulai: cek VM lain di node itu dan catat. Volume milik node yang dimatikan harus ditolak, bukan dievakuasi.

## Catatan rilis (batas)

Hanya host monitor. Tidak ada fencing power; node yang hang tapi masih menjalankan VM hanya dicegah menulis lewat iSCSI, bukan dimatikan. VM berroot lokal di node mati tidak dipulihkan. Pemulihan node manual. Heartbeat disimpan di database, jadi ha-api yang mati tidak memicu apa-apa dan setelah naik kembali memberi waktu 60 detik sebelum menilai host.

## Pengujian

- Unit dengan Fake client (pola DBaaS): deteksi tertunda, konfirmasi ulang, pra-cek, fencing gagal = tidak evacuate, batas 3 kali, `skipped`, reset.
- Lab: matikan worker compute, amati urutan forced_down, fence, evacuate, VM `ACTIVE` di node lain; pulihkan node lewat reset; tidak ada sisa ACL.
