"""Tests for IMAP adapter with mocked IMAP connections."""

from __future__ import annotations

import base64
import imaplib
import smtplib
import socket
import threading
import time
from unittest.mock import MagicMock, patch

import pytest

from mailhub.imap import IMAPAdapter, IMAPConfig, _xoauth2_base64, _xoauth2_payload
from mailhub.core import CoreError, AccountCredentials
from mailhub.config import parse_config
from mailhub.core import Core


class MockCore:
    """Mock core for testing IMAPAdapter."""

    def __init__(self):
        self._config = MockConfig()
        self._credentials = {
            "test_account": AccountCredentials(
                client_id="user@example.com",
                client_secret="password123",
                refresh_token="password123",
            )
        }
        self._configs = {}

    def _load_credentials(self, alias):
        return self._credentials[alias]


class MockConfig:
    """Mock config with accounts."""

    def __init__(self):
        self._accounts = {
            "test_account": MagicMock(
                alias="test_account",
                provider="imap",
                email="user@example.com",
                imap_host="imap.example.com",
                imap_port=993,
                imap_use_ssl=True,
                imap_use_starttls=False,
                smtp_host="smtp.example.com",
                smtp_port=587,
                smtp_use_ssl=False,
                smtp_use_starttls=True,
                auth_method="plain",
            )
        }
        self._raw = {
            "accounts": {
                "test_account": {
                    "imap_host": "imap.example.com",
                    "imap_port": 993,
                    "imap_use_ssl": True,
                }
            },
            "imap": {},
        }

    def account(self, alias):
        if alias in self._accounts:
            return self._accounts[alias]
        raise CoreError(f"Unknown account: {alias}")


@pytest.fixture
def mock_core():
    return MockCore()


@pytest.fixture
def mock_imap():
    """Mock IMAP connection factory."""
    with patch("mailhub.imap.imaplib.IMAP4_SSL") as mock_ssl:
        mock_conn = MagicMock()
        mock_ssl.return_value = mock_conn

        # Default successful responses
        mock_conn.login.return_value = ("OK", [b"Logged in"])
        mock_conn.select.return_value = ("OK", [b"10"])
        mock_conn.list.return_value = (
            "OK",
            [
                b'(\\HasNoChildren) "." "INBOX"',
                b'(\\HasNoChildren) "." "Sent"',
                b'(\\HasNoChildren) "." "Drafts"',
                b'(\\HasChildren) "." "Archive"',
                b'(\\HasNoChildren) "." "Archive.Subfolder"',
            ],
        )
        mock_conn.search.return_value = ("OK", [b"1 2 3"])
        mock_conn.fetch.return_value = (
            "OK",
            [
                (
                    b"1",
                    b"Message-ID: <test@example.com>\r\nFrom: test@example.com\r\nSubject: Test\r\n\r\nBody",
                )
            ],
        )
        mock_conn.copy.return_value = ("OK", [b"Done"])
        mock_conn.store.return_value = ("OK", [b"Done"])
        mock_conn.expunge.return_value = ("OK", [b"1"])
        mock_conn.logout.return_value = ("OK", [b"Bye"])
        mock_conn.xlist.return_value = ("NO", [b"Xlist not supported"])
        mock_conn.status.return_value = (
            "OK",
            [b"INBOX (MESSAGES 10 UNSEEN 2 UIDNEXT 15 UIDVALIDITY 123)"],
        )

        yield mock_conn


@pytest.fixture
def adapter(mock_core, mock_imap):
    return IMAPAdapter(mock_core)


def test_folders_parses_imap_list_response(adapter, mock_imap):
    """Test that folders() correctly parses IMAP LIST response with quoted and unquoted names."""
    folders = adapter.folders("test_account")

    assert len(folders) == 5
    folder_names = [f["name"] for f in folders]
    assert "INBOX" in folder_names
    assert "Sent" in folder_names
    assert "Drafts" in folder_names
    assert "Archive" in folder_names
    assert "Archive.Subfolder" in folder_names
    for f in folders:
        assert f["id"] == f["name"]


