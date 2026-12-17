-- =====================================================================
-- DRAFT ONLY — NOT APPLIED. لا يُنفَّذ تلقائيًا ولا يُشغَّل على أي قاعدة بيانات.
-- مسودة ترحيل لتسجيل «تريليونير جديد» (البريد + التحقق + KYC). تُراجَع وتُعتمد من المالك قبل أي تطبيق.
-- يوافق PostgreSQL (shield_db) ويمكن تكييفه لـ SQLite.
-- TODO: تشفير الاسم الكامل والصورة على مستوى الحقل/الملف (AES-256-GCM عبر مفتاح الخزنة) قبل التفعيل.
-- =====================================================================

CREATE TABLE IF NOT EXISTS app_users (
    user_id        TEXT PRIMARY KEY,
    email          TEXT NOT NULL UNIQUE,
    email_verified_at TIMESTAMPTZ,
    password_phc   TEXT,                       -- Argon2id (نفس معيار المالك)
    status         TEXT NOT NULL DEFAULT 'PENDING_KYC'
                   CHECK (status IN ('PENDING_KYC','ACTIVE','SUSPENDED')),
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS email_verifications (
    id             BIGSERIAL PRIMARY KEY,
    email          TEXT NOT NULL,
    code_hash      TEXT NOT NULL,              -- بصمة مملّحة للرمز؛ لا يُخزَّن الرمز نفسه
    code_salt      TEXT NOT NULL,
    attempts       INT NOT NULL DEFAULT 0,
    expires_at     TIMESTAMPTZ NOT NULL,
    consumed_at    TIMESTAMPTZ,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_email_verifications_email ON email_verifications (email, created_at DESC);

CREATE TABLE IF NOT EXISTS kyc_profiles (
    user_id            TEXT PRIMARY KEY REFERENCES app_users(user_id) ON DELETE CASCADE,
    full_name_enc      BYTEA NOT NULL,         -- مشفّر
    national_id_hash   TEXT NOT NULL,          -- بصمة مملّحة (للكشف عن التكرار فقط)
    national_id_salt   TEXT NOT NULL,
    national_id_last3  TEXT NOT NULL,          -- للعرض المقنّع فقط
    national_id_len    INT  NOT NULL,
    photo_ref          TEXT,                   -- مرجع ملف مشفّر في مخزن الكائنات
    photo_mime         TEXT,
    review_status      TEXT NOT NULL DEFAULT 'SUBMITTED'
                       CHECK (review_status IN ('SUBMITTED','APPROVED','REJECTED')),
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- ملاحظة: بيانات الهوية مطلوبة لاحقًا لسحب/تحويل الأرباح.
