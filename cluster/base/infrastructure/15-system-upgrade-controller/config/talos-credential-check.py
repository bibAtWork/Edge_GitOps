"""Export when the upgrade controller's Talos client certificate expires.

cert-manager does not manage this credential, and a Plan that cannot
authenticate looks much like a Plan with nothing to do, so nothing else would
notice it lapsing. Only the certificate in the talosconfig is read, never the
key. The result is one timestamp in VictoriaMetrics for a Grafana rule.
"""
import base64
import os
import re
import sys
import urllib.request
from datetime import datetime, timezone

METRIC = "talos_upgrade_credential_expiry_timestamp_seconds"
# ASN.1 UTCTime and GeneralizedTime, the two forms an X.509 validity date takes.
TIME_FORMATS = {0x17: "%y%m%d%H%M%SZ", 0x18: "%Y%m%d%H%M%SZ"}


def der_value(data, position):
    """-> (tag, start, end) of the DER value at position."""
    tag, length = data[position], data[position + 1]
    start = position + 2
    if length & 0x80:
        size = length & 0x7F
        length = int.from_bytes(data[start:start + size], "big")
        start += size
    if start + length > len(data):
        raise ValueError("the certificate is truncated")
    return tag, start, start + length


def not_after(pem):
    """The notAfter date of one PEM certificate."""
    body = re.search(r"-----BEGIN CERTIFICATE-----(.*?)-----END CERTIFICATE-----", pem, re.S)
    if not body:
        raise ValueError("no PEM certificate")
    der = base64.b64decode(body[1])
    _, certificate, _ = der_value(der, 0)
    _, position, _ = der_value(der, certificate)  # tbsCertificate
    if der[position] == 0xA0:  # optional version
        position = der_value(der, position)[2]
    for _field in ("serialNumber", "signature", "issuer"):
        position = der_value(der, position)[2]
    _, validity, _ = der_value(der, position)
    tag, start, end = der_value(der, der_value(der, validity)[2])  # the second date
    if tag not in TIME_FORMATS:
        raise ValueError("the certificate has no readable notAfter")
    return datetime.strptime(der[start:end].decode(), TIME_FORMATS[tag]).replace(tzinfo=timezone.utc)


def earliest_expiry(talosconfig):
    """The first client certificate to expire among the talosconfig's contexts."""
    certificates = re.findall(r"^\s*crt:\s*([A-Za-z0-9+/=]+)\s*$", talosconfig, re.M)
    if not certificates:
        raise ValueError("the talosconfig holds no client certificate")
    return min(not_after(base64.b64decode(value).decode()) for value in certificates)


def main():
    with open(os.environ["TALOSCONFIG_FILE"], encoding="utf-8") as handle:
        expiry = earliest_expiry(handle.read())
    line = f"{METRIC} {int(expiry.timestamp())}\n"
    request = urllib.request.Request(os.environ["VM_IMPORT_URL"], data=line.encode(), method="POST")
    with urllib.request.urlopen(request, timeout=30):
        pass
    days = (expiry - datetime.now(timezone.utc)).days
    print(f"Talos upgrade credential expires {expiry:%Y-%m-%d}, {days} days from now")
    return 0


if __name__ == "__main__":
    sys.exit(main())