def test_folders_handles_empty_response(adapter, mock_imap):
    """Test folders() handles empty LIST response."""
    mock_imap.list.return_value = ("OK", [])

    folders = adapter.folders("test_account")

    assert folders == []


def test_folders_raises_on_imap_error(adapter, mock_imap):
    """Test folders() raises CoreError on IMAP error."""
    from mailhub.core import CoreError

    mock_imap.list.return_value = ("NO", [b"Error"])

    with pytest.raises(CoreError, match="Failed to list folders"):
        adapter.folders("test_account")


def test_search_returns_messages(adapter, mock_imap):
    """Test search() returns parsed messages."""
    result = adapter.search("test_account", "from:test", max_results=10)

    assert "messages" in result
    assert len(result["messages"]) > 0
    msg = result["messages"][0]
    assert "id" in msg
    assert "headers" in msg
    assert "text_body" in msg


def test_search_handles_no_results(adapter, mock_imap):
    """Test search() returns empty list when no messages found."""
    mock_imap.search.return_value = ("OK", [b""])

    result = adapter.search("test_account", "nonexistent", max_results=10)

    assert result["messages"] == []


def test_get_finds_message_across_folders(adapter, mock_imap):
    """Test get() searches across multiple folders to find message."""
    mock_imap.search.return_value = ("OK", [b"1"])

    result = adapter.get("test_account", "<test@example.com>")

    assert result["id"] == "test@example.com"
    assert "headers" in result


def test_get_raises_when_not_found(adapter, mock_imap):
    """Test get() raises CoreError when message not found in any folder."""
    from mailhub.core import CoreError

    mock_imap.search.return_value = ("OK", [b""])

    with pytest.raises(CoreError, match="Message not found"):
        adapter.get("test_account", "<notfound@example.com>")


def test_set_message_flags_add_and_remove(adapter, mock_imap):
    """Test set_message_flags() adds and removes flags."""
    mock_imap.search.return_value = ("OK", [b"1", b"2"])
    mock_imap.store.return_value = ("OK", [b"Done"])

    result = adapter.set_message_flags(
        "test_account",
        ["<msg1>", "<msg2>"],
        add_flags=["\\Seen"],
        remove_flags=["\\Flagged"],
    )

    assert result["results"][0]["status"] == "updated"
    assert result["results"][1]["status"] == "updated"


def test_move_message_copies_and_deletes(adapter, mock_imap):
    """Test move() copies message to destination and marks deleted in source."""
    mock_imap.search.return_value = ("OK", [b"1"])
    mock_imap.copy.return_value = ("OK", [b"Done"])
    mock_imap.store.return_value = ("OK", [b"Done"])
    mock_imap.expunge.return_value = ("OK", [b"1"])

    result = adapter.move("test_account", "<msg1>", "Archive")

    assert result["status"] == "moved"
    assert result["id"] == "<msg1>"


def test_imap_config_parses_correctly():
    """Test IMAPConfig dataclass parses settings correctly."""
    config = IMAPConfig(
        host="imap.example.com",
        port=993,
        username="user@example.com",
        password="password",
        use_ssl=True,
        smtp_host="smtp.example.com",
    )

    assert config.get_smtp_host() == "smtp.example.com"
    assert config.get_smtp_port() == 465
    assert config.get_smtp_username() == "user@example.com"
    assert config.get_smtp_password() == "password"


def test_imap_config_fallback_to_imap_settings():
    """Test SMTP settings fall back to IMAP settings when not provided."""
    config = IMAPConfig(
        host="imap.example.com",
        port=993,
        username="user@example.com",
        password="password",
        use_ssl=True,
    )

    assert config.get_smtp_host() == "smtp.example.com"
    assert config.get_smtp_port() == 465
    assert config.get_smtp_username() == "user@example.com"
    assert config.get_smtp_password() == "password"


