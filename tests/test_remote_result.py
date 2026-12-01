"""Offline contract tests for the optional remote result projection."""
import json
import unittest

from folderbridge_mcp.remote_result import text_compatible_tool_result
from folderbridge_mcp.tools import success_result


class RemoteResultTests(unittest.TestCase):
    def test_explicit_skill_text_is_not_discarded_when_structured_payload_is_only_metadata(self):
        body = {"type": "text", "text": "# 技能正文\n\nThis content exists only in the text block.\n"}
        source = success_result({"skill_ref": "pack/method", "sha256": "a" * 64, "_content": [body]})
        self.assertNotIn("text", source["structuredContent"])
        projected = text_compatible_tool_result(source)
        self.assertIn(body, projected["content"])
        self.assertEqual(json.loads(projected["content"][0]["text"]), source["structuredContent"])
        self.assertEqual(source["content"], [body])

    def test_long_payload_is_not_truncated(self):
        data = {"ok": True, "records": ["中文" * 12000], "next_offset": 123}
        source = {"content": [{"type": "text", "text": "preview truncated"}],
                  "structuredContent": data, "isError": False}
        projected = text_compatible_tool_result(source)
        self.assertEqual(json.loads(projected["content"][0]["text"]), data)
        self.assertEqual(projected["structuredContent"], data)
        self.assertFalse(projected["isError"])
        self.assertEqual(source["content"][0]["text"], "preview truncated")

    def test_error_details_and_job_id(self):
        data = {"ok": False, "error": {"code": "WORKSPACE_BUSY",
                                        "message": "busy", "details": {"job_id": "j1"}}}
        source = {"content": [{"type": "text", "text": "WORKSPACE_BUSY: busy"}],
                  "structuredContent": data, "isError": True}
        projected = text_compatible_tool_result(source)
        self.assertTrue(projected["isError"])
        self.assertEqual(json.loads(projected["content"][0]["text"]), data)

    def test_image_and_text_kept_without_binary_duplication(self):
        image = {"type": "image", "data": "ZGF0YQ==", "mimeType": "image/png"}
        text = {"type": "text", "text": "preview"}
        data = {"ok": True, "sha256": "a" * 64}
        source = {"content": [text, image], "structuredContent": data, "isError": False}
        projected = text_compatible_tool_result(source)
        self.assertEqual(projected["content"][:2], source["content"])
        self.assertEqual(json.loads(projected["content"][2]["text"]), data)
        self.assertEqual(len(source["content"]), 2)
        self.assertEqual(text_compatible_tool_result(projected), projected)

    def test_no_structured_payload_is_unchanged(self):
        source = {"content": [{"type": "text", "text": "hello"}], "isError": False}
        self.assertIs(text_compatible_tool_result(source), source)

    def test_empty_content_gets_text(self):
        source = {"content": [], "structuredContent": {"ok": True}, "isError": False}
        result = text_compatible_tool_result(source)
        self.assertEqual(json.loads(result["content"][0]["text"]), {"ok": True})

    def test_projection_is_idempotent(self):
        source = {"content": [{"type": "text", "text": "old"}],
                  "structuredContent": {"ok": True, "job_id": "a"}, "isError": False}
        projected = text_compatible_tool_result(source)
        self.assertEqual(text_compatible_tool_result(projected), projected)


if __name__ == "__main__":
    unittest.main()
