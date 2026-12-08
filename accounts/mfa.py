import base64
import hashlib
import hmac
import io
import secrets
import struct
import time
from urllib.parse import quote

import qrcode


def generate_totp_secret() -> str:
    """Generate a 160-bit Base32-encoded TOTP secret (RFC 6238)."""
    return base64.b32encode(secrets.token_bytes(20)).decode('ascii').rstrip('=')


def _totp_at(secret: str, counter: int, digits: int = 6) -> str:
    padded = secret.strip().upper().replace(' ', '')
    pad_len = (-len(padded)) % 8
    key = base64.b32decode(padded + ('=' * pad_len), casefold=True)
    msg = struct.pack('>Q', counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code_int = struct.unpack('>I', digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return f"{code_int % (10 ** digits):0{digits}d}"


def verify_totp_code(secret: str, code: str, valid_window: int = 1, interval: int = 30, digits: int = 6) -> bool:
    """Verify a TOTP code in constant time across +/- valid_window time steps."""
    if not secret or not code:
        return False
    cleaned = ''.join(ch for ch in str(code).strip() if ch.isdigit())
    if len(cleaned) != digits:
        return False
    try:
        current_counter = int(time.time() // interval)
        for offset in range(-valid_window, valid_window + 1):
            expected = _totp_at(secret, current_counter + offset, digits=digits)
            if hmac.compare_digest(expected, cleaned):
                return True
    except Exception:
        return False
    return False


def build_totp_uri(secret: str, account_name: str, issuer: str = 'Growwpark RMS') -> str:
    """Build an otpauth://totp URI for authenticator apps."""
    label = f"{quote(issuer)}:{quote(account_name)}"
    return f"otpauth://totp/{label}?secret={secret}&issuer={quote(issuer)}&digits=6&period=30"


def build_totp_qr_base64(otpauth_uri: str) -> str:
    """Render an otpauth URI to a PNG base64 data URI."""
    qr = qrcode.QRCode(box_size=6, border=2)
    qr.add_data(otpauth_uri)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format='PNG')
    return f"data:image/png;base64,{base64.b64encode(buf.getvalue()).decode('ascii')}"
