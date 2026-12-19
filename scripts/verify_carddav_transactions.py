"""Live MariaDB regression test; no remote DAV requests."""

import os
import uuid
from contextlib import contextmanager

import frappe

from davsync.carddav import write_intent
from davsync.carddav.client import CardDAVError

SITE = "davsync-test.local"
ACCOUNT = "DAVSync End-to-End Test"


def isolation():
    return frappe.db.sql(
        "SELECT @@SESSION.tx_isolation"
    )[0][0]


@contextmanager
def read_only_transaction(db):
    if hasattr(db, "read_only"):
        with db.read_only():
            yield
    else:
        db.rollback()
        db.begin(read_only=True)
        try:
            yield
        finally:
            db.rollback()


def verify():
    db = frappe.db
    original = isolation()

    assert not write_intent.has_unresolved(ACCOUNT)

    # The update hold must outlive the caller even if the metadata save rolls back.
    contact = "DAVSync UPDATE TEST " + uuid.uuid4().hex
    digest = "a" * 64
    try:
        db.rollback()
        try:
            with write_intent.account_operation(ACCOUNT):
                write_intent.reserve_update(
                    ACCOUNT, contact, "A" * 200, "/test.vcf", "/linked.vcf", '"v1"', digest
                )
                assert write_intent.pending_update(contact).proposal_hash == digest
                write_intent.finish_update(contact, digest)
                raise RuntimeError("rollback")
        except RuntimeError as exc:
            assert str(exc) == "rollback"
        assert write_intent.has_unresolved(ACCOUNT)
        assert write_intent.pending_update(contact).remote_uid == "A" * 200
        write_intent.finish_update(contact, digest)
        db.commit()
        assert not write_intent.has_unresolved(ACCOUNT)
        print("PASS: durable update hold, rollback and completion")
    finally:
        db.rollback()
        write_intent.finish_update(contact, digest)
        db.commit()

    for fail in (False, True):
        db.rollback()

        contact = "DAVSync TX TEST " + uuid.uuid4().hex[:8]
        name = write_intent.intent_name(contact)

        try:
            try:
                with write_intent.account_operation(ACCOUNT):
                    assert isolation() == "READ-COMMITTED"

                    db.commit()
                    assert isolation() == "READ-COMMITTED"

                    db.rollback()
                    assert isolation() == "READ-COMMITTED"

                    write_intent.reserve(
                        ACCOUNT, contact,
                        str(uuid.uuid4()), "/test.vcf"
                    )

                    write_intent.record_location(
                        name, "/test.EML"
                    )

                    write_intent.complete(name)

                    assert db.get_value(
                        "CardDAV Write Intent", name, "status"
                    ) == "Reconciled"

                    if fail:
                        raise RuntimeError("Intentional rollback")

            except RuntimeError as exc:
                if not fail or str(exc) != "Intentional rollback":
                    raise

            assert isolation() == original

            with write_intent.independent_database() as conn:
                status = conn.sql("""
                    SELECT status FROM `tabCardDAV Write Intent`
                    WHERE name = %s
                """, (name,))[0][0]

            assert status == ("Pending" if fail else "Reconciled")
            print("PASS:", "rollback" if fail else "commit")

        finally:
            db.rollback()
            with write_intent.independent_database() as conn:
                conn.sql("""
                    DELETE FROM `tabCardDAV Write Intent`
                    WHERE name = %s AND contact_name = %s
                """, (name, contact))

    db.after_commit.add(lambda: None)

    try:
        with write_intent.account_operation(ACCOUNT):
            raise AssertionError("Unsafe transaction accepted")
    except CardDAVError as exc:
        assert "clean transaction" in str(exc)
        assert len(db.after_commit) == 1
        print("PASS: callback guard")

    db.rollback()

    with read_only_transaction(db):
        try:
            with write_intent.account_operation(ACCOUNT):
                raise AssertionError("Read-only transaction accepted")
        except CardDAVError as exc:
            assert "clean transaction" in str(exc)
            print("PASS: read-only guard")

    assert isolation() == original
    assert not write_intent.has_unresolved(ACCOUNT)

    print("ALL LIVE TRANSACTION REGRESSION TESTS PASSED")


if __name__ == "__main__":
    os.chdir(os.path.expanduser("~/frappe-bench/sites"))
    frappe.init(site=SITE)
    frappe.connect()

    try:
        assert frappe.local.site == SITE
        assert not frappe.db.get_value(
            "CardDAV Account", ACCOUNT, "enabled"
        )
        verify()
    finally:
        frappe.db.rollback()
        frappe.destroy()
