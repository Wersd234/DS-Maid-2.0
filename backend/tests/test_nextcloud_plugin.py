"""T10 tests: Nextcloud CalDAV/WebDAV plugin with mocked clients."""

from __future__ import annotations

import io
import logging
import ssl
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import icalendar
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.core.crypto import CredentialCipher
from app.core.database import Database
from app.core.event_bus import EventBus
from app.core.settings_store import (
    SettingsStore,
    SettingsValidationError,
)
from app.main import create_app
from app.tools.nextcloud_plugin import (
    NextcloudConfig,
    NextcloudError,
    NextcloudPlugin,
)
from app.tools.registry import RiskLevel, ToolRegistry

REPO_ROOT = Path(__file__).resolve().parents[2]
CARD_PATH = REPO_ROOT / "data" / "character_cards" / "deepseek_maid.yaml"
CARD_TEXT = CARD_PATH.read_text(encoding="utf-8")
TZ = ZoneInfo("Asia/Shanghai")


def _settings(tmp_path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "_env_file": None,
        "data_dir": tmp_path / "data",
        "character_cards_dir": tmp_path / "character_cards",
        "assets_dir": tmp_path / "assets",
        "models_cache_dir": tmp_path / "models_cache",
        "host_proc": tmp_path / "host_proc",
        "host_sys": tmp_path / "host_sys",
        "host_rootfs": tmp_path / "host_rootfs",
        "docker_proxy_url": "",
        "maid_master_key": "",
        "default_llm_base_url": "http://llm.invalid/v1",
        "default_llm_api_key": "test-key",
        "default_llm_model": "test-model",
        "ezviz_ip": "",
        "ezviz_verification_code": "",
        "ezviz_user": "admin",
        "enable_audio_wake": False,
        "enable_vision": False,
    }
    values.update(overrides)
    for key in ("host_proc", "host_sys", "host_rootfs"):
        values[key] = str(values[key])
    settings = Settings(**values)
    settings.character_cards_dir.mkdir(parents=True, exist_ok=True)
    (settings.character_cards_dir / "deepseek_maid.yaml").write_text(
        CARD_TEXT,
        encoding="utf-8",
    )
    return settings


def _config(**overrides: Any) -> NextcloudConfig:
    values: dict[str, Any] = {
        "base_url": "https://cloud.example/",
        "username": "maid@example.com",
        "app_password": "super-secret-app-password",
        "default_calendar": "Personal",
        "notes_dir": "/Notes",
        "enabled": True,
    }
    values.update(overrides)
    return NextcloudConfig(**values)


class ThreadRecorder:
    def __init__(self) -> None:
        self.ids: list[int] = []

    def record(self) -> None:
        self.ids.append(threading.get_ident())


class FakeCalendarResource:
    def __init__(self, component: Any) -> None:
        self._component = component
        self.deleted = False

    def get_icalendar_component(self) -> Any:
        return self._component

    def delete(self) -> None:
        self.deleted = True


def _event_resource(
    uid: str,
    summary: str,
    start: datetime,
    end: datetime,
    *,
    location: str | None = None,
    description: str | None = None,
) -> FakeCalendarResource:
    component = icalendar.Event()
    component.add("uid", uid)
    component.add("summary", summary)
    component.add("dtstart", start)
    component.add("dtend", end)
    if location:
        component.add("location", location)
    if description:
        component.add("description", description)
    return FakeCalendarResource(component)


def _todo_resource(
    uid: str,
    summary: str,
    status: str,
    *,
    due: datetime | None = None,
) -> FakeCalendarResource:
    component = icalendar.Todo()
    component.add("uid", uid)
    component.add("summary", summary)
    component.add("status", status)
    if due is not None:
        component.add("due", due)
    return FakeCalendarResource(component)


