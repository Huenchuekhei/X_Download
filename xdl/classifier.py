"""Light vs. Heavy task classification for probed X tweet batches."""

from __future__ import annotations

from dataclasses import dataclass

from xdl.config import AppConfig
from xdl.probe import ProbedTweet


@dataclass
class ClassificationResult:
    """Routing decision and summary metrics for a probed tweet batch."""

    tier: str
    reasons: list[str]
    total_tweets: int
    total_bytes: int
    has_4k: bool


def classify_batch(
    tweets: list[ProbedTweet],
    cfg: AppConfig,
    *,
    is_new_account_backfill: bool = False,
) -> ClassificationResult:
    """Classify a batch as 'heavy' (Box) or 'light' (sg-1) using configured thresholds."""
    items = list(tweets or ())
    total_tweets = len(items)
    total_bytes = sum(max(0, int(t.estimated_bytes or 0)) for t in items)
    has_4k = any(bool(t.is_4k) for t in items)

    reasons: list[str] = []
    if is_new_account_backfill:
        reasons.append("new_account_backfill")

    count_threshold = max(1, int(cfg.heavy_count_threshold))
    if total_tweets >= count_threshold:
        reasons.append(f"tweet_count>={count_threshold}")

    size_mb_threshold = max(1, int(cfg.heavy_size_mb_threshold))
    size_bytes_threshold = size_mb_threshold * 1024 * 1024
    if total_bytes > size_bytes_threshold:
        reasons.append(f"size>{size_mb_threshold}MB")

    if has_4k:
        reasons.append("contains_4k")

    tier = "heavy" if reasons else "light"
    return ClassificationResult(
        tier=tier,
        reasons=reasons,
        total_tweets=total_tweets,
        total_bytes=total_bytes,
        has_4k=has_4k,
    )


__all__ = [
    "ClassificationResult",
    "classify_batch",
]
