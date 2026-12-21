"""Transactional room, project and stage budget operations.

The room cap is monthly: open task reservations and unpaid salary obligations
carry forward, while actual task and salary payments count in the month paid.
Project stage allocations remain ring-fenced inside their project cap.
All amounts are integer kopecks.
"""
from __future__ import annotations

import sqlite3
from .rooms import RoomError


def get_budget(conn: sqlite3.Connection, room_id: int, today=None) -> dict:
    """Return the current calendar month's room budget.

    Open task reservations carry into the current month; task payments are
    counted in the month they are actually recorded. Salary periods are
    counted in their own month and move from reserved to spent when paid.
    Legacy room counters remain as historical totals and are not used here.
    """
    from datetime import date
    today = today or date.today()
    month_start = today.replace(day=1).isoformat()
    if today.month == 12:
        next_month = today.replace(year=today.year + 1, month=1, day=1).isoformat()
    else:
        next_month = today.replace(month=today.month + 1, day=1).isoformat()
    row = conn.execute(
        "SELECT budget_limit_kop FROM rooms WHERE id=?", (room_id,)
    ).fetchone()
    if not row:
        raise RoomError("Комната не найдена", 404)
    limit = row["budget_limit_kop"]
    # Materialize current-month payroll before any budget decision, including
    # task publication, so salary cannot be bypassed by avoiding the finance UI.
    from .room_salaries import list_salaries
    list_salaries(conn, room_id, today)
    task_reserved = conn.execute(
        "SELECT COALESCE(SUM(budget_reserved_kop),0) FROM tasks WHERE room_id=?",
        (room_id,),
    ).fetchone()[0]
    task_spent = conn.execute(
        """SELECT COALESCE(SUM(amount_kop),0) FROM budget_events
           WHERE room_id=? AND event_type='spent'
             AND created_at>=? AND created_at<?""",
        (room_id, month_start, next_month),
    ).fetchone()[0]
    salary = conn.execute(
        """SELECT
             COALESCE(SUM(CASE WHEN status='reserved' THEN amount_kop ELSE 0 END),0) reserved,
             COALESCE(SUM(CASE WHEN status='paid' AND period_start=? THEN amount_kop ELSE 0 END),0) spent
           FROM room_salary_periods WHERE room_id=?""",
        (month_start, room_id),
    ).fetchone()
    reserved = int(task_reserved or 0) + int(salary["reserved"] or 0)
    spent = int(task_spent or 0) + int(salary["spent"] or 0)
    committed = reserved + spent
    over = 0 if limit is None else max(0, committed - int(limit))
    return {"limit_kop": limit, "reserved_kop": reserved, "spent_kop": spent,
            "available_kop": None if limit is None else int(limit) - committed,
            "over_limit_kop": over, "month": month_start[:7]}


def set_budget_limit(conn: sqlite3.Connection, room_id: int, actor_id: int,
                     limit_kop: int | None) -> dict:
    if limit_kop is not None and limit_kop < 0:
        raise RoomError("Лимит бюджета не может быть отрицательным", 422)
    current = get_budget(conn, room_id)
    committed = current["reserved_kop"] + current["spent_kop"]
    if limit_kop is not None and limit_kop < committed:
        raise RoomError(f"Лимит ниже уже занятой суммы ({committed} коп.)", 409)
    conn.execute("UPDATE rooms SET budget_limit_kop=? WHERE id=?", (limit_kop, room_id))
    conn.execute("""INSERT INTO budget_events(room_id,actor_id,event_type,amount_kop,details)
                    VALUES(?,?,'limit_changed',?,?)""",
                 (room_id, actor_id, limit_kop or 0, "unlimited" if limit_kop is None else ""))
    return get_budget(conn, room_id)


def _task_scope(conn: sqlite3.Connection, room_id: int, task_id: int):
    task = conn.execute(
        "SELECT * FROM tasks WHERE id=? AND room_id=?", (task_id, room_id)
    ).fetchone()
    if not task:
        raise RoomError("Задача не найдена в этой комнате", 404)
    keys = set(task.keys()) if hasattr(task, "keys") else set()
    project_id = task["project_id"] if "project_id" in keys else None
    stage_id = task["stage_id"] if "stage_id" in keys else None
    stage = None
    if stage_id is not None:
        stage = conn.execute(
            "SELECT * FROM stages WHERE id=? AND room_id=?", (stage_id, room_id)
        ).fetchone()
        if not stage:
            raise RoomError("Этап не найден в этой комнате", 404)
        if project_id is not None and int(stage["project_id"]) != int(project_id):
            raise RoomError("Этап не принадлежит выбранному проекту", 422)
        project_id = int(stage["project_id"])
    project = None
    if project_id is not None:
        project = conn.execute(
            "SELECT * FROM projects WHERE id=? AND room_id=?", (project_id, room_id)
        ).fetchone()
        if not project:
            raise RoomError("Проект не найден в этой комнате", 404)
    return task, project, stage if stage_id is not None else None


def _reserve_project_scope(conn, project, stage, amount_kop: int) -> None:
    if stage is not None:
        cur = conn.execute(
            """UPDATE stages SET budget_reserved_kop=budget_reserved_kop+?
               WHERE id=? AND room_id=? AND
               budget_reserved_kop+budget_spent_kop+?<=budget_kop""",
            (amount_kop, stage["id"], stage["room_id"], amount_kop),
        )
        if cur.rowcount != 1:
            raise RoomError("Недостаточно свободного бюджета этапа", 409)
    elif project is not None:
        cur = conn.execute(
            """UPDATE projects SET budget_reserved_kop=budget_reserved_kop+?
               WHERE id=? AND room_id=?
                 AND COALESCE((SELECT SUM(s.budget_kop) FROM stages s
                               WHERE s.project_id=projects.id AND s.room_id=projects.room_id),0)
                     +budget_reserved_kop+budget_spent_kop+?<=budget_kop""",
            (amount_kop, project["id"], project["room_id"], amount_kop),
        )
        if cur.rowcount != 1:
            raise RoomError("Недостаточно свободного прямого бюджета проекта", 409)