def test_imap_config_smtp_ssl_port():
    """Test SMTP port 465 when SSL is enabled."""
    config = IMAPConfig(
        host="imap.example.com",
        port=993,
        username="user@example.com",
        password="password",
        use_ssl=True,
        smtp_use_ssl=True,
    )

    assert config.get_smtp_port() == 465


def test_xoauth2_initial_response_is_base64_encoded():
    payload = _xoauth2_payload("user@example.com", "access-token")
    assert payload == b"user=user@example.com\x01auth=Bearer access-token\x01\x01"
    assert _xoauth2_base64("user@example.com", "access-token") == base64.b64encode(
        payload
    )


def test_oauth2_imap_username_uses_mailbox_address_not_oauth_client_id(mock_core):
    mock_core._credentials["test_account"] = AccountCredentials(
        client_id="oauth-client-id",
        client_secret="oauth-client-secret",
        refresh_token="refresh-token",
    )
    mock_core._config._accounts["test_account"].auth_method = "oauth2"
    mock_core._config._raw["accounts"]["test_account"].update(
        {"auth_method": "oauth2", "imap_username": "imap-user@example.com"}
    )

    config = IMAPAdapter(mock_core)._get_config("test_account")

    assert config.username == "imap-user@example.com"


@pytest.mark.parametrize("host", ["imap.gmail.com", "imap-mail.outlook.com"])
def test_oauth2_imap_uses_xoauth2(adapter, mock_core, mock_imap, host):
    mock_core._ensure_access_token = MagicMock(return_value="access-token")
    config = IMAPConfig(
        host=host,
        username="user@example.com",
        auth_method="oauth2",
    )

    assert adapter._connect_imap(config, "test_account") is mock_imap

    mechanism, auth_response = mock_imap.authenticate.call_args.args
    assert mechanism == "XOAUTH2"
    response = auth_response(b"")
    assert base64.b64encode(response) == _xoauth2_base64(
        "user@example.com", "access-token"
    )
    assert auth_response(b"server-continuation") == b""
    mock_core._ensure_access_token.assert_called_once_with("test_account")


def test_oauth2_imap_without_tokens_raises_clear_core_error(tmp_path):
    config = parse_config(
        {
            "accounts": {
                "test_account": {
                    "provider": "imap",
                    "capabilities": ["mail"],
                    "email": "user@gmail.com",
                    "imap_host": "imap.gmail.com",
                }
            }
        }
    )
    core = Core(config=config, state_file=tmp_path / "credentials.json")
    adapter = IMAPAdapter(core)
    config = IMAPConfig(
        host="imap.gmail.com",
        username="user@gmail.com",
        auth_method="oauth2",
    )

    with pytest.raises(CoreError, match="no refresh token.*run auth flow"):
        adapter._connect_imap(config, "test_account")


def test_oauth2_smtp_uses_xoauth2(adapter, mock_core):
    mock_core._ensure_access_token = MagicMock(return_value="access-token")
    config = IMAPConfig(
        host="imap-mail.outlook.com",
        username="user@outlook.com",
        smtp_host="smtp-mail.outlook.com",
        smtp_username="user@outlook.com",
        smtp_port=587,
        use_ssl=False,
        auth_method="oauth2",
    )
    with patch("mailhub.imap.smtplib.SMTP") as mock_smtp:
        mock_conn = mock_smtp.return_value
        mock_conn.auth.return_value = (235, b"authenticated")
        assert adapter._connect_smtp(config, "test_account") is mock_conn

    mechanism, auth_response = mock_conn.auth.call_args.args
    assert mechanism == "XOAUTH2"
    assert mock_conn.auth.call_args.kwargs["initial_response_ok"] is False
    assert (
        auth_response(b"")
        == "user=user@outlook.com\x01auth=Bearer access-token\x01\x01"
    )
    assert auth_response(b"server-continuation") == ""


