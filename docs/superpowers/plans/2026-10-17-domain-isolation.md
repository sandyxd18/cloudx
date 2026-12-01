# Isolasi Domain Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Domain menjadi batas isolasi identity: project, user, group dan role assignment per domain, dengan admin domain yang hanya mengelola domainnya.

**Architecture:** `domain_id` ditambahkan ke `Project` dan `User`, plus `User.is_domain_admin`. Token membawa `domain_id` dan `domain_admin`. Helper `scope_domain` di `deps.py` dipakai router auth untuk memfilter dan menolak lintas domain. Service lain tidak berubah (isolasi lewat project).

**Tech Stack:** FastAPI, SQLAlchemy, Alembic (`batch_alter_table`), pytest, click.

**Spec:** `docs/superpowers/specs/2026-10-17-domain-isolation-design.md`

## Global Constraints
- Satu commit gabungan di akhir; tidak ada commit per task, tidak ada commit spec/plan terpisah. Commit, push dan rilis hanya dengan persetujuan eksplisit user.
- Role di token admin domain tetap `member`; `AdminUser` yang ada tetap hanya `role == "admin"`.
- Lintas domain: baca/ubah/hapus = 404; buat atau tetapkan lintas domain = 409; `switch-project`/login lintas domain = 403.
- Admin domain tidak boleh: membuat/menghapus/mengubah domain, set quota, membuat user `role=admin`, mengubah role ke `admin`, mengubah `is_domain_admin`, atau memindah domain.
- Admin sistem (`role=admin`) tetap global. Token tanpa klaim `domain_id` dianggap domain `default`.
- Model dan migrasi harus lolos `tests/shared/test_migrations.py`. Setiap `except Exception` butuh `# best-effort: <alasan>`. Nama project dan username tetap unik global.
- Pola tes: `from tests.stack import fresh_service` (lihat `tests/auth/test_role_assignments.py`).
- Env tes lokal: `AUTH_SECRET_KEY` (32 x), `AUTH_ADMIN_PASSWORD=x`, `KEY_MANAGER_MASTER_KEY` (32 x), `REVOCATION_CHECK=false`, `STORAGE_LVM_DRIVER=true`.

## Review Focus
- Admin domain A mengakses project/user/group domain B lewat id langsung (bukan nama): harus 404.
- Admin domain membuat user dengan `role=admin` atau `is_domain_admin=true`: ditolak 403.
- Admin domain menaikkan dirinya lewat `PUT /users/{self}` (`role=admin`): ditolak 403.
- Role assignment/group member/`switch-project` ke project domain lain: ditolak.
- Domain tidak aktif: login user domain itu 403. Hapus domain berisi: 409.

---

### Task 1: Skema, model, token

**Files:**
- Create: `services/auth/migrations/versions/auth_0004_domain_isolation.py`
- Modify: `services/auth/app/models.py` (Project, User), `services/auth/app/tokens.py` (`_create_token`), `services/auth/app/serializers.py`, `services/auth/app/bootstrap.py`
- Test: `tests/auth/test_domain_isolation.py`, `tests/shared/test_migrations.py` (sudah ada)

**Interfaces:**
- Produces: `Project.domain_id`, `User.domain_id` (String, FK `auth_domains.id`, NOT NULL, default `"default"`), `User.is_domain_admin` (Boolean, default False). Klaim token `domain_id: str`, `domain_admin: bool`. Serializer project dan user memuat `domain_id`; serializer user memuat `is_domain_admin`.

