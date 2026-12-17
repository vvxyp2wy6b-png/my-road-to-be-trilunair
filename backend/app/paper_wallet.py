"""محفظة ورقية معزولة. لا ترسل أوامرًا إلى Binance ولا تلمس أرصدة LIVE."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

FEE_RATE = 0.0015
OPENING_USD = 30.0
_SYMBOL = re.compile(r"^[A-Z0-9]{5,20}$")
_ACCOUNT = re.compile(r"^[A-Za-z0-9:_-]{1,64}$")

paper_router = APIRouter(prefix="/api/paper", tags=["Paper wallet"])


def _db_path() -> Path:
    raw = os.getenv("TRILUNAIR_PAPER_DB", "").strip()
    if raw:
        return Path(raw)
    return Path(__file__).resolve().parents[1] / "data" / "paper_wallet.sqlite"


def _connect() -> sqlite3.Connection:
    path = _db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=15.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS paper_accounts (
          account_id TEXT PRIMARY KEY,
          mode TEXT NOT NULL DEFAULT 'PAPER',
          cash_usd REAL NOT NULL,
          realized_pnl_usd REAL NOT NULL DEFAULT 0,
          fees_usd REAL NOT NULL DEFAULT 0,
          opened INTEGER NOT NULL DEFAULT 0,
          day_start_usd REAL NOT NULL DEFAULT 0,
          created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS paper_positions (
          account_id TEXT NOT NULL,
          symbol TEXT NOT NULL,
          qty REAL NOT NULL,
          cost_usd REAL NOT NULL,
          last_price REAL NOT NULL DEFAULT 0,
          PRIMARY KEY (account_id, symbol)
        );
        CREATE TABLE IF NOT EXISTS paper_signals (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          account_id TEXT NOT NULL,
          symbol TEXT NOT NULL,
          horizon TEXT NOT NULL,
          source TEXT NOT NULL,
          method TEXT NOT NULL,
          bias TEXT NOT NULL,
          price REAL NOT NULL DEFAULT 0,
          quote_usd REAL NOT NULL DEFAULT 0,
          accuracy REAL,
          accuracy_reason TEXT NOT NULL,
          idempotency_key TEXT NOT NULL,
          created_at TEXT NOT NULL,
          UNIQUE (account_id, idempotency_key)
        );
        CREATE TABLE IF NOT EXISTS paper_ledger (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          account_id TEXT NOT NULL,
          kind TEXT NOT NULL,
          symbol TEXT NOT NULL DEFAULT '',
          qty REAL NOT NULL DEFAULT 0,
          quote_usd REAL NOT NULL DEFAULT 0,
          fee_usd REAL NOT NULL DEFAULT 0,
          realized_usd REAL NOT NULL DEFAULT 0,
          cash_after REAL NOT NULL,
          note TEXT NOT NULL DEFAULT '',
          idempotency_key TEXT,
          created_at TEXT NOT NULL,
          UNIQUE (account_id, idempotency_key)
        );
        """
    )
    return conn


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _riyadh_day() -> str:
    return datetime.now(timezone(timedelta(hours=3))).date().isoformat()


def _account_id(raw: str | None) -> str:
    if not isinstance(raw, str):
        raw = None
    value = (raw or "local-owner").strip() or "local-owner"
    if not _ACCOUNT.fullmatch(value):
        raise HTTPException(status_code=400, detail="معرّف الحساب غير صالح.")
    return value


def last_price(symbol: str) -> float:
    """قراءة سعر علنية فقط. لا تُرسل أمرًا."""
    if not _SYMBOL.fullmatch(symbol):
        raise ValueError("رمز غير صالح")
    url = f"https://testnet.binance.vision/api/v3/ticker/price?symbol={symbol}"
    with urllib.request.urlopen(url, timeout=6) as response:
        payload = json.loads(response.read().decode("utf-8"))
    price = float(payload.get("price") or 0)
    if price <= 0:
        raise ValueError("السعر غير متاح")
    return price


