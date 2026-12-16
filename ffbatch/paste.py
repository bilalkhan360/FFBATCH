"""PrivateBin paste reader used by the FitGirl mirror.

FitGirl link pastes are PrivateBin blobs: the ciphertext sits on the server,
the AES key lives only in the URL fragment, and decryption happens in the
browser. To accept such a link we have to do the same work client side.

Format (v2, current):
    adata = [[iv_b64, salt_b64, iter, keysize, tagsize, "aes", "gcm", "zlib"], fmt, ...]
    key   = base58(fragment) padded to 32 null bytes
    aes-gcm(key=PBKDF2-HMAC-SHA256(key, salt, iter), aad=JSON.stringify(adata))
    plaintext = raw-deflate(json)

v1 is also handled: everything lives in a single JSON object, the key is
base64, and the key is literally the fragment string bytes.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import zlib
from urllib.parse import urlparse

PASTE_HOST_HINTS = ("paste.", "pastebin", "privatebin", "0x0.st", "/paste")
B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


class PasteError(RuntimeError):
    pass


def _b58decode(text: str) -> bytes:
    num = 0
    for ch in text:
        idx = B58.find(ch)
        if idx < 0:
            raise PasteError("bad base58 character in key")
        num = num * 58 + idx
    body = num.to_bytes((num.bit_length() + 7) // 8, "big") if num else b""
    pad = len(text) - len(text.lstrip("1"))
    return b"\x00" * pad + body


def _b64(text: str) -> bytes:
    text = text.strip().replace("-", "+").replace("_", "/")
    return base64.b64decode(text + "=" * (-len(text) % 4))


def looks_like_paste(url: str) -> bool:
    """True for PrivateBin-style links: an id plus a fragment key."""
    parsed = urlparse(url)
    if not parsed.netloc or not parsed.fragment:
        return False
    host = (parsed.hostname or "").lower()
    label = host + parsed.path + parsed.query
    if any(h in label for h in PASTE_HOST_HINTS):
        return True
    # bare hosts still count when the shape is "?<id>#<key>"
    return re.match(r"^[?/]?[A-Za-z0-9]{8,}$", parsed.query or parsed.path) is not None


def _id_and_key(url: str) -> tuple[str, str]:
    parsed = urlparse(url)
    frag = parsed.fragment or ""
    if not frag:
        raise PasteError("this paste link has no key part (#...) - copy the full URL")
    text = parsed.query if parsed.query else parsed.path
    m = re.search(r"([A-Za-z0-9]{8,})", text.lstrip("/?"))
    if not m:
        raise PasteError("could not find the paste id in this URL")
    return m.group(1), frag.split("&")[0]


def _api_url(url: str, paste_id: str) -> str:
    parsed = urlparse(url)
    base = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
    base = base.split("?")[0].rstrip("/")
    return f"{base}?{paste_id}"


def _extract_payload(raw: str) -> dict:
    raw = raw.strip()
    if not raw:
        raise PasteError("empty response from paste server")
    try:
        data = json.loads(raw)
    except ValueError:
        raise PasteError("paste server did not return JSON")
    if isinstance(data, dict) and isinstance(data.get("data"), dict):
        data = data["data"]
    if not isinstance(data, dict):
        raise PasteError("unexpected paste payload")
    if str(data.get("status", 0)) not in ("0", "None"):
        raise PasteError(data.get("message") or "paste not found or expired")
    return data


def _inflate(blob: bytes, mode: str) -> str:
    if mode in ("", "none", None):
        return blob.decode("utf-8", "replace")
    for wbits in (-15, 15, 47):
        try:
            return zlib.decompress(blob, wbits).decode("utf-8", "replace")
        except Exception:
            continue
    return blob.decode("utf-8", "replace")


def _decrypt_v2(data: dict, key_text: str) -> str:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    adata = data["adata"]
    spec = adata[0] if isinstance(adata[0], list) else adata
    iv = _b64(spec[0])
    salt = _b64(spec[1])
    iters = int(spec[2])
    ksize = int(spec[3])
    compression = spec[7] if len(spec) > 7 else "zlib"
    ct = _b64(data["ct"])
    aad = json.dumps(adata, separators=(",", ":")).encode()

    key = _b58decode(key_text).rjust(32, b"\x00") if _is_b58(key_text) else key_text.encode()
    dk = hashlib.pbkdf2_hmac("sha256", key, salt, iters, dklen=ksize // 8)
    plain = AESGCM(dk).decrypt(iv, ct, aad)
    return _inflate(plain, compression)


def _is_b58(text: str) -> bool:
    return bool(text) and all(c in B58 for c in text)


def _decrypt_v1(data: dict, key_text: str) -> str:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    iv = base64.b64decode(data["iv"])
    salt = base64.b64decode(data["salt"])
    dk = hashlib.pbkdf2_hmac(
        "sha256", key_text.encode(), salt, int(data["iter"]), dklen=int(data["ks"]) // 8
    )
    plain = AESGCM(dk).decrypt(iv, base64.b64decode(data["ct"]), None)
    return _inflate(plain, data.get("compression", ""))


def decrypt_paste(url: str, transport=None) -> str:
    """Return the decrypted text of a PrivateBin paste."""
    if transport is None:
        from .resolver import _Transport

        transport = _Transport()

    paste_id, key_text = _id_and_key(url)
    api = _api_url(url, paste_id)
    headers = {"Accept": "application/json", "X-Requested-With": "JSONHttpRequest"}
    resp = transport.request("GET", api, headers)
    raw = transport._text(resp)
    data = _extract_payload(raw)

    if data.get("v") == 2 or "adata" in data:
        plain = _decrypt_v2(data, key_text)
    elif "iv" in data and "salt" in data:
        plain = _decrypt_v1(data, key_text)
    else:
        raise PasteError("unsupported paste format")

    try:
        obj = json.loads(plain)
        if isinstance(obj, dict):
            plain = obj.get("paste") or obj.get("comment") or plain
    except ValueError:
        pass
    return plain


def markdown_to_text(text: str) -> str:
    """Flatten the markdown wrappers FitGirl uses around each link."""
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)
    text = re.sub(r"\[([^\]]*)\]\((https?://[^)]+)\)", r"\1 \2", text)
    return text