- [ ] **Step 1: Tulis tes gagal** di `tests/auth/test_domain_isolation.py`: fixture `auth` (pola test_role_assignments) dengan domain `default` dan `d2`; helper `login(auth, username, pw)`; `test_token_carries_domain_claims` (user di `d2` dengan `is_domain_admin=True` -> klaim `domain_id == "d2"` dan `domain_admin is True`, `role == "member"`); `test_user_and_project_default_to_default_domain` (objek baru tanpa `domain_id` -> `"default"`).
- [ ] **Step 2: Jalankan** `python -m pytest tests/auth/test_domain_isolation.py -q` -> FAIL (atribut tidak ada).
- [ ] **Step 3: Model:** tambah kolom di `models.py`; `domain_id` memakai `default="default"` dan `server_default="default"`.
- [ ] **Step 4: Migrasi `auth_0004`** (down_revision `auth_0003`): tambah tiga kolom lewat `batch_alter_table`, cek dulu kolom yang sudah ada (pola `auth_0003`, karena bootstrap lama mungkin sudah menambah kolom di DB live); baris lama otomatis `default`.
- [ ] **Step 5: `_create_token`:** tambah `"domain_id": user.domain_id or "default"` dan `"domain_admin": bool(user.is_domain_admin)` ke payload. Serializer ikut diperbarui. Hapus dua `UPDATE ... domain_id` mentah dari `bootstrap.py` (tidak diperlukan lagi).
- [ ] **Step 6: Jalankan** `python -m pytest tests/auth tests/shared/test_migrations.py -q` -> PASS.

### Task 2: Dependency dan aturan domain di projects, users, domains

**Files:**
- Modify: `services/auth/app/deps.py`, `services/auth/app/routers/projects.py`, `services/auth/app/routers/users.py`, `services/auth/app/routers/domains.py`, `services/auth/app/schemas.py` (`ProjectIn.domain_id: str = "default"`, `UserIn.domain_id: str | None`, `UserIn.is_domain_admin: bool = False`, `UserUpdate.is_domain_admin`)
- Test: `tests/auth/test_domain_isolation.py`

**Interfaces:**
- Produces di `deps.py`:
  - `_require_domain_admin(payload) -> dict` (lolos bila `role == "admin"` atau `domain_admin`; selain itu 403) dan alias `DomainAdminUser`.
  - `scope_domain(current: dict) -> str | None`: `None` bila `role == "admin"`, selain itu `current.get("domain_id", "default")`.
  - `in_scope(current: dict, domain_id: str) -> bool`: `scope_domain(current) in (None, domain_id)`.
- Consumes: Task 1 (kolom dan klaim).

- [ ] **Step 1: Tulis tes gagal** (nama sesuai Review Focus): `test_domain_admin_lists_only_own_projects`, `test_domain_admin_cannot_show_update_delete_foreign_project_by_id` (404), `test_domain_admin_create_project_forced_into_own_domain` (`domain_id` lain = 403), `test_domain_admin_cannot_set_quota` (403), `test_domain_admin_creates_user_only_in_own_domain` (project domain lain = 404), `test_domain_admin_cannot_create_admin_or_domain_admin_user` (403), `test_domain_admin_cannot_escalate_self_via_put_user` (403), `test_domain_admin_cannot_create_or_delete_domain` (403), `test_domain_list_for_domain_admin_only_own`, `test_system_admin_still_sees_everything`, `test_delete_domain_with_members_is_409`, `test_regular_member_cannot_use_admin_endpoints` (403).
- [ ] **Step 2: Jalankan** -> FAIL.
- [ ] **Step 3: Implement** `deps.py` seperti Interfaces.
- [ ] **Step 4: `projects.py`:** `create_project` pakai `DomainAdminUser`; admin domain dipaksa ke domainnya; `domain_id` harus ada di `auth_domains` (404). `list/show/update/delete` untuk admin domain difilter `Project.domain_id`; di luar scope = 404. `update_project_quota` tetap `AdminUser`. `show_project` untuk member tidak berubah.
- [ ] **Step 5: `users.py`:** `create_user`/`list_users`/`update_user`/`delete_user` untuk admin domain: project harus satu domain (404 bila tidak), `domain_id` user = domain project, `role=admin` dan `is_domain_admin` ditolak 403, `update_user` oleh admin domain menolak `role=admin`, `is_domain_admin` dan target di luar scope (404). Hanya admin sistem yang boleh set `is_domain_admin`. `PUT /users/{self}` oleh member biasa tetap tidak boleh mengubah role maupun `is_domain_admin`.
- [ ] **Step 6: `domains.py`:** create/update/delete tetap `AdminUser`; `list_domains` memakai `DomainAdminUser` dan memfilter ke domain sendiri untuk admin domain; `show_domain` ikut scope; `delete_domain` mengembalikan 409 bila masih ada project atau user.
- [ ] **Step 7: Jalankan** `python -m pytest tests/auth -q` -> PASS. Mutan: hapus filter domain di `list_projects`, dan hapus penolakan `role=admin` di `create_user`; kedua tes harus gagal, lalu pulihkan.

