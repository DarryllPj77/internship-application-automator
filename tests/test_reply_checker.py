import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta
from email.utils import format_datetime
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from streamlit.testing.v1 import AppTest
from core import Company, CompanyStore, SUBJECT
from delivery_reports import utcnow
from reply_checker import check_company_replies, load_replies, reply_matches


def sent_message():
    return {"message_id": "abc1", "thread_id": "thread1", "sender": "Applicant <sender@example.com>",
            "date": format_datetime(utcnow() - timedelta(days=1))}


def incoming(**changes):
    values = {"Thread ID": "thread1", "Subject": "Re: " + SUBJECT,
              "From": "Recruiter <new.recruiter@company.example>", "To": "sender@example.com",
              "Date": format_datetime(utcnow())}
    values.update(changes)
    return "\n".join(f"{key}: {value}" for key, value in values.items()) + "\n\nPrivate reply body must not be stored."


def fake_client(*, text=None, sent=None):
    async def read_tool(name, arguments):
        if name == "search_emails":
            return "ID: def2\n"
        return text or incoming()
    connection = SimpleNamespace(read_tool=AsyncMock(side_effect=read_tool),
                                 find_sent=AsyncMock(return_value=[sent or sent_message()]))
    @asynccontextmanager
    async def connect():
        yield connection
    return SimpleNamespace(connect=connect), connection


