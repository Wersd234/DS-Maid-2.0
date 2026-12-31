"""T02 core infrastructure tests: SQLite, Fernet crypto, persona and tags."""

from __future__ import annotations

import logging
import os
import re
import stat
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml
from cryptography.fernet import Fernet
from pydantic import SecretStr

from app.agent.tag_parser import (
    StreamTagBuffer,
    TagState,
    parse_tags,
    sanitize_for_tts,
)
from app.config import Settings
from app.core.crypto import (
    CredentialCipher,
    CredentialDecryptionError,
    CryptoKeyError,
    decrypt_sensitive_config,
    encrypt_sensitive_config,
    mask_secret,
    mask_sensitive_config,
    merge_config_preserving_secrets,
)
from app.core.database import (
    DATABASE_FILENAME,
    SCHEMA_VERSION,
    Database,
)
from app.core.event_bus import EventBus, EventBusClosedError
from app.core.persona import (
    DEFAULT_CARD_FILENAME,
    PersonaCardNotFoundError,
    PersonaChannelError,
    PersonaManager,
    PersonaValidationError,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
CARDS_DIR = REPO_ROOT / "data" / "character_cards"
DEFAULT_CARD_PATH = CARDS_DIR / DEFAULT_CARD_FILENAME

EXPECTED_TABLES = {
    "app_settings",
    "plugin_configs",
    "messages",
    "tool_audit_logs",
    "memories",
    "proactive_state",
}

EXPECTED_COLUMNS = {
    "app_settings": {"section", "config_json", "updated_at"},
    "plugin_configs": {
        "plugin_id",
        "plugin_type",
        "enabled",
        "risk_overrides",
        "config_json",
        "updated_at",
    },
    "messages": {
        "id",
        "session_id",
        "channel",
        "role",
        "content",
        "clean_text",
        "mood",
        "action",
        "tool_calls_json",
        "tool_call_id",
        "tool_name",
        "created_at",
    },
    "tool_audit_logs": {
        "id",
        "tool_name",
        "plugin_id",
        "risk_level",
        "arguments_json",
        "status",
        "result_summary",
        "error_message",
        "duration_ms",
        "created_at",
    },
    "memories": {
        "id",
        "category",
        "content",
        "importance",
        "source_channel",
        "enabled",
        "created_at",
        "updated_at",
    },
    "proactive_state": {"key", "value_text", "updated_at"},
}


@pytest.mark.asyncio
async def test_database_initialises_six_tables_with_wal_and_foreign_keys(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "maid.db")
    await db.initialize()
    try:
        rows = await db.fetchall(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' "
            "ORDER BY name"
        )
        assert {row["name"] for row in rows} == EXPECTED_TABLES

        for table, expected_columns in EXPECTED_COLUMNS.items():
            columns = {
                row["name"]
                for row in await db.fetchall(f"PRAGMA table_info({table})")
            }
            assert columns == expected_columns

        indexes = {
            row["name"]
            for row in await db.fetchall(
                "SELECT name FROM sqlite_master "
                "WHERE type = 'index' AND name LIKE 'idx_%'"
            )
        }
        assert indexes == {"idx_messages_session_time", "idx_tool_audit_time"}

        assert str(await db.fetchval("PRAGMA journal_mode")).lower() == "wal"
        assert int(await db.fetchval("PRAGMA foreign_keys")) == 1
        assert int(await db.fetchval("PRAGMA user_version")) == SCHEMA_VERSION

        await db.execute(
            "INSERT INTO plugin_configs (plugin_id, plugin_type, updated_at) "
            "VALUES (?, ?, ?)",
            ("harness", "builtin", "2026-01-01T00:00:00Z"),
        )
        row = await db.fetchone(
            "SELECT enabled, risk_overrides, config_json "
            "FROM plugin_configs WHERE plugin_id = ?",
            ("harness",),
        )
        assert row is not None
        assert row["enabled"] == 0
        assert row["risk_overrides"] == "{}"
        assert row["config_json"] == "{}"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_database_initialize_is_idempotent_and_transactions_rollback(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "maid.db")
    await db.initialize()
    await db.initialize()

    with pytest.raises(RuntimeError):
        async with db.transaction():
            await db.execute(
                "INSERT INTO app_settings (section, config_json, updated_at) "
                "VALUES (?, ?, ?)",
                ("llm", "{}", "2026-01-01T00:00:00Z"),
            )
            raise RuntimeError("force rollback")

    assert await db.fetchval("SELECT COUNT(*) FROM app_settings") == 0

    async with db.transaction():
        await db.execute(
            "INSERT INTO app_settings (section, config_json, updated_at) "
            "VALUES (?, ?, ?)",
            ("llm", "{}", "2026-01-01T00:00:00Z"),
        )
    assert await db.fetchval("SELECT COUNT(*) FROM app_settings") == 1

    path = db.path
    await db.close()
    assert db.closed

    reopened = Database(path)
    await reopened.initialize()
    try:
        assert str(await reopened.fetchval("PRAGMA journal_mode")).lower() == "wal"
        assert await reopened.fetchval("SELECT COUNT(*) FROM app_settings") == 1
    finally:
        await reopened.close()


def test_fern_key_generation_reuse_roundtrip_and_mask(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    key_file = tmp_path / ".master.key"
    cipher = CredentialCipher(key_file=key_file)
    assert key_file.is_file()
    assert len(key_file.read_bytes()) == len(Fernet.generate_key())
    if os.name != "nt":
        assert stat.S_IMODE(key_file.stat().st_mode) == 0o600

    secret = "super-secret-1234"
    token = cipher.encrypt(secret)
    assert secret not in token
    assert cipher.decrypt(token) == secret

    second = CredentialCipher(key_file=key_file)
    assert second.decrypt(token) == secret

    assert mask_secret(secret) == "****1234"
    assert mask_secret("abc") == "****"
    assert mask_secret("") == ""
    assert mask_secret(None) == ""
    assert secret not in caplog.text


def test_master_key_from_environment_takes_precedence(tmp_path: Path) -> None:
    key_file = tmp_path / ".master.key"
    cipher = CredentialCipher(
        master_key=Fernet.generate_key().decode("ascii"),
        key_file=key_file,
    )
    assert not key_file.exists()
    token = cipher.encrypt("env-secret")
    assert cipher.decrypt(token) == "env-secret"


def test_invalid_key_and_ciphertext_errors_do_not_echo_secrets() -> None:
    invalid_key = "not-a-valid-fernet-key"
    with pytest.raises(CryptoKeyError) as excinfo:
        CredentialCipher(master_key=invalid_key)
    assert invalid_key not in str(excinfo.value)

    cipher = CredentialCipher(key_file=None)
    with pytest.raises(CredentialDecryptionError) as excinfo:
        cipher.decrypt("not-a-valid-token")
    assert "not-a-valid-token" not in str(excinfo.value)


def test_encrypted_config_uses_marker_and_api_masks(tmp_path: Path) -> None:
    cipher = CredentialCipher(key_file=tmp_path / ".master.key")
    secret = "super-secret-1234"
    encrypted = encrypt_sensitive_config(
        {
            "api_key": secret,
            "model": "qwen2.5:14b",
            "nested": {"app_password": "nested-password-9876"},
        },
        cipher,
    )
    assert set(encrypted["api_key"]) == {"__enc__"}
    assert cipher.decrypt_secret(encrypted["api_key"]) == secret
    assert set(encrypted["nested"]["app_password"]) == {"__enc__"}
    assert encrypted["model"] == "qwen2.5:14b"

    masked = mask_sensitive_config(encrypted, cipher)
    assert masked["api_key"] == {"configured": True, "masked": "****1234"}
    assert masked["nested"]["app_password"] == {
        "configured": True,
        "masked": "****9876",
    }
    assert masked["model"] == "qwen2.5:14b"
    assert secret not in str(masked)


def test_merge_preserves_existing_ciphertext_for_null_empty_and_mask(
    tmp_path: Path,
) -> None:
    cipher = CredentialCipher(key_file=tmp_path / ".master.key")
    secret = "super-secret-1234"
    stored = encrypt_sensitive_config(
        {
            "api_key": secret,
            "model": "old-model",
            "nested": {
                "app_password": "nested-password-9876",
                "region": "home",
            },
        },
        cipher,
    )
    token = stored["api_key"]["__enc__"]

    placeholders = (
        None,
        "",
        "****1234",
        {"configured": True, "masked": "****1234"},
        {"configured": False, "masked": ""},
    )
    for placeholder in placeholders:
        merged = merge_config_preserving_secrets(
            stored,
            {
                "api_key": placeholder,
                "model": "new-model",
                "nested": {"app_password": ""},
            },
            cipher,
        )
        assert merged["api_key"] == {"__enc__": token}
        assert cipher.decrypt_secret(merged["api_key"]) == secret
        assert merged["model"] == "new-model"
        assert (
            decrypt_sensitive_config(merged, cipher)["nested"]["app_password"]
            == "nested-password-9876"
        )
        assert merged["nested"]["region"] == "home"

    # Partial updates must keep fields omitted from the payload.
    untouched = merge_config_preserving_secrets(stored, {}, cipher)
    assert untouched["api_key"] == stored["api_key"]
    assert untouched["model"] == "old-model"

    # A real plaintext update replaces the ciphertext.
    updated = merge_config_preserving_secrets(
        stored,
        {"api_key": "new-secret-5678"},
        cipher,
    )
    assert updated["api_key"]["__enc__"] != token
    assert cipher.decrypt_secret(updated["api_key"]) == "new-secret-5678"
    assert mask_sensitive_config(updated, cipher)["api_key"] == {
        "configured": True,
        "masked": "****5678",
    }


def test_merge_preserves_secrets_inside_lists(tmp_path: Path) -> None:
    cipher = CredentialCipher(key_file=tmp_path / ".master.key")
    stored = encrypt_sensitive_config(
        {"servers": [{"bot_token": "old-token-9999"}]},
        cipher,
    )
    merged = merge_config_preserving_secrets(
        stored,
        {"servers": [{"bot_token": "****9999"}]},
        cipher,
    )
    assert (
        decrypt_sensitive_config(merged, cipher)["servers"][0]["bot_token"]
        == "old-token-9999"
    )


def test_crypto_operations_never_log_plaintext(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    cipher = CredentialCipher(key_file=tmp_path / ".master.key")
    secret = "plaintext-must-not-be-logged-9876"
    encrypted = cipher.encrypt_secret(secret)
    cipher.decrypt_secret(encrypted)
    mask_sensitive_config({"api_key": encrypted}, cipher)
    merge_config_preserving_secrets(
        {"api_key": encrypted},
        {"api_key": secret},
        cipher,
    )
    assert secret not in caplog.text


@pytest.mark.asyncio
async def test_event_bus_fanout_isolates_failures_and_cancels() -> None:
    bus = EventBus()
    seen: list[tuple[str, str, str]] = []

    async def async_handler(event) -> None:
        seen.append(("async", event.type, event.payload["mood"]))

    def sync_handler(event) -> None:
        seen.append(("sync", event.type, event.payload["mood"]))

    def broken_handler(event) -> None:
        raise RuntimeError("boom")

    bus.subscribe("avatar.state", broken_handler)
    subscription = bus.subscribe("avatar.state", async_handler)
    bus.subscribe("*", sync_handler)

    event = await bus.publish("avatar.state", {"mood": "happy"})
    assert event.type == "avatar.state"
    assert event.payload == {"mood": "happy"}
    wire = event.to_wire()
    assert wire["type"] == "avatar.state"
    assert wire["payload"] == {"mood": "happy"}
    assert wire["ts"]
    assert ("async", "avatar.state", "happy") in seen
    assert ("sync", "avatar.state", "happy") in seen

    subscription.cancel()
    assert not subscription.active
    seen.clear()
    await bus.publish("avatar.state", {"mood": "pout"})
    assert ("async", "avatar.state", "pout") not in seen
    assert ("sync", "avatar.state", "pout") in seen

    bus.close()
    assert bus.closed
    with pytest.raises(EventBusClosedError):
        await bus.publish("avatar.state", {"mood": "normal"})


@pytest.mark.asyncio
async def test_persona_manager_loads_default_card_and_builds_prompt() -> None:
    manager = PersonaManager(CARDS_DIR)
    card = await manager.load_default()

    assert card.meta.card_id == "deepseek_whale_maid_v1"
    assert card.meta.name == "深汐 (DeepSeek 鲸鱼娘)"
    assert card.avatar_binding.tts.provider == "jingjing_breeze"
    assert (
        card.avatar_binding.tts.jingjing_breeze.mood_to_style["happy"].cfg_scale
        == 2.0
    )
    for block in (
        "meta",
        "identity",
        "personality",
        "channel_styles",
        "prompts",
        "triggers",
        "avatar_binding",
    ):
        assert getattr(card, block) is not None

    prompt = manager.build_system_prompt(
        "web_voice",
        "主人",
        ["喜欢红茶", "晚上十一点睡觉"],
        "书桌旁有人",
    )
    assert "{{" not in prompt
    assert card.meta.name in prompt
    assert "喜欢红茶" in prompt
    assert "晚上十一点睡觉" in prompt
    assert "书桌旁有人" not in prompt
    assert card.channel_styles.web_voice.instruction.strip() not in prompt
    assert "web_voice" not in prompt
    assert re.search(
        r"\d{4}-\d{2}-\d{2} \d{2}:\d{2} 星期[一二三四五六日]",
        prompt,
    ) is None
    assert manager.channel_instruction("web_voice") == (
        card.channel_styles.web_voice.instruction.strip()
    )


@pytest.mark.asyncio
async def test_persona_prompt_time_channel_aliases_and_defaults() -> None:
    fixed_now = datetime(
        2026,
        12,
        29,
        16,
        9,
        tzinfo=timezone(timedelta(hours=8), "CST"),
    )
    manager = PersonaManager(
        CARDS_DIR,
        timezone="",
        now_fn=lambda: fixed_now,
    )
    card = await manager.load_default()

    prompt = manager.build_system_prompt("im_discord", "", [], None)
    assert "2026-12-29 16:09 星期二" not in prompt
    assert "im_chat" not in prompt
    assert card.channel_styles.im_chat.instruction.strip() not in prompt
    assert card.identity.default_user_title in prompt
    assert "（暂无长期记忆）" in prompt
    assert "（暂无视觉环境摘要）" not in prompt
    assert manager.channel_instruction("im_discord") == (
        card.channel_styles.im_chat.instruction.strip()
    )

    with pytest.raises(PersonaChannelError):
        manager.build_system_prompt("unknown-channel", "主人", [], None)


@pytest.mark.asyncio
async def test_timezone_defaults_follow_tz_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TZ", "Australia/Sydney")
    settings = Settings(_env_file=None)
    assert settings.tz == "Australia/Sydney"

    fixed_now = datetime(
        2026,
        12,
        29,
        5,
        9,
        tzinfo=UTC,
    )
    manager = PersonaManager(
        CARDS_DIR,
        now_fn=lambda: fixed_now,
    )
    await manager.load_default()
    prompt = manager.build_system_prompt("web_voice", "", [], None)
    # The system prefix must not embed the time; the orchestrator owns the
    # timestamp on the newest user message.
    assert "2026-12-29 16:09" not in prompt
    assert "当前时间" not in prompt


@pytest.mark.asyncio
async def test_persona_hot_reload_and_invalid_reload_keeps_previous_card(
    tmp_path: Path,
) -> None:
    data = yaml.safe_load(DEFAULT_CARD_PATH.read_text(encoding="utf-8"))
    data["meta"]["name"] = "热更新鲸鱼娘"
    data["channel_styles"]["web_voice"]["instruction"] = "热更新后的语音指令。"
    card_path = tmp_path / "deepseek_maid.yaml"
    card_path.write_text(
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )

    bus = EventBus()
    reloaded_events = []
    bus.subscribe("persona.reloaded", lambda event: reloaded_events.append(event))
    manager = PersonaManager(tmp_path, event_bus=bus)

    first = await manager.load_default()
    assert first.meta.name == "热更新鲸鱼娘"
    assert "热更新后的语音指令" in manager.channel_instruction(
        "web_voice",
    )
    assert "热更新后的语音指令" not in manager.build_system_prompt(
        "web_voice",
        "主人",
        [],
        None,
    )
    assert reloaded_events
    assert reloaded_events[-1].payload["card_id"] == "deepseek_whale_maid_v1"

    # Reloading by meta.card_id must resolve the right YAML file.
    data["meta"]["name"] = "第二次热更新"
    card_path.write_text(
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    reloaded = await manager.reload("deepseek_whale_maid_v1")
    assert reloaded.meta.name == "第二次热更新"
    assert manager.active_filename == "deepseek_maid.yaml"

    # An invalid card must not replace the active card.
    invalid_data = dict(data)
    invalid_data.pop("avatar_binding")
    (tmp_path / "bad.yaml").write_text(
        yaml.safe_dump(invalid_data, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    with pytest.raises(PersonaValidationError):
        await manager.reload("bad.yaml")
    assert manager.card is not None
    assert manager.card.meta.name == "第二次热更新"
    assert manager.active_filename == "deepseek_maid.yaml"

    with pytest.raises(PersonaCardNotFoundError):
        await manager.reload("../deepseek_maid.yaml")


def test_parse_tags_validates_whitelist_and_downgrades_invalid() -> None:
    parsed = parse_tags("[mood:happy][action:bow]  主人好")
    assert parsed.mood == "happy"
    assert parsed.action == "bow"
    assert parsed.clean_text == "主人好"

    parsed = parse_tags("[mood:angry][action:dance]主人好")
    assert parsed.mood == "normal"
    assert parsed.action == "none"
    assert parsed.clean_text == "主人好"

    parsed = parse_tags("  你好主人")
    assert parsed.mood == "normal"
    assert parsed.action == "none"
    assert parsed.clean_text == "你好主人"


def test_parse_chinese_synonym_tags_and_stream_never_leak() -> None:
    parsed = parse_tags("[mood:困][action:待机]三点四十八了")
    assert parsed.mood == "sleepy"
    assert parsed.action == "none"
    assert parsed.clean_text == "三点四十八了"
    assert "mood" not in parsed.clean_text
    assert "action" not in parsed.clean_text

    text = "[mood:困][action:待机]三点四十八了"
    for split in range(len(text) + 1):
        states: list[TagState] = []
        buffer = StreamTagBuffer(states.append)
        delta = (
            buffer.feed(text[:split])
            + buffer.feed(text[split:])
            + buffer.flush()
        )
        assert delta == "三点四十八了"
        assert buffer.clean_text == "三点四十八了"
        assert states == [TagState("sleepy", "none")]
    assert sanitize_for_tts(text, "edge_tts") == "三点四十八了"
    assert sanitize_for_tts(text, "jingjing_breeze") == "三点四十八了"

    invalid = parse_tags("[mood: 完全非法 ][action: ???]你好")
    assert invalid.mood == "normal"
    assert invalid.action == "none"
    assert invalid.clean_text == "你好"
    assert sanitize_for_tts(
        "[mood: 完全非法 ][action: ???]你好",
        "edge_tts",
    ) == "你好"


def test_stream_tag_buffer_handles_truncated_mood_prefix() -> None:
    states: list[TagState] = []
    buffer = StreamTagBuffer(states.append)
    assert buffer.feed("[mood:hap") == ""
    assert states == []
    assert buffer.feed("py][action:bo") == ""
    assert states == []
    assert buffer.feed("w]主人") == "主人"
    assert states == [TagState("happy", "bow")]
    assert buffer.feed("，你好") == "，你好"
    assert buffer.flush() == ""
    assert buffer.clean_text == "主人，你好"
    assert buffer.state_resolved


def test_stream_tag_buffer_survives_every_split_position() -> None:
    text = "[mood:happy][action:bow]主人[笑]好"
    for split in range(len(text) + 1):
        states: list[TagState] = []
        buffer = StreamTagBuffer(states.append)
        delta = (
            buffer.feed(text[:split])
            + buffer.feed(text[split:])
            + buffer.flush()
        )
        assert delta == "主人[笑]好"
        assert states == [TagState("happy", "bow")]


def test_stream_tag_buffer_default_state_inline_events_and_incomplete_flush() -> None:
    states: list[TagState] = []
    buffer = StreamTagBuffer(states.append)
    assert buffer.feed("你好 ") == "你好 "
    assert states == [TagState("normal", "none")]
    assert buffer.feed("[笑]") == "[笑]"
    assert buffer.flush() == ""
    assert buffer.clean_text == "你好 [笑]"

    states = []
    buffer = StreamTagBuffer(states.append)
    assert buffer.feed("[mood:happy]") == ""
    assert states == []
    assert buffer.feed("[笑]主人") == "[笑]主人"
    assert states == [TagState("happy", "none")]

    states = []
    buffer = StreamTagBuffer(states.append)
    assert buffer.feed("[mood:hap") == ""
    assert buffer.flush() == ""
    assert states == [TagState("normal", "none")]
    assert buffer.clean_text == ""
    with pytest.raises(RuntimeError):
        buffer.feed("x")

    states = []
    buffer = StreamTagBuffer(states.append)
    assert buffer.feed("[action:bow]好的") == "好的"
    assert states == [TagState("normal", "bow")]


def test_sanitize_for_tts_provider_specific_inline_events() -> None:
    raw = (
        "[mood:happy][action:bow]**主人**，[笑]请看 `red tea` "
        "https://example.com/a?b=1 和 [红茶](https://example.com/tea)\n\n"
        "[叹气] #标题"
    )

    breeze = sanitize_for_tts(raw, "jingjing_breeze")
    assert "[mood:" not in breeze
    assert "[action:" not in breeze
    assert "*" not in breeze
    assert "`" not in breeze
    assert "#" not in breeze
    assert "https://example.com" not in breeze
    assert "[笑]" in breeze
    assert "[叹气]" in breeze
    assert "主人" in breeze
    assert "红茶" in breeze
    assert "  " not in breeze

    edge = sanitize_for_tts(raw, "edge_tts")
    assert "[mood:" not in edge
    assert "[action:" not in edge
    assert "[笑]" not in edge
    assert "[叹气]" not in edge
    assert "https://example.com" not in edge
    assert "*" not in edge
    assert "  " not in edge

    assert sanitize_for_tts("你好 [mood:happy] 世界", "edge_tts") == "你好 世界"
    assert sanitize_for_tts("你好 [mood:happy", "edge_tts") == "你好"
    assert sanitize_for_tts("", "edge_tts") == ""


@pytest.mark.asyncio
async def test_lifespan_initialises_database_and_default_persona(
    tmp_path: Path,
) -> None:
    from app.main import create_app

    settings = Settings(
        data_dir=tmp_path / "data",
        character_cards_dir=CARDS_DIR,
        assets_dir=tmp_path / "assets",
        models_cache_dir=tmp_path / "models_cache",
        maid_master_key=SecretStr(""),
    )
    app = create_app(settings)

    async with app.router.lifespan_context(app):
        db = app.state.db
        assert isinstance(db, Database)
        assert db.connected
        assert (tmp_path / "data" / "db" / DATABASE_FILENAME).is_file()
        assert (tmp_path / "data" / "db" / ".master.key").is_file()
        assert app.state.persona.card is not None
        assert app.state.persona.active_card_id == "deepseek_whale_maid_v1"
        assert app.state.event_bus is not None
        assert not app.state.event_bus.closed
        assert app.state.crypto is not None

        tables = {
            row["name"]
            for row in await db.fetchall(
                "SELECT name FROM sqlite_master "
                "WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            )
        }
        assert tables == EXPECTED_TABLES

    assert db.closed
