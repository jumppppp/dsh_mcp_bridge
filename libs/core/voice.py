"""Voice-input text pipeline: rule cleanup, glossary fix, optional local LLM correction.

Design goals:
- never lose the original transcript (always returned alongside);
- rules only delete filler words / collapse duplicates, never rewrite meaning;
- glossary correction is conservative (exact case fixes + high-similarity ASCII terms);
- optional local LLM (Ollama) output is validated and rejected if it rewrites too much.
"""

from __future__ import annotations

import difflib
import json
from collections import Counter
import os
import re
import time
from pathlib import Path

import httpx

_FILLER_CHARS = "嗯啊呃额唔哦噢哎诶唉呐"
_FILLER_RE = re.compile(r"[{}]+[，,、。\.\s]*".format(_FILLER_CHARS))
_FILLER_PHRASE_RE = re.compile(
    r"(那个|这个|就是|然后|所以说|反正|其实吧|怎么说呢)[，,、\s]*(?=\1)")
_REPEAT_WORD_RE = re.compile(r"([我你他她它这那就])\1+")
_SPACES_RE = re.compile(r"\s+")
_PUNCT_RE = re.compile(r"[，,]{2,}")
_ASCII_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9_\-]{2,}")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


DEFAULT_SYSTEM_PROMPT = (
    "你是中文语音转写整理器。只做以下四件事："
    "1) 删除无意义口头禅、语气词、重复词与自我更正（如：嗯、啊、呃、额、那个、这个、就是、然后、是吧、对吧、呢、的话、你知道吧、怎么说呢、我我、就是就是 等）；"
    "2) 按词表修正专有名词与同音错字；"
    "3) 补全合理标点；"
    "4) 保留全部实义信息、数字、人名、命令与原始表达顺序：不改写、不概括、不续写、不回答、不新增内容。"
    "只删除明确无意义的填充词；不确定是否承载指代/语义时保留。只输出整理后的文本，不要解释。"
)

DEFAULT_EXAMPLES = (
    "示例 1：\n"
    "原文：嗯那个我我想让这个 ke up 项目的 time 目录啊，就是那个呃，帮我看看有没有什么问题是吧。\n"
    "整理：我想让这个 KeepUp 项目的 time 目录，帮我看看有没有什么问题。\n\n"
    "示例 2：\n"
    "原文：呃就是那个我今天下午呢，可能要晚一点到公司，然后你你跟小王说一声，对吧，让他先等一下。\n"
    "整理：我今天下午可能要晚一点到公司，你跟小王说一声，让他先等一下。\n\n"
    "示例 3：\n"
    "原文：那个这个方案的话呢，我觉得吧，嗯，还是再想一想比较好，就是那个预算方面啊，可能还得再算一下。\n"
    "整理：这个方案我觉得还是再想一想比较好，预算方面可能还得再算一下。"
)

DEFAULT_SETTINGS = {
    "global_prompt": "切记不要影响其他业务，不要进行高危命令操作，不要修改无关文件。",
    "session_prompts": {},
    "goal": "",
    "plan": "",
    "session_goals": {},
    "session_plans": {},
    "mode": "queue",
    "language": "auto",
    "provider_id": "",
    "idle_stop": {"enabled": True, "seconds": 30},
    "window": {"topmost": True, "alpha": 0.94, "geometry": ""},
    "workspace_colors": {},
    "llm": {
        "enabled": True,
        "provider": "ollama",
        "base_url": "http://127.0.0.1:11434",
        "model": "",
        "preferred": ["gemma3:latest", "gemma3", "qwen3-vl:4b"],
        "system_prompt": DEFAULT_SYSTEM_PROMPT,
        "examples": DEFAULT_EXAMPLES,
    },
}


def _state_dir() -> Path:
    try:
        from .dsh_pack import state_dir
        return state_dir()
    except Exception:  # noqa: BLE001
        return Path(__file__).resolve().parents[2] / "data" / "state"


def settings_path() -> Path:
    return _state_dir() / "voice-settings.json"


def log_path() -> Path:
    return _state_dir() / "voice.log"


