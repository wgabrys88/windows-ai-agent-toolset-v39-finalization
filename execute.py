from __future__ import annotations

import ast
import builtins
import hashlib
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Final

import config as _cfg
import tools

_CAPTURE_SCRIPT: Final = Path(__file__).parent / "capture.py"
_FENCE_RE: Final = re.compile(r"```(?:python|py)?\s*\n(.*?)```", re.DOTALL)
_SELF_OPEN: Final = "<SELF>"
_SELF_CLOSE: Final = "</SELF>"
_WORLD_PREFIX: Final = "~~WORLD~~"

_SAFE_NAMES: Final = (
    "range", "int", "str", "float", "bool", "len", "abs", "max", "min",
    "round", "list", "tuple", "dict", "set", "isinstance", "type",
)
_SAFE_BUILTINS: Final = {n: getattr(builtins, n) for n in _SAFE_NAMES}

_TOOL_HISTORY_SIZE: Final = 6
_MEMORY_CAP: Final = 20
_FREEZE_THRESHOLD: Final = 3

# Matches any world-prefix variant so lines are stripped before AST parsing
_WORLD_SUFFIX_RE: Final = re.compile(r"(~~WORLD~~|<<WORLD>>|$$WORLD$$).*$")


def _log(msg: str) -> None:
    sys.stderr.write(f"[execute] {msg}\n")
    sys.stderr.flush()


def _clean_line(line: str) -> str:
    return _WORLD_SUFFIX_RE.sub("", line).strip()


def _action_set_hash(raw: str) -> str:
    idx = raw.rfind(_SELF_CLOSE)
    after = raw[idx + len(_SELF_CLOSE):] if idx >= 0 else raw
    actions = []
    for ln in after.splitlines():
        c = _clean_line(ln)
        if c and not c.startswith("~~WORLD~~") and not c.startswith("<<WORLD>>"):
            try:
                tree = ast.parse(c, mode="eval")
                if isinstance(tree.body, ast.Call):
                    actions.append(c)
            except SyntaxError:
                pass
    canonical = "|".join(sorted(actions))
    return hashlib.md5(canonical.encode()).hexdigest()


def _self_content_hash(raw: str) -> str:
    open_idx = raw.find(_SELF_OPEN)
    close_idx = raw.find(_SELF_CLOSE)
    if open_idx >= 0 and close_idx > open_idx:
        inner = raw[open_idx + len(_SELF_OPEN): close_idx].strip()
        return hashlib.md5(inner.encode()).hexdigest()
    return hashlib.md5(raw.encode()).hexdigest()


def _load_hashes(rd: Path, name: str) -> list[str]:
    try:
        data = json.loads((rd / name).read_text(encoding="utf-8"))
        if isinstance(data, list):
            return data[-(_FREEZE_THRESHOLD + 1):]
    except Exception:
        pass
    return []


def _save_hashes(rd: Path, name: str, hashes: list[str], current: str) -> list[str]:
    hashes = (hashes + [current])[-(_FREEZE_THRESHOLD + 1):]
    try:
        (rd / name).write_text(json.dumps(hashes), encoding="utf-8")
    except Exception:
        pass
    return hashes


def _is_frozen(hashes: list[str], current: str) -> bool:
    if len(hashes) < _FREEZE_THRESHOLD:
        return False
    return all(h == current for h in hashes[-_FREEZE_THRESHOLD:])


