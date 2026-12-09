"""
اختبارات إغلاق ثغرة POST /api/executive/auth/approve-password:
- الإعداد الأول: loopback مباشر فقط (بلا وكيل).
- أي تغيير لاحق: جلسة مسؤول سارية أو كلمة السر الحالية الصحيحة.
قاعدة البيانات معزولة (ملف SQLite مؤقت) ولا تُكتب أي بيانات في قواعد التشغيل.
"""

from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import unittest

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

URL = "/api/executive/auth/approve-password"
VERIFY = "/api/executive/auth/verify-password"
EMAIL = "owner-test@example.invalid"


class OwnerPasswordSecurityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self._saved = {k: os.environ.get(k) for k in (
            "TRILUNAIR_DB_PATH", "DATABASE_URL", "TRILUNAIR_POSTGRES_DSN", "TRILUNAIR_SESSION_SECRET",
            "TRILUNAIR_VAULT_MASTER_KEY", "TRILUNAIR_DEFAULT_MODE")}
        os.environ["TRILUNAIR_DB_PATH"] = str(Path(self.tmp.name) / "owner_sec_test.db")
        os.environ.pop("DATABASE_URL", None)
        os.environ.pop("TRILUNAIR_POSTGRES_DSN", None)
        os.environ["TRILUNAIR_SESSION_SECRET"] = "owner-sec-test-session-secret-" + "x" * 32
        os.environ["TRILUNAIR_VAULT_MASTER_KEY"] = "0123456789abcdef" * 4
        os.environ["TRILUNAIR_DEFAULT_MODE"] = "PAPER"
        from app.database import init_db
        from app.main import app

        init_db()
        self.app = app

    def tearDown(self) -> None:
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def _client(self, host: str = "127.0.0.1") -> TestClient:
        return TestClient(self.app, client=(host, 50555))

    def _verify(self, password: str) -> bool:
        r = self._client().post(VERIFY, json={"email": EMAIL, "password": password})
        return bool(r.json().get("verified"))

    def test_first_time_setup_only_from_direct_loopback(self) -> None:
        r = self._client("203.0.113.9").post(URL, json={"email": EMAIL, "password": "First-Pass-123"})
        self.assertEqual(r.status_code, 403)
        r = self._client().post(URL, json={"email": EMAIL, "password": "First-Pass-123"}, headers={"X-Forwarded-For": "203.0.113.9"})
        self.assertEqual(r.status_code, 403, "طلب عبر وكيل/نفق يجب ألا يُعامَل كـ localhost")
        self.assertFalse(self._verify("First-Pass-123"), "لم يجب أن يُنشأ أي اعتماد")
        r = self._client().post(URL, json={"email": EMAIL, "password": "First-Pass-123"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(self._verify("First-Pass-123"))

    def test_cannot_overwrite_existing_owner_password_without_auth(self) -> None:
        r = self._client().post(URL, json={"email": EMAIL, "password": "First-Pass-123"})
        self.assertEqual(r.status_code, 200)
        # مهاجم بلا جلسة وبلا كلمة سر حالية — حتى من loopback
        for host in ("203.0.113.9", "127.0.0.1"):
            r = self._client(host).post(URL, json={"email": EMAIL, "password": "Attacker-Pass-999"})
            self.assertEqual(r.status_code, 403, host)
        r = self._client().post(URL, json={"email": EMAIL, "password": "Attacker-Pass-999", "currentPassword": "wrong-current"})
        self.assertEqual(r.status_code, 403)
        # بريد آخر مع وجود اعتماد: مرفوض أيضًا بلا جلسة
        r = self._client().post(URL, json={"email": "other@example.invalid", "password": "Another-Pass-123"})
        self.assertEqual(r.status_code, 403)
        self.assertTrue(self._verify("First-Pass-123"), "كلمة السر الأصلية يجب أن تبقى سليمة")
        self.assertFalse(self._verify("Attacker-Pass-999"))

    def test_change_allowed_with_current_password_or_valid_session(self) -> None:
        first = self._client().post(URL, json={"email": EMAIL, "password": "First-Pass-123"})
        self.assertEqual(first.status_code, 200)
        r = self._client("203.0.113.9").post(
            URL, json={"email": EMAIL, "password": "Second-Pass-456", "currentPassword": "First-Pass-123"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(self._verify("Second-Pass-456"))
        self.assertFalse(self._verify("First-Pass-123"))
        token = r.json()["sessionToken"]
        r = self._client("203.0.113.9").post(
            URL, json={"email": EMAIL, "password": "Third-Pass-789"}, headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(self._verify("Third-Pass-789"))


if __name__ == "__main__":
    unittest.main()
