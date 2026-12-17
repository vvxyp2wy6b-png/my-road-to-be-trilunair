"""
اختبارات تقوية الدخول (Part B):
- POST /api/executive/auth/biometric-session: لا جلسة لمصدر بعيد/عبر نفق بلا جلسة سارية.
- POST /api/auth/admin/enroll: التأسيس الأول من loopback مباشر فقط.
- POST /api/auth/admin/recovery/request: لا يُعاد رمز الاستعادة في الاستجابة إلا بوضع تطوير صريح ومن نفس الجهاز.
- POST /api/auth/admin/recovery/confirm: 5 محاولات خاطئة تُلغي التحدي.
قاعدة البيانات معزولة (ملف SQLite مؤقت).
"""

from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import unittest

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

BIO = "/api/executive/auth/biometric-session"
ENROLL = "/api/auth/admin/enroll"
REC_REQ = "/api/auth/admin/recovery/request"
REC_OK = "/api/auth/admin/recovery/confirm"
EMAIL = "owner-test@example.invalid"
PHONE = "+966500000001"


class LoginSecurityHardeningTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        keys = ("TRILUNAIR_DB_PATH", "DATABASE_URL", "TRILUNAIR_POSTGRES_DSN", "TRILUNAIR_SESSION_SECRET",
                "TRILUNAIR_VAULT_MASTER_KEY", "TRILUNAIR_DEFAULT_MODE", "SU_ADMIN_DEV_ECHO")
        self._saved = {k: os.environ.get(k) for k in keys}
        os.environ["TRILUNAIR_DB_PATH"] = str(Path(self.tmp.name) / "login_sec_test.db")
        os.environ.pop("DATABASE_URL", None)
        os.environ.pop("TRILUNAIR_POSTGRES_DSN", None)
        os.environ.pop("SU_ADMIN_DEV_ECHO", None)
        os.environ["TRILUNAIR_SESSION_SECRET"] = "login-sec-test-session-secret-" + "y" * 32
        os.environ["TRILUNAIR_VAULT_MASTER_KEY"] = "fedcba9876543210" * 4
        os.environ["TRILUNAIR_DEFAULT_MODE"] = "PAPER"
        from app.admin_identity import _RECOVERY_CHALLENGES, ensure_admin_identity_tables
        from app.database import init_db
        from app.main import app

        init_db()
        ensure_admin_identity_tables()
        _RECOVERY_CHALLENGES.clear()
        self.app = app

    def tearDown(self) -> None:
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def _c(self, host: str = "127.0.0.1") -> TestClient:
        return TestClient(self.app, client=(host, 50666))

    # ------------------------------------------------------------ biometric-session
    def test_biometric_session_denied_for_remote_without_session(self) -> None:
        r = self._c("203.0.113.7").post(BIO)
        self.assertEqual(r.status_code, 403)
        self.assertNotIn("sessionToken", r.text)
        self.assertNotIn("set-cookie", {k.lower() for k in r.headers.keys()})

    def test_biometric_session_denied_through_proxy_even_if_loopback(self) -> None:
        r = self._c().post(BIO, headers={"X-Forwarded-For": "198.51.100.4"})
        self.assertEqual(r.status_code, 403)
        r2 = self._c().post(BIO, headers={"CF-Connecting-IP": "198.51.100.4"})
        self.assertEqual(r2.status_code, 403)

    def test_biometric_session_local_ok_and_remote_with_valid_session_ok(self) -> None:
        r = self._c().post(BIO)
        self.assertEqual(r.status_code, 200)
        tok = r.json()["sessionToken"]
        r2 = self._c("203.0.113.7").post(BIO, headers={"Authorization": "Bearer " + tok})
        self.assertEqual(r2.status_code, 200)
        r3 = self._c("203.0.113.7").post(BIO, headers={"Authorization": "Bearer forged.token.value"})
        self.assertEqual(r3.status_code, 403)

    # ------------------------------------------------------------ admin enroll / recovery
    def _enroll(self, host: str = "127.0.0.1"):
        return self._c(host).post(ENROLL, json={"email": EMAIL, "phone": PHONE, "verificationKey": "Strong-Key-9081"})

    def test_first_time_admin_enroll_only_from_direct_loopback(self) -> None:
        self.assertEqual(self._enroll("203.0.113.7").status_code, 403)
        self.assertEqual(self._c().post(ENROLL, headers={"X-Forwarded-For": "1.2.3.4"},
                                        json={"email": EMAIL, "phone": PHONE, "verificationKey": "Strong-Key-9081"}).status_code, 403)
        self.assertEqual(self._enroll().status_code, 200)

    def test_recovery_request_never_echoes_otp_by_default(self) -> None:
        self.assertEqual(self._enroll().status_code, 200)
        r = self._c().post(REC_REQ, json={"channel": "EMAIL", "target": EMAIL})
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("devPreviewOtp", r.json())
        self.assertIs(r.json()["delivered"], False)
        os.environ["SU_ADMIN_DEV_ECHO"] = "1"
        r_remote = self._c("203.0.113.7").post(REC_REQ, json={"channel": "EMAIL", "target": EMAIL})
        self.assertNotIn("devPreviewOtp", r_remote.json())
        r_local = self._c().post(REC_REQ, json={"channel": "EMAIL", "target": EMAIL})
        self.assertRegex(r_local.json().get("devPreviewOtp", ""), r"^\d{6}$")

    def test_recovery_confirm_locks_after_five_wrong_attempts(self) -> None:
        self.assertEqual(self._enroll().status_code, 200)
        os.environ["SU_ADMIN_DEV_ECHO"] = "1"
        code = self._c().post(REC_REQ, json={"channel": "EMAIL", "target": EMAIL}).json()["devPreviewOtp"]
        wrong = "000000" if code != "000000" else "111111"
        for _ in range(5):
            r = self._c().post(REC_OK, json={"otpCode": wrong, "newVerificationKey": "New-Strong-Key-77"})
            self.assertEqual(r.status_code, 403)
        r_ok = self._c().post(REC_OK, json={"otpCode": code, "newVerificationKey": "New-Strong-Key-77"})
        self.assertEqual(r_ok.status_code, 400)


if __name__ == "__main__":
    unittest.main()