def _ensure(conn: sqlite3.Connection, account_id: str) -> None:
    row = conn.execute("SELECT opened FROM paper_accounts WHERE account_id=?", (account_id,)).fetchone()
    if row is None:
        conn.execute(
            """INSERT INTO paper_accounts
               (account_id, mode, cash_usd, opened, day_start_usd, created_at)
               VALUES (?, 'PAPER', 0, 0, 0, ?)""",
            (account_id, _now()),
        )
    row = conn.execute("SELECT opened FROM paper_accounts WHERE account_id=?", (account_id,)).fetchone()
    if int(row["opened"]) == 0:
        conn.execute(
            "UPDATE paper_accounts SET cash_usd=cash_usd+?, opened=1, day_start_usd=? WHERE account_id=? AND opened=0",
            (OPENING_USD, OPENING_USD, account_id),
        )
        cash = conn.execute("SELECT cash_usd FROM paper_accounts WHERE account_id=?", (account_id,)).fetchone()["cash_usd"]
        conn.execute(
            """INSERT INTO paper_ledger
               (account_id, kind, quote_usd, cash_after, note, idempotency_key, created_at)
               VALUES (?, 'OPENING', ?, ?, 'رصيد افتتاحي تجريبي', ?, ?)""",
            (account_id, OPENING_USD, cash, f"opening:{account_id}", _now()),
        )


def _snapshot(conn: sqlite3.Connection, account_id: str, duplicate: bool = False, message: str = "") -> dict[str, Any]:
    account = conn.execute("SELECT * FROM paper_accounts WHERE account_id=?", (account_id,)).fetchone()
    positions = []
    invested = 0.0
    market = 0.0
    for row in conn.execute("SELECT * FROM paper_positions WHERE account_id=? AND qty>0 ORDER BY symbol", (account_id,)):
        qty = float(row["qty"])
        cost = float(row["cost_usd"])
        last = float(row["last_price"] or 0)
        value = qty * last if last > 0 else cost
        invested += cost
        market += value
        positions.append({
            "symbol": row["symbol"],
            "qty": qty,
            "avgCost": round(cost / qty, 8) if qty else 0,
            "costUsd": round(cost, 4),
            "lastPrice": last,
            "valueUsd": round(value, 4),
            "openPnlUsd": round(value - cost, 4),
        })
    cash = float(account["cash_usd"])
    open_pnl = market - invested
    day = _riyadh_day()
    day_net = conn.execute(
        """SELECT COALESCE(SUM(realized_usd),0) AS v FROM paper_ledger
           WHERE account_id=? AND kind='SELL' AND substr(created_at,1,10)>=?""",
        (account_id, day),
    ).fetchone()["v"]
    ledger = []
    for row in conn.execute(
        "SELECT kind, symbol, qty, quote_usd, fee_usd, realized_usd, cash_after, note, created_at FROM paper_ledger WHERE account_id=? ORDER BY id DESC LIMIT 30",
        (account_id,),
    ):
        ledger.append({key: row[key] for key in row.keys()})
    return {
        "ok": True,
        "duplicate": duplicate,
        "messageAr": message,
        "mode": "PAPER",
        "liveEnabled": False,
        "accountId": account_id,
        "totalUsd": round(cash + market, 4),
        "cashUsd": round(cash, 4),
        "investedUsd": round(invested, 4),
        "reservedUsd": 0.0,
        "openPnlUsd": round(open_pnl, 4),
        "realizedPnlUsd": round(float(account["realized_pnl_usd"]), 4),
        "feesUsd": round(float(account["fees_usd"]), 4),
        "dayNetUsd": round(float(day_net or 0), 4),
        "dayStartUsd": round(float(account["day_start_usd"] or OPENING_USD), 4),
        "positions": positions,
        "ledger": ledger,
    }


class FundInput(BaseModel):
    amountUsd: float = Field(gt=0, le=100000)
    idempotencyKey: str = Field(min_length=8, max_length=80)


class OrderInput(BaseModel):
    side: str
    symbol: str
    quoteUsd: float = 0
    sellPct: float = 0
    idempotencyKey: str = Field(min_length=8, max_length=80)


class SignalInput(BaseModel):
    symbol: str
    horizon: str = Field(min_length=2, max_length=16)
    source: str = Field(min_length=2, max_length=80)
    method: str = Field(min_length=8, max_length=240)
    bias: str
    price: float = 0
    quoteUsd: float = 0
    idempotencyKey: str = Field(min_length=8, max_length=80)


def _existing(conn: sqlite3.Connection, account_id: str, key: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM paper_ledger WHERE account_id=? AND idempotency_key=?",
        (account_id, key),
    ).fetchone() is not None


@paper_router.get("/wallet")
def get_wallet(x_paper_account: str | None = Header(default=None)) -> dict[str, Any]:
    account_id = _account_id(x_paper_account)
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        _ensure(conn, account_id)
        snap = _snapshot(conn, account_id)
        conn.execute("COMMIT")
        return snap
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


