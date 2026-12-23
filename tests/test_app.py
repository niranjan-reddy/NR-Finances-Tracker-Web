import csv
import io
import json
import os
import tempfile
import unittest
from datetime import date, timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from openpyxl import load_workbook

from app import create_app


class AppIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.app = create_app({
            "TESTING": True,
            "DATABASE": os.path.join(self.tempdir.name, "test.db"),
            "SECRET_KEY": "integration-test-secret",
        })
        self.client = self.app.test_client()
        self.addCleanup(self.tempdir.cleanup)

    def register(self, client, userid):
        return client.post("/api/auth/register", json={
            "name": userid,
            "userid": userid,
            "password": "password123",
            "email": f"{userid}@example.com",
            "address": "123 Test Street",
            "country": "US",
            "phone": "5550100",
            "currency": "USD",
        })

    def login(self, client, userid, password="password123"):
        return client.post("/api/auth/login", json={
            "userid": userid,
            "password": password,
        })

    def authenticated_client(self, userid):
        client = self.app.test_client()
        self.assertIn(self.register(client, userid).status_code, (200, 201))
        self.assertEqual(self.login(client, userid).status_code, 200)
        return client

    def transaction(self, **overrides):
        transaction = {
            "type": "expense",
            "date": "2024-01-15",
            "category": "Food",
            "amount": 25.50,
            "currency": "USD",
            "account": "Bank Account",
            "note": "Lunch",
            "description": "Integration test",
        }
        transaction.update(overrides)
        return transaction

    def items(self, response, key):
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        if isinstance(data, dict):
            data = data[key]
        self.assertIsInstance(data, list)
        return data

    def test_authentication_and_logout(self):
        self.assertEqual(self.client.get("/api/me").status_code, 401)
        self.assertEqual(self.client.get("/api/transactions").status_code, 401)
        self.assertIn(self.register(self.client, "alice").status_code, (200, 201))
        self.assertIn(self.register(self.client, "alice").status_code, (400, 409))
        self.assertEqual(self.login(self.client, "alice", "wrong-password").status_code, 401)
        self.assertEqual(self.login(self.client, "alice").status_code, 200)
        self.assertEqual(self.client.get("/api/me").status_code, 200)
        self.assertEqual(self.client.post("/api/auth/logout").status_code, 200)
        self.assertEqual(self.client.get("/api/me").status_code, 401)
        self.assertEqual(self.client.get("/api/transactions").status_code, 401)

    def test_profile_and_transactions_are_isolated_by_user(self):
        alice = self.authenticated_client("alice")
        bob = self.authenticated_client("bob")
        self.assertEqual(alice.put("/api/me", json={"currency": "EUR"}).status_code, 200)
        self.assertEqual(alice.get("/api/me").get_json()["currency"], "EUR")
        self.assertEqual(bob.get("/api/me").get_json()["currency"], "USD")
        self.assertIn(alice.post("/api/transactions", json=self.transaction(note="alice-only")).status_code, (200, 201))
        self.assertIn(bob.post("/api/transactions", json=self.transaction(note="bob-only")).status_code, (200, 201))
        alice_items = self.items(alice.get("/api/transactions"), "transactions")
        bob_items = self.items(bob.get("/api/transactions"), "transactions")
        self.assertEqual(len(alice_items), 1)
        self.assertEqual(len(bob_items), 1)
        self.assertEqual(alice_items[0]["note"], "alice-only")
        self.assertEqual(bob_items[0]["note"], "bob-only")
        self.assertNotIn(b"bob-only", alice.get("/api/export").data)
        self.assertNotIn(b"alice-only", bob.get("/api/export").data)

    def test_transaction_validation_rejects_bad_inputs(self):
        client = self.authenticated_client("alice")
        for invalid in (
            self.transaction(amount=-1),
            self.transaction(amount="not-a-number"),
            self.transaction(date="not-a-date"),
            self.transaction(type="invalid"),
            {},
        ):
            with self.subTest(transaction=invalid):
                self.assertEqual(client.post("/api/transactions", json=invalid).status_code, 400)
        self.assertEqual(self.items(client.get("/api/transactions"), "transactions"), [])

    def test_transaction_pagination(self):
        client = self.authenticated_client("alice")
        for number in range(5):
            response = client.post("/api/transactions", json=self.transaction(note=f"item-{number}"))
            self.assertIn(response.status_code, (200, 201))
        first = self.items(client.get("/api/transactions?limit=2&offset=0"), "transactions")
        second = self.items(client.get("/api/transactions?limit=2&offset=2"), "transactions")
        last = self.items(client.get("/api/transactions?limit=2&offset=4"), "transactions")
        self.assertEqual([len(first), len(second), len(last)], [2, 2, 1])
        self.assertEqual(len({item["note"] for item in first + second + last}), 5)
        self.assertEqual(self.items(client.get("/api/transactions?limit=2&offset=5"), "transactions"), [])

    def test_csv_export_import_deduplicates(self):
        alice = self.authenticated_client("alice")
        bob = self.authenticated_client("bob")
        for note in ("csv-first", "csv-second"):
            self.assertIn(alice.post("/api/transactions", json=self.transaction(note=note)).status_code, (200, 201))
        exported = alice.get("/api/export")
        self.assertEqual(exported.status_code, 200)
        self.assertIn("text/csv", exported.content_type)
        rows = list(csv.DictReader(io.StringIO(exported.data.decode("utf-8-sig"))))
        self.assertEqual({row["Note"] for row in rows}, {"csv-first", "csv-second"})
        for _ in range(2):
            response = bob.post("/api/import", data={
                "file": (io.BytesIO(exported.data), "transactions.csv"),
            }, content_type="multipart/form-data")
            self.assertIn(response.status_code, (200, 201))
        imported = self.items(bob.get("/api/transactions"), "transactions")
        self.assertEqual(len(imported), 2)
        self.assertEqual({item["note"] for item in imported}, {"csv-first", "csv-second"})
        self.assertEqual(len(self.items(alice.get("/api/transactions"), "transactions")), 2)

    def test_recurring_retroactive_generation_and_stats(self):
        client = self.authenticated_client("alice")
        other = self.authenticated_client("bob")
        today = date.today()
        start = date(today.year - 1, today.month, 1)
        end = date(today.year, today.month, 1)
        recurring = self.transaction(
            date=start.isoformat(), end_date=end.isoformat(), repeat="Month",
            amount=7.25, note="monthly-recurring",
        )
        self.assertIn(client.post("/api/recurring", json=recurring).status_code, (200, 201))
        self.assertEqual(len(self.items(client.get("/api/recurring"), "recurring")), 1)
        self.assertEqual(self.items(other.get("/api/recurring"), "recurring"), [])
        transactions = self.items(client.get("/api/transactions?limit=100&offset=0"), "transactions")
        generated = [item for item in transactions if item["note"] == "monthly-recurring"]
        self.assertEqual(len(generated), 13)
        self.assertEqual(len({item["date"] for item in generated}), 13)
        self.assertEqual(self.items(other.get("/api/transactions"), "transactions"), [])
        stats = client.get("/api/stats")
        self.assertEqual(stats.status_code, 200)
        self.assertEqual(stats.get_json()["expenses"], today.month * 7.25)
        self.assertEqual(len(self.items(client.get("/api/transactions?limit=100&offset=0"), "transactions")), 13)

    def add(self, client, **overrides):
        response = client.post("/api/transactions", json=self.transaction(**overrides))
        self.assertEqual(response.status_code, 201, response.get_json())

    def fake_rates(self, unavailable=()):
        """Fake the rates API: every rate is 2, and the unavailable currencies fail."""
        calls = []

        def respond(url, timeout=None):
            query = {key: values[0] for key, values in parse_qs(urlsplit(url).query).items()}
            calls.append(query["base"])
            if query["base"] in unavailable:
                raise OSError("rates service unavailable")
            return io.BytesIO(json.dumps([{
                "base": query["base"], "quote": query["quotes"], "rate": 2, "date": query["date"],
            }]).encode())

        patcher = patch("exchange_rates.urlopen", respond)
        patcher.start()
        self.addCleanup(patcher.stop)
        return calls

    def test_period_report_boundaries_and_totals(self):
        client = self.authenticated_client("alice")
        for day, amount in (("2023-12-31", 1), ("2024-01-01", 2), ("2024-02-29", 4),
                            ("2024-03-31", 8), ("2024-04-01", 16), ("2024-12-31", 32), ("2025-01-01", 64)):
            self.add(client, date=day, amount=amount)
        for period, day, expected, months in (
            ("month", "2024-02-10", 4, 1), ("quarter", "2024-02-10", 14, 3),
            ("half-year", "2024-06-30", 30, 6), ("half-year", "2024-07-01", 32, 6), ("year", "2024-07-01", 62, 12),
        ):
            with self.subTest(period=period, day=day):
                report = client.get(f"/api/stats?period={period}&date={day}").get_json()
                self.assertEqual(report["expenses"], expected)
                self.assertEqual(report["balance"], -expected)
                self.assertEqual(len(report["monthly"]), months)
                self.assertEqual(sum(item["expenses"] for item in report["monthly"]), expected)

    def test_period_report_edge_cases(self):
        client = self.authenticated_client("alice")
        self.add(client, date=(date.today() + timedelta(days=1)).isoformat())
        for query in ("period=decade", "period=month&date=nonsense", "period=month&date="):
            with self.subTest(query=query):
                self.assertEqual(client.get(f"/api/stats?{query}").status_code, 400)
        for day in ("0001-01-01", "9999-12-31", (date.today() + timedelta(days=1)).isoformat()):
            with self.subTest(day=day):
                response = client.get(f"/api/stats?period=year&date={day}")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.get_json()["expenses"], 0)
        self.assertEqual(self.client.get("/api/stats?period=year").status_code, 401)

    def test_period_report_ignores_missing_rates_outside_period(self):
        self.fake_rates(unavailable={"EUR"})
        client = self.authenticated_client("alice")
        self.add(client, date="2023-05-01", currency="EUR")
        self.add(client, date="2024-05-01", amount=10)
        self.add(client, date="2024-05-02", amount=10, currency="GBP")
        report = client.get("/api/stats?period=month&date=2024-05-01")
        self.assertEqual(report.status_code, 200)
        self.assertEqual(report.get_json()["expenses"], 30)
        self.assertEqual(report.get_json()["foreign_totals"], [
            {"type": "Expense", "currency": "GBP", "total": 10, "converted_total": 20}])
        # If the report really needs the missing rate, it should still show an error.
        self.assertEqual(client.get("/api/stats?period=month&date=2023-05-01").status_code, 503)
        self.assertEqual(client.get("/api/stats").status_code, 503)

    def test_fetched_rates_survive_a_later_failure(self):
        calls = self.fake_rates(unavailable={"GBP"})
        client = self.authenticated_client("alice")
        self.add(client, currency="GBP")
        self.add(client, currency="EUR")
        self.add(client, currency="EUR")
        for _ in range(3):
            self.assertEqual(client.get("/api/stats").status_code, 503)
        self.assertEqual(calls.count("EUR"), 1)

    def test_transaction_filters(self):
        client = self.authenticated_client("alice")
        other = self.authenticated_client("bob")
        self.add(client, date="2024-01-01", note="100% cotton", description="Shirt", category="Apparel")
        self.add(client, date="2024-02-01", note="one", description="Bus_pass", category="Transport", account="Cash")
        self.add(client, date="2024-03-01", type="income", note="two", description="Pay", category="Salary")
        self.add(other, note="bob-only", description="Shirt")
        for query, expected in (
            ("", ["Pay", "Bus_pass", "Shirt"]), ("type=income", ["Pay"]), ("type=expense", ["Bus_pass", "Shirt"]),
            ("category=Transport", ["Bus_pass"]), ("account=Cash", ["Bus_pass"]),
            ("from=2024-02-01", ["Pay", "Bus_pass"]), ("to=2024-02-01", ["Bus_pass", "Shirt"]),
            ("from=2024-02-01&to=2024-02-01", ["Bus_pass"]), ("q=SHIRT", ["Shirt"]), ("q=salary", ["Pay"]),
            ("q=%25", ["Shirt"]), ("q=_", ["Bus_pass"]), ("q=%5C", []), ("q=bob-only", []),
            ("q=%27%20OR%201%3D1--", []), ("type=&category=&q=%20", ["Pay", "Bus_pass", "Shirt"]),
            ("type=expense&limit=1&offset=1", ["Shirt"]),
        ):
            with self.subTest(query=query):
                items = self.items(client.get(f"/api/transactions?{query}"), "transactions")
                self.assertEqual([item["description"] for item in items], expected)
        for query in ("type=other", "from=nope", "to=2024-13-01", "from=2024-02-02&to=2024-02-01",
                      "offset=99999999999999999999", "limit=x"):
            with self.subTest(query=query):
                self.assertEqual(client.get(f"/api/transactions?{query}").status_code, 400)

    def test_xlsx_export_survives_control_characters(self):
        client = self.authenticated_client("alice")
        self.add(client, note="before\x0bafter")
        response = client.get("/api/export?format=xlsx")
        self.assertEqual(response.status_code, 200)
        rows = list(load_workbook(io.BytesIO(response.data)).active.iter_rows(values_only=True))
        self.assertEqual(rows[1][4], "beforeafter")
        self.assertEqual(rows[1][9], 25.5)


if __name__ == "__main__":
    unittest.main()