def _release_project_scope(conn, project, stage, amount: int, actual_spent: int) -> None:
    if stage is not None:
        cur = conn.execute(
            """UPDATE stages SET budget_reserved_kop=budget_reserved_kop-?,
               budget_spent_kop=budget_spent_kop+?
               WHERE id=? AND budget_reserved_kop>=?
                 AND budget_reserved_kop-?+budget_spent_kop+?<=budget_kop""",
            (amount, actual_spent, stage["id"], amount, amount, actual_spent),
        )
        if cur.rowcount != 1:
            raise RoomError("Фактическая выплата превышает остаток бюджета этапа", 409)
    elif project is not None:
        cur = conn.execute(
            """UPDATE projects SET budget_reserved_kop=budget_reserved_kop-?,
               budget_spent_kop=budget_spent_kop+?
               WHERE id=? AND room_id=? AND budget_reserved_kop>=?
                 AND COALESCE((SELECT SUM(s.budget_kop) FROM stages s
                               WHERE s.project_id=projects.id AND s.room_id=projects.room_id),0)
                     +budget_reserved_kop-?+budget_spent_kop+?<=budget_kop""",
            (amount, actual_spent, project["id"], project["room_id"],
             amount, amount, actual_spent),
        )
        if cur.rowcount != 1:
            raise RoomError("Фактическая выплата превышает остаток прямого бюджета проекта", 409)


def reserve_task(conn: sqlite3.Connection, room_id: int, task_id: int,
                 amount_kop: int, actor_id: int | None) -> None:
    if amount_kop < 0:
        raise RoomError("Некорректная сумма резерва", 422)
    task, project, stage = _task_scope(conn, room_id, task_id)
    existing = int(task["budget_reserved_kop"] or 0)
    if existing > 0 or (existing == 0 and amount_kop == 0 and task["status"] in ("available", "in_progress", "submitted", "revision")):
        return
    _reserve_project_scope(conn, project, stage, amount_kop)
    current = get_budget(conn, room_id)
    limit = current["limit_kop"]
    if limit is not None and current["reserved_kop"] + current["spent_kop"] + amount_kop > int(limit):
        raise RoomError("Недостаточно свободного бюджета комнаты на текущий месяц", 409)
    cur = conn.execute(
        "UPDATE rooms SET budget_reserved_kop=budget_reserved_kop+? WHERE id=?",
        (amount_kop, room_id),
    )
    if cur.rowcount != 1:
        raise RoomError("Комната не найдена", 404)
    conn.execute("UPDATE tasks SET budget_reserved_kop=? WHERE id=? AND room_id=?",
                 (amount_kop, task_id, room_id))
    conn.execute("""INSERT INTO budget_events(room_id,task_id,actor_id,event_type,amount_kop)
                    VALUES(?,?,?,'reserved',?)""", (room_id, task_id, actor_id, amount_kop))


def release_task(conn: sqlite3.Connection, room_id: int, task_id: int,
                 actor_id: int | None, event_type: str = "released",
                 spent_amount_kop: int | None = None) -> int:
    if event_type not in ("released", "spent"):
        raise RoomError("Недопустимое событие бюджета", 422)
    task, project, stage = _task_scope(conn, room_id, task_id)
    amount = int(task["budget_reserved_kop"] or 0)
    if amount <= 0:
        return 0
    actual_spent = amount if event_type == "spent" and spent_amount_kop is None else (int(spent_amount_kop or 0) if event_type == "spent" else 0)
    if actual_spent < 0:
        raise RoomError("Фактическая выплата не может быть отрицательной", 422)
    if event_type == "spent":
        current = get_budget(conn, room_id)
        limit = current["limit_kop"]
        projected = current["reserved_kop"] - amount + current["spent_kop"] + actual_spent
        if limit is not None and projected > int(limit):
            raise RoomError("Фактическая выплата превысит месячный лимит комнаты", 409)
    cur = conn.execute("""UPDATE tasks SET budget_reserved_kop=0
        WHERE id=? AND room_id=? AND budget_reserved_kop=?""", (task_id, room_id, amount))
    if cur.rowcount != 1:
        raise RoomError("Резерв задачи уже изменён, обнови страницу", 409)
    cur = conn.execute(
        """UPDATE rooms SET budget_reserved_kop=budget_reserved_kop-?,
           budget_spent_kop=budget_spent_kop+?
           WHERE id=? AND budget_reserved_kop>=?""",
        (amount, actual_spent, room_id, amount),
    )
    if cur.rowcount != 1:
        raise RoomError("Фактическая выплата превышает остаток бюджета комнаты", 409)
    _release_project_scope(
        conn, project, stage, amount,
        actual_spent if event_type == "spent" else 0,
    )
    conn.execute("""INSERT INTO budget_events(room_id,task_id,actor_id,event_type,amount_kop,details)
                    VALUES(?,?,?,?,?,?)""",
                 (room_id, task_id, actor_id, event_type, actual_spent if event_type == "spent" else amount,
                  f"reserved={amount};actual_spent={actual_spent}" if event_type == "spent" else ""))
    return amount
