#!/usr/bin/env python3
"""
Test: content filter errors should be RECOVERABLE, not PERMANENT.

Content filter rejections (HTTP 400 + code 1301) are provider-specific.
A different provider may accept the same content, so they should be
classified as RECOVERABLE to allow provider fallback.
"""

import sys
import os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'scripts'))

from ingest.error_classifier import classify, ErrorType, is_permanent, should_retry_later


class TestContentFilterClassification:
    """Content filter errors must be RECOVERABLE to enable provider fallback."""

    def test_zai_content_filter_code_1301(self):
        """ZAI/GLM content filter (code 1301) → RECOVERABLE."""
        err = 'HTTP 400: {"contentFilter":[{"level":2,"role":"assistant"}],"error":{"code":"1301","message":"系统检测到输入或生成内容可能包含不安全内容"}}'
        assert classify(err) == ErrorType.RECOVERABLE, (
            f"Content filter 1301 should be RECOVERABLE, got {classify(err)}"
        )

    def test_content_filter_not_permanent(self):
        """Content filter must NOT be classified as PERMANENT."""
        err = 'HTTP 400: {"contentFilter":[{"level":2}],"error":{"code":"1301"}}'
        assert not is_permanent(err), (
            "Content filter errors must not be PERMANENT — they should allow provider fallback"
        )

    def test_content_filter_should_retry_later(self):
        """Content filter should trigger retry_later (provider switch)."""
        err = 'HTTP 400: {"contentFilter":[],"error":{"code":"1301","message":"sensitive content"}}'
        assert should_retry_later(err), (
            "Content filter should be retryable with a different provider"
        )

    def test_plain_http_400_still_permanent(self):
        """Non-content-filter HTTP 400 should still be PERMANENT."""
        err = 'HTTP 400: {"error":{"message":"invalid request format"}}'
        assert classify(err) == ErrorType.PERMANENT, (
            f"Plain HTTP 400 should be PERMANENT, got {classify(err)}"
        )

    def test_content_filter_case_insensitive(self):
        """Content filter detection should be case-insensitive."""
        err = 'HTTP 400: {"CONTENTFILTER":[],"error":{"code":"1301"}}'
        assert classify(err) == ErrorType.RECOVERABLE

    def test_content_filter_variants(self):
        """Various content filter formats from different providers."""
        variants = [
            'HTTP 400: {"contentFilter":[{"level":2,"role":"assistant"}]}',
            'HTTP 400: {"error":{"code":"1301","message":"系统检测到输入或生成内容可能包含..."}}',
            'HTTP 400: contentFilter detected',
            'HTTP 400: {"error":{"code":"SensitiveContentDetected"}}',
        ]
        for err in variants:
            result = classify(err)
            assert result == ErrorType.RECOVERABLE, (
                f"Content filter variant should be RECOVERABLE: {err[:60]}... → got {result}"
            )


if __name__ == "__main__":
    test = TestContentFilterClassification()
    test.test_zai_content_filter_code_1301()
    test.test_content_filter_not_permanent()
    test.test_content_filter_should_retry_later()
    test.test_plain_http_400_still_permanent()
    test.test_content_filter_case_insensitive()
    test.test_content_filter_variants()
    print("✅ All content filter classification tests passed")
