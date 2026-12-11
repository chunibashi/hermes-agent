"""Regression net for ``_is_likely_binary`` — text-extension whitelist + sample window.

Local feature kept across the ``tools/builtin/files`` flatten: known plain-text
extensions are ALWAYS text, so a byte-truncated sampler leaving a stray U+FFFD
can never make a CJK source/doc file unreadable. Upstream's read-path Hypothesis
suite (``test_read.py::test_utf8_boundary_cut_never_classified_as_binary``)
covers the decode boundary; this pins the classifier contract itself.
"""

from unittest.mock import MagicMock

import pytest

from tools.builtin.files.binary import TEXT_EXTENSIONS
from tools.builtin.files.operations import ShellFileOperations


@pytest.fixture()
def ops():
    return ShellFileOperations.__new__(ShellFileOperations)


class TestBinaryExtensionShortCircuit:
    def test_binary_extension_returns_true(self, ops):
        assert ops._is_likely_binary("image.png") is True
        assert ops._is_likely_binary("archive.tar.gz", content_sample="hello") is True


class TestTextExtensionWhitelist:
    """Files with whitelisted extensions are text even when the sample looks binary."""

    def test_list_is_non_empty_and_covers_source_and_docs(self, ops):
        assert {".md", ".txt", ".py", ".ts", ".json"} <= TEXT_EXTENSIONS

    @pytest.mark.parametrize("ext", [".md", ".txt", ".py", ".json", ".ts", ".yaml"])
    def test_whitelisted_extension_wins_over_binary_sample(self, ops, ext):
        # 60% NULs — over the 30% threshold — but the extension says text.
        sample = "\x00" * 600 + "a" * 400
        assert ops._is_likely_binary("report" + ext, content_sample=sample) is False

    def test_whitelist_is_case_insensitive(self, ops):
        sample = "\x00" * 600 + "a" * 400
        assert ops._is_likely_binary("README.MD", content_sample=sample) is False

    def test_unknown_extension_with_binary_sample_stays_binary(self, ops):
        sample = "\x00" * 600 + "a" * 400
        assert ops._is_likely_binary("data.xyz", content_sample=sample) is True

    def test_unknown_extension_with_replacement_char_stays_binary(self, ops):
        assert ops._is_likely_binary("blob.xyz", content_sample="ab\ufffdc") is True


class TestContentSampleAnalysis:
    def test_text_content_returns_false(self, ops):
        sample = "Hello, world!\nThis is a normal text file.\n"
        assert ops._is_likely_binary("unknown.xyz", content_sample=sample) is False

    def test_tabs_and_newlines_excluded(self, ops):
        sample = "\t" * 400 + "\n" * 300 + "\r" * 200 + "a" * 100
        assert ops._is_likely_binary("file.unknown", content_sample=sample) is False

    def test_just_above_threshold(self, ops):
        sample = "\x00" * 400 + "a" * 600
        assert ops._is_likely_binary("data.unknown", content_sample=sample) is True

    def test_sample_longer_than_window_ignores_tail(self, ops):
        # First 1000 chars: 20% NUL → not binary; the NUL tail is outside the window.
        sample = "\x00" * 200 + "a" * 800 + "\x00" * 2000
        assert ops._is_likely_binary("file.unknown", content_sample=sample) is False


class TestCheckLintBracePaths:
    """Curly braces in a path must survive the lint command builder."""

    @pytest.fixture()
    def lint_ops(self):
        obj = ShellFileOperations.__new__(ShellFileOperations)
        obj._command_cache = {}
        return obj

    def test_path_with_curly_braces(self, lint_ops):
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(lint_ops, "_has_command", MagicMock(return_value=True))
            mp.setattr(lint_ops, "_exec", MagicMock(return_value=MagicMock(exit_code=0, stdout="")))
            result = lint_ops._check_lint("/tmp/{test}_file.js")
            cmd_arg = lint_ops._exec.call_args[0][0]

        assert result.success is True
        assert "{test}" in cmd_arg

    def test_unsupported_extension_skipped(self, lint_ops):
        assert lint_ops._check_lint("/tmp/file.unknown_ext").skipped is True

    def test_missing_linter_skipped(self, lint_ops):
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(lint_ops, "_has_command", MagicMock(return_value=False))
            result = lint_ops._check_lint("/tmp/test.js")
        assert result.skipped is True
