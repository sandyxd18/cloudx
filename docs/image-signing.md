# Signed images

An image can carry a signature over its bytes, made with the private key of an X.509 certificate. CloudX uses the format
of Glance and Nova, so an image signed for OpenStack works as it is. The signature is checked when the image is uploaded
or its signature changes, and again by the node that reads the image to use it: block-store-worker for every volume made
from the image (also the root volume of a server), compute-worker for a rebuild or a rescue disk.

## The properties

| Property | Value |
|---|---|
| `img_signature` | The signature, base64 |
| `img_signature_hash_method` | `SHA-224`, `SHA-256`, `SHA-384` or `SHA-512` |
| `img_signature_key_type` | `RSA-PSS`, `DSA`, `ECC_SECP384R1`, `ECC_SECP521R1`, `ECC_SECT409K1`, `ECC_SECT409R1`, `ECC_SECT571K1` or `ECC_SECT571R1` |
| `img_signature_certificate_uuid` | Id of a key-manager secret of type `certificate` that holds the signer's certificate (PEM) |

All four are needed. RSA-PSS uses MGF1 with the same hash and the largest salt.

## Sign an image

```bash
# once: a CA and a signing certificate (any CA works; this one is for a lab)
openssl req -x509 -newkey rsa:3072 -nodes -keyout ca.key -out ca.crt -days 365 -subj "/CN=Image CA" \
  -addext "basicConstraints=critical,CA:TRUE" -addext "keyUsage=critical,keyCertSign,cRLSign"
openssl req -newkey rsa:3072 -nodes -keyout signer.key -out signer.csr -subj "/CN=Image signer"
openssl x509 -req -in signer.csr -CA ca.crt -CAkey ca.key -CAcreateserial -out signer.crt -days 365

# both certificates into key-manager (each command prints the secret id)
cloudx secret create image-ca --type certificate --payload-file ca.crt
cloudx secret create image-signer --type certificate --payload-file signer.crt

# sign the image file and upload it with its signature
openssl dgst -sha256 -sign signer.key -sigopt rsa_padding_mode:pss -sigopt rsa_pss_saltlen:max \
  -out cirros.sig cirros.qcow2
cloudx image upload cirros-signed --file cirros.qcow2 --disk-format qcow2 \
  --property img_signature="$(base64 -w0 cirros.sig)" \
  --property img_signature_hash_method=SHA-256 \
  --property img_signature_key_type=RSA-PSS \
  --property img_signature_certificate_uuid=<id of image-signer>
```

For an ECC key, sign with `openssl dgst -sha384 -sign ec.key` and use `ECC_SECP384R1` (the curve of the key).

An image already uploaded is signed with `cloudx image set <image> --property ...` for the four properties. A signature
that does not match is refused (400) and nothing changes; `--unset` on all four removes the signature.

## What image-api checks

- All four properties, the base64 and the names of the method and key type.
- The certificate: it must be a key-manager certificate of the image's project (a service uploading for a project may
  use any), valid now, with a key of the given type.
- The signature against the bytes stored. SHA-256 and SHA-512 use the hashes image-api took at upload; SHA-224 and
  SHA-384 read the image back from the store.

A signed image cannot be converted (`convert_to`, `image convert`): the new bytes would not match the signature. Convert
the file yourself, sign the result and upload that.

## What the nodes check

Before a volume, a base on Ceph, a rebuild disk or a rescue disk is made from a signed image, the node checks the
signature against the bytes it uses. SHA-256 is the image's checksum, which every download into the node's cache is
matched against; another hash method reads the cached file. A failed check leaves the volume in `error` with "image
signature verification failed: ...", and the server it was for in `ERROR`.

`require_signed_images = true` in `block-store-worker.conf` (volumes) and `compute-worker.conf` (rebuild and rescue)
refuses images without a signature on that node. The default is `false`: unsigned images work as before.

## Trusted certificates

A server can name the certificates it trusts for its image, as in Nova:

```bash
cloudx server create web --image cirros-signed --flavor small --network private \
  --trusted-image-certificate <id of image-ca>
```

The image must then be signed, and the signer's certificate must chain to a self-signed root through the listed
certificates: list the root and every intermediate (a chain is not fetched from elsewhere). Each certificate in the
chain must be a valid CA certificate that signed the one below. The caller must be able to read each listed certificate
in key-manager.

The list stays on the server (`trusted_image_certificates`) and is used again for rescue and for a rebuild, which may
name a new list (`server rebuild --trusted-image-certificate`) or drop it (`--no-trusted-image-certificates`, `null`
in the API; the cloud's default then applies). Servers created without a list get the cloud's
`default_trusted_certificate_ids` from `compute-api.conf`, if set. A list cannot be given with `boot_volume`: that
volume was made already.

## The older sign and verify

`POST /images/{ref}/sign` and `GET /images/{ref}/verify` only record and recompute the image's SHA-256 checksum. They
use no key and prove only that the file did not change since; use the properties above for a signature.
