from hashlib import sha256
from threading import BoundedSemaphore
from typing import Never

import pytest
from imapclient.exceptions import LoginError
from sqlalchemy.orm.exc import ObjectDeletedError

from inbox.exceptions import GmailDisabledError
from inbox.mailsync.backends.base import MailsyncDone
from inbox.mailsync.backends.gmail import GmailFolderSyncEngine
from inbox.mailsync.backends.imap.generic import (
    MAX_UIDINVALID_RESYNCS,
    FolderSyncEngine,
    UidInvalid,
)
from inbox.models import Folder, Message
from inbox.models.backends.imap import (
    ImapFolderInfo,
    ImapFolderSyncStatus,
    ImapUid,
)
from tests.imap.data import uid_data, uids


def create_folder_with_syncstatus(account, name, canonical_name, db_session):
    folder = Folder.find_or_create(db_session, account, name, canonical_name)
    folder.imapsyncstatus = ImapFolderSyncStatus(account=account)
    db_session.commit()
    return folder


@pytest.fixture
def inbox_folder(db, generic_account):
    return create_folder_with_syncstatus(
        generic_account, "Inbox", "inbox", db.session
    )


@pytest.fixture
def generic_trash_folder(db, generic_account):
    return create_folder_with_syncstatus(
        generic_account, "/Trash", "trash", db.session
    )


@pytest.fixture
def all_mail_folder(db, default_account):
    return create_folder_with_syncstatus(
        default_account, "[Gmail]/All Mail", "all", db.session
    )


@pytest.fixture
def trash_folder(db, default_account):
    return create_folder_with_syncstatus(
        default_account, "[Gmail]/Trash", "trash", db.session
    )


def test_initial_sync(
    db, generic_account, inbox_folder, mock_imapclient
) -> None:
    # We should really be using hypothesis.given() to generate lots of
    # different uid sets, but it's not trivial to ensure that no state is
    # carried over between runs. This will have to suffice for now as a way to
    # at least establish coverage.
    uid_dict = uids.example()
    mock_imapclient.add_folder_data(inbox_folder.name, uid_dict)

    folder_sync_engine = FolderSyncEngine(
        generic_account.id,
        generic_account.namespace.id,
        inbox_folder.name,
        generic_account.email_address,
        "custom",
        BoundedSemaphore(1),
    )
    folder_sync_engine.initial_sync()

    saved_uids = db.session.query(ImapUid).filter(
        ImapUid.folder_id == inbox_folder.id
    )
    assert {u.msg_uid for u in saved_uids} == set(uid_dict)

    saved_message_hashes = {u.message.data_sha256 for u in saved_uids}
    assert saved_message_hashes == {
        sha256(v[b"BODY[]"]).hexdigest() for v in uid_dict.values()
    }


def test_new_uids_synced_when_polling(
    db, generic_account, inbox_folder, mock_imapclient
) -> None:
    uid_dict = uids.example()
    mock_imapclient.add_folder_data(inbox_folder.name, uid_dict)
    inbox_folder.imapfolderinfo = ImapFolderInfo(
        account=generic_account, uidvalidity=1, uidnext=1
    )
    db.session.commit()
    folder_sync_engine = FolderSyncEngine(
        generic_account.id,
        generic_account.namespace.id,
        inbox_folder.name,
        generic_account.email_address,
        "custom",
        BoundedSemaphore(1),
    )
    # Don't sleep at the end of poll_impl before returning.
    folder_sync_engine.poll_frequency = 0
    folder_sync_engine.poll_impl()

    saved_uids = db.session.query(ImapUid).filter(
        ImapUid.folder_id == inbox_folder.id
    )
    assert {u.msg_uid for u in saved_uids} == set(uid_dict)


