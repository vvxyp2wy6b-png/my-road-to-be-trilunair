"""
تسجيل «تريليونير جديد» (KYC) — هيكل تجريبي آمن (dev/stub):

- لا يُرسَل أي بريد حقيقي ولا يُهيَّأ SMTP أو أي مزوّد خارجي. `StubMailer` يسجّل فقط أن «رمزًا وُلّد» لعنوان مُقنَّع.
  TODO(provider): استبدال StubMailer بمزوّد حقيقي (SES/Postmark/SMTP) خلف الواجهة `Mailer` بعد موافقة المالك.
- لا قاعدة بيانات: المخزن `InMemoryRegistrationStore` خلف واجهة `RegistrationStore` (يضيع عند إعادة التشغيل).
  TODO(db): تنفيذ SqlRegistrationStore بعد اعتماد ملف الترحيل المسودّة backend/migrations_draft/20261209_user_registration_kyc.sql
  (لم يُطبَّق ولا يُطبَّق تلقائيًا).
- لا تُسجَّل أبدًا قيمة الرمز أو رقم الهوية أو الاسم أو البريد الكامل؛ تُحفظ الهوية كبصمة مملّحة + آخر 3 أرقام فقط.
- رمز التطوير يُعاد في الاستجابة فقط إن ضُبط SU_REG_DEV_ECHO=1 (افتراضيًا مُعطَّل).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import re
import secrets
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

log = logging.getLogger("trilunair.registration")

registration_router = APIRouter(prefix="/api/register", tags=["registration-dev-stub"])

CODE_TTL_SECONDS = 600
MAX_CODE_ATTEMPTS = 5
RESEND_COOLDOWN_SECONDS = 30
TOKEN_TTL_SECONDS = 3600
MAX_PHOTO_BYTES = 1_500_000
_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9.\-]{1,190}\.[A-Za-z]{2,24}$")
_NAME_RE = re.compile(r"^[\u0600-\u06FFA-Za-z][\u0600-\u06FFA-Za-z .'\-]{3,79}$")
_ID_RE = re.compile(r"^[0-9]{8,20}$")


def mask_email(email: str) -> str:
    local, _, domain = email.partition("@")
    return (local[:1] + "***@" + domain[:1] + "***") if local and domain else "***"


def mask_national_id(last3: str, length: int) -> str:
    return "•" * max(0, length - len(last3)) + last3


# ---------------------------------------------------------------- واجهات
class Mailer(ABC):
    @abstractmethod
    def send_verification_code(self, email: str, code: str) -> dict[str, Any]: ...


class StubMailer(Mailer):
    """لا يرسل شيئًا. يسجّل فقط أن رمزًا وُلّد (دون قيمته)."""

    def send_verification_code(self, email: str, code: str) -> dict[str, Any]:
        log.info("verification code generated for %s (stub mailer: nothing was sent)", mask_email(email))
        return {"provider": "stub", "delivered": False}


@dataclass
class _Record:
    email: str
    code_hash: str = ""
    code_salt: str = ""
    code_expires: float = 0.0
    attempts: int = 0
    last_sent: float = 0.0
    verified: bool = False
    token: str = ""
    token_expires: float = 0.0
    photo: dict[str, Any] | None = None
    full_name: str = ""
    id_hash: str = ""
    id_salt: str = ""
    id_last3: str = ""
    id_len: int = 0
    password_hash: str = ""
    account_ref: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


class RegistrationStore(ABC):
    @abstractmethod
    def get(self, email: str) -> _Record | None: ...
    @abstractmethod
    def put(self, rec: _Record) -> None: ...
    @abstractmethod
    def by_token(self, token: str) -> _Record | None: ...
    @abstractmethod
    def reset(self) -> None: ...


class InMemoryRegistrationStore(RegistrationStore):
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._by_email: dict[str, _Record] = {}

    def get(self, email: str) -> _Record | None:
        with self._lock:
            return self._by_email.get(email)

    def put(self, rec: _Record) -> None:
        with self._lock:
            self._by_email[rec.email] = rec

    def by_token(self, token: str) -> _Record | None:
        if not token:
            return None
        with self._lock:
            for rec in self._by_email.values():
                if rec.token and hmac.compare_digest(rec.token, token) and rec.token_expires > time.time():
                    return rec
        return None

    def reset(self) -> None:
        with self._lock:
            self._by_email.clear()


_store: RegistrationStore = InMemoryRegistrationStore()
_mailer: Mailer = StubMailer()


def set_store(store: RegistrationStore) -> None:
    global _store
    _store = store


def set_mailer(mailer: Mailer) -> None:
    global _mailer
    _mailer = mailer


def get_store() -> RegistrationStore:
    return _store


# ---------------------------------------------------------------- مساعدات
def _h(value: str, salt: str) -> str:
    return hashlib.sha256((salt + ":" + value).encode("utf-8")).hexdigest()


def _norm_email(email: str) -> str:
    e = (email or "").strip().lower()
    if not _EMAIL_RE.match(e):
        raise HTTPException(status_code=422, detail="صيغة البريد الإلكتروني غير صحيحة.")
    return e


def _require_token(token: str) -> _Record:
    rec = _store.by_token(token)
    if rec is None or not rec.verified:
        raise HTTPException(status_code=401, detail="يلزم التحقق من البريد برمز صحيح أولًا.")
    return rec


def detect_image_mime(raw: bytes) -> str | None:
    if raw[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return None


def password_problem(pw: str) -> str | None:
    if len(pw) < 10:
        return "كلمة السر يجب ألا تقل عن 10 أحرف."
    classes = sum(bool(re.search(p, pw)) for p in (r"[a-z]", r"[A-Z]", r"[0-9]", r"[^A-Za-z0-9]"))
    if classes < 3:
        return "استخدم 3 أنواع على الأقل: أحرف كبيرة/صغيرة، أرقام، رموز."
    return None


# ---------------------------------------------------------------- نماذج
class EmailStartInput(BaseModel):
    email: str = Field(..., max_length=254)


class EmailVerifyInput(BaseModel):
    email: str = Field(..., max_length=254)
    code: str = Field(..., min_length=6, max_length=6)


class PhotoInput(BaseModel):
    registrationToken: str = Field(..., max_length=200)
    imageDataUrl: str = Field(..., max_length=2_400_000)


class ProfileInput(BaseModel):
    registrationToken: str = Field(..., max_length=200)
    fullName: str = Field(..., max_length=80)
    nationalId: str = Field(..., max_length=24)


class CompleteInput(BaseModel):
    registrationToken: str = Field(..., max_length=200)
    password: str = Field(..., min_length=1, max_length=128)


# ---------------------------------------------------------------- نقاط النهاية
@registration_router.post("/email/start")
def register_email_start(payload: EmailStartInput) -> dict[str, Any]:
    email = _norm_email(payload.email)
    now = time.time()
    rec = _store.get(email) or _Record(email=email)
    if rec.last_sent and now - rec.last_sent < RESEND_COOLDOWN_SECONDS:
        wait = int(RESEND_COOLDOWN_SECONDS - (now - rec.last_sent)) + 1
        raise HTTPException(status_code=429, detail=f"انتظر {wait} ثانية قبل طلب رمز جديد.")
    code = f"{secrets.randbelow(1_000_000):06d}"
    rec.code_salt = secrets.token_hex(8)
    rec.code_hash = _h(code, rec.code_salt)
    rec.code_expires = now + CODE_TTL_SECONDS
    rec.attempts = 0
    rec.last_sent = now
    rec.verified = False
    rec.token = ""
    _store.put(rec)
    mail = _mailer.send_verification_code(email, code)
    out: dict[str, Any] = {
        "sent": True,
        "provider": mail.get("provider"),
        "delivered": bool(mail.get("delivered")),
        "ttlSeconds": CODE_TTL_SECONDS,
        "note": "وضع تجريبي: لم يُرسَل بريد حقيقي بعد (لا مزوّد بريد مُهيّأ).",
    }
    if os.getenv("SU_REG_DEV_ECHO", "0").strip() == "1":
        out["devCode"] = code  # للتطوير المحلي فقط؛ لا يُسجَّل في أي سجل
    return out


@registration_router.post("/email/verify")
def register_email_verify(payload: EmailVerifyInput) -> dict[str, Any]:
    email = _norm_email(payload.email)
    rec = _store.get(email)
    if rec is None or not rec.code_hash:
        raise HTTPException(status_code=400, detail="اطلب رمز تحقق أولًا.")
    now = time.time()
    if now > rec.code_expires:
        raise HTTPException(status_code=400, detail="انتهت صلاحية الرمز. اطلب رمزًا جديدًا.")
    if rec.attempts >= MAX_CODE_ATTEMPTS:
        raise HTTPException(status_code=429, detail="تجاوزت عدد المحاولات. اطلب رمزًا جديدًا.")
    rec.attempts += 1
    if not payload.code.isdigit() or not hmac.compare_digest(_h(payload.code, rec.code_salt), rec.code_hash):
        _store.put(rec)
        raise HTTPException(status_code=400, detail="الرمز غير صحيح.")
    rec.verified = True
    rec.code_hash = ""  # استعمال لمرة واحدة
    rec.token = secrets.token_urlsafe(32)
    rec.token_expires = now + TOKEN_TTL_SECONDS
    _store.put(rec)
    return {"verified": True, "registrationToken": rec.token, "ttlSeconds": TOKEN_TTL_SECONDS}


@registration_router.post("/photo")
def register_photo(payload: PhotoInput) -> dict[str, Any]:
    rec = _require_token(payload.registrationToken)
    m = re.match(r"^data:(image/(?:jpeg|png|webp));base64,([A-Za-z0-9+/=\s]+)$", payload.imageDataUrl or "")
    if not m:
        raise HTTPException(status_code=415, detail="الملف يجب أن يكون صورة JPEG أو PNG أو WebP.")
    try:
        raw = base64.b64decode(m.group(2), validate=False)
    except Exception:
        raise HTTPException(status_code=422, detail="تعذّر قراءة الصورة.") from None
    if len(raw) > MAX_PHOTO_BYTES:
        raise HTTPException(status_code=413, detail=f"حجم الصورة يتجاوز {MAX_PHOTO_BYTES // 1000} كيلوبايت.")
    mime = detect_image_mime(raw)
    if mime is None or mime != m.group(1):
        raise HTTPException(status_code=415, detail="محتوى الملف ليس صورة صالحة.")
    rec.photo = {"mime": mime, "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}  # لا نحتفظ بالبايتات في هذا المخزن التجريبي
    _store.put(rec)
    return {"ok": True, "mime": mime, "bytes": len(raw), "stored": False,
            "note": "وضع تجريبي: لم تُحفظ الصورة (لا مخزن ملفات مُهيّأ بعد)."}


@registration_router.post("/profile")
def register_profile(payload: ProfileInput) -> dict[str, Any]:
    rec = _require_token(payload.registrationToken)
    if rec.photo is None:
        raise HTTPException(status_code=400, detail="ارفع الصورة الشخصية أولًا.")
    name = " ".join((payload.fullName or "").split())
    if not _NAME_RE.match(name) or len(name.split()) < 2:
        raise HTTPException(status_code=422, detail="اكتب الاسم الكامل (كلمتان على الأقل، حروف فقط).")
    nid = (payload.nationalId or "").strip()
    if not _ID_RE.match(nid):
        raise HTTPException(status_code=422, detail="رقم الهوية أرقام فقط (8 إلى 20 رقمًا).")
    rec.full_name = name
    rec.id_salt = secrets.token_hex(8)
    rec.id_hash = _h(nid, rec.id_salt)
    rec.id_last3 = nid[-3:]
    rec.id_len = len(nid)
    _store.put(rec)
    return {"ok": True, "maskedNationalId": mask_national_id(rec.id_last3, rec.id_len), "nameStored": True}


@registration_router.post("/complete")
def register_complete(payload: CompleteInput) -> dict[str, Any]:
    rec = _require_token(payload.registrationToken)
    if rec.photo is None or not rec.full_name or not rec.id_hash:
        raise HTTPException(status_code=400, detail="أكمل الصورة والاسم ورقم الهوية أولًا.")
    problem = password_problem(payload.password)
    if problem:
        raise HTTPException(status_code=422, detail=problem)
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(payload.password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32)
    rec.password_hash = "scrypt$" + salt.hex() + "$" + dk.hex()
    rec.account_ref = "acct_" + secrets.token_hex(6)
    _store.put(rec)
    log.info("registration completed (dev stub, not persisted): %s", rec.account_ref)
    return {
        "status": "CREATED_DEV_STUB",
        "persisted": False,
        "accountRef": rec.account_ref,
        "note": "وضع تجريبي: الحساب محفوظ في الذاكرة فقط ولا يمكن الدخول به بعد (التخزين الدائم وربطه بالمصادقة قيد الإنشاء).",
    }
