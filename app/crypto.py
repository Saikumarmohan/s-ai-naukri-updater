import base64
import hashlib
import os
from pathlib import Path
from cryptography.fernet import Fernet, InvalidToken


def _derive_fernet_key(raw: str) -> bytes:
    # Accept a valid 44-char urlsafe base64 Fernet key directly, or derive one via SHA-256
    try:
        decoded = base64.urlsafe_b64decode(raw.encode("utf-8"))
        if len(decoded) == 32:
            return raw.encode("utf-8")
    except Exception:
        pass
    digest = hashlib.sha256(raw.encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest)


def get_fernet(data_dir: Path) -> Fernet:
    env_key = os.getenv("ENCRYPTION_KEY", "").strip()
    if env_key:
        return Fernet(_derive_fernet_key(env_key))

    key_file = data_dir / ".master.key"
    if key_file.exists():
        raw = key_file.read_text(encoding="utf-8").strip()
        return Fernet(_derive_fernet_key(raw))

    data_dir.mkdir(parents=True, exist_ok=True)
    generated = Fernet.generate_key().decode("utf-8")
    key_file.write_text(generated, encoding="utf-8")
    try:
        os.chmod(key_file, 0o600)
    except Exception:
        pass
    return Fernet(generated.encode("utf-8"))


def encrypt_bytes(data: bytes, data_dir: Path) -> bytes:
    return get_fernet(data_dir).encrypt(data)


def decrypt_bytes(token: bytes, data_dir: Path) -> bytes:
    try:
        return get_fernet(data_dir).decrypt(token)
    except InvalidToken:
        # Backward-compatible fallback if an older plaintext file exists before encryption was enabled
        return token