class FakeCalendar:
    def __init__(
        self,
        name: str,
        *,
        events: list[FakeCalendarResource] | None = None,
        todos: list[FakeCalendarResource] | None = None,
        recorder: ThreadRecorder | None = None,
    ) -> None:
        self._name = name
        self._events = list(events or [])
        self._todos = list(todos or [])
        self.recorder = recorder or ThreadRecorder()
        self.added_events: list[FakeCalendarResource] = []
        self.added_todos: list[FakeCalendarResource] = []

    def _record(self) -> None:
        self.recorder.record()

    def get_display_name(self) -> str:
        self._record()
        return self._name

    def date_search(
        self,
        start: datetime,
        end: datetime,
    ) -> list[FakeCalendarResource]:
        del start, end
        self._record()
        return list(self._events)

    def add_event(self, ical: str) -> FakeCalendarResource:
        self._record()
        parsed = icalendar.Calendar.from_ical(ical)
        components = list(parsed.walk("VEVENT"))
        if not components:
            raise ValueError("missing VEVENT")
        resource = FakeCalendarResource(components[0])
        self._events.append(resource)
        self.added_events.append(resource)
        return resource

    def add_todo(self, ical: str) -> FakeCalendarResource:
        self._record()
        parsed = icalendar.Calendar.from_ical(ical)
        components = list(parsed.walk("VTODO"))
        if not components:
            raise ValueError("missing VTODO")
        resource = FakeCalendarResource(components[0])
        self._todos.append(resource)
        self.added_todos.append(resource)
        return resource

    def todos(self) -> list[FakeCalendarResource]:
        self._record()
        return list(self._todos)

    def get_event_by_uid(
        self,
        uid: str,
    ) -> FakeCalendarResource:
        self._record()
        for resource in self._events:
            component = resource.get_icalendar_component()
            if str(component.get("uid")) == uid:
                return resource
        raise KeyError(uid)


class FakePrincipal:
    def __init__(
        self,
        calendars: list[FakeCalendar],
        recorder: ThreadRecorder,
    ) -> None:
        self._calendars = calendars
        self.recorder = recorder

    def calendars(self) -> list[FakeCalendar]:
        self.recorder.record()
        return list(self._calendars)


class FakeCaldavClient:
    def __init__(
        self,
        calendars: list[FakeCalendar],
        recorder: ThreadRecorder,
        *,
        error: Exception | None = None,
    ) -> None:
        self._calendars = calendars
        self.recorder = recorder
        self._error = error
        self.closed = False

    def principal(self) -> FakePrincipal:
        self.recorder.record()
        if self._error is not None:
            raise self._error
        return FakePrincipal(self._calendars, self.recorder)

    def close(self) -> None:
        self.closed = True


class FakeCaldavFactory:
    def __init__(
        self,
        client: FakeCaldavClient,
        recorder: ThreadRecorder,
    ) -> None:
        self.client = client
        self.recorder = recorder
        self.calls: list[dict[str, Any]] = []

    def __call__(self, **kwargs: Any) -> FakeCaldavClient:
        self.recorder.record()
        self.calls.append(kwargs)
        return self.client