def test_condstore_flags_refresh(
    db, default_account, all_mail_folder, mock_imapclient, monkeypatch
) -> None:
    monkeypatch.setattr(
        "inbox.mailsync.backends.imap.generic.CONDSTORE_FLAGS_REFRESH_BATCH_SIZE",
        10,
    )
    uid_dict = uids.example()
    mock_imapclient.add_folder_data(all_mail_folder.name, uid_dict)
    mock_imapclient.capabilities = lambda: [b"CONDSTORE"]

    folder_sync_engine = FolderSyncEngine(
        default_account.id,
        default_account.namespace.id,
        all_mail_folder.name,
        default_account.email_address,
        "gmail",
        BoundedSemaphore(1),
    )
    folder_sync_engine.initial_sync()

    # Change the labels provided by the mock IMAP server
    for k, v in mock_imapclient._data[all_mail_folder.name].items():
        v[b"X-GM-LABELS"] = (b"newlabel",)
        v[b"MODSEQ"] = (k,)

    with folder_sync_engine.conn_pool.get() as crispin_client:
        assert crispin_client.condstore_supported()

    folder_sync_engine.highestmodseq = 0
    # Don't sleep at the end of poll_impl before returning.
    folder_sync_engine.poll_frequency = 0
    folder_sync_engine.poll_impl()
    imapuids = (
        db.session.query(ImapUid).filter_by(folder_id=all_mail_folder.id).all()
    )
    for imapuid in imapuids:
        assert "newlabel" in [l.name for l in imapuid.labels]

    assert (
        folder_sync_engine.highestmodseq
        == mock_imapclient.folder_status(
            all_mail_folder.name, ["HIGHESTMODSEQ"]
        )[b"HIGHESTMODSEQ"]
    )


def test_generic_flags_refresh_expunges_transient_uids(
    db, generic_account, inbox_folder, mock_imapclient, monkeypatch
) -> None:
    # Check that we delete UIDs which are synced but quickly deleted, so never
    # show up in flags refresh.
    uid_dict = uids.example()
    mock_imapclient.add_folder_data(inbox_folder.name, uid_dict)
    inbox_folder.imapfolderinfo = ImapFolderInfo(
        account=generic_account, uidvalidity=1, uidnext=1
    )
    db.session.commit()
    folder_sync_engine = FolderSyncEngine(
        generic_account.id,
        generic_account.namespace.id,
        inbox_folder.name,
        generic_account.email_address,
        "custom",
        BoundedSemaphore(1),
    )
    folder_sync_engine.initial_sync()
    # Don't sleep at the end of poll_impl before returning.
    folder_sync_engine.poll_frequency = 0
    folder_sync_engine.poll_impl()
    msg = (
        db.session.query(Message)
        .filter_by(namespace_id=generic_account.namespace.id)
        .first()
    )
    transient_uid = ImapUid(
        folder=inbox_folder,
        account=generic_account,
        message=msg,
        msg_uid=max(uid_dict) + 1,
    )
    db.session.add(transient_uid)
    db.session.commit()
    folder_sync_engine.last_slow_refresh = None
    folder_sync_engine.poll_impl()
    with pytest.raises(ObjectDeletedError):
        transient_uid.id  # noqa: B018


def test_handle_uidinvalid(
    db, generic_account, inbox_folder, mock_imapclient
) -> None:
    uid_dict = uids.example()
    mock_imapclient.add_folder_data(inbox_folder.name, uid_dict)
    inbox_folder.imapfolderinfo = ImapFolderInfo(
        account=generic_account, uidvalidity=1, uidnext=1
    )
    db.session.commit()
    folder_sync_engine = FolderSyncEngine(
        generic_account.id,
        generic_account.namespace.id,
        inbox_folder.name,
        generic_account.email_address,
        "custom",
        BoundedSemaphore(1),
    )
    folder_sync_engine.initial_sync()
    mock_imapclient.uidvalidity = 2
    with pytest.raises(UidInvalid):
        folder_sync_engine.poll_impl()

    new_state = folder_sync_engine.resync_uids()

    assert new_state == "initial"
    assert (
        db.session.query(ImapUid)
        .filter(ImapUid.folder_id == inbox_folder.id)
        .all()
        == []
    )


def test_handle_uidinvalid_loops(
    db, generic_account, inbox_folder, mock_imapclient, monkeypatch
) -> None:
    import inbox.mailsync.backends.imap.generic as generic_import

    mock_imapclient.uidvalidity = 1

    # We're using a list here because of weird monkeypatching shenanigans.
    uidinvalid_count = []

    def fake_poll_function(self):
        uidinvalid_count.append(1)
        raise UidInvalid

    monkeypatch.setattr(
        "inbox.mailsync.backends.imap.generic.FolderSyncEngine.poll",
        fake_poll_function,
    )

    uid_dict = uids.example()
    mock_imapclient.add_folder_data(inbox_folder.name, uid_dict)
    inbox_folder.imapfolderinfo = ImapFolderInfo(
        account=generic_account, uidvalidity=1, uidnext=1
    )
    db.session.commit()
    folder_sync_engine = generic_import.FolderSyncEngine(
        generic_account.id,
        generic_account.namespace.id,
        inbox_folder.name,
        generic_account.email_address,
        "custom",
        BoundedSemaphore(1),
    )

    folder_sync_engine.state = "poll"

    db.session.expunge(inbox_folder.imapsyncstatus)

    with pytest.raises(MailsyncDone):
        folder_sync_engine._run()

    assert len(uidinvalid_count) == MAX_UIDINVALID_RESYNCS + 1