def _extract_calls(raw: str, allowed: set[str]) -> tuple[list[str], list[str]]:
    idx = raw.rfind(_SELF_CLOSE)
    text = raw[idx + len(_SELF_CLOSE):] if idx >= 0 else raw

    fenced = _FENCE_RE.findall(text)
    sources = (["\n".join(b.strip() for b in fenced)] if fenced else []) + [text]
    seen: set[str] = set()
    result: list[str] = []
    malformed: list[str] = []

    for src in sources:
        for line in src.splitlines():
            cleaned = _clean_line(line)
            if not cleaned or cleaned in seen:
                continue
            if cleaned.startswith("~~WORLD~~") or cleaned.startswith("<<WORLD>>") or cleaned.startswith("[WORLD]"):
                continue
            seen.add(cleaned)
            try:
                tree = ast.parse(cleaned, mode="eval")
            except SyntaxError:
                if re.match(r"^[a-zA-Z_]\w*\s*\(", cleaned):
                    malformed.append(
                        f"UnrecognizedCall: '{cleaned}' -- write bare calls like click(x,y)"
                    )
                continue
            if not isinstance(tree.body, ast.Call):
                continue
            func = tree.body.func
            name = (func.id if isinstance(func, ast.Name)
                    else func.attr if isinstance(func, ast.Attribute)
                    else None)
            if name in allowed:
                result.append(cleaned)
            elif name is not None:
                malformed.append(f"UnknownTool: '{name}' is not an available action")

    return result, malformed


def _extract_tool_names(calls: list[str]) -> list[str]:
    names: list[str] = []
    for s in calls:
        try:
            tree = ast.parse(s, mode="eval")
            if isinstance(tree.body, ast.Call):
                func = tree.body.func
                name = (func.id if isinstance(func, ast.Name)
                        else func.attr if isinstance(func, ast.Attribute)
                        else None)
                if name:
                    names.append(name)
        except SyntaxError:
            pass
    return names


def _hint(status: str) -> str:
    sl = status.lower()
    if "nameerror" in sl:
        return f"{status} -- that action name does not exist."
    if "valueerror" in sl and "1000" in sl:
        return f"{status} -- coordinates must be integers 0-1000."
    if "typeerror" in sl:
        return f"{status} -- wrong argument types."
    return status


def _load_tool_history(rd: Path) -> list[list[str]]:
    try:
        data = json.loads((rd / "tool_history.json").read_text(encoding="utf-8"))
        if isinstance(data, list):
            return data[-_TOOL_HISTORY_SIZE:]
    except Exception:
        pass
    return []


def _save_tool_history(rd: Path, history: list[list[str]], current: list[str]) -> None:
    history.append(current)
    history = history[-_TOOL_HISTORY_SIZE:]
    try:
        (rd / "tool_history.json").write_text(json.dumps(history), encoding="utf-8")
    except Exception:
        pass


def _detect_novelty(history: list[list[str]], current_names: list[str]) -> list[str]:
    if not current_names:
        return []
    recent: set[str] = {t for past in history for t in past}
    return [t for t in current_names if t not in recent]


def _feedback(
    executed: list[str],
    errors: list[str],
    recall_out: str,
    has_screenshot: bool,
    fail_streak: int,
    novel_tools: list[str],
    action_frozen: bool,
    story_frozen: bool,
) -> str:
    parts: list[str] = []
    p = _WORLD_PREFIX

    if executed:
        # Describe what happened, not just that a hand moved
        action_desc = "; ".join(executed)
        parts.append(f"{p} {action_desc} executed.")

    if novel_tools:
        parts.append(f"{p} First time using: {', '.join(novel_tools)}.")

    if action_frozen:
        parts.append(
            f"{p} You have used the exact same action {_FREEZE_THRESHOLD} turns in a row. "
            "It is not working. Do something different — different tool, different place."
        )

    if story_frozen:
        parts.append(
            f"{p} Your understanding has not changed in several turns. "
            "Look at the screenshot. Something is different. Describe what you actually see."
        )

    if recall_out:
        parts.append(f"{p} Memory:\n{recall_out}")

    for e in errors:
        hint = _hint(e)
        if fail_streak > 0:
            hint += f" ({fail_streak} consecutive failures)"
        parts.append(f"{p} Error: {hint}")

    if not executed and not errors:
        parts.append(
            f"{p} No action was taken. "
            "Write a bare action call after </SELF>, like: click(500, 300)"
        )

    if not has_screenshot:
        parts.append(f"{p} Screenshot unavailable.")

    return "\n".join(parts)


