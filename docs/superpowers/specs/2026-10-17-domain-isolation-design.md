# Isolasi domain (identity + admin per domain)

## Tujuan
Domain menjadi batas isolasi identity: project, user, group dan role assignment milik satu domain, dan admin domain hanya mengelola domainnya. Resource service lain (VM, volume, jaringan) sudah per project, jadi ikut terisolasi lewat project.

## Kondisi sekarang
- `auth_domains` hanya tabel dengan CRUD. `auth_projects` dan `auth_users` tidak punya `domain_id`.
- `bootstrap.py` menjalankan `UPDATE ... SET domain_id` pada kolom yang tidak ada di model.
- Semua admin (`role=admin`) bersifat global.

## Desain
### Skema (`auth_0004_domain_isolation`)
- `auth_projects.domain_id` dan `auth_users.domain_id`: String, FK ke `auth_domains.id`, NOT NULL, default `'default'`. Baris lama masuk Default. Memakai `batch_alter_table` agar SQLite ikut jalan.
- `auth_users.is_domain_admin`: Boolean, default false.
- Model `Project`, `User` diperbarui; `bootstrap.py` tidak lagi mengisi `domain_id` lewat SQL mentah.

### Peran dan token
- Admin sistem: `role=admin`, global (tidak berubah).
- Admin domain: `is_domain_admin=true` dengan role biasa (`member`). Role di token tetap `member`, jadi service lain tidak menganggapnya admin global.
- Token mendapat klaim `domain_id` dan `domain_admin` (bool). Klaim ini hanya dipakai oleh auth-api.

### Dependency baru di auth (`deps.py`)
- `DomainAdminUser`: lolos bila `role=admin` atau `domain_admin=true`. Mengembalikan payload.
- Helper `scope_domain(current)`: `None` untuk admin sistem, `current["domain_id"]` untuk admin domain.

### Aturan per endpoint (auth-api)
| Endpoint | Admin sistem | Admin domain |
|---|---|---|
| `POST/DELETE /v3/domains`, `PATCH` | ya | 403 |
| `GET /v3/domains` | semua | hanya domainnya |
| `POST /projects` | domain bebas (`domain_id`, default `default`) | dipaksa ke domainnya; `domain_id` lain = 403 |
| `GET/PUT/DELETE /projects/*`, quota | semua | hanya domainnya, lainnya 404; quota set = 403 |
| `POST /users` | semua | hanya domainnya, tidak boleh `role=admin`, tidak boleh set `is_domain_admin` |
| `GET/PUT/DELETE /users/*` | semua | hanya domainnya, lainnya 404; tidak boleh mengubah `role` ke admin |
| groups, role assignments | semua | hanya domainnya |

- User biasa (bukan admin) tidak berubah.
- Lintas domain ditolak: user hanya bisa jadi anggota project di domainnya, lewat `project_id` user, role assignment, group member, dan `switch_project`. Pelanggaran = 409 (create/assign) atau 403 (switch).
- Domain yang `enabled=false`: login user di domain itu ditolak (403).
- Domain tidak bisa dihapus bila masih punya project atau user (409).
- Admin domain bukan admin sistem: `AdminUser` yang ada tetap hanya `role=admin`.

### CLI
- `cloudx project create --domain <id>`, `cloudx user create --domain <id> --domain-admin`.
- Daftar project dan user menampilkan kolom `domain_id`.

### Tes
- `tests/auth/test_domain_isolation.py`: admin domain A tidak bisa melihat, mengubah atau menghapus project/user domain B (404), tidak bisa membuat admin sistem, tidak bisa membuat domain; lintas-domain role assignment ditolak; domain tidak aktif menolak login; hapus domain berisi = 409.
- Uji mutan pada filter domain dan pada pencegahan eskalasi ke admin.
- `tests/shared/test_migrations.py` menjaga model dan migrasi.
- Uji live di lab: dua domain, satu admin domain, bukti isolasi, bersih setelahnya.

## Bukan bagian dari pekerjaan ini (masuk batasan rilis)
- Nama project dan username tetap unik global (bukan per domain), supaya login dan lookup nama di service lain tidak berubah.
- Tidak ada quota atau billing per domain.
- Service selain auth tidak memfilter menurut domain; isolasi di sana lewat project.
- Admin sistem tetap global, dan token lama tanpa klaim `domain_id` diperlakukan sebagai domain Default.
- Dashboard belum punya pilihan domain.
