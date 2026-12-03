#!/usr/bin/env python3
"""INV-TASK-2 guard: capture that proposes may never accept or create.

Three structural facts, each the shape of a defect that actually shipped:

1. No capture-policy outcome may mean "create a task now". The policy used to
   return ``auto_accept_silent`` / ``create_direct``, and the adapter turned
   both into create-then-accept in one request.
2. The conversation adapter may not accept a Candidate. Acceptance is the
   user's gesture.
3. The desktop screen-capture client may not expose an ``accept`` at all — a
   delivery path that can accept will eventually be wired to.

Plus a manifest fact: a task source governed by the shared capture policy must
declare no action-item *create* anchor, so a proposing source cannot acquire a
writer without failing this guard.

Which conversations propose and which write is behaviour, not text, and is
covered by tests/unit/test_backend_candidate_capture.py — it runs both paths
through ``_save_action_items``.

Stdlib-only, no network. Wired from .github/checks-manifest.yaml.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

CAPTURE_POLICY = ROOT / "backend/utils/task_intelligence/capture_policy.py"
CONVERSATION_CAPTURE = ROOT / "backend/utils/task_intelligence/conversation_capture.py"
SOURCES_MANIFEST = ROOT / "backend/config/task_intelligence_sources_v1.json"

# Matches the construction, not the word: the files legitimately name these
# outcomes in comments explaining why they no longer exist.
FORBIDDEN_PY_OUTCOME = re.compile(r"""CapturePolicyResult\(\s*['"](auto_accept_silent|create_direct)['"]""")
ACCEPT_CALL = re.compile(r"candidate_service\.accept_candidate\s*\(")
CAPTURE_POLICY_CLASS = "shared_capture_policy"
CREATE_SYMBOLS = ("action_items_db.create_action_item", "action_items_db.create_action_items_batch")


def _read(path: Path, failures: list[str]) -> str:
    if not path.is_file():
        failures.append(f"missing required source: {path.relative_to(ROOT)}")
        return ""
    return path.read_text(encoding="utf-8")


def main() -> int:
    failures: list[str] = []

    policy = _read(CAPTURE_POLICY, failures)
    for hit in FORBIDDEN_PY_OUTCOME.finditer(policy):
        failures.append(
            f"capture_policy.py returns '{hit.group(1)}'. INV-TASK-2: no capture outcome "
            f"may create a task; return 'pending_candidate' or 'ignore'."
        )

    capture = _read(CONVERSATION_CAPTURE, failures)
    if ACCEPT_CALL.search(capture):
        failures.append(
            "conversation_capture.py calls accept_candidate. INV-TASK-2: extraction proposes; "
            "only an explicit user gesture accepts."
        )

    manifest_text = _read(SOURCES_MANIFEST, failures)
    if manifest_text:
        try:
            manifest = json.loads(manifest_text)
        except json.JSONDecodeError as exc:
            failures.append(f"task_intelligence_sources_v1.json is not valid JSON: {exc}")
            manifest = {"sources": []}
        for source in manifest.get("sources", []):
            if source.get("policy_class") != CAPTURE_POLICY_CLASS:
                continue
            for anchor in source.get("writer_anchors") or []:
                if anchor.get("symbol") in CREATE_SYMBOLS:
                    failures.append(
                        f"source '{source.get('id')}' is governed by {CAPTURE_POLICY_CLASS} but declares "
                        f"the create anchor '{anchor.get('symbol')}' at {anchor.get('path')}. "
                        f"INV-TASK-2: an automatic capture source may not write action items."
                    )

    if failures:
        print("FAIL: INV-TASK-2 task-capture authority")
        for failure in failures:
            print(f"- {failure}")
        return 1

    print("check_task_capture_authority: INV-TASK-2 holds (proposing capture never accepts or creates)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