### Task 3: Groups, role assignments, token login/switch, domain nonaktif

**Files:**
- Modify: `services/auth/app/routers/groups.py`, `services/auth/app/routers/role_assignments.py`, `services/auth/app/routers/tokens.py`
- Test: `tests/auth/test_domain_isolation.py`

**Interfaces:**
- Consumes: `DomainAdminUser`, `scope_domain`, `in_scope` (Task 2).
- Produces: `_member_projects` hanya mengembalikan project satu domain dengan user.

- [ ] **Step 1: Tulis tes gagal:** `test_role_assignment_across_domains_is_409`, `test_domain_admin_assigns_role_only_inside_own_domain` (project/user domain lain = 404), `test_group_member_across_domains_is_409`, `test_domain_admin_cannot_touch_foreign_group_by_id` (404), `test_switch_project_across_domains_is_403`, `test_login_with_project_of_other_domain_is_403`, `test_login_in_disabled_domain_is_403`, `test_system_admin_can_switch_to_any_domain`.
- [ ] **Step 2: Jalankan** -> FAIL.
- [ ] **Step 3: `role_assignments.py`:** `assign`/`unassign` pakai `DomainAdminUser`; project dan user harus `in_scope` (404 bila tidak) dan satu domain satu sama lain (409 bila tidak). `list_role_assignments` untuk admin domain memfilter ke user di domainnya.
- [ ] **Step 4: `groups.py`:** group dan user harus satu domain pada `add_group_member` (409); lookup group lewat id oleh non-admin sistem harus `in_scope` terhadap domain project group (404). `list_groups` untuk admin domain difilter ke domainnya.
- [ ] **Step 5: `tokens.py`:** `_member_projects` memfilter ke domain user. `login`, `login_with_access_key` dan `switch_project`: tolak 403 bila domain user nonaktif atau project di domain lain (kecuali `role == "admin"`).
- [ ] **Step 6: Jalankan** `python -m pytest tests/auth -q` -> PASS. Mutan: hapus cek lintas domain di `add_group_member` dan di `switch_project`; tes terkait harus gagal, lalu pulihkan.

### Task 4: CLI, dokumentasi, regresi penuh

**Files:**
- Modify: `cli/cloudx_cli/commands/auth.py` (`project_create`, `user_create`, kolom list), `docs/` (bagian identity: gunakan file yang sudah menjelaskan domain/RBAC, cari dengan grep `domain`), `tests/` CLI terkait bila ada
- Modify: `docs/releases/v0.7.20.md` (baru, memuat batasan dari spec) dan `VERSION`, `cli/setup.cfg`, `services/pyproject.toml` hanya saat rilis disetujui

- [ ] **Step 1:** `cloudx project create --domain`, `cloudx user create --domain --domain-admin`; list menampilkan `domain_id`.
- [ ] **Step 2:** Dokumentasikan model peran (sistem vs domain) dan batasan dari spec (nama unik global, tanpa quota/billing domain, dashboard).
- [ ] **Step 3:** Jalankan suite penuh `python -m pytest tests --ignore=tests/scripts --ignore=tests/live -q -W ignore` dan `ruff check services cli tests --select F401,F811,F821 --exclude "node_modules,migrations/versions"` -> semua lulus.

### Task 5: Uji live di lab

**Files:** tidak ada perubahan kode; skrip ad-hoc di `%TEMP%`.

- [ ] **Step 1:** Deploy `services/auth` dan `services/shared` ke controller, jalankan `cloudx-db-migrate auth` dari `/opt/cloudx`, restart `cloudx-auth-api`, pastikan token admin lama tetap valid dan admin tetap login.
- [ ] **Step 2:** Buat domain `zzd1`, `zzd2`, project dan user di tiap domain, satu admin domain di `zzd1`. Bukti: admin `zzd1` tidak melihat project/user `zzd2` (404 lewat id), tidak bisa membuat admin sistem, tidak bisa switch ke project `zzd2` (403), dan admin sistem masih melihat semuanya.
- [ ] **Step 3:** Bersihkan: hapus user, project, domain `zzd*` dan token sementara. `router1`, NAT dan FIP tidak berubah.