def test_folder_status_parses_imap_status(adapter, mock_imap):
    """Test folder_status() parses IMAP STATUS response."""
    mock_imap.status.return_value = (
        "OK",
        [b"INBOX (MESSAGES 10 UNSEEN 2 UIDNEXT 15 UIDVALIDITY 123)"],
    )

    result = adapter.folder_status("test_account", "INBOX")

    assert result["folder"] == "INBOX"
    assert result["messages"] == 10
    assert result["unseen"] == 2
    assert result["uidnext"] == 15
    assert result["uidvalidity"] == 123


def test_folder_status_quotes_names_with_spaces(adapter, mock_imap):
    adapter.folder_status("test_account", "[Gmail]/Sent Mail")
    mock_imap.status.assert_called_once_with(
        '"[Gmail]/Sent Mail"', "(MESSAGES UNSEEN UIDNEXT UIDVALIDITY)"
    )


def test_imap_timeout_defaults_to_30_and_can_be_overridden(adapter, mock_core):
    assert adapter._get_config("test_account").timeout == 30
    adapter._configs.clear()
    mock_core._config._raw["accounts"]["test_account"]["imap_timeout"] = 7
    assert adapter._get_config("test_account").timeout == 7


def test_imap_search_times_out_when_server_stalls_on_select(adapter, mock_core):
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    select_received = threading.Event()
    release_server = threading.Event()
    commands = []
    account_raw = mock_core._config._raw["accounts"]["test_account"]
    account_raw.update(
        {
            "imap_host": "127.0.0.1",
            "imap_port": port,
            "imap_use_ssl": False,
            "imap_use_starttls": False,
            "imap_timeout": 0.15,
        }
    )

    def stalled_server():
        try:
            conn, _ = listener.accept()
            with conn:
                conn.settimeout(1)
                conn.sendall(b"* OK test IMAP server ready\r\n")
                stream = conn.makefile("rb")
                while line := stream.readline():
                    commands.append(line)
                    tag, command, *_ = line.split()
                    if command == b"CAPABILITY":
                        conn.sendall(
                            b"* CAPABILITY IMAP4rev1\r\n" + tag + b" OK capability\r\n"
                        )
                    elif command == b"LOGIN":
                        conn.sendall(tag + b" OK login\r\n")
                    elif command in (b"SELECT", b"EXAMINE"):
                        select_received.set()
                        release_server.wait(1)
                        return
        finally:
            listener.close()

    server_thread = threading.Thread(target=stalled_server, daemon=True)
    server_thread.start()
    started = time.monotonic()
    try:
        with pytest.raises(socket.timeout):
            adapter.search("test_account", "cloud.co.za")
        elapsed = time.monotonic() - started
        assert select_received.is_set(), commands
        assert elapsed < 1
    finally:
        release_server.set()
        server_thread.join(timeout=1)


def test_search_splits_search_criteria_without_quoting_expression(adapter, mock_imap):
    adapter.search("test_account", "subject:[Abuse]", page_token="Sent")
    mock_imap.select.assert_called_once_with('"Sent"', readonly=True)
    mock_imap.search.assert_called_once_with(None, "SUBJECT", '"[Abuse]"')


def test_search_quotes_special_use_mailbox_names(adapter, mock_imap):
    mock_imap.search.return_value = ("OK", [b""])
    adapter.search("test_account", "ALL", page_token="[Gmail]/Sent Mail")
    mock_imap.select.assert_called_once_with('"[Gmail]/Sent Mail"', readonly=True)


def test_sent_copy_appends_to_detected_sent_folder(adapter, mock_imap):
    mock_imap.list.return_value = ("OK", [b'(\\Sent) "/" "Sent"'])
    mock_imap.append.return_value = ("OK", [b"APPEND completed"])
    assert (
        adapter._append_sent_copy(
            "test_account", b"Subject: hello\r\n\r\nbody", "<x@y>"
        )
        is None
    )
    mock_imap.append.assert_called_once()
    assert mock_imap.append.call_args.args[0] == '"Sent"'
    assert mock_imap.append.call_args.args[1] == "(\\Seen)"


