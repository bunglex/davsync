import hashlib
from unittest import TestCase
from unittest.mock import Mock, patch

from davsync.carddav import write_intent


class TestAccountTransactionLock(TestCase):
        def exercise_release(self, callback_name):
                db = Mock()
                db.sql.return_value = [(1,)]

                callbacks = []
                other = (
                        "after_rollback"
                        if callback_name == "after_commit"
                        else "after_commit"
                )

                getattr(db, callback_name).add.side_effect = callbacks.append

                frappe = Mock()
                frappe.db = db
                frappe.local.site = "test-site"

                with patch.object(write_intent, "frappe", frappe):
                        write_intent.acquire_account_lock_for_transaction(
                                "ACCOUNT"
                        )

                        self.assertEqual(len(callbacks), 1)
                        getattr(db, other).add.assert_called_once_with(callbacks[0])

                        # Simulate Frappe executing the callback
                        # while its transaction context is active.
                        callbacks[0]()

                key = hashlib.sha256(
                        b"test-site:ACCOUNT"
                ).hexdigest()

                self.assertEqual(
                        db.sql.call_args_list[0].args,
                        ("SELECT GET_LOCK(%s, %s)", (key, 30)),
                )
                self.assertEqual(
                        db.sql.call_args_list[1].args,
                        ("SELECT RELEASE_LOCK(%s)", (key,)),
                )

        def test_releases_after_commit(self):
                self.exercise_release("after_commit")

        def test_releases_after_rollback(self):
                self.exercise_release("after_rollback")
