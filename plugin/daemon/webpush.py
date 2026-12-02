"""Web Push from the daemon (step 2c of the app API): VAPID (RFC 8292) and aes128gcm payload encryption (RFC 8291).

The daemon is stdlib-only, but Web Push needs P-256 (ECDH and ES256) and AES-GCM. Those come from the `cryptography`
package when it is importable; without it, available() is False and nothing is sent (the app keeps pushing itself).
HKDF is plain HMAC-SHA256 from the standard library.

A key pair is the app's: the phone has one subscription, bound to one VAPID public key, so every daemon signs with
the same pair. Keys travel as base64url without padding: the public key is the 65-byte uncompressed point, the
private key the 32-byte scalar (what the `web-push` package's generateVAPIDKeys() gives).
"""
import base64
import hashlib
import hmac
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
except ImportError:  # pragma: no cover - depends on the machine
    ec = None

# Where a subscription may point: the browsers' push services. Anything else is refused, so a paired app can't make
# the daemon post to an address of its choosing.
PUSH_HOSTS = (".googleapis.com", ".push.apple.com", ".push.services.mozilla.com", ".notify.windows.com")
RECORD_SIZE = 4096
TEST_HOSTS = []  # a test daemon's fake push service (http allowed): set by peerlinkd only for a scratch home


def available():
    return ec is not None


def b64d(s):
    s = str(s or "").strip().replace("+", "-").replace("/", "_").rstrip("=")
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def b64e(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def check_key(public, private, subject):
    """Why a VAPID key pair can't be used, or ""."""
    try:
        pub, priv = b64d(public), b64d(private)
    except (ValueError, TypeError):
        return "publicKey and privateKey: base64url"
    if len(pub) != 65 or pub[0] != 4:
        return "publicKey: the 65-byte uncompressed P-256 point, base64url"
    if len(priv) != 32:
        return "privateKey: the 32-byte P-256 private key, base64url"
    if not re.match(r"^(mailto:[^\s@]+@[^\s@]+|https://\S+)$", str(subject or "")):
        return "subject: a mailto: or https: address"
    if available():
        try:
            key = ec.derive_private_key(int.from_bytes(priv, "big"), ec.SECP256R1())
        except ValueError:
            return "privateKey: not a P-256 private key"
        if key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint) != pub:
            return "publicKey doesn't belong to privateKey"
    return ""


def check_subscription(sub):
    """(subscription as stored, "") or (None, why): {endpoint, keys: {p256dh, auth}}, the endpoint a push service's."""
    if not isinstance(sub, dict) or not isinstance(sub.get("keys"), dict):
        return None, "subscription: {endpoint, keys: {p256dh, auth}} (PushSubscription.toJSON())"
    endpoint = str(sub.get("endpoint") or "")
    u = urllib.parse.urlsplit(endpoint)
    host = (u.hostname or "").lower()
    test = host in TEST_HOSTS and u.scheme in ("http", "https")
    if not test and (u.scheme != "https" or not any(host.endswith(h) or host == h[1:] for h in PUSH_HOSTS)) or len(endpoint) > 2000:
        return None, "subscription.endpoint: a browser push service's https address"
    try:
        p256dh, auth = b64d(sub["keys"].get("p256dh")), b64d(sub["keys"].get("auth"))
    except (ValueError, TypeError):
        return None, "subscription.keys: base64url"
    if len(p256dh) != 65 or p256dh[0] != 4 or len(auth) != 16:
        return None, "subscription.keys: p256dh is a 65-byte P-256 point, auth 16 bytes"
    return {"endpoint": endpoint, "keys": {"p256dh": b64e(p256dh), "auth": b64e(auth)}}, ""


def _hkdf(salt, ikm, info, n):
    prk = hmac.new(salt, ikm, hashlib.sha256).digest()
    return hmac.new(prk, info + b"\x01", hashlib.sha256).digest()[:n]


def encrypt(payload, p256dh, auth, salt=None, server_key=None):
    """RFC 8291: the body of a push message carrying `payload` (bytes) to the subscription's keys."""
    ua_pub = b64d(p256dh)
    as_key = server_key or ec.generate_private_key(ec.SECP256R1())
    as_pub = as_key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    shared = as_key.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_pub))
    ikm = _hkdf(b64d(auth), shared, b"WebPush: info\x00" + ua_pub + as_pub, 32)
    salt = salt or os.urandom(16)
    cek = _hkdf(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = _hkdf(salt, ikm, b"Content-Encoding: nonce\x00", 12)
    if len(payload) > RECORD_SIZE - 17 - 86:
        raise ValueError("payload too large for one record")
    cipher = AESGCM(cek).encrypt(nonce, payload + b"\x02", None)
    return salt + RECORD_SIZE.to_bytes(4, "big") + bytes([len(as_pub)]) + as_pub + cipher


def vapid_auth(endpoint, public, private, subject, now=None):
    """RFC 8292: the Authorization header for a push to `endpoint`, signed for 12 hours."""
    u = urllib.parse.urlsplit(endpoint)
    head = b64e(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode())
    claims = b64e(json.dumps({"aud": f"{u.scheme}://{u.netloc}", "exp": int((now or time.time()) + 12 * 3600), "sub": subject},
                             separators=(",", ":")).encode())
    key = ec.derive_private_key(int.from_bytes(b64d(private), "big"), ec.SECP256R1())
    r, s = decode_dss_signature(key.sign(f"{head}.{claims}".encode(), ec.ECDSA(hashes.SHA256())))
    sig = b64e(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
    return f"vapid t={head}.{claims}.{sig}, k={b64e(b64d(public))}"


def topic_of(tag):
    """A push service keeps one undelivered message per Topic: a close replaces the alert it closes."""
    t = re.sub(r"[^A-Za-z0-9_-]", "", str(tag or ""))[:32]
    return t or None


def send(sub, payload, key, ttl=600, urgency="high", topic=None, timeout=15):
    """Push `payload` (a dict, sent as JSON) to one subscription. The push service's status code; 0 when it couldn't be
    reached. 404 and 410 mean the subscription is gone."""
    body = encrypt(json.dumps(payload, separators=(",", ":")).encode(), sub["keys"]["p256dh"], sub["keys"]["auth"])
    headers = {"TTL": str(int(ttl)), "Urgency": urgency, "Content-Encoding": "aes128gcm",
               "Content-Type": "application/octet-stream",
               "Authorization": vapid_auth(sub["endpoint"], key["publicKey"], key["privateKey"], key["subject"])}
    if topic:
        headers["Topic"] = topic
    req = urllib.request.Request(sub["endpoint"], data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status
    except urllib.error.HTTPError as err:
        return err.code
    except (urllib.error.URLError, OSError):
        return 0
