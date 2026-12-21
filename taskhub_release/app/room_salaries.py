"""Monthly salary commitments for room members.

Salary obligations share the room budget counters with task reservations. A
period moves from reserved to spent when paid; it is never counted twice.
"""
from __future__ import annotations

import calendar
import sqlite3
from datetime import date

from .rooms import RoomError


def ensure_salary_schema(conn: sqlite3.Connection) -> None:
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS room_salary_contracts (
        id INTEGER PRIMARY KEY,
        room_id INTEGER NOT NULL REFERENCES rooms(id),
        user_id INTEGER NOT NULL REFERENCES users(id),
        monthly_amount_kop INTEGER NOT NULL CHECK(monthly_amount_kop>0),
        starts_on TEXT NOT NULL,
        ends_on TEXT,
        status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','ended')),
        created_by INTEGER REFERENCES users(id),
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    CREATE UNIQUE INDEX IF NOT EXISTS idx_room_salary_active_member
        ON room_salary_contracts(room_id,user_id) WHERE status='active';
    CREATE TABLE IF NOT EXISTS room_salary_periods (
        id INTEGER PRIMARY KEY,
        contract_id INTEGER NOT NULL REFERENCES room_salary_contracts(id),
        room_id INTEGER NOT NULL REFERENCES rooms(id),
        user_id INTEGER NOT NULL REFERENCES users(id),
        period_start TEXT NOT NULL,
        period_end TEXT NOT NULL,
        amount_kop INTEGER NOT NULL CHECK(amount_kop>0),
        status TEXT NOT NULL DEFAULT 'reserved' CHECK(status IN ('reserved','paid','released')),
        paid_at TEXT,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(contract_id,period_start)
    );
    CREATE INDEX IF NOT EXISTS idx_room_salary_periods_room
        ON room_salary_periods(room_id,period_start,status);
    """)


def _period(today: date) -> tuple[str, str]:
    start = today.replace(day=1)
    end = today.replace(day=calendar.monthrange(today.year, today.month)[1])
    return start.isoformat(), end.isoformat()


def _ensure_current_period(conn: sqlite3.Connection, contract: sqlite3.Row,
                           today: date | None = None) -> sqlite3.Row | None:
    today = today or date.today()
    start, end = _period(today)
    if contract["starts_on"] > end or (contract["ends_on"] and contract["ends_on"] < start):
        return None
    existing = conn.execute(
        "SELECT * FROM room_salary_periods WHERE contract_id=? AND period_start=?",
        (contract["id"], start),
    ).fetchone()
    if existing:
        return existing
    amount = int(contract["monthly_amount_kop"])
    conn.execute(
        """INSERT INTO room_salary_periods(contract_id,room_id,user_id,period_start,period_end,amount_kop)
           VALUES(?,?,?,?,?,?)""",
        (contract["id"], contract["room_id"], contract["user_id"], start, end, amount),
    )
    conn.execute(
        """UPDATE rooms SET budget_reserved_kop=budget_reserved_kop+? WHERE id=?""",
        (amount, contract["room_id"]),
    )
    return conn.execute(
        "SELECT * FROM room_salary_periods WHERE contract_id=? AND period_start=?",
        (contract["id"], start),
    ).fetchone()


def list_salaries(conn: sqlite3.Connection, room_id: int,
                  today: date | None = None) -> dict:
    contracts = conn.execute(
        """SELECT c.*,u.first_name,u.username,u.photo_url
           FROM room_salary_contracts c JOIN users u ON u.id=c.user_id
           WHERE c.room_id=? ORDER BY c.status,c.id DESC""", (room_id,)
    ).fetchall()
    result = []
    for contract in contracts:
        period = _ensure_current_period(conn, contract, today) if contract["status"] == "active" else None
        result.append({**dict(contract), "current_period": dict(period) if period else None})
    totals = conn.execute(
        """SELECT
             COALESCE(SUM(CASE WHEN status='reserved' THEN amount_kop ELSE 0 END),0) reserved_kop,
             COALESCE(SUM(CASE WHEN status='paid' THEN amount_kop ELSE 0 END),0) paid_kop
           FROM room_salary_periods WHERE room_id=? AND period_start=?""",
        (room_id, _period(today or date.today())[0]),
    ).fetchone()
    return {"employees": result, "salary_reserved_kop": int(totals["reserved_kop"]),
            "salary_paid_kop": int(totals["paid_kop"])}


def set_salary(conn: sqlite3.Connection, room_id: int, user_id: int,
               amount_kop: int, actor_id: int, today: date | None = None) -> dict:
    if amount_kop <= 0:
        raise RoomError("Зарплата должна быть больше нуля", 422)
    member = conn.execute(
        "SELECT id FROM room_members WHERE room_id=? AND user_id=? AND left_at IS NULL",
        (room_id, user_id),
    ).fetchone()
    if not member:
        raise RoomError("Сотрудник не состоит в этой комнате", 404)
    contract = conn.execute(
        "SELECT * FROM room_salary_contracts WHERE room_id=? AND user_id=? AND status='active'",
        (room_id, user_id),
    ).fetchone()
    if contract:
        old = int(contract["monthly_amount_kop"])
        conn.execute(
            "UPDATE room_salary_contracts SET monthly_amount_kop=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (amount_kop, contract["id"]),
        )
        start, _ = _period(today or date.today())
        period = conn.execute(
            "SELECT * FROM room_salary_periods WHERE contract_id=? AND period_start=?",
            (contract["id"], start),
        ).fetchone()
        if period and period["status"] == "reserved":
            delta = amount_kop - int(period["amount_kop"])
            conn.execute("UPDATE room_salary_periods SET amount_kop=? WHERE id=?",
                         (amount_kop, period["id"]))
            conn.execute("UPDATE rooms SET budget_reserved_kop=budget_reserved_kop+? WHERE id=?",
                         (delta, room_id))
        elif period and period["status"] == "paid":
            raise RoomError("Текущий месяц уже оплачен. Новая сумма начнёт действовать со следующего месяца.", 409)
    else:
        start = (today or date.today()).isoformat()
        cur = conn.execute(
            """INSERT INTO room_salary_contracts(room_id,user_id,monthly_amount_kop,starts_on,created_by)
               VALUES(?,?,?,?,?)""", (room_id, user_id, amount_kop, start, actor_id)
        )
        contract = conn.execute("SELECT * FROM room_salary_contracts WHERE id=?", (cur.lastrowid,)).fetchone()
        _ensure_current_period(conn, contract, today)
    return {"contract": dict(conn.execute(
        "SELECT * FROM room_salary_contracts WHERE id=?", (contract["id"],)
    ).fetchone()), "budget": _budget_snapshot(conn, room_id)}


def end_salary(conn: sqlite3.Connection, room_id: int, user_id: int) -> dict:
    contract = conn.execute(
        "SELECT * FROM room_salary_contracts WHERE room_id=? AND user_id=? AND status='active'",
        (room_id, user_id),
    ).fetchone()
    if not contract:
        raise RoomError("Действующая зарплата не найдена", 404)
    today = date.today()
    start, _ = _period(today)
    period = conn.execute(
        "SELECT * FROM room_salary_periods WHERE contract_id=? AND period_start=?",
        (contract["id"], start),
    ).fetchone()
    if period and period["status"] == "reserved":
        conn.execute("UPDATE room_salary_periods SET status='released' WHERE id=?", (period["id"],))
        conn.execute("UPDATE rooms SET budget_reserved_kop=MAX(0,budget_reserved_kop-?) WHERE id=?",
                     (period["amount_kop"], room_id))
    conn.execute(
        "UPDATE room_salary_contracts SET status='ended',ends_on=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
        (today.isoformat(), contract["id"]),
    )
    return _budget_snapshot(conn, room_id)


def mark_salary_paid(conn: sqlite3.Connection, room_id: int, period_id: int,
                     actor_id: int) -> dict:
    period = conn.execute(
        "SELECT * FROM room_salary_periods WHERE id=? AND room_id=?", (period_id, room_id)
    ).fetchone()
    if not period:
        raise RoomError("Зарплатный период не найден", 404)
    if period["status"] != "reserved":
        raise RoomError("Этот зарплатный период уже обработан", 409)
    amount = int(period["amount_kop"])
    cur = conn.execute(
        """UPDATE rooms SET budget_reserved_kop=budget_reserved_kop-?,
           budget_spent_kop=budget_spent_kop+? WHERE id=? AND budget_reserved_kop>=?""",
        (amount, amount, room_id, amount),
    )
    if cur.rowcount != 1:
        raise RoomError("Не удалось подтвердить резерв зарплаты в бюджете", 409)
    conn.execute(
        "UPDATE room_salary_periods SET status='paid',paid_at=CURRENT_TIMESTAMP WHERE id=? AND status='reserved'",
        (period_id,),
    )
    conn.execute(
        """INSERT INTO audit(actor_id,action,object_type,object_id,details)
           VALUES(?,?,?,?,?)""",
        (actor_id, "salary_paid", "salary_period", period_id, f"amount_kop={amount};room_id={room_id}"),
    )
    return _budget_snapshot(conn, room_id)


def _budget_snapshot(conn: sqlite3.Connection, room_id: int) -> dict:
    row = conn.execute(
        "SELECT budget_limit_kop,budget_reserved_kop,budget_spent_kop FROM rooms WHERE id=?",
        (room_id,),
    ).fetchone()
    limit = row["budget_limit_kop"]
    reserved = int(row["budget_reserved_kop"] or 0)
    spent = int(row["budget_spent_kop"] or 0)
    return {"limit_kop": limit, "reserved_kop": reserved, "spent_kop": spent,
            "available_kop": None if limit is None else int(limit)-reserved-spent,
            "over_limit_kop": 0 if limit is None else max(0,reserved+spent-int(limit))}
