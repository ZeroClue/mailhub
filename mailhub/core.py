"""Core policy engine: account registry, credentials, policy, retries, audit."""

from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


from .config import Config, load_config
from .oauth import Provider, ReauthNeeded, imap_oauth_provider, refresh
from .store import CredentialStore

__all__ = ["Core", "CoreError", "SendDenied", "AuditEntry"]


class CoreError(ValueError):
    """Raised for core policy/credential errors."""


class SendDenied(CoreError):
    """Raised when a send is denied by policy (allowlist/confirm)."""


@dataclass(frozen=True)
class AuditEntry:
    """An audit log entry for mutating operations."""

    timestamp: str
    account: str
    operation: str
    details: dict[str, object]


@dataclass
class RetryPolicy:
    """Configuration for retry behavior."""

    max_attempts: int = 3
    base_delay: float = 1.0
    max_delay: float = 30.0


@dataclass
class SendPolicy:
    """Send policy configuration."""

    allowlist: tuple[str, ...] = ()
    allow_anywhere: bool = False


@dataclass
class AccountCredentials:
    """Stored credentials for an account."""

    access_token: str | None = None
    refresh_token: str | None = None
    expires_at: float | None = None  # Unix timestamp
    client_id: str | None = None
    client_secret: str | None = None
    oauth_provider: Provider | None = None


# Fields that should never be logged in audit
_SENSITIVE_FIELDS = {
    "access_token",
    "refresh_token",
    "client_secret",
    "password",
    "authorization",
    "bearer",
    "token",
    "secret",
    "code_verifier",
}


def _sanitize_for_audit(details: dict[str, object]) -> dict[str, object]:
    """Remove sensitive fields from audit details."""
    if not isinstance(details, dict):
        return {}
    sanitized = {}
    for k, v in details.items():
        if k.lower() in _SENSITIVE_FIELDS:
            sanitized[k] = "[REDACTED]"
        elif isinstance(v, dict):
            sanitized[k] = _sanitize_for_audit(v)
        else:
            sanitized[k] = v
    return sanitized


def _state_path(config_file: Path | None = None) -> Path:
    """Get the default state path based on config file or XDG."""
    if config_file is not None:
        return config_file.parent / "mailhub" / "credentials.json"
    root = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
    return root / "mailhub" / "credentials.json"


