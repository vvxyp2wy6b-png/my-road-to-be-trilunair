"""
محرك الأوامر الموحّد بمنع التكرار الحقيقي (Single-Path Idempotent Order Engine — v3.1).
المشروع: My Road to be Trilunair Dr.MaJoOoOoOoD (SUDANESE TRILLIONAIRE)

الضمانات المعمارية:
1. معاملة قاعدة بيانات ذرية واحدة (PostgreSQL FOR UPDATE / SQLite BEGIN IMMEDIATE):
   - فحص idempotency_key أولاً قبل فحص الرصيد أو version.
   - حجز الرصيد/الكمية قبل أي اتصال بـ Binance.
   - قيود UNIQUE(account_id, mode, idempotency_key) و UNIQUE(account_id, mode, client_order_id).
2. منع إعادة الإرسال التلقائي للأوامر المجهولة (UNKNOWN):
   - عند انقطاع الاتصال أو خطأ -2013 يبقى الطلب وحجزه قائمين حتى تسوية موثقة من Binance.
3. حمايات الوضع الحقيقي (LIVE):
   - سقف تعرّض كلي 30$ وأقصى أمر 10$ مفروض على الخادم.
   - فصل كامل بين TEST (Testnet) و LIVE (يتطلب LIVE_MODE=1 + مفتاح تداول Spot فقط + تفعيل بالبصمة).
   - زر طوارئ يضبط HALT في DB ويلغي أوامر التطبيق (htb-*) فقط أمراً أمراً.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import sqlite3
import stat
import time
from typing import Any, Callable, Protocol
import urllib.error
import urllib.parse
import urllib.request
import uuid

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app.database import append_audit_log, db_session, is_postgres_active, utc_now_iso
from app.security import require_authenticated_session_or_secret
from app.webauthn_passkeys import verify_step_up_token

# حدود المخاطر الافتراضية على الخادم (قابلة للضبط عبر متغيرات البيئة)
DEFAULT_MAX_EXPOSURE_USD = float(os.getenv("TRILUNAIR_MAX_EXPOSURE_USD", "30.0"))
DEFAULT_MAX_ORDER_USD = float(os.getenv("TRILUNAIR_MAX_ORDER_USD", "10.0"))
FEE_RESERVE_RATE = 0.0015  # 0.15% مخصص رسوم احتياطي عند الحجز

# حدود الخسارة اليومية
DAILY_LOSS_WARN_PCT = 1.5
DAILY_LOSS_PAUSE_BUY_PCT = 2.5
DAILY_LOSS_FULL_HALT_PCT = 3.0

# حدود التنبيهات للمراكز
TAKE_PROFIT_ALERT_PCT = 3.0
STOP_LOSS_ALERT_PCT = -1.5

SINGLE_PATH_PREFIX = "htb-"

single_path_router = APIRouter(prefix="/api", tags=["Single-Path Orders Engine (v3.1)"])


def _today_utc_key() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def compute_idempotency_key(
    *,
    account_id: str,
    mode: str,
    side: str,
    opportunity_id: str = "",
    date_key: str = "",
    position_id: str = "",
    position_version: int = 0,
    qty: float = 0.0,
) -> str:
    """حساب مفتاح منع التكرار الحتمي للشراء والبيع."""
    side_u = side.upper()
    if side_u == "BUY":
        dkey = date_key or _today_utc_key()
        raw = f"{account_id}:{mode}:BUY:{opportunity_id}:{dkey}"
    else:
        qty_norm = f"{qty:.10f}".rstrip("0").rstrip(".") or "0"
        raw = f"{account_id}:{mode}:SELL:{position_id}:{position_version}:{qty_norm}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def compute_client_order_id(symbol: str, side: str, idempotency_key: str) -> str:
    """توليد client_order_id بطول <= 36 حرفاً بصيغة htb-<SYM>-<B|S>-<hash>."""
    sym_clean = "".join(ch for ch in symbol.upper() if ch.isalnum())[:10] or "SYM"
    side_ch = "B" if side.upper() == "BUY" else "S"
    short_hash = idempotency_key[:16]
    cid = f"htb-{sym_clean}-{side_ch}-{short_hash}"
    return cid[:36]


def round_step_down(value: float, step_size: float) -> float:
    """تقريب الكمية لأسفل حسب LOT_SIZE.stepSize."""
    if step_size <= 0:
        return value
    precision = max(0, int(round(-math.log10(step_size)))) if step_size < 1 else 0
    steps = math.floor((value + 1e-12) / step_size)
    return round(steps * step_size, precision)


# ==============================================================================
# 1. Database Schema & Initialization
# ==============================================================================


def ensure_single_path_tables() -> None:
    """إنشاء جداول محرك الأوامر الموحّد في PostgreSQL أو SQLite."""
    with db_session() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS order_requests (
                request_id TEXT PRIMARY KEY,
                account_id TEXT NOT NULL,
                mode TEXT NOT NULL,
                idempotency_key TEXT NOT NULL,
                client_order_id TEXT NOT NULL,
                opportunity_id TEXT NOT NULL DEFAULT '',
                position_id TEXT NOT NULL DEFAULT '',
                symbol TEXT NOT NULL,
                side TEXT NOT NULL,
                quote_usd REAL NOT NULL DEFAULT 0.0,
                qty REAL NOT NULL DEFAULT 0.0,
                status TEXT NOT NULL,
                binance_order_id TEXT NOT NULL DEFAULT '',
                executed_qty REAL NOT NULL DEFAULT 0.0,
                cummulative_quote REAL NOT NULL DEFAULT 0.0,
                avg_price REAL NOT NULL DEFAULT 0.0,
                fee_total REAL NOT NULL DEFAULT 0.0,
                fee_asset TEXT NOT NULL DEFAULT 'USDT',
                last_error TEXT NOT NULL DEFAULT '',
                last_reconciled_at TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(account_id, mode, idempotency_key),
                UNIQUE(account_id, mode, client_order_id)
            );

            CREATE TABLE IF NOT EXISTS order_fills (
                fill_id TEXT PRIMARY KEY,
                request_id TEXT NOT NULL,
                account_id TEXT NOT NULL,
                mode TEXT NOT NULL,
                symbol TEXT NOT NULL,
                binance_trade_id TEXT NOT NULL,
                binance_order_id TEXT NOT NULL DEFAULT '',
                price REAL NOT NULL,
                qty REAL NOT NULL,
                quote_qty REAL NOT NULL,
                commission REAL NOT NULL DEFAULT 0.0,
                commission_asset TEXT NOT NULL DEFAULT 'USDT',
                commission_usd REAL NOT NULL DEFAULT 0.0,
                created_at TEXT NOT NULL,
                UNIQUE(account_id, mode, symbol, binance_trade_id)
            );

            CREATE TABLE IF NOT EXISTS account_budget (
                account_id TEXT NOT NULL,
                mode TEXT NOT NULL,
                available_usd REAL NOT NULL DEFAULT 0.0,
                reserved_usd REAL NOT NULL DEFAULT 0.0,
                reserved_qty_json TEXT NOT NULL DEFAULT '{}',
                daily_loss_usd REAL NOT NULL DEFAULT 0.0,
                daily_date TEXT NOT NULL DEFAULT '',
                halt_flag INTEGER NOT NULL DEFAULT 0,
                live_armed INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL,
                PRIMARY KEY(account_id, mode)
            );

            CREATE TABLE IF NOT EXISTS reservations (
                request_id TEXT PRIMARY KEY,
                account_id TEXT NOT NULL,
                mode TEXT NOT NULL,
                symbol TEXT NOT NULL,
                side TEXT NOT NULL,
                reserved_amount REAL NOT NULL,
                consumed_amount REAL NOT NULL DEFAULT 0.0,
                remaining_amount REAL NOT NULL,
                fee_reserve_usd REAL NOT NULL DEFAULT 0.0,
                status TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS sp_positions (
                position_id TEXT PRIMARY KEY,
                account_id TEXT NOT NULL,
                mode TEXT NOT NULL,
                symbol TEXT NOT NULL,
                qty REAL NOT NULL DEFAULT 0.0,
                avg_cost REAL NOT NULL DEFAULT 0.0,
                total_cost_usd REAL NOT NULL DEFAULT 0.0,
                total_fees_usd REAL NOT NULL DEFAULT 0.0,
                realized_pnl_usd REAL NOT NULL DEFAULT 0.0,
                version INTEGER NOT NULL DEFAULT 1,
                status TEXT NOT NULL DEFAULT 'OPEN',
                updated_at TEXT NOT NULL,
                UNIQUE(account_id, mode, symbol)
            );

            CREATE TABLE IF NOT EXISTS sp_alerts (
                alert_id TEXT PRIMARY KEY,
                account_id TEXT NOT NULL,
                mode TEXT NOT NULL,
                position_id TEXT NOT NULL,
                symbol TEXT NOT NULL,
                alert_type TEXT NOT NULL,
                message TEXT NOT NULL,
                acknowledged INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                UNIQUE(account_id, mode, position_id, alert_type)
            );
            """
        )


def ensure_budget_row(conn: Any, account_id: str, mode: str, initial_available_usd: float = 0.0) -> dict[str, Any]:
    """التأكد من وجود صف ميزانية للحساب والوضع، وقفله عند الحاجة."""
    today = _today_utc_key()
    if getattr(conn, "is_postgres", False):
        row = conn.execute(
            "SELECT * FROM account_budget WHERE account_id = ? AND mode = ? FOR UPDATE",
            (account_id, mode),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT * FROM account_budget WHERE account_id = ? AND mode = ?",
            (account_id, mode),
        ).fetchone()

    if row is None:
        now = utc_now_iso()
        conn.execute(
            """
            INSERT INTO account_budget (
                account_id, mode, available_usd, reserved_usd, reserved_qty_json,
                daily_loss_usd, daily_date, halt_flag, live_armed, updated_at
            ) VALUES (?, ?, ?, 0.0, '{}', 0.0, ?, 0, 0, ?)
            """,
            (account_id, mode, float(initial_available_usd), today, now),
        )
        if getattr(conn, "is_postgres", False):
            row = conn.execute(
                "SELECT * FROM account_budget WHERE account_id = ? AND mode = ? FOR UPDATE",
                (account_id, mode),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM account_budget WHERE account_id = ? AND mode = ?",
                (account_id, mode),
            ).fetchone()

    rd = dict(row)
    if rd.get("daily_date") != today:
        conn.execute(
            "UPDATE account_budget SET daily_loss_usd = 0.0, daily_date = ?, updated_at = ? WHERE account_id = ? AND mode = ?",
            (today, utc_now_iso(), account_id, mode),
        )
        rd["daily_loss_usd"] = 0.0
        rd["daily_date"] = today
    return rd