def _capture(crop: dict | None) -> str:
    try:
        r = subprocess.run(
            [sys.executable, str(_CAPTURE_SCRIPT)],
            input=json.dumps({"crop": crop}) if crop else "{}",
            capture_output=True, text=True, timeout=60,
        )
    except (subprocess.TimeoutExpired, Exception) as e:
        _log(f"capture failed: {e}")
        return ""
    if r.stderr:
        for line in r.stderr.strip().splitlines():
            _log(f"[capture] {line}")
    if not r.stdout or not r.stdout.strip():
        return ""
    try:
        return str(json.loads(r.stdout).get("screenshot_b64", ""))
    except json.JSONDecodeError:
        return ""


def _load_json(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _emit(executed: list, calls: list, errors: list, screenshot: str, fb: str) -> None:
    sys.stdout.write(json.dumps({
        "executed": executed, "extracted_code": calls, "malformed": errors,
        "screenshot_b64": screenshot, "feedback": fb,
    }))
    sys.stdout.flush()


def main() -> None:
    try:
        req = json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError:
        _emit([], [], ["Bad JSON"], "", f"{_WORLD_PREFIX} Internal error.")
        return

    raw = str(req.get("raw", ""))
    run_dir = str(req.get("run_dir", ""))
    is_debug = bool(req.get("debug", False))

    if is_debug or not run_dir:
        rd = Path(tempfile.mkdtemp(prefix="franz_debug_"))
    else:
        rd = Path(run_dir)

    crop = None
    cd = _load_json(rd.parent / "crop.json" if is_debug else rd / "crop.json")
    if isinstance(cd, dict) and all(k in cd for k in ("x1", "y1", "x2", "y2")):
        crop = cd

    allowed_data = _load_json(
        rd.parent / "allowed_tools.json" if is_debug else rd / "allowed_tools.json"
    )
    allowed = (
        set(allowed_data) & set(tools.TOOL_NAMES)
        if isinstance(allowed_data, list) and allowed_data
        else set(tools.TOOL_NAMES)
    )

    fail_streak = 0
    state_data = _load_json(rd / "state.json")
    if isinstance(state_data, dict):
        fail_streak = int(state_data.get("fail_streak", 0))

    tools.configure(physical=bool(_cfg.PHYSICAL_EXECUTION), run_dir=str(rd), crop=crop)

    ns: dict[str, object] = {"__builtins__": dict(_SAFE_BUILTINS)}
    for name in tools.TOOL_NAMES:
        ns[name] = getattr(tools, name)
    ns["print"] = lambda *a, **k: tools.write(
        k.get("sep", " ").join(str(x) for x in a) + str(k.get("end", "\n")))

    calls, parse_errors = _extract_calls(raw.strip(), allowed)

    errors: list[str] = list(parse_errors)
    recall_out = ""
    for line in calls:
        try:
            result = eval(compile(line, "<agent>", "eval"), ns)
            if isinstance(result, str) and result.strip():
                recall_out = result
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"
            errors.append(err)
            _log(f"Error on '{line}': {err}")

    executed = tools.get_results()
    screenshot = _capture(crop)

    current_tool_names = _extract_tool_names(calls)
    tool_history = _load_tool_history(rd)
    novel_tools = _detect_novelty(tool_history, current_tool_names)
    _save_tool_history(rd, tool_history, current_tool_names)

    # Detect frozen actions (same calls repeated) and frozen story (same perception)
    action_hash = _action_set_hash(raw)
    story_hash = _self_content_hash(raw)

    action_hashes = _load_hashes(rd, "action_hashes.json")
    story_hashes = _load_hashes(rd, "story_hashes.json")

    action_frozen = _is_frozen(action_hashes, action_hash)
    story_frozen = _is_frozen(story_hashes, story_hash)

    _save_hashes(rd, "action_hashes.json", action_hashes, action_hash)
    _save_hashes(rd, "story_hashes.json", story_hashes, story_hash)

    fb = _feedback(executed, errors, recall_out, bool(screenshot),
                   fail_streak, novel_tools, action_frozen, story_frozen)
    _emit(executed, calls, errors, screenshot, fb)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        _log(f"FATAL: {exc}")
        try:
            _emit([], [], [str(exc)], "", f"{_WORLD_PREFIX} Fatal error: {exc}")
        except Exception:
            pass
