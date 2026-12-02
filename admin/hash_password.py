"""scrypt-хеш пароля для ADMIN_PASSWORD_HASH.

    python admin/hash_password.py 'пароль'

Результат кладётся в приватную переменную платформы:
    sky env set voice-ru-admin ADMIN_PASSWORD_HASH="scrypt$..." -p
"""
import hashlib
import secrets
import sys

if len(sys.argv) != 2:
    raise SystemExit("usage: hash_password.py <password>")

salt = secrets.token_bytes(16)
digest = hashlib.scrypt(sys.argv[1].encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)
print(f"scrypt${salt.hex()}${digest.hex()}")
