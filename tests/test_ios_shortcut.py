"""Unit tests for the iOS Shortcut builder, URL sanitization, and signed binary."""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = BASE_DIR / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import build_ios_shortcut as builder


def _iter_token_strings(obj):
    """Yield every WFTextTokenString dictionary anywhere in a nested plist structure."""
    if isinstance(obj, dict):
        if obj.get("WFSerializationType") == "WFTextTokenString":
            yield obj
        for val in obj.values():
            yield from _iter_token_strings(val)
    elif isinstance(obj, list):
        for item in obj:
            yield from _iter_token_strings(item)


def _iter_attachments(obj):
    """Yield every attachment payload dict embedded in WFTextTokenString/WFTextTokenAttachment."""
    if isinstance(obj, dict):
        stype = obj.get("WFSerializationType")
        val = obj.get("Value")
        if stype == "WFTextTokenAttachment" and isinstance(val, dict):
            yield val
        elif stype == "WFTextTokenString" and isinstance(val, dict):
            for att in (val.get("attachmentsByRange") or {}).values():
                if isinstance(att, dict):
                    yield att
        for v in obj.values():
            yield from _iter_attachments(v)
    elif isinstance(obj, list):
        for item in obj:
            yield from _iter_attachments(item)


def _utf16_index_to_py_index(text: str, utf16_offset: int) -> int:
    """Convert a UTF-16 code-unit offset to a Python str index."""
    units = 0
    for idx, ch in enumerate(text):
        if units == utf16_offset:
            return idx
        units += len(ch.encode("utf-16-le")) // 2
    return len(text)


