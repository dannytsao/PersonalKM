import asyncio
import json
import logging
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from personalkm.query import line_bot


class _Request:
    def __init__(self, payload):
        self._body = json.dumps(payload).encode()

    async def body(self):
        return self._body

    async def json(self):
        return json.loads(self._body)


class _BackgroundTasks:
    def __init__(self):
        self.calls = []

    def add_task(self, *_args, **_kwargs):
        self.calls.append((_args, _kwargs))


class _FakeResponse:
    status_code = 200
    text = ""
    content = b"audio"

    def raise_for_status(self):
        return None


class _FakeLineClient:
    def __init__(self, *args, **kwargs):
        self.response = _FakeResponse()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def post(self, *_args, **_kwargs):
        return self.response

    async def get(self, *_args, **_kwargs):
        return self.response


class AskDannyGroupMembershipTests(unittest.TestCase):
    def test_join_event_does_not_call_leave_and_records_group(self):
        group_id = "C" + "group-secret-123456"
        background = _BackgroundTasks()
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "groups.json"
            leave_calls = []
            fake_leave = lambda *args, **kwargs: leave_calls.append((args, kwargs))
            payload = {
                "events": [{
                    "type": "join",
                    "replyToken": "unused-reply-token",
                    "source": {"type": "group", "groupId": group_id},
                }]
            }
            with patch.dict("os.environ", {"ASKDANNY_GROUP_STATE_PATH": str(state_path)}), \
                    patch.object(line_bot, "askdanny_settings", return_value={
                        "channel_secret": "fake-secret", "access_token": "fake-token",
                    }), \
                    patch.object(line_bot, "verify_line_signature", return_value=True), \
                    patch.object(line_bot, "leave_group", fake_leave, create=True), \
                    patch.object(line_bot.httpx, "AsyncClient", side_effect=AssertionError("unexpected LINE API call")):
                result = asyncio.run(line_bot.line_webhook(_Request(payload), background, "sig"))
            self.assertEqual(result, {"ok": True, "accepted": 1})
            self.assertEqual(leave_calls, [])
            self.assertEqual(background.calls, [])
            self.assertEqual(line_bot.load_group_ids(state_path), {group_id})

    def test_group_and_room_ids_are_idempotent_and_never_logged_in_full(self):
        group_id = "C" + "group-secret-abcdef"
        room_id = "R" + "room-secret-abcdef"
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "groups.json"
            with self.assertLogs(line_bot.logger, level=logging.INFO) as captured:
                self.assertTrue(line_bot.record_group_id(group_id, chat_type="group", path=state_path))
                self.assertFalse(line_bot.record_group_id(group_id, chat_type="group", path=state_path))
                self.assertTrue(line_bot.record_group_id(room_id, chat_type="room", path=state_path))
                self.assertFalse(line_bot.record_group_id(room_id, chat_type="room", path=state_path))
            output = "\n".join(captured.output)
            self.assertNotIn(group_id, output)
            self.assertNotIn(room_id, output)
            self.assertEqual(line_bot.load_group_ids(state_path), {group_id, room_id})

    def test_member_joined_room_uses_room_id(self):
        events = line_bot.askdanny_events_from_webhook({
            "events": [{
                "type": "memberJoined",
                "source": {"type": "room", "roomId": "R-room-1"},
            }]
        })
        self.assertEqual(events, [line_bot.AskDannyGroupJoinEvent("R-room-1", "room")])

    def test_one_to_one_text_event_remains_the_existing_event_type(self):
        events = line_bot.askdanny_events_from_webhook({
            "events": [{
                "type": "message",
                "replyToken": "reply-1",
                "source": {"type": "user", "userId": "U-user-1"},
                "message": {"type": "text", "text": "北投早午餐"},
            }]
        })
        self.assertEqual(events, [line_bot.AskDannyEvent("reply-1", "U-user-1", "北投早午餐")])

    def test_every_webhook_event_is_logged_without_sensitive_fields(self):
        payload = {
            "events": [
                {"type": "join", "mode": "active", "webhookEventId": "evt-join-123456", "source": {"type": "group", "groupId": "C-group-secret-123456"}},
                {"type": "memberJoined", "mode": "active", "webhookEventId": "evt-member-join-123456", "source": {"type": "room", "roomId": "R-room-secret-123456"}},
                {"type": "leave", "mode": "active", "webhookEventId": "evt-leave-123456", "source": {"type": "group", "groupId": "C-group-secret-123456"}},
                {"type": "unfollow", "mode": "standby", "webhookEventId": "evt-unfollow-123456", "source": {"type": "user", "userId": "U-user-secret-123456"}},
                {"type": "unsend", "mode": "active", "webhookEventId": "evt-unsend-123456", "source": {"type": "user", "userId": "U-user-secret-123456"}},
                {"type": "memberLeft", "mode": "active", "webhookEventId": "evt-member-123456", "source": {"type": "room", "roomId": "R-room-secret-123456"}},
                {"type": "message", "mode": "active", "webhookEventId": "evt-message-123456", "deliveryContext": {"isRedelivery": True}, "replyToken": "reply-token-secret-123456", "source": {"type": "user", "userId": "U-user-secret-123456"}, "message": {"type": "text", "text": "不應該出現在 log"}},
            ]
        }
        background = _BackgroundTasks()
        with tempfile.TemporaryDirectory() as tmp, self.assertLogs(line_bot.logger, level=logging.INFO) as captured, \
                patch.dict("os.environ", {"ASKDANNY_GROUP_STATE_PATH": str(Path(tmp) / "groups.json")}), \
                patch.object(line_bot, "askdanny_settings", return_value={"channel_secret": "fake-secret", "access_token": "fake-token"}), \
                patch.object(line_bot, "verify_line_signature", return_value=True):
            result = asyncio.run(line_bot.line_webhook(_Request(payload), background, "sig"))
        output = "\n".join(captured.output)
        self.assertEqual(result, {"ok": True, "accepted": 3})
        for event_type in ("join", "memberJoined", "leave", "unfollow", "unsend", "memberLeft", "message"):
            self.assertIn(f"type={event_type}", output)
        self.assertIn("isRedelivery=True", output)
        self.assertIn("LINE 通知 bot 已離開 group（…3456）", output)
        for secret in ("C-group-secret-123456", "R-room-secret-123456", "U-user-secret-123456", "evt-message-123456", "reply-token-secret-123456", "不應該出現在 log"):
            self.assertNotIn(secret, output)
        self.assertIn("…3456", output)

    def test_leave_event_warns_and_never_schedules_or_calls_api(self):
        payload = {"events": [{"type": "leave", "source": {"type": "room", "roomId": "R-room-secret-987654"}}]}
        background = _BackgroundTasks()
        with tempfile.TemporaryDirectory() as tmp, self.assertLogs(line_bot.logger, level=logging.WARNING) as captured, \
                patch.dict("os.environ", {"ASKDANNY_GROUP_STATE_PATH": str(Path(tmp) / "groups.json")}), \
                patch.object(line_bot, "askdanny_settings", return_value={"channel_secret": "fake-secret", "access_token": "fake-token"}), \
                patch.object(line_bot, "verify_line_signature", return_value=True), \
                patch.object(line_bot, "reply_message", new_callable=AsyncMock) as reply, \
                patch.object(line_bot, "push_message", new_callable=AsyncMock) as push, \
                patch.object(line_bot.httpx, "AsyncClient", side_effect=AssertionError("unexpected LINE API call")):
            result = asyncio.run(line_bot.line_webhook(_Request(payload), background, "sig"))
        self.assertEqual(result, {"ok": True, "accepted": 0})
        self.assertEqual(background.calls, [])
        reply.assert_not_awaited()
        push.assert_not_awaited()
        self.assertIn("LINE 通知 bot 已離開 room（…7654）", "\n".join(captured.output))

    def test_outbound_line_api_debug_logs_use_path_templates(self):
        with patch.object(line_bot.httpx, "AsyncClient", _FakeLineClient), \
                self.assertLogs(line_bot.logger, level=logging.DEBUG) as captured:
            self.assertTrue(asyncio.run(line_bot.reply_message("fake-token", "reply-secret", "text")))
            self.assertTrue(asyncio.run(line_bot.push_message("fake-token", "U-user-secret", "text")))
            self.assertEqual(asyncio.run(line_bot._download_line_audio_content("fake-token", "message-secret")), b"audio")
        output = "\n".join(captured.output)
        self.assertIn("LINE API POST /v2/bot/message/reply", output)
        self.assertIn("LINE API POST /v2/bot/message/push", output)
        self.assertIn("LINE API GET /v2/bot/message/<id>/content", output)
        for secret in ("reply-secret", "U-user-secret", "message-secret", "fake-token", "text"):
            self.assertNotIn(secret, output)

    def test_malformed_webhook_payloads_return_ok_without_affecting_valid_events(self):
        malformed_payloads = [None, [], 7, "events"]
        malformed_events = [None, 7, "event", {"type": "message", "source": None}, {"type": "message", "source": 7}]
        malformed_payloads.extend({"events": value} for value in (None, 7, "events", malformed_events))
        valid_payload = {
            "events": [{
                "type": "message",
                "replyToken": "reply-1",
                "source": {"type": "user", "userId": "U-user-1"},
                "message": {"type": "text", "text": "合法訊息"},
            }]
        }
        for payload in malformed_payloads:
            with self.subTest(payload=payload), \
                    patch.object(line_bot, "askdanny_settings", return_value={"channel_secret": "fake-secret", "access_token": "fake-token"}), \
                    patch.object(line_bot, "verify_line_signature", return_value=True):
                result = asyncio.run(line_bot.line_webhook(_Request(payload), _BackgroundTasks(), "sig"))
            self.assertEqual(result, {"ok": True, "accepted": 0})

        with patch.object(line_bot, "askdanny_settings", return_value={"channel_secret": "fake-secret", "access_token": "fake-token"}), \
                patch.object(line_bot, "verify_line_signature", return_value=True):
            result = asyncio.run(line_bot.line_webhook(_Request(valid_payload), _BackgroundTasks(), "sig"))
        self.assertEqual(result, {"ok": True, "accepted": 1})


if __name__ == "__main__":
    unittest.main()
