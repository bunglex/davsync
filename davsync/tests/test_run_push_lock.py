from contextlib import contextmanager
from unittest import TestCase
from unittest.mock import Mock, patch

from davsync.carddav import push


class TestRunPushLock(TestCase):
        def setUp(self):
                self.frappe = Mock()
                self.active = []

                patches = {
                        "frappe": patch.object(push, "frappe", self.frappe),
                        "account_for": patch.object(push, "account_for"),
                        "push_contact": patch.object(push, "push_contact"),
                        "log_failure": patch.object(push, "log_failure"),
                        "account_operation": patch.object(
                                push.write_intent,
                                "account_operation",
                                side_effect=self.lock,
                        ),
                }

                for name, patcher in patches.items():
                        setattr(self, name, patcher.start())
                        self.addCleanup(patcher.stop)

                self.account_for.return_value = "ACCOUNT"
                self.frappe.cache.get_value.return_value = False

                self.push_contact.side_effect = self.assert_locked

        @contextmanager
        def lock(self, account):
                self.active.append(account)
                try:
                        yield
                finally:
                        self.active.pop()

        def assert_locked(self, account, contact):
                self.assertEqual(self.active, ["ACCOUNT"])
                self.assertEqual(account, "ACCOUNT")

        def test_push_runs_inside_account_lock(self):
                self.account_for.side_effect = ["ACCOUNT", "ACCOUNT"]

                push.run_push("CONTACT")

                self.account_operation.assert_called_once_with("ACCOUNT")
                self.push_contact.assert_called_once_with(
                        "ACCOUNT", "CONTACT"
                )

        def test_dirty_contact_retries_inside_lock(self):
                self.account_for.side_effect = [
                        "ACCOUNT", "ACCOUNT",
                        "ACCOUNT", "ACCOUNT",
                ]
                self.frappe.cache.get_value.side_effect = [True, False]

                push.run_push("CONTACT")

                self.assertEqual(self.push_contact.call_count, 2)
                self.assertEqual(self.account_operation.call_count, 2)

        def test_changed_account_blocks_push(self):
                self.account_for.side_effect = ["ACCOUNT", "OTHER"]

                push.run_push("CONTACT")

                self.push_contact.assert_not_called()
                self.log_failure.assert_called_once()
                self.frappe.db.rollback.assert_called_once()

        def test_push_failure_rolls_back(self):
                self.account_for.side_effect = ["ACCOUNT", "ACCOUNT"]
                self.push_contact.side_effect = RuntimeError("Test failure")

                push.run_push("CONTACT")

                self.frappe.db.rollback.assert_called_once()
                self.log_failure.assert_called_once()

        def test_unlinked_contact_commits_without_account_lock(self):
                self.account_for.return_value = None

                push.run_push("CONTACT")

                self.frappe.db.commit.assert_called_once()
                self.account_operation.assert_not_called()
                self.push_contact.assert_not_called()
