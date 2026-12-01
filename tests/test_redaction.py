"""验证扩展凭据正则掩码、流式文本块脱敏及工具结果终态脱敏契约。"""

import unittest

from pydantic import JsonValue

from virtualmate.agent._redaction import (
    scrub_text,
    scrub_text_blocks,
    scrub_tool_result,
)
from virtualmate.messages import TextContent, ToolResult


class ExpandedRedactionTest(unittest.TestCase):
    """覆盖主流云/AI/代码托管平台凭据、URL 内嵌密码与通用赋值脱敏。"""

    def test_scrub_text_masks_all_credential_patterns(self) -> None:
        pem = (
            "-----BEGIN OPENSSH PRIVATE KEY-----\n"
            "b3BlbnNzaC1rZXktdjEAAAAABG5vbmU=\n"
            "-----END OPENSSH PRIVATE KEY-----"
        )
        samples = [
            ("Bearer token_abcdef1234567890", "token_abcdef1234567890"),
            ("sk-ant-api03-secretvalue1234567890", "secretvalue1234567890"),
            ("sk-proj-projectsecret1234567890", "projectsecret1234567890"),
            ("sk-genericsecret1234567890", "genericsecret1234567890"),
            ("AKIAIOSFODNN7EXAMPLE", "AKIAIOSFODNN7EXAMPLE"),
            ("ASIAIOSFODNN7EXAMPLE", "ASIAIOSFODNN7EXAMPLE"),
            ("ghp_1234567890abcdef1234", "ghp_1234567890abcdef1234"),
            ("gho_1234567890abcdef1234", "gho_1234567890abcdef1234"),
            ("ghu_1234567890abcdef1234", "ghu_1234567890abcdef1234"),
            ("ghs_1234567890abcdef1234", "ghs_1234567890abcdef1234"),
            ("ghr_1234567890abcdef1234", "ghr_1234567890abcdef1234"),
            ("github_pat_11ABCDEF0123456789", "github_pat_11ABCDEF0123456789"),
            ("xoxb-123456789-987654321-abcdef", "987654321-abcdef"),
            ("xoxp-123456789-987654321-abcdef", "xoxp-123456789-987654321-abcdef"),
            ("AIzaSyDummyGoogleApiKey1234567890", "AIzaSyDummyGoogleApiKey1234567890"),
            ("sk_live_51AbCdEfGhIjKlMnOpQr", "sk_live_51AbCdEfGhIjKlMnOpQr"),
            ("rk_live_51AbCdEfGhIjKlMnOpQr", "rk_live_51AbCdEfGhIjKlMnOpQr"),
            ("hf_AbCdEfGhIjKlMnOpQrSt", "hf_AbCdEfGhIjKlMnOpQrSt"),
            ("https://alice:s3cr3tPass@example.com/v1/data", "s3cr3tPass"),
            ("CUSTOM_SERVICE_API_KEY=myrawapikeyvalue", "myrawapikeyvalue"),
            ('AWS_SECRET_ACCESS_KEY="quotedsecret99"', "quotedsecret99"),
            ("DEPLOY_TOKEN: 'singlequotedtoken'", "singlequotedtoken"),
            ("DB_PASSWORD=topsecretdbpass", "topsecretdbpass"),
            (pem, "b3BlbnNzaC1rZXktdjEAAAAABG5vbmU="),
        ]
        for raw, secret in samples:
            with self.subTest(raw=raw):
                scrubbed = scrub_text(raw)
                self.assertNotIn(secret, scrubbed)
                self.assertIn("<REDACTED", scrubbed)

    def test_scrub_text_avoids_false_positives_on_metadata_flags(self) -> None:
        benign = "secrets_scrubbed=False next_offset=42 token_count=128"
        self.assertEqual(scrub_text(benign), benign)

    def test_scrub_text_blocks_reports_change_accurately(self) -> None:
        clean_blocks = (TextContent(text="hello"), TextContent(text="world"))
        out_clean, changed_clean = scrub_text_blocks(clean_blocks)
        self.assertFalse(changed_clean)
        self.assertEqual(out_clean, clean_blocks)

        dirty_blocks = (
            TextContent(text="line 1"),
            TextContent(text="key=ghp_1234567890abcdef1234"),
        )
        out_dirty, changed_dirty = scrub_text_blocks(dirty_blocks)
        self.assertTrue(changed_dirty)
        self.assertEqual(out_dirty[0].text, "line 1")
        self.assertNotIn("ghp_1234567890abcdef1234", out_dirty[1].text)
        self.assertIn("<REDACTED>", out_dirty[1].text)

    def test_scrub_tool_result_masks_content_and_metadata_without_list_truncation(
        self,
    ) -> None:
        clean_result = ToolResult.from_text("ok", metadata={"path": "a.txt"})
        scrubbed_clean = scrub_tool_result(clean_result)
        self.assertEqual(
            scrubbed_clean.metadata, {"path": "a.txt", "secrets_scrubbed": False}
        )

        long_items: list[JsonValue] = [f"item-{i}" for i in range(25)]
        long_items[22] = "https://bob:pass123@internal.example/hook"
        dirty_result = ToolResult.from_text(
            "token is xoxb-111111111-222222222-secret",
            metadata={
                "api_key": "raw-key",
                "summary": "AIzaSyDummyGoogleApiKey1234567890",
                "items": long_items,
            },
        )
        scrubbed_dirty = scrub_tool_result(dirty_result)
        self.assertTrue(scrubbed_dirty.metadata["secrets_scrubbed"])
        self.assertEqual(scrubbed_dirty.metadata["api_key"], "<REDACTED>")
        self.assertNotIn("AIzaSy", str(scrubbed_dirty.metadata["summary"]))
        items = scrubbed_dirty.metadata["items"]
        assert isinstance(items, list)
        self.assertEqual(len(items), 25)
        self.assertNotIn("pass123", str(items[22]))
        self.assertNotIn("222222222-secret", scrubbed_dirty.content[0].text)

        no_meta = scrub_tool_result(clean_result, record_metadata=False)
        self.assertEqual(no_meta.metadata, {"path": "a.txt"})
