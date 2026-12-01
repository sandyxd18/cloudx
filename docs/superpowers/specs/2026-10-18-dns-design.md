# Desain service DNS (v0.8.0)

Padanan fungsional Designate. Tidak 1:1 dengan OpenStack.

## Tujuan

- User membuat zone untuk domain miliknya sendiri dan mengisi record lewat API, CLI, dan dashboard.
- Zone publik dilayani BIND9 authoritative, dengan AXFR dan NOTIFY ke secondary di luar CloudX.
- Resource CloudX mendapat nama otomatis di zone platform, seperti layanan di AWS.
- VM me-resolve nama internal dan internet lewat resolver CloudX.

Keberhasilan: `dig @172.20.0.120 <nama>` menjawab dengan benar, AXFR hanya diterima dari secondary terdaftar, dan VM me-resolve nama internal serta `google.com`.

## Keputusan

| Hal | Keputusan |
|---|---|
| Software DNS | BIND9, zone file dirender worker (pola `lb_worker`) |
| Proses | Dua: `named-auth` dan `named-resolver` |
| Lokasi | Keduanya di controller |
| IP authoritative | 172.20.0.120 (`ens20`), `dns_public_address` |
| IP resolver | 172.20.0.118 (`eth0`), `dns_resolver_address` |
| Domain dasar platform | `cloud.lab`, `dns_platform_domain` |
| Secondary | AXFR/NOTIFY keluar, ACL per IP |
| Record otomatis | Panggilan langsung dari service ke `dns-api`, plus sapuan berkala |
| DNSSEC | Tidak ada di v0.8.0 |

Semua nilai konfigurasi ada di `/etc/cloudx/cloudx.conf`, bukan env var systemd.

## Komponen

| Komponen | Peran |
|---|---|
| `dns-api` (port 8016) | API zone, recordset, secondary. Kuota. Visibilitas project dan domain admin lewat `shared/domain.py`. |
| `dns-worker` | Merender zone file dan konfigurasi BIND dari Postgres, menaikkan serial SOA, menjalankan `named-checkzone`, lalu `rndc reload`. Menjalankan sapuan berkala. |
| `named-auth` | Authoritative di 172.20.0.120. Tanpa rekursi. Zone user dan zone platform publik. |
| `named-resolver` | Rekursif di 172.20.0.118. Zone internal dan forwarder upstream. Hanya menjawab klien tenant. |

## Data (`dns_*`, migrasi `dns_0001`)

- `dns_zones`: `id`, `name`, `project_id`, `kind` (`user`/`platform`), `scope` (`public`/`internal`), `email`, `ttl`, `serial`, `status` (`PENDING`/`ACTIVE`/`ERROR`), `error`.
- `dns_recordsets`: `id`, `zone_id`, `project_id`, `name`, `type`, `ttl`, `records` (JSON list), `managed_by` (null untuk user, atau `<resource_type>:<id>`), `status`.
- `dns_secondaries`: `id`, `zone_id`, `address`.

Aturan:
- Nama zone user unik secara global.
- Nama zone user tidak boleh sama dengan atau di bawah `dns_platform_domain`.
- Zone platform (`elb`, `compute`, `s3`, `internal`) dibuat saat service pertama jalan, tidak bisa diubah user.
- Recordset dengan `managed_by` ditolak untuk edit dan hapus lewat API user (409).
- SOA dan NS apex dikelola sistem.

## API

- `POST/GET /zones`, `GET/PATCH/DELETE /zones/{id}`
- `POST/GET /zones/{id}/recordsets`, `GET/PUT/DELETE /zones/{id}/recordsets/{rid}`
- `POST/GET/DELETE /zones/{id}/secondaries` (ekstensi CloudX)
- `POST/DELETE /internal/records` untuk service lain (`X-Internal-Token`)

Validasi: FQDN valid, data per tipe (A, AAAA, CNAME, MX, TXT, SRV, NS, PTR), CNAME tidak di apex dan tidak bersama record lain di nama yang sama.
Kuota: `max_zones`, `max_recordsets` di kuota project auth, plus cap domain lewat `check_domain_caps`.

## CLI

`cloudx dns zone create|list|show|update|delete|export`, `cloudx dns record create|list|set|delete`, `cloudx dns secondary add|list|remove`. `zone show` menampilkan NS yang harus diisi di registrar.

## Dashboard

Satu halaman DNS: daftar zone, detail zone dengan tabel recordset, panel secondary. Record otomatis diberi badge "managed" tanpa tombol edit. Mengikuti skill `dashboard_component_standard`.

## Nama otomatis

| Resource | Nama | Tempat |
|---|---|---|
| Floating IP | `<ip-dash>.compute.cloud.lab` | `named-auth` dan resolver |
| LB ber-floating IP | `<nama>-<id>.elb.cloud.lab` | `named-auth` dan resolver |
| Bucket | `<bucket>-<8 id project>.s3.cloud.lab` | `named-auth` dan resolver |
| Server dan LB | `<nama>.<project>.internal.cloud.lab` | hanya `named-resolver` |

- Nama publik hanya untuk resource yang punya IP publik.
- Zone `internal` tidak pernah dirender ke `named-auth`, supaya IP privat tidak bocor.
- Kegagalan DNS tidak menggagalkan pembuatan resource: pemanggil mencatat peringatan, sapuan berkala memperbaiki.
- Subnet baru dengan `dns_nameservers` kosong diarahkan ke 172.20.0.118. Subnet lama tidak diubah.

## Pengujian

- Unit: render zone file dan konfigurasi BIND, validasi record, API, kuota, aturan `managed_by`.
- Satu check migrasi/model (`tests/shared/test_migrations.py`).
- `scripts/test-dns.sh` di lab dengan `dig` sungguhan:
  - record zone user dijawab dari 172.20.0.120
  - AXFR ditolak dari alamat non-secondary, diterima setelah didaftarkan
  - zone internal tidak dijawab `named-auth`
  - VM me-resolve nama internal dan `google.com`
  - resolver menolak rekursi dari sumber di luar tenant

## Risiko yang harus dibuktikan di lab

- ACL resolver: lalu lintas VM ke 172.20.0.118 lewat router NAT mungkin tiba dengan IP sumber router, bukan CIDR tenant. ACL final setelah paket asli dilihat.
- Dua rute default di controller (`eth0`, `ens20`): balasan authoritative bisa keluar dari NIC yang salah. Perlu bind per-IP dan, bila perlu, policy routing.
- `systemd-resolved` memakai 127.0.0.53/54:53. BIND harus bind ke IP tertentu, tidak ke `0.0.0.0`.

## Batasan v0.8.0 (masuk release notes)

- Tanpa DNSSEC.
- CloudX hanya primary, belum bisa menjadi secondary dari server luar.
- AXFR dibatasi ACL IP, tanpa TSIG. Zone dirender penuh, jadi transfer selalu AXFR penuh, bukan IXFR.
- Zone publik hanya berguna di internet bila operator mendelegasikan domainnya ke server authoritative. Di lab, `cloud.lab` diuji lewat `dig` langsung.
- BIND9 dipasang lewat apt di controller dan ditambahkan ke installer.

## Di luar lingkup

Object store, k8s-engine, dan placement tidak mendapat integrasi khusus selain bucket. Manajemen reverse zone (PTR otomatis) belum ada.
