import asyncio
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from app import db, main
import importlib.util

MIGRATION_PATH = Path(__file__).resolve().parents[1] / "scripts" / "migrate_to_rooms.py"
SPEC = importlib.util.spec_from_file_location("vacancy_migration", MIGRATION_PATH)
MIGRATION = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MIGRATION)


class VacancyHiringTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "taskhub.sqlite3"
        self.old_db_path = db.DB_PATH
        db.DB_PATH = self.db_path
        db.init_db()
        with db.connect() as conn:
            conn.executemany(
                "INSERT INTO users(telegram_id,username,first_name,role) VALUES(?,?,?,?)",
                [(101, "owner", "Owner", "admin"), (202, "candidate", "Candidate", "helper"),
                 (303, "other", "Other", "helper")],
            )
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            MIGRATION.migrate(conn)
        with db.connect() as conn:
            self.accounts = {
                token: dict(conn.execute("SELECT * FROM users WHERE telegram_id=?", (telegram_id,)).fetchone())
                for token, telegram_id in (("owner", 101), ("candidate", 202), ("other", 303))
            }
        self.user_patch = patch.object(main, "user", side_effect=lambda token: self.accounts[token])
        self.user_patch.start()
        self.client = TestClient(main.app)
        self.headers = lambda token: {"X-Telegram-Init-Data": token}
        self.room_id = self.client.post(
            "/api/rooms", headers=self.headers("owner"), json={"name": "Hiring room"}
        ).json()["id"]

    def tearDown(self):
        self.user_patch.stop()
        db.DB_PATH = self.old_db_path
        self.temp_dir.cleanup()

    def create_vacancy(self, visibility="marketplace", slots=1):
        response = self.client.post(
            f"/api/rooms/{self.room_id}/vacancies",
            headers=self.headers("owner"),
            json={
                "title": "Community manager",
                "description": "Manage the community and publish updates.",
                "requirements": "Communication skills",
                "schedule": "Remote, 5/2",
                "monthly_salary_rub": 45000,
                "slots": slots,
                "visibility": visibility,
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["id"]

    def test_new_vacancy_notifies_active_room_members_but_not_publisher(self):
        with db.connect() as conn:
            conn.execute(
                "INSERT INTO room_members(room_id,user_id,room_role,work_mode) VALUES(?,?,'member','executor')",
                (self.room_id, self.accounts["candidate"]["id"]),
            )
            conn.execute(
                "INSERT INTO room_members(room_id,user_id,room_role,work_mode) VALUES(?,?,'member','executor')",
                (self.room_id, self.accounts["other"]["id"]),
            )
        notify_members = AsyncMock()
        notify_group = AsyncMock()
        with patch.object(main, "notify_room_members", notify_members), patch.object(main, "notify_room", notify_group):
            vacancy_id = self.create_vacancy()
        self.assertGreater(vacancy_id, 0)
        notify_members.assert_awaited_once()
        args, kwargs = notify_members.await_args
        self.assertEqual(args[0], self.room_id)
        self.assertIn("Community manager", args[1])
        self.assertEqual(kwargs["exclude_user_id"], self.accounts["owner"]["id"])
        notify_group.assert_awaited_once()

    def test_notify_room_members_sends_dm_to_active_members_except_publisher(self):
        with db.connect() as conn:
            conn.execute(
                "INSERT INTO room_members(room_id,user_id,room_role,work_mode) VALUES(?,?,'member','executor')",
                (self.room_id, self.accounts["candidate"]["id"]),
            )
            conn.execute(
                "INSERT INTO room_members(room_id,user_id,room_role,work_mode) VALUES(?,?,'member','executor')",
                (self.room_id, self.accounts["other"]["id"]),
            )
        sent = AsyncMock()
        with patch.object(main, "_bot", object()), patch.object(main, "notify_telegram", sent):
            asyncio.run(main.notify_room_members(
                self.room_id, "New vacancy", exclude_user_id=self.accounts["owner"]["id"]
            ))
        self.assertEqual(sent.await_count, 2)
        recipients = {call.args[0] for call in sent.await_args_list}
        self.assertEqual(recipients, {202, 303})

    def test_public_vacancy_acceptance_adds_member_and_salary(self):
        vacancy_id = self.create_vacancy()
        public = self.client.get("/api/market/vacancies", headers=self.headers("candidate"))
        self.assertEqual(public.status_code, 200, public.text)
        self.assertEqual([row["id"] for row in public.json()], [vacancy_id])
        applied = self.client.post(
            f"/api/vacancies/{vacancy_id}/apply",
            headers=self.headers("candidate"),
            json={"message": "I have relevant experience."},
        )
        self.assertEqual(applied.status_code, 200, applied.text)
        applications = self.client.get(
            f"/api/rooms/{self.room_id}/vacancies/{vacancy_id}/applications",
            headers=self.headers("owner"),
        )
        self.assertEqual(applications.status_code, 200, applications.text)
        application_id = applications.json()[0]["id"]
        accepted = self.client.post(
            f"/api/rooms/{self.room_id}/vacancies/{vacancy_id}/applications/{application_id}/decision",
            headers=self.headers("owner"),
            json={"decision": "accepted"},
        )
        self.assertEqual(accepted.status_code, 200, accepted.text)
        with db.connect() as conn:
            member = conn.execute(
                "SELECT room_role,work_mode,left_at FROM room_members WHERE room_id=? AND user_id=?",
                (self.room_id, self.accounts["candidate"]["id"]),
            ).fetchone()
            salary = conn.execute(
                "SELECT monthly_amount_kop,status FROM room_salary_contracts WHERE room_id=? AND user_id=?",
                (self.room_id, self.accounts["candidate"]["id"]),
            ).fetchone()
            period = conn.execute(
                "SELECT amount_kop,status FROM room_salary_periods WHERE room_id=? AND user_id=?",
                (self.room_id, self.accounts["candidate"]["id"]),
            ).fetchone()
        self.assertEqual(tuple(member), ("member", "executor", None))
        self.assertEqual(tuple(salary), (4500000, "active"))
        self.assertEqual(tuple(period), (4500000, "reserved"))

    def test_room_only_vacancy_is_not_public_and_requires_membership(self):
        vacancy_id = self.create_vacancy(visibility="room")
        public = self.client.get("/api/market/vacancies", headers=self.headers("candidate"))
        self.assertEqual(public.status_code, 200, public.text)
        self.assertEqual(public.json(), [])
        denied = self.client.post(
            f"/api/vacancies/{vacancy_id}/apply",
            headers=self.headers("candidate"),
            json={"message": "Please consider me."},
        )
        self.assertEqual(denied.status_code, 403)

    def test_multi_slot_vacancy_keeps_other_pending_applications(self):
        vacancy_id = self.create_vacancy(slots=2)
        for token in ("candidate", "other"):
            response = self.client.post(
                f"/api/vacancies/{vacancy_id}/apply",
                headers=self.headers(token),
                json={"message": "Interested."},
            )
            self.assertEqual(response.status_code, 200, response.text)
        applications = self.client.get(
            f"/api/rooms/{self.room_id}/vacancies/{vacancy_id}/applications",
            headers=self.headers("owner"),
        ).json()
        first = applications[0]
        accepted = self.client.post(
            f"/api/rooms/{self.room_id}/vacancies/{vacancy_id}/applications/{first['id']}/decision",
            headers=self.headers("owner"),
            json={"decision": "accepted"},
        )
        self.assertEqual(accepted.status_code, 200, accepted.text)
        remaining = self.client.get(
            f"/api/rooms/{self.room_id}/vacancies/{vacancy_id}/applications",
            headers=self.headers("owner"),
        ).json()
        self.assertEqual(sum(row["status"] == "pending" for row in remaining), 1)


if __name__ == "__main__":
    unittest.main()
