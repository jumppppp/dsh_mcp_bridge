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
    "window": {"topmost": True, "alpha": 0.94, "geometry": ""},
    "llm": {
        "enabled": True,
        "provider": "ollama",
        "base_url": "http://127.0.0.1:11434",
        "model": "",
        "preferred": ["gemma3:latest", "gemma3", "qwen3-vl:4b"],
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
                 "是吧", "对吧", "然后呢", "嗯", "啊", "呃", "额", "唔", "哦", "噢", "哎", "诶", "唉")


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


def ollama_correct(text: str, terms: list[str], cfg: dict, timeout: float = 90.0) -> dict:
    """Ask a local Ollama model to ONLY fix ASR/filler errors. Returns {text, model, error}."""
    base_url = str(cfg.get("base_url") or "http://127.0.0.1:11434").rstrip("/")
    model, models, err = pick_model(cfg)
    if not model:
        return {"text": "", "model": "", "error": err or "no ollama model available"}
    glossary = "、".join(terms[:80]) if terms else "（无）"
    system = (
        "你是语音转写整理器。只做三件事：1) 删除无意义口头禅和重复词（嗯、啊、呃、额、那个、这个、就是、然后、是吧、对吧 等）；"
        "2) 按词表修正专有名词和同音错字；3) 补合理标点。必须保留原意、全部事实和原始表达，"
        "不要改写句子、不概括、不续写、不删有效信息（如‘帮我看看’这类有意义的短语必须保留）；只删除明确的口头禅。只输出整理后的文本，不要解释。"
    )
    user = ("示例：\n原文：嗯那个我我想让这个 ke up 项目的 time 目录啊，就是那个呃，帮我看看有没有什么问题是吧。\n"
            "整理：我想让这个 KeepUp 项目的 time 目录，帮我看看有没有什么问题。\n\n"
            "【词表】" + glossary + "\n【转写原文】\n" + text + "\n【只输出纠正后的文本】")
    started = time.time()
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
        if not output:
            return {"text": "", "model": model, "error": "model returned empty output", "seconds": round(time.time() - started, 1)}
        ratio = len(output) / max(1, len(text))
        coverage = _content_coverage(text, output)
        if (ratio < 0.55 or ratio > 1.6 or coverage < 0.9
                or re.search(r"^(好的|当然|以下是|纠错后)", output)):
            return {"text": "", "model": model,
                    "error": "model output rejected (coverage {:.2f})".format(coverage),
                    "seconds": round(time.time() - started, 1)}
        return {"text": output, "model": model, "error": "", "seconds": round(time.time() - started, 1)}
    except Exception as error:  # noqa: BLE001
        return {"text": "", "model": model, "error": "{}: {}".format(type(error).__name__, str(error)[:120]),
                "seconds": round(time.time() - started, 1)}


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
    if not use_llm or not cfg.get("enabled", True):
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
    else:
        result["llm_error"] = llm.get("error", "")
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
