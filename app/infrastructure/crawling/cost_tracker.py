"""
Token + USD cost tracker for OpenAI CUA actor.

Persists per-call records to tmp/outputs/cost_log.json so cumulative cost
survives across pipeline runs. Enforces a hard budget cap when set.

Pricing reference (per 1M tokens, USD) — override via env if OpenAI updates rates:
    OPENAI_CUA_PRICE_INPUT_PER_M
    OPENAI_CUA_PRICE_CACHED_PER_M
    OPENAI_CUA_PRICE_OUTPUT_PER_M
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any


# Default pricing per 1M tokens (gpt-5.4-mini, May 2026; update via env vars)
_DEFAULT_PRICES = {
    "gpt-5.4":              {"input": 3.00,  "cached": 0.30,  "output": 12.00},
    "gpt-5.4-mini":         {"input": 0.25,  "cached": 0.025, "output": 1.00},
    "computer-use-preview": {"input": 3.00,  "cached": 0.75,  "output": 12.00},
    "gpt-4o":               {"input": 2.50,  "cached": 1.25,  "output": 10.00},
    "gpt-4o-mini":          {"input": 0.15,  "cached": 0.075, "output": 0.60},
}


class BudgetExceeded(RuntimeError):
    """Raised when cumulative cost exceeds MAX_COST_USD hard cap."""


class CostTracker:
    """Thread-safe USD + token tracker w/ persistent log."""

    def __init__(
        self,
        log_path: str | Path = "./tmp/outputs/cost_log.json",
        max_cost_usd: float | None = None,
        model: str = "gpt-5.4-mini",
    ):
        self.log_path = Path(log_path)
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self.max_cost_usd = max_cost_usd
        self.model = model
        self._lock = threading.Lock()

        prices = _DEFAULT_PRICES.get(model, _DEFAULT_PRICES["gpt-5.4-mini"])
        self.price_in = float(os.getenv("OPENAI_CUA_PRICE_INPUT_PER_M", prices["input"]))
        self.price_cached = float(os.getenv("OPENAI_CUA_PRICE_CACHED_PER_M", prices["cached"]))
        self.price_out = float(os.getenv("OPENAI_CUA_PRICE_OUTPUT_PER_M", prices["output"]))

        self._calls: list[dict[str, Any]] = []
        self._near_limit_warned = False
        self._totals = {
            "input_tokens": 0,
            "cached_tokens": 0,
            "output_tokens": 0,
            "calls": 0,
            "cost_usd": 0.0,
        }
        self._per_source: dict[str, dict[str, Any]] = {}

        if self.log_path.exists():
            try:
                prev = json.loads(self.log_path.read_text(encoding="utf-8"))
                self._totals = prev.get("totals", self._totals)
                self._per_source = prev.get("per_source", {})
                self._calls = prev.get("calls", [])[-200:]  # cap history
            except Exception:
                pass

    def estimate_cost(self, in_tok: int, cached_tok: int, out_tok: int) -> float:
        new_input = max(0, in_tok - cached_tok)
        return (
            (new_input * self.price_in / 1_000_000)
            + (cached_tok * self.price_cached / 1_000_000)
            + (out_tok * self.price_out / 1_000_000)
        )

    def record(
        self,
        in_tok: int,
        cached_tok: int,
        out_tok: int,
        source: str = "default",
        action: str = "",
    ) -> dict[str, Any]:
        cost = self.estimate_cost(in_tok, cached_tok, out_tok)

        with self._lock:
            self._totals["input_tokens"] += in_tok
            self._totals["cached_tokens"] += cached_tok
            self._totals["output_tokens"] += out_tok
            self._totals["calls"] += 1
            self._totals["cost_usd"] += cost

            src = self._per_source.setdefault(source, {
                "input_tokens": 0, "cached_tokens": 0, "output_tokens": 0,
                "calls": 0, "cost_usd": 0.0,
            })
            src["input_tokens"] += in_tok
            src["cached_tokens"] += cached_tok
            src["output_tokens"] += out_tok
            src["calls"] += 1
            src["cost_usd"] += cost

            entry = {
                "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                "source": source,
                "action": action[:80],
                "in": in_tok,
                "cached": cached_tok,
                "out": out_tok,
                "cost_usd": round(cost, 6),
                "running_total_usd": round(self._totals["cost_usd"], 6),
            }
            self._calls.append(entry)
            self._calls = self._calls[-500:]
            self._persist()

            if self.max_cost_usd is not None:
                if self._totals["cost_usd"] > self.max_cost_usd:
                    raise BudgetExceeded(
                        f"Cumulative OpenAI cost ${self._totals['cost_usd']:.4f} exceeds "
                        f"MAX_COST_USD=${self.max_cost_usd:.2f}."
                    )
                if (
                    not self._near_limit_warned
                    and self.max_cost_usd > 0
                    and self._totals["cost_usd"] >= 0.8 * self.max_cost_usd
                ):
                    self._near_limit_warned = True
                    entry["near_limit"] = True

        print(
            f"  [Cost] {source}: in={in_tok} (cached={cached_tok}) out={out_tok} "
            f"= ${cost:.4f} | total ${self._totals['cost_usd']:.4f}"
            + (f" / ${self.max_cost_usd:.2f} cap" if self.max_cost_usd else "")
        )
        return entry

    def _persist(self) -> None:
        payload = {
            "model": self.model,
            "pricing_per_1m_usd": {
                "input": self.price_in,
                "cached": self.price_cached,
                "output": self.price_out,
            },
            "max_cost_usd": self.max_cost_usd,
            "totals": self._totals,
            "per_source": self._per_source,
            "calls": self._calls,
        }
        try:
            self.log_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        except Exception as e:
            print(f"  [Cost] WARNING: could not persist log: {e}")

    def totals_snapshot(self) -> dict[str, Any]:
        """Return a thread-safe copy of cumulative token and USD usage."""
        with self._lock:
            return dict(self._totals)

    def summary(self) -> str:
        # Workers run in their own threads w/ their own singleton; reload
        # from disk so the main thread's summary reflects everyone's writes.
        with self._lock:
            if self.log_path.exists():
                try:
                    prev = json.loads(self.log_path.read_text(encoding="utf-8"))
                    self._totals = prev.get("totals", self._totals)
                    self._per_source = prev.get("per_source", self._per_source)
                    self._calls = prev.get("calls", self._calls)
                except Exception:
                    pass
        t = self._totals
        lines = [
            "=" * 72,
            f"OpenAI CUA cost summary — model={self.model}",
            f"  calls            : {t['calls']}",
            f"  input tokens     : {t['input_tokens']:,} (cached {t['cached_tokens']:,})",
            f"  output tokens    : {t['output_tokens']:,}",
            f"  total cost (USD) : ${t['cost_usd']:.4f}"
            + (f"  / cap ${self.max_cost_usd:.2f}" if self.max_cost_usd else ""),
        ]
        if self._per_source:
            lines.append("  per-source:")
            for src, s in sorted(self._per_source.items(), key=lambda kv: -kv[1]["cost_usd"]):
                lines.append(
                    f"    {src:<24} calls={s['calls']:>3} "
                    f"in={s['input_tokens']:>6} out={s['output_tokens']:>5} "
                    f"= ${s['cost_usd']:.4f}"
                )
        lines.append("=" * 72)
        return "\n".join(lines)


_singleton: CostTracker | None = None
_singleton_lock = threading.Lock()


def get_cost_tracker(
    log_path: str | Path = "./tmp/outputs/cost_log.json",
    max_cost_usd: float | None = None,
    model: str = "gpt-5.4-mini",
) -> CostTracker:
    """Return the process-wide cost tracker, creating it on first call."""
    global _singleton
    with _singleton_lock:
        if _singleton is None:
            _singleton = CostTracker(log_path=log_path, max_cost_usd=max_cost_usd, model=model)
        return _singleton