class FakeWebdavClient:
    def __init__(
        self,
        recorder: ThreadRecorder,
        *,
        files: dict[str, str] | None = None,
        dirs: set[str] | None = None,
    ) -> None:
        self.recorder = recorder
        self.files = {
            key.strip("/"): value
            for key, value in (files or {}).items()
        }
        self.dirs = {
            value.strip("/") for value in (dirs or set())
        }

    def _record(self) -> None:
        self.recorder.record()

    def exists(self, path: str) -> bool:
        self._record()
        normalized = path.strip("/")
        return (
            normalized == ""
            or normalized in self.files
            or normalized in self.dirs
        )

    def mkdir(self, path: str) -> None:
        self._record()
        self.dirs.add(path.strip("/"))

    def ls(
        self,
        path: str,
        detail: bool = True,
    ) -> list[Any]:
        self._record()
        root = path.strip("/")
        prefix = f"{root}/" if root else ""
        children: dict[str, dict[str, Any]] = {}
        for candidate in self.dirs:
            if not candidate.startswith(prefix):
                continue
            rest = candidate[len(prefix):]
            if not rest:
                continue
            head = rest.split("/", 1)[0]
            child = prefix + head
            children[child] = {
                "name": child,
                "type": "directory",
            }
        for candidate in self.files:
            if not candidate.startswith(prefix):
                continue
            rest = candidate[len(prefix):]
            if not rest:
                continue
            head = rest.split("/", 1)[0]
            if "/" in rest:
                child = prefix + head
                children.setdefault(
                    child,
                    {"name": child, "type": "directory"},
                )
            else:
                children[candidate] = {
                    "name": candidate,
                    "type": "file",
                }
        if detail:
            return list(children.values())
        return list(children.keys())

    @contextmanager
    def open(
        self,
        path: str,
        mode: str = "r",
        encoding: str | None = None,
    ):
        del encoding
        self._record()
        normalized = path.strip("/")
        if normalized not in self.files:
            raise FileNotFoundError(normalized)
        content = self.files[normalized]
        if mode == "rb":
            yield io.BytesIO(content.encode("utf-8"))
        else:
            yield io.StringIO(content)

    def upload_fileobj(
        self,
        file_obj: Any,
        to_path: str,
        overwrite: bool = False,
        **kwargs: Any,
    ) -> None:
        del overwrite, kwargs
        self._record()
        data = file_obj.read()
        if isinstance(data, bytes):
            data = data.decode("utf-8")
        self.files[to_path.strip("/")] = str(data)


class FakeWebdavFactory:
    def __init__(
        self,
        client: FakeWebdavClient,
        recorder: ThreadRecorder,
    ) -> None:
        self.client = client
        self.recorder = recorder
        self.calls: list[dict[str, Any]] = []

    def __call__(self, **kwargs: Any) -> FakeWebdavClient:
        self.recorder.record()
        self.calls.append(kwargs)
        return self.client


class FakeOrchestrator:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def handle_user_message(
        self,
        text: str,
        channel: str,
        session_id: str = "main",
        stream: bool = True,
        **kwargs: Any,
    ) -> None:
        self.calls.append(
            {
                "text": text,
                "channel": channel,
                "session_id": session_id,
                "stream": stream,
                **kwargs,
            }
        )


def test_nextcloud_tool_definitions_and_risk_levels() -> None:
    plugin = NextcloudPlugin(config=_config())
    registry = ToolRegistry()
    plugin.register(registry)

    expected = {
        "calendar_list_events": RiskLevel.L1,
        "calendar_create_event": RiskLevel.L2,
        "calendar_delete_event": RiskLevel.L3,
        "tasks_list_todos": RiskLevel.L1,
        "tasks_add_todo": RiskLevel.L2,
        "files_search_or_append_note": RiskLevel.L2,
    }
    for name, risk in expected.items():
        definition = registry.get(name)
        assert definition is not None
        assert definition.plugin_id == "nextcloud"
        assert definition.default_risk == risk
        assert registry.effective_risk(name) == risk

    names = {
        item["function"]["name"]
        for item in registry.openai_tools()
    }
    assert set(expected) <= names