def test_folder_sync_engine_stops_when_gmail_is_disabled(
    db, default_account, all_mail_folder, monkeypatch
) -> None:
    def raise_gmail_disabled(self) -> Never:
        raise GmailDisabledError(LoginError("Lookup failed 1234-test"))

    def fail_on_retry(*args, **kwargs) -> Never:
        pytest.fail("The engine retried the Gmail error instead of stopping.")

    monkeypatch.setattr(
        "inbox.mailsync.backends.imap.generic.FolderSyncEngine.poll",
        raise_gmail_disabled,
    )
    # The retry loop sleeps only after a failed attempt.
    monkeypatch.setattr("inbox.interruptible_threading.sleep", fail_on_retry)

    # The engine loads its state from the database when it starts.
    all_mail_folder.imapsyncstatus.state = "poll"
    db.session.commit()

    folder_sync_engine = GmailFolderSyncEngine(
        default_account.id,
        default_account.namespace.id,
        all_mail_folder.name,
        default_account.email_address,
        "gmail",
        BoundedSemaphore(1),
    )

    with pytest.raises(MailsyncDone):
        folder_sync_engine._run()

    db.session.refresh(default_account)
    assert default_account.sync_should_run is False
    assert default_account.sync_state == "invalid"
    assert (
        default_account._sync_status["sync_disabled_reason"] == "imap disabled"
    )
    assert (
        default_account._sync_status["sync_error"]["message"]
        == "Lookup failed 1234-test"
    )
    assert (
        default_account._sync_status["sync_error"]["exception"]
        == "inbox.exceptions.GmailDisabledError: Lookup failed 1234-test\n"
    )


def raise_imap_error(self) -> Never:
    from imaplib import IMAP4

    raise IMAP4.error("Unexpected IDLE response")


@pytest.mark.usefixtures("blockstore_backend")
@pytest.mark.parametrize("blockstore_backend", ["disk", "s3"], indirect=True)
def test_gmail_initial_sync(
    db, default_account, all_mail_folder, mock_imapclient
) -> None:
    uid_dict = uids.example()
    mock_imapclient.add_folder_data(all_mail_folder.name, uid_dict)
    mock_imapclient.list_folders = lambda: [
        ((b"\\All", b"\\HasNoChildren"), b"/", "[Gmail]/All Mail")
    ]
    mock_imapclient.idle = lambda: None
    mock_imapclient.idle_check = raise_imap_error

    folder_sync_engine = GmailFolderSyncEngine(
        default_account.id,
        default_account.namespace.id,
        all_mail_folder.name,
        default_account.email_address,
        "gmail",
        BoundedSemaphore(1),
    )
    folder_sync_engine.initial_sync()

    saved_uids = db.session.query(ImapUid).filter(
        ImapUid.folder_id == all_mail_folder.id
    )
    assert {u.msg_uid for u in saved_uids} == set(uid_dict)


@pytest.mark.skipif(True, reason="Need to investigate")
def test_gmail_message_deduplication(
    db, default_account, all_mail_folder, trash_folder, mock_imapclient
) -> None:
    uid = 22
    uid_values = uid_data.example()

    mock_imapclient.list_folders = lambda: [
        ((b"\\All", b"\\HasNoChildren"), b"/", "[Gmail]/All Mail"),
        ((b"\\Trash", b"\\HasNoChildren"), b"/", "[Gmail]/Trash"),
    ]
    mock_imapclient.idle = lambda: None
    mock_imapclient.add_folder_data(all_mail_folder.name, {uid: uid_values})
    mock_imapclient.add_folder_data(trash_folder.name, {uid: uid_values})
    mock_imapclient.idle_check = raise_imap_error

    all_folder_sync_engine = GmailFolderSyncEngine(
        default_account.id,
        default_account.namespace.id,
        all_mail_folder.name,
        default_account.email_address,
        "gmail",
        BoundedSemaphore(1),
    )
    all_folder_sync_engine.initial_sync()

    trash_folder_sync_engine = GmailFolderSyncEngine(
        default_account.id,
        default_account.namespace.id,
        trash_folder.name,
        default_account.email_address,
        "gmail",
        BoundedSemaphore(1),
    )
    trash_folder_sync_engine.initial_sync()

    # Check that we have two uids, but just one message.
    assert [(uid,)] == db.session.query(ImapUid.msg_uid).filter(
        ImapUid.folder_id == all_mail_folder.id
    ).all()

    assert [(uid,)] == db.session.query(ImapUid.msg_uid).filter(
        ImapUid.folder_id == trash_folder.id
    ).all()

    assert (
        db.session.query(Message)
        .filter(
            Message.namespace_id == default_account.namespace.id,
            Message.g_msgid == uid_values[b"X-GM-MSGID"],
        )
        .count()
        == 1
    )


