"""Unit tests for all BUAA cryptographic primitives."""

from __future__ import annotations

import base64
import json
from datetime import datetime

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding as asym_padding
from cryptography.hazmat.primitives.asymmetric import rsa

from buaa_cli.crypto import (
    boya_decrypt_response,
    boya_encrypt_request,
    cgyy_sign,
    dorm_access_key,
    from_webvpn_url,
    libbook_encrypt_reserve,
    spoc_decrypt_param,
    spoc_encrypt_param,
    srun_sign_login,
    srun_xencode,
    to_webvpn_url,
)
from buaa_cli.errors import InvalidArgumentError
from buaa_cli.formatting import CST


def test_wengine_webvpn_roundtrip_and_port() -> None:
    urls = [
        "https://bykc.buaa.edu.cn/sscv/cas/login",
        "https://judge.buaa.edu.cn/courselist.jsp?courseID=0",
        "https://iclass.buaa.edu.cn:8346/?type=jumpMyCenter#top",
        "http://icw.buaa.edu.cn/checkbuaa.aspx",
    ]
    for original in urls:
        wrapped = to_webvpn_url(original)
        assert wrapped.startswith("https://d.buaa.edu.cn/")
        assert "77726476706e69737468656265737421" in wrapped
        assert from_webvpn_url(wrapped) == original

    # Known BUAA reference vector for bykc.buaa.edu.cn from buaa-api
    wrapped_bykc = to_webvpn_url("https://bykc.buaa.edu.cn/sscv/cas/login")
    assert (
        wrapped_bykc
        == "https://d.buaa.edu.cn/https/77726476706e69737468656265737421f2ee4a9f69327d517f468ca88d1b203b/sscv/cas/login"
    )
    # Already wrapped URL stays idempotent
    assert to_webvpn_url(wrapped_bykc) == wrapped_bykc


def test_boya_aes_rsa_roundtrip() -> None:
    priv = rsa.generate_private_key(public_exponent=65537, key_size=1024)
    pub_pem = priv.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("ascii")

    payload = {"pageNumber": 1, "pageSize": 20}
    body_b64, ak, sk, aes_key = boya_encrypt_request(payload, public_key_pem=pub_pem)
    assert len(aes_key) == 16

    recovered_key = priv.decrypt(base64.b64decode(ak), asym_padding.PKCS1v15())
    assert recovered_key == aes_key

    recovered_sha1 = priv.decrypt(base64.b64decode(sk), asym_padding.PKCS1v15()).decode("ascii")
    assert len(recovered_sha1) == 40

    # Decrypting the encrypted body as if returned by server yields original JSON
    decrypted = boya_decrypt_response(json.dumps(body_b64).encode("utf-8"), aes_key)
    assert decrypted == payload

    # Also verify encryption with the production BUAA Boya RSA public key works
    b2, ak2, sk2, k2 = boya_encrypt_request({"courseId": 1001})
    assert b2 and ak2 and sk2 and len(k2) == 16


def test_spoc_aes_cbc_roundtrip() -> None:
    src = {"sqlid": "17275975753144ed8d6fe15425677f752c936d97de1bab76"}
    enc = spoc_encrypt_param(src)
    assert "param" in enc
    assert spoc_decrypt_param(enc["param"]) == src


def test_libbook_encrypt_reserve() -> None:
    ct = libbook_encrypt_reserve(seat_id="101", segment="202", day="2026-12-29")
    assert len(base64.b64decode(ct)) % 16 == 0
    with pytest.raises(InvalidArgumentError):
        libbook_encrypt_reserve(seat_id="101", segment="202", day="invalid-date")


def test_cgyy_sign_deterministic_and_skips_empty() -> None:
    s1 = cgyy_sign("/api/orders/mine", {"page": 0, "size": 10, "empty": "", "skip": None}, 1700000000000)
    s2 = cgyy_sign("api/orders/mine", {"size": 10, "page": 0}, 1700000000000)
    assert s1 == s2
    assert len(s1) == 32


def test_dorm_access_key() -> None:
    fixed = datetime(2026, 12, 29, 8, 30, 0, tzinfo=CST)
    k1 = dorm_access_key("SYNTH0001", now=fixed)
    k2 = dorm_access_key("SYNTH0001", now=fixed)
    assert k1 == k2 and len(k1) == 32


def test_srun_xencode_and_sign() -> None:
    enc = srun_xencode(b'{"username":"u","ip":"10.0.0.1"}', b"challenge-token")
    assert enc.startswith("{SRBX1}")
    signed = srun_sign_login(
        username="SYNTH0001",
        password="synthetic-password",
        ip="10.200.1.2",
        ac_id="1",
        token="abcdef123456",
    )
    assert signed["info"].startswith("{SRBX1}")
    assert signed["password_md5"].startswith("{MD5}")
    assert len(signed["chksum"]) == 40
