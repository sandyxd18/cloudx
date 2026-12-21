"""The internal CA and the node certificates behind `cloudx-manage tls`.

The CA key stays where `init_ca` ran; a node only ever gets `ca.crt`, its own certificate and its own key.
"""
import datetime as dt
import ipaddress
import os
import ssl
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

SYSTEM_BUNDLE = "/etc/ssl/certs/ca-certificates.crt"
WARN_DAYS = 30


def _write(path: Path, data: bytes, mode: int, force: bool) -> None:
    flags = os.O_WRONLY | os.O_CREAT | (os.O_TRUNC if force else os.O_EXCL)
    try:
        fd = os.open(path, flags, mode)   # the mode is set at creation: a key is never readable by others, not even briefly
    except FileExistsError:
        raise FileExistsError(f"{path} exists (use --force to replace it)") from None
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    os.chmod(path, mode)


def _key_pem(key) -> bytes:
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())


def _name(common_name: str, unit: str | None = None) -> x509.Name:
    unit_attr = [x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, unit)] if unit else []
    return x509.Name([x509.NameAttribute(NameOID.ORGANIZATION_NAME, "CloudX"), *unit_attr,
                      x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=5)   # a little back: nodes' clocks are not exact


def init_ca(dir: Path, days: int = 3650, force: bool = False) -> None:
    dir = Path(dir)
    dir.mkdir(parents=True, exist_ok=True)
    if not force and any((dir / n).exists() for n in ("ca.crt", "ca.key")):
        raise FileExistsError(f"a CA already exists in {dir} (use --force to replace it)")
    key = ec.generate_private_key(ec.SECP256R1())
    now = _now()
    cert = (x509.CertificateBuilder().subject_name(_name("CloudX internal CA")).issuer_name(_name("CloudX internal CA"))
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now).not_valid_after(now + dt.timedelta(days=days))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .add_extension(x509.KeyUsage(digital_signature=True, key_cert_sign=True, crl_sign=True, content_commitment=False,
                                         key_encipherment=False, data_encipherment=False, key_agreement=False,
                                         encipher_only=False, decipher_only=False), critical=True)
            .sign(key, hashes.SHA256()))
    _write(dir / "ca.key", _key_pem(key), 0o600, force)
    _write(dir / "ca.crt", cert.public_bytes(serialization.Encoding.PEM), 0o644, force)


