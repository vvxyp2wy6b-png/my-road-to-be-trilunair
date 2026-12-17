"""اختبارات تدفق تسجيل «تريليونير جديد» (dev/stub): مخزن بالذاكرة، لا بريد حقيقي، لا قاعدة بيانات، ولا تسريب للرمز/الهوية في السجلات."""

from __future__ import annotations

import base64
import logging
import os
from pathlib import Path
import sys
import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import registration_flow as rf  # noqa: E402

PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")
EMAIL = "sample.user@example.invalid"
NID = "1000000000"


class _CaptureMailer(rf.Mailer):
    def __init__(self) -> None:
        self.codes: list[str] = []

    def send_verification_code(self, email: str, code: str):
        self.codes.append(code)
        rf.log.info("verification code generated for %s (stub mailer: nothing was sent)", rf.mask_email(email))
        return {"provider": "test", "delivered": False}


class RegistrationFlowTests(unittest.TestCase):
    def setUp(self) -> None:
        os.environ.pop("SU_REG_DEV_ECHO", None)
        rf.get_store().reset()
        self.mailer = _CaptureMailer()
        rf.set_mailer(self.mailer)
        app = FastAPI()
        app.include_router(rf.registration_router)
        self.client = TestClient(app)

    def tearDown(self) -> None:
        rf.set_mailer(rf.StubMailer())
        rf.get_store().reset()

    def _token(self) -> str:
        r = self.client.post("/api/register/email/start", json={"email": EMAIL})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertNotIn("devCode", r.json(), "الرمز يجب ألا يُعاد افتراضيًا")
        r = self.client.post("/api/register/email/verify", json={"email": EMAIL, "code": self.mailer.codes[-1]})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["registrationToken"]

    def _photo(self, tok: str):
        data = "data:image/png;base64," + base64.b64encode(PNG_1PX).decode()
        return self.client.post("/api/register/photo", json={"registrationToken": tok, "imageDataUrl": data})

    def test_code_required_wrong_code_rejected(self) -> None:
        self.client.post("/api/register/email/start", json={"email": EMAIL})
        wrong = "000000" if self.mailer.codes[-1] != "000000" else "111111"
        r = self.client.post("/api/register/email/verify", json={"email": EMAIL, "code": wrong})
        self.assertEqual(r.status_code, 400)
        # بدون رمز لا يمكن المتابعة
        r = self.client.post("/api/register/photo", json={"registrationToken": "x" * 20, "imageDataUrl": "data:image/png;base64,AAAA"})
        self.assertEqual(r.status_code, 401)

    def test_attempt_limit_and_single_use(self) -> None:
        self.client.post("/api/register/email/start", json={"email": EMAIL})
        good = self.mailer.codes[-1]
        bad = "000000" if good != "000000" else "111111"
        for _ in range(rf.MAX_CODE_ATTEMPTS):
            self.client.post("/api/register/email/verify", json={"email": EMAIL, "code": bad})
        r = self.client.post("/api/register/email/verify", json={"email": EMAIL, "code": good})
        self.assertEqual(r.status_code, 429)

    def test_resend_cooldown(self) -> None:
        self.assertEqual(self.client.post("/api/register/email/start", json={"email": EMAIL}).status_code, 200)
        self.assertEqual(self.client.post("/api/register/email/start", json={"email": EMAIL}).status_code, 429)

    def test_full_happy_path_masks_id_and_never_persists(self) -> None:
        tok = self._token()
        self.assertEqual(self._photo(tok).status_code, 200)
        r = self.client.post("/api/register/profile", json={"registrationToken": tok, "fullName": "مستخدم تجريبي", "nationalId": NID})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["maskedNationalId"], "•" * 7 + "000")
        self.assertNotIn(NID, r.text)
        rec = rf.get_store().get(EMAIL)
        self.assertNotIn(NID, repr(rec.__dict__), "رقم الهوية لا يُخزَّن كنص صريح")
        r = self.client.post("/api/register/complete", json={"registrationToken": tok, "password": "Str0ng-Pass-Demo!"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["status"], "CREATED_DEV_STUB")
        self.assertFalse(r.json()["persisted"])

    def test_validation_photo_name_id_password(self) -> None:
        tok = self._token()
        bad_type = "data:image/gif;base64," + base64.b64encode(b"GIF89a....").decode()
        self.assertEqual(self.client.post("/api/register/photo", json={"registrationToken": tok, "imageDataUrl": bad_type}).status_code, 415)
        fake = "data:image/png;base64," + base64.b64encode(b"not an image at all").decode()
        self.assertEqual(self.client.post("/api/register/photo", json={"registrationToken": tok, "imageDataUrl": fake}).status_code, 415)
        big = "data:image/png;base64," + base64.b64encode(PNG_1PX + b"\0" * (rf.MAX_PHOTO_BYTES + 10)).decode()
        self.assertEqual(self.client.post("/api/register/photo", json={"registrationToken": tok, "imageDataUrl": big}).status_code, 413)
        # الاسم/الهوية قبل الصورة مرفوضان
        self.assertEqual(self.client.post("/api/register/profile", json={"registrationToken": tok, "fullName": "مستخدم تجريبي", "nationalId": NID}).status_code, 400)
        self.assertEqual(self._photo(tok).status_code, 200)
        for nm, nid in (("اسم", NID), ("مستخدم تجريبي", "12ab"), ("مستخدم تجريبي", "123")):
            r = self.client.post("/api/register/profile", json={"registrationToken": tok, "fullName": nm, "nationalId": nid})
            self.assertEqual(r.status_code, 422, (nm, nid))
        self.assertEqual(self.client.post("/api/register/profile", json={"registrationToken": tok, "fullName": "مستخدم تجريبي", "nationalId": NID}).status_code, 200)
        self.assertEqual(self.client.post("/api/register/complete", json={"registrationToken": tok, "password": "short"}).status_code, 422)

    def test_logs_never_contain_code_or_id(self) -> None:
        records: list[str] = []

        class _H(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                records.append(record.getMessage())

        h = _H()
        rf.log.addHandler(h)
        old = rf.log.level
        rf.log.setLevel(logging.DEBUG)
        try:
            tok = self._token()
            self._photo(tok)
            self.client.post("/api/register/profile", json={"registrationToken": tok, "fullName": "مستخدم تجريبي", "nationalId": NID})
            self.client.post("/api/register/complete", json={"registrationToken": tok, "password": "Str0ng-Pass-Demo!"})
        finally:
            rf.log.removeHandler(h)
            rf.log.setLevel(old)
        blob = "\n".join(records)
        self.assertIn("verification code generated", blob)
        self.assertNotIn(self.mailer.codes[-1], blob)
        self.assertNotIn(NID, blob)
        self.assertNotIn("مستخدم تجريبي", blob)
        self.assertNotIn(EMAIL, blob)

    def test_dev_echo_only_when_enabled(self) -> None:
        os.environ["SU_REG_DEV_ECHO"] = "1"
        try:
            r = self.client.post("/api/register/email/start", json={"email": EMAIL})
            self.assertEqual(len(r.json().get("devCode", "")), 6)
        finally:
            os.environ.pop("SU_REG_DEV_ECHO", None)


if __name__ == "__main__":
    unittest.main()
