"""Accounts: registration, personal access keys, profile photo.

A personal key looks like  eph-7H3KQ-9M2XD-P4WTE-R8VNA  (20 random characters from a 32-letter alphabet
without look-alikes, about 100 bits). Only a keyed hash (HMAC-SHA256 with APP_SECRET) is stored, so the key can
be shown once, emailed, and never read back.
"""

import hashlib
import hmac
import io
import re
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import Settings
from app.models import Account, User

KEY_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O, 1/I
KEY_GROUPS, KEY_GROUP_LEN = 4, 5
_EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[^@\s]{2,24}$")
MAX_PHOTO_BYTES = 6 * 1024 * 1024
PHOTO_SIDE = 640


class AccountError(Exception):
    """User-facing problem; `code` is stable for the UI and tests."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


@dataclass
class RegisterResult:
    status: str  # "created" | "exists"
    key: str | None
    user_id: str
    name: str
    email: str


def generate_key() -> str:
    groups = ("".join(secrets.choice(KEY_ALPHABET) for _ in range(KEY_GROUP_LEN)) for _ in range(KEY_GROUPS))
    return "eph-" + "-".join(groups)


def normalize_key(raw: str) -> str | None:
    """Accept a key typed any reasonable way (case, spaces, missing dashes); None if it can't be a key."""
    s = re.sub(r"[\s-]", "", raw or "").upper()
    if len(s) > KEY_GROUPS * KEY_GROUP_LEN:  # a bare key may itself begin with these letters
        s = s.removeprefix("EPH")
    if len(s) != KEY_GROUPS * KEY_GROUP_LEN or any(c not in KEY_ALPHABET for c in s):
        return None
    return "eph-" + "-".join(s[i : i + KEY_GROUP_LEN] for i in range(0, len(s), KEY_GROUP_LEN))


def mask_email(email: str) -> str:
    local, _, domain = email.partition("@")
    return f"{local[:1]}{'*' * max(1, min(len(local) - 1, 5))}@{domain}"


def clean_name(raw: str) -> str:
    name = re.sub(r"[\x00-\x1f\x7f]", "", raw or "").strip()
    name = re.sub(r"\s+", " ", name)
    if not 1 <= len(name) <= 80:
        raise AccountError("bad_name", "Please enter your name (up to 80 characters).")
    return name


def clean_email(raw: str) -> str:
    email = (raw or "").strip().lower()
    if len(email) > 254 or not _EMAIL.match(email):
        raise AccountError("bad_email", "That doesn't look like a valid email address.")
    return email


def clean_phone(raw: str | None) -> str | None:
    phone = re.sub(r"[^\d+()\-\s.]", "", raw or "").strip()
    if not phone:
        return None
    digits = re.sub(r"\D", "", phone)
    if not 7 <= len(digits) <= 15:
        raise AccountError("bad_phone", "Please enter a valid phone number, or leave it empty.")
    return ("+" if phone.startswith("+") else "") + digits