@pytest.mark.asyncio
async def test_calendar_crud_and_delete_is_l3() -> None:
    now = datetime(2026, 12, 30, 9, 0, tzinfo=TZ)
    recorder = ThreadRecorder()
    existing = _event_resource(
        "existing-1",
        "Standup",
        now + timedelta(hours=1),
        now + timedelta(hours=2),
        location="Room A",
    )
    calendar = FakeCalendar(
        "Personal",
        events=[existing],
        recorder=recorder,
    )
    caldav_factory = FakeCaldavFactory(
        FakeCaldavClient([calendar], recorder),
        recorder,
    )
    plugin = NextcloudPlugin(
        config=_config(),
        caldav_client_factory=caldav_factory,
        timezone="Asia/Shanghai",
    )
    registry = ToolRegistry()
    plugin.register(registry)
    loop_thread = threading.get_ident()

    listed = await registry.call_tool(
        "calendar_list_events",
        {
            "start_iso": now.isoformat(),
            "end_iso": (now + timedelta(days=1)).isoformat(),
        },
    )
    assert listed["status"] == "ok"
    assert listed["calendar"] == "Personal"
    assert listed["count"] == 1
    assert listed["events"][0]["title"] == "Standup"
    assert listed["events"][0]["location"] == "Room A"

    created = await registry.call_tool(
        "calendar_create_event",
        {
            "title": "New event",
            "start_iso": (now + timedelta(hours=3)).isoformat(),
            "end_iso": (now + timedelta(hours=4)).isoformat(),
            "location": "Room B",
            "description": "Created by test",
        },
    )
    assert created["status"] == "ok"
    assert created["calendar"] == "Personal"
    assert len(calendar.added_events) == 1
    component = calendar.added_events[0].get_icalendar_component()
    assert str(component.get("summary")) == "New event"
    assert component.get("dtstart").params["TZID"] == "Asia/Shanghai"
    assert str(component.get("uid")) == created["uid"]

    listed_again = await registry.call_tool(
        "calendar_list_events",
        {
            "start_iso": now.isoformat(),
            "end_iso": (now + timedelta(days=1)).isoformat(),
        },
    )
    assert listed_again["count"] == 2

    deleted = await registry.call_tool(
        "calendar_delete_event",
        {"event_uid": created["uid"]},
    )
    assert deleted["status"] == "ok"
    assert deleted["deleted"] is True
    assert calendar.added_events[0].deleted is True
    assert (
        registry.effective_risk("calendar_delete_event")
        == RiskLevel.L3
    )
    assert recorder.ids
    assert all(
        thread_id != loop_thread for thread_id in recorder.ids
    )


@pytest.mark.asyncio
async def test_tasks_list_and_add_todo() -> None:
    now = datetime(2026, 12, 30, 9, 0, tzinfo=TZ)
    recorder = ThreadRecorder()
    open_todo = _todo_resource(
        "todo-open",
        "Buy milk",
        "NEEDS-ACTION",
        due=now + timedelta(hours=2),
    )
    done_todo = _todo_resource(
        "todo-done",
        "Done",
        "COMPLETED",
        due=now,
    )
    calendar = FakeCalendar(
        "Personal",
        todos=[open_todo, done_todo],
        recorder=recorder,
    )
    plugin = NextcloudPlugin(
        config=_config(),
        caldav_client_factory=FakeCaldavFactory(
            FakeCaldavClient([calendar], recorder),
            recorder,
        ),
    )

    listed = await plugin.tasks_list_todos()
    assert listed["status"] == "ok"
    assert listed["count"] == 1
    assert listed["todos"][0]["title"] == "Buy milk"

    all_todos = await plugin.tasks_list_todos("all")
    assert all_todos["count"] == 2

    added = await plugin.tasks_add_todo(
        "New todo",
        due_iso=(now + timedelta(days=1)).isoformat(),
    )
    assert added["status"] == "ok"
    assert added["title"] == "New todo"
    assert len(calendar.added_todos) == 1
    component = calendar.added_todos[0].get_icalendar_component()
    assert str(component.get("summary")) == "New todo"
    assert str(component.get("status")) == "NEEDS-ACTION"
    assert component.get("due") is not None

    after_add = await plugin.tasks_list_todos("all")
    assert after_add["count"] == 3