# ==============================================================================
# 2. Binance Spot Adapter Interface (Real Testnet/Live + Fault-Injectable Mock)
# ==============================================================================


class BinanceSpotClientProtocol(Protocol):
    def get_exchange_info(self, symbol: str) -> dict[str, Any]: ...
    def place_spot_order(
        self,
        *,
        symbol: str,
        side: str,
        client_order_id: str,
        quote_usd: float | None = None,
        quantity: float | None = None,
    ) -> dict[str, Any]: ...
    def get_order_by_client_id(self, *, symbol: str, orig_client_order_id: str) -> dict[str, Any]: ...
    def get_my_trades(self, *, symbol: str, order_id: str | None = None) -> list[dict[str, Any]]: ...
    def cancel_order_by_client_id(self, *, symbol: str, orig_client_order_id: str) -> dict[str, Any]: ...
    def get_api_restrictions(self) -> dict[str, Any]: ...
    def get_account_balances(self) -> dict[str, float]: ...


class BinanceTransportUnknownError(RuntimeError):
    """خطأ اتصال أو انقطاع رد بعد إرسال الأمر؛ يجعل الحالة UNKNOWN دون إعادة إرسال."""


class BinanceOrderNotFoundError(RuntimeError):
    """رمز Binance -2013: الأمر غير موجود عند الاستعلام."""


class BinanceRejectedError(RuntimeError):
    """رفض مؤكد من Binance قبل أي تنفيذ. هذا المسار وحده يحرر الحجز."""


_FILL_SAVE_FAILURES_LEFT = 0
_AUDIT_FAILURES_LEFT = 0


def fail_next_fill_saves(count: int = 1) -> None:
    """حقن فشل حفظ التعبئة بعد قبول الأمر — للاختبارات فقط."""
    global _FILL_SAVE_FAILURES_LEFT
    _FILL_SAVE_FAILURES_LEFT = max(0, int(count))


def fail_next_audits(count: int = 1) -> None:
    """حقن فشل كتابة التدقيق بعد حفظ التنفيذ — للاختبارات فقط."""
    global _AUDIT_FAILURES_LEFT
    _AUDIT_FAILURES_LEFT = max(0, int(count))


DEFAULT_ED25519_PRIVATE_KEY_PATH = "/etc/trilunair/keys/binance_ed25519_private.pem"


class LiveOrTestnetBinanceClient:
    """عميل Binance Spot REST مباشر (Testnet أو Live) بتوقيع Ed25519 فقط من ملف الخادم."""

    def __init__(self, mode: str) -> None:
        self.mode = mode.upper()
        if self.mode == "LIVE":
            self.base_url = os.getenv("BINANCE_LIVE_BASE_URL", "https://api.binance.com").rstrip("/")
            self.api_key = os.getenv("BINANCE_LIVE_API_KEY", "").strip()
            self.private_key_path = (
                os.getenv("BINANCE_LIVE_ED25519_PRIVATE_KEY_PATH", "").strip()
                or os.getenv("BINANCE_ED25519_PRIVATE_KEY_PATH", "").strip()
                or DEFAULT_ED25519_PRIVATE_KEY_PATH
            )
        else:
            self._load_testnet_env()
            self.base_url = os.getenv("BINANCE_TESTNET_BASE_URL", "https://testnet.binance.vision").rstrip("/")
            self.api_key = os.getenv("BINANCE_TESTNET_API_KEY", "").strip()
            self.api_secret = os.getenv("BINANCE_TESTNET_API_SECRET", "").strip()
            self.auth_type = os.getenv("BINANCE_TESTNET_AUTH_TYPE", "ED25519").strip().upper()
            self.private_key_path = (
                os.getenv("BINANCE_TESTNET_ED25519_PRIVATE_KEY_PATH", "").strip()
                or os.getenv("BINANCE_ED25519_PRIVATE_KEY_PATH", "").strip()
                or str(Path.home() / "trilunair_ed25519_private.pem")
            )

    def _load_testnet_env(self) -> None:
        """يقرأ مفاتيح الاختبار من backend/.env إن لم تكن في بيئة العملية. لا يطبع القيم."""
        if os.getenv("BINANCE_TESTNET_API_KEY", "").strip():
            return
        env_path = Path(__file__).resolve().parents[1] / ".env"
        if not env_path.is_file():
            return
        for raw in env_path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            name, _, value = line.partition("=")
            name = name.strip()
            if name.startswith("BINANCE_TESTNET_") and not os.getenv(name):
                os.environ[name] = value.strip().strip('"').strip("'")

    def _load_ed25519_private_key(self) -> Ed25519PrivateKey:
        key_file = Path(self.private_key_path)
        if not key_file.exists():
            raise RuntimeError(f"ملف المفتاح الخاص Ed25519 غير موجود على الخادم: {key_file}")
        file_mode = stat.S_IMODE(key_file.stat().st_mode)
        if (file_mode & 0o077) != 0:
            raise RuntimeError(f"صلاحيات ملف Ed25519 غير آمنة ({oct(file_mode)}) — يجب أن تكون 0600.")
        loaded = load_pem_private_key(key_file.read_bytes(), password=None)
        if not isinstance(loaded, Ed25519PrivateKey):
            raise RuntimeError("الملف المحمّل ليس مفتاح Ed25519 صالحاً.")
        return loaded

    def _ensure_keys(self) -> Ed25519PrivateKey:
        if not self.api_key:
            raise RuntimeError(f"معرّف مفتاح Binance ({'BINANCE_LIVE_API_KEY' if self.mode == 'LIVE' else 'BINANCE_TESTNET_API_KEY'}) غير مضبوط.")
        return self._load_ed25519_private_key()

    def sign_payload_ed25519(self, query_string: str) -> str:
        """توقيع سلسلة الاستعلام بمفتاح Ed25519 الخاص وإرجاع التوقيع بترميز Base64."""
        priv_key = self._ensure_keys()
        sig_bytes = priv_key.sign(query_string.encode("ascii"))
        return base64.b64encode(sig_bytes).decode("ascii")

    def _signed_request(self, method: str, path: str, params: dict[str, Any]) -> Any:
        p = dict(params)
        p["timestamp"] = int(time.time() * 1000)
        p.setdefault("recvWindow", 5000)
        query = urllib.parse.urlencode(p)
        if self.mode != "LIVE" and getattr(self, "auth_type", "") == "HMAC" and getattr(self, "api_secret", ""):
            sig = hmac.new(self.api_secret.encode("utf-8"), query.encode("ascii"), hashlib.sha256).hexdigest()
        else:
            sig = urllib.parse.quote(self.sign_payload_ed25519(query), safe="")
        full_query = f"{query}&signature={sig}"
        url = f"{self.base_url}{path}?{full_query}" if method in ("GET", "DELETE") else f"{self.base_url}{path}"
        data = None if method in ("GET", "DELETE") else full_query.encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={
                "X-MBX-APIKEY": self.api_key,
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            parsed: dict[str, Any] = {}
            try:
                loaded = json.loads(body)
                if isinstance(loaded, dict):
                    parsed = loaded
            except json.JSONDecodeError:
                parsed = {}
            if parsed.get("code") == -2013:
                raise BinanceOrderNotFoundError(str(parsed.get("msg") or "Order does not exist")) from exc
            if exc.code in (400, 401, 403) and parsed.get("code") is not None:
                raise BinanceRejectedError(
                    f"Binance رفض مؤكد {parsed.get('code')}: {parsed.get('msg', body[:180])}"
                ) from exc
            raise BinanceTransportUnknownError(f"HTTP {exc.code}: {body[:300]}") from exc
        except (TimeoutError, urllib.error.URLError, OSError) as exc:
            raise BinanceTransportUnknownError(f"Network/timeout after request: {exc}") from exc

    def get_exchange_info(self, symbol: str) -> dict[str, Any]:
        url = f"{self.base_url}/api/v3/exchangeInfo?symbol={urllib.parse.quote(symbol.upper())}"
        try:
            with urllib.request.urlopen(url, timeout=6) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            symbols = data.get("symbols") or []
            if not symbols:
                raise RuntimeError(f"الرمز {symbol} غير موجود في exchangeInfo")
            filters = {f["filterType"]: f for f in symbols[0].get("filters", [])}
            lot = filters.get("LOT_SIZE", {})
            notional = filters.get("NOTIONAL") or filters.get("MIN_NOTIONAL") or {}
            return {
                "symbol": symbol.upper(),
                "stepSize": float(lot.get("stepSize", "0.00001")),
                "minQty": float(lot.get("minQty", "0.00001")),
                "minNotional": float(notional.get("minNotional", "5.0")),
            }
        except Exception as exc:
            raise RuntimeError(f"تعذر قراءة exchangeInfo للرمز {symbol}: {exc}") from exc

    def place_spot_order(
        self,
        *,
        symbol: str,
        side: str,
        client_order_id: str,
        quote_usd: float | None = None,
        quantity: float | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "symbol": symbol.upper(),
            "side": side.upper(),
            "type": "MARKET",
            "newClientOrderId": client_order_id,
            "newOrderRespType": "FULL",
        }
        if side.upper() == "BUY":
            if quote_usd is None or quote_usd <= 0:
                raise ValueError("quote_usd مطلوب لأمر الشراء")
            params["quoteOrderQty"] = f"{quote_usd:.2f}"
        else:
            if quantity is None or quantity <= 0:
                raise ValueError("quantity مطلوب لأمر البيع")
            params["quantity"] = f"{quantity:.8f}".rstrip("0").rstrip(".")
        return self._signed_request("POST", "/api/v3/order", params)

    def start_user_data_stream(self) -> str:
        """إعادة الاشتراك في User Data Stream بمفتاح الاستماع. لا يرسل أمر تداول."""
        self._ensure_keys()
        url = f"{self.base_url}/api/v3/userDataStream"
        req = urllib.request.Request(
            url,
            data=b"",
            method="POST",
            headers={"X-MBX-APIKEY": self.api_key},
        )
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except (TimeoutError, urllib.error.URLError, OSError) as exc:
            raise BinanceTransportUnknownError(f"تعذر فتح User Data Stream: {exc}") from exc
        listen_key = str(payload.get("listenKey") or "")
        if not listen_key:
            raise BinanceTransportUnknownError("Binance لم يعد listenKey")
        return listen_key

    def get_order_by_client_id(self, *, symbol: str, orig_client_order_id: str) -> dict[str, Any]:
        return self._signed_request(
            "GET",
            "/api/v3/order",
            {"symbol": symbol.upper(), "origClientOrderId": orig_client_order_id},
        )

    def get_my_trades(self, *, symbol: str, order_id: str | None = None) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"symbol": symbol.upper(), "limit": 50}
        if order_id:
            params["orderId"] = order_id
        res = self._signed_request("GET", "/api/v3/myTrades", params)
        return list(res) if isinstance(res, list) else []

    def cancel_order_by_client_id(self, *, symbol: str, orig_client_order_id: str) -> dict[str, Any]:
        return self._signed_request(
            "DELETE",
            "/api/v3/order",
            {"symbol": symbol.upper(), "origClientOrderId": orig_client_order_id},
        )

    def get_api_restrictions(self) -> dict[str, Any]:
        return self._signed_request("GET", "/sapi/v1/account/apiRestrictions", {})

    def get_account_balances(self) -> dict[str, float]:
        acc = self._signed_request("GET", "/api/v3/account", {})
        out: dict[str, float] = {}
        for b in acc.get("balances", []):
            free = float(b.get("free", 0.0))
            if free > 0:
                out[str(b.get("asset", ""))] = free
        return out