class AccountService:
    def __init__(self, settings: Settings, sessionmaker: async_sessionmaker):
        self._secret = settings.app_secret.encode()
        self._sm = sessionmaker
        self._dir = Path(settings.data_dir) / "profiles"

    # ---------------------------------------------------------------- keys

    def hash_key(self, key: str) -> str:
        return hmac.new(self._secret, key.encode(), hashlib.sha256).hexdigest()

    async def exists_any(self) -> bool:
        async with self._sm() as db:
            return await db.scalar(select(Account.user_id).limit(1)) is not None

    async def get(self, user_id: str) -> Account | None:
        async with self._sm() as db:
            return await db.get(Account, user_id)

    async def login_with_key(self, raw: str) -> str | None:
        key = normalize_key(raw)
        if key is None:
            return None
        async with self._sm() as db:
            acct = await db.scalar(select(Account).where(Account.key_hash == self.hash_key(key)))
            if acct is None:
                return None
            acct.last_login_at = datetime.now(UTC)
            if acct.key_emailed:  # they hold a key that was only sent to this address
                acct.email_verified = True
            await db.commit()
            return acct.user_id

    # ---------------------------------------------------------------- registration

    async def register(self, user_id: str, name: str, email: str, phone: str | None) -> RegisterResult:
        name, email, phone = clean_name(name), clean_email(email), clean_phone(phone)
        async with self._sm() as db:
            if await db.get(Account, user_id) is not None:
                raise AccountError("already_registered", "This session already has an account. Please sign in with your key.")
            taken = await db.scalar(select(Account).where(Account.email == email))
            if taken is not None:
                return RegisterResult("exists", None, taken.user_id, name, email)
            key = generate_key()
            db.add(Account(user_id=user_id, email=email, phone=phone, key_hash=self.hash_key(key),
                           has_photo=self._adopt_pending_photo(user_id)))
            user = await db.get(User, user_id)
            if user is None:
                raise AccountError("no_user", "Please start again from the sign-in page.")
            user.display_name = name
            try:
                await db.commit()
            except IntegrityError:  # a concurrent registration with the same email won the race
                await db.rollback()
                return RegisterResult("exists", None, user_id, name, email)
        return RegisterResult("created", key, user_id, name, email)

    async def undo_register(self, user_id: str) -> None:
        """Remove a just-created account whose key email could not be sent, so the person can try again."""
        async with self._sm() as db:
            await db.execute(delete(Account).where(Account.user_id == user_id))
            await db.commit()
        self._photo(user_id).unlink(missing_ok=True)

    async def mark_key_emailed(self, user_id: str) -> None:
        async with self._sm() as db:
            acct = await db.get(Account, user_id)
            if acct is not None:
                acct.key_emailed = True
                await db.commit()

    async def set_key(self, user_id: str, key: str, *, emailed: bool = False) -> None:
        """Replace the account's key. Callers email the new key FIRST and only then call this, so a mail failure
        can never leave someone locked out with a key nobody received."""
        async with self._sm() as db:
            acct = await db.get(Account, user_id)
            if acct is None:
                raise AccountError("no_account", "No account found.")
            acct.key_hash, acct.key_rotated_at = self.hash_key(key), datetime.now(UTC)
            acct.key_emailed = emailed
            await db.commit()

    async def find_by_email(self, email: str) -> tuple[str, str, str] | None:
        """(user_id, name, email) of the account with this email, or None."""
        try:
            email = clean_email(email)
        except AccountError:
            return None
        async with self._sm() as db:
            acct = await db.scalar(select(Account).where(Account.email == email))
            if acct is None:
                return None
            user = await db.get(User, acct.user_id)
        return acct.user_id, user.display_name, email

    # ---------------------------------------------------------------- profile

    async def profile(self, user_id: str) -> dict | None:
        async with self._sm() as db:
            acct = await db.get(Account, user_id)
            user = await db.get(User, user_id)
        if acct is None or user is None:
            return None
        return {"name": user.display_name, "email_hint": mask_email(acct.email), "phone": acct.phone,
                "photo": acct.has_photo, "registered_at": acct.registered_at.isoformat()}

    async def update_profile(self, user_id: str, name: str | None, phone: str | None, *, phone_given: bool) -> None:
        async with self._sm() as db:
            acct = await db.get(Account, user_id)
            user = await db.get(User, user_id)
            if acct is None or user is None:
                raise AccountError("no_account", "No account found.")
            if name is not None:
                user.display_name = clean_name(name)
            if phone_given:
                acct.phone = clean_phone(phone)
            await db.commit()

    # ---------------------------------------------------------------- photo

    def _photo(self, user_id: str, *, pending: bool = False) -> Path:
        return self._dir / ("pending" if pending else "") / f"{user_id}.jpg"

    def _adopt_pending_photo(self, user_id: str) -> bool:
        pending = self._photo(user_id, pending=True)
        if not pending.exists():
            return False
        final = self._photo(user_id)
        final.parent.mkdir(parents=True, exist_ok=True)
        pending.replace(final)
        return True

    @staticmethod
    def _process_photo(data: bytes) -> bytes:
        from PIL import Image, ImageOps, UnidentifiedImageError

        if not data or len(data) > MAX_PHOTO_BYTES:
            raise AccountError("bad_photo", "The photo is empty or larger than 6 MB.")
        try:
            img = Image.open(io.BytesIO(data))
            if img.width * img.height > 40_000_000:
                raise AccountError("bad_photo", "That photo is too large.")
            img = ImageOps.exif_transpose(img).convert("RGB")  # rotate by EXIF, then drop all metadata on re-encode
        except (UnidentifiedImageError, OSError, SyntaxError, ValueError) as exc:
            raise AccountError("bad_photo", "That file isn't a usable image.") from exc
        img.thumbnail((PHOTO_SIDE, PHOTO_SIDE))
        out = io.BytesIO()
        img.save(out, "JPEG", quality=85, optimize=True)
        return out.getvalue()

    async def save_photo(self, user_id: str, data: bytes, *, registered: bool) -> None:
        jpeg = self._process_photo(data)
        path = self._photo(user_id, pending=not registered)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(jpeg)
        if registered:
            async with self._sm() as db:
                acct = await db.get(Account, user_id)
                if acct is not None:
                    acct.has_photo = True
                    await db.commit()

    def photo_bytes(self, user_id: str, *, registered: bool) -> bytes | None:
        path = self._photo(user_id, pending=not registered)
        return path.read_bytes() if path.exists() else None

    def has_pending_photo(self, user_id: str) -> bool:
        return self._photo(user_id, pending=True).exists()
