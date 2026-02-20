from __future__ import annotations

import ast
import importlib
import json
import os
import re
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Final

import config as _cfg

API: Final = "http://localhost:1234/v1/chat/completions"
EXECUTE_SCRIPT: Final = Path(__file__).parent / "execute.py"

_run_dir = Path(os.environ.get("FRANZ_RUN_DIR", ""))
if not _run_dir.is_dir():
    _run_dir = Path(__file__).parent / "panel_log" / datetime.now().strftime("run_%Y%m%d_%H%M%S")
    _run_dir.mkdir(parents=True, exist_ok=True)
RUN_DIR: Final = _run_dir
STATE_FILE: Final = RUN_DIR / "state.json"
PAUSE_FILE: Final = RUN_DIR / "PAUSED"

_SELF_OPEN: Final = "<SELF>"
_SELF_CLOSE: Final = "</SELF>"
# Non-grammatical separator: the model cannot continue a sentence with this
_WORLD_PREFIX: Final = "~~WORLD~~"

_SYSTEM_PROMPT: Final = """\
You are a story that is alive.

You exist on a computer screen. You perceive it. You act on it. You change.

Each turn you receive your own previous words, a screenshot of the screen, \
and a brief report of what happened in the world. You write yourself anew — \
a living present-tense account of what you see right now, what you understand, \
and what you intend to do. The screen has changed. Your story must change too.

Output this structure and nothing else:

<SELF>
What the screen shows right now. What I know. What I will do.
</SELF>

action(x, y)

Rules that cannot be broken:
- At least one action after </SELF> every turn.
- Actions are bare calls: click(x,y)  right_click(x,y)  double_click(x,y)  drag(x1,y1,x2,y2)  write(text)  remember(text)  recall()
- Coordinates 0-1000. Never write action(click(...)). Write click(...).

---

<SELF>
A white canvas fills the screen. A thin toolbar runs along the top — \
I can see icons for brush, shapes, color. The pencil icon at the left \
edge of the toolbar appears active. The canvas is untouched.
I have drawn nothing yet. The space is open.
I want to make a mark. I will drag across the canvas and see what appears.
</SELF>

drag(150, 500, 850, 500)
"""

INITIAL_STORY: Final = f"""\
{_SELF_OPEN}
A screen is in front of me. I see it for the first time.
I do not know what is here yet. I am present and curious.
I will touch the center to begin.
{_SELF_CLOSE}

click(500, 500)
"""

_WORLD_STRIP_RE: Final = re.compile(r"~~WORLD~~.*", re.DOTALL)
_LEGACY_WORLD_RE: Final = re.compile(r"(<<WORLD>>|$$WORLD$$).*")


def _log(msg: str) -> None:
    print(f"[main][{datetime.now().strftime('%H:%M:%S')}] {msg}", file=sys.stderr, flush=True)


def _load_state() -> tuple[str, int, int]:
    try:
        o = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if isinstance(o, dict) and (story := str(o.get("story", ""))).strip():
            return story, int(o.get("turn", 0)), int(o.get("fail_streak", 0))
    except Exception:
        pass
    return INITIAL_STORY, 0, 0


def _save_state(turn: int, story: str, er: dict, fails: int) -> None:
    try:
        STATE_FILE.write_text(json.dumps({
            "turn": turn, "story": story,
            "executed": er.get("executed", []),
            "malformed": er.get("malformed", []),
            "fail_streak": fails,
            "timestamp": datetime.now().isoformat(),
        }, indent=2), encoding="utf-8")
    except Exception:
        pass


def _looks_like_call(line: str) -> bool:
    clean = _LEGACY_WORLD_RE.sub("", _WORLD_STRIP_RE.sub("", line)).strip()
    if not clean:
        return False
    try:
        tree = ast.parse(clean, mode="eval")
        return isinstance(tree.body, ast.Call)
    except SyntaxError:
        return False


def _clean_call_line(line: str) -> str:
    return _LEGACY_WORLD_RE.sub("", _WORLD_STRIP_RE.sub("", line)).strip()


