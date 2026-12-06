"""Normalize provider-reported run usage while preserving missing measurements."""
import math


def measure(value, **extra):
    if not isinstance(value, dict):
        value = {}
    aliases = {
        "input": ("inputTokens", "input_tokens", "prompt_tokens", "promptTokens"),
        "output": ("outputTokens", "output_tokens", "completion_tokens", "completionTokens"),
        "cached": ("cachedInputTokens", "cache_read_input_tokens", "cache_read_tokens", "prompt_cache_hit_tokens", "cachedInput"),
        "total": ("totalTokens", "total_tokens"),
    }
    out = {}
    for key, names in aliases.items():
        for name in names:
            v = value.get(name)
            if type(v) is int and v >= 0:
                out[key] = v
                break
    if "total" not in out and {"input", "output"} <= out.keys():
        out["total"] = out["input"] + out["output"]
    usd = extra.get("usd")
    if type(usd) in (int, float) and math.isfinite(usd) and usd >= 0:
        out["usd"] = usd
    return out


def summary(rows):
    runs = len(rows)
    known = [r for r in rows if "total" in r]
    cost = [r["usd"] for r in rows if "usd" in r]
    elapsed = [r["duration"] for r in rows if "duration" in r]
    return {
        "runs": runs, "known_tokens": len(known), "tokens": sum(r["total"] for r in known),
        "known_cost": len(cost), "usd": round(sum(cost), 6),
        "known_duration": len(elapsed), "seconds": round(sum(elapsed), 2),
    }