@paper_router.post("/fund")
def fund_wallet(payload: FundInput, x_paper_account: str | None = Header(default=None)) -> dict[str, Any]:
    account_id = _account_id(x_paper_account)
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        _ensure(conn, account_id)
        if _existing(conn, account_id, payload.idempotencyKey):
            snap = _snapshot(conn, account_id, duplicate=True, message="هذه الإضافة محفوظة مسبقًا.")
            conn.execute("COMMIT")
            return snap
        conn.execute("UPDATE paper_accounts SET cash_usd=cash_usd+? WHERE account_id=?", (payload.amountUsd, account_id))
        cash = conn.execute("SELECT cash_usd FROM paper_accounts WHERE account_id=?", (account_id,)).fetchone()["cash_usd"]
        conn.execute(
            """INSERT INTO paper_ledger
               (account_id, kind, quote_usd, cash_after, note, idempotency_key, created_at)
               VALUES (?, 'FUND', ?, ?, 'إضافة رصيد افتراضي', ?, ?)""",
            (account_id, round(payload.amountUsd, 2), cash, payload.idempotencyKey, _now()),
        )
        snap = _snapshot(conn, account_id, message="أُضيف الرصيد الافتراضي.")
        conn.execute("COMMIT")
        return snap
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


@paper_router.post("/order")
def paper_order(payload: OrderInput, x_paper_account: str | None = Header(default=None)) -> dict[str, Any]:
    account_id = _account_id(x_paper_account)
    side = payload.side.upper().strip()
    symbol = payload.symbol.upper().strip()
    if side not in {"BUY", "SELL"} or not _SYMBOL.fullmatch(symbol):
        raise HTTPException(status_code=400, detail="الأمر غير صالح.")
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        _ensure(conn, account_id)
        if _existing(conn, account_id, payload.idempotencyKey):
            snap = _snapshot(conn, account_id, duplicate=True, message="هذا الأمر محفوظ مسبقًا.")
            conn.execute("COMMIT")
            return snap
        try:
            price = last_price(symbol)
        except Exception as exc:
            raise HTTPException(status_code=503, detail="تعذّر جلب السعر. لم تُنفَّذ العملية.") from exc
        account = conn.execute("SELECT * FROM paper_accounts WHERE account_id=?", (account_id,)).fetchone()
        if side == "BUY":
            quote = round(float(payload.quoteUsd), 2)
            fee = round(quote * FEE_RATE, 4)
            if quote < 1:
                raise HTTPException(status_code=400, detail="أقل شراء تجريبي دولار واحد.")
            if quote + fee > float(account["cash_usd"]) + 1e-9:
                raise HTTPException(status_code=400, detail="الرصيد الافتراضي غير كافٍ بعد الرسوم.")
            qty = quote / price
            cost = quote + fee
            conn.execute("UPDATE paper_accounts SET cash_usd=cash_usd-?, fees_usd=fees_usd+? WHERE account_id=?", (cost, fee, account_id))
            current = conn.execute("SELECT qty, cost_usd FROM paper_positions WHERE account_id=? AND symbol=?", (account_id, symbol)).fetchone()
            if current:
                conn.execute(
                    "UPDATE paper_positions SET qty=qty+?, cost_usd=cost_usd+?, last_price=? WHERE account_id=? AND symbol=?",
                    (qty, cost, price, account_id, symbol),
                )
            else:
                conn.execute(
                    "INSERT INTO paper_positions (account_id, symbol, qty, cost_usd, last_price) VALUES (?,?,?,?,?)",
                    (account_id, symbol, qty, cost, price),
                )
            cash = conn.execute("SELECT cash_usd FROM paper_accounts WHERE account_id=?", (account_id,)).fetchone()["cash_usd"]
            conn.execute(
                """INSERT INTO paper_ledger
                   (account_id, kind, symbol, qty, quote_usd, fee_usd, cash_after, note, idempotency_key, created_at)
                   VALUES (?, 'BUY', ?, ?, ?, ?, ?, 'شراء تجريبي', ?, ?)""",
                (account_id, symbol, qty, quote, fee, cash, payload.idempotencyKey, _now()),
            )
            message = "تم الشراء التجريبي."
        else:
            held = conn.execute("SELECT qty, cost_usd FROM paper_positions WHERE account_id=? AND symbol=?", (account_id, symbol)).fetchone()
            if not held or float(held["qty"]) <= 0:
                raise HTTPException(status_code=400, detail="لا تملك هذا الأصل. البيع على المكشوف غير متاح.")
            pct = float(payload.sellPct or 0)
            if pct <= 0 or pct > 1:
                raise HTTPException(status_code=400, detail="اختر نسبة بيع بين 1٪ و100٪.")
            qty = float(held["qty"]) * pct
            cost_released = float(held["cost_usd"]) * pct
            proceeds = qty * price
            fee = round(proceeds * FEE_RATE, 4)
            realized = proceeds - fee - cost_released
            conn.execute(
                "UPDATE paper_accounts SET cash_usd=cash_usd+?, fees_usd=fees_usd+?, realized_pnl_usd=realized_pnl_usd+? WHERE account_id=?",
                (proceeds - fee, fee, realized, account_id),
            )
            left_qty = float(held["qty"]) - qty
            if left_qty <= 1e-12:
                conn.execute("DELETE FROM paper_positions WHERE account_id=? AND symbol=?", (account_id, symbol))
            else:
                conn.execute(
                    "UPDATE paper_positions SET qty=?, cost_usd=?, last_price=? WHERE account_id=? AND symbol=?",
                    (left_qty, float(held["cost_usd"]) - cost_released, price, account_id, symbol),
                )
            cash = conn.execute("SELECT cash_usd FROM paper_accounts WHERE account_id=?", (account_id,)).fetchone()["cash_usd"]
            conn.execute(
                """INSERT INTO paper_ledger
                   (account_id, kind, symbol, qty, quote_usd, fee_usd, realized_usd, cash_after, note, idempotency_key, created_at)
                   VALUES (?, 'SELL', ?, ?, ?, ?, ?, ?, 'بيع تجريبي', ?, ?)""",
                (account_id, symbol, qty, proceeds, fee, realized, cash, payload.idempotencyKey, _now()),
            )
            message = "تم البيع التجريبي."
        snap = _snapshot(conn, account_id, message=message)
        conn.execute("COMMIT")
        return snap
    except HTTPException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()