_CUSTOM_CLIENT_FACTORY: Callable[[str], BinanceSpotClientProtocol] | None = None


def set_binance_client_factory(factory: Callable[[str], BinanceSpotClientProtocol] | None) -> None:
    """حقن عميل Binance للاختبارات المعزولة فقط."""
    global _CUSTOM_CLIENT_FACTORY
    _CUSTOM_CLIENT_FACTORY = factory


def get_binance_client(mode: str) -> BinanceSpotClientProtocol:
    if _CUSTOM_CLIENT_FACTORY is not None:
        return _CUSTOM_CLIENT_FACTORY(mode)
    return LiveOrTestnetBinanceClient(mode)


# ==============================================================================
# 3. Core Order Engine Logic (v3.1)
# ==============================================================================


class CreateOrderInput(BaseModel):
    account_id: str = Field(default="default", min_length=1, max_length=64)
    mode: str = Field(default="TEST", pattern="^(TEST|LIVE)$")
    symbol: str = Field(..., min_length=3, max_length=20)
    side: str = Field(..., pattern="^(BUY|SELL)$")
    opportunity_id: str = Field(default="", max_length=128)
    date_key: str = Field(default="", max_length=32)
    quote_usd: float = Field(default=0.0, ge=0.0)
    position_id: str = Field(default="", max_length=128)
    position_version: int = Field(default=0, ge=0)
    qty: float = Field(default=0.0, ge=0.0)


def _check_live_safety_gate(mode: str, client: BinanceSpotClientProtocol, budget_row: dict[str, Any]) -> None:
    """التحقق الصارم من شروط الوضع الحقيقي LIVE."""
    if mode != "LIVE":
        return
    if os.getenv("LIVE_MODE", "0").strip() != "1":
        raise HTTPException(status_code=403, detail="الوضع الحقيقي معطل: متغير البيئة LIVE_MODE=1 غير مضبوط.")
    if not bool(budget_row.get("live_armed", 0)):
        raise HTTPException(status_code=403, detail="الوضع الحقيقي غير مفعّل بالبصمة (WebAuthn) بعد.")
    # فحص صلاحيات المفتاح (ممنوع السحب/التحويل/Futures/Margin)
    try:
        restr = client.get_api_restrictions()
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"تعذر التحقق من صلاحيات مفتاح Binance: {exc}") from exc
    forbidden_flags = [
        k
        for k in ("enableWithdrawals", "enableInternalTransfer", "enableFutures", "enableMargin", "enableVanillaOptions")
        if bool(restr.get(k, False))
    ]
    if forbidden_flags:
        raise HTTPException(
            status_code=403,
            detail=f"رفض التشغيل الحقيقي: مفتاح Binance يملك صلاحيات خطرة مفعّلة ({', '.join(forbidden_flags)}).",
        )


