"""Cryptographic primitives for BUAA protocols (2026 verified algorithms).

Covers:
1. Wengine WebVPN (`d.buaa.edu.cn`) AES-128-CFB URL encoder/decoder.
2. Boya (`bykc.buaa.edu.cn`) AES-128-ECB + RSA-PKCS1v15 envelope encryption.
3. SPOC (`spoc.buaa.edu.cn/spocnewht`) AES-128-CBC request body encryption.
4. Library seat booking (`booking.lib.buaa.edu.cn`) date-keyed AES-128-CBC.
5. Venue/CGYY (`cgyy.buaa.edu.cn`) MD5 request signature.
6. Dormitory (`gy.buaa.edu.cn`) MD5 accessKey.
7. Campus gateway SRun (`gw.buaa.edu.cn`) XXTEA XEncode + custom Base64 + HMAC-MD5 + SHA-1.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import string
import urllib.parse
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from cryptography.hazmat.primitives import padding as sym_padding
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding as asym_padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

try:
    from cryptography.hazmat.decrepit.ciphers.modes import CFB as _AES_CFB
except ImportError:  # pragma: no cover
    _AES_CFB = modes.CFB  # type: ignore[assignment]

from buaa_cli.errors import ApiError, InvalidArgumentError
from buaa_cli.formatting import CST

# ---------------------------------------------------------------------------
# 1. Wengine WebVPN (d.buaa.edu.cn) AES-128-CFB
# ---------------------------------------------------------------------------

WEBVPN_HOST = "d.buaa.edu.cn"
WEBVPN_KEY = b"wrdvpnisthebest!"
WEBVPN_IV = b"wrdvpnisthebest!"
WEBVPN_IV_HEX = WEBVPN_IV.hex()


def _aes_cfb128_encrypt_host(host: str, *, key: bytes = WEBVPN_KEY, iv: bytes = WEBVPN_IV) -> str:
    """Encrypt hostname with Wengine AES-128-CFB (128-bit segment, zero-padded to 16B)."""
    raw = host.encode("utf-8")
    pad_len = (16 - (len(raw) % 16)) % 16
    padded = raw + (b"\x00" * pad_len)
    cipher = Cipher(algorithms.AES(key), _AES_CFB(iv))
    enc = cipher.encryptor()
    ct = enc.update(padded) + enc.finalize()
    return iv.hex() + ct[: len(raw)].hex()


def _aes_cfb128_decrypt_host(cipher_hex: str, *, key: bytes = WEBVPN_KEY) -> str:
    """Decode `<32-hex-iv><host-ct-hex>` back to plaintext hostname."""
    if len(cipher_hex) <= 32 or len(cipher_hex) % 2 != 0:
        raise InvalidArgumentError(f"无效的 WebVPN 编码主机：{cipher_hex}")
    try:
        iv = bytes.fromhex(cipher_hex[:32])
        ct = bytes.fromhex(cipher_hex[32:])
    except ValueError as exc:
        raise InvalidArgumentError(f"无效的 WebVPN 十六进制主机：{cipher_hex}") from exc
    pad_len = (16 - (len(ct) % 16)) % 16
    cipher = Cipher(algorithms.AES(key), _AES_CFB(iv))
    dec = cipher.decryptor()
    pt = dec.update(ct + (b"\x00" * pad_len)) + dec.finalize()
    return pt[: len(ct)].decode("utf-8")


def to_webvpn_url(
    url: str,
    *,
    gateway_host: str = WEBVPN_HOST,
    key: bytes = WEBVPN_KEY,
    iv: bytes = WEBVPN_IV,
) -> str:
    """Convert an upstream BUAA URL into its `d.buaa.edu.cn` Wengine WebVPN form."""
    parsed = urllib.parse.urlsplit(url)
    scheme = (parsed.scheme or "https").lower()
    host = parsed.hostname
    if not host:
        raise InvalidArgumentError(f"无法编码缺少主机名的 URL：{url}")
    if host.lower() == gateway_host.lower():
        return url

    proto = scheme
    if parsed.port is not None:
        default_port = 443 if scheme == "https" else 80
        if parsed.port != default_port:
            proto = f"{scheme}-{parsed.port}"

    encoded_host = _aes_cfb128_encrypt_host(host, key=key, iv=iv)
    path = parsed.path or "/"
    if not path.startswith("/"):
        path = "/" + path
    result = f"https://{gateway_host}/{proto}/{encoded_host}{path}"
    if parsed.query:
        result += f"?{parsed.query}"
    if parsed.fragment:
        result += f"#{parsed.fragment}"
    return result


def from_webvpn_url(
    url: str,
    *,
    gateway_host: str = WEBVPN_HOST,
    key: bytes = WEBVPN_KEY,
) -> str:
    """Unwrap a `d.buaa.edu.cn/<proto>/<hex>/...` URL back to its original upstream URL."""
    parsed = urllib.parse.urlsplit(url)
    if (parsed.hostname or "").lower() != gateway_host.lower():
        return url
    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) < 2:
        return url
    proto_part, cipher_hex = parts[0], parts[1]
    if "-" in proto_part:
        scheme, _, port_str = proto_part.partition("-")
        if not port_str.isdigit():
            return url
        port_suffix = f":{port_str}"
    else:
        scheme = proto_part
        port_suffix = ""
    if scheme not in ("http", "https", "ws", "wss"):
        return url

    host = _aes_cfb128_decrypt_host(cipher_hex, key=key)
    rest = "/" + "/".join(parts[2:]) if len(parts) > 2 else "/"
    if parsed.path.endswith("/") and not rest.endswith("/"):
        rest += "/"
    out = f"{scheme}://{host}{port_suffix}{rest}"
    if parsed.query:
        out += f"?{parsed.query}"
    if parsed.fragment:
        out += f"#{parsed.fragment}"
    return out


# ---------------------------------------------------------------------------
# 2. Boya (`bykc.buaa.edu.cn`) AES-128-ECB + RSA PKCS#1 v1.5
# ---------------------------------------------------------------------------

BOYA_RSA_PUBLIC_KEY_PEM = (
    "-----BEGIN PUBLIC KEY-----\n"
    "MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQDlHMQ3B5GsWnCe7Nlo1YiG/YmH\n"
    "dlOiKOST5aRm4iaqYSvhvWmwcigoyWTM+8bv2+sf6nQBRDWTY4KmNV7DBk1eDnTI\n"
    "Qo6ENA31k5/tYCLEXgjPbEjCK9spiyB62fCT6cqOhbamJB0lcDJRO6Vo1m3dy+fD\n"
    "0jbxfDVBBNtyltIsDQIDAQAB\n"
    "-----END PUBLIC KEY-----"
)


def _aes_ecb_encrypt(plaintext: bytes, key: bytes) -> bytes:
    padder = sym_padding.PKCS7(128).padder()
    padded = padder.update(plaintext) + padder.finalize()
    cipher = Cipher(algorithms.AES(key), modes.ECB())
    enc = cipher.encryptor()
    return enc.update(padded) + enc.finalize()


def _aes_ecb_decrypt(ciphertext: bytes, key: bytes) -> bytes:
    cipher = Cipher(algorithms.AES(key), modes.ECB())
    dec = cipher.decryptor()
    padded = dec.update(ciphertext) + dec.finalize()
    unpadder = sym_padding.PKCS7(128).unpadder()
    return unpadder.update(padded) + unpadder.finalize()


def boya_encrypt_request(
    payload: Any,
    *,
    aes_key: bytes | None = None,
    public_key_pem: str = BOYA_RSA_PUBLIC_KEY_PEM,
) -> tuple[str, str, str, bytes]:
    """Build Boya encrypted body (JSON string), `Ak`, `Sk` headers and the AES key used."""
    if aes_key is None:
        alphabet = string.ascii_letters + string.digits
        aes_key = "".join(secrets.choice(alphabet) for _ in range(16)).encode("ascii")
    if len(aes_key) != 16:
        raise InvalidArgumentError("博雅 AES 密钥必须为 16 字节。")

    pub = serialization.load_pem_public_key(public_key_pem.encode("ascii"))
    ak_bytes = pub.encrypt(aes_key, asym_padding.PKCS1v15())  # type: ignore[union-attr]
    ak = base64.b64encode(ak_bytes).decode("ascii")

    raw_json = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    sha1_hex = hashlib.sha1(raw_json).hexdigest().encode("ascii")
    sk_bytes = pub.encrypt(sha1_hex, asym_padding.PKCS1v15())  # type: ignore[union-attr]
    sk = base64.b64encode(sk_bytes).decode("ascii")

    body_b64 = base64.b64encode(_aes_ecb_encrypt(raw_json, aes_key)).decode("ascii")
    return body_b64, ak, sk, aes_key


def boya_decrypt_response(raw_body: bytes, aes_key: bytes) -> Any:
    """Decrypt Boya Base64-wrapped AES-128-ECB response into JSON object."""
    text = raw_body.decode("utf-8", errors="replace").strip()
    if text.startswith('"') and text.endswith('"'):
        text = text[1:-1]
    try:
        ct = base64.b64decode(text)
        pt = _aes_ecb_decrypt(ct, aes_key)
        return json.loads(pt.decode("utf-8"))
    except Exception as exc:
        raise ApiError(f"博雅响应解密或 JSON 解析失败：{exc}") from exc


# ---------------------------------------------------------------------------
# 3. SPOC (`spocnewht`) AES-128-CBC
# ---------------------------------------------------------------------------

SPOC_AES_KEY = b"inco12345678ocni"
SPOC_AES_IV = b"ocni12345678inco"


def spoc_encrypt_param(payload: Any) -> dict[str, str]:
    """Encrypt SPOC JSON body into `{\"param\": \"<base64>\"}`."""
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    padder = sym_padding.PKCS7(128).padder()
    padded = padder.update(raw) + padder.finalize()
    cipher = Cipher(algorithms.AES(SPOC_AES_KEY), modes.CBC(SPOC_AES_IV))
    enc = cipher.encryptor()
    ct = enc.update(padded) + enc.finalize()
    return {"param": base64.b64encode(ct).decode("ascii")}


def spoc_decrypt_param(param_b64: str) -> Any:
    ct = base64.b64decode(param_b64)
    cipher = Cipher(algorithms.AES(SPOC_AES_KEY), modes.CBC(SPOC_AES_IV))
    dec = cipher.decryptor()
    padded = dec.update(ct) + dec.finalize()
    unpadder = sym_padding.PKCS7(128).unpadder()
    pt = unpadder.update(padded) + unpadder.finalize()
    return json.loads(pt.decode("utf-8"))


# ---------------------------------------------------------------------------
# 4. Library seat booking (`booking.lib.buaa.edu.cn`) AES-128-CBC
# ---------------------------------------------------------------------------

LIBBOOK_AES_IV = b"ZZWBKJ_ZHIHUAWEI"


def libbook_encrypt_reserve(
    *,
    seat_id: str,
    segment: str,
    day: str,
    start_time: str = "",
    end_time: str = "",
) -> str:
    """Encrypt library seat reservation body with date-derived AES-128-CBC key."""
    digits = "".join(ch for ch in day if ch.isdigit())
    if len(digits) != 8:
        raise InvalidArgumentError(f"预约日期格式无效（应为 YYYY-MM-DD）：{day}")
    key = f"{digits}{digits[::-1]}".encode("ascii")
    body = json.dumps(
        {
            "seat_id": seat_id,
            "segment": segment,
            "day": day,
            "start_time": start_time,
            "end_time": end_time,
        },
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    padder = sym_padding.PKCS7(128).padder()
    padded = padder.update(body) + padder.finalize()
    cipher = Cipher(algorithms.AES(key), modes.CBC(LIBBOOK_AES_IV))
    enc = cipher.encryptor()
    return base64.b64encode(enc.update(padded) + enc.finalize()).decode("ascii")


# ---------------------------------------------------------------------------
# 5. Venue / CGYY (`cgyy.buaa.edu.cn`) MD5 signature
# ---------------------------------------------------------------------------

CGYY_APP_KEY = "8fceb735082b5a529312040b58ea780b"
CGYY_SIGN_PREFIX = "c640ca392cd45fb3a55b00a63a86c618"


def cgyy_sign(
    path: str,
    params: Mapping[str, Any],
    timestamp_ms: int,
    *,
    prefix: str = CGYY_SIGN_PREFIX,
) -> str:
    """Compute CGYY MD5 request signature per 2026 UBAA parity specification."""
    norm_path = path if path.startswith("/") else f"/{path}"
    items: list[str] = []
    for k in sorted(params.keys()):
        v = params[k]
        if v is None or isinstance(v, list | dict):
            continue
        s = str(v)
        if s == "":
            continue
        items.append(f"{k}{s}")
    material = f"{prefix}{norm_path}{''.join(items)}{timestamp_ms} {prefix}"
    return hashlib.md5(material.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 6. Dormitory (`gy.buaa.edu.cn`) accessKey
# ---------------------------------------------------------------------------


def dorm_access_key(personsn: str, *, now: datetime | None = None) -> str:
    """Compute `MD5(personsn + \"SQ\" + yyyyMMddHHmmss)` in Asia/Shanghai."""
    dt = (now or datetime.now(CST)).astimezone(CST)
    stamp = dt.strftime("%Y%m%d%H%M%S")
    return hashlib.md5(f"{personsn}SQ{stamp}".encode()).hexdigest()


# ---------------------------------------------------------------------------
# 7. Campus gateway SRun (`gw.buaa.edu.cn`) XEncode + HMAC-MD5 + SHA-1
# ---------------------------------------------------------------------------

SRUN_CUSTOM_ALPHABET = "LVoJPiCN2R8G90yg+hmFHuacZ1OWMnrsSTXkYpUq/3dlbfKwv6xztjI7DeBE45QA"
_STD_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
_SRUN_TRANS = str.maketrans(_STD_ALPHABET, SRUN_CUSTOM_ALPHABET)


def _str_to_u32_vec(data: bytes, *, include_len: bool) -> list[int]:
    vec: list[int] = []
    for i in range(0, len(data), 4):
        chunk = data[i : i + 4]
        val = 0
        for j, b in enumerate(chunk):
            val |= b << (8 * j)
        vec.append(val)
    if include_len:
        vec.append(len(data))
    return vec


def srun_xencode(payload: bytes, token: bytes) -> str:
    """Encode SRun `info` JSON bytes with XXTEA + custom Base64 + `{SRBX1}` prefix."""
    if not payload:
        return ""
    v = _str_to_u32_vec(payload, include_len=True)
    k = _str_to_u32_vec(token, include_len=False)
    while len(k) < 4:
        k.append(0)
    n = len(v) - 1
    z = v[n]
    c = 0x9E3779B9
    q = 6 + 52 // (n + 1)
    d = 0
    mask = 0xFFFFFFFF

    for _ in range(q):
        d = (d + c) & mask
        e = (d >> 2) & 3
        for p in range(n):
            y = v[p + 1]
            m = ((z >> 5) ^ ((y << 2) & mask))
            m = (m + (((y >> 3) ^ ((z << 4) & mask)) ^ (d ^ y))) & mask
            m = (m + (k[(p & 3) ^ e] ^ z)) & mask
            v[p] = (v[p] + m) & mask
            z = v[p]
        y = v[0]
        m = ((z >> 5) ^ ((y << 2) & mask))
        m = (m + (((y >> 3) ^ ((z << 4) & mask)) ^ (d ^ y))) & mask
        m = (m + (k[(n & 3) ^ e] ^ z)) & mask
        v[n] = (v[n] + m) & mask
        z = v[n]

    out = bytearray()
    for word in v:
        out.append(word & 0xFF)
        out.append((word >> 8) & 0xFF)
        out.append((word >> 16) & 0xFF)
        out.append((word >> 24) & 0xFF)

    std_b64 = base64.b64encode(bytes(out)).decode("ascii")
    return "{SRBX1}" + std_b64.translate(_SRUN_TRANS)


def srun_sign_login(
    *,
    username: str,
    password: str,
    ip: str,
    ac_id: str,
    token: str,
) -> dict[str, str]:
    """Build SRun `info`, `hmd5` password and `chksum` fields."""
    info_json = json.dumps(
        {
            "username": username,
            "password": password,
            "ip": ip,
            "acid": ac_id,
            "enc_ver": "srun_bx1",
        },
        separators=(",", ":"),
    ).encode("utf-8")
    info = srun_xencode(info_json, token.encode("utf-8"))
    hmd5 = hmac.new(token.encode("utf-8"), password.encode("utf-8"), hashlib.md5).hexdigest()
    chk_src = f"{token}{username}{token}{hmd5}{token}{ac_id}{token}{ip}{token}200{token}1{token}{info}"
    chksum = hashlib.sha1(chk_src.encode("utf-8")).hexdigest()
    return {
        "info": info,
        "password_md5": f"{{MD5}}{hmd5}",
        "chksum": chksum,
    }
