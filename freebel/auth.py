"""freebel.auth — Microsoft Account & Xbox Live pre-authentication for WineGDK.

Adapted from Wyze3306/BedrockOnLinux (bol/auth.py) with zero-dependency OpenSSL CLI
EC P-256 fallback so Xbox Live pre-auth works on distros without python3-cryptography.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid as _uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from .config import DATA, MSA_CLIENT_ID, MSA_CONNECT, MSA_DIR, MSA_SCOPE, MSA_TOKEN, WINEGDK_REG
from .log import info, ok, warn
from .util import http_post_form
from .wine_registry import reg_delete, reg_sz, update_prefix_registry

PREAUTH_DIR = DATA / "winegdk-preauth"
PREAUTH_DEVICE = PREAUTH_DIR / "device.json"

_XBOX_SUBMICROSECOND_FRACTION = re.compile(r"(\.\d{6})\d+(?=(?:Z|[+-]\d{2}:\d{2})?$)")
_WINEGDK_EXPIRY_EPOCH_FIELDS = {
    "user_token_expiry": "user_token_expiry_epoch",
    "xbl_token_expiry": "xbl_token_expiry_epoch",
    "achievements_expiry": "achievements_expiry_epoch",
    "sisu_expiry": "sisu_expiry_epoch",
    "mp_expiry": "mp_expiry_epoch",
    "realms_expiry": "realms_expiry_epoch",
    "lic_expiry": "lic_expiry_epoch",
}

_XBL_ERROR_MESSAGES = {
    2148916227: "This Microsoft account is suspended or banned from Xbox Live.",
    2148916229: "This child account needs parental consent in Microsoft Family Safety before using Xbox Live.",
    2148916233: (
        "This Microsoft account does not have an Xbox profile yet. "
        "Sign in once at xbox.com to create a gamertag, then sign out and back in here."
    ),
    2148916234: "Accept the Xbox terms of use at xbox.com, then sign out and back in here.",
    2148916235: "Xbox Live is unavailable in this Microsoft account's region.",
    2148916236: "Adult verification is required on xbox.com before Xbox Live will issue a token.",
    2148916237: "Child/teen account time limits or age settings require approval at family.microsoft.com.",
    2148916238: "This child/teen account must be added to a Microsoft Family group at family.microsoft.com.",
}

_LAST_ERROR_LOCK = threading.Lock()
_LAST_PREAUTH_ERROR = ""


def _set_last_error(msg: str) -> None:
    global _LAST_PREAUTH_ERROR
    with _LAST_ERROR_LOCK:
        _LAST_PREAUTH_ERROR = msg.strip()


def last_preauth_error() -> str:
    with _LAST_ERROR_LOCK:
        return _LAST_PREAUTH_ERROR


def msa_load() -> dict:
    f = MSA_DIR / "token.json"
    if f.is_file():
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def msa_save(tok: dict) -> None:
    MSA_DIR.mkdir(parents=True, exist_ok=True)
    p = MSA_DIR / "token.json"
    fd, tmp = tempfile.mkstemp(prefix=".token-", suffix=".tmp", dir=MSA_DIR)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(tok, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)
        os.chmod(MSA_DIR, 0o700)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def msa_signed_in() -> bool:
    return bool(msa_load().get("refresh_token"))


def msa_gamertag() -> Optional[str]:
    if not msa_signed_in():
        return None
    try:
        data = json.loads(PREAUTH_DEVICE.read_text(encoding="utf-8"))
        return data.get("xbl_modern_gamertag") or data.get("xbl_gamertag")
    except Exception:
        return None


def msa_logout(prefix: Path) -> None:
    _set_last_error("")
    try:
        if (prefix / "system.reg").is_file():
            update_prefix_registry(prefix, machine=[reg_delete(WINEGDK_REG, "RefreshToken")])
    except Exception as exc:
        warn(f"Could not clear RefreshToken from prefix: {exc}")
    for target in (MSA_DIR / "token.json", PREAUTH_DEVICE):
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass
    ok("Microsoft Xbox Live account signed out.")


def msa_refresh_result(refresh_token: str) -> tuple[Optional[dict], Optional[str]]:
    resp = http_post_form(
        MSA_TOKEN,
        {
            "client_id": MSA_CLIENT_ID,
            "scope": MSA_SCOPE,
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        },
    )
    if resp.get("refresh_token"):
        return resp, None
    return None, str(resp.get("error") or resp.get("error_description") or "")


def msa_refresh(refresh_token: str) -> Optional[dict]:
    fresh, _err = msa_refresh_result(refresh_token)
    return fresh


def wine_reg_set_refresh_token(prefix: Path, token: str) -> bool:
    if not isinstance(token, str) or not token or "\x00" in token:
        return False
    try:
        update_prefix_registry(prefix, machine=[reg_sz(WINEGDK_REG, "RefreshToken", token)])
        return True
    except Exception as exc:
        warn(f"Could not write RefreshToken to prefix: {type(exc).__name__}")
        return False


def _parse_expiry(raw: str) -> Optional[float]:
    if not isinstance(raw, str) or not raw.strip():
        return None
    normalized = _XBOX_SUBMICROSECOND_FRACTION.sub(r"\1", raw.strip())
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _preauth_valid(payload: dict, min_ttl: float = 1800.0) -> bool:
    req = {
        "device_token": "device_token_expiry",
        "user_token": "user_token_expiry",
        "xbl_token": "xbl_token_expiry",
        "sisu_token": "sisu_expiry",
        "sisu_rp": None,
        "sisu_uhs": None,
        "mp_token": "mp_expiry",
        "mp_rp": None,
        "mp_uhs": None,
        "realms_token": "realms_expiry",
        "realms_rp": None,
        "realms_uhs": None,
        "xbl_xuid": None,
    }
    now = time.time()
    for field, exp_field in req.items():
        if not payload.get(field):
            return False
        if exp_field:
            ts = _parse_expiry(str(payload.get(exp_field) or ""))
            if ts is None or ts <= now + min_ttl:
                return False
    return True


def _store_preauth(payload: dict) -> None:
    PREAUTH_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(PREAUTH_DIR, 0o700)
    enriched = dict(payload)
    for iso_f, epoch_f in _WINEGDK_EXPIRY_EPOCH_FIELDS.items():
        ts = _parse_expiry(str(enriched.get(iso_f) or ""))
        if ts is not None:
            enriched[epoch_f] = str(int(ts))
    fd, tmp = tempfile.mkstemp(prefix=".device-", suffix=".tmp", dir=PREAUTH_DIR)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(enriched, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, PREAUTH_DEVICE)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# --- Zero-dependency P-256 ECDSA + ASN.1 DER helpers (uses OpenSSL CLI when python3-cryptography is absent) ---


def _der_read_tlv(buf: bytes, offset: int) -> tuple[int, bytes, int]:
    tag = buf[offset]
    offset += 1
    length = buf[offset]
    offset += 1
    if length & 0x80:
        n = length & 0x7F
        length = int.from_bytes(buf[offset : offset + n], "big")
        offset += n
    end = offset + length
    if end > len(buf):
        raise ValueError("Truncated DER element")
    return tag, buf[offset:end], end


def _decode_ecdsa_der_sig(sig_der: bytes) -> tuple[bytes, bytes]:
    tag, seq_body, _ = _der_read_tlv(sig_der, 0)
    if tag != 0x30:
        raise ValueError("Expected DER SEQUENCE for ECDSA signature")
    t1, r_bytes, pos = _der_read_tlv(seq_body, 0)
    t2, s_bytes, _ = _der_read_tlv(seq_body, pos)
    if t1 != 0x02 or t2 != 0x02:
        raise ValueError("Expected DER INTEGERs in ECDSA signature")
    r_int = int.from_bytes(r_bytes, "big")
    s_int = int.from_bytes(s_bytes, "big")
    return r_int.to_bytes(32, "big"), s_int.to_bytes(32, "big")


def _extract_p256_sec1_der(der_bytes: bytes) -> tuple[bytes, bytes, bytes]:
    """Return (x_32, y_32, d_32) from SEC1 ECPrivateKey DER produced by `openssl ec -outform DER`."""
    tag, seq_body, _ = _der_read_tlv(der_bytes, 0)
    if tag != 0x30:
        raise ValueError("Expected SEC1 SEQUENCE")
    pos = 0
    _ver_tag, _ver, pos = _der_read_tlv(seq_body, pos)
    priv_tag, priv_bytes, pos = _der_read_tlv(seq_body, pos)
    if priv_tag != 0x04 or len(priv_bytes) > 32:
        raise ValueError("Unexpected EC private scalar")
    d_32 = priv_bytes.rjust(32, b"\x00")
    pub_bitstring = None
    while pos < len(seq_body):
        t, content, pos = _der_read_tlv(seq_body, pos)
        if t == 0xA1:
            bt, bit_body, _ = _der_read_tlv(content, 0)
            if bt == 0x03:
                pub_bitstring = bit_body
                break
    if not pub_bitstring or len(pub_bitstring) < 66 or pub_bitstring[0] != 0x00 or pub_bitstring[1] != 0x04:
        raise ValueError("Missing uncompressed EC public point")
    raw_xy = pub_bitstring[2:]
    if len(raw_xy) != 64:
        raise ValueError("Unexpected P-256 public key length")
    return raw_xy[:32], raw_xy[32:64], d_32


class _P256Signer:
    """P-256 keypair + ES256 signer backed by python3-cryptography OR system `openssl` binary."""

    def __init__(self, key_path: Path):
        self.key_path = key_path
        self._priv = None
        self._openssl = None
        self.x_bytes = b""
        self.y_bytes = b""
        self.d_bytes = b""
        self._load_or_create()

    def _load_or_create(self) -> None:
        try:
            from cryptography.hazmat.primitives import serialization
            from cryptography.hazmat.primitives.asymmetric import ec

            self._init_cryptography(ec, serialization)
            return
        except ImportError:
            pass

        openssl_bin = shutil.which("openssl")
        if not openssl_bin:
            raise RuntimeError(
                "Neither python3-cryptography nor openssl CLI is installed on this system."
            )
        self._openssl = openssl_bin
        self._init_openssl(openssl_bin)

    def _init_cryptography(self, ec_mod, serialization_mod) -> None:
        priv = None
        if self.key_path.is_file():
            try:
                priv = serialization_mod.load_pem_private_key(self.key_path.read_bytes(), password=None)
            except Exception:
                priv = None
        if priv is None:
            priv = ec_mod.generate_private_key(ec_mod.SECP256R1())
            pem = priv.private_bytes(
                serialization_mod.Encoding.PEM,
                serialization_mod.PrivateFormat.PKCS8,
                serialization_mod.NoEncryption(),
            )
            self.key_path.write_bytes(pem)
            os.chmod(self.key_path, 0o600)
        pub_numbers = priv.public_key().public_numbers()
        self._priv = priv
        self.x_bytes = pub_numbers.x.to_bytes(32, "big")
        self.y_bytes = pub_numbers.y.to_bytes(32, "big")
        self.d_bytes = priv.private_numbers().private_value.to_bytes(32, "big")

    def _init_openssl(self, openssl_bin: str) -> None:
        if self.key_path.is_file():
            res = subprocess.run(
                [openssl_bin, "ec", "-in", str(self.key_path), "-conv_form", "uncompressed", "-outform", "DER"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            if res.returncode == 0 and res.stdout:
                try:
                    self.x_bytes, self.y_bytes, self.d_bytes = _extract_p256_sec1_der(res.stdout)
                    return
                except Exception:
                    pass

        gen = subprocess.run(
            [openssl_bin, "ecparam", "-name", "prime256v1", "-genkey", "-noout"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if gen.returncode != 0 or not gen.stdout:
            raise RuntimeError(f"openssl keygen failed: {gen.stderr.decode(errors='replace').strip()}")
        pkcs8 = subprocess.run(
            [openssl_bin, "pkcs8", "-topk8", "-nocrypt"],
            input=gen.stdout,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        pem_bytes = pkcs8.stdout if pkcs8.returncode == 0 and pkcs8.stdout else gen.stdout
        self.key_path.write_bytes(pem_bytes)
        os.chmod(self.key_path, 0o600)
        der_res = subprocess.run(
            [openssl_bin, "ec", "-in", str(self.key_path), "-conv_form", "uncompressed", "-outform", "DER"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if der_res.returncode != 0 or not der_res.stdout:
            raise RuntimeError(f"openssl ec export failed: {der_res.stderr.decode(errors='replace').strip()}")
        self.x_bytes, self.y_bytes, self.d_bytes = _extract_p256_sec1_der(der_res.stdout)

    def sign_es256(self, message: bytes) -> tuple[bytes, bytes]:
        if self._priv is not None:
            from cryptography.hazmat.primitives import hashes
            from cryptography.hazmat.primitives.asymmetric import ec
            from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

            r_int, s_int = decode_dss_signature(self._priv.sign(message, ec.ECDSA(hashes.SHA256())))
            return r_int.to_bytes(32, "big"), s_int.to_bytes(32, "big")

        res = subprocess.run(
            [self._openssl or "openssl", "dgst", "-sha256", "-sign", str(self.key_path)],
            input=message,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if res.returncode != 0 or not res.stdout:
            raise RuntimeError(f"openssl sign failed: {res.stderr.decode(errors='replace').strip()}")
        return _decode_ecdsa_der_sig(res.stdout)


def _extract_xerr(payload: dict) -> Optional[int]:
    if not isinstance(payload, dict):
        return None
    for k, v in payload.items():
        if str(k).casefold() in ("xerr", "xerrcode"):
            if isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 0xFFFFFFFF:
                return v
            if isinstance(v, str) and re.fullmatch(r"(?:[0-9]{1,10}|0x[0-9a-fA-F]{1,8})", v):
                val = int(v, 16 if v.lower().startswith("0x") else 10)
                if 0 <= val <= 0xFFFFFFFF:
                    return val
    return None


def xbl_preauth(msa_access_token: str) -> bool:
    """Refresh Xbox Live device/user/SISU/XSTS tokens into PREAUTH_DEVICE."""
    _set_last_error("")
    if PREAUTH_DEVICE.is_file():
        try:
            cached = json.loads(PREAUTH_DEVICE.read_text(encoding="utf-8"))
            if isinstance(cached, dict) and _preauth_valid(cached):
                _store_preauth(cached)
                return True
        except Exception:
            pass

    if not msa_access_token:
        _set_last_error("Could not refresh Microsoft access token; sign out and sign back in via Settings.")
        return False

    PREAUTH_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(PREAUTH_DIR, 0o700)
    key_path = PREAUTH_DIR / "device-key.pem"
    id_path = PREAUTH_DIR / "device-id.txt"

    had_key = key_path.is_file()
    try:
        signer = _P256Signer(key_path)
    except Exception as exc:
        msg = f"Xbox Live pre-auth signing unavailable ({exc}). Install python3-cryptography or openssl."
        _set_last_error(msg)
        warn(msg)
        return False

    device_id = ""
    if had_key and id_path.is_file():
        try:
            device_id = id_path.read_text(encoding="utf-8").strip()
        except OSError:
            device_id = ""
    if not device_id:
        device_id = "{" + str(_uuid.uuid4()) + "}"
        id_path.write_text(device_id, encoding="utf-8")

    x_b64 = base64.b64encode(signer.x_bytes).decode()
    y_b64 = base64.b64encode(signer.y_bytes).decode()
    proof_key = {"alg": "ES256", "crv": "P-256", "kty": "EC", "use": "sig", "x": x_b64, "y": y_b64}

    def _sign(method: str, path: str, body_bytes: bytes) -> str:
        now_ft = int((time.time() + 11644473600) * 1e7)
        ver = (1).to_bytes(4, "big")
        ts = now_ft.to_bytes(8, "big")
        msg = ver + b"\0" + ts + b"\0" + method.encode() + b"\0" + path.encode() + b"\0\0" + body_bytes + b"\0"
        r_b, s_b = signer.sign_es256(msg)
        return base64.b64encode(ver + ts + r_b + s_b).decode()

    def _post(url: str, body: dict) -> tuple[int, dict]:
        raw = json.dumps(body, separators=(",", ":")).encode("utf-8")
        path = urllib.parse.urlparse(url).path
        req = urllib.request.Request(
            url,
            data=raw,
            method="POST",
            headers={
                "User-Agent": "XAL Xbox Live Game (Windows; SDK; 1.0.0.0)",
                "Content-Type": "application/json",
                "x-xbl-contract-version": "1",
                "Signature": _sign("POST", path, raw),
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=15.0) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, json.loads(exc.read().decode("utf-8", errors="replace"))
            except Exception:
                return exc.code, {}
        except Exception as exc:
            _set_last_error(f"Xbox Live network request failed ({exc}).")
            return 0, {}

    st, dj = _post(
        "https://device.auth.xboxlive.com/device/authenticate",
        {
            "RelyingParty": "http://auth.xboxlive.com",
            "TokenType": "JWT",
            "Properties": {
                "AuthMethod": "ProofOfPossession",
                "Id": device_id,
                "DeviceType": "Win32",
                "Version": "10.0.22631",
                "ProofKey": proof_key,
            },
        },
    )
    if st != 200 or not dj.get("Token"):
        if not last_preauth_error():
            _set_last_error(
                f"Xbox device authentication failed (HTTP {st}). Verify system clock & internet connection."
            )
        warn(last_preauth_error())
        return False
    device_token = dj["Token"]

    ust, uj = _post(
        "https://user.auth.xboxlive.com/user/authenticate",
        {
            "RelyingParty": "http://auth.xboxlive.com",
            "TokenType": "JWT",
            "Properties": {
                "AuthMethod": "RPS",
                "SiteName": "user.auth.xboxlive.com",
                "RpsTicket": "t=" + msa_access_token,
            },
        },
    )
    user_token = uj.get("Token") if ust == 200 else None
    user_expiry = uj.get("NotAfter", "") if ust == 200 else ""

    def _xsts(rp: str, dev_bound: bool = False) -> tuple[int, dict]:
        if not user_token:
            return 0, {}
        props: dict = {"SandboxId": "RETAIL", "UserTokens": [user_token]}
        if dev_bound:
            props["DeviceToken"] = device_token
            props["ProofKey"] = proof_key
        return _post(
            "https://xsts.auth.xboxlive.com/xsts/authorize",
            {"RelyingParty": rp, "TokenType": "JWT", "Properties": props},
        )

    def _uhs(claims: dict) -> Optional[str]:
        try:
            return claims["DisplayClaims"]["xui"][0].get("uhs")
        except Exception:
            return None

    ach_st, ach_auth = _xsts("http://xboxlive.com", dev_bound=False)
    ach_token = ach_auth.get("Token") if ach_st == 200 else None
    ach_uhs = _uhs(ach_auth) if ach_st == 200 else None
    ach_expiry = ach_auth.get("NotAfter", "") if ach_st == 200 else ""

    def _record_failure(stage: str, status: int, payload: dict) -> None:
        xerr = _extract_xerr(payload)
        if xerr in _XBL_ERROR_MESSAGES:
            _set_last_error(f"{_XBL_ERROR_MESSAGES[xerr]} (Xbox error 0x{xerr:08X})")
        elif xerr is not None:
            _set_last_error(f"Xbox Live rejected {stage} (HTTP {status}, XErr 0x{xerr:08X}).")
        elif status:
            _set_last_error(f"Xbox Live {stage} returned HTTP {status}.")

    if ach_st not in (0, 200):
        _record_failure("user authorization", ach_st, ach_auth)

    def _authorize(rp: str, stage: str) -> dict:
        sst, sj = _post(
            "https://sisu.xboxlive.com/authorize",
            {
                "AccessToken": "t=" + msa_access_token,
                "AppId": MSA_CLIENT_ID,
                "deviceToken": device_token,
                "Sandbox": "RETAIL",
                "UseModernGamertag": True,
                "SiteName": "user.auth.xboxlive.com",
                "RelyingParty": rp,
                "OfferTermsAcceptance": True,
                "AcceptOffers": True,
                "ProofKey": proof_key,
            },
        )
        claims = sj.get("AuthorizationToken") if sst == 200 else None
        if isinstance(claims, dict) and claims.get("Token"):
            return claims
        if user_token:
            for dev_bound in (True, False):
                xst, xj = _xsts(rp, dev_bound=dev_bound)
                if xst == 200 and isinstance(xj, dict) and xj.get("Token"):
                    return xj
                if not dev_bound and xst not in (0, 200):
                    _record_failure(stage, xst, xj)
        elif sst not in (0, 200):
            _record_failure(stage, sst, sj)
        return {}

    xbl_auth = _authorize("http://xboxlive.com", "profile")
    pf_auth = _authorize("https://b980a380.minecraft.playfabapi.com/", "playfab")
    mp_auth = _authorize("https://multiplayer.minecraft.net/", "multiplayer")
    realms_auth = _authorize("https://pocket.realms.minecraft.net/", "realms")
    lic_auth = _authorize("http://licensing.xboxlive.com", "licensing")

    try:
        xbl_claims = xbl_auth["DisplayClaims"]["xui"][0]
    except Exception:
        xbl_claims = {}

    ecc_blob = (
        (0x32534345).to_bytes(4, "little")
        + (32).to_bytes(4, "little")
        + signer.x_bytes
        + signer.y_bytes
        + signer.d_bytes
    )

    out = {
        "device_id": device_id,
        "ecc_private_blob_b64": base64.b64encode(ecc_blob).decode(),
        "device_token": device_token,
        "device_token_expiry": dj.get("NotAfter", ""),
        "user_token": user_token,
        "user_token_expiry": user_expiry,
        "xbl_token": xbl_auth.get("Token"),
        "xbl_token_expiry": xbl_auth.get("NotAfter", ""),
        "xbl_xuid": xbl_claims.get("xid"),
        "xbl_gamertag": xbl_claims.get("gtg"),
        "xbl_age_group": xbl_claims.get("agg"),
        "xbl_uhs": xbl_claims.get("uhs"),
        "sisu_rp": "https://b980a380.minecraft.playfabapi.com/" if pf_auth.get("Token") else None,
        "sisu_token": pf_auth.get("Token"),
        "sisu_uhs": _uhs(pf_auth),
        "sisu_expiry": pf_auth.get("NotAfter", ""),
        "mp_rp": "https://multiplayer.minecraft.net/" if mp_auth.get("Token") else None,
        "mp_token": mp_auth.get("Token"),
        "mp_uhs": _uhs(mp_auth),
        "mp_expiry": mp_auth.get("NotAfter", ""),
        "realms_rp": "https://pocket.realms.minecraft.net/" if realms_auth.get("Token") else None,
        "realms_token": realms_auth.get("Token"),
        "realms_uhs": _uhs(realms_auth),
        "realms_expiry": realms_auth.get("NotAfter", ""),
        "lic_rp": "http://licensing.xboxlive.com" if lic_auth.get("Token") else None,
        "lic_token": lic_auth.get("Token"),
        "lic_uhs": _uhs(lic_auth),
        "lic_expiry": lic_auth.get("NotAfter", ""),
        "obtained": int(time.time()),
    }
    if ach_token and ach_uhs and ach_expiry:
        out["achievements_token"] = ach_token
        out["achievements_uhs"] = ach_uhs
        out["achievements_expiry"] = ach_expiry
    for claim, field in (
        ("mgt", "xbl_modern_gamertag"),
        ("mgs", "xbl_modern_gamertag_suffix"),
        ("umg", "xbl_unique_modern_gamertag"),
    ):
        val = xbl_claims.get(claim)
        if isinstance(val, str):
            out[field] = val
    if "prv" in xbl_claims:
        prv = xbl_claims.get("prv")
        if isinstance(prv, list):
            out["xbl_privileges"] = " ".join(str(x) for x in prv)
        elif isinstance(prv, str):
            out["xbl_privileges"] = prv

    if not _preauth_valid(out, min_ttl=60.0):
        if not last_preauth_error():
            _set_last_error("Xbox Live pre-auth returned an incomplete token chain.")
        warn(last_preauth_error())
        return False

    _store_preauth(out)
    _set_last_error("")
    ok(f"Xbox Live pre-auth ready ({out.get('xbl_modern_gamertag') or out.get('xbl_gamertag') or 'signed in'}).")
    return True


class DeviceCodeLoginSession:
    """Asynchronous MSA Device Code login session for Xbox Live."""

    def __init__(self):
        self.state = "idle"  # idle | pending | signed_in | error
        self.verification_uri = ""
        self.user_code = ""
        self.error = ""
        self.gamertag = msa_gamertag() or ""
        self._gen = 0
        self._lock = threading.Lock()

    def start(self, restart: bool = False) -> dict:
        with self._lock:
            if self.state == "pending" and not restart:
                return self.snapshot()
            self._gen += 1
            gen = self._gen
            self.error = ""
            self.user_code = ""
            d = http_post_form(
                MSA_CONNECT,
                {
                    "client_id": MSA_CLIENT_ID,
                    "scope": MSA_SCOPE,
                    "response_type": "device_code",
                },
            )
            if "device_code" not in d:
                self.state = "error"
                self.error = str(d.get("error_description") or d.get("error") or d)
                return self.snapshot()
            self.verification_uri = d.get("verification_uri") or "https://www.microsoft.com/link"
            self.user_code = d.get("user_code") or ""
            self.state = "pending"
            dc = d["device_code"]
            interval = max(int(d.get("interval", 5) or 5), 1)
            expires = int(d.get("expires_in", 900) or 900)
            threading.Thread(
                target=self._poll, args=(dc, interval, expires, gen), daemon=True
            ).start()
            return self.snapshot()

    def _poll(self, dc: str, interval: int, expires: int, gen: int) -> None:
        deadline = time.time() + expires
        while time.time() < deadline:
            time.sleep(interval)
            with self._lock:
                if self._gen != gen:
                    return
            try:
                t = http_post_form(
                    MSA_TOKEN,
                    {
                        "client_id": MSA_CLIENT_ID,
                        "grant_type": "device_code",
                        "device_code": dc,
                    },
                )
            except Exception:
                continue
            err = t.get("error")
            if err == "authorization_pending":
                continue
            if err == "slow_down":
                interval += 5
                continue
            if err:
                with self._lock:
                    if self._gen == gen:
                        self.state = "error"
                        self.error = str(t.get("error_description") or err)
                return
            if t.get("refresh_token"):
                msa_save({"refresh_token": t["refresh_token"], "obtained": int(time.time())})
                if t.get("access_token"):
                    try:
                        xbl_preauth(t["access_token"])
                    except Exception:
                        pass
                with self._lock:
                    if self._gen == gen:
                        self.state = "signed_in"
                        self.gamertag = msa_gamertag() or "Signed in"
                        self.user_code = ""
                        self.error = last_preauth_error()
                ok("Xbox Live account linked.")
                return
        with self._lock:
            if self._gen == gen and self.state == "pending":
                self.state = "error"
                self.error = "Sign-in timed out."

    def snapshot(self) -> dict:
        return {
            "signedIn": msa_signed_in(),
            "gamertag": msa_gamertag() or self.gamertag,
            "state": self.state,
            "verificationUri": self.verification_uri,
            "userCode": self.user_code,
            "error": self.error or last_preauth_error(),
        }


def cli_login() -> int:
    """Interactive terminal device-code sign-in for Xbox Live."""
    sess = DeviceCodeLoginSession()
    snap = sess.start()
    if snap.get("state") == "error":
        warn(snap.get("error") or "Failed to start Xbox Live sign-in.")
        return 1
    uri = snap.get("verificationUri") or "https://www.microsoft.com/link"
    code = snap.get("userCode") or ""
    print(f"\nOpen {uri} in your browser and enter code: {code}\n", flush=True)
    while True:
        cur = sess.snapshot()
        if cur.get("state") == "signed_in":
            ok(f"Signed in as {cur.get('gamertag') or 'Microsoft account'}.")
            return 0
        if cur.get("state") == "error":
            warn(cur.get("error") or "Sign-in failed.")
            return 1
        time.sleep(1.5)


def prepare_xbox_session(prefix: Path) -> Optional[Path]:
    """Refresh MSA token -> write RefreshToken -> run xbl_preauth -> return PREAUTH_DEVICE only if validated."""
    tok = msa_load().get("refresh_token")
    if not tok:
        return None
    fresh = None
    refresh_err = ""
    try:
        fresh, refresh_err = msa_refresh_result(tok)
        if fresh and fresh.get("refresh_token"):
            msa_save({"refresh_token": fresh["refresh_token"], "obtained": int(time.time())})
            tok = fresh["refresh_token"]
    except Exception as exc:
        warn(f"Microsoft token refresh skipped ({exc}); using cached session if still valid.")

    wine_reg_set_refresh_token(prefix, tok)
    access_token = (fresh or {}).get("access_token") or ""
    if xbl_preauth(access_token) and PREAUTH_DEVICE.is_file():
        return PREAUTH_DEVICE
    if refresh_err == "invalid_grant":
        _set_last_error("Microsoft session expired. Open Settings -> Microsoft Account, click Sign out, and Sign in again.")
    return None
