from unittest import TestCase
from unittest.mock import Mock, patch

from davsync.carddav import push, vcard
from davsync.carddav.client import CardDAVError, PreconditionFailed

HREF = "/contacts/ActualUID.vcf"
LOCATION = "/contacts/ActualUID.EML"
ETAG = '"original"'
NEW_ETAG = '"updated"'

REMOTE = (
    "BEGIN:VCARD\n"
    "VERSION:4.0\n"
    "UID:ActualUID\n"
    "FN:Test Contact\n"
    "END:VCARD\n"
)


UPDATED = REMOTE.replace("Test Contact", "Updated Contact")


class TestProtectedUpdate(TestCase):
    def setUp(self):
        self.client = Mock()
        self.doc = Mock()
        self.doc.name = "test-contact"
        self.doc.address = None
        self.doc.carddav_uid = "ActualUID"
        self.doc.carddav_href = HREF
        self.doc.carddav_etag = ETAG
        self.doc.carddav_raw = REMOTE

        self.client.read_update_target.return_value = HREF, ETAG, REMOTE
        self.client.put_card.return_value = LOCATION, ""
        self.client.reconcile_card.return_value = (
            HREF, NEW_ETAG, UPDATED
        )

        for name in (
            "write_intent", "store", "now_datetime", "create_card",
            "card_from_contact", "same_card"
        ):
            patcher = patch.object(push, name)
            setattr(self, name, patcher.start())
            self.addCleanup(patcher.stop)

        self.write_intent.pending_update.return_value = None
        self.same_card.return_value = False
        self.card_from_contact.return_value = vcard.Card(
            uid="ActualUID", fn="Updated Contact"
        )

    def update(self):
        return push.write_card(
            self.client, "account", self.doc,
            "https://example.test/contacts/"
        )

    def test_successful_update(self):
        self.assertEqual(self.update(), "updated")
        self.client.read_update_target.assert_called_once_with(HREF, "ActualUID", ETAG)
        self.client.put_card.assert_called_once()
        self.assertEqual(
            self.client.put_card.call_args.args[2], ETAG
        )
        self.client.reconcile_card.assert_called_once_with(
            LOCATION
        )
        values = self.store.call_args.args[1]
        self.assertEqual(values["carddav_uid"], "ActualUID")
        self.assertEqual(values["carddav_href"], HREF)
        self.assertEqual(values["carddav_etag"], NEW_ETAG)
        self.assertEqual(
            values["carddav_raw"], vcard.parse(UPDATED).raw
        )
        self.create_card.assert_not_called()

    def test_stale_etag_merges_using_verified_version(self):
        self.client.read_update_target.return_value = HREF, '"changed"', REMOTE
        with patch.object(push, "take_remote_only") as merge:
            self.assertEqual(self.update(), "updated")
        merge.assert_called_once()
        self.client.put_card.assert_called_once()
        self.assertEqual(
            self.client.put_card.call_args.args[2], '"changed"'
        )
        self.store.assert_called_once()

    def test_wrong_uid_blocks_write(self):
        self.client.read_update_target.return_value = (
            HREF, ETAG, REMOTE.replace("ActualUID", "OtherUID")
        )
        with self.assertRaises(CardDAVError):
            self.update()
        self.client.put_card.assert_not_called()

    def test_put_conflict_not_retried(self):
        self.client.put_card.side_effect = PreconditionFailed(
            "Concurrent modification"
        )
        with self.assertRaises(PreconditionFailed):
            self.update()
        self.client.put_card.assert_called_once()
        self.client.reconcile_card.assert_not_called()
        self.store.assert_not_called()
        self.create_card.assert_not_called()

    def test_wrong_uid_after_update(self):
        self.client.reconcile_card.return_value = (
            HREF, NEW_ETAG,
            REMOTE.replace("ActualUID", "OtherUID")
        )
        with self.assertRaises(CardDAVError):
            self.update()
        self.store.assert_not_called()
        self.create_card.assert_not_called()

    def test_failed_reconciliation(self):
        self.client.reconcile_card.side_effect = CardDAVError(
            "Readback failed"
        )
        with self.assertRaises(CardDAVError):
            self.update()
        self.client.put_card.assert_called_once()
        self.store.assert_not_called()
        self.create_card.assert_not_called()