@pytest.mark.asyncio
async def test_notes_search_append_and_path_traversal() -> None:
    now = datetime(2026, 12, 30, 9, 0, tzinfo=TZ)
    recorder = ThreadRecorder()
    webdav = FakeWebdavClient(
        recorder,
        dirs={"Notes"},
        files={
            "Notes/2026-12-01.md": "hello world",
            "Notes/other.txt": "HELLO again",
            "Notes/ignore.bin": "hello",
            "Notes/sub/nested.md": "nested hello",
        },
    )
    webdav_factory = FakeWebdavFactory(webdav, recorder)
    plugin = NextcloudPlugin(
        config=_config(),
        webdav_client_factory=webdav_factory,
        now_fn=lambda: now,
    )
    loop_thread = threading.get_ident()

    listed = await plugin.files_search_or_append_note(
        "search",
        "hello",
    )
    assert listed["status"] == "ok"
    assert listed["count"] == 3
    paths = {item["path"] for item in listed["results"]}
    assert paths == {
        "Notes/2026-12-01.md",
        "Notes/other.txt",
        "Notes/sub/nested.md",
    }
    assert "ignore.bin" not in {
        item["path"] for item in listed["results"]
    }

    first = await plugin.files_search_or_append_note(
        "append",
        "first line",
        "2026-12-30.md",
    )
    assert first["created"] is True
    assert first["path"] == "Notes/2026-12-30.md"
    assert webdav.files["Notes/2026-12-30.md"] == "first line"

    second = await plugin.files_search_or_append_note(
        "append",
        "second line",
        "2026-12-30.md",
    )
    assert second["created"] is False
    assert (
        webdav.files["Notes/2026-12-30.md"]
        == "first line\nsecond line"
    )

    daily = await plugin.files_search_or_append_note(
        "append",
        "daily note",
    )
    assert daily["filename"] == "2026-12-30.md"
    assert (
        webdav.files["Notes/2026-12-30.md"]
        == "first line\nsecond line\ndaily note"
    )

    with pytest.raises(NextcloudError):
        await plugin.files_search_or_append_note(
            "append",
            "evil",
            "../evil.md",
        )
    with pytest.raises(NextcloudError):
        await plugin.files_search_or_append_note(
            "append",
            "evil",
            "sub/evil.md",
        )
    assert not any(
        "evil" in path for path in webdav.files
    )
    assert webdav_factory.calls
    assert webdav_factory.calls[0]["base_url"] == (
        "https://cloud.example/remote.php/dav/files/"
        "maid%40example.com/"
    )
    assert webdav_factory.calls[0]["timeout"] == 10
    assert webdav_factory.calls[0]["verify"] is True
    assert webdav_factory.calls[0]["auth"] == (
        "maid@example.com",
        "super-secret-app-password",
    )
    assert recorder.ids
    assert all(
        thread_id != loop_thread for thread_id in recorder.ids
    )


