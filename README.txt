## Development Summary

### What Franz Is
A self-rewriting agent where a 2B vision-language model (Qwen3-VL) rewrites a block of natural language (the "story") every turn. The story IS the agent — no conversation history, no memory database, no planner. Each turn: execute actions from the story, capture screenshot, get world feedback, rewrite the story.

---

### Challenges Faced and Current Status

**1. Model wrapping calls as `action(click(x,y))` — SOLVED**
The system prompt example said `action(args)` as a placeholder. The 2B model read `action` as the function name. Fixed by using concrete tool names in the example and adding an explicit rule: "Never write action(click(...)). Write click(...)."

**2. World feedback prefix imitation — PARTIALLY SOLVED, ONGOING**
The model learned to generate its own fake world feedback lines and append them after its action. First `[WORLD]` was imitable. Changed to `<<WORLD>>` — still imitable, model generated entire paragraphs of fake world reports at scale (turn 4: 1000 tokens, all hallucinated feedback). Now changed to `~~WORLD~~` — tilde-tilde is not a grammatical sentence start, breaks the model's completion instinct. Sanitization in `_sanitize_output` strips all three variants for backward compatibility.

**3. Contaminated story passed back to next turn — SOLVED**
When model appended `<<WORLD>>` lines to its action, the line `click(500,390)<<WORLD>>...` failed to parse as a valid call, so the action was silently dropped. `_sanitize_output` was updated to strip the world suffix before AST parsing, recovering the action.

**4. SST check firing false violations every turn — SOLVED**
The original check compared the incoming story against the previous VLM raw output as a prefix match. The story rewrites completely by design so this always failed. Replaced with a structural integrity check: does the output contain `<SELF>...</SELF>` and at least one bare tool call after it.

**5. Story freezing — same text repeated every turn — ONGOING CORE CHALLENGE**
The model's default behavior under uncertainty is to echo its input. Two variants:
- *Full freeze*: identical SELF block hash detected, fires story-frozen feedback
- *Action freeze*: SELF block varies slightly but action is always the same (e.g. `click(700, 500)` for 5 straight turns). Detected by hashing the action set separately from the story

Both detectors now fire independent feedback messages. Whether the model acts on them is the remaining open question.

**6. Feedback design — ONGOING**
The feedback was too sparse ("Look at the screen"), too narrative ("Your hand moved"), and provided no information the model could act on. Progressively stripped narrative elements. Current design is terse and factual: `click(700, 500) executed.` — no continuation cues, no imitable narrative structure. The "Look at the screen" line was removed entirely since it was triggering hallucinated visual descriptions.

**7. System prompt complexity vs 2B model capacity — PARTIALLY SOLVED**
Original prompt was ~800 tokens with randomized examples, complex rules, and placeholder text. Now ~350 tokens, static example, single-sentence rules. The remaining tension: the example still shows a paint canvas scenario which may bias the model's perception regardless of what the actual screen shows.

---

### Where the Work Lives Now

Yes — the active problem is concentrated in two files:

**`main.py`** — system prompt wording, `_sanitize_output`, world prefix constant

**`execute.py`** — feedback generation, freeze detection (action hash + story hash), world prefix constant

`tools.py`, `capture.py`, `panel.py`, `panel.html` are stable. The infrastructure is solid. The remaining challenge is purely behavioral: getting a 2B model to genuinely update its story and vary its actions in response to visual input rather than settling into repetitive loops.