@paper_router.post("/signals")
def record_signal(payload: SignalInput, x_paper_account: str | None = Header(default=None)) -> dict[str, Any]:
    """يسجّل مصدر الإشارة ووقتها. لا يخترع نسبة دقة."""
    account_id = _account_id(x_paper_account)
    symbol = payload.symbol.upper().strip()
    bias = payload.bias.strip().lower()
    if not _SYMBOL.fullmatch(symbol) or bias not in {"up", "down", "flat", "none"}:
        raise HTTPException(status_code=400, detail="سجل الإشارة غير صالح.")
    reason = "لا تُعرض نسبة دقة: لا توجد عينة معايرة مستقلة عن هذه الإشارة."
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        _ensure(conn, account_id)
        existing = conn.execute(
            "SELECT id FROM paper_signals WHERE account_id=? AND idempotency_key=?",
            (account_id, payload.idempotencyKey),
        ).fetchone()
        if existing is None:
            conn.execute(
                """INSERT INTO paper_signals
                   (account_id, symbol, horizon, source, method, bias, price, quote_usd, accuracy, accuracy_reason, idempotency_key, created_at)
                   VALUES (?,?,?,?,?,?,?,?,NULL,?,?,?)""",
                (
                    account_id,
                    symbol,
                    payload.horizon,
                    payload.source,
                    payload.method,
                    bias,
                    payload.price,
                    payload.quoteUsd,
                    reason,
                    payload.idempotencyKey,
                    _now(),
                ),
            )
        conn.execute("COMMIT")
        return {"ok": True, "duplicate": existing is not None, "accuracy": None, "accuracyReasonAr": reason, "mode": "PAPER", "liveEnabled": False}
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()


@paper_router.get("/signals")
def list_signals(x_paper_account: str | None = Header(default=None)) -> dict[str, Any]:
    account_id = _account_id(x_paper_account)
    conn = _connect()
    try:
        rows = []
        for row in conn.execute(
            """SELECT symbol, horizon, source, method, bias, price, quote_usd, accuracy, accuracy_reason, created_at
               FROM paper_signals WHERE account_id=? ORDER BY id DESC LIMIT 40""",
            (account_id,),
        ):
            rows.append({key: row[key] for key in row.keys()})
        return {"ok": True, "mode": "PAPER", "liveEnabled": False, "signals": rows}
    finally:
        conn.close()