class Core:
    """
    Core policy engine managing accounts, credentials, policy, retries, and audit.

    Lazy-loads provider adapters (gmail, graph) on first use.
    """

    def __init__(
        self,
        config: Config | None = None,
        config_file: Path | None = None,
        state_file: Path | None = None,
        audit_file: Path | None = None,
        retry_policy: RetryPolicy | None = None,
        send_policy: SendPolicy | None = None,
    ) -> None:
        self._config = config or load_config(config_file)
        self._store = CredentialStore(state_file)
        self._audit_path = audit_file or _state_path(config_file).parent / "audit.jsonl"
        self._retry_policy = retry_policy or RetryPolicy()
        self._send_policy = send_policy or SendPolicy()
        self._adapters: dict[str, Any] = {}
        self._adapter_lock = threading.Lock()
        self._closed = False
        self._credentials_cache: dict[str, AccountCredentials] = {}
        self._token_lock_guard = threading.Lock()
        self._token_locks: dict[str, threading.Lock] = {}

    @property
    def config(self) -> Config:
        return self._config

    def _load_credentials(self, alias: str) -> AccountCredentials:
        """Load credentials for an account from the store."""
        if alias in self._credentials_cache:
            return self._credentials_cache[alias]

        data = self._store.load()
        account_data = data.get("accounts", {}).get(alias, {})
        creds = AccountCredentials(
            access_token=account_data.get("access_token"),
            refresh_token=account_data.get("refresh_token"),
            expires_at=account_data.get("expires_at"),
            client_id=account_data.get("client_id"),
            client_secret=account_data.get("client_secret"),
            oauth_provider=account_data.get("oauth_provider"),
        )
        self._credentials_cache[alias] = creds
        return creds

    def _save_credentials(self, alias: str, creds: AccountCredentials) -> None:
        """Save credentials for an account to the store."""
        data = self._store.load()
        accounts = data.setdefault("accounts", {})
        accounts[alias] = {
            "access_token": creds.access_token,
            "refresh_token": creds.refresh_token,
            "expires_at": creds.expires_at,
            "client_id": creds.client_id,
            "client_secret": creds.client_secret,
            "oauth_provider": creds.oauth_provider,
        }
        self._store.save(data)
        self._credentials_cache[alias] = creds

    def _reload_credentials(self, alias: str) -> AccountCredentials:
        """Refresh the in-memory account credentials from the locked store."""
        account_data = self._store.load().get("accounts", {}).get(alias, {})
        creds = AccountCredentials(
            access_token=account_data.get("access_token"),
            refresh_token=account_data.get("refresh_token"),
            expires_at=account_data.get("expires_at"),
            client_id=account_data.get("client_id"),
            client_secret=account_data.get("client_secret"),
            oauth_provider=account_data.get("oauth_provider"),
        )
        self._credentials_cache[alias] = creds
        return creds

    def _get_adapter(self, provider: str) -> Any:
        """Lazy-load and return a provider adapter."""
        with self._adapter_lock:
            if self._closed:
                raise CoreError("Core is closed")
            if provider not in self._adapters:
                if provider == "gmail":
                    from .gmail import GmailAdapter

                    self._adapters[provider] = GmailAdapter(self)
                elif provider == "imap":
                    from .imap import create_imap_adapter

                    self._adapters[provider] = create_imap_adapter(self)
                elif provider == "graph":
                    from .graph import GraphAdapter

                    self._adapters[provider] = GraphAdapter(self)
                else:
                    raise CoreError(f"unsupported provider: {provider}")
            return self._adapters[provider]

    def close(self) -> None:
        """Stop new adapter use and close provider resources."""
        with self._adapter_lock:
            if self._closed:
                return
            self._closed = True
            adapters = tuple(self._adapters.values())
        first_error = None
        for adapter in adapters:
            close = getattr(adapter, "close", None)
            if close is not None:
                try:
                    close()
                except Exception as error:
                    if first_error is None:
                        first_error = error
        if first_error is not None:
            raise first_error

    def _token_lock(self, alias: str) -> threading.Lock:
        with self._token_lock_guard:
            return self._token_locks.setdefault(alias, threading.Lock())

    def _ensure_access_token(self, alias: str) -> str:
        """Get a valid access token, coalescing refreshes for this account."""
        with self._token_lock(alias):
            creds = self._load_credentials(alias)
            if (
                creds.access_token
                and creds.expires_at
                and time.time() < creds.expires_at - 60
            ):
                return creds.access_token
            with self._store.transaction():
                self._reload_credentials(alias)
                return self._ensure_access_token_locked(alias)

    def _ensure_access_token_locked(self, alias: str, *, force: bool = False) -> str:
        """Get a valid access token, refreshing if necessary."""
        account = self._config.account(alias)
        creds = self._load_credentials(alias)

        if (
            not force
            and creds.access_token
            and creds.expires_at
            and time.time() < creds.expires_at - 60
        ):
            return creds.access_token

        if not creds.refresh_token:
            raise CoreError(f"no refresh token for account {alias}; run auth flow")

        if not creds.client_id or not creds.client_secret:
            raise CoreError(f"missing client credentials for account {alias}")

        provider: Provider
        if account.provider == "imap":
            raw_account = self._config._raw.get("accounts", {}).get(alias, {})
            raw_imap = self._config._raw.get("imap", {})
            imap_host = raw_account.get(
                "imap_host", raw_account.get("host", raw_imap.get("host", ""))
            )
            oauth_scope = raw_account.get(
                "oauth_scope", raw_imap.get("oauth_scope", account.oauth_scope)
            )
            try:
                if creds.oauth_provider in ("gmail", "graph"):
                    provider = creds.oauth_provider
                else:
                    provider = imap_oauth_provider(
                        account.email, imap_host, oauth_scope
                    )
            except ValueError as error:
                raise CoreError(str(error)) from error
        else:
            provider = account.provider  # type: ignore[assignment]
        try:
            token_resp = refresh(
                provider, creds.client_id, creds.client_secret, creds.refresh_token
            )
        except ReauthNeeded:
            raise CoreError(f"refresh token expired for {alias}; re-authenticate")

        creds.access_token = token_resp.get("access_token")
        if "refresh_token" in token_resp:
            creds.refresh_token = token_resp["refresh_token"]
        expires_in = token_resp.get("expires_in", 3600)
        creds.expires_at = time.time() + expires_in
        self._save_credentials(alias, creds)
        return creds.access_token

    def _refresh_access_token(
        self, alias: str, *, rejected_token: str | None = None
    ) -> str:
        """Refresh a rejected token once, coalescing concurrent auth failures."""
        with self._token_lock(alias):
            with self._store.transaction():
                creds = self._reload_credentials(alias)
                if (
                    rejected_token is not None
                    and creds.access_token
                    and creds.access_token != rejected_token
                ):
                    return self._ensure_access_token_locked(alias)
                return self._ensure_access_token_locked(
                    alias, force=rejected_token is not None
                )

    def _audit(self, account: str, operation: str, details: dict[str, object]) -> None:
        """Write an audit log entry (never includes tokens or bodies)."""
        self._audit_path.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "account": account,
            "operation": operation,
            "details": _sanitize_for_audit(details),
        }
        with self._audit_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")

    def accounts_status(self) -> list[dict[str, object]]:
        """Return status for all configured accounts."""
        out = []
        for account in self._config.accounts:
            creds = self._load_credentials(account.alias)
            out.append(
                {
                    "alias": account.alias,
                    "provider": account.provider,
                    "email": account.email,
                    "has_refresh_token": creds.refresh_token is not None,
                    "has_access_token": creds.access_token is not None,
                }
            )
        return out

    def doctor(self) -> list[dict[str, object]]:
        """Check health of all accounts."""
        out = []
        for account in self._config.accounts:
            try:
                adapter = self._get_adapter(account.provider)
                profile = adapter.profile(account.alias)
                out.append(
                    {
                        "alias": account.alias,
                        "provider": account.provider,
                        "status": "ok",
                        "profile": profile,
                    }
                )
            except ReauthNeeded:
                out.append(
                    {
                        "alias": account.alias,
                        "provider": account.provider,
                        "status": "needs_reauth",
                    }
                )
            except Exception as e:
                out.append(
                    {
                        "alias": account.alias,
                        "provider": account.provider,
                        "status": "error",
                        "detail": str(e)[:200],
                    }
                )
        return out

    def search(
        self,
        account: str,
        query: str,
        *,
        max_results: int = 50,
        page_token: str | None = None,
    ) -> dict[str, object]:
        """Search messages in an account."""
        adapter = self._get_adapter(self._config.account(account).provider)
        return adapter.search(
            account, query, max_results=max_results, page_token=page_token
        )

    def get(self, account: str, message_id: str) -> dict[str, object]:
        """Get a message by ID."""
        adapter = self._get_adapter(self._config.account(account).provider)
        return adapter.get(account, message_id)

    def send(
        self,
        account: str,
        *,
        to: list[str],
        cc: list[str] | None = None,
        bcc: list[str] | None = None,
        subject: str,
        text_body: str | None = None,
        html_body: str | None = None,
        in_reply_to: str | None = None,
        references: list[str] | None = None,
        confirm: bool = False,
        attachments: list[dict[str, Any]] | None = None,
    ) -> dict[str, object]:
        """Send a message (requires confirm=true and allowlist check)."""
        # Check confirm first (fail fast)
        if not confirm:
            raise SendDenied("send requires confirm=true")

        # Check allowlist
        all_recipients = set(to)
        if cc:
            all_recipients.update(cc)
        if bcc:
            all_recipients.update(bcc)

        if not self._send_policy.allow_anywhere:
            allowed = False
            for pattern in self._send_policy.allowlist:
                for recipient in all_recipients:
                    if _match_glob(pattern, recipient):
                        allowed = True
                        break
                if allowed:
                    break
            if not allowed:
                self._audit(
                    account, "send_blocked", {"recipients": list(all_recipients)}
                )
                raise SendDenied("recipient not in allowlist")

        adapter = self._get_adapter(self._config.account(account).provider)
        result = adapter.send(
            account,
            to=to,
            cc=cc or [],
            bcc=bcc or [],
            subject=subject,
            text_body=text_body,
            html_body=html_body,
            in_reply_to=in_reply_to,
            references=references or [],
            confirm=confirm,
            attachments=attachments or [],
        )
        self._audit(
            account,
            "send",
            {
                "to": to,
                "cc": cc or [],
                "subject": subject,
                "message_id": result.get("id"),
                "attachments": len(attachments) if attachments else 0,
            },
        )
        if result.get("sent_copy") is False and not result.get("sent_copy_skipped"):
            self._audit(
                account,
                "sent_copy_failed",
                {"reason": result.get("sent_copy_error", "append failed")},
            )
        result.setdefault("sent_copy", True)
        return result

    def draft(
        self,
        account: str,
        *,
        to: list[str],
        cc: list[str] | None = None,
        bcc: list[str] | None = None,
        subject: str,
        text_body: str | None = None,
        html_body: str | None = None,
        in_reply_to: str | None = None,
        references: list[str] | None = None,
        attachments: list[dict[str, Any]] | None = None,
    ) -> dict[str, object]:
        """Create a draft message."""
        adapter = self._get_adapter(self._config.account(account).provider)
        result = adapter.draft(
            account,
            to=to,
            cc=cc or [],
            bcc=bcc or [],
            subject=subject,
            text_body=text_body,
            html_body=html_body,
            in_reply_to=in_reply_to,
            references=references or [],
            attachments=attachments or [],
        )
        self._audit(
            account,
            "draft",
            {
                "to": to,
                "cc": cc or [],
                "subject": subject,
                "attachments": len(attachments) if attachments else 0,
                "draft_id": result.get("id"),
            },
        )
        return result

    def move(
        self, account: str, message_id: str, destination: str
    ) -> dict[str, object]:
        """Move a message to a folder/label."""
        adapter = self._get_adapter(self._config.account(account).provider)
        result = adapter.move(account, message_id, destination)
        self._audit(
            account,
            "move",
            {
                "message_id": message_id,
                "destination": destination,
                "new_id": result.get("id"),
            },
        )
        return result

    def trash(self, account: str, message_id: str) -> dict[str, object]:
        """Move a message to trash (no hard delete)."""
        adapter = self._get_adapter(self._config.account(account).provider)
        result = adapter.trash(account, message_id)
        self._audit(account, "trash", {"message_id": message_id})
        return result

    def folders(self, account: str) -> list[dict[str, object]]:
        """List folders/labels for an account."""
        adapter = self._get_adapter(self._config.account(account).provider)
        return adapter.folders(account)

    def create_folder(self, account: str, folder_name: str) -> dict[str, object]:
        """Create a new folder."""
        adapter = self._get_adapter(self._config.account(account).provider)
        result = adapter.create_folder(account, folder_name)
        self._audit(account, "create_folder", {"folder": folder_name})
        return result

    def delete_folder(self, account: str, folder_name: str) -> dict[str, object]:
        """Delete a folder."""
        adapter = self._get_adapter(self._config.account(account).provider)
        result = adapter.delete_folder(account, folder_name)
        self._audit(account, "delete_folder", {"folder": folder_name})
        return result

    def rename_folder(
        self, account: str, old_name: str, new_name: str
    ) -> dict[str, object]:
        """Rename a folder."""
        adapter = self._get_adapter(self._config.account(account).provider)
        result = adapter.rename_folder(account, old_name, new_name)
        self._audit(
            account, "rename_folder", {"old_name": old_name, "new_name": new_name}
        )
        return result

    def folder_status(self, account: str, folder_name: str) -> dict[str, object]:
        """Get folder status (message counts, unseen, etc.)."""
        provider = self._config.account(account).provider
        adapter = self._get_adapter(provider)
        method = getattr(adapter, "folder_status", None)
        if not callable(method):
            raise CoreError(f"provider '{provider}' does not implement folder_status")
        return method(account, folder_name)

    def folder_statuses(self, account: str) -> list[dict[str, object]]:
        """Get status for all folders."""
        provider = self._config.account(account).provider
        adapter = self._get_adapter(provider)
        method = getattr(adapter, "folder_statuses", None)
        if not callable(method):
            raise CoreError(f"provider '{provider}' does not implement folder_statuses")
        return method(account)

    def special_use_folders(self, account: str) -> dict[str, str]:
        """Detect special-use folders (Inbox, Sent, Drafts, Trash, Junk, Archive)."""
        provider = self._config.account(account).provider
        adapter = self._get_adapter(provider)
        method = getattr(adapter, "get_special_use_folders", None)
        if not callable(method):
            raise CoreError(
                f"provider '{provider}' does not implement get_special_use_folders"
            )
        return method(account)

    def set_message_flags(
        self,
        account: str,
        message_ids: list[str],
        add_flags: list[str] = None,
        remove_flags: list[str] = None,
    ) -> dict[str, object]:
        """Add or remove flags from messages."""
        adapter = self._get_adapter(self._config.account(account).provider)
        result = adapter.set_message_flags(
            account, message_ids, add_flags, remove_flags
        )
        self._audit(
            account,
            "set_flags",
            {"message_ids": message_ids, "add": add_flags, "remove": remove_flags},
        )
        return result

    def mark_read(self, account: str, message_ids: list[str]) -> dict[str, object]:
        """Mark messages as read (add \\Seen flag)."""
        return self.set_message_flags(account, message_ids, add_flags=["\\Seen"])

    def mark_unread(self, account: str, message_ids: list[str]) -> dict[str, object]:
        """Mark messages as unread (remove \\Seen flag)."""
        return self.set_message_flags(account, message_ids, remove_flags=["\\Seen"])

    def flag_messages(self, account: str, message_ids: list[str]) -> dict[str, object]:
        """Flag messages (add \\Flagged flag)."""
        return self.set_message_flags(account, message_ids, add_flags=["\\Flagged"])

    def unflag_messages(
        self, account: str, message_ids: list[str]
    ) -> dict[str, object]:
        """Unflag messages (remove \\Flagged flag)."""
        return self.set_message_flags(account, message_ids, remove_flags=["\\Flagged"])

    def batch_move(
        self, account: str, message_ids: list[str], destination: str
    ) -> dict[str, object]:
        """Move multiple messages to a folder."""
        adapter = self._get_adapter(self._config.account(account).provider)
        result = adapter.batch_move(account, message_ids, destination)
        self._audit(
            account,
            "batch_move",
            {"message_ids": message_ids, "destination": destination},
        )
        return result

    def batch_delete(self, account: str, message_ids: list[str]) -> dict[str, object]:
        """Move multiple messages to Trash."""
        adapter = self._get_adapter(self._config.account(account).provider)
        result = adapter.batch_delete(account, message_ids)
        self._audit(account, "batch_delete", {"message_ids": message_ids})
        return result


def _match_glob(pattern: str, value: str) -> bool:
    """Match a value against a glob pattern (supports * and ?), case-insensitive."""
    regex = re.escape(pattern).replace(r"\*", ".*").replace(r"\?", ".")
    return re.fullmatch(regex, value, re.IGNORECASE) is not None
