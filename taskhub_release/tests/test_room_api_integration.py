import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import db, main, room_task_actions
from app.auth import create_taskhub_session
import importlib.util

MIGRATION_PATH = Path(__file__).resolve().parents[1] / "scripts" / "migrate_to_rooms.py"
SPEC = importlib.util.spec_from_file_location("room_api_migration", MIGRATION_PATH)
MIGRATION = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MIGRATION)


class RoomApiIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "taskhub.sqlite3"
        self.old_db_path = db.DB_PATH
        db.DB_PATH = self.db_path
        db.init_db()
        with db.connect() as conn:
            conn.executemany(
                "INSERT INTO users(telegram_id,username,first_name,role) VALUES(?,?,?,?)",
                [(101, "owner", "Owner", "admin"), (202, "worker", "Worker", "helper"),
                 (303, "reviewer", "Reviewer", "helper"), (406, "third", "Third", "helper")],
            )
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            MIGRATION.migrate(conn)
        with db.connect() as conn:
            self.accounts = {
                "owner-token": dict(conn.execute("SELECT * FROM users WHERE telegram_id=101").fetchone()),
                "worker-token": dict(conn.execute("SELECT * FROM users WHERE telegram_id=202").fetchone()),
                "reviewer-token": dict(conn.execute("SELECT * FROM users WHERE telegram_id=303").fetchone()),
                "third-token": dict(conn.execute("SELECT * FROM users WHERE telegram_id=406").fetchone()),
            }
        self.user_patch = patch.object(main, "user", side_effect=lambda token: self.accounts[token])
        self.user_patch.start()
        self.client = TestClient(main.app)

    def tearDown(self):
        self.user_patch.stop()
        db.DB_PATH = self.old_db_path
        self.temp_dir.cleanup()

    def headers(self, token):
        return {"X-Telegram-Init-Data": token}

    def test_telegram_auth_skips_unchanged_user_update(self):
        with db.connect() as conn:
            conn.execute(
                "INSERT INTO users(telegram_id,username,first_name,role) VALUES(404,'auth-user','Auth','helper')"
            )
            conn.execute("CREATE TABLE user_update_probe(count INTEGER NOT NULL)")
            conn.execute(
                """CREATE TRIGGER record_user_update AFTER UPDATE ON users
                   BEGIN INSERT INTO user_update_probe(count) VALUES(1); END"""
            )

        telegram_user = {"id": 404, "username": "auth-user", "first_name": "Auth"}
        with patch.object(main, "verify_telegram_init_data", return_value=telegram_user):
            with patch.dict("os.environ", {
                "BOT_TOKEN": "test-token",
                "ADMIN_TELEGRAM_IDS": "",
                "MODERATOR_TELEGRAM_IDS": "",
                "DEV_MODE": "false",
            }):
                account = main.current_user("valid-telegram-init-data")

        self.assertEqual(account["telegram_id"], 404)
        with db.connect() as conn:
            updates = conn.execute("SELECT COUNT(*) FROM user_update_probe").fetchone()[0]
        self.assertEqual(updates, 0)

    def test_room_action_auth_skips_unchanged_user_update(self):
        with db.connect() as conn:
            conn.execute(
                "INSERT INTO users(telegram_id,username,first_name,role) VALUES(405,'room-user','Room','helper')"
            )
            conn.execute("CREATE TABLE room_user_update_probe(count INTEGER NOT NULL)")
            conn.execute(
                """CREATE TRIGGER record_room_user_update AFTER UPDATE ON users
                   BEGIN INSERT INTO room_user_update_probe(count) VALUES(1); END"""
            )

        telegram_user = {"id": 405, "username": "room-user", "first_name": "Room"}
        with patch.object(room_task_actions, "verify_telegram_init_data", return_value=telegram_user):
            with patch.dict("os.environ", {
                "BOT_TOKEN": "test-token",
                "ADMIN_TELEGRAM_IDS": "",
                "MODERATOR_TELEGRAM_IDS": "",
                "DEV_MODE": "false",
            }):
                account = room_task_actions._account("valid-telegram-init-data")

        self.assertEqual(account["telegram_id"], 405)
        with db.connect() as conn:
            updates = conn.execute("SELECT COUNT(*) FROM room_user_update_probe").fetchone()[0]
        self.assertEqual(updates, 0)

    def test_global_categories_api_survives_room_migration(self):
        # The marketplace category tree is account-global, not room-scoped.
        # It must remain available after the legacy room migration creates
        # the rooms table (which activates the legacy API guard).
        response = self.client.get("/api/categories", headers=self.headers("owner-token"))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIsInstance(response.json(), list)

    def test_room_api_rejects_unversioned_room_schema(self):
        # Existing table names must not let an incomplete migration pass as ready.
        with db.connect() as conn:
            conn.execute("DROP TABLE schema_migrations")
        response = self.client.get("/api/rooms", headers=self.headers("owner-token"))
        self.assertEqual(response.status_code, 503, response.text)
        self.assertIn("Схема комнат не подтверждена", response.text)

    def test_room_api_rejects_outdated_room_schema_version(self):
        with db.connect() as conn:
            conn.execute("UPDATE schema_migrations SET version=4")
        response = self.client.get("/api/rooms", headers=self.headers("owner-token"))
        self.assertEqual(response.status_code, 503, response.text)
        self.assertIn("ожидается 5", response.text)

    def test_deadline_sweep_query_uses_expression_index(self):
        with db.connect() as conn:
            plan = conn.execute(
                """EXPLAIN QUERY PLAN SELECT t.id,t.room_id,t.title,u.telegram_id assignee_chat,c.telegram_id creator_chat
                   FROM tasks t LEFT JOIN users u ON u.id=t.assignee_id
                   LEFT JOIN users c ON c.id=t.created_by
                   WHERE t.deadline IS NOT NULL AND date(t.deadline)<date('now')
                   AND t.status IN ('available','in_progress','revision')"""
            ).fetchall()
        details = " ".join(row["detail"] for row in plan)
        self.assertIn("idx_tasks_deadline_status", details)

    def test_work_mode_task_lookups_use_composite_indexes(self):
        with db.connect() as conn:
            assignee_plan = " ".join(
                row["detail"] for row in conn.execute(
                    """EXPLAIN QUERY PLAN SELECT id FROM tasks
                       WHERE room_id=? AND assignee_id=? AND status IN ('in_progress','revision')
                       LIMIT 1""",
                    (1, 2),
                ).fetchall()
            )
            creator_plan = " ".join(
                row["detail"] for row in conn.execute(
                    """EXPLAIN QUERY PLAN SELECT id FROM tasks
                       WHERE room_id=? AND created_by=? AND status IN ('submitted','revision')
                       LIMIT 1""",
                    (1, 2),
                ).fetchall()
            )
        self.assertIn("idx_tasks_room_assignee_status", assignee_plan)
        self.assertIn("idx_tasks_room_creator_status", creator_plan)

    def test_room_moderation_queue_uses_composite_index(self):
        with db.connect() as conn:
            plan = conn.execute(
                """EXPLAIN QUERY PLAN SELECT t.*,u.first_name creator_name,u.username creator_username
                   FROM tasks t LEFT JOIN users u ON u.id=t.created_by
                   WHERE t.room_id=? AND t.status='pending'
                     AND t.moderation_status='pending' ORDER BY t.created_at,t.id""",
                (1,),
            ).fetchall()
        details = " ".join(row["detail"] for row in plan)
        self.assertIn("idx_tasks_room_moderation_queue", details)

    def test_legacy_ledger_and_task_criteria_queries_use_indexes(self):
        with db.connect() as conn:
            ledger_plan = conn.execute(
                """EXPLAIN QUERY PLAN SELECT l.*,t.title FROM ledger l
                   LEFT JOIN tasks t ON t.id=l.task_id
                   WHERE l.user_id=? ORDER BY l.id DESC""",
                (1,),
            ).fetchall()
            criteria_plan = conn.execute(
                """EXPLAIN QUERY PLAN SELECT * FROM task_criteria
                   WHERE task_id=? ORDER BY position,id""",
                (1,),
            ).fetchall()
        ledger_details = " ".join(row["detail"] for row in ledger_plan)
        criteria_details = " ".join(row["detail"] for row in criteria_plan)
        self.assertIn("idx_ledger_user_id", ledger_details)
        self.assertIn("idx_task_criteria_task_position", criteria_details)

    def test_global_moderation_queue_uses_composite_index(self):
        with db.connect() as conn:
            plan = conn.execute(
                """EXPLAIN QUERY PLAN SELECT t.*,u.first_name creator_name,u.username creator_username
                   FROM tasks t LEFT JOIN users u ON u.id=t.created_by
                   WHERE t.moderation_status='pending' ORDER BY t.created_at""",
            ).fetchall()
        details = " ".join(row["detail"] for row in plan)
        self.assertIn("idx_tasks_moderation_queue", details)

    def test_chat_history_and_unread_queries_use_composite_indexes(self):
        with db.connect() as conn:
            history_plan = conn.execute(
                """EXPLAIN QUERY PLAN SELECT m.*,u.first_name sender_name
                   FROM messages m JOIN users u ON u.id=m.sender_id
                   WHERE m.chat_id=? AND m.id>?
                     AND (m.hidden_for_user_id IS NULL OR m.hidden_for_user_id<>?)
                     AND NOT EXISTS (
                         SELECT 1 FROM message_hides h
                         WHERE h.message_id=m.id AND h.user_id=?
                     )
                   ORDER BY m.id LIMIT 100""",
                (1, 0, 1, 1),
            ).fetchall()
            unread_plan = conn.execute(
                """EXPLAIN QUERY PLAN UPDATE messages SET read_at=CURRENT_TIMESTAMP
                   WHERE chat_id=? AND sender_id<>? AND read_at IS NULL""",
                (1, 1),
            ).fetchall()
        history_details = " ".join(row["detail"] for row in history_plan)
        unread_details = " ".join(row["detail"] for row in unread_plan)
        self.assertIn("idx_messages_chat_id", history_details)
        self.assertIn("idx_messages_unread_chat_sender", unread_details)

    def test_task_attachment_listing_uses_composite_index(self):
        with db.connect() as conn:
            plan = conn.execute(
                """EXPLAIN QUERY PLAN SELECT id,mime_type,file_size
                   FROM task_attachments WHERE task_id=? ORDER BY id""",
                (1,),
            ).fetchall()
        details = " ".join(row["detail"] for row in plan)
        self.assertIn("idx_task_attachments_task_id", details)

    def test_room_invite_listing_uses_composite_index(self):
        with db.connect() as conn:
            plan = conn.execute(
                """EXPLAIN QUERY PLAN SELECT id,expires_at,max_uses,uses_count,revoked_at,created_at
                   FROM room_invites WHERE room_id=? ORDER BY id DESC LIMIT 30""",
                (1,),
            ).fetchall()
        details = " ".join(row["detail"] for row in plan)
        self.assertIn("idx_room_invites_room_id_id", details)

    def test_room_project_stage_and_ledger_queries_use_room_indexes(self):
        with db.connect() as conn:
            project_plan = " ".join(
                row["detail"] for row in conn.execute(
                    """EXPLAIN QUERY PLAN SELECT * FROM projects
                       WHERE room_id=? ORDER BY id DESC""",
                    (1,),
                ).fetchall()
            )
            stage_plan = " ".join(
                row["detail"] for row in conn.execute(
                    """EXPLAIN QUERY PLAN SELECT * FROM stages
                       WHERE project_id=? AND room_id=? ORDER BY position,id""",
                    (1, 1),
                ).fetchall()
            )
            ledger_plan = " ".join(
                row["detail"] for row in conn.execute(
                    """EXPLAIN QUERY PLAN SELECT * FROM ledger
                       WHERE room_id=? AND user_id=? ORDER BY id DESC""",
                    (1, 2),
                ).fetchall()
            )
        self.assertIn("idx_projects_room", project_plan)
        self.assertIn("idx_stages_room", stage_plan)
        self.assertIn("idx_ledger_room_user", ledger_plan)

    def test_room_project_stage_task_acceptance_and_ledger(self):
        owner = self.headers("owner-token")
        worker = self.headers("worker-token")

        rooms = self.client.get("/api/rooms", headers=owner)
        self.assertEqual(rooms.status_code, 200)
        room_id = rooms.json()[0]["id"]

        self.assertEqual(
            self.client.put(f"/api/rooms/{room_id}/mode", headers=owner,
                            json={"mode": "customer"}).status_code, 200
        )
        self.assertEqual(
            self.client.put(f"/api/rooms/{room_id}/mode", headers=worker,
                            json={"mode": "executor"}).status_code, 200
        )

        project = self.client.post(
            f"/api/rooms/{room_id}/projects", headers=owner,
            json={"title": "Project Alpha", "description": "", "budget_rub": 100},
        )
        self.assertEqual(project.status_code, 200, project.text)
        project_id = project.json()["id"]

        stage = self.client.post(
            f"/api/rooms/{room_id}/projects/{project_id}/stages", headers=owner,
            json={"title": "Stage One", "description": "", "budget_rub": 60},
        )
        self.assertEqual(stage.status_code, 200, stage.text)
        stage_id = stage.json()["id"]

        project_list = self.client.get(f"/api/rooms/{room_id}/projects", headers=owner)
        self.assertEqual(project_list.status_code, 200, project_list.text)
        project_summary = next(row for row in project_list.json() if row["id"] == project_id)
        self.assertEqual(project_summary["stages_budget_kop"], 6000)
        self.assertEqual(project_summary["direct_available_kop"], 4000)

        task = self.client.post(
            f"/api/rooms/{room_id}/tasks", headers=owner,
            json={"title": "Do the work", "description": "Deliver it",
                  "category": "Research", "reward_rub": 50, "pricing_model": "fixed",
                  "difficulty": 1, "urgency": 1, "project_id": project_id,
                  "stage_id": stage_id},
        )
        self.assertEqual(task.status_code, 200, task.text)
        task_id = task.json()["id"]
        self.assertEqual(task.json()["status"], "pending")
        self.assertEqual(task.json()["budget_reserved_kop"], 0)

        queue = self.client.get(f"/api/rooms/{room_id}/moderation", headers=owner)
        self.assertEqual([row["id"] for row in queue.json()], [task_id])
        approved = self.client.post(
            f"/api/rooms/{room_id}/tasks/{task_id}/moderate", headers=owner,
            json={"decision": "approve", "comment": ""},
        )
        self.assertEqual(approved.status_code, 200, approved.text)
        with db.connect() as conn:
            room = conn.execute("SELECT budget_reserved_kop FROM rooms WHERE id=?", (room_id,)).fetchone()
            stage_budget = conn.execute("SELECT budget_reserved_kop FROM stages WHERE id=?", (stage_id,)).fetchone()
        self.assertEqual(room["budget_reserved_kop"], 5000)
        self.assertEqual(stage_budget["budget_reserved_kop"], 5000)

        claimed = self.client.post(
            f"/api/rooms/{room_id}/tasks/{task_id}/claim", headers=worker
        )
        self.assertEqual(claimed.status_code, 200, claimed.text)
        submitted = self.client.post(
            f"/api/rooms/{room_id}/tasks/{task_id}/submit", headers=worker,
            json={"body": "Completed work"},
        )
        self.assertEqual(submitted.status_code, 200, submitted.text)

        review_queue = self.client.get(f"/api/rooms/{room_id}/review", headers=owner)
        self.assertEqual([row["id"] for row in review_queue.json()], [task_id])
        accepted = self.client.post(
            f"/api/rooms/{room_id}/tasks/{task_id}/review", headers=owner,
            json={"decision": "accept", "quality": "excellent",
                  "comment": "Above expectations"},
        )
        self.assertEqual(accepted.status_code, 200, accepted.text)

        duplicate = self.client.post(
            f"/api/rooms/{room_id}/tasks/{task_id}/review", headers=owner,
            json={"decision": "accept", "quality": "excellent",
                  "comment": "Duplicate acceptance"},
        )
        self.assertEqual(duplicate.status_code, 409)

        finance = self.client.get(f"/api/rooms/{room_id}/ledger", headers=worker)
        self.assertEqual(finance.status_code, 200)
        self.assertEqual(finance.json()["balance_kop"], 5500)
        self.assertEqual(len(finance.json()["entries"]), 1)
        with db.connect() as conn:
            room = conn.execute(
                "SELECT budget_reserved_kop,budget_spent_kop FROM rooms WHERE id=?", (room_id,)
            ).fetchone()
            stage_budget = conn.execute(
                "SELECT budget_reserved_kop,budget_spent_kop FROM stages WHERE id=?", (stage_id,)
            ).fetchone()
            events = conn.execute(
                "SELECT event_type,amount_kop FROM budget_events WHERE task_id=? ORDER BY id", (task_id,)
            ).fetchall()
        self.assertEqual(tuple(room), (0, 5500))
        self.assertEqual(tuple(stage_budget), (0, 5500))
        self.assertEqual([(e["event_type"], e["amount_kop"]) for e in events],
                         [("reserved", 5000), ("spent", 5500)])


    def test_room_task_payout_requires_executor_confirmation_and_moderates_dispute(self):
        owner = self.headers("owner-token")
        worker = self.headers("worker-token")
        room_id = self.client.get("/api/rooms", headers=owner).json()[0]["id"]
        self.assertEqual(self.client.put(
            f"/api/rooms/{room_id}/mode", headers=owner, json={"mode": "customer"}
        ).status_code, 200)
        self.assertEqual(self.client.put(
            f"/api/rooms/{room_id}/mode", headers=worker, json={"mode": "executor"}
        ).status_code, 200)
        task = self.client.post(
            f"/api/rooms/{room_id}/tasks", headers=owner,
            json={"title": "Payout confirmation", "reward_rub": 25, "pricing_model": "fixed"},
        )
        self.assertEqual(task.status_code, 200, task.text)
        task_id = task.json()["id"]
        self.assertEqual(self.client.post(
            f"/api/rooms/{room_id}/tasks/{task_id}/moderate", headers=owner,
            json={"decision": "approve", "comment": ""},
        ).status_code, 200)
        self.assertEqual(self.client.post(
            f"/api/rooms/{room_id}/tasks/{task_id}/claim", headers=worker
        ).status_code, 200)
        self.assertEqual(self.client.post(
            f"/api/rooms/{room_id}/tasks/{task_id}/submit", headers=worker,
            json={"body": "Completed"},
        ).status_code, 200)
        accepted = self.client.post(
            f"/api/rooms/{room_id}/tasks/{task_id}/review", headers=owner,
            json={"decision": "accept", "quality": "good", "comment": ""},
        )
        self.assertEqual(accepted.status_code, 200, accepted.text)

        missing_reason = self.client.post(
            f"/api/rooms/{room_id}/tasks/{task_id}/payout-confirmation", headers=worker,
            json={"received": False, "comment": ""},
        )
        self.assertEqual(missing_reason.status_code, 400)
        disputed = self.client.post(
            f"/api/rooms/{room_id}/tasks/{task_id}/payout-confirmation", headers=worker,
            json={"received": False, "comment": "Перевод пока не пришёл"},
        )
        self.assertEqual(disputed.status_code, 200, disputed.text)
        self.assertEqual(disputed.json()["status"], "disputed")
        duplicate = self.client.post(
            f"/api/rooms/{room_id}/tasks/{task_id}/payout-confirmation", headers=worker,
            json={"received": True, "comment": ""},
        )
        self.assertEqual(duplicate.status_code, 409)

        disputes = self.client.get(f"/api/rooms/{room_id}/payout-disputes", headers=owner)
        self.assertEqual(disputes.status_code, 200, disputes.text)
        self.assertEqual([row["task_id"] for row in disputes.json()], [task_id])
        resolved = self.client.post(
            f"/api/rooms/{room_id}/payout-disputes/{task_id}/resolve", headers=owner,
            json={"decision": "return_to_pending", "comment": "Провести перевод и сообщить исполнителю"},
        )
        self.assertEqual(resolved.status_code, 200, resolved.text)
        confirmed = self.client.post(
            f"/api/rooms/{room_id}/tasks/{task_id}/payout-confirmation", headers=worker,
            json={"received": True, "comment": ""},
        )
        self.assertEqual(confirmed.status_code, 200, confirmed.text)
        self.assertEqual(confirmed.json()["status"], "received")
        with db.connect() as conn:
            payout = conn.execute(
                "SELECT status,executor_comment FROM room_task_payouts WHERE task_id=?", (task_id,)
            ).fetchone()
        self.assertEqual(payout["status"], "received")
        self.assertEqual(payout["executor_comment"], "")

    def test_invite_join_limit_and_duplicate_membership(self):
        owner = self.headers("owner-token")
        worker = self.headers("reviewer-token")
        room_id = self.client.post("/api/rooms", headers=owner, json={"name": "Invite test room"}).json()["id"]
        invite = self.client.post(
            f"/api/rooms/{room_id}/invites", headers=owner,
            json={"expires_in_days": 7, "max_uses": 1},
        )
        self.assertEqual(invite.status_code, 200, invite.text)
        code = invite.json()["code"]
        joined = self.client.post("/api/rooms/join", headers=worker, json={"code": code})
        self.assertEqual(joined.status_code, 200, joined.text)
        self.assertEqual(joined.json()["room_id"], room_id)
        self.assertEqual(joined.json()["work_mode"], None)
        duplicate = self.client.post("/api/rooms/join", headers=worker, json={"code": code})
        self.assertEqual(duplicate.status_code, 410)
        with db.connect() as conn:
            row = conn.execute(
                "SELECT uses_count FROM room_invites WHERE id=?", (invite.json()["id"],)
            ).fetchone()
        self.assertEqual(row["uses_count"], 1)

    def test_invite_revoke_and_invalid_code(self):
        owner = self.headers("owner-token")
        worker = self.headers("worker-token")
        room_id = self.client.get("/api/rooms", headers=owner).json()[0]["id"]
        invite = self.client.post(
            f"/api/rooms/{room_id}/invites", headers=owner,
            json={"expires_in_days": 7, "max_uses": 10},
        ).json()
        revoked = self.client.delete(
            f"/api/rooms/{room_id}/invites/{invite['id']}", headers=owner
        )
        self.assertEqual(revoked.status_code, 200)
        denied = self.client.post(
            "/api/rooms/join", headers=worker, json={"code": invite["code"]}
        )
        self.assertEqual(denied.status_code, 404)
        invalid = self.client.post(
            "/api/rooms/join", headers=worker, json={"code": "x" * 32}
        )
        self.assertEqual(invalid.status_code, 404)

    def test_member_role_permissions_and_removal(self):
        owner = self.headers("owner-token")
        worker = self.headers("worker-token")
        reviewer = self.headers("reviewer-token")
        room_id = self.client.post("/api/rooms", headers=owner, json={"name": "Role test room"}).json()["id"]
        joined = self.client.post(
            f"/api/rooms/{room_id}/invites", headers=owner,
            json={"expires_in_days": 7, "max_uses": 10},
        ).json()
        # Add reviewer through an invitation.
        self.assertEqual(self.client.post(
            "/api/rooms/join", headers=reviewer, json={"code": joined["code"]}
        ).status_code, 200)
        reviewer_id = self.accounts["reviewer-token"]["id"]
        promoted = self.client.patch(
            f"/api/rooms/{room_id}/members/{reviewer_id}", headers=owner,
            json={"room_role": "admin"},
        )
        self.assertEqual(promoted.status_code, 200, promoted.text)
        demoted = self.client.patch(
            f"/api/rooms/{room_id}/members/{reviewer_id}", headers=worker,
            json={"room_role": "member"},
        )
        self.assertEqual(demoted.status_code, 403)
        removed = self.client.delete(
            f"/api/rooms/{room_id}/members/{reviewer_id}", headers=owner
        )
        self.assertEqual(removed.status_code, 200, removed.text)
        with db.connect() as conn:
            member = conn.execute(
                "SELECT left_at FROM room_members WHERE room_id=? AND user_id=?",
                (room_id, reviewer_id),
            ).fetchone()
        self.assertIsNotNone(member["left_at"])

    def test_member_with_active_task_cannot_be_removed(self):
        owner = self.headers("owner-token")
        worker = self.headers("worker-token")
        room_id = self.client.get("/api/rooms", headers=owner).json()[0]["id"]
        with db.connect() as conn:
            conn.execute(
                "INSERT INTO tasks(title,room_id,created_by,assignee_id,status) VALUES(?,?,?,?,?)",
                ("Active obligation", room_id, self.accounts["owner-token"]["id"],
                 self.accounts["worker-token"]["id"], "in_progress"),
            )
        denied = self.client.delete(
            f"/api/rooms/{room_id}/members/{self.accounts['worker-token']['id']}",
            headers=owner,
        )
        self.assertEqual(denied.status_code, 409)


    def test_room_accepts_online_and_personal_tasks_without_delivery_fields(self):
        owner = self.headers("owner-token")
        room_id = self.client.get("/api/rooms", headers=owner).json()[0]["id"]
        mode = self.client.put(
            f"/api/rooms/{room_id}/mode", headers=owner, json={"mode": "customer"}
        )
        self.assertEqual(mode.status_code, 200, mode.text)
        for task_mode, city in (("online", ""), ("irl", "Yekaterinburg")):
            response = self.client.post(
                f"/api/rooms/{room_id}/tasks",
                headers=owner,
                json={
                    "title": f"{task_mode} room task",
                    "reward_rub": 100,
                    "pricing_model": "fixed",
                    "task_mode": task_mode,
                    "city": city,
                },
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["task_mode"], task_mode)
            self.assertEqual(response.json()["city"], city)
            self.assertEqual(response.json()["pickup_address"], "")
            self.assertEqual(response.json()["delivery_address"], "")

    def test_marketplace_and_onboarding_routes_survive_legacy_api_guard(self):
        owner = self.headers("owner-token")
        checks = [
            ("/api/market/profile", 200),
            ("/api/market/tasks?limit=5&offset=0", 200),
            ("/api/categories", 200),
            ("/api/onboarding", 200),
            ("/api/market/subscriptions", 200),
        ]
        for path, expected_status in checks:
            with self.subTest(path=path):
                response = self.client.get(path, headers=owner)
                self.assertEqual(response.status_code, expected_status, response.text)
                self.assertNotIn("Этот адрес относится к старому API", response.text)

    def test_active_global_api_endpoints_are_not_blocked_as_legacy(self):
        owner = self.headers("owner-token")
        checks = [
            ("GET", "/api/presence", 405),
            ("POST", "/api/presence", 200),
            ("GET", "/api/category-requests?status=pending", 200),
            ("GET", "/api/moderation/disputes", 200),
        ]
        for method, path, expected_status in checks:
            with self.subTest(method=method, path=path):
                response = self.client.request(method, path, headers=owner)
                self.assertEqual(response.status_code, expected_status, response.text)
                self.assertNotIn("Этот адрес относится к старому API", response.text)

    def test_cross_room_and_legacy_api_are_blocked(self):
        owner = self.headers("owner-token")
        worker = self.headers("worker-token")
        rooms = self.client.get("/api/rooms", headers=owner).json()
        room_id = rooms[0]["id"]
        second_room = self.client.post(
            "/api/rooms", headers=worker, json={"name": "Private room"}
        )
        self.assertEqual(second_room.status_code, 200)
        other_id = second_room.json()["id"]
        self.assertEqual(self.client.get(
            f"/api/rooms/{other_id}/budget", headers=owner
        ).status_code, 403)
        self.assertEqual(self.client.get("/api/tasks", headers=owner).status_code, 410)
        self.assertEqual(self.client.get(
            f"/api/rooms/{other_id}/team", headers=owner
        ).status_code, 403)

    def test_stage_budget_overrun_does_not_publish_or_reserve(self):
        owner = self.headers("owner-token")
        rooms = self.client.get("/api/rooms", headers=owner).json()
        room_id = rooms[0]["id"]
        self.client.put(f"/api/rooms/{room_id}/mode", headers=owner,
                        json={"mode": "customer"})
        project = self.client.post(
            f"/api/rooms/{room_id}/projects", headers=owner,
            json={"title": "Small project", "description": "", "budget_rub": 100},
        ).json()
        stage = self.client.post(
            f"/api/rooms/{room_id}/projects/{project['id']}/stages", headers=owner,
            json={"title": "Small stage", "description": "", "budget_rub": 10},
        ).json()
        task = self.client.post(
            f"/api/rooms/{room_id}/tasks", headers=owner,
            json={"title": "Too expensive", "reward_rub": 20, "pricing_model": "fixed",
                  "project_id": project["id"], "stage_id": stage["id"]},
        )
        self.assertEqual(task.status_code, 200, task.text)
        task_id = task.json()["id"]
        approval = self.client.post(
            f"/api/rooms/{room_id}/tasks/{task_id}/moderate", headers=owner,
            json={"decision": "approve", "comment": ""},
        )
        self.assertEqual(approval.status_code, 409)
        with db.connect() as conn:
            row = conn.execute("SELECT status,budget_reserved_kop FROM tasks WHERE id=?", (task_id,)).fetchone()
            stage_row = conn.execute(
                "SELECT budget_reserved_kop,budget_spent_kop FROM stages WHERE id=?", (stage["id"],)
            ).fetchone()
        self.assertEqual(tuple(row), ("pending", 0))
        self.assertEqual(tuple(stage_row), (0, 0))


    def test_only_task_creator_can_review_submission(self):
        owner = self.headers("owner-token")
        worker = self.headers("worker-token")
        reviewer = self.headers("reviewer-token")
        third = self.headers("third-token")
        room_id = self.client.get("/api/rooms", headers=owner).json()[0]["id"]
        for token, mode in (("owner-token", "customer"), ("worker-token", "executor"),
                            ("reviewer-token", "customer")):
            self.assertEqual(self.client.put(
                f"/api/rooms/{room_id}/mode", headers=self.headers(token),
                json={"mode": mode},
            ).status_code, 200)
        task = self.client.post(
            f"/api/rooms/{room_id}/tasks", headers=owner,
            json={"title": "Creator-only review", "reward_rub": 10,
                  "pricing_model": "fixed"},
        ).json()
        task_id = task["id"]
        self.assertEqual(self.client.post(
            f"/api/rooms/{room_id}/tasks/{task_id}/moderate", headers=owner,
            json={"decision": "approve", "comment": ""},
        ).status_code, 200)
        self.assertEqual(self.client.post(
            f"/api/rooms/{room_id}/tasks/{task_id}/claim", headers=worker
        ).status_code, 200)
        self.assertEqual(self.client.post(
            f"/api/rooms/{room_id}/tasks/{task_id}/submit", headers=worker,
            json={"body": "Ready"},
        ).status_code, 200)
        self.assertEqual(self.client.get(
            f"/api/rooms/{room_id}/review", headers=reviewer
        ).json(), [])
        denied = self.client.post(
            f"/api/rooms/{room_id}/tasks/{task_id}/review", headers=reviewer,
            json={"decision": "accept", "quality": "good", "comment": ""},
        )
        self.assertEqual(denied.status_code, 403)

    def test_quality_bonus_over_room_limit_rolls_back_acceptance(self):
        owner = self.headers("owner-token")
        worker = self.headers("worker-token")
        room_id = self.client.get("/api/rooms", headers=owner).json()[0]["id"]
        self.client.put(f"/api/rooms/{room_id}/mode", headers=owner,
                        json={"mode": "customer"})
        self.client.put(f"/api/rooms/{room_id}/mode", headers=worker,
                        json={"mode": "executor"})
        self.assertEqual(self.client.put(
            f"/api/rooms/{room_id}/budget", headers=owner,
            json={"limit_rub": 50},
        ).status_code, 200)
        task = self.client.post(
            f"/api/rooms/{room_id}/tasks", headers=owner,
            json={"title": "Bonus above cap", "reward_rub": 50,
                  "pricing_model": "fixed"},
        ).json()
        task_id = task["id"]
        self.assertEqual(self.client.post(
            f"/api/rooms/{room_id}/tasks/{task_id}/moderate", headers=owner,
            json={"decision": "approve", "comment": ""},
        ).status_code, 200)
        self.assertEqual(self.client.post(
            f"/api/rooms/{room_id}/tasks/{task_id}/claim", headers=worker
        ).status_code, 200)
        self.assertEqual(self.client.post(
            f"/api/rooms/{room_id}/tasks/{task_id}/submit", headers=worker,
            json={"body": "Done"},
        ).status_code, 200)
        rejected_by_budget = self.client.post(
            f"/api/rooms/{room_id}/tasks/{task_id}/review", headers=owner,
            json={"decision": "accept", "quality": "outstanding",
                  "comment": "Excellent"},
        )
        self.assertEqual(rejected_by_budget.status_code, 409)
        with db.connect() as conn:
            task_row = conn.execute(
                "SELECT status,budget_reserved_kop FROM tasks WHERE id=?", (task_id,)
            ).fetchone()
            room = conn.execute(
                "SELECT budget_reserved_kop,budget_spent_kop FROM rooms WHERE id=?", (room_id,)
            ).fetchone()
            ledger_count = conn.execute(
                "SELECT COUNT(*) FROM ledger WHERE task_id=?", (task_id,)
            ).fetchone()[0]
        self.assertEqual(tuple(task_row), ("submitted", 5000))
        self.assertEqual(tuple(room), (5000, 0))
        self.assertEqual(ledger_count, 0)

    def test_direct_project_tasks_cannot_spend_stage_allocations(self):
        owner = self.headers("owner-token")
        room_id = self.client.get("/api/rooms", headers=owner).json()[0]["id"]
        self.client.put(f"/api/rooms/{room_id}/mode", headers=owner,
                        json={"mode": "customer"})
        project = self.client.post(
            f"/api/rooms/{room_id}/projects", headers=owner,
            json={"title": "Ring-fenced project", "description": "", "budget_rub": 100},
        ).json()
        self.client.post(
            f"/api/rooms/{room_id}/projects/{project['id']}/stages", headers=owner,
            json={"title": "Allocated stage", "description": "", "budget_rub": 60},
        )
        task_ids = []
        for title in ("Direct task one", "Direct task two"):
            task = self.client.post(
                f"/api/rooms/{room_id}/tasks", headers=owner,
                json={"title": title, "reward_rub": 40, "pricing_model": "fixed",
                      "project_id": project["id"]},
            )
            self.assertEqual(task.status_code, 200, task.text)
            task_ids.append(task.json()["id"])
        first = self.client.post(
            f"/api/rooms/{room_id}/tasks/{task_ids[0]}/moderate", headers=owner,
            json={"decision": "approve", "comment": ""},
        )
        second = self.client.post(
            f"/api/rooms/{room_id}/tasks/{task_ids[1]}/moderate", headers=owner,
            json={"decision": "approve", "comment": ""},
        )
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(second.status_code, 409)
        with db.connect() as conn:
            project_row = conn.execute(
                "SELECT budget_reserved_kop,budget_spent_kop FROM projects WHERE id=?",
                (project["id"],),
            ).fetchone()
            pending = conn.execute(
                "SELECT status,budget_reserved_kop FROM tasks WHERE id=?", (task_ids[1],)
            ).fetchone()
        self.assertEqual(tuple(project_row), (4000, 0))
        self.assertEqual(tuple(pending), ("pending", 0))



    def test_marketplace_finance_excludes_room_ledger_entries(self):
        owner = self.headers("owner-token")
        worker = self.headers("worker-token")
        room_id = self.client.get("/api/rooms", headers=owner).json()[0]["id"]
        worker_id = self.accounts["worker-token"]["id"]
        with db.connect() as conn:
            conn.execute(
                "INSERT INTO ledger(user_id,task_id,room_id,amount_kop,kind,note) VALUES(?,NULL,?,?,?,?)",
                (worker_id, room_id, 9900, "task_earning", "private room earning"),
            )
            conn.execute(
                "INSERT INTO ledger(user_id,task_id,room_id,amount_kop,kind,note) VALUES(?,NULL,NULL,?,?,?)",
                (worker_id, 2500, "market_earning", "public marketplace earning"),
            )

        profile = self.client.get("/api/market/profile", headers=worker).json()
        finance = self.client.get("/api/market/ledger", headers=worker).json()
        self.assertEqual(profile["balance_kop"], 2500)
        self.assertEqual(finance["balance_kop"], 2500)
        self.assertEqual(len(finance["entries"]), 1)
        self.assertEqual(finance["entries"][0]["kind"], "market_earning")

    def test_room_team_aggregates_task_activity_and_room_earnings(self):
        owner = self.headers("owner-token")
        room_id = self.client.post(
            "/api/rooms", headers=owner, json={"name": "Team query test"}
        ).json()["id"]
        owner_id = self.accounts["owner-token"]["id"]
        worker_id = self.accounts["worker-token"]["id"]
        with db.connect() as conn:
            conn.execute(
                "INSERT INTO room_members(room_id,user_id,room_role,work_mode) VALUES(?,?,?,?)",
                (room_id, worker_id, "member", "executor"),
            )
            # The first task has the same creator and assignee; it must count once.
            conn.execute(
                """INSERT INTO tasks(title,created_by,assignee_id,status,room_id)
                   VALUES(?,?,?,?,?)""",
                ("Owner active", owner_id, owner_id, "in_progress", room_id),
            )
            conn.execute(
                """INSERT INTO tasks(title,created_by,assignee_id,status,room_id)
                   VALUES(?,?,?,?,?)""",
                ("Worker submitted", owner_id, worker_id, "submitted", room_id),
            )
            conn.execute(
                "INSERT INTO ledger(user_id,room_id,amount_kop,kind) VALUES(?,?,?,?)",
                (owner_id, room_id, 1200, "test_earning"),
            )
            conn.execute(
                "INSERT INTO ledger(user_id,room_id,amount_kop,kind) VALUES(?,?,?,?)",
                (worker_id, room_id, 500, "test_earning"),
            )

        response = self.client.get(f"/api/rooms/{room_id}/team", headers=owner)
        self.assertEqual(response.status_code, 200, response.text)
        members = {row["id"]: row for row in response.json()}
        self.assertEqual(members[owner_id]["active_tasks"], 1)
        self.assertEqual(members[owner_id]["submitted_tasks"], 1)
        self.assertEqual(members[owner_id]["earned_kop"], 1200)
        self.assertEqual(members[worker_id]["active_tasks"], 0)
        self.assertEqual(members[worker_id]["submitted_tasks"], 1)
        self.assertEqual(members[worker_id]["earned_kop"], 500)

    def test_room_task_auth_preserves_moderator_role_on_fresh_init_data(self):
        env = {
            "BOT_TOKEN": "test-bot-token",
            "DEV_MODE": "false",
            "ADMIN_TELEGRAM_IDS": "",
            "MODERATOR_TELEGRAM_IDS": "303",
        }
        with patch.object(room_task_actions, "getenv", side_effect=lambda key, default="": env.get(key, default)), \
             patch.object(room_task_actions, "verify_telegram_init_data",
                          return_value={"id": 303, "first_name": "Reviewer"}):
            account = room_task_actions._account("valid-telegram-init-data")
        self.assertEqual(account["role"], "moderator")
        with db.connect() as conn:
            row = conn.execute("SELECT role FROM users WHERE telegram_id=303").fetchone()
        self.assertEqual(row["role"], "moderator")

    def test_executor_refusal_returns_task_without_releasing_budget(self):
        owner = self.headers("owner-token")
        worker = self.headers("worker-token")
        room_id = self.client.get("/api/rooms", headers=owner).json()[0]["id"]
        self.client.put(f"/api/rooms/{room_id}/mode", headers=owner,
                        json={"mode": "customer"})
        self.client.put(f"/api/rooms/{room_id}/mode", headers=worker,
                        json={"mode": "executor"})
        task = self.client.post(
            f"/api/rooms/{room_id}/tasks", headers=owner,
            json={"title": "Refusable task", "reward_rub": 10,
                  "pricing_model": "fixed"},
        ).json()
        task_id = task["id"]
        self.assertEqual(self.client.post(
            f"/api/rooms/{room_id}/tasks/{task_id}/moderate", headers=owner,
            json={"decision": "approve", "comment": ""},
        ).status_code, 200)
        self.assertEqual(self.client.post(
            f"/api/rooms/{room_id}/tasks/{task_id}/claim", headers=worker
        ).status_code, 200)
        session = create_taskhub_session(202, "test-bot-token")
        with patch.dict("os.environ", {"BOT_TOKEN": "test-bot-token", "DEV_MODE": "false"}):
            refused = self.client.post(
                f"/api/rooms/{room_id}/tasks/{task_id}/refuse",
                headers=self.headers(session),
            )
        self.assertEqual(refused.status_code, 200, refused.text)
        with db.connect() as conn:
            task_row = conn.execute(
                "SELECT status,assignee_id,budget_reserved_kop FROM tasks WHERE id=?",
                (task_id,),
            ).fetchone()
            room = conn.execute(
                "SELECT budget_reserved_kop FROM rooms WHERE id=?", (room_id,)
            ).fetchone()
            event = conn.execute(
                "SELECT event_type FROM task_events WHERE task_id=? ORDER BY id DESC LIMIT 1",
                (task_id,),
            ).fetchone()
        self.assertEqual(tuple(task_row), ("available", None, 1000))
        self.assertEqual(room["budget_reserved_kop"], 1000)
        self.assertEqual(event["event_type"], "executor_refused")


    def test_room_membership_queries_use_existing_indexes(self):
        with db.connect() as conn:
            membership_plan = " ".join(
                row["detail"] for row in conn.execute(
                    """EXPLAIN QUERY PLAN SELECT rm.*,r.name room_name,r.owner_id
                       FROM room_members rm JOIN rooms r ON r.id=rm.room_id
                       WHERE rm.room_id=? AND rm.user_id=? AND rm.left_at IS NULL
                         AND r.archived_at IS NULL""",
                    (1, 2),
                ).fetchall()
            )
            user_rooms_plan = " ".join(
                row["detail"] for row in conn.execute(
                    """EXPLAIN QUERY PLAN SELECT r.id,r.name,r.owner_id,rm.room_role,
                              rm.work_mode,rm.joined_at,r.payout_day,r.moderation_enabled
                       FROM room_members rm JOIN rooms r ON r.id=rm.room_id
                       WHERE rm.user_id=? AND rm.left_at IS NULL AND r.archived_at IS NULL
                       ORDER BY CASE rm.room_role
                           WHEN 'owner' THEN 0 WHEN 'admin' THEN 1 ELSE 2 END,r.id""",
                    (2,),
                ).fetchall()
            )
        self.assertIn("sqlite_autoindex_room_members_1", membership_plan)
        self.assertIn("idx_room_members_user", user_rooms_plan)


    def test_room_task_list_filters_use_composite_indexes(self):
        with db.connect() as conn:
            mine_plan = " ".join(
                row["detail"] for row in conn.execute(
                    """EXPLAIN QUERY PLAN
                       SELECT * FROM tasks WHERE room_id=? AND created_by=?
                       UNION
                       SELECT * FROM tasks WHERE room_id=? AND assignee_id=?
                       ORDER BY id DESC""",
                    (1, 2, 1, 2),
                ).fetchall()
            )
            available_plan = " ".join(
                row["detail"] for row in conn.execute(
                    """EXPLAIN QUERY PLAN SELECT * FROM tasks WHERE room_id=?
                       AND status='available' AND moderation_status='approved'
                       ORDER BY id DESC""",
                    (1,),
                ).fetchall()
            )
        self.assertIn("idx_tasks_room_creator_id", mine_plan)
        self.assertIn("idx_tasks_room_assignee_id", mine_plan)
        self.assertIn("idx_tasks_room_status", available_plan)


    def test_multi_executor_unit_task_keeps_independent_reviews_and_task_cap(self):
        owner = self.headers("owner-token")
        worker = self.headers("worker-token")
        reviewer = self.headers("reviewer-token")
        third = self.headers("third-token")
        room_id = self.client.get("/api/rooms", headers=owner).json()[0]["id"]
        self.assertEqual(self.client.put(
            f"/api/rooms/{room_id}/mode", headers=owner, json={"mode": "customer"}
        ).status_code, 200)
        for headers in (worker, reviewer, third):
            self.assertEqual(self.client.put(
                f"/api/rooms/{room_id}/mode", headers=headers, json={"mode": "executor"}
            ).status_code, 200)

        created = self.client.post(
            f"/api/rooms/{room_id}/tasks", headers=owner,
            json={"title": "Сделать ролики", "pricing_model": "unit",
                  "unit_label": "ролик", "unit_rate_rub": 10,
                  "task_budget_cap_rub": 100, "max_executors": 2},
        )
        self.assertEqual(created.status_code, 200, created.text)
        task_id = created.json()["id"]
        self.assertEqual(self.client.post(
            f"/api/rooms/{room_id}/tasks/{task_id}/moderate", headers=owner,
            json={"decision": "approve", "comment": ""},
        ).status_code, 200)

        for headers in (worker, reviewer):
            claimed = self.client.post(
                f"/api/rooms/{room_id}/tasks/{task_id}/claim", headers=headers
            )
            self.assertEqual(claimed.status_code, 200, claimed.text)
        third_claim = self.client.post(
            f"/api/rooms/{room_id}/tasks/{task_id}/claim", headers=third
        )
        self.assertEqual(third_claim.status_code, 409, third_claim.text)

        first_submit = self.client.post(
            f"/api/rooms/{room_id}/tasks/{task_id}/submit", headers=worker,
            json={"body": "Four short videos", "quantity": 4},
        )
        second_submit = self.client.post(
            f"/api/rooms/{room_id}/tasks/{task_id}/submit", headers=reviewer,
            json={"body": "Six short videos", "quantity": 6},
        )
        self.assertEqual(first_submit.status_code, 200, first_submit.text)
        self.assertEqual(second_submit.status_code, 200, second_submit.text)
        with db.connect() as conn:
            assignments = conn.execute(
                "SELECT id,executor_id FROM task_assignments WHERE task_id=? ORDER BY id",
                (task_id,),
            ).fetchall()
        assignment_ids = {row["executor_id"]: row["id"] for row in assignments}
        first_review = self.client.post(
            f"/api/rooms/{room_id}/tasks/{task_id}/assignments/{assignment_ids[self.accounts['worker-token']['id']]}/review",
            headers=owner, json={"decision": "accept", "approved_quantity": 3},
        )
        self.assertEqual(first_review.status_code, 200, first_review.text)
        with db.connect() as conn:
            after_first = conn.execute(
                "SELECT budget_reserved_kop FROM tasks WHERE id=?", (task_id,)
            ).fetchone()["budget_reserved_kop"]
        self.assertEqual(after_first, 7000)

        second_review = self.client.post(
            f"/api/rooms/{room_id}/tasks/{task_id}/assignments/{assignment_ids[self.accounts['reviewer-token']['id']]}/review",
            headers=owner, json={"decision": "accept", "approved_quantity": 5},
        )
        self.assertEqual(second_review.status_code, 200, second_review.text)
        with db.connect() as conn:
            task = conn.execute(
                "SELECT status,budget_reserved_kop FROM tasks WHERE id=?", (task_id,)
            ).fetchone()
            room = conn.execute(
                "SELECT budget_reserved_kop,budget_spent_kop FROM rooms WHERE id=?", (room_id,)
            ).fetchone()
            payouts = conn.execute(
                "SELECT executor_id,amount_kop,status FROM task_assignment_payouts WHERE task_id=? ORDER BY assignment_id",
                (task_id,),
            ).fetchall()
        self.assertEqual(task["status"], "accepted")
        self.assertEqual(task["budget_reserved_kop"], 0)
        self.assertEqual(room["budget_spent_kop"], 8000)
        self.assertEqual([row["amount_kop"] for row in payouts], [3000, 5000])
        self.assertEqual([row["status"] for row in payouts], ["pending", "pending"])

        confirmed = self.client.post(
            f"/api/rooms/{room_id}/assignments/{assignment_ids[self.accounts['worker-token']['id']]}/payout-confirmation",
            headers=worker, json={"received": True, "comment": ""},
        )
        self.assertEqual(confirmed.status_code, 200, confirmed.text)
        with db.connect() as conn:
            payout_states = [row["status"] for row in conn.execute(
                "SELECT status FROM task_assignment_payouts WHERE task_id=? ORDER BY assignment_id",
                (task_id,),
            ).fetchall()]
        self.assertEqual(payout_states, ["received", "pending"])


    def test_room_review_queue_uses_task_and_submission_indexes(self):
        with db.connect() as conn:
            plan = " ".join(
                row["detail"] for row in conn.execute(
                    """EXPLAIN QUERY PLAN SELECT t.*,u.first_name assignee_name,
                              s.id submission_id,s.body submission,s.created_at submitted_at
                       FROM tasks t JOIN users u ON u.id=t.assignee_id
                       LEFT JOIN submissions s ON s.id=(
                           SELECT MAX(id) FROM submissions WHERE task_id=t.id
                       )
                       WHERE t.room_id=? AND t.created_by=? AND t.status='submitted'
                       ORDER BY t.id""",
                    (1, 2),
                ).fetchall()
            )
        self.assertIn("idx_tasks_room_creator_status", plan)
        self.assertIn("idx_submissions_task", plan)



if __name__ == "__main__":
    unittest.main()
