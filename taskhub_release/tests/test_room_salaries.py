import sqlite3
import unittest
from datetime import date

from app.room_salaries import ensure_salary_schema, list_salaries, set_salary, end_salary, mark_salary_paid
from app.room_budgets import get_budget
from app.rooms import RoomError


class RoomSalaryTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript("""
            CREATE TABLE users(id INTEGER PRIMARY KEY, first_name TEXT, username TEXT, photo_url TEXT);
            CREATE TABLE rooms(id INTEGER PRIMARY KEY, budget_limit_kop INTEGER,
                budget_reserved_kop INTEGER NOT NULL DEFAULT 0, budget_spent_kop INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE room_members(id INTEGER PRIMARY KEY, room_id INTEGER, user_id INTEGER, left_at TEXT);
            CREATE TABLE audit(id INTEGER PRIMARY KEY, actor_id INTEGER, action TEXT,
                object_type TEXT, object_id INTEGER, details TEXT);
            CREATE TABLE tasks(id INTEGER PRIMARY KEY, room_id INTEGER, budget_reserved_kop INTEGER DEFAULT 0);
            CREATE TABLE budget_events(id INTEGER PRIMARY KEY, room_id INTEGER, task_id INTEGER,
                actor_id INTEGER, event_type TEXT, amount_kop INTEGER, details TEXT DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
            INSERT INTO users VALUES(1,'Owner','owner',NULL),(2,'Worker','worker',NULL);
            INSERT INTO rooms VALUES(10,10000000,0,0);
            INSERT INTO room_members VALUES(1,10,1,NULL),(2,10,2,NULL);
        """)
        ensure_salary_schema(self.conn)

    def tearDown(self):
        self.conn.close()

    def test_salary_is_reserved_and_visible_in_room_budget(self):
        set_salary(self.conn, 10, 2, 3000000, 1, date(2026, 12, 21))
        self.assertEqual(self.conn.execute(
            "SELECT budget_reserved_kop FROM rooms WHERE id=10").fetchone()[0], 3000000)
        data = list_salaries(self.conn, 10, date(2026, 12, 21))
        self.assertEqual(data["salary_reserved_kop"], 3000000)
        self.assertEqual(data["employees"][0]["current_period"]["status"], "reserved")

    def test_salary_payment_moves_reserve_to_spent_without_double_count(self):
        set_salary(self.conn, 10, 2, 3000000, 1, date(2026, 12, 21))
        period_id = self.conn.execute("SELECT id FROM room_salary_periods").fetchone()[0]
        mark_salary_paid(self.conn, 10, period_id, 1)
        room = self.conn.execute(
            "SELECT budget_reserved_kop,budget_spent_kop FROM rooms WHERE id=10").fetchone()
        self.assertEqual(tuple(room), (0, 3000000))
        with self.assertRaises(RoomError):
            mark_salary_paid(self.conn, 10, period_id, 1)

    def test_salary_change_updates_current_reserve_by_difference(self):
        set_salary(self.conn, 10, 2, 3000000, 1, date(2026, 12, 21))
        set_salary(self.conn, 10, 2, 3500000, 1, date(2026, 12, 21))
        self.assertEqual(self.conn.execute(
            "SELECT budget_reserved_kop FROM rooms WHERE id=10").fetchone()[0], 3500000)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM room_salary_periods").fetchone()[0], 1)

    def test_ending_contract_releases_unpaid_current_period(self):
        set_salary(self.conn, 10, 2, 3000000, 1, date(2026, 12, 21))
        end_salary(self.conn, 10, 2)
        self.assertEqual(self.conn.execute(
            "SELECT budget_reserved_kop FROM rooms WHERE id=10").fetchone()[0], 0)
        self.assertEqual(self.conn.execute(
            "SELECT status FROM room_salary_periods").fetchone()[0], "released")


    def test_monthly_budget_counts_salary_and_current_month_task_spend(self):
        set_salary(self.conn, 10, 2, 3000000, 1, date(2026, 12, 21))
        self.conn.execute(
            "INSERT INTO budget_events(room_id,event_type,amount_kop,created_at) VALUES(10,'spent',500000,'2026-12-10 12:00:00')"
        )
        self.conn.execute(
            "INSERT INTO budget_events(room_id,event_type,amount_kop,created_at) VALUES(10,'spent',900000,'2026-11-30 12:00:00')"
        )
        budget = get_budget(self.conn, 10)
        self.assertEqual(budget["month"], "2026-12")
        self.assertEqual(budget["reserved_kop"], 3000000)
        self.assertEqual(budget["spent_kop"], 500000)
        self.assertEqual(budget["available_kop"], 6500000)

    def test_monthly_budget_reports_deficit_without_hiding_it(self):
        set_salary(self.conn, 10, 2, 3000000, 1, date(2026, 12, 21))
        self.conn.execute(
            "UPDATE rooms SET budget_limit_kop=2500000 WHERE id=10"
        )
        budget = get_budget(self.conn, 10)
        self.assertEqual(budget["over_limit_kop"], 500000)
        self.assertEqual(budget["available_kop"], -500000)

    def test_unpaid_previous_month_salary_carries_into_new_month(self):
        set_salary(self.conn, 10, 2, 3000000, 1, date(2026, 12, 21))
        budget = get_budget(self.conn, 10, date(2027, 1, 5))
        self.assertEqual(budget["month"], "2027-01")
        self.assertEqual(budget["reserved_kop"], 6000000)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM room_salary_periods").fetchone()[0], 2
        )

    def test_outstanding_prior_salary_period_is_exposed_for_payment(self):
        set_salary(self.conn, 10, 2, 3000000, 1, date(2026, 12, 21))
        data = list_salaries(self.conn, 10, date(2027, 1, 5))
        employee = next(item for item in data["employees"] if item["user_id"] == 2)
        months = [period["period_start"][:7] for period in employee["unpaid_periods"]]
        self.assertEqual(months, ["2026-12", "2027-01"])

    def test_employee_must_be_active_room_member(self):
        with self.assertRaises(RoomError):
            set_salary(self.conn, 10, 99, 3000000, 1, date(2026, 12, 21))

    def test_new_month_creates_one_new_salary_reservation(self):
        set_salary(self.conn, 10, 2, 3000000, 1, date(2026, 12, 21))
        list_salaries(self.conn, 10, date(2027, 1, 5))
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM room_salary_periods").fetchone()[0], 2)
        self.assertEqual(self.conn.execute(
            "SELECT budget_reserved_kop FROM rooms WHERE id=10").fetchone()[0], 6000000)


if __name__ == "__main__":
    unittest.main()