def issue(dir: Path, name: str, ips: list[str], dns: list[str], days: int = 365,
          haproxy_pem: bool = False, force: bool = False, libvirt: bool = False, signing: bool = False) -> list[Path]:
    """A node certificate. With `libvirt`: NAME.libvirt.crt/.key for live migration over TLS, both a server and a
    client certificate (libvirtd and QEMU use it on both ends), with OU=libvirt: the unit libvirtd lets in.
    With `signing`: NAME.signing.crt/.key, a certificate that only signs (metadata-api signs the instance identity with it)."""
    if libvirt and signing:
        raise ValueError("a certificate is either for libvirt or for signing")
    dir = Path(dir)
    if not (dir / "ca.crt").exists() or not (dir / "ca.key").exists():
        raise FileNotFoundError(f"no CA in {dir} (run `cloudx-manage tls init-ca --dir {dir}` first)")
    addresses = [ipaddress.ip_address(ip) for ip in ips]   # ValueError for anything that is not an address
    sans: list[x509.GeneralName] = [x509.DNSName(n) for n in dict.fromkeys([name, *dns])]
    sans += [x509.IPAddress(a) for a in dict.fromkeys(addresses)]
    ca_cert = x509.load_pem_x509_certificate((dir / "ca.crt").read_bytes())
    ca_key = serialization.load_pem_private_key((dir / "ca.key").read_bytes(), None)
    stem = f"{name}.libvirt" if libvirt else f"{name}.signing" if signing else name
    targets = [dir / f"{stem}.crt", dir / f"{stem}.key"] + ([dir / f"{stem}.pem"] if haproxy_pem else [])
    if not force:
        for t in targets:
            if t.exists():
                raise FileExistsError(f"{t} exists (use --force to replace it)")
    key = ec.generate_private_key(ec.SECP256R1())
    now = _now()
    usages = [x509.oid.ExtendedKeyUsageOID.SERVER_AUTH] + ([x509.oid.ExtendedKeyUsageOID.CLIENT_AUTH] if libvirt else [])
    if signing:
        usages = [x509.oid.ExtendedKeyUsageOID.EMAIL_PROTECTION]   # what `openssl smime -verify` wants, and nothing a TLS peer accepts
    builder = (x509.CertificateBuilder().subject_name(_name(name, "libvirt" if libvirt else None)).issuer_name(ca_cert.subject)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now).not_valid_after(now + dt.timedelta(days=days))
            .add_extension(x509.SubjectAlternativeName(sans), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            # Python 3.13+ verifies strictly and refuses a chain without these identifiers
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_cert.public_key()), critical=False)
            .add_extension(x509.ExtendedKeyUsage(usages), critical=False))
    if signing:
        builder = builder.add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False, key_encipherment=False,
                                                      data_encipherment=False, key_agreement=False, key_cert_sign=False, crl_sign=False,
                                                      encipher_only=False, decipher_only=False), critical=True)
    cert = builder.sign(ca_key, hashes.SHA256())
    cert_pem = cert.public_bytes(serialization.Encoding.PEM)
    _write(targets[0], cert_pem, 0o644, force)
    _write(targets[1], _key_pem(key), 0o600, force)
    if haproxy_pem:   # HAProxy wants certificate, chain and key in one file
        _write(targets[2], cert_pem + ca_cert.public_bytes(serialization.Encoding.PEM) + _key_pem(key), 0o600, force)
    return targets


def make_bundle(ca_crt: Path, out: Path, system_bundle: Path | None = None) -> None:
    """System CAs plus the internal one: a call to a public host (an image URL) keeps verifying."""
    if system_bundle is None:
        system_bundle = Path(ssl.get_default_verify_paths().cafile or SYSTEM_BUNDLE)
    system = Path(system_bundle).read_text() if Path(system_bundle).exists() else ""
    ca = Path(ca_crt).read_text()
    Path(out).write_text(system.rstrip("\n") + ("\n" if system else "") + ca.rstrip("\n") + "\n")
    os.chmod(out, 0o644)


def status(tls_dir: Path, now: dt.datetime | None = None, warn_days: int = WARN_DAYS) -> tuple[list[str], int]:
    tls_dir = Path(tls_dir)
    now = now or dt.datetime.now(dt.timezone.utc)
    lines, code = [], 0
    for fname in ("ca.crt", "node.crt"):
        path = tls_dir / fname
        if not path.exists():
            lines.append(f"{fname}: missing")
            code = 1 if fname == "node.crt" and (tls_dir / "enabled").exists() else code
            continue
        cert = x509.load_pem_x509_certificate(path.read_bytes())
        left = (cert.not_valid_after_utc - now).days
        names = ""
        try:
            ext = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
            names = ", names " + ", ".join(str(n.value) for n in ext)
        except x509.ExtensionNotFound:
            pass
        line = f"{fname}: {cert.subject.rfc4514_string()}{names}, "
        line += f"EXPIRED {-left} days ago" if left < 0 else f"expires in {left} days"
        if left < warn_days:
            code = 1
        if fname == "node.crt":
            key_path = tls_dir / "node.key"
            if not key_path.exists():
                line += ", KEY MISSING"
                code = 1
            else:
                key = serialization.load_pem_private_key(key_path.read_bytes(), None)
                if key.public_key().public_numbers() == cert.public_key().public_numbers():
                    line += ", key matches"
                else:
                    line += ", KEY DOES NOT MATCH"
                    code = 1
        lines.append(line)
    lines.append(f"ca-bundle.pem: {'present' if (tls_dir / 'ca-bundle.pem').exists() else 'missing'}")
    lines.append(f"enabled: {'yes' if (tls_dir / 'enabled').exists() else 'no'}")
    return lines, code