class BuildIosShortcutTests(unittest.TestCase):
    """Verify plist integrity, sanitization rules, auto-http flow, and AEA1 signature."""

    def test_import_questions_empty_and_no_https_prefill(self) -> None:
        plist = builder.build_shortcut_plist()
        self.assertEqual(plist["WFWorkflowImportQuestions"], [])

        text_actions = [
            act for act in plist["WFWorkflowActions"]
            if act["WFWorkflowActionIdentifier"] == "is.workflow.actions.gettext"
        ]
        # First two gettext actions are Server Base URL and API Token; both must start empty.
        self.assertGreaterEqual(len(text_actions), 2)
        self.assertEqual(text_actions[0]["WFWorkflowActionParameters"]["WFTextActionText"], "")
        self.assertEqual(text_actions[1]["WFWorkflowActionParameters"]["WFTextActionText"], "")

    def test_control_flow_and_references_integrity(self) -> None:
        plist = builder.build_shortcut_plist()
        actions = plist["WFWorkflowActions"]

        seen_uuids: set[str] = set()
        assigned_vars: set[str] = set()
        open_groups: list[tuple[str, bool]] = []  # (GroupingIdentifier, has_seen_else)
        saw_status_not_ok = False
        saw_scheme_contains = False

        for idx, action in enumerate(actions):
            ident = action["WFWorkflowActionIdentifier"]
            params = action["WFWorkflowActionParameters"]

            # All WFInput references and token attachments must refer to earlier UUIDs/variables.
            for att in _iter_attachments(params):
                att_type = att.get("Type")
                if att_type == "ActionOutput":
                    self.assertIn(
                        att.get("OutputUUID"),
                        seen_uuids,
                        f"Action {idx} ({ident}) references unseen OutputUUID {att.get('OutputUUID')}",
                    )
                elif att_type == "Variable":
                    self.assertIn(
                        att.get("VariableName"),
                        assigned_vars,
                        f"Action {idx} ({ident}) references unassigned variable {att.get('VariableName')}",
                    )

            # Every WFTextTokenString UTF-16 range must align with U+FFFC placeholders.
            for token_str in _iter_token_strings(params):
                val = token_str["Value"]
                raw_text = val["string"]
                by_range = val["attachmentsByRange"]
                self.assertEqual(
                    raw_text.count("\ufffc"),
                    len(by_range),
                    f"Placeholder mismatch in action {idx} ({ident}): {raw_text!r}",
                )
                for range_key in by_range:
                    match = re.fullmatch(r"\{(\d+),\s*1\}", range_key)
                    self.assertIsNotNone(match, f"Invalid range key {range_key!r} in action {idx}")
                    py_idx = _utf16_index_to_py_index(raw_text, int(match.group(1)))
                    self.assertLess(py_idx, len(raw_text))
                    self.assertEqual(raw_text[py_idx], "\ufffc")

            if ident == "is.workflow.actions.text.replace":
                self.assertEqual(params["WFInput"]["WFSerializationType"], "WFTextTokenString")
                if params.get("WFReplaceTextRegularExpression"):
                    re.compile(params["WFReplaceTextFind"])

            if ident == "is.workflow.actions.conditional":
                gid = params["GroupingIdentifier"]
                mode = params["WFControlFlowMode"]
                if mode == 0:
                    cond = params.get("WFCondition")
                    if cond in (100, 101):
                        self.assertNotIn("WFConditionalActionString", params)
                    if cond == 5 and params.get("WFConditionalActionString") == "[ok]":
                        saw_status_not_ok = True
                    if cond == 99 and params.get("WFConditionalActionString") == "://":
                        saw_scheme_contains = True
                    open_groups.append((gid, False))
                elif mode == 1:
                    self.assertTrue(open_groups, f"Unexpected Else block at action {idx}")
                    top_gid, has_else = open_groups[-1]
                    self.assertEqual(top_gid, gid)
                    self.assertFalse(has_else, f"Duplicate Else block for {gid}")
                    open_groups[-1] = (gid, True)
                elif mode == 2:
                    self.assertTrue(open_groups, f"Unexpected End If block at action {idx}")
                    top_gid, _ = open_groups.pop()
                    self.assertEqual(top_gid, gid)
                else:
                    self.fail(f"Unsupported WFControlFlowMode={mode!r}")

            if ident == "is.workflow.actions.setvariable":
                assigned_vars.add(params["WFVariableName"])

            if "UUID" in params:
                self.assertNotIn(params["UUID"], seen_uuids, f"Duplicate UUID {params['UUID']}")
                seen_uuids.add(params["UUID"])

        self.assertEqual(open_groups, [], "Unclosed conditional blocks remain")
        self.assertTrue(saw_status_not_ok, "Missing status != ok guard with [ok] sentinel")
        self.assertTrue(saw_scheme_contains, "Missing scheme :// check for auto http://")

    def test_server_url_sanitization_and_auto_http(self) -> None:
        cases = [
            ("", ""),
            ("   \r\n\t ", ""),
            ("https://", ""),
            ("http://", ""),
            (" https:// \n", ""),
            ("183.87.153.212", "http://183.87.153.212"),
            ("183.87.153.212:8765/", "http://183.87.153.212:8765"),
            (" \n183.87.153.212\u200b \r\n", "http://183.87.153.212"),
            ("183.87.153.212.", "http://183.87.153.212"),
            ("http://183.87.153.212.", "http://183.87.153.212"),
            ("http://183.87.153.212/", "http://183.87.153.212"),
            ("https://http://183.87.153.212", "http://183.87.153.212"),
            ("http://https://xdl.example.com/", "https://xdl.example.com"),
            ("Http://183.87.153.212", "http://183.87.153.212"),
            ("HTTPS://xdl.example.com", "https://xdl.example.com"),
            ("http:/183.87.153.212", "http://183.87.153.212"),
            ("http:183.87.153.212", "http://183.87.153.212"),
            ("http//183.87.153.212", "http://183.87.153.212"),
            ("http:///183.87.153.212", "http://183.87.153.212"),
            ("http：//183。87。153。212／", "http://183.87.153.212"),
            ("http://183.87.153.212/shortcut", "http://183.87.153.212"),
            ("http://183.87.153.212/login/", "http://183.87.153.212"),
            ("183.87.153.212/shortcut", "http://183.87.153.212"),
            ("https://xdl.example.com/xdl/", "https://xdl.example.com/xdl"),
            ("http.example.com", "http://http.example.com"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(builder.normalize_server_base_url(raw), expected)

        self.assertEqual(builder.sanitize_shortcut_token(" abc-123 \r\n\u200b "), "abc-123")
        self.assertEqual(builder.sanitize_shortcut_token(""), "")

    def test_signed_shortcut_binary_valid(self) -> None:
        shortcut_path = builder.DEFAULT_OUTPUT
        self.assertTrue(shortcut_path.is_file(), f"Missing {shortcut_path}")
        raw = shortcut_path.read_bytes()
        self.assertEqual(raw[:4], b"AEA1")
        chain = builder._verify_aea_bytes(raw)
        self.assertGreaterEqual(len(chain), 1)


if __name__ == "__main__":
    unittest.main()