def _apply_fills_and_update_position(
    conn: Any,
    *,
    req_row: dict[str, Any],
    order_resp: dict[str, Any],
    trades: list[dict[str, Any]],
) -> dict[str, Any]:
    """تحديث التعبئات الفعلية، الحجز، المركز، والميزانية بناءً على رد موثق من Binance."""
    global _FILL_SAVE_FAILURES_LEFT
    if _FILL_SAVE_FAILURES_LEFT > 0:
        _FILL_SAVE_FAILURES_LEFT -= 1
        raise RuntimeError("تعذر حفظ التعبئة بعد قبول الأمر")
    now = utc_now_iso()
    request_id = str(req_row["request_id"])
    account_id = str(req_row["account_id"])
    mode = str(req_row["mode"])
    symbol = str(req_row["symbol"]).upper()
    side = str(req_row["side"]).upper()

    status = str(order_resp.get("status", req_row["status"])).upper()
    binance_order_id = str(order_resp.get("orderId", req_row.get("binance_order_id", "")))
    executed_qty = float(order_resp.get("executedQty", 0.0) or 0.0)
    cum_quote = float(order_resp.get("cummulativeQuoteQty", 0.0) or 0.0)
    avg_price = (cum_quote / executed_qty) if executed_qty > 0 else 0.0

    # تجميع التعبئات (fills من رد الأمر أو myTrades)
    raw_fills = list(order_resp.get("fills") or [])
    if not raw_fills and trades:
        raw_fills = trades

    fee_total = 0.0
    fee_asset = "USDT"
    base_asset = symbol.replace("USDT", "")

    for idx, f in enumerate(raw_fills):
        trade_id = str(f.get("tradeId") or f.get("id") or f"{binance_order_id}-{idx}")
        f_price = float(f.get("price", avg_price or 0.0))
        f_qty = float(f.get("qty", 0.0))
        f_quote = float(f.get("quoteQty", f_price * f_qty))
        f_comm = float(f.get("commission", 0.0))
        f_asset = str(f.get("commissionAsset", "USDT"))
        if f_asset == "USDT":
            f_comm_usd = f_comm
        elif f_asset == base_asset and f_price > 0:
            f_comm_usd = f_comm * f_price
        else:
            f_comm_usd = f_comm  # تقريب آمن للعرض فقط
        fee_total += f_comm
        fee_asset = f_asset

        # إدراج متكرر آمن عبر UNIQUE(account_id, mode, symbol, binance_trade_id)
        try:
            conn.execute(
                """
                INSERT INTO order_fills (
                    fill_id, request_id, account_id, mode, symbol, binance_trade_id,
                    binance_order_id, price, qty, quote_qty, commission, commission_asset,
                    commission_usd, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(uuid.uuid4()),
                    request_id,
                    account_id,
                    mode,
                    symbol,
                    trade_id,
                    binance_order_id,
                    f_price,
                    f_qty,
                    f_quote,
                    f_comm,
                    f_asset,
                    f_comm_usd,
                    now,
                ),
            )
        except Exception:
            pass  # التعبئة مسجلة مسبقاً

    # حساب إجمالي الرسوم المسجلة بالدولار لهذا الطلب
    fee_rows = conn.execute(
        "SELECT COALESCE(SUM(commission_usd), 0.0) AS s FROM order_fills WHERE request_id = ?",
        (request_id,),
    ).fetchone()
    total_fees_usd = float(dict(fee_rows)["s"]) if fee_rows else 0.0

    # تحديث صف الطلب
    conn.execute(
        """
        UPDATE order_requests
        SET status = ?, binance_order_id = ?, executed_qty = ?, cummulative_quote = ?,
            avg_price = ?, fee_total = ?, fee_asset = ?, last_reconciled_at = ?, updated_at = ?
        WHERE request_id = ?
        """,
        (status, binance_order_id, executed_qty, cum_quote, avg_price, fee_total, fee_asset, now, now, request_id),
    )

    # تحديث الحجز والميزانية والمركز
    res_row = conn.execute("SELECT * FROM reservations WHERE request_id = ?", (request_id,)).fetchone()
    budget = ensure_budget_row(conn, account_id, mode)
    reserved_qty_map = json.loads(str(budget.get("reserved_qty_json") or "{}"))

    if res_row is not None:
        res_d = dict(res_row)
        prev_consumed = float(res_d["consumed_amount"])
        reserved_amt = float(res_d["reserved_amount"])

        if side == "BUY":
            consumed_now = cum_quote + total_fees_usd
            delta_consumed = max(0.0, consumed_now - prev_consumed)
            if status == "FILLED":
                new_res_status = "CONSUMED"
                new_remaining = 0.0
                release_amt = max(0.0, reserved_amt - prev_consumed)
                new_available = max(0.0, float(budget["available_usd"]) - consumed_now)
                new_reserved_usd = max(0.0, float(budget["reserved_usd"]) - reserved_amt)
            elif status in ("CANCELED", "REJECTED", "EXPIRED"):
                new_res_status = "RELEASED" if consumed_now == 0 else "CONSUMED"
                new_remaining = 0.0
                new_available = max(0.0, float(budget["available_usd"]) - consumed_now)
                new_reserved_usd = max(0.0, float(budget["reserved_usd"]) - reserved_amt)
            else:  # NEW / PARTIALLY_FILLED
                new_res_status = "PARTIALLY_CONSUMED" if consumed_now > 0 else "HELD"
                new_remaining = max(0.0, reserved_amt - consumed_now)
                new_available = max(0.0, float(budget["available_usd"]) - delta_consumed)
                new_reserved_usd = max(0.0, float(budget["reserved_usd"]) - delta_consumed)
            conn.execute(
                "UPDATE account_budget SET available_usd = ?, reserved_usd = ?, updated_at = ? WHERE account_id = ? AND mode = ?",
                (new_available, new_reserved_usd, now, account_id, mode),
            )
            conn.execute(
                "UPDATE reservations SET consumed_amount = ?, remaining_amount = ?, status = ?, updated_at = ? WHERE request_id = ?",
                (consumed_now, new_remaining, new_res_status, now, request_id),
            )
        else:  # SELL
            consumed_now = executed_qty
            if status in ("FILLED", "CANCELED", "REJECTED", "EXPIRED"):
                new_res_status = "CONSUMED" if consumed_now > 0 else "RELEASED"
                new_remaining = 0.0
                cur_sym_res = float(reserved_qty_map.get(symbol, 0.0))
                reserved_qty_map[symbol] = max(0.0, cur_sym_res - float(res_d["remaining_amount"]))
                net_proceeds = max(0.0, cum_quote - total_fees_usd)
                new_available = float(budget["available_usd"]) + net_proceeds
                conn.execute(
                    "UPDATE account_budget SET available_usd = ?, reserved_qty_json = ?, updated_at = ? WHERE account_id = ? AND mode = ?",
                    (new_available, json.dumps(reserved_qty_map), now, account_id, mode),
                )
            else:
                new_res_status = "PARTIALLY_CONSUMED" if consumed_now > 0 else "HELD"
                new_remaining = max(0.0, reserved_amt - consumed_now)
            conn.execute(
                "UPDATE reservations SET consumed_amount = ?, remaining_amount = ?, status = ?, updated_at = ? WHERE request_id = ?",
                (consumed_now, new_remaining, new_res_status, now, request_id),
            )

    # تحديث المركز (sp_positions) إذا كان هناك تنفيذ فعلي وإغلاق نهائي أو تعبئة جديدة
    if executed_qty > 0 and status in ("FILLED", "PARTIALLY_FILLED", "CANCELED", "EXPIRED"):
        pos_row = conn.execute(
            "SELECT * FROM sp_positions WHERE account_id = ? AND mode = ? AND symbol = ?",
            (account_id, mode, symbol),
        ).fetchone()
        if side == "BUY":
            # الكمية الصافية قد تنقص إذا اقتُطعت الرسوم من الأصل الأساسي
            net_qty = executed_qty
            if fee_asset == base_asset:
                net_qty = max(0.0, executed_qty - fee_total)
            cost_with_fees = cum_quote + total_fees_usd
            if pos_row is None:
                avg_c = (cost_with_fees / net_qty) if net_qty > 0 else 0.0
                conn.execute(
                    """
                    INSERT INTO sp_positions (
                        position_id, account_id, mode, symbol, qty, avg_cost,
                        total_cost_usd, total_fees_usd, realized_pnl_usd, version, status, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0.0, 1, 'OPEN', ?)
                    """,
                    (str(uuid.uuid4()), account_id, mode, symbol, net_qty, avg_c, cost_with_fees, total_fees_usd, now),
                )
            else:
                pd = dict(pos_row)
                new_qty = float(pd["qty"]) + net_qty
                new_cost = float(pd["total_cost_usd"]) + cost_with_fees
                new_avg = (new_cost / new_qty) if new_qty > 0 else 0.0
                conn.execute(
                    """
                    UPDATE sp_positions
                    SET qty = ?, total_cost_usd = ?, avg_cost = ?, total_fees_usd = total_fees_usd + ?,
                        version = version + 1, status = 'OPEN', updated_at = ?
                    WHERE position_id = ?
                    """,
                    (new_qty, new_cost, new_avg, total_fees_usd, now, pd["position_id"]),
                )
        elif pos_row is not None:  # SELL
            pd = dict(pos_row)
            old_qty = float(pd["qty"])
            avg_c = float(pd["avg_cost"])
            sold_qty = min(old_qty, executed_qty)
            rem_qty = max(0.0, old_qty - sold_qty)
            realized = (cum_quote - (avg_c * sold_qty) - total_fees_usd)
            new_cost = rem_qty * avg_c
            new_status = "CLOSED" if rem_qty <= 1e-10 else "OPEN"
            conn.execute(
                """
                UPDATE sp_positions
                SET qty = ?, total_cost_usd = ?, total_fees_usd = total_fees_usd + ?,
                    realized_pnl_usd = realized_pnl_usd + ?, version = version + 1,
                    status = ?, updated_at = ?
                WHERE position_id = ?
                """,
                (rem_qty, new_cost, total_fees_usd, realized, new_status, now, pd["position_id"]),
            )
            if realized < 0:
                conn.execute(
                    "UPDATE account_budget SET daily_loss_usd = daily_loss_usd + ?, updated_at = ? WHERE account_id = ? AND mode = ?",
                    (abs(realized), now, account_id, mode),
                )

    updated = conn.execute("SELECT * FROM order_requests WHERE request_id = ?", (request_id,)).fetchone()
    return dict(updated)


def submit_single_path_order(payload: CreateOrderInput) -> dict[str, Any]:
    """تنفيذ طلب شراء أو بيع عبر مسار واحد ذري بمنع تكرار حقيقي."""
    ensure_single_path_tables()
    account_id = payload.account_id
    mode = payload.mode.upper()
    symbol = payload.symbol.upper()
    side = payload.side.upper()
    client = get_binance_client(mode)

    idem_key = compute_idempotency_key(
        account_id=account_id,
        mode=mode,
        side=side,
        opportunity_id=payload.opportunity_id,
        date_key=payload.date_key,
        position_id=payload.position_id,
        position_version=payload.position_version,
        qty=payload.qty,
    )
    client_order_id = compute_client_order_id(symbol, side, idem_key)

    request_id = str(uuid.uuid4())
    now = utc_now_iso()
    rounded_qty = payload.qty
    loss_warning: str | None = None

    # المرحلة الذرية (أ + ب + ج): القفل، فحص التكرار أولاً، ثم فحص القواعد والحجز
    with db_session() as conn:
        if not getattr(conn, "is_postgres", False):
            conn.execute("BEGIN IMMEDIATE")
        budget = ensure_budget_row(conn, account_id, mode)

        # (ب) فحص idempotency_key أولاً قبل فحص الرصيد أو version
        existing = conn.execute(
            "SELECT * FROM order_requests WHERE account_id = ? AND mode = ? AND idempotency_key = ?",
            (account_id, mode, idem_key),
        ).fetchone()
        if existing is not None:
            ex = dict(existing)
            same_params = (
                ex["symbol"] == symbol
                and ex["side"] == side
                and (
                    (side == "BUY" and abs(float(ex["quote_usd"]) - payload.quote_usd) < 1e-6)
                    or (side == "SELL" and abs(float(ex["qty"]) - payload.qty) < 1e-8)
                )
            )
            if not same_params:
                raise HTTPException(status_code=422, detail="تعارض مع طلب سابق بنفس مفتاح التكرار وبمبلغ أو كمية مختلفة.")
            return {"order": ex, "deduplicated": True}

        # (ج) طلب جديد فقط
        if int(budget.get("halt_flag", 0)) == 1:
            raise HTTPException(status_code=423, detail="النظام متوقف حالياً عبر زر الطوارئ (HALT).")

        _check_live_safety_gate(mode, client, budget)

        # فحص حدود الخسارة اليومية
        capital_base = max(DEFAULT_MAX_EXPOSURE_USD, float(budget["available_usd"]) + float(budget["reserved_usd"]))
        daily_loss_pct = (float(budget.get("daily_loss_usd", 0.0)) / capital_base * 100.0) if capital_base > 0 else 0.0
        if daily_loss_pct >= DAILY_LOSS_WARN_PCT:
            loss_warning = f"تحذير: الخسارة اليومية {daily_loss_pct:.2f}% بلغت حد 1.5%."
        if daily_loss_pct >= DAILY_LOSS_FULL_HALT_PCT:
            raise HTTPException(status_code=403, detail="تم إيقاف التداول لليوم لبلوغ حد الخسارة اليومي (3%).")
        if side == "BUY" and daily_loss_pct >= DAILY_LOSS_PAUSE_BUY_PCT:
            raise HTTPException(status_code=403, detail="تم إيقاف الشراء لليوم لبلوغ حد الخسارة اليومي (2.5%).")

        # فحص قواعد الزوج (LOT_SIZE / MIN_NOTIONAL)
        ex_info = client.get_exchange_info(symbol)
        min_notional = float(ex_info.get("minNotional", 5.0))
        step_size = float(ex_info.get("stepSize", 0.00001))

        if side == "BUY":
            if payload.quote_usd <= 0:
                raise HTTPException(status_code=422, detail="مبلغ الشراء يجب أن يكون أكبر من صفر.")
            if mode != "TEST" and payload.quote_usd > DEFAULT_MAX_ORDER_USD:
                raise HTTPException(status_code=400, detail=f"تجاوز الحد الأقصى للأمر الواحد ({DEFAULT_MAX_ORDER_USD}$).")
            if payload.quote_usd < min_notional:
                raise HTTPException(status_code=422, detail=f"المبلغ أقل من الحد الأدنى للزوج MIN_NOTIONAL ({min_notional}$).")

            # حساب التعرّض الكلي (المراكز المفتوحة + الحجوزات النشطة)
            pos_cost_row = conn.execute(
                "SELECT COALESCE(SUM(total_cost_usd), 0.0) AS s FROM sp_positions WHERE account_id = ? AND mode = ? AND status = 'OPEN'",
                (account_id, mode),
            ).fetchone()
            open_pos_usd = float(dict(pos_cost_row)["s"]) if pos_cost_row else 0.0
            active_res_usd = float(budget.get("reserved_usd", 0.0))
            stray_unknown = conn.execute(
                """
                SELECT COALESCE(SUM(o.quote_usd), 0.0) AS s
                FROM order_requests o
                LEFT JOIN reservations r ON r.request_id = o.request_id
                WHERE o.account_id = ? AND o.mode = ? AND o.side = 'BUY'
                  AND o.status IN ('UNKNOWN', 'SENDING', 'CREATED', 'NEW', 'PARTIALLY_FILLED')
                  AND (r.request_id IS NULL OR r.status NOT IN ('HELD', 'PARTIALLY_CONSUMED'))
                """,
                (account_id, mode),
            ).fetchone()
            stray_unknown_usd = float(dict(stray_unknown)["s"]) if stray_unknown else 0.0
            if mode == "TEST":
                try:
                    venue_free_now = float(client.get_account_balances().get("USDT", 0.0))
                except Exception:
                    venue_free_now = 0.0
                if venue_free_now > float(budget["available_usd"]):
                    conn.execute(
                        "UPDATE account_budget SET available_usd = ?, updated_at = ? WHERE account_id = ? AND mode = ?",
                        (venue_free_now, now, account_id, mode),
                    )
                    budget["available_usd"] = venue_free_now
            exposure_cap = DEFAULT_MAX_EXPOSURE_USD if mode != "TEST" else max(DEFAULT_MAX_EXPOSURE_USD, float(budget["available_usd"]))
            if open_pos_usd + active_res_usd + stray_unknown_usd + payload.quote_usd > exposure_cap + 1e-6:
                raise HTTPException(status_code=400, detail=f"تجاوز سقف التعرّض الكلي ({exposure_cap:g}$).")

            fee_res = round(payload.quote_usd * FEE_RESERVE_RATE, 6)
            needed = payload.quote_usd + fee_res
            free_usd = float(budget["available_usd"]) - float(budget["reserved_usd"])
            if mode == "TEST" and free_usd + 1e-9 < needed:
                try:
                    venue_free = float(client.get_account_balances().get("USDT", 0.0))
                except Exception:
                    venue_free = 0.0
                if venue_free + 1e-9 >= needed:
                    conn.execute(
                        "UPDATE account_budget SET available_usd = ?, updated_at = ? WHERE account_id = ? AND mode = ?",
                        (venue_free, now, account_id, mode),
                    )
                    budget["available_usd"] = venue_free
                    free_usd = venue_free - float(budget["reserved_usd"])
            if free_usd + 1e-9 < needed:
                raise HTTPException(status_code=400, detail="الرصيد المتاح غير كافٍ بعد احتساب الحجوزات والرسوم.")

            try:
                conn.execute(
                    """
                    INSERT INTO order_requests (
                        request_id, account_id, mode, idempotency_key, client_order_id,
                        opportunity_id, position_id, symbol, side, quote_usd, qty, status,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, '', ?, 'BUY', ?, 0.0, 'CREATED', ?, ?)
                    """,
                    (request_id, account_id, mode, idem_key, client_order_id, payload.opportunity_id, symbol, payload.quote_usd, now, now),
                )
            except (sqlite3.IntegrityError, Exception) as exc:
                if "unique" in str(exc).lower() or isinstance(exc, sqlite3.IntegrityError):
                    dup = conn.execute(
                        "SELECT * FROM order_requests WHERE account_id = ? AND mode = ? AND idempotency_key = ?",
                        (account_id, mode, idem_key),
                    ).fetchone()
                    if dup is not None:
                        return {"order": dict(dup), "deduplicated": True}
                raise

            conn.execute(
                """
                INSERT INTO reservations (
                    request_id, account_id, mode, symbol, side, reserved_amount,
                    consumed_amount, remaining_amount, fee_reserve_usd, status, updated_at
                ) VALUES (?, ?, ?, ?, 'BUY', ?, 0.0, ?, ?, 'HELD', ?)
                """,
                (request_id, account_id, mode, symbol, needed, needed, fee_res, now),
            )
            conn.execute(
                "UPDATE account_budget SET reserved_usd = reserved_usd + ?, updated_at = ? WHERE account_id = ? AND mode = ?",
                (needed, now, account_id, mode),
            )

        else:  # SELL
            pos_row = conn.execute(
                "SELECT * FROM sp_positions WHERE position_id = ? AND account_id = ? AND mode = ?",
                (payload.position_id, account_id, mode),
            ).fetchone()
            if pos_row is None:
                raise HTTPException(status_code=404, detail="المركز غير موجود.")
            pd = dict(pos_row)
            if int(pd["version"]) != int(payload.position_version):
                raise HTTPException(status_code=409, detail="تغيّر المركز منذ عرضه؛ أعد تحميل المحفظة قبل البيع.")

            rounded_qty = round_step_down(payload.qty, step_size)
            if rounded_qty <= 0 or rounded_qty < float(ex_info.get("minQty", 0.0)):
                raise HTTPException(status_code=422, detail="الكمية بعد التقريب لـ stepSize أقل من الحد الأدنى minQty.")

            est_notional = rounded_qty * float(pd["avg_cost"] or 0.0)
            if est_notional > 0 and est_notional < min_notional:
                raise HTTPException(status_code=422, detail=f"قيمة البيع المقدرة أقل من MIN_NOTIONAL ({min_notional}$).")

            reserved_qty_map = json.loads(str(budget.get("reserved_qty_json") or "{}"))
            already_res_qty = float(reserved_qty_map.get(symbol, 0.0))
            free_qty = float(pd["qty"]) - already_res_qty
            if free_qty + 1e-10 < rounded_qty:
                raise HTTPException(status_code=400, detail="الكمية المتاحة غير المحجوزة غير كافية للبيع.")

            try:
                conn.execute(
                    """
                    INSERT INTO order_requests (
                        request_id, account_id, mode, idempotency_key, client_order_id,
                        opportunity_id, position_id, symbol, side, quote_usd, qty, status,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, '', ?, ?, 'SELL', 0.0, ?, 'CREATED', ?, ?)
                    """,
                    (request_id, account_id, mode, idem_key, client_order_id, payload.position_id, symbol, rounded_qty, now, now),
                )
            except (sqlite3.IntegrityError, Exception) as exc:
                if "unique" in str(exc).lower() or isinstance(exc, sqlite3.IntegrityError):
                    dup = conn.execute(
                        "SELECT * FROM order_requests WHERE account_id = ? AND mode = ? AND idempotency_key = ?",
                        (account_id, mode, idem_key),
                    ).fetchone()
                    if dup is not None:
                        return {"order": dict(dup), "deduplicated": True}
                raise

            conn.execute(
                """
                INSERT INTO reservations (
                    request_id, account_id, mode, symbol, side, reserved_amount,
                    consumed_amount, remaining_amount, fee_reserve_usd, status, updated_at
                ) VALUES (?, ?, ?, ?, 'SELL', ?, 0.0, ?, 0.0, 'HELD', ?)
                """,
                (request_id, account_id, mode, symbol, rounded_qty, rounded_qty, now),
            )
            reserved_qty_map[symbol] = already_res_qty + rounded_qty
            conn.execute(
                "UPDATE account_budget SET reserved_qty_json = ?, updated_at = ? WHERE account_id = ? AND mode = ?",
                (json.dumps(reserved_qty_map), now, account_id, mode),
            )

    # CAS: CREATED -> SENDING (الفائز فقط يرسل)
    with db_session() as conn:
        cur = conn.execute(
            "UPDATE order_requests SET status = 'SENDING', updated_at = ? WHERE request_id = ? AND status = 'CREATED'",
            (utc_now_iso(), request_id),
        )
        if cur.rowcount != 1:
            row = conn.execute("SELECT * FROM order_requests WHERE request_id = ?", (request_id,)).fetchone()
            return {"order": dict(row), "deduplicated": True, "lossWarning": loss_warning}
        req_snapshot = dict(conn.execute("SELECT * FROM order_requests WHERE request_id = ?", (request_id,)).fetchone())

    return _dispatch_reserved_order(req_snapshot, loss_warning=loss_warning)


def _retry_audit(actor: str, action: str, severity: str, details_ar: str, details_en: str) -> bool:
    """إعادة محاولة التدقيق دون المساس بحالة التنفيذ المحفوظة."""
    global _AUDIT_FAILURES_LEFT
    for _ in range(3):
        if _AUDIT_FAILURES_LEFT > 0:
            _AUDIT_FAILURES_LEFT -= 1
            continue
        try:
            append_audit_log(
                actor=actor,
                source="SINGLE_PATH_ORDER",
                action=action,
                severity=severity,
                details_ar=details_ar,
                details_en=details_en,
            )
            return True
        except Exception:
            continue
    return False


def _mark_order_unknown(request_id: str, reason: str) -> dict[str, Any]:
    with db_session() as conn:
        conn.execute(
            "UPDATE order_requests SET status = 'UNKNOWN', last_error = ?, updated_at = ? WHERE request_id = ?",
            (reason[:500], utc_now_iso(), request_id),
        )
        updated = dict(conn.execute("SELECT * FROM order_requests WHERE request_id = ?", (request_id,)).fetchone())
    return updated


def _dispatch_reserved_order(req_snapshot: dict[str, Any], loss_warning: str | None = None) -> dict[str, Any]:
    """إرسال طلب محجوز مسبقاً. الرفض المؤكد فقط يحرر الحجز. فشل الحفظ أو غموض الرد يبقي الحجز."""
    request_id = str(req_snapshot["request_id"])
    account_id = str(req_snapshot["account_id"])
    symbol = str(req_snapshot["symbol"])
    side = str(req_snapshot["side"]).upper()
    client_order_id = str(req_snapshot["client_order_id"])
    quote_usd = float(req_snapshot.get("quote_usd") or 0.0)
    qty = float(req_snapshot.get("qty") or 0.0)
    client = get_binance_client(str(req_snapshot["mode"]))
    req_snapshot = {**req_snapshot, "status": "SENDING"}

    try:
        resp = client.place_spot_order(
            symbol=symbol,
            side=side,
            client_order_id=client_order_id,
            quote_usd=quote_usd if side == "BUY" else None,
            quantity=qty if side == "SELL" else None,
        )
    except BinanceRejectedError as exc:
        with db_session() as conn:
            updated = _apply_fills_and_update_position(
                conn,
                req_row=req_snapshot,
                order_resp={"status": "REJECTED", "executedQty": 0, "cummulativeQuoteQty": 0},
                trades=[],
            )
            conn.execute(
                "UPDATE order_requests SET last_error = ?, updated_at = ? WHERE request_id = ?",
                (str(exc), utc_now_iso(), request_id),
            )
            updated["last_error"] = str(exc)
        _retry_audit(
            account_id,
            "ORDER_REJECTED",
            "WARN",
            f"رفض مؤكد لأمر {side} على {symbol}",
            f"Confirmed rejection for {request_id}: {exc}",
        )
        return {"order": updated, "deduplicated": False, "lossWarning": loss_warning}

    except Exception as exc:
        updated = _mark_order_unknown(request_id, f"جارٍ التحقق: {exc}")
        _retry_audit(
            account_id,
            "ORDER_UNKNOWN",
            "WARN",
            f"تعذر تحديد نتيجة أمر {symbol} — الحجز قائم ولا إعادة إرسال",
            f"Uncertain result for {request_id}; reservation held",
        )
        return {
            "order": updated,
            "deduplicated": False,
            "verifying": True,
            "lossWarning": loss_warning,
        }

    try:
        with db_session() as conn:
            updated = _apply_fills_and_update_position(conn, req_row=req_snapshot, order_resp=resp, trades=[])
    except Exception as exc:
        updated = _mark_order_unknown(request_id, f"قُبل الأمر وتعذر حفظ التعبئة: {exc}")
        return {
            "order": updated,
            "deduplicated": False,
            "verifying": True,
            "lossWarning": loss_warning,
        }

    audit_ok = _retry_audit(
        account_id,
        "ORDER_EXECUTED",
        "INFO",
        f"تنفيذ أمر {side} للرمز {symbol} ({updated['status']})",
        f"Executed {side} order {request_id} for {symbol} ({updated['status']})",
    )
    return {
        "order": updated,
        "deduplicated": False,
        "auditPending": not audit_ok,
        "lossWarning": loss_warning,
    }


def resume_created_order(request_id: str) -> dict[str, Any]:
    """استعادة طلب محجوز توقف الخادم قبل إرساله (الحالة CREATED فقط)."""
    ensure_single_path_tables()
    with db_session() as conn:
        row = conn.execute("SELECT * FROM order_requests WHERE request_id = ?", (request_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="الطلب غير موجود.")
        current = dict(row)
        if current["status"] != "CREATED":
            return {"order": current, "resumed": False}
        cur = conn.execute(
            "UPDATE order_requests SET status = 'SENDING', updated_at = ? WHERE request_id = ? AND status = 'CREATED'",
            (utc_now_iso(), request_id),
        )
        if cur.rowcount != 1:
            again = dict(conn.execute("SELECT * FROM order_requests WHERE request_id = ?", (request_id,)).fetchone())
            return {"order": again, "resumed": False}
        current["status"] = "SENDING"
    dispatched = _dispatch_reserved_order(current)
    dispatched["resumed"] = True
    return dispatched


def reconcile_single_order(request_id: str) -> dict[str, Any]:
    """تسوية أمر معلق أو مجهول مع Binance فقط — بلا إعادة إرسال إطلاقاً."""
    ensure_single_path_tables()
    with db_session() as conn:
        row = conn.execute("SELECT * FROM order_requests WHERE request_id = ?", (request_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="الطلب غير موجود.")
        req_d = dict(row)

    client = get_binance_client(str(req_d["mode"]))
    now = utc_now_iso()
    try:
        order_resp = client.get_order_by_client_id(
            symbol=str(req_d["symbol"]),
            orig_client_order_id=str(req_d["client_order_id"]),
        )
        trades = client.get_my_trades(
            symbol=str(req_d["symbol"]),
            order_id=str(order_resp.get("orderId", "")) or None,
        )
        with db_session() as conn:
            updated = _apply_fills_and_update_position(conn, req_row=req_d, order_resp=order_resp, trades=trades)
        return {"order": updated, "resolved": True, "message": "تمت التسوية مع Binance."}

    except BinanceOrderNotFoundError as exc:
        # استمرار -2013 لا يطلق أي إرسال؛ الحجز يبقى قائماً!
        with db_session() as conn:
            conn.execute(
                "UPDATE order_requests SET status = 'UNKNOWN', last_error = ?, last_reconciled_at = ?, updated_at = ? WHERE request_id = ?",
                (f"غير محسوم (-2013) — المبلغ محجوز: {exc}", now, now, request_id),
            )
            updated = dict(conn.execute("SELECT * FROM order_requests WHERE request_id = ?", (request_id,)).fetchone())
        return {"order": updated, "resolved": False, "message": "غير محسوم — المبلغ محجوز."}

    except Exception as exc:
        with db_session() as conn:
            conn.execute(
                "UPDATE order_requests SET last_error = ?, last_reconciled_at = ?, updated_at = ? WHERE request_id = ?",
                (str(exc), now, now, request_id),
            )
            updated = dict(conn.execute("SELECT * FROM order_requests WHERE request_id = ?", (request_id,)).fetchone())
        return {"order": updated, "resolved": False, "message": f"تعذرت التسوية: {exc}"}


def reconcile_open_orders_on_startup() -> dict[str, Any]:
    """عند الإقلاع: أرسل الطلب المحجوز الذي لم يُرسل، وطابِق المفتوح والجزئي والمجهول دون إعادة إرسال."""
    ensure_single_path_tables()
    with db_session() as conn:
        created_rows = conn.execute(
            "SELECT request_id FROM order_requests WHERE status = 'CREATED'"
        ).fetchall()
        open_rows = conn.execute(
            "SELECT request_id FROM order_requests WHERE status IN ('SENDING', 'UNKNOWN', 'NEW', 'PARTIALLY_FILLED')"
        ).fetchall()
    results = []
    for r in created_rows:
        results.append(resume_created_order(str(dict(r)["request_id"])))
    for r in open_rows:
        results.append(reconcile_single_order(str(dict(r)["request_id"])))
    return {"checked": len(results), "results": results}


def resubscribe_user_data_stream(mode: str = "TEST") -> dict[str, Any]:
    """إعادة الاشتراك في تيار بيانات المستخدم بعد الانقطاع. لا يُنشئ أمر تداول."""
    client = get_binance_client(mode)
    starter = getattr(client, "start_user_data_stream", None)
    if starter is None:
        return {"resubscribed": False, "reason": "العميل لا يدعم User Data Stream"}
    listen_key = str(starter())
    return {"resubscribed": True, "listenKey": listen_key}


def execute_emergency_halt(account_id: str = "default", mode: str = "TEST") -> dict[str, Any]:
    """زر الطوارئ: إيقاف الإرسال فوراً (HALT) ثم إلغاء أوامر التطبيق المفتوحة (htb-*) أمراً أمراً."""
    ensure_single_path_tables()
    mode_u = mode.upper()
    now = utc_now_iso()
    with db_session() as conn:
        ensure_budget_row(conn, account_id, mode_u)
        conn.execute(
            "UPDATE account_budget SET halt_flag = 1, updated_at = ? WHERE account_id = ? AND mode = ?",
            (now, account_id, mode_u),
        )
        open_rows = conn.execute(
            """
            SELECT * FROM order_requests
            WHERE account_id = ? AND mode = ? AND status IN ('CREATED', 'SENDING', 'NEW', 'PARTIALLY_FILLED', 'UNKNOWN')
            """,
            (account_id, mode_u),
        ).fetchall()

    client = get_binance_client(mode_u)
    cancel_results: list[dict[str, Any]] = []
    for r in open_rows:
        rd = dict(r)
        cid = str(rd["client_order_id"])
        if not cid.startswith(SINGLE_PATH_PREFIX):
            continue  # لا نلغي أبداً أوامر خارج التطبيق
        try:
            resp = client.cancel_order_by_client_id(symbol=str(rd["symbol"]), orig_client_order_id=cid)
            with db_session() as conn:
                updated = _apply_fills_and_update_position(conn, req_row=rd, order_resp=resp, trades=[])
            cancel_results.append({"client_order_id": cid, "status": updated["status"], "canceled": True})
        except Exception as exc:
            cancel_results.append({"client_order_id": cid, "canceled": False, "error": str(exc)})

    append_audit_log(
        actor=account_id,
        source="EMERGENCY_HALT",
        action="HALT_TRIGGERED",
        severity="CRITICAL",
        details_ar=f"تفعيل زر الطوارئ في وضع {mode_u} وإلغاء أوامر التطبيق المفتوحة",
        details_en=f"Emergency halt triggered in {mode_u}; canceled {len(cancel_results)} app orders",
    )
    return {"halted": True, "account_id": account_id, "mode": mode_u, "cancelResults": cancel_results}


def evaluate_position_alerts(account_id: str, mode: str, market_prices: dict[str, float]) -> list[dict[str, Any]]:
    """تقييم تنبيهات الربح/الخسارة للمراكز المفتوحة دون أي بيع تلقائي."""
    ensure_single_path_tables()
    created_alerts: list[dict[str, Any]] = []
    with db_session() as conn:
        positions = conn.execute(
            "SELECT * FROM sp_positions WHERE account_id = ? AND mode = ? AND status = 'OPEN' AND qty > 0",
            (account_id, mode.upper()),
        ).fetchall()
        for p in positions:
            pd = dict(p)
            sym = str(pd["symbol"])
            price = float(market_prices.get(sym, 0.0))
            avg_c = float(pd["avg_cost"])
            if price <= 0 or avg_c <= 0:
                continue
            pnl_pct = ((price - avg_c) / avg_c) * 100.0
            alert_type = None
            msg = ""
            if pnl_pct >= TAKE_PROFIT_ALERT_PCT:
                alert_type = "TAKE_PROFIT"
                msg = f"وصل {sym} إلى ربح +{pnl_pct:.2f}% — جاهز لمراجعتك والبيع اليدوي."
            elif pnl_pct <= STOP_LOSS_ALERT_PCT:
                alert_type = "STOP_LOSS"
                msg = f"بلغ {sym} حد التنبيه {pnl_pct:.2f}% — راجع المركز في محفظتي."
            if alert_type:
                try:
                    aid = str(uuid.uuid4())
                    conn.execute(
                        """
                        INSERT INTO sp_alerts (alert_id, account_id, mode, position_id, symbol, alert_type, message, acknowledged, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)
                        """,
                        (aid, account_id, mode.upper(), pd["position_id"], sym, alert_type, msg, utc_now_iso()),
                    )
                    created_alerts.append({"alert_id": aid, "symbol": sym, "alert_type": alert_type, "message": msg})
                except Exception:
                    pass  # صف واحد فريد لكل مركز/نوع
    return created_alerts


# ==============================================================================
# 4. Authenticated API Endpoints (1.1 - 1.5)
# ==============================================================================


def _session_account_and_mode(request: Request) -> tuple[str, str]:
    """الحساب والوضع يُستخرجان من الجلسة وإعداد الخادم، لا من جسم الطلب."""
    auth = require_authenticated_session_or_secret(request)
    claims = auth.get("claims") or {}
    sub = str(claims.get("sub") or "default")
    account = "default" if sub in {"ADMIN", "OWNER_DR_MAJOOD", "default", ""} else sub[:64]
    mode = os.getenv("TRILUNAIR_ACTIVE_MODE", "TEST").strip().upper()
    if mode not in {"TEST", "LIVE"}:
        mode = "TEST"
    return account, mode


@single_path_router.post("/orders")
def api_create_order(
    payload: CreateOrderInput,
    request: Request,
) -> dict[str, Any]:
    account_id, mode = _session_account_and_mode(request)
    bound = payload.model_copy(update={"account_id": account_id, "mode": mode})
    return submit_single_path_order(bound)


@single_path_router.get("/orders/{request_id}")
def api_get_order_status(
    request_id: str,
    request: Request,
) -> dict[str, Any]:
    require_authenticated_session_or_secret(request)
    ensure_single_path_tables()
    with db_session() as conn:
        row = conn.execute("SELECT * FROM order_requests WHERE request_id = ?", (request_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="الطلب غير موجود.")
        fills = [
            dict(r)
            for r in conn.execute("SELECT * FROM order_fills WHERE request_id = ? ORDER BY created_at ASC", (request_id,)).fetchall()
        ]
    return {"order": dict(row), "fills": fills}


@single_path_router.get("/orders")
def api_list_orders(
    request: Request,
    account_id: str = "default",
    mode: str = "TEST",
) -> dict[str, Any]:
    account_id, mode = _session_account_and_mode(request)
    ensure_single_path_tables()
    with db_session() as conn:
        orders = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM order_requests WHERE account_id = ? AND mode = ? ORDER BY created_at DESC LIMIT 100",
                (account_id, mode.upper()),
            ).fetchall()
        ]
    return {"orders": orders}


@single_path_router.post("/orders/{request_id}/reconcile")
def api_reconcile_order(
    request_id: str,
    request: Request,
) -> dict[str, Any]:
    require_authenticated_session_or_secret(request)
    step_up_token = request.headers.get("X-WebAuthn-Step-Up", "").strip()
    if os.getenv("TRILUNAIR_REQUIRE_BIOMETRIC_RECONCILE", "1") == "1":
        if verify_step_up_token(step_up_token) is None:
            raise HTTPException(status_code=403, detail="مطلوب تحقق بصمة صالح (WebAuthn) لتشغيل تسوية الأمر.")
    elif step_up_token and verify_step_up_token(step_up_token) is None:
        raise HTTPException(status_code=403, detail="رمز البصمة المرفق غير صالح.")
    return reconcile_single_order(request_id)


@single_path_router.get("/trading/portfolio")
def api_get_portfolio(
    request: Request,
    account_id: str = "default",
    mode: str = "TEST",
) -> dict[str, Any]:
    account_id, mode_u = _session_account_and_mode(request)
    ensure_single_path_tables()
    with db_session() as conn:
        budget = ensure_budget_row(conn, account_id, mode_u)
        positions = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM sp_positions WHERE account_id = ? AND mode = ? AND status = 'OPEN' ORDER BY updated_at DESC",
                (account_id, mode_u),
            ).fetchall()
        ]
        alerts = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM sp_alerts WHERE account_id = ? AND mode = ? AND acknowledged = 0 ORDER BY created_at DESC",
                (account_id, mode_u),
            ).fetchall()
        ]
    return {"budget": budget, "positions": positions, "alerts": alerts}


@single_path_router.post("/emergency/halt")
def api_emergency_halt(
    request: Request,
    account_id: str = "default",
    mode: str = "TEST",
) -> dict[str, Any]:
    require_authenticated_session_or_secret(request)
    return execute_emergency_halt(account_id=account_id, mode=mode)


def _require_live_arm_proof(request: Request, auth: dict[str, Any]) -> dict[str, Any]:
    """البصمة يجب أن تكون صالحة، للمدير، لهذه الجلسة، ولغرض التفعيل فقط."""
    token = request.headers.get("X-WebAuthn-Step-Up", "").strip()
    if not token:
        raise HTTPException(status_code=403, detail="تفعيل الوضع الحقيقي يتطلب توقيع البصمة (WebAuthn).")
    claims = verify_step_up_token(token)
    if not claims:
        raise HTTPException(status_code=403, detail="نتيجة البصمة غير صالحة أو منتهية. لم يُفعَّل LIVE.")
    if str(claims.get("purpose") or "") != "LIVE_ARM":
        raise HTTPException(status_code=403, detail="رمز البصمة غير مرتبط بغرض تفعيل LIVE.")
    if "WEBAUTHN" not in str(claims.get("amr") or ""):
        raise HTTPException(status_code=403, detail="تفعيل LIVE يتطلب WebAuthn وليس رمزاً بديلاً.")
    if str(claims.get("sub") or "") != "OWNER_DR_MAJOOD":
        raise HTTPException(status_code=403, detail="البصمة غير مرتبطة بحساب المدير.")
    session_claims = auth.get("claims") or {}
    session_sub = str(session_claims.get("sub") or "")
    if session_sub not in {"ADMIN", "OWNER_DR_MAJOOD"}:
        raise HTTPException(status_code=403, detail="الجلسة الحالية ليست جلسة المدير.")
    step_sid = str(claims.get("sid") or "")
    session_jti = str(session_claims.get("jti") or "")
    if not step_sid or not session_jti or step_sid != session_jti:
        raise HTTPException(status_code=403, detail="البصمة غير مرتبطة بهذه الجلسة.")
    return claims


@single_path_router.post("/mode/arm-live")
def api_arm_live_mode(
    request: Request,
    account_id: str = "default",
) -> dict[str, Any]:
    """تفعيل الوضع الحقيقي بالبصمة (WebAuthn) بعد تحقق LIVE_MODE=1 ومفتاح التداول فقط."""
    auth = require_authenticated_session_or_secret(request)
    account_id, _mode = _session_account_and_mode(request)
    _require_live_arm_proof(request, auth)
    if os.getenv("LIVE_MODE", "0").strip() != "1":
        raise HTTPException(status_code=403, detail="LIVE_MODE=1 غير مضبوط في بيئة الخادم.")
    client = get_binance_client("LIVE")
    with db_session() as conn:
        budget = ensure_budget_row(conn, account_id, "LIVE")
        _check_live_safety_gate("LIVE", client, {**budget, "live_armed": 1})
        conn.execute(
            "UPDATE account_budget SET live_armed = 1, halt_flag = 0, updated_at = ? WHERE account_id = ? AND mode = 'LIVE'",
            (utc_now_iso(), account_id),
        )
    append_audit_log(
        actor=account_id,
        source="LIVE_MODE",
        action="LIVE_MODE_ARMED",
        severity="CRITICAL",
        details_ar="تفعيل التداول الحقيقي بالبصمة",
        details_en="LIVE trading mode armed via WebAuthn",
    )
    return {"liveArmed": True, "mode": "LIVE"}


# ==============================================================================
# 5. User Data Stream (executionReport) & 14-Day Real Training Report (2.1)
# ==============================================================================


def process_execution_report_event(
    event: dict[str, Any],
    *,
    account_id: str = "default",
    mode: str = "TEST",
) -> dict[str, Any]:
    """
    معالجة حدث User Data Stream (executionReport) لتحديث الطلب والتعبئة والرسوم بعملتها (commissionAsset) والحجز والمركز.
    """
    if str(event.get("e", "")) != "executionReport":
        return {"ignored": True, "reason": "not executionReport"}
    ensure_single_path_tables()
    mode_u = mode.upper()
    cid = str(event.get("c") or event.get("C") or "").strip()
    if not cid:
        return {"ignored": True, "reason": "missing clientOrderId"}

    with db_session() as conn:
        row = conn.execute(
            "SELECT * FROM order_requests WHERE account_id = ? AND mode = ? AND client_order_id = ?",
            (account_id, mode_u, cid),
        ).fetchone()
        if row is None:
            return {"ignored": True, "reason": "unknown clientOrderId", "client_order_id": cid}
        req_d = dict(row)

        exec_qty_last = float(event.get("l", 0.0) or 0.0)
        last_price = float(event.get("L", 0.0) or 0.0)
        cum_exec_qty = float(event.get("z", 0.0) or 0.0)
        cum_quote_qty = float(event.get("Z", 0.0) or 0.0)
        commission = float(event.get("n", 0.0) or 0.0)
        commission_asset = str(event.get("N") or "USDT")
        trade_id = str(event.get("t", -1))

        fills: list[dict[str, Any]] = []
        if exec_qty_last > 0 and trade_id != "-1":
            fills.append(
                {
                    "tradeId": trade_id,
                    "price": last_price,
                    "qty": exec_qty_last,
                    "quoteQty": exec_qty_last * last_price,
                    "commission": commission,
                    "commissionAsset": commission_asset,
                }
            )
        order_resp = {
            "orderId": str(event.get("i", req_d.get("binance_order_id", ""))),
            "status": str(event.get("X", req_d["status"])).upper(),
            "executedQty": cum_exec_qty,
            "cummulativeQuoteQty": cum_quote_qty,
            "fills": fills,
        }
        updated = _apply_fills_and_update_position(conn, req_row=req_d, order_resp=order_resp, trades=[])
    return {"ignored": False, "order": updated}


def _equity_curve_stats(account_id: str, mode: str, cutoff: str) -> dict[str, Any]:
    """صافي الربح بعد الرسوم، وأقصى تراجع، وأسوأ يوم من منحنى الربح المحقق."""
    with db_session() as conn:
        rows = conn.execute(
            """
            SELECT f.created_at, f.qty, f.quote_qty, f.commission_usd, o.side
            FROM order_fills f
            JOIN order_requests o ON o.request_id = f.request_id
            WHERE f.account_id = ? AND f.mode = ? AND f.created_at >= ?
            ORDER BY f.created_at ASC
            """,
            (account_id, mode, cutoff),
        ).fetchall()
    position_qty = 0.0
    position_cost = 0.0
    cumulative = 0.0
    peak = 0.0
    max_dd = 0.0
    daily: dict[str, float] = {}
    for row in rows:
        item = dict(row)
        qty = float(item.get("qty") or 0.0)
        quote = float(item.get("quote_qty") or 0.0)
        fee = float(item.get("commission_usd") or 0.0)
        day = str(item.get("created_at") or "")[:10]
        if str(item.get("side") or "").upper() == "BUY":
            position_qty += qty
            position_cost += quote + fee
            delta = 0.0
        else:
            avg = (position_cost / position_qty) if position_qty > 1e-12 else 0.0
            sold = min(position_qty, qty)
            released = avg * sold
            delta = quote - fee - released
            position_qty = max(0.0, position_qty - sold)
            position_cost = max(0.0, position_cost - released)
            cumulative += delta
        peak = max(peak, cumulative)
        max_dd = max(max_dd, peak - cumulative)
        daily[day] = daily.get(day, 0.0) + delta
    worst = min(daily.values()) if daily else None
    return {
        "sampleCount": len(rows),
        "netPnlAfterFeesUsd": round(cumulative, 4),
        "maxDrawdownUsd": round(max_dd, 4),
        "worstDayUsd": round(worst, 4) if worst is not None else 0.0,
        "dailyResults": {key: round(value, 4) for key, value in sorted(daily.items())},
    }


def _agent_calibration(account_id: str, cutoff: str) -> dict[str, Any]:
    """معايرة الوكيل فقط عند وجود تنبؤ مؤرخ ونتيجة أمر لاحقة قابلة للمطابقة."""
    predictions = 0
    matched = 0
    try:
        with db_session() as conn:
            meetings = conn.execute(
                "SELECT meeting_json, created_at FROM agent_meetings WHERE created_at >= ?",
                (cutoff,),
            ).fetchall()
            orders = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT symbol, side, status, created_at FROM order_requests
                    WHERE account_id = ? AND created_at >= ? AND status = 'FILLED'
                    """,
                    (account_id, cutoff),
                ).fetchall()
            ]
    except Exception:
        meetings = []
        orders = []
    for row in meetings:
        try:
            meeting = json.loads(dict(row)["meeting_json"])
        except Exception:
            continue
        stance = str((meeting.get("finalRecommendation") or {}).get("stance") or "")
        symbol = str(meeting.get("symbol") or "")
        at = str(meeting.get("timestamp") or dict(row).get("created_at") or "")
        if not stance or not symbol or not at:
            continue
        predictions += 1
        for order in orders:
            if str(order["symbol"]) == symbol and str(order["side"]) == stance and str(order["created_at"]) >= at:
                matched += 1
                break
    return {
        "available": matched > 0,
        "predictionCount": predictions,
        "sampleCount": matched,
        "coverageFrom": cutoff,
        "reason": "" if matched else "لا يوجد تنبؤ مؤرخ قابل للمطابقة مع أمر منفذ.",
    }