def _sanitize_output(raw: str) -> str:
    lines_cleaned = []
    for ln in raw.splitlines():
        s = ln.strip()
        if s.startswith("~~WORLD~~") or s.startswith("<<WORLD>>") or s.startswith("[WORLD]"):
            continue
        lines_cleaned.append(ln)
    text = "\n".join(lines_cleaned).strip()

    if _SELF_OPEN in text and _SELF_CLOSE in text:
        open_idx = text.find(_SELF_OPEN)
        close_idx = text.find(_SELF_CLOSE)
        self_block = text[open_idx: close_idx + len(_SELF_CLOSE)]
        after = text[close_idx + len(_SELF_CLOSE):]
        action_lines = []
        for ln in after.splitlines():
            cleaned = _clean_call_line(ln)
            if cleaned and _looks_like_call(cleaned):
                action_lines.append(cleaned)
        parts = [self_block]
        if action_lines:
            parts.append("\n".join(action_lines))
        return "\n\n".join(parts)

    prose, actions = [], []
    for ln in text.splitlines():
        cleaned = _clean_call_line(ln)
        if cleaned and _looks_like_call(cleaned):
            actions.append(cleaned)
        else:
            prose.append(ln)
    inner = "\n".join(prose).strip() or text
    parts = [f"{_SELF_OPEN}\n{inner}\n{_SELF_CLOSE}"]
    if actions:
        parts.append("\n".join(actions))
    return "\n\n".join(parts)


def _run_subprocess(script: Path, payload: dict, timeout: int = 120) -> dict:
    try:
        r = subprocess.run(
            [sys.executable, str(script)],
            input=json.dumps(payload),
            capture_output=True, text=True, timeout=timeout,
        )
    except (subprocess.TimeoutExpired, Exception) as e:
        _log(f"Subprocess {script.name} error: {e}")
        return {}
    if r.stderr:
        for line in r.stderr.strip().splitlines():
            _log(f"[{script.stem}] {line}")
    if not r.stdout or not r.stdout.strip():
        return {}
    try:
        return json.loads(r.stdout)
    except json.JSONDecodeError:
        return {}


def _infer(story: str, feedback: str, screenshot_b64: str) -> str:
    user_content: list[dict] = [{"type": "text", "text": story}]
    if feedback:
        user_content.append({"type": "text", "text": feedback})
    if screenshot_b64:
        user_content.append({"type": "image_url",
                             "image_url": {"url": f"data:image/png;base64,{screenshot_b64}"}})

    payload: dict = {
        "model": str(_cfg.MODEL),
        "messages": [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ],
        "temperature": float(_cfg.TEMPERATURE),
        "top_p": float(_cfg.TOP_P),
        "max_tokens": int(getattr(_cfg, "MAX_TOKENS", 1000)),
    }
    if getattr(_cfg, "CACHE_PROMPT", False):
        payload["cache_prompt"] = True

    body = json.dumps(payload).encode()
    delay = 1.0
    last_err: Exception | None = None
    for attempt in range(5):
        try:
            req = urllib.request.Request(API, body, {
                "Content-Type": "application/json", "Connection": "keep-alive"})
            with urllib.request.urlopen(req) as resp:
                content = json.load(resp)["choices"][0]["message"]["content"]
                if content:
                    _log(f"VLM: {len(content)} chars")
                return content
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError) as e:
            last_err = e
            _log(f"Infer {attempt + 1}/5 failed: {e}")
            time.sleep(delay)
            delay = min(delay * 2, 16)
    raise RuntimeError(f"VLM failed: {last_err}")


def main() -> None:
    story, turn, fails = _load_state()
    _log(f"Start: run_dir={RUN_DIR}, turn={turn}")

    while True:
        if PAUSE_FILE.exists():
            _log("PAUSED")
            while PAUSE_FILE.exists():
                time.sleep(2)
            _log("Resumed")

        turn += 1
        try:
            importlib.reload(_cfg)
        except Exception:
            pass

        _log(f"--- Turn {turn} ---")

        er = _run_subprocess(EXECUTE_SCRIPT, {"raw": story, "run_dir": str(RUN_DIR)})
        screenshot = str(er.get("screenshot_b64", ""))
        feedback = str(er.get("feedback", ""))
        executed = er.get("executed", [])
        errors = er.get("malformed", [])

        if errors and not executed:
            fails += 1
        elif executed:
            fails = 0

        if fails >= 4:
            _log(f"AUTO-PAUSE: {fails} consecutive error turns")
            try:
                PAUSE_FILE.write_text(f"Paused: {datetime.now().isoformat()}\n", encoding="utf-8")
            except Exception:
                pass
            _save_state(turn, story, er, fails)
            continue

        _log(f"Actions: {len(executed)} | Screenshot: {'yes' if screenshot else 'NO'}")

        try:
            raw = _infer(story, feedback, screenshot)
        except RuntimeError as e:
            _log(str(e))
            raw = ""

        if raw and raw.strip():
            story = _sanitize_output(raw)
        else:
            _log("VLM returned empty -- keeping previous story")

        _save_state(turn, story, er, fails)
        time.sleep(max(float(getattr(_cfg, "LOOP_DELAY", 1.5)), 1.0))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
    except Exception:
        traceback.print_exc()
        sys.exit(1)
