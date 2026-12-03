"""Вход по отпечатку пальца / Face ID (WebAuthn, платформенный аутентификатор телефона).

Отпечаток никогда не покидает телефон: телефон подписывает случайный «вызов» сервера
ключом, который хранится в защищённом чипе и открывается только отпечатком.
Сервер проверяет подпись открытым ключом, сохранённым при включении функции.
Зависимость: cryptography (ставится вместе с aiogram/aiohttp; есть в requirements.txt).
"""
import base64
import hashlib
import json
import os
import struct
import time

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa

CHALLENGE_TTL = 120
_challenges: dict[str, tuple[bytes, float]] = {}


def b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def unb64u(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


# ---------- минимальный CBOR-декодер (RFC 8949), достаточный для WebAuthn ----------
def cbor_decode(data: bytes, pos: int = 0):
    ib = data[pos]
    mt, ai = ib >> 5, ib & 31
    pos += 1
    if ai < 24:
        val = ai
    elif ai == 24:
        val = data[pos]; pos += 1
    elif ai == 25:
        val = struct.unpack(">H", data[pos:pos + 2])[0]; pos += 2
    elif ai == 26:
        val = struct.unpack(">I", data[pos:pos + 4])[0]; pos += 4
    elif ai == 27:
        val = struct.unpack(">Q", data[pos:pos + 8])[0]; pos += 8
    else:
        raise ValueError("CBOR: неподдерживаемая длина")
    if mt == 0:
        return val, pos
    if mt == 1:
        return -1 - val, pos
    if mt == 2:
        return data[pos:pos + val], pos + val
    if mt == 3:
        return data[pos:pos + val].decode(), pos + val
    if mt == 4:
        out = []
        for _ in range(val):
            item, pos = cbor_decode(data, pos)
            out.append(item)
        return out, pos
    if mt == 5:
        out = {}
        for _ in range(val):
            k, pos = cbor_decode(data, pos)
            v, pos = cbor_decode(data, pos)
            out[k] = v
        return out, pos
    if mt == 7:
        return {20: False, 21: True, 22: None}.get(ai, None), pos
    raise ValueError("CBOR: неподдерживаемый тип")


# ---------- вызовы ----------
def new_challenge(key: str) -> str:
    ch = os.urandom(32)
    _challenges[key] = (ch, time.time() + CHALLENGE_TTL)
    for k in [k for k, (_, exp) in _challenges.items() if exp < time.time()]:
        _challenges.pop(k, None)
    return b64u(ch)


def _take_challenge(key: str) -> bytes:
    ch, exp = _challenges.pop(key, (None, 0))
    if not ch or exp < time.time():
        raise ValueError("Время подтверждения истекло, попробуйте ещё раз")
    return ch


def _check_client_data(cdj: bytes, typ: str, challenge: bytes, origin: str):
    cd = json.loads(cdj)
    if cd.get("type") != typ:
        raise ValueError("Неверный тип ответа")
    if unb64u(cd.get("challenge", "")) != challenge:
        raise ValueError("Неверный вызов")
    if cd.get("origin") != origin:
        raise ValueError(f"Неверный адрес: {cd.get('origin')}")


def _parse_auth_data(ad: bytes, rp_id: str, need_cred=False):
    if len(ad) < 37:
        raise ValueError("Короткие данные аутентификатора")
    if ad[:32] != hashlib.sha256(rp_id.encode()).digest():
        raise ValueError("Ключ создан для другого сайта")
    flags = ad[32]
    if not flags & 0x01:
        raise ValueError("Нет подтверждения присутствия")
    if not flags & 0x04:
        raise ValueError("Телефон не проверил отпечаток/лицо")
    counter = struct.unpack(">I", ad[33:37])[0]
    res = {"counter": counter}
    if need_cred:
        if not flags & 0x40:
            raise ValueError("Нет данных ключа")
        p = 37 + 16
        ln = struct.unpack(">H", ad[p:p + 2])[0]
        p += 2
        res["cred_id"] = ad[p:p + ln]
        cose, _ = cbor_decode(ad, p + ln)
        res["public_pem"] = _cose_to_pem(cose)
    return res


def _cose_to_pem(cose: dict) -> str:
    kty = cose.get(1)
    if kty == 2:  # EC2, P-256
        x, y = cose[-2], cose[-3]
        pub = ec.EllipticCurvePublicNumbers(int.from_bytes(x, "big"), int.from_bytes(y, "big"),
                                            ec.SECP256R1()).public_key()
    elif kty == 3:  # RSA
        pub = rsa.RSAPublicNumbers(int.from_bytes(cose[-2], "big"), int.from_bytes(cose[-1], "big")).public_key()
    else:
        raise ValueError("Неподдерживаемый тип ключа")
    return pub.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()


# ---------- регистрация (включить вход по отпечатку на этом телефоне) ----------
def registration_options(key: str, rp_id: str, user_name: str) -> dict:
    return {
        "challenge": new_challenge(key),
        "rp": {"id": rp_id, "name": "NOZIM $"},
        "user": {"id": b64u(hashlib.sha256(key.encode()).digest()[:16]), "name": user_name, "displayName": user_name},
        "pubKeyCredParams": [{"type": "public-key", "alg": -7}, {"type": "public-key", "alg": -257}],
        "authenticatorSelection": {"authenticatorAttachment": "platform", "userVerification": "required",
                                   "residentKey": "discouraged"},
        "attestation": "none",
        "timeout": CHALLENGE_TTL * 1000,
    }


def verify_registration(key: str, rp_id: str, origin: str, resp: dict) -> dict:
    ch = _take_challenge(key)
    cdj = unb64u(resp["clientDataJSON"])
    _check_client_data(cdj, "webauthn.create", ch, origin)
    att, _ = cbor_decode(unb64u(resp["attestationObject"]))
    info = _parse_auth_data(att["authData"], rp_id, need_cred=True)
    return {"cred_id": b64u(info["cred_id"]), "public_pem": info["public_pem"], "counter": info["counter"]}


# ---------- вход по отпечатку ----------
def assertion_options(key: str, rp_id: str, cred_id: str) -> dict:
    return {"challenge": new_challenge(key), "rpId": rp_id, "userVerification": "required",
            "allowCredentials": [{"type": "public-key", "id": cred_id}], "timeout": CHALLENGE_TTL * 1000}


def verify_assertion(key: str, rp_id: str, origin: str, resp: dict, cred_id: str, public_pem: str,
                     old_counter: int) -> int:
    if resp.get("id") != cred_id:
        raise ValueError("Ключ другого устройства")
    ch = _take_challenge(key)
    cdj = unb64u(resp["clientDataJSON"])
    _check_client_data(cdj, "webauthn.get", ch, origin)
    ad = unb64u(resp["authenticatorData"])
    info = _parse_auth_data(ad, rp_id)
    signed = ad + hashlib.sha256(cdj).digest()
    sig = unb64u(resp["signature"])
    pub = serialization.load_pem_public_key(public_pem.encode())
    try:
        if isinstance(pub, ec.EllipticCurvePublicKey):
            pub.verify(sig, signed, ec.ECDSA(hashes.SHA256()))
        else:
            pub.verify(sig, signed, padding.PKCS1v15(), hashes.SHA256())
    except InvalidSignature:
        raise ValueError("Подпись не прошла проверку")
    if info["counter"] and old_counter and info["counter"] <= old_counter:
        raise ValueError("Подозрение на копию ключа (счётчик не вырос)")
    return info["counter"]