def _nightly_suggestions(testnet: dict[str, Any], paper: dict[str, Any], calibration: dict[str, Any]) -> list[str]:
    suggestions = [
        "لا يُطبَّق أي اقتراح تلقائياً. المراجعة الليلية تعرض تغييرات للمراجعة فقط.",
    ]
    if testnet.get("insufficientData"):
        suggestions.append("بيانات Testnet خلال 14 يوماً غير كافية لتعديل الحدود. استمر في الجمع.")
    if paper.get("insufficientData"):
        suggestions.append("التداول الورقي على أسعار فعلية منفصل عن Testnet، وبياناته الحالية غير كافية.")
    worst = testnet.get("worstDayUsd")
    if isinstance(worst, (int, float)) and worst < 0:
        suggestions.append(f"أسوأ يوم Testnet بعد الرسوم {worst}$. راجع حد الخسارة قبل أي تعديل.")
    if not calibration.get("available"):
        suggestions.append("معايرة الوكيل غير متاحة: لا توجد عينة مؤرخة قابلة للمطابقة.")
    suggestions.append("سقف الأمر 10 دولارات والتعرّض 30 دولاراً يبقيان كما هما حتى موافقتك.")
    return suggestions


def generate_14d_training_report(account_id: str = "default") -> dict[str, Any]:
    """
    المسار 2.1: تقرير التدريب الحقيقي (14 يوماً) من البيانات الفعلية فقط (بلا fixtures).
    يفصل Binance Testnet (TEST) عن الصفقات الورقية على أسعار حقيقية (PAPER).
    """
    ensure_single_path_tables()
    cutoff = (datetime.now(timezone.utc) - timedelta(days=14)).isoformat()

    def _summarize_mode(target_mode: str) -> dict[str, Any]:
        with db_session() as conn:
            orders = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM order_requests WHERE account_id = ? AND mode = ? AND created_at >= ? ORDER BY created_at ASC",
                    (account_id, target_mode, cutoff),
                ).fetchall()
            ]
            closed_sells = [o for o in orders if o["side"] == "SELL" and o["status"] == "FILLED"]
            positions = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM sp_positions WHERE account_id = ? AND mode = ? AND updated_at >= ?",
                    (account_id, target_mode, cutoff),
                ).fetchall()
            ]
            dup_rows = conn.execute(
                """
                SELECT COUNT(*) AS c FROM (
                    SELECT idempotency_key FROM order_requests
                    WHERE account_id = ? AND mode = ? AND created_at >= ?
                    GROUP BY idempotency_key HAVING COUNT(*) > 1
                ) t
                """,
                (account_id, target_mode, cutoff),
            ).fetchone()
            duplicate_orders = int(dict(dup_rows)["c"]) if dup_rows else 0

        if not orders:
            return {
                "mode": target_mode,
                "insufficientData": True,
                "reason": "غير متاح — لا توجد أوامر فعلية مسجلة خلال آخر 14 يوماً في هذا الوضع.",
                "closedTradesCount": 0,
                "netPnlAfterFeesUsd": None,
                "profitFactor": None,
                "maxDrawdownUsd": None,
                "worstDayUsd": None,
                "duplicateOrders": duplicate_orders,
                "sampleCount": 0,
            }

        curve = _equity_curve_stats(account_id, target_mode, cutoff)
        net_pnl = curve["netPnlAfterFeesUsd"]
        wins = sum(v for v in curve["dailyResults"].values() if v > 0)
        losses = abs(sum(v for v in curve["dailyResults"].values() if v < 0))
        profit_factor = round(wins / losses, 4) if losses > 0 else (None if wins == 0 else float("inf"))
        return {
            "mode": target_mode,
            "insufficientData": len(closed_sells) == 0,
            "reason": "" if closed_sells else "غير كافٍ — لا توجد صفقات بيع مغلقة بعد في هذا الوضع.",
            "totalOrders": len(orders),
            "closedTradesCount": len(closed_sells),
            "sampleCount": curve["sampleCount"],
            "netPnlAfterFeesUsd": net_pnl,
            "profitFactor": profit_factor,
            "maxDrawdownUsd": curve["maxDrawdownUsd"],
            "worstDayUsd": curve["worstDayUsd"],
            "duplicateOrders": duplicate_orders,
            "drawdownMethod": "realized_equity_curve_after_fees",
        }

    testnet = _summarize_mode("TEST")
    paper = _summarize_mode("PAPER")
    calibration = _agent_calibration(account_id, cutoff)
    return {
        "windowDays": 14,
        "coverageFrom": cutoff,
        "coverageTo": utc_now_iso(),
        "sampleCount": int(testnet.get("sampleCount") or 0) + int(paper.get("sampleCount") or 0),
        "generatedAt": utc_now_iso(),
        "binanceTestnet": testnet,
        "paperRealPrices": paper,
        "agentCalibration": calibration,
        "nightlySuggestions": _nightly_suggestions(testnet, paper, calibration),
        "fixturesUsed": False,
    }


