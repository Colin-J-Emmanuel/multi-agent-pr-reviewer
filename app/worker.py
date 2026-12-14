import logging
import os

import httpx
from arq import Retry

from app.config import get_settings
from app.db import (
    close_pool,
    get_pool,
    mark_in_progress,
    mark_posted,
    record_failure,
    save_review,
    spend_since,
)
from app.github_client import GitHubClient, GitHubError
from app.graph import compute_cost, review_graph
from app.queue import REDIS_SETTINGS
from app.render import render_comment

# Retry policy for transient failures. A review gets at most MAX_ATTEMPTS
# tries: after the 1st and 2nd failures it is re-queued (30s, then 2m), and
# the 3rd failure is final. `failures` below is deliveries.retry_count, which
# record_failure() increments once per failed attempt.
MAX_ATTEMPTS = 3
RETRY_BASE_SECONDS = 30
RETRY_FACTOR = 4


def retry_delay_seconds(failures: int) -> int:
    """Delay before the next attempt, after `failures` failed attempts (>= 1)."""
    return RETRY_BASE_SECONDS * RETRY_FACTOR ** (failures - 1)


def next_action(kind: str, failures: int) -> str:
    """'retry' or 'give_up' after a failure. Permanent failures never retry."""
    if kind == "permanent" or failures >= MAX_ATTEMPTS:
        return "give_up"
    return "retry"

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("pr-reviewer.worker")

# Substrings that mark a GitHubError as permanent (it wraps status codes in text).
_PERMANENT_MARKERS = ("404 Not Found", "401 Unauthorized", "403 Forbidden")

def classify_failure(exc: Exception) -> str:
    """Return 'transient' (worth retrying) or 'permanent' (never will succeed)."""
    # Network-level problems: the world was briefly unavailable.
    if isinstance(exc, (httpx.TimeoutException, httpx.ConnectError, httpx.ReadError)):
        return "transient"

    # Upstream server errors and rate limits.
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        return "transient" if code == 429 or code >= 500 else "permanent"

    if isinstance(exc, GitHubError):
        text = str(exc)
        if "rate limit" in text.lower():
            return "transient"
        return "permanent" if any(m in text for m in _PERMANENT_MARKERS) else "transient"

    # Our own bugs: TypeError, ValueError, SQL errors, KeyError…
    # These fail identically every time. Retrying burns money for nothing.
    return "permanent"

async def review_pr(ctx, job: dict):
    repo = job["repo"]
    pr_number = job["pr_number"]
    delivery_id = job["delivery_id"]
    logger.info("Reviewing PR %s#%s", repo, pr_number)

    settings = get_settings()
    if settings.daily_budget_usd > 0:
        spent = await spend_since(24)
        if spent >= settings.daily_budget_usd:
            logger.error(
                "Budget ceiling reached ($%.4f of $%.2f in 24h) — skipping %s#%s",
                spent, settings.daily_budget_usd, repo, pr_number,
            )
            return {"pr_number": pr_number, "skipped": "budget"}

    # Record that we've started — BEFORE any slow work.
    await mark_in_progress(
        repo=repo, pr_number=pr_number,
        delivery_id=delivery_id, head_sha=job.get("head_sha"),
    )

    try:
        context = await GitHubClient().fetch_pr(repo, pr_number)

        logger.info(
            "Fetched '%s' by %s — %d files to review",
            context["title"], context["author"], context["files_returned"],
        )

        result = await review_graph.ainvoke({
            "context": context, "findings": [], "usage": [],
            "high_findings": [], "low_findings": [], "summary": "",
        })
        high = result["high_findings"]
        low = result["low_findings"]
        usage = result["usage"]

        in_tok = sum(u["input_tokens"] for u in usage)
        out_tok = sum(u["output_tokens"] for u in usage)
        cost = compute_cost(in_tok, out_tok)
        logger.info("Usage: %d in + %d out = %d tokens, $%.5f",
                    in_tok, out_tok, in_tok + out_tok, cost)

        logger.info("Review of %s#%s — %d high, %d demoted",
                    repo, pr_number, len(high), len(low))
        for f in high:
            logger.info("  [%s/%s] %s (%.2f) — %s",
                        f.category, f.severity, f.file, f.confidence, f.message)

        await save_review(
            delivery_id=delivery_id,
            title=context.get("title"),
            author=context.get("author"),
            summary=result["summary"],
            high=high, low=low,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cost_usd=cost,
            usage_detail=usage
        )

        client = GitHubClient()
        body = render_comment(result["summary"], high, len(low))
        existing = await client.find_our_comment(repo, pr_number)
        if existing:
            comment_id = await client.update_comment(repo, existing, body)
            logger.info("Updated existing review comment %s", comment_id)
        else:
            comment_id = await client.post_comment(repo, pr_number, body)
            logger.info("Posted new review comment %s", comment_id)

        await mark_posted(delivery_id, comment_id)

    except Exception as e:
        kind = classify_failure(e)
        attempts = await record_failure(delivery_id, str(e), kind)

        if next_action(kind, attempts) == "give_up":
            if kind == "permanent":
                logger.error("Permanent failure on %s#%s — not retrying: %s",
                             repo, pr_number, e)
            else:
                logger.error("Giving up on %s#%s after %d attempts: %s",
                             repo, pr_number, attempts, e)
            raise                                    # arq records it; no retry

        delay = retry_delay_seconds(attempts)
        logger.warning("Transient failure on %s#%s (attempt %d/%d) — retrying in %ds",
                       repo, pr_number, attempts, MAX_ATTEMPTS, delay)
        raise Retry(defer=delay)                      # arq re-queues the job

    return {"pr_number": pr_number, "high": len(high), "low": len(low)}

async def startup(ctx):
    s = get_settings()
    if s.langsmith_tracing and s.langsmith_api_key:
        os.environ["LANGSMITH_TRACING"] = "true"
        os.environ["LANGSMITH_API_KEY"] = s.langsmith_api_key
        os.environ["LANGSMITH_PROJECT"] = s.langsmith_project
        logger.info("LangSmith tracing enabled (project=%s)", s.langsmith_project)
    ctx["db"] = await get_pool()

async def shutdown(ctx):
    await close_pool()

class WorkerSettings:
    functions = [review_pr]
    redis_settings = REDIS_SETTINGS
    on_startup = startup          # open the pool once when the worker starts
    on_shutdown = shutdown        # close it cleanly on exit
    max_tries = MAX_ATTEMPTS      # arq's cap matches ours; neither can outlive the other