def test_imap_message_deduplication(
    db, generic_account, inbox_folder, generic_trash_folder, mock_imapclient
) -> None:
    uid = 22
    uid_values = uid_data.example()

    mock_imapclient.list_folders = lambda: [
        ((b"\\All", b"\\HasNoChildren"), b"/", "/Inbox"),
        ((b"\\Trash", b"\\HasNoChildren"), b"/", "/Trash"),
    ]
    mock_imapclient.idle = lambda: None
    mock_imapclient.add_folder_data(inbox_folder.name, {uid: uid_values})
    mock_imapclient.add_folder_data(
        generic_trash_folder.name, {uid: uid_values}
    )

    folder_sync_engine = FolderSyncEngine(
        generic_account.id,
        generic_account.namespace.id,
        inbox_folder.name,
        generic_account.email_address,
        "custom",
        BoundedSemaphore(1),
    )
    folder_sync_engine.initial_sync()

    trash_folder_sync_engine = FolderSyncEngine(
        generic_account.id,
        generic_account.namespace.id,
        generic_trash_folder.name,
        generic_account.email_address,
        "custom",
        BoundedSemaphore(1),
    )
    trash_folder_sync_engine.initial_sync()

    # Check that we have two uids, but just one message.
    assert [(uid,)] == db.session.query(ImapUid.msg_uid).filter(
        ImapUid.folder_id == inbox_folder.id
    ).all()

    assert [(uid,)] == db.session.query(ImapUid.msg_uid).filter(
        ImapUid.folder_id == generic_trash_folder.id
    ).all()

    # used to uniquely ID messages
    body_sha = sha256(uid_values[b"BODY[]"]).hexdigest()

    assert (
        db.session.query(Message)
        .filter(
            Message.namespace_id == generic_account.namespace.id,
            Message.data_sha256 == body_sha,
        )
        .count()
        == 1
    )


def test_gmail_handle_uidinvalid(
    db, default_account, all_mail_folder, mock_imapclient, label
) -> None:
    """
    Tests when a GMail account's UID validity changes. In this case we attempt
    to resync existing messages by their google message ID. If this fails, we
    delete the message and trust that we'll sync it back in if it still exists.

    When deleting these messages, during the `yield_chunk`, it was possible for
    a `sqlalchemy.exc.ProgrammingError: (MySQLdb.ProgrammingError)
    (2014, "Commands out of sync; you can't run this command now")` to be raised.

    This error is raised when an association attempts a cascade delete from
    within the ORM. Adding label associations triggers the error. To resolve
    this, we can use `passive_deletes=True` in the `relationship` call.
    """
    uid_dict = uids.example()
    mock_imapclient.add_folder_data(all_mail_folder.name, uid_dict)
    mock_imapclient.list_folders = lambda: [
        ((b"\\All", b"\\HasNoChildren"), b"/", "[Gmail]/All Mail")
    ]
    mock_imapclient.idle = lambda: None
    mock_imapclient.idle_check = raise_imap_error

    folder_sync_engine = GmailFolderSyncEngine(
        default_account.id,
        default_account.namespace.id,
        all_mail_folder.name,
        default_account.email_address,
        "gmail",
        BoundedSemaphore(1),
    )
    folder_sync_engine.initial_sync()

    # We need to add labels to our imap uids so that the cascade delete on
    # LabelItems is required. This would trigger a deletion during the yield_chunk
    # query if any ORM level cascades are triggered.
    imap_uids = (
        db.session.query(ImapUid)
        .filter(ImapUid.folder_id == all_mail_folder.id)
        .limit(5)
        .all()
    )

    assert len(imap_uids) == 5
    for uid in imap_uids:
        uid.labels.add(label)

    db.session.commit()

    mock_imapclient.uidvalidity = 2
    with pytest.raises(UidInvalid):
        folder_sync_engine.poll_impl()

    # chunk_size must be set small (default is 1000) so that we actually have
    # more than one chunk, keeping the query open.
    folder_sync_engine.resync_uids_impl(chunk_size=1)

    assert (
        db.session.query(ImapUid)
        .filter(ImapUid.folder_id == all_mail_folder.id)
        .all()
        == []
    )