class ReplyCheckerTests(unittest.TestCase):
    def test_select_all_sent_and_clear_work_beyond_twenty_five_without_checking_automatically(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            store = CompanyStore(root / "companies.json")
            sent = [Company(company_name=f"Sent {i}", hr_email=f"hr{i}@example.com", status="sent") for i in range(30)]
            others = [Company(company_name=status, hr_email=f"{status}@example.com", status=status)
                      for status in ("pending", "drafted", "failed")]
            others.append(Company(company_name="Unresolved", hr_email="review@example.com", status="sent", needs_review=True))
            store._write(sent + others)
            original = store.path.read_bytes()
            client, connection = fake_client()
            connection.find_sent.return_value = []
            script = ("import asyncio\nfrom pathlib import Path\nfrom core import CompanyStore\n"
                      "from reply_checker_ui import render_reply_checker\n"
                      f"root=Path({str(root)!r})\nstore=CompanyStore(root/'companies.json')\n"
                      "render_reply_checker(root, store, store.load(), asyncio.run)")
            with patch("reply_checker_ui.GmailMCPClient", return_value=client):
                app = AppTest.from_string(script, default_timeout=30).run()
                app.multiselect[0].set_value([others[1].id]).run()
                next(b for b in app.button if b.key == "reply_select_all_sent").click().run()
                self.assertEqual(app.multiselect[0].value, [company.id for company in sent])
                connection.find_sent.assert_not_awaited()
                next(b for b in app.button if b.key == "reply_clear_selection").click().run()
                self.assertEqual(app.multiselect[0].value, [])
                next(b for b in app.button if b.key == "reply_select_all_sent").click().run()
                next(b for b in app.button if b.label == "Check company replies").click().run()
                self.assertFalse(app.exception)
                self.assertEqual(connection.find_sent.await_count, 30)
                self.assertEqual(len(app.dataframe[0].value), 30)
                self.assertEqual(store.path.read_bytes(), original)

    def test_thread_date_sender_recipient_and_subject_are_verified(self):
        sent = sent_message()
        self.assertTrue(reply_matches(incoming(), sent))  # Different recruiter address is allowed.
        for headers in ({"Thread ID": "unrelated"}, {"From": "sender@example.com"},
                        {"From": "mailer-daemon@googlemail.com"}, {"From": "postmaster@company.example"},
                        {"To": "someone-else@example.com"}, {"Subject": "Different conversation"},
                        {"Date": format_datetime(utcnow() - timedelta(days=2))}, {"Date": "unknown"}):
            self.assertFalse(reply_matches(incoming(**headers), sent), headers)

    def test_reply_is_saved_idempotently_without_changing_queue_or_storing_body(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            store = CompanyStore(root / "companies.json")
            company = Company(company_name="Acme", hr_email="hr@company.example", status="sent")
            store._write([company])
            original = store.path.read_bytes()
            client, connection = fake_client()
            path = root / ".local" / "company-replies.json"
            result = asyncio.run(check_company_replies(store, client, [company], utcnow().date(), path))
            self.assertEqual(result["new_replies"], 1)
            self.assertEqual(store.path.read_bytes(), original)
            self.assertNotIn("Private reply body", path.read_text())
            state = load_replies(path)
            self.assertEqual(state["latest_checks"][0]["reply_count"], 1)
            self.assertEqual(state["replies"]["def2"]["company_id"], company.id)
            again = asyncio.run(check_company_replies(store, client, [company], utcnow().date(), path))
            self.assertEqual(again["new_replies"], 0)
            self.assertEqual(len(load_replies(path)["replies"]), 1)
            self.assertTrue(all(call.args[0] in ("search_emails", "read_email") for call in connection.read_tool.call_args_list))
            query = next(call.args[1]["query"] for call in connection.read_tool.call_args_list if call.args[0] == "search_emails")
            self.assertIn("-in:sent", query)
            self.assertIn("-from:mailer-daemon", query)

    def test_ambiguous_shared_contact_reply_is_not_assigned_to_two_companies(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            store = CompanyStore(root / "companies.json")
            companies = [Company(company_name=name, hr_email="shared@company.example", status="sent") for name in ("One", "Two")]
            store._write(companies)
            client, _ = fake_client()
            path = root / "replies.json"
            result = asyncio.run(check_company_replies(store, client, companies, utcnow().date(), path))
            self.assertEqual(result["ambiguous"], 1)
            self.assertFalse(load_replies(path)["replies"])
            self.assertTrue(all("Ambiguous shared thread" in row["result"] for row in load_replies(path)["latest_checks"]))

    def test_errors_do_not_overwrite_saved_history_or_queue(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            store = CompanyStore(root / "companies.json")
            company = Company(company_name="Acme", hr_email="hr@example.com", status="sent")
            store._write([company])
            path = root / "replies.json"
            path.write_text(json.dumps({"checks": {}, "replies": {}}))
            original = path.read_bytes()
            client, connection = fake_client()
            connection.read_tool.side_effect = RuntimeError("offline")
            with self.assertRaises(RuntimeError):
                asyncio.run(check_company_replies(store, client, [company], utcnow().date(), path))
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(store.load(), [company])

    def test_no_sent_match_does_not_claim_no_reply_and_incomplete_search_is_explicit(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            store = CompanyStore(root / "companies.json")
            company = Company(company_name="Acme", hr_email="hr@example.com", status="drafted")
            store._write([company])
            client, connection = fake_client()
            connection.find_sent.return_value = []
            path = root / "replies.json"
            asyncio.run(check_company_replies(store, client, [company], utcnow().date(), path))
            self.assertEqual(load_replies(path)["latest_checks"][0]["result"], "No matching Sent application found")
            connection.find_sent.return_value = [sent_message()]
            with patch("reply_checker.selected_notice_ids", new_callable=AsyncMock, return_value=([], True)):
                asyncio.run(check_company_replies(store, client, [company], utcnow().date(), path))
            self.assertIn("Incomplete", load_replies(path)["latest_checks"][0]["result"])

    def test_ui_checks_only_when_clicked_and_exposes_saved_reply_link(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            store = CompanyStore(root / "companies.json")
            company = Company(company_name="Acme", hr_email="hr@example.com", status="sent")
            store._write([company])
            client, connection = fake_client()
            script = ("import asyncio\nfrom pathlib import Path\nfrom core import CompanyStore\n"
                      "from reply_checker_ui import render_reply_checker\n"
                      f"root=Path({str(root)!r})\nstore=CompanyStore(root/'companies.json')\n"
                      "render_reply_checker(root, store, store.load(), asyncio.run)")
            with patch("reply_checker_ui.GmailMCPClient", return_value=client):
                app = AppTest.from_string(script, default_timeout=30).run()
                connection.find_sent.assert_not_awaited()
                app.multiselect[0].set_value([company.id]).run()
                next(b for b in app.button if b.label == "Check company replies").click().run()
                self.assertFalse(app.exception)
                self.assertEqual(app.dataframe[0].value.iloc[0]["Replies found"], 1)
                app.selectbox[0].select("Saved replies").run()
                self.assertTrue(app.dataframe[0].value.iloc[0]["Gmail reply"].endswith("/def2"))

