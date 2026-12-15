import threading
import time
from typing import Never
from unittest import mock

import pytest
from imapclient.exceptions import LoginError

from inbox.mailsync.backends.gmail import GmailSyncMonitor
from inbox.mailsync.backends.imap.monitor import (
    FolderSyncEngine,
    ImapSyncMonitor,
)
from inbox.util.testutils import MockIMAPClient


def test_imap_sync_monitor_start_stop(mock_imapclient, db, default_account):
    from inbox.mailsync.gc import DeleteHandler

    mock_imapclient.list_folders = mock.Mock(
        return_value=[
            ((b"\\All", b"\\HasNoChildren"), b"/", "[Gmail]/All Mail")
        ]
    )

    monitor = ImapSyncMonitor(default_account)

    assert monitor.is_alive() is False
    assert monitor.ready() is False
    assert monitor.successful() is False

    monitor.start()

    assert monitor.is_alive() is True
    assert monitor.ready() is False

    # Give it a moment to start the subthreads
    for __ in range(100):
        if threading.active_count() >= 4:
            break
        time.sleep(0.1)
    else:
        pytest.fail("Timed out waiting for threads to start")

    assert sorted(
        (thread.__class__ for thread in threading.enumerate()), key=repr
    ) == [
        FolderSyncEngine,
        ImapSyncMonitor,
        DeleteHandler,
        threading._MainThread,
    ]

    monitor.stop()
    monitor.join(timeout=1)

    assert monitor.is_alive() is False
    assert monitor.ready() is True
    assert threading.enumerate() == [threading.main_thread()]


def test_gmail_sync_monitor_stops_when_gmail_is_disabled(
    db, default_account, monkeypatch
):
    def raise_lookup_failed(email_address, token) -> Never:
        raise LoginError("Lookup failed 1234-test")

    def fail_on_retry(*args, **kwargs) -> Never:
        pytest.fail("The monitor retried the Gmail error instead of stopping.")

    imap_connection = MockIMAPClient()
    imap_connection.oauth2_login = raise_lookup_failed

    # A cached pool can hold an open connection and skip the login.
    monkeypatch.setattr("inbox.crispin._pool_map", {})
    # The real Google login runs against the fake IMAP connection.
    monkeypatch.setattr(
        "inbox.auth.base.create_imap_connection",
        lambda *args, **kwargs: imap_connection,
    )
    monkeypatch.setattr(
        "inbox.models.backends.oauth.token_manager.get_token",
        lambda *args, **kwargs: "token",
    )
    # The retry loops sleep only after a failed attempt.
    monkeypatch.setattr("inbox.interruptible_threading.sleep", fail_on_retry)

    monitor = GmailSyncMonitor(default_account)
    # The delete handler starts a thread that keeps running after the test.
    monkeypatch.setattr(monitor, "start_delete_handler", lambda: None)

    monitor.sync()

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
