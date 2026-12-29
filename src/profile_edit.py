"""Change one answer in config/profile.yaml from the dashboard.

profile.yaml is hand-written and heavily commented, so it is never re-dumped:
only the answer's own characters are replaced, and the result is re-parsed to
prove nothing else changed before it is saved.
"""
from __future__ import annotations

import copy
import json
import threading
from pathlib import Path

import yaml

from .json_store import replacing

_LOCK = threading.Lock()


def custom_id(match) -> str:
    """Stable id of a custom_answers entry, built from its match keywords."""
    q = "; ".join(str(m) for m in match) if isinstance(match, list) else str(match or "")
    return "profile:custom:" + q[:48]


def _locate(profile: dict, match: str):
    """-> (container dict, key, node path) of the answer `match` names."""
    if match.startswith("profile:custom:"):
        entries = profile.get("custom_answers") or []
        hits = [i for i, e in enumerate(entries)
                if isinstance(e, dict) and custom_id(e.get("match")) == match]
        if len(hits) != 1:
            raise ValueError("Couldn't find exactly one matching answer in profile.yaml.")
        return entries[hits[0]], "answer", ["custom_answers", hits[0], "answer"]
    key = match.removeprefix("profile:")
    common = profile.get("common_answers") or {}
    if key not in common:
        raise ValueError("That answer is no longer in profile.yaml.")
    return common, key, ["common_answers", key]


def _node(root, path):
    for step in path:
        if isinstance(step, int):
            root = root.value[step]
        else:
            root = next(v for k, v in root.value if k.value == step)
    return root


def update_answer(path: Path, live_profile: dict, match: str, answer: str) -> None:
    """Save `answer` to the file and to `live_profile` (in place, so running
    workers use it immediately). Raises ValueError if it can't be done safely."""
    answer = str(answer or "").strip()
    if not answer:
        raise ValueError("The answer can't be empty.")
    with _LOCK:
        path = Path(path)
        text = path.read_text(encoding="utf-8")
        before = yaml.safe_load(text) or {}
        _, _, node_path = _locate(before, match)
        live, live_key, _ = _locate(live_profile, match)
        node = _node(yaml.compose(text, Loader=yaml.SafeLoader), node_path)
        if not isinstance(node, yaml.ScalarNode):
            raise ValueError("This answer is a list; edit it in profile.yaml.")
        start, end = node.start_mark.index, node.end_mark.index
        old = text[start:end]
        tail = old[len(old.rstrip()):]      # a block scalar's span includes blank lines
        new_text = text[:start] + json.dumps(answer, ensure_ascii=False) + tail + text[end:]

        expected = copy.deepcopy(before)
        target, key, _ = _locate(expected, match)
        target[key] = answer
        if yaml.safe_load(new_text) != expected:
            raise ValueError("Couldn't save safely; edit it in profile.yaml.")

        with replacing(path) as tmp:
            tmp.write_text(new_text, encoding="utf-8")
        live[live_key] = answer