@single_path_router.get("/reports/14d")
def api_get_14d_report(
    request: Request,
    account_id: str = "default",
    format: str = "json",
) -> Any:
    account_id, _mode = _session_account_and_mode(request)
    report = generate_14d_training_report(account_id=account_id)
    fmt = format.lower()
    if fmt == "csv":
        from fastapi.responses import PlainTextResponse

        lines = [
            "section,sampleCount,closedTradesCount,netPnlAfterFeesUsd,profitFactor,maxDrawdownUsd,worstDayUsd,duplicateOrders,insufficientData,reason"
        ]
        for key in ("binanceTestnet", "paperRealPrices"):
            s = report[key]
            lines.append(
                ",".join(
                    [
                        key,
                        str(s.get("sampleCount", 0)),
                        str(s.get("closedTradesCount", 0)),
                        str(s.get("netPnlAfterFeesUsd", "")),
                        str(s.get("profitFactor", "")),
                        str(s.get("maxDrawdownUsd", "")),
                        str(s.get("worstDayUsd", "")),
                        str(s.get("duplicateOrders", 0)),
                        str(s.get("insufficientData")),
                        '"' + str(s.get("reason", "")).replace('"', "'") + '"',
                    ]
                )
            )
        cal = report.get("agentCalibration") or {}
        lines.append(
            f"agentCalibration,{cal.get('sampleCount', 0)},,,,,,,{cal.get('available')},\"{cal.get('reason', '')}\""
        )
        return PlainTextResponse("\n".join(lines), media_type="text/csv; charset=utf-8")
    if fmt == "pdf":
        from fastapi.responses import Response

        return Response(content=_report_pdf_bytes(report), media_type="application/pdf")
    return report


