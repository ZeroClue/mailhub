"""Unit tests for mailhub.mcp module."""

from __future__ import annotations

import pytest
from unittest.mock import MagicMock

from mailhub.core import Core, SendDenied
from mailhub import mcp
from mailhub.mcp import FULL_TOOL_NAMES, READ_ONLY_TOOL_NAMES, create_server


def test_read_only_server_registers_only_status_tool():
    server = create_server()

    # FastMCP retains registrations in its tool manager; M1 must have no mutation tools.
    registered = set(server._tool_manager._tools)
    assert registered == set(READ_ONLY_TOOL_NAMES)


def test_full_mode_registers_mutation_tools():
    server = create_server(mode="full")

    registered = set(server._tool_manager._tools)
    assert registered == set(FULL_TOOL_NAMES)


def test_bridge_search_call_uses_zeroclue_gmail_inbox(tmp_path, monkeypatch):
    config_file = tmp_path / "config.toml"
    config_file.write_text(
        '[accounts.zeroclue_gmail]\nprovider = "imap"\ncapabilities = ["mail"]\n'
    )
    monkeypatch.setitem(mcp._core_holder, "core", None)
    server = create_server(mode="full", config_file=config_file)
    core = mcp.get_core()
    adapter = MagicMock()
    adapter.search.return_value = {"messages": [], "next_page_token": None}
    monkeypatch.setattr(core, "_get_adapter", lambda provider: adapter)

    result = server._tool_manager._tools["mailhub_search"].fn(
        account="zeroclue_gmail", query="cloud.co.za", page_token="INBOX"
    )

    assert result == {"messages": [], "next_page_token": None}
    adapter.search.assert_called_once_with(
        "zeroclue_gmail", "cloud.co.za", max_results=50, page_token="INBOX"
    )


def test_create_server_send_handler_applies_configured_allowlist(tmp_path, monkeypatch):
    config_file = tmp_path / "config.toml"
    config_file.write_text(
        '[accounts.personal]\nprovider = "imap"\ncapabilities = ["mail"]\n'
        '[send_policy]\nallowlist = ["allowed@example.com"]\n'
    )
    monkeypatch.setitem(mcp._core_holder, "core", None)
    server = create_server(mode="full", config_file=config_file)
    core = mcp.get_core()
    core._audit_path = tmp_path / "audit.jsonl"
    adapter = MagicMock()
    adapter.send.return_value = {"id": "message-id", "status": "sent"}
    monkeypatch.setattr(core, "_get_adapter", lambda provider: adapter)
    send_handler = server._tool_manager._tools["mailhub_send"].fn

    result = send_handler(
        account="personal",
        to=["allowed@example.com"],
        subject="Allowed",
        confirm=True,
    )
    assert result["status"] == "sent"
    adapter.send.assert_called_once()

    with pytest.raises(SendDenied, match="recipient not in allowlist"):
        send_handler(
            account="personal",
            to=["denied@example.com"],
            subject="Denied",
            confirm=True,
        )
    adapter.send.assert_called_once()


def test_invalid_mode_is_rejected():
    with pytest.raises(ValueError, match="invalid mode"):
        create_server(mode="invalid")


def test_read_only_mode_explicit():
    server = create_server(mode="ro")
    registered = set(server._tool_manager._tools)
    assert registered == set(READ_ONLY_TOOL_NAMES)


def test_run_stdio_closes_core_on_shutdown(monkeypatch):
    core = MagicMock()
    server = MagicMock()
    monkeypatch.setitem(mcp._core_holder, "core", core)
    monkeypatch.setattr(mcp, "create_server", lambda **_: server)

    mcp.run_stdio()

    core.close.assert_called_once_with()
    assert mcp._core_holder["core"] is None


def test_folder_status_without_folder_uses_provider_statuses(tmp_path, monkeypatch):
    config_file = tmp_path / "config.toml"
    config_file.write_text(
        '[accounts.personal]\nprovider = "gmail"\ncapabilities = ["mail"]\n'
    )
    state_file = tmp_path / "credentials.json"
    state_file.write_text("{}")
    core = Core(config_file=config_file, state_file=state_file)
    adapter = core._get_adapter("gmail")

    class Response:
        def json(self):
            return {
                "labels": [
                    {
                        "id": "INBOX",
                        "name": "INBOX",
                        "messagesTotal": 8,
                        "messagesUnread": 2,
                    }
                ]
            }

    monkeypatch.setattr(adapter, "_request", lambda *args, **kwargs: Response())
    monkeypatch.setattr(mcp, "get_core", lambda: core)

    assert mcp.mailhub_folder_status("personal", folder=None) == [
        {"folder": "INBOX", "messages": 8, "unseen": 2}
    ]


def test_mailhub_draft_normalizes_string_recipients(monkeypatch):
    core = MagicMock()
    monkeypatch.setattr(mcp, "get_core", lambda: core)

    mcp.mailhub_draft(
        "personal",
        "one@example.com, , two@example.com ",
        "subject",
        cc=" copy@example.com ",
        bcc="",
    )

    core.draft.assert_called_once_with(
        "personal",
        to=["one@example.com", "two@example.com"],
        cc=["copy@example.com"],
        bcc=[],
        subject="subject",
        text_body=None,
        html_body=None,
        in_reply_to=None,
        references=[],
        attachments=[],
    )


def test_mailhub_draft_preserves_list_recipients(monkeypatch):
    core = MagicMock()
    monkeypatch.setattr(mcp, "get_core", lambda: core)

    mcp.mailhub_draft("personal", [" one@example.com ", "two@example.com"], "subject")

    assert core.draft.call_args.kwargs["to"] == [
        "one@example.com",
        "two@example.com",
    ]


def test_mailhub_send_normalizes_string_cc(monkeypatch):
    core = MagicMock()
    monkeypatch.setattr(mcp, "get_core", lambda: core)

    mcp.mailhub_send(
        "personal",
        "to@example.com",
        "subject",
        cc=" cc1@example.com, , cc2@example.com ",
        confirm=True,
    )

    assert core.send.call_args.kwargs["to"] == ["to@example.com"]
    assert core.send.call_args.kwargs["cc"] == [
        "cc1@example.com",
        "cc2@example.com",
    ]
