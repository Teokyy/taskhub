"""Pure room-scoped task lifecycle operations."""
from .rooms import RoomError


def refuse_task(conn, room_id: int, task_id: int, user_id: int) -> None:
    """Cancel only the caller's active assignment and preserve other executors."""
    task = conn.execute(
        """SELECT id,status FROM tasks
           WHERE id=? AND room_id=? AND status IN ('in_progress','revision')""",
        (task_id, room_id),
    ).fetchone()
    if not task:
        raise RoomError(
            "Эту задачу нельзя освободить: она уже изменилась или не назначена тебе",
            409,
        )
    has_assignments = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_assignments'"
    ).fetchone() is not None
    if not has_assignments:
        cur = conn.execute(
            """UPDATE tasks SET status='available',assignee_id=NULL,updated_at=CURRENT_TIMESTAMP
               WHERE id=? AND room_id=? AND assignee_id=? AND status='in_progress'""",
            (task_id, room_id, user_id),
        )
        if cur.rowcount != 1:
            raise RoomError("Эту задачу нельзя освободить: она уже изменилась или не назначена тебе", 409)
        conn.execute(
            """INSERT INTO task_events(task_id,actor_id,event_type,from_status,to_status,details)
               VALUES(?,?,'executor_refused','in_progress','available','Исполнитель отказался от задачи')""",
            (task_id, user_id),
        )
        return
    cur = conn.execute(
        """UPDATE task_assignments SET status='cancelled',updated_at=CURRENT_TIMESTAMP
           WHERE task_id=? AND executor_id=? AND status IN ('in_progress','revision')""",
        (task_id, user_id),
    )
    if cur.rowcount != 1:
        raise RoomError(
            "Эту задачу нельзя освободить: у тебя нет активного назначения",
            409,
        )
    remaining = conn.execute(
        """SELECT executor_id FROM task_assignments
           WHERE task_id=? AND status IN ('in_progress','submitted','revision')
           ORDER BY id LIMIT 1""",
        (task_id,),
    ).fetchone()
    next_status = "in_progress" if remaining else "available"
    conn.execute(
        """UPDATE tasks SET status=?,assignee_id=?,updated_at=CURRENT_TIMESTAMP
           WHERE id=? AND room_id=?""",
        (next_status, remaining["executor_id"] if remaining else None, task_id, room_id),
    )
    conn.execute(
        """INSERT INTO task_events(task_id,actor_id,event_type,from_status,to_status,details)
           VALUES(?,?,'executor_refused',?,?,?)""",
        (task_id, user_id, task["status"], next_status,
         "Исполнитель отказался от своего назначения"),
    )