def _report_pdf_bytes(report: dict[str, Any]) -> bytes:
    """PDF من صفحة واحدة بالأرقام. النص العربي الكامل في نسخة CSV."""
    testnet = report.get("binanceTestnet") or {}
    paper = report.get("paperRealPrices") or {}
    cal = report.get("agentCalibration") or {}
    lines = [
        "Trilunair 14-day performance",
        f"Coverage {report.get('coverageFrom', '')} -> {report.get('coverageTo', '')}",
        f"Samples {report.get('sampleCount', 0)}  fixtures {report.get('fixturesUsed')}",
        f"TESTNET orders {testnet.get('totalOrders', 0)} closed {testnet.get('closedTradesCount', 0)}",
        f"TESTNET net {testnet.get('netPnlAfterFeesUsd')} dd {testnet.get('maxDrawdownUsd')} worst {testnet.get('worstDayUsd')}",
        f"PAPER net {paper.get('netPnlAfterFeesUsd')} dd {paper.get('maxDrawdownUsd')} worst {paper.get('worstDayUsd')}",
        f"Calibration samples {cal.get('sampleCount', 0)} available {cal.get('available')}",
        "Arabic narrative is in the CSV export. Suggestions are review-only.",
    ]
    commands = ["BT", "/F1 11 Tf", "48 780 Td"]
    for index, line in enumerate(lines):
        safe = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        if index:
            commands.append("0 -16 Td")
        commands.append(f"({safe}) Tj")
    commands.append("ET")
    stream = ("\n".join(commands)).encode("latin-1", "replace")
    objects = [
        b"1 0 obj<< /Type /Catalog /Pages 2 0 R >>endobj\n",
        b"2 0 obj<< /Type /Pages /Count 1 /Kids [3 0 R] >>endobj\n",
        b"3 0 obj<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources<< /Font<< /F1 5 0 R >> >> >>endobj\n",
        b"4 0 obj<< /Length " + str(len(stream)).encode("ascii") + b" >>stream\n" + stream + b"\nendstream\nendobj\n",
        b"5 0 obj<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>endobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objects:
        offsets.append(len(out))
        out.extend(obj)
    xref = len(out)
    out.extend(f"xref\n0 {len(offsets)}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(f"trailer<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF".encode("ascii"))
    return bytes(out)


@single_path_router.get("/reports/nightly")
def api_nightly_review(request: Request) -> dict[str, Any]:
    """مراجعة ليلية تقترح تغييرات للمراجعة ولا تنفّذها."""
    account_id, _mode = _session_account_and_mode(request)
    report = generate_14d_training_report(account_id=account_id)
    return {
        "autoApplied": False,
        "suggestions": report.get("nightlySuggestions") or [],
        "coverageFrom": report.get("coverageFrom"),
        "coverageTo": report.get("coverageTo"),
        "sampleCount": report.get("sampleCount"),
        "agentCalibration": report.get("agentCalibration"),
    }