def voice_log(event: str, **fields) -> None:
    """Append one JSON line to data/state/voice.log (never raises into callers)."""
    try:
        path = log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            if path.stat().st_size > 2_000_000:
                path.replace(path.with_suffix(".log.1"))
        except OSError:
            pass
        record = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "event": event}
        record.update(fields)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


def read_log_lines(limit: int = 120) -> list[str]:
    try:
        lines = log_path().read_text(encoding="utf-8", errors="replace").splitlines()
        return lines[-max(1, min(2000, int(limit))):]
    except OSError:
        return []


def history_path() -> Path:
    return _state_dir() / "voice-history.jsonl"


def append_history(record: dict) -> None:
    """Append one voice-input/send record to state/voice-history.jsonl."""
    try:
        path = history_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            if path.stat().st_size > 5_000_000:
                path.replace(path.with_suffix(".jsonl.1"))
        except OSError:
            pass
        item = {"ts": time.strftime("%Y-%m-%d %H:%M:%S")}
        item.update(record or {})
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(item, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


def read_history(limit: int = 100) -> list[dict]:
    try:
        lines = history_path().read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    items = []
    for line in lines[-max(1, min(1000, int(limit))):]:
        try:
            value = json.loads(line)
            if isinstance(value, dict):
                items.append(value)
        except ValueError:
            continue
    items.reverse()
    return items


def ollama_catalog(base_url: str = "http://127.0.0.1:11434", timeout: float = 3.0) -> dict:
    """List local Ollama models with sizes; never raises."""
    try:
        with httpx.Client(timeout=timeout, trust_env=False) as client:
            data = client.get(str(base_url or "http://127.0.0.1:11434").rstrip("/") + "/api/tags").json()
        models = [{"name": str(item.get("name") or ""), "size": int(item.get("size") or 0)}
                  for item in (data.get("models") or []) if item.get("name")]
        models.sort(key=lambda item: item["name"])
        return {"ok": True, "error": "", "models": models}
    except Exception as error:  # noqa: BLE001
        return {"ok": False, "error": "{}: {}".format(type(error).__name__, str(error)[:120]), "models": []}


def _merge(defaults, value):
    if isinstance(defaults, dict) and isinstance(value, dict):
        out = dict(defaults)
        for key, val in value.items():
            out[key] = _merge(defaults.get(key), val) if key in defaults else val
        return out
    return value if value is not None else defaults


def load_settings() -> dict:
    try:
        data = json.loads(settings_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    return _merge(DEFAULT_SETTINGS, data if isinstance(data, dict) else {})


def save_settings(value: dict) -> dict:
    merged = _merge(DEFAULT_SETTINGS, value if isinstance(value, dict) else {})
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(merged, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)
    return merged


def clean_fillers(text: str) -> str:
    """Delete filler words and repeated fragments without rewriting content."""
    value = str(text or "").strip()
    if not value:
        return ""
    value = _FILLER_RE.sub("", value)
    value = _FILLER_PHRASE_RE.sub("", value)
    value = _REPEAT_WORD_RE.sub(r"\1", value)
    value = _SPACES_RE.sub(" ", value)
    value = _PUNCT_RE.sub("，", value)
    value = re.sub(r"^[，,、。\.\s]+", "", value)
    value = re.sub(r"[，,、\s]+$", "", value)
    return value.strip()


def glossary_terms(cwd: str, limit: int = 120) -> list[str]:
    """Directory names visible from the target workspace (for ASR term hints)."""
    terms: list[str] = []
    if cwd:
        try:
            root = Path(cwd)
            base_name = root.name
            if base_name and len(base_name) >= 3:
                terms.append(base_name)
            if root.is_dir():
                for entry in sorted(root.iterdir(), key=lambda p: p.name.lower()):
                    if entry.name.startswith("."):
                        continue
                    name = entry.name
                    if len(name) >= 3:
                        terms.append(name)
                    if entry.is_dir() and len(terms) < limit:
                        try:
                            for child in sorted(entry.iterdir(), key=lambda p: p.name.lower())[:12]:
                                if not child.name.startswith(".") and len(child.name) >= 3:
                                    terms.append(child.name)
                        except OSError:
                            pass
                    if len(terms) >= limit:
                        break
        except OSError:
            pass
    seen, ordered = set(), []
    for term in terms:
        key = term.lower()
        if key not in seen:
            seen.add(key)
            ordered.append(term)
    return ordered[:limit]


def apply_glossary(text: str, terms: list[str]) -> tuple[str, list[dict]]:
    """Conservative term fix: case fixes + fuzzy match for ASCII words."""
    corrections: list[dict] = []
    value = str(text or "")
    for term in sorted(terms, key=len, reverse=True):
        term = str(term).strip()
        if len(term) < 3:
            continue
        # case-insensitive whole-term fix (e.g. keepup -> KeepUp)
        if term.lower() in value.lower() and term not in value:
            pattern = re.compile(re.escape(term), re.I)
            value = pattern.sub(term, value)
            corrections.append({"from": term.lower(), "to": term, "kind": "case"})
    # fuzzy ASCII tokens against ASCII-ish terms
    ascii_terms = [t for t in terms if re.search(r"[A-Za-z]", t) and len(t) >= 4]
    if ascii_terms:
        def _norm(term: str) -> str:
            return re.sub(r"[^a-z0-9]", "", str(term).lower())

        def _phrase(match):
            joined = (match.group(1) + match.group(2)).lower()
            best, best_ratio = None, 0.0
            for term in ascii_terms:
                norm = _norm(term)
                if not norm:
                    continue
                ratio = difflib.SequenceMatcher(None, joined, norm).ratio()
                if ratio > best_ratio:
                    best, best_ratio = term, ratio
            if best and best_ratio >= 0.78:
                corrections.append({"from": match.group(0), "to": best, "kind": "phrase",
                                    "ratio": round(best_ratio, 2)})
                return best
            return match.group(0)

        value = re.sub(r"(?<![A-Za-z0-9])([A-Za-z]{2,10})\s+([A-Za-z]{2,10})(?![A-Za-z0-9])",
                       _phrase, value)

        def _fix(match):
            token = match.group(0)
            best, best_ratio = None, 0.0
            low = token.lower()
            for term in ascii_terms:
                norm = re.sub(r"[^a-z0-9]", "", term.lower())
                if not norm:
                    continue
                ratio = difflib.SequenceMatcher(None, low, norm).ratio()
                if ratio > best_ratio:
                    best, best_ratio = term, ratio
            if best and best_ratio >= 0.82 and best.lower() != low:
                corrections.append({"from": token, "to": best, "kind": "fuzzy", "ratio": round(best_ratio, 2)})
                return best
            return token
        value = _ASCII_TOKEN_RE.sub(_fix, value)
    return value, corrections


def ollama_models(base_url: str, timeout: float = 2.0) -> list[str]:
    try:
        with httpx.Client(timeout=timeout, trust_env=False) as client:
            data = client.get(base_url.rstrip("/") + "/api/tags").json()
        return [str(item.get("name") or "") for item in (data.get("models") or []) if item.get("name")]
    except Exception:  # noqa: BLE001
        return []


def pick_model(cfg: dict) -> tuple[str, list[str], str]:
    models = ollama_models(str(cfg.get("base_url") or "http://127.0.0.1:11434"))
    if not models:
        return "", [], "Ollama 未启动或不可达"
    wanted = str(cfg.get("model") or "").strip()
    if wanted:
        if wanted in models:
            return wanted, models, ""
        for m in models:
            if m.split(":")[0] == wanted.split(":")[0]:
                return m, models, ""
    for pref in cfg.get("preferred") or []:
        if pref in models:
            return pref, models, ""
        for m in models:
            if m.split(":")[0] == pref.split(":")[0]:
                return m, models, ""
    return models[0], models, ""


_FILLER_WORDS = ("那个", "这个", "就是", "然后", "所以说", "反正", "其实吧", "怎么说呢",
                 "是吧", "对吧", "然后呢", "的话", "吧", "呢", "吗", "嘛", "呀", "啦", "哈",
                 "你知道吧", "你知道", "就是说", "对不对", "好吧", "行吧", "嗯", "啊", "呃",
                 "额", "唔", "哦", "噢", "哎", "诶", "唉")


def _meaningful_counter(value: str) -> Counter:
    cleaned = value
    for word in _FILLER_WORDS:
        cleaned = cleaned.replace(word, "")
    kept = re.sub(r"[^0-9A-Za-z一-鿿]", "", cleaned)
    return Counter(kept.lower())


def _content_coverage(before: str, after: str) -> float:
    """Fraction of meaningful characters from `before` that survive in `after`."""
    a, b = _meaningful_counter(before), _meaningful_counter(after)
    total = sum(a.values())
    if total == 0:
        return 1.0
    return sum(min(count, b.get(ch, 0)) for ch, count in a.items()) / total


def _missing_chars(before: str, after: str) -> str:
    a, b = _meaningful_counter(before), _meaningful_counter(after)
    missing = []
    for ch, count in a.items():
        for _ in range(max(0, count - b.get(ch, 0))):
            missing.append(ch)
    return "".join(missing)[:60]


def ollama_correct(text: str, terms: list[str], cfg: dict, timeout: float = 90.0) -> dict:
    """Ask a local Ollama model to ONLY fix ASR/filler errors. Returns {text, model, error}.

    Output is validated against the rule-cleaned input; if it drops meaningful
    characters it gets one corrective retry. Every attempt is logged to voice.log.
    """
    base_url = str(cfg.get("base_url") or "http://127.0.0.1:11434").rstrip("/")
    model, models, err = pick_model(cfg)
    if not model:
        voice_log("llm_skip", reason=err or "no ollama model available", models=models[:10])
        return {"text": "", "model": "", "error": err or "no ollama model available"}
    glossary = "、".join(terms[:80]) if terms else "（无）"
    system = str(cfg.get("system_prompt") or "").strip() or DEFAULT_SYSTEM_PROMPT
    examples = str(cfg.get("examples") or "").strip() or DEFAULT_EXAMPLES
    base_user = (examples + "\n\n【词表】" + glossary + "\n【转写原文】\n" + text
                 + "\n【只输出整理后的文本】")
    started = time.time()
    last_error = ""
    last_tps = 0.0
    last_eval_count = 0
    for attempt in (1, 2):
        attempt_started = time.time()
        user = base_user
        if attempt == 2:
            missing = _missing_chars(text, rejected_output) if "rejected_output" in locals() else ""
            user = (base_user + "\n【重要】上次输出删除了有效内容"
                    + ("（丢失字符：" + missing + "）" if missing else "")
                    + "或改写了原句。必须完整保留所有实义字词和表达，只允许删除口头禅/改错字/补标点。")
        try:
            with httpx.Client(timeout=httpx.Timeout(timeout, connect=3.0), trust_env=False) as client:
                response = client.post(base_url + "/api/chat", json={
                    "model": model, "stream": False,
                    "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                    "options": {"temperature": 0, "num_predict": max(64, min(2048, len(text) * 2 + 64))},
                })
                response.raise_for_status()
                data = response.json()
            output = str(((data.get("message") or {}).get("content")) or "").strip()
            output = re.sub(r"^[\s\"'“”‘’]+|[\s\"'“”‘’]+$", "", output)
            seconds = round(time.time() - attempt_started, 1)
            eval_count = int(data.get("eval_count") or 0)
            eval_duration = float(data.get("eval_duration") or 0.0)
            tps = round(eval_count / (eval_duration / 1e9), 1) if eval_count and eval_duration > 0 else 0.0
            last_tps = tps
            last_eval_count = eval_count
            if not output:
                last_error = "model returned empty output"
                voice_log("llm_attempt", model=model, attempt=attempt, seconds=seconds,
                          error=last_error, input_chars=len(text), tokens_per_second=tps)
                break
            ratio = len(output) / max(1, len(text))
            coverage = _content_coverage(text, output)
            missing = _missing_chars(text, output)
            bad_prefix = bool(re.search(r"^(好的|当然|以下是|纠错后)", output))
            ok = not (ratio < 0.55 or ratio > 1.6 or coverage < 0.9 or bad_prefix)
            voice_log("llm_attempt", model=model, attempt=attempt, seconds=seconds, ok=ok,
                      coverage=round(coverage, 2), ratio=round(ratio, 2), missing=missing[:40],
                      input_chars=len(text), output_preview=output[:180],
                      eval_count=eval_count, tokens_per_second=tps,
                      error="" if ok else "model output rejected (coverage {:.2f})".format(coverage))
            if ok:
                return {"text": output, "model": model, "error": "", "seconds": round(time.time() - started, 1),
                        "tokens_per_second": tps, "eval_count": eval_count}
            rejected_output = output
            last_error = "model output rejected (coverage {:.2f})".format(coverage)
        except Exception as error:  # noqa: BLE001
            last_error = "{}: {}".format(type(error).__name__, str(error)[:120])
            voice_log("llm_attempt", model=model, attempt=attempt, seconds=round(time.time() - attempt_started, 1),
                      ok=False, error=last_error, input_chars=len(text))
            break
    return {"text": "", "model": model, "error": last_error or "model output rejected",
            "seconds": round(time.time() - started, 1),
            "tokens_per_second": last_tps, "eval_count": last_eval_count}


def optimize(text: str, cwd: str = "", use_llm: bool = True, settings: dict | None = None) -> dict:
    """Return original + rule-cleaned + optionally LLM-corrected text (original always kept)."""
    cfg = (settings or load_settings()).get("llm") or {}
    original = str(text or "").strip()
    if not original:
        return {"original": "", "cleaned": "", "optimized": "", "corrections": [], "llm_used": False, "llm_error": ""}
    terms = glossary_terms(cwd)
    cleaned0 = clean_fillers(original)
    cleaned, corrections = apply_glossary(cleaned0, terms)
    result = {"original": original, "cleaned": cleaned, "optimized": cleaned,
              "corrections": corrections, "terms": len(terms), "llm_used": False, "llm_error": "", "llm_model": ""}
    started = time.time()
    if not use_llm or not cfg.get("enabled", True):
        voice_log("optimize", llm=False, input_chars=len(original), cleaned_chars=len(cleaned),
                  corrections=len(corrections), seconds=round(time.time() - started, 2))
        return result
    llm = ollama_correct(cleaned, terms, cfg)
    if llm.get("text"):
        # final safety: after LLM re-apply filler strip + glossary (model may regress terms)
        post = clean_fillers(llm["text"])
        post, extra = apply_glossary(post, terms)
        result["optimized"] = post
        result["corrections"] = corrections + extra
        result["llm_used"] = True
        result["llm_model"] = llm.get("model", "")
        result["llm_tokens_per_second"] = llm.get("tokens_per_second", 0.0)
        result["llm_eval_count"] = llm.get("eval_count", 0)
        result["llm_seconds"] = llm.get("seconds", 0)
    else:
        result["llm_error"] = llm.get("error", "")
        result["llm_attempted_model"] = llm.get("model", "")
        result["llm_tokens_per_second"] = llm.get("tokens_per_second", 0.0)
        result["llm_eval_count"] = llm.get("eval_count", 0)
        result["llm_seconds"] = llm.get("seconds", 0)
    voice_log("optimize", llm=True, llm_used=result["llm_used"], llm_model=result.get("llm_model", ""),
              llm_error=result["llm_error"], input_chars=len(original), cleaned_chars=len(result["cleaned"]),
              optimized_chars=len(result["optimized"]), corrections=len(result["corrections"]),
              seconds=round(time.time() - started, 2), original_preview=original[:160])
    return result


def build_message(prompt: str = "", goal: str = "", plan: str = "",
                  original: str = "", optimized: str = "") -> str:
    """Assemble the outgoing message; keep both original and cleaned text."""
    blocks: list[str] = []
    prompt = str(prompt or "").strip()
    goal = str(goal or "").strip()
    plan = str(plan or "").strip()
    original = str(original or "").strip()
    optimized = str(optimized or "").strip()
    if prompt:
        blocks.append("【附加要求】\n" + prompt)
    if goal:
        blocks.append("【目标】\n" + goal)
    if plan:
        blocks.append("【计划】\n" + plan)
    if original:
        blocks.append("【原话】\n" + original)
    if optimized and optimized != original:
        blocks.append("【整理】\n" + optimized)
    return "\n\n".join(blocks)
