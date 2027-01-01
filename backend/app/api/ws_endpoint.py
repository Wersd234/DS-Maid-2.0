"""WebSocket endpoint implementing the contract section 3 protocol."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.core.ws_manager import WSManager

logger = logging.getLogger(__name__)
router = APIRouter(tags=["websocket"])


def _sync_active_clients(app: Any) -> None:
    manager = getattr(app.state, "ws_manager", None)
    if manager is not None:
        app.state.active_visual_clients = manager.active_visual_clients


def _audio_playing_clients(app: Any) -> set[str]:
    clients = getattr(app.state, "audio_playing_clients", None)
    if not isinstance(clients, set):
        clients = set()
        app.state.audio_playing_clients = clients
    return clients


async def _send_error(
    ws_manager: WSManager,
    client_id: str,
    code: str,
    message: str,
) -> None:
    await ws_manager.send(
        client_id,
        "error",
        {"code": code, "message": message},
    )


@router.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket) -> None:
    """Handle client events and broadcast server events."""
    app = websocket.app
    ws_manager: WSManager = app.state.ws_manager
    orchestrator = getattr(app.state, "orchestrator", None)
    avatar_plugin = getattr(app.state, "avatar_plugin", None)
    audio_pipeline = getattr(app.state, "audio_pipeline", None)
    if audio_pipeline is not None:
        setter = getattr(audio_pipeline, "set_active_playback_getter", None)
        if callable(setter):
            setter(ws_manager.is_tts_playing)
    playing_clients = _audio_playing_clients(app)

    await websocket.accept()
    connection = await ws_manager.connect(websocket)
    _sync_active_clients(app)

    try:
        while True:
            try:
                message = await websocket.receive_json()
            except WebSocketDisconnect:
                break
            except ValueError:
                await _send_error(
                    ws_manager,
                    connection.client_id,
                    "MALFORMED_FRAME",
                    "消息必须是 JSON 对象",
                )
                continue

            if not isinstance(message, dict):
                await _send_error(
                    ws_manager,
                    connection.client_id,
                    "MALFORMED_FRAME",
                    "消息必须是 JSON 对象",
                )
                continue

            event_type = message.get("type")
            payload = message.get("payload")
            if not isinstance(payload, dict):
                payload = {}

            if event_type == "client.hello":
                try:
                    await ws_manager.apply_hello(
                        connection.client_id,
                        payload,
                    )
                except ValueError as exc:
                    await _send_error(
                        ws_manager,
                        connection.client_id,
                        "INVALID_ECO_MODE",
                        str(exc),
                    )
                _sync_active_clients(app)
                if (
                    avatar_plugin is not None
                    and avatar_plugin.has_custom_state()
                ):
                    await ws_manager.send(
                        connection.client_id,
                        "avatar.appearance",
                        avatar_plugin.snapshot(),
                    )

            elif event_type == "client.eco_state":
                try:
                    await ws_manager.set_eco_mode(
                        connection.client_id,
                        payload.get("eco_mode"),
                        reason=payload.get("reason"),
                    )
                except ValueError as exc:
                    await _send_error(
                        ws_manager,
                        connection.client_id,
                        "INVALID_ECO_MODE",
                        str(exc),
                    )
                _sync_active_clients(app)

            elif event_type == "chat.send":
                text = payload.get("text")
                channel = payload.get("channel", "web_voice")
                if not isinstance(text, str) or not text.strip():
                    await _send_error(
                        ws_manager,
                        connection.client_id,
                        "INVALID_CHAT_TEXT",
                        "chat.send.text 必须是非空字符串",
                    )
                    continue
                if not isinstance(channel, str) or not channel.strip():
                    await _send_error(
                        ws_manager,
                        connection.client_id,
                        "INVALID_CHANNEL",
                        "chat.send.channel 必须是非空字符串",
                    )
                    continue
                if orchestrator is None:
                    await _send_error(
                        ws_manager,
                        connection.client_id,
                        "ORCHESTRATOR_UNAVAILABLE",
                        "对话编排器尚未就绪",
                    )
                    continue
                session_id = payload.get("session_id") or "main"
                try:
                    orchestrator.schedule_user_message(
                        text,
                        channel,
                        session_id=str(session_id),
                        enable_tts=bool(payload.get("enable_tts", True)),
                    )
                except RuntimeError as exc:
                    await _send_error(
                        ws_manager,
                        connection.client_id,
                        "ORCHESTRATOR_UNAVAILABLE",
                        str(exc),
                    )

            elif event_type == "chat.cancel":
                if orchestrator is None:
                    await _send_error(
                        ws_manager,
                        connection.client_id,
                        "ORCHESTRATOR_UNAVAILABLE",
                        "对话编排器尚未就绪",
                    )
                    continue
                session_id = payload.get("session_id") or "main"
                if not isinstance(session_id, str) or not session_id.strip():
                    session_id = "main"
                message_id = payload.get("message_id")
                if message_id is not None and not isinstance(
                    message_id,
                    str,
                ):
                    await _send_error(
                        ws_manager,
                        connection.client_id,
                        "INVALID_CANCEL_PAYLOAD",
                        "chat.cancel.message_id 必须是字符串",
                    )
                    continue
                orchestrator.cancel_current(session_id=session_id)

            elif event_type == "audio.playback_state":
                playing = payload.get("playing")
                if not isinstance(playing, bool):
                    await _send_error(
                        ws_manager,
                        connection.client_id,
                        "INVALID_AUDIO_STATE",
                        "audio.playback_state.playing 必须是布尔值",
                    )
                    continue
                if playing:
                    playing_clients.add(connection.client_id)
                else:
                    playing_clients.discard(connection.client_id)
                await ws_manager.set_audio_playback(
                    connection.client_id,
                    playing,
                    message_id=payload.get("message_id"),
                )
                aggregate_playing = bool(
                    ws_manager.is_tts_playing()
                )
                app.state.tts_playing = aggregate_playing
                if audio_pipeline is not None:
                    audio_pipeline.set_tts_playing(aggregate_playing)

            elif event_type == "audio.interrupt":
                playing_clients.discard(connection.client_id)
                await ws_manager.clear_audio_playback(
                    connection.client_id
                )
                app.state.tts_playing = False
                if audio_pipeline is not None:
                    audio_pipeline.clear_echo_gate()

            elif event_type == "tool.confirm_reply":
                audit_id = payload.get("audit_id")
                approved = payload.get("approved")
                if not isinstance(audit_id, str) or not audit_id.strip():
                    await _send_error(
                        ws_manager,
                        connection.client_id,
                        "INVALID_CONFIRM_REPLY",
                        "tool.confirm_reply.audit_id 必须是非空字符串",
                    )
                    continue
                if not isinstance(approved, bool):
                    await _send_error(
                        ws_manager,
                        connection.client_id,
                        "INVALID_CONFIRM_REPLY",
                        "tool.confirm_reply.approved 必须是布尔值",
                    )
                    continue
                if orchestrator is None:
                    await _send_error(
                        ws_manager,
                        connection.client_id,
                        "ORCHESTRATOR_UNAVAILABLE",
                        "对话编排器尚未就绪",
                    )
                    continue
                status = await orchestrator.resolve_tool_confirmation(
                    audit_id,
                    approved,
                )
                if status is None:
                    await _send_error(
                        ws_manager,
                        connection.client_id,
                        "TOOL_CONFIRMATION_NOT_FOUND",
                        "该工具确认请求不存在或已过期",
                    )

            elif event_type == "ping":
                await ws_manager.send(
                    connection.client_id,
                    "pong",
                    {},
                )

            else:
                await _send_error(
                    ws_manager,
                    connection.client_id,
                    "UNKNOWN_EVENT",
                    f"不支持的事件类型: {event_type!r}",
                )
    except WebSocketDisconnect:
        pass
    finally:
        was_playing = connection.client_id in playing_clients
        playing_clients.discard(connection.client_id)
        await ws_manager.disconnect(connection.client_id)
        _sync_active_clients(app)
        if (
            was_playing
            and not playing_clients
            and not ws_manager.is_tts_playing()
        ):
            app.state.tts_playing = False
            if audio_pipeline is not None:
                audio_pipeline.set_tts_playing(False)