@pytest.mark.asyncio
async def test_reminders_dedupe_lookahead_and_dnd(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "db" / "nextcloud.db")
    await db.initialize()
    try:
        now = datetime(2026, 12, 30, 9, 0, tzinfo=TZ)
        recorder = ThreadRecorder()
        due_start = now + timedelta(minutes=10)
        due_event = _event_resource(
            "due-1",
            "Team sync",
            due_start,
            due_start + timedelta(minutes=30),
            location="Meeting room",
        )
        far_start = now + timedelta(minutes=18)
        far_event = _event_resource(
            "far-1",
            "Later",
            far_start,
            far_start + timedelta(minutes=30),
        )
        past_event = _event_resource(
            "past-1",
            "Past",
            now - timedelta(minutes=5),
            now + timedelta(minutes=5),
        )
        calendar = FakeCalendar(
            "Personal",
            events=[due_event, far_event, past_event],
            recorder=recorder,
        )
        orchestrator = FakeOrchestrator()
        plugin = NextcloudPlugin(
            config=_config(),
            db=db,
            orchestrator=orchestrator,
            caldav_client_factory=FakeCaldavFactory(
                FakeCaldavClient([calendar], recorder),
                recorder,
            ),
            now_fn=lambda: now,
        )

        reminded = await plugin.run_due_reminders()
        assert len(reminded) == 1
        assert reminded[0]["uid"] == "due-1"
        assert len(orchestrator.calls) == 1
        call = orchestrator.calls[0]
        assert call["channel"] == "proactive_alert"
        assert "Team sync" in call["text"]
        due_key = (
            f"reminded:nc_event:due-1:{due_start.isoformat()}"
        )
        row = await db.fetchone(
            "SELECT value_text FROM proactive_state WHERE key = ?",
            (due_key,),
        )
        assert row is not None
        far_row = await db.fetchone(
            "SELECT value_text FROM proactive_state WHERE key = ?",
            (
                "reminded:nc_event:far-1:"
                f"{far_start.isoformat()}",
            ),
        )
        assert far_row is None

        again = await plugin.run_due_reminders()
        assert again == []
        assert len(orchestrator.calls) == 1

        dnd_start = now + timedelta(minutes=10)
        dnd_event = _event_resource(
            "due-dnd",
            "DND event",
            dnd_start,
            dnd_start + timedelta(minutes=30),
        )
        calendar._events.append(dnd_event)
        await db.execute(
            "INSERT INTO proactive_state "
            "(key, value_text, updated_at) VALUES (?, ?, ?)",
            (
                "dnd_until",
                (now + timedelta(hours=1)).isoformat(),
                now.isoformat(),
            ),
        )
        suppressed = await plugin.run_due_reminders()
        assert suppressed == []
        assert len(orchestrator.calls) == 1
        dnd_key = (
            f"reminded:nc_event:due-dnd:"
            f"{dnd_start.isoformat()}"
        )
        assert (
            await db.fetchone(
                "SELECT 1 FROM proactive_state WHERE key = ?",
                (dnd_key,),
            )
            is None
        )
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_reminder_falls_back_to_event_bus(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "db" / "nextcloud-bus.db")
    await db.initialize()
    try:
        now = datetime(2026, 12, 30, 9, 0, tzinfo=TZ)
        recorder = ThreadRecorder()
        start = now + timedelta(minutes=8)
        event = _event_resource(
            "bus-1",
            "Bus event",
            start,
            start + timedelta(minutes=20),
        )
        calendar = FakeCalendar(
            "Personal",
            events=[event],
            recorder=recorder,
        )
        event_bus = EventBus()
        received: list[Any] = []
        event_bus.subscribe(
            "proactive.nextcloud_reminder",
            lambda item: received.append(item),
        )
        plugin = NextcloudPlugin(
            config=_config(),
            db=db,
            event_bus=event_bus,
            caldav_client_factory=FakeCaldavFactory(
                FakeCaldavClient([calendar], recorder),
                recorder,
            ),
            now_fn=lambda: now,
        )

        reminded = await plugin.run_due_reminders()
        assert len(reminded) == 1
        assert len(received) == 1
        assert received[0].payload["channel"] == "proactive_alert"
        assert received[0].payload["event_uid"] == "bus-1"
    finally:
        await db.close()
        event_bus.close()


