"""Conversation history sent to a fresh ACP session."""

import json
import unittest

from hermes_omp_acp._bridge import format_messages_as_prompt


def _call(call_id, name, arguments):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}


class TranscriptTests(unittest.TestCase):
    def test_tool_history_identifies_each_call_and_its_result(self):
        calls = [_call("c1", "send_mail", '{"to": "bob"}'), _call("c2", "read_file", '{"path": "x"}')]
        prompt = format_messages_as_prompt([
            {"role": "user", "content": "Do both"},
            {"role": "assistant", "content": "Working.", "tool_calls": calls[:1]},
            {"role": "tool", "tool_call_id": "c1", "content": "sent"},
            {"role": "assistant", "content": None, "tool_calls": calls[1:]},
            {"role": "tool", "tool_call_id": "c2", "content": ""},
        ])
        rendered = [
            json.loads(block.split("</tool_call>")[0])
            for block in prompt.split("Conversation transcript:")[1].split("<tool_call>")[1:]
        ]
        self.assertEqual(rendered, calls)
        self.assertIn("Assistant:\nWorking.\n<tool_call>", prompt)
        self.assertIn('Tool {"tool_call_id": "c1", "name": "send_mail"}:\nsent', prompt)
        self.assertIn('Tool {"tool_call_id": "c2", "name": "read_file"}:\n(empty result)', prompt)

    def test_attachments_are_flagged_without_sending_their_data(self):
        prompt = format_messages_as_prompt([{"role": "user", "content": [
            {"type": "text", "text": "Compare these"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,FIXTUREDATA"}},
        ]}])
        self.assertIn("User:\nCompare these\n[image_url attachment omitted", prompt)
        self.assertNotIn("FIXTUREDATA", prompt)


if __name__ == "__main__":
    unittest.main()