def test_sent_copy_append_failure_is_returned(adapter, mock_imap):
    mock_imap.list.return_value = ("OK", [b'(\\Sent) "/" "Sent"'])
    mock_imap.append.return_value = ("NO", [b"quota exceeded"])
    reason = adapter._append_sent_copy("test_account", b"raw", "<x@y>")
    assert "quota exceeded" in reason
    mock_imap.append.assert_called_once()


def test_gmail_sent_copy_quotes_mailbox_for_examine_and_append(adapter, mock_imap):
    adapter._configs["test_account"] = IMAPConfig(
        host="imap.gmail.com", username="user@gmail.com", password="password"
    )
    mock_imap.list.return_value = (
        "OK",
        [b'(\\Sent) "/" "[Gmail]/Sent Mail"'],
    )
    mock_imap.search.return_value = ("OK", [b""])
    mock_imap.append.return_value = ("OK", [b"APPEND completed"])

    assert adapter._append_sent_copy("test_account", b"raw", "<x@y>") is None

    mock_imap.select.assert_called_once_with('"[Gmail]/Sent Mail"', readonly=True)
    mock_imap.search.assert_called_once_with(None, "HEADER", "Message-ID", '"<x@y>"')
    assert mock_imap.append.call_args.args[0] == '"[Gmail]/Sent Mail"'


def test_send_skips_sent_copy_when_disabled(adapter, mock_core):
    mock_core._config._accounts["test_account"].sent_copy = False
    smtp = MagicMock()
    with patch.object(adapter, "_connect_smtp", return_value=smtp):
        with patch.object(adapter, "_append_sent_copy") as append:
            result = adapter.send(
                "test_account",
                to=["recipient@example.com"],
                cc=[],
                bcc=[],
                subject="A subject",
                text_body="body",
                html_body=None,
                in_reply_to=None,
                references=[],
                confirm=True,
            )
    smtp.sendmail.assert_called_once()
    sent_bytes = smtp.sendmail.call_args.args[2]
    assert b"Message-ID:" in sent_bytes
    assert result["sent_copy"] is False
    assert result["sent_copy_skipped"] is True
    append.assert_not_called()


def test_folder_statuses_calls_status_for_each_folder(adapter, mock_imap):
    """Test folder_statuses() calls folder_status for each folder."""
    with patch.object(
        adapter,
        "folders",
        return_value=[
            {"name": "INBOX", "id": "INBOX"},
            {"name": "Sent", "id": "Sent"},
        ],
    ):
        with patch.object(adapter, "folder_status") as mock_status:
            mock_status.side_effect = [
                {"folder": "INBOX", "messages": 10, "unseen": 2},
                {"folder": "Sent", "messages": 5, "unseen": 0},
            ]
            result = adapter.folder_statuses("test_account")

    assert len(result) == 2
    assert mock_status.call_count == 2


def test_special_use_folders_detects_xlist(adapter, mock_imap):
    """Test get_special_use_folders() uses XLIST when available."""
    mock_imap.xlist.return_value = (
        "OK",
        [
            b'(\\HasNoChildren \\Inbox) "." "INBOX"',
            b'(\\HasNoChildren \\Sent) "." "[Gmail]/Sent Mail"',
            b'(\\HasNoChildren \\Drafts) "." "[Gmail]/Drafts"',
            b'(\\HasNoChildren \\Trash) "." "[Gmail]/Trash"',
            b'(\\HasNoChildren \\Junk) "." "[Gmail]/Spam"',
        ],
    )

    result = adapter.get_special_use_folders("test_account")

    assert result["inbox"] == "INBOX"
    assert result["sent"] == "[Gmail]/Sent Mail"
    assert result["drafts"] == "[Gmail]/Drafts"
    assert result["trash"] == "[Gmail]/Trash"
    assert result["junk"] == "[Gmail]/Spam"


