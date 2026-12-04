from __future__ import annotations

import pytest

from mailhub.config import (
    ConfigError,
    config_path,
    initialize_config,
    load_config,
    parse_config,
    save_config,
)


def test_config_path_uses_injected_base(tmp_path):
    assert config_path(tmp_path) == tmp_path / "mailhub" / "config.toml"


def test_initialize_config_creates_owner_only_template(tmp_path):
    path = tmp_path / "config" / "mailhub" / "config.toml"

    initialize_config(path)

    assert path.exists()
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert "[accounts.personal]" in path.read_text()


def test_load_config_accepts_supported_provider_capabilities(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(
        "[accounts.personal]\nprovider = 'graph'\ncapabilities = ['mail', 'calendar', 'tasks']\n"
    )

    config = load_config(path)

    assert config.account("personal").provider == "graph"
    assert config.account("personal").capabilities == frozenset(
        {"mail", "calendar", "tasks"}
    )


def test_imap_oauth_scope_is_loaded_and_saved(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(
        "[accounts.outlook]\n"
        "provider = 'imap'\n"
        "capabilities = ['mail']\n"
        "email = 'user@outlook.com'\n"
        "oauth_scope = 'https://outlook.office.com/IMAP.AccessAsUser.All offline_access'\n"
    )

    config = load_config(path)
    assert config.account("outlook").oauth_scope == (
        "https://outlook.office.com/IMAP.AccessAsUser.All offline_access"
    )

    save_config(config, path)
    assert (
        'oauth_scope = "https://outlook.office.com/IMAP.AccessAsUser.All offline_access"'
        in path.read_text()
    )


def test_account_drafts_folder_is_loaded_and_saved(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(
        "[accounts.personal]\n"
        "provider = 'imap'\n"
        "capabilities = ['mail']\n"
        "drafts_folder = 'INBOX.Drafts'\n"
    )

    config = load_config(path)
    assert config.account("personal").drafts_folder == "INBOX.Drafts"

    save_config(config, path)
    assert 'drafts_folder = "INBOX.Drafts"' in path.read_text()


def test_pool_settings_default_off_and_round_trip(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(
        "[accounts.personal]\n"
        "provider = 'imap'\n"
        "capabilities = ['mail']\n"
        "pool_enabled = true\n"
        "pool_max = 3\n"
    )

    config = load_config(path)
    account = config.account("personal")
    assert account.pool_enabled is True
    assert account.pool_max == 3

    save_config(config, path)
    saved = load_config(path).account("personal")
    assert saved.pool_enabled is True
    assert saved.pool_max == 3

    default = parse_config(
        {"accounts": {"inbox": {"provider": "imap", "capabilities": ["mail"]}}}
    ).account("inbox")
    assert default.pool_enabled is False
    assert default.pool_max == 1


@pytest.mark.parametrize("value", [0, 4, True, "2"])
def test_config_rejects_invalid_pool_max(value):
    with pytest.raises(ConfigError, match="pool_max"):
        parse_config(
            {
                "accounts": {
                    "inbox": {
                        "provider": "imap",
                        "capabilities": ["mail"],
                        "pool_max": value,
                    }
                }
            }
        )


@pytest.mark.parametrize("value", [1, "true", None])
def test_config_rejects_non_boolean_pool_enabled(value):
    with pytest.raises(ConfigError, match="pool_enabled"):
        parse_config(
            {
                "accounts": {
                    "inbox": {
                        "provider": "imap",
                        "capabilities": ["mail"],
                        "pool_enabled": value,
                    }
                }
            }
        )


def test_config_rejects_unsupported_provider_capability():
    with pytest.raises(ConfigError, match="does not support: tasks"):
        parse_config(
            {
                "accounts": {
                    "inbox": {"provider": "imap", "capabilities": ["mail", "tasks"]}
                }
            }
        )


def test_config_rejects_unknown_provider():
    with pytest.raises(ConfigError, match="unsupported provider"):
        parse_config(
            {"accounts": {"inbox": {"provider": "exchange", "capabilities": ["mail"]}}}
        )


def test_config_rejects_empty_capabilities():
    with pytest.raises(ConfigError, match="non-empty array"):
        parse_config({"accounts": {"inbox": {"provider": "gmail", "capabilities": []}}})