@pytest.mark.asyncio
async def test_reminder_skips_silently_when_unconfigured_or_disabled(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    db = Database(tmp_path / "db" / "nextcloud-skip.db")
    await db.initialize()
    caplog.set_level(logging.ERROR)
    try:
        orchestrator = FakeOrchestrator()
        recorder = ThreadRecorder()

        def _factory(**kwargs: Any) -> Any:
            del kwargs
            recorder.record()
            raise AssertionError("network must not be used")

        unconfigured = NextcloudPlugin(
            config=NextcloudConfig(
                base_url="",
                username="",
                app_password="",
            ),
            db=db,
            orchestrator=orchestrator,
            caldav_client_factory=_factory,
        )
        disabled = NextcloudPlugin(
            config=_config(enabled=False),
            db=db,
            orchestrator=orchestrator,
            caldav_client_factory=_factory,
        )
        assert await unconfigured.run_due_reminders() == []
        assert await disabled.run_due_reminders() == []
        assert orchestrator.calls == []
        assert recorder.ids == []
        assert not [
            record
            for record in caplog.records
            if record.levelno >= logging.ERROR
        ]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_connection_success_reports_calendar_count() -> None:
    recorder = ThreadRecorder()
    calendars = [
        FakeCalendar("Personal", recorder=recorder),
        FakeCalendar("Tasks", recorder=recorder),
    ]
    factory = FakeCaldavFactory(
        FakeCaldavClient(calendars, recorder),
        recorder,
    )
    plugin = NextcloudPlugin(
        config=_config(),
        caldav_client_factory=factory,
    )

    result = await plugin.test_connection()
    assert result["ok"] is True
    assert isinstance(result["latency_ms"], int)
    assert "2 个日历" in result["summary"]
    assert result["message"] == result["summary"]
    assert factory.calls
    call = factory.calls[0]
    assert (
        call["url"]
        == "https://cloud.example/remote.php/dav/"
    )
    assert call["timeout"] == 10
    assert call["ssl_verify_cert"] is True
    assert call["password"] == "super-secret-app-password"


@pytest.mark.asyncio
async def test_connection_gracefully_fails_when_unconfigured() -> None:
    recorder = ThreadRecorder()

    def _factory(**kwargs: Any) -> Any:
        del kwargs
        recorder.record()
        raise AssertionError("network must not be used")

    plugin = NextcloudPlugin(
        config=NextcloudConfig(
            base_url="",
            username="",
            app_password="",
        ),
        caldav_client_factory=_factory,
    )
    result = await plugin.test_connection()
    assert result["ok"] is False
    assert result["latency_ms"] is None
    assert "尚未配置" in result["summary"]
    assert recorder.ids == []


@pytest.mark.asyncio
async def test_connection_failure_does_not_leak_password(
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret = "super-secret-app-password"
    recorder = ThreadRecorder()
    failing_client = FakeCaldavClient(
        [],
        recorder,
        error=RuntimeError(f"connection failed with {secret}"),
    )
    factory = FakeCaldavFactory(failing_client, recorder)
    plugin = NextcloudPlugin(
        config=_config(app_password=secret),
        caldav_client_factory=factory,
    )
    caplog.set_level(logging.WARNING)

    result = await plugin.test_connection()
    assert result["ok"] is False
    assert isinstance(result["latency_ms"], int)
    assert secret not in result["summary"]
    assert secret not in result["message"]
    assert "RuntimeError" in result["message"]
    assert result["message"] == result["summary"]
    assert secret not in caplog.text


@pytest.mark.asyncio
async def test_connection_failure_message_classifies_reasons() -> None:
    recorder = ThreadRecorder()

    class FakeResponse:
        status_code = 401

    class HttpStatusFailure(Exception):
        response = FakeResponse()

    cases = [
        (
            ssl.SSLError("certificate verify failed"),
            ("SSLError", "SSL"),
        ),
        (
            HttpStatusFailure("unauthorized"),
            ("HttpStatusFailure", "HTTP 401", "认证失败"),
        ),
        (
            TimeoutError("timed out"),
            ("TimeoutError", "连接超时"),
        ),
    ]
    for error, expected in cases:
        failing_client = FakeCaldavClient(
            [],
            recorder,
            error=error,
        )
        factory = FakeCaldavFactory(failing_client, recorder)
        plugin = NextcloudPlugin(
            config=_config(),
            caldav_client_factory=factory,
        )
        result = await plugin.test_connection()
        assert result["ok"] is False
        assert result["message"] == result["summary"]
        assert "super-secret-app-password" not in result["message"]
        for text in expected:
            assert text in result["message"]


@pytest.mark.asyncio
async def test_verify_ssl_false_is_forwarded_to_clients() -> None:
    now = datetime(2026, 12, 30, 9, 0, tzinfo=TZ)
    recorder = ThreadRecorder()
    calendar = FakeCalendar("Personal", recorder=recorder)
    caldav_factory = FakeCaldavFactory(
        FakeCaldavClient([calendar], recorder),
        recorder,
    )
    webdav = FakeWebdavClient(recorder, dirs={"Notes"})
    webdav_factory = FakeWebdavFactory(webdav, recorder)
    plugin = NextcloudPlugin(
        config=_config(verify_ssl=False),
        caldav_client_factory=caldav_factory,
        webdav_client_factory=webdav_factory,
    )

    await plugin.calendar_list_events(
        now.isoformat(),
        (now + timedelta(days=1)).isoformat(),
    )
    await plugin.files_search_or_append_note(
        "search",
        "missing",
    )
    assert caldav_factory.calls[0]["ssl_verify_cert"] is False
    assert webdav_factory.calls[0]["verify"] is False


@pytest.mark.asyncio
async def test_nextcloud_verify_ssl_default_and_persistence(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    db = Database(tmp_path / "db" / "nextcloud-ssl.db")
    await db.initialize()
    try:
        cipher = CredentialCipher.from_settings(settings)
        store = SettingsStore(db, cipher, settings)
        record = await store.get_plugin_raw("nextcloud")
        assert record is not None
        assert record["config"]["verify_ssl"] is True

        updated = await store.update_plugin(
            "nextcloud",
            config={"verify_ssl": False},
        )
        assert updated["config"]["verify_ssl"] is False

        with pytest.raises(SettingsValidationError):
            await store.update_plugin(
                "nextcloud",
                config={"verify_ssl": "false"},
            )
    finally:
        await db.close()


def test_nextcloud_test_endpoint_and_hot_refresh(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    app = create_app(settings)
    with TestClient(app) as client:
        recorder = ThreadRecorder()
        calendars = [FakeCalendar("Personal", recorder=recorder)]
        factory = FakeCaldavFactory(
            FakeCaldavClient(calendars, recorder),
            recorder,
        )
        plugin = NextcloudPlugin(
            settings=settings,
            settings_store=app.state.settings_store,
            db=app.state.db,
            caldav_client_factory=factory,
        )
        app.state.nextcloud_plugin = plugin

        updated = client.put(
            "/api/plugins/nextcloud",
            json={
                "enabled": True,
                "config": {
                    "base_url": "https://cloud.example",
                    "username": "maid",
                    "app_password": "route-secret-password",
                    "verify_ssl": False,
                },
            },
        )
        assert updated.status_code == 200
        body = updated.json()
        assert body["config"]["app_password"] == {
            "configured": True,
            "masked": "****word",
        }
        assert plugin.current_config is not None
        assert plugin.current_config.base_url == "https://cloud.example"
        assert plugin.current_config.username == "maid"
        assert plugin.current_config.verify_ssl is False

        tested = client.post("/api/settings/test/nextcloud")
        assert tested.status_code == 200
        test_body = tested.json()
        assert test_body["ok"] is True
        assert "1 个日历" in test_body["summary"]
        assert test_body["message"] == test_body["summary"]
        assert factory.calls[-1]["url"] == (
            "https://cloud.example/remote.php/dav/"
        )
        assert factory.calls[-1]["ssl_verify_cert"] is False

        cleared = client.put(
            "/api/plugins/nextcloud",
            json={
                "config": {
                    "base_url": "",
                    "username": "",
                }
            },
        )
        assert cleared.status_code == 200
        failed = client.post("/api/settings/test/nextcloud")
        assert failed.status_code == 200
        failed_body = failed.json()
        assert failed_body["ok"] is False
        assert failed_body["latency_ms"] is None
        assert "尚未配置" in failed_body["summary"]


def test_nextcloud_test_endpoint_degrades_on_exception(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    app = create_app(settings)

    class ExplodingPlugin:
        async def test_connection(self) -> dict[str, Any]:
            raise RuntimeError("unexpected failure")

    with TestClient(app) as client:
        app.state.nextcloud_plugin = ExplodingPlugin()
        response = client.post("/api/settings/test/nextcloud")
        assert response.status_code == 200
        body = response.json()
        assert body["ok"] is False
        assert body["latency_ms"] is None
        assert body["summary"]
        assert "RuntimeError" in body["message"]
