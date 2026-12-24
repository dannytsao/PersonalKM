import asyncio
import json
import logging
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from personalkm.query import line_bot


class _Request:
    def __init__(self, payload):
        self._body = json.dumps(payload).encode()

    async def body(self):
        return self._body

    async def json(self):
        return json.loads(self._body)


class _BackgroundTasks:
    def add_task(self, *_args, **_kwargs):
        raise AssertionError("join events must not schedule a message handler")


class AskDannyGroupMembershipTests(unittest.TestCase):
    def test_join_event_does_not_call_leave_and_records_group(self):
        group_id = "C" + "group-secret-123456"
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
                    patch.object(line_bot, "leave_group", fake_leave, create=True):
                result = asyncio.run(line_bot.line_webhook(_Request(payload), _BackgroundTasks(), "sig"))
            self.assertEqual(result, {"ok": True, "accepted": 1})
            self.assertEqual(leave_calls, [])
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


if __name__ == "__main__":
    unittest.main()