def test_special_use_folders_detects_rfc6154_list_flags(adapter, mock_imap):
    mock_imap.list.return_value = (
        "OK",
        [
            b'(\\HasNoChildren \\Drafts) "." "INBOX.Drafts"',
            b'(\\HasNoChildren \\Sent) "." "INBOX.Sent"',
        ],
    )

    result = adapter.get_special_use_folders("test_account")

    assert result["drafts"] == "INBOX.Drafts"
    assert result["sent"] == "INBOX.Sent"


def test_special_use_folders_fallback_to_common_names(adapter, mock_imap):
    """Test get_special_use_folders() falls back to common names when XLIST fails."""
    with patch.object(adapter, "_connect_imap", wraps=adapter._connect_imap) as connect:
        result = adapter.get_special_use_folders("test_account")

    assert result["inbox"] == "INBOX"
    assert result["sent"] == "Sent"
    assert result["drafts"] == "Drafts"
    assert result["archive"] == "Archive"
    connect.assert_called_once()


def test_draft_appends_to_detected_gmail_drafts_folder(adapter, mock_imap):
    mock_imap.xlist.return_value = (
        "OK",
        [b'(\\HasNoChildren \\Drafts) "/" "[Gmail]/Drafts"'],
    )
    with patch.object(adapter, "_connect_imap", wraps=adapter._connect_imap) as connect:
        result = adapter.draft(
            "test_account",
            ["to@example.com"],
            [],
            [],
            "subject",
            "body",
            None,
            None,
            [],
        )

    assert result["status"] == "draft"
    mock_imap.select.assert_called_once_with("[Gmail]/Drafts", readonly=False)
    assert mock_imap.append.call_args.args[0] == "[Gmail]/Drafts"
    assert adapter.get_special_use_folders("test_account")["drafts"] == "[Gmail]/Drafts"
    connect.assert_called_once()


def test_draft_configured_folder_overrides_detection(adapter, mock_core, mock_imap):
    mock_core._config._accounts["test_account"].drafts_folder = "INBOX.Drafts"
    mock_core._config._raw["accounts"]["test_account"]["drafts_folder"] = "INBOX.Drafts"

    adapter.draft(
        "test_account", ["to@example.com"], [], [], "subject", "body", None, None, []
    )

    mock_imap.list.assert_not_called()
    mock_imap.select.assert_called_once_with("INBOX.Drafts", readonly=False)
    assert mock_imap.append.call_args.args[0] == "INBOX.Drafts"


def test_draft_falls_back_to_drafts_when_no_folder_is_detected(adapter, mock_imap):
    mock_imap.list.return_value = ("OK", [])

    adapter.draft(
        "test_account", ["to@example.com"], [], [], "subject", "body", None, None, []
    )

    mock_imap.select.assert_called_once_with("Drafts", readonly=False)
    assert mock_imap.append.call_args.args[0] == "Drafts"


def _enable_pool(mock_core, max_connections=1):
    mock_core._config._raw["accounts"]["test_account"].update(
        {"pool_enabled": True, "pool_max": max_connections}
    )
    adapter = IMAPAdapter(mock_core)
    return adapter, adapter._get_config("test_account")


def test_pooled_lease_is_exclusive_and_reuses_connection(mock_core, mock_imap):
    from concurrent.futures import ThreadPoolExecutor

    adapter, config = _enable_pool(mock_core)
    first = adapter._connect_imap(config, "test_account")
    started = threading.Event()

    def acquire_second():
        started.set()
        return adapter._connect_imap(config, "test_account")

    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(acquire_second)
        assert started.wait(timeout=1)
        with pytest.raises(TimeoutError):
            pending.result(timeout=0.05)
        first.logout()
        second = pending.result(timeout=1)

    assert first._connection is second._connection
    assert "password123" not in repr(next(iter(adapter._pools)))
    assert mock_imap.list.call_count == 0
    assert mock_imap.logout.call_count == 0
    second.logout()
    adapter.close()


