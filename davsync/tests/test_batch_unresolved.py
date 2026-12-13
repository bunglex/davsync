from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from davsync.carddav import push
from davsync.carddav.client import CardDAVError


class TestBatchUnresolved(TestCase):

    def setUp(self):
        self.frappe = Mock()
        self.client = Mock()
        self.settings = SimpleNamespace(owner_user="owner")

        patches = {
            "frappe": patch.object(push, "frappe", self.frappe),
            "can_push": patch.object(
                push, "can_push", return_value=self.settings
            ),
            "CardDAVClient": patch.object(
                push, "CardDAVClient", return_value=self.client
            ),
            "push_contact": patch.object(push, "push_contact"),
            "log_failure": patch.object(push, "log_failure"),
            "has_unresolved": patch.object(
                push.write_intent,
                "has_unresolved",
                return_value=True,
            ),
        }

        for name, patcher in patches.items():
            setattr(self, name, patcher.start())
            self.addCleanup(patcher.stop)

        self.push_contact.side_effect = RuntimeError(
            "Remote creation outcome uncertain"
        )

    def test_pending_push_stops_after_unresolved_creation(self):
        with patch.object(
            push,
            "pending_contacts",
            return_value=["CONTACT-1", "CONTACT-2"],
        ):
            with self.assertRaises(CardDAVError):
                push._push_pending("ACCOUNT")

        self.assertEqual(self.push_contact.call_count, 1)
        self.assertEqual(
            self.push_contact.call_args.args[1],
            "CONTACT-1",
        )
        self.log_failure.assert_called_once()
        self.has_unresolved.assert_called_once_with("ACCOUNT")

    def test_push_all_stops_after_unresolved_creation(self):
        self.frappe.get_all.return_value = [
            SimpleNamespace(
                name="CONTACT-1",
                exclude_from_address_book=0,
                carddav_href="/one.vcf",
            ),
            SimpleNamespace(
                name="CONTACT-2",
                exclude_from_address_book=0,
                carddav_href="/two.vcf",
            ),
        ]

        with self.assertRaises(CardDAVError):
            push._run_push_all("ACCOUNT")

        self.assertEqual(self.push_contact.call_count, 1)
        self.assertEqual(
            self.push_contact.call_args.args[1],
            "CONTACT-1",
        )
        self.log_failure.assert_called_once()
        self.has_unresolved.assert_called_once_with("ACCOUNT")
        self.frappe.db.set_value.assert_not_called()
