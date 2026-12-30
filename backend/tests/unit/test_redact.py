"""F-20 敏感信息脱敏规则与日志脱敏。"""

from __future__ import annotations

import logging

import pytest

from app.observability.logging import JsonFormatter
from app.safety import redact_messages, redact_text

pytestmark = pytest.mark.unit


def test_api_keys_and_tokens_are_redacted():
    raw = (
        "sk-abcdefghijklmnopqrstuvwxyz012345 "
        "ghp_abcdefghijklmnopqrstuvwxyz0123456789 "
        "AKIAABCDEFGHIJKLMNOP "
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghijklmnopqrstuvwxyz"
    )
    result = redact_text(raw)
    assert "sk-abcdef" not in result.text
    assert "ghp_" not in result.text
    assert "AKIA" not in result.text
    assert "eyJ" not in result.text
    assert "[REDACTED:api_key]" in result.text
    assert "[REDACTED:jwt]" in result.text
    assert result.counts == {"jwt": 1, "api_key": 3}


def test_private_key_block_is_redacted_whole():
    raw = (
        "前文\n-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n"
        "-----END RSA PRIVATE KEY-----\n后文"
    )
    result = redact_text(raw)
    assert "MIIEowIBAAKCAQEA" not in result.text
    assert "[REDACTED:private_key]" in result.text
    assert result.counts["private_key"] == 1


def test_id_card_and_luhn_checked_bank_card():
    id_card = "11010519491231002X"
    bank = "4111111111111111"
    not_bank = "4111111111111112"
    result = redact_text(f"身份证 {id_card} 卡 {bank} 编号 {not_bank}")
    assert id_card not in result.text
    assert bank not in result.text
    assert not_bank in result.text
    assert result.counts["id_card"] == 1
    assert result.counts["bank_card"] == 1
    # 时间戳等长数字不脱敏
    plain = "时间 1700000000000 哈希 0123456789abcdef"
    assert redact_text(plain).text == plain


def test_password_fields_keep_key_and_redact_value():
    result = redact_text("password=hunter2 passwd: secret token, secret=abc123")
    assert "hunter2" not in result.text
    assert "abc123" not in result.text
    assert "password=[REDACTED:secret]" in result.text
    assert "passwd:[REDACTED:secret]" in result.text
    assert result.counts["secret"] == 3


def test_redact_messages_returns_new_list_and_counts():
    messages = [
        {"role": "system", "content": "system"},
        {"role": "tool", "content": "key=sk-abcdefghijklmnopqrstuvwxyz012345"},
    ]
    cleaned, count = redact_messages(messages)
    assert count == 1
    assert cleaned[1]["content"] == "key=[REDACTED:api_key]"
    assert messages[1]["content"] != cleaned[1]["content"]


def test_redact_messages_redacts_tool_call_arguments():
    messages = [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {
                        "name": "bash",
                        "arguments": '{"command": "echo sk-abcdefghijklmnopqrstuvwxyz012345"}',
                    },
                }
            ],
        }
    ]
    cleaned, count = redact_messages(messages)
    assert count == 1
    assert "sk-abcdef" not in cleaned[0]["tool_calls"][0]["function"]["arguments"]
    assert "sk-abcdef" in messages[0]["tool_calls"][0]["function"]["arguments"]


def test_log_formatter_redacts_message_fields_and_error():
    formatter = JsonFormatter()
    record = logging.LogRecord(
        "wca.test", logging.WARNING, __file__, 1, "boom", None, None
    )
    record.fields = {"reason": "leak sk-abcdefghijklmnopqrstuvwxyz012345"}
    output = formatter.format(record)
    assert "sk-abcdef" not in output
    assert "[REDACTED:api_key]" in output
