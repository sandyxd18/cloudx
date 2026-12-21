# Metadata Service

`metadata-api` provides Compute-style instance metadata on port `8775`. The service supports EC2-compatible metadata and CloudX metadata.

Main endpoints:

```bash
curl http://localhost:8775/health
curl "http://localhost:8775/latest/meta-data/instance-id?instance_id=<server-id>"
curl "http://localhost:8775/openstack/latest/meta_data.json?instance_id=<server-id>"
curl "http://localhost:8775/openstack/latest/network_data.json?instance_id=<server-id>"
```

Metadata lookup is done in this order: `X-Instance-ID`, query `instance_id`, `X-Networking-Port-ID`, query `port_id`, query `fixed_ip`, then the request's source IP or `X-Forwarded-For`. If nothing is found, the API returns `404` and does not fall back to another instance.

`meta_data.json` contains `uuid`, `name`, `hostname`, `launch_index`, `public_keys`, `meta`, and `devices`. `network_data.json` takes the CIDR, gateway, and DNS from the networking-api port/subnet data.

HTTP user-data returns the instance's user-data if it exists. If it is empty, metadata-api returns a minimal fallback:

```yaml
#cloud-config
package_update: false
```

The NoCloud config-drive is still created when a VM is spawned and is the more reliable fallback for the single-node lab.

## vendor_data2 from other services

`/openstack/latest/vendor_data2.json` has a `static` part (the server's vendor data) and a `dynamic` part. The `dynamic` part always
holds `instance-identity`; the operator can add answers from other services (a billing system, an inventory, a license server) that
cloud-init then reads like any other vendor data:

```ini
# /etc/cloudx/metadata-api/metadata-api.conf (commas or one per line)
metadata_vendor_data2_targets = billing@https://billing.example/cloudx/vm, inventory@http://10.0.0.9:8080/vm
metadata_vendor_data2_token = CHANGE-ME
# metadata_vendor_data2_timeout = 3     seconds for all targets together (they are asked at the same time)
# metadata_vendor_data2_cache = 60      seconds an answer is kept per server; 0 asks on every request
```

Each target gets a `POST` with the identity of the server as JSON (`uuid`, `name`, `hostname`, `project_id`, `instance_type`,
`availability_zone`, `region`, `created_at`, `issued_at`, `fixed_ip`, `mac_address`, `launch_index`), and the token in the header
`X-CloudX-Metadata-Token`: the target should refuse a request without it. Its answer must be a JSON object of at most 64 KiB; it appears
as `dynamic.<name>`. User data, keys and the vendor data of the server are never sent.

A target that is slow, down, redirects, answers an error, something that is not a JSON object, or too much, leaves its part `{}`; the
other parts and the guest's boot are not affected. A failure is remembered for 10 seconds, so a dead target is not asked on every request.
Redirects are not followed. The token is sent as it is: use `https://` for a target that is not on a network you trust. A name that is
not valid (letters, digits, `-` and `_`), is `instance-identity`, or is used twice is ignored, with a warning in the log.

## Identity signed with a certificate

`/openstack/latest/identity` answers `{"document": ..., "signature": ..., "pkcs7": ...}`. `signature` is the HMAC-SHA256 of the document
when `METADATA_HMAC_KEY` is set (only whoever has the key can check it). `pkcs7` is a detached PKCS7 (CMS) signature in PEM, made with a
certificate of the CloudX CA, so anyone with `ca.crt` can check it and nothing secret is shared. It is empty until you set this up:

```bash
# on the machine that holds the CA (docs/internal-tls.md), once per controller or one for all of them
cloudx-manage tls issue --dir ~/cloudx-ca --name metadata --signing        # writes metadata.signing.crt and .key
# on each controller
install -m 644 metadata.signing.crt /etc/cloudx/tls/metadata-identity.crt
install -m 640 -o root -g cloudx metadata.signing.key /etc/cloudx/tls/metadata-identity.key
```

```ini
# /etc/cloudx/metadata-api/metadata-api.conf
metadata_identity_cert = /etc/cloudx/tls/metadata-identity.crt
metadata_identity_key = /etc/cloudx/tls/metadata-identity.key
```

The files are read again when they change: a renewed certificate (it lasts 365 days, `--days`) needs no restart. If a file does not load
or the key does not belong to the certificate, the log says so and the answer is unsigned, not an error. The certificate itself is at
`/openstack/latest/identity/certificate`.

To check a document, write the signature and the document as the service signs it, which is what `json.dumps(document, sort_keys=True)`
gives:

```bash
curl -s http://169.254.169.254/openstack/latest/identity > identity.json
python3 -c 'import json; d=json.load(open("identity.json")); open("sig.pem","w").write(d["pkcs7"]); open("doc.json","w").write(json.dumps(d["document"], sort_keys=True))'
openssl smime -verify -binary -inform PEM -in sig.pem -content doc.json -CAfile ca.crt -out /dev/null    # "Verification successful"
```

The document carries `issued_at`; a verifier decides how old it may be. The signature proves that metadata-api made the document for that
server; it does not prove who is asking (see [metadata-proxy.md](metadata-proxy.md) for how the server is found).