def test_pooled_read_retires_connection_and_retries_once(mock_core, mock_imap):
    adapter, _ = _enable_pool(mock_core)
    fresh = MagicMock()
    fresh.login.return_value = ("OK", [b"Logged in"])
    fresh.list.return_value = ("OK", [b'(\\HasNoChildren) "." "INBOX"'])
    mock_imap.list.side_effect = imaplib.IMAP4.abort("connection dropped")

    with patch(
        "mailhub.imap.imaplib.IMAP4_SSL", side_effect=[mock_imap, fresh]
    ) as connect:
        folders = adapter.folders("test_account")

    assert folders == [{"name": "INBOX", "id": "INBOX"}]
    assert connect.call_count == 2
    mock_imap.shutdown.assert_called_once()
    mock_imap.logout.assert_not_called()
    fresh.logout.assert_not_called()
    adapter.close()


def test_pooled_mutation_failure_is_ambiguous_and_never_replayed(mock_core, mock_imap):
    adapter, _ = _enable_pool(mock_core)
    mock_imap.select.return_value = ("OK", [b"10"])
    mock_imap.search.return_value = ("OK", [b"42"])
    mock_imap.copy.side_effect = imaplib.IMAP4.abort("connection dropped")

    with patch("mailhub.imap.imaplib.IMAP4_SSL", return_value=mock_imap) as connect:
        with pytest.raises(CoreError, match="ambiguous IMAP mutation failure"):
            adapter.move("test_account", "<id@example.com>", "Archive")

    assert connect.call_count == 1
    mock_imap.copy.assert_called_once()
    mock_imap.shutdown.assert_called_once()
    adapter.close()


def test_pooled_smtp_submission_failure_is_ambiguous_and_never_replayed(
    mock_core, mock_imap
):
    adapter, _ = _enable_pool(mock_core)
    smtp = MagicMock()
    smtp.sendmail.side_effect = smtplib.SMTPServerDisconnected("connection lost")

    with patch.object(adapter, "_connect_smtp", return_value=smtp):
        with pytest.raises(CoreError, match="ambiguous SMTP submission failure"):
            adapter.send(
                "test_account",
                to=["recipient@example.com"],
                cc=[],
                bcc=[],
                subject="A subject",
                text_body="body",
                html_body=None,
                in_reply_to=None,
                references=[],
                confirm=True,
            )

    smtp.sendmail.assert_called_once()
    smtp.quit.assert_called_once()
    mock_imap.append.assert_not_called()
    adapter.close()


def test_pooled_gmail_auth_rejection_refreshes_before_new_connection(
    mock_core, mock_imap
):
    adapter, config = _enable_pool(mock_core)
    mock_core._config._raw["accounts"]["test_account"].update(
        {"auth_method": "oauth2", "imap_username": "user@example.com"}
    )
    mock_core._ensure_access_token = MagicMock(return_value="stale-token")
    mock_core._refresh_access_token = MagicMock(return_value="refreshed-token")
    config.auth_method = "oauth2"
    config.username = "user@example.com"
    mock_imap.authenticate.side_effect = imaplib.IMAP4.error("AUTHENTICATIONFAILED")
    fresh = MagicMock()
    fresh.authenticate.return_value = ("OK", [b"Authenticated"])

    with patch("mailhub.imap.imaplib.IMAP4_SSL", side_effect=[mock_imap, fresh]):
        lease = adapter._connect_imap(config, "test_account")

    first_response = mock_imap.authenticate.call_args.args[1](b"")
    second_response = fresh.authenticate.call_args.args[1](b"")
    assert b"stale-token" in first_response
    assert b"refreshed-token" in second_response
    mock_core._refresh_access_token.assert_called_once_with(
        "test_account", rejected_token="stale-token"
    )
    lease.logout()
    adapter.close()


def test_pool_is_disabled_for_unset_account(adapter, mock_imap):
    adapter._core._config._raw["imap"]["pool_enabled"] = True
    assert adapter._get_config("test_account").pool_enabled is False

    assert adapter.folders("test_account")

    assert adapter._pools == {}
    mock_imap.logout.assert_called_once()
