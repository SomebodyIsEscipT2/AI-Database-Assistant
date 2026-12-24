"""AI service — wraps the LLM provider with a timeout, retry and session management."""

import logging
import re
import uuid
from typing import Optional
from openai import AsyncOpenAI

from config import settings
from src.core.prompts import SYSTEM_PROMPT, SQL_ANALYSIS_PROMPT
from src.core.sql_analyzer import format_sql, detect_issues, suggest_indexes

logger = logging.getLogger(__name__)

# Simple in-memory session store — swap for Redis/DB in production
_sessions: dict[str, list[dict]] = {}
MAX_SESSIONS = 1000

# The SDK default is 10 minutes per attempt, far longer than a caller will wait
REQUEST_TIMEOUT_SECONDS = 60.0

_SQL_BLOCK = re.compile(
    r"```[ \t]*(?:\w*sql|postgres|oracle)\b[^\n]*\n(.*?)```", re.IGNORECASE | re.DOTALL
)


class AINotConfiguredError(ValueError):
    """No API key is set."""


class AIReplyError(RuntimeError):
    """The provider answered without any usable text."""


def _get_client() -> AsyncOpenAI:
    """Lazy client init so missing keys don't crash on import."""
    if not settings.openai_api_key:
        raise AINotConfiguredError("OPENAI_API_KEY not set — check your .env file")
    return AsyncOpenAI(
        api_key=settings.openai_api_key,
        timeout=REQUEST_TIMEOUT_SECONDS,
        max_retries=1,
    )


def _remember(sid: str, history: list[dict]) -> None:
    """Store a session as the most recent one, dropping the oldest beyond the cap."""
    _sessions.pop(sid, None)
    _sessions[sid] = history
    while len(_sessions) > MAX_SESSIONS:
        del _sessions[next(iter(_sessions))]


def _reply_text(response) -> str:
    """Return the text of a completion, or raise if there is none."""
    content = response.choices[0].message.content if response.choices else None
    if not content or not content.strip():
        raise AIReplyError("the AI provider returned an empty reply")
    return content


async def chat(
    message: str,
    database_type: str = "generic",
    sql_query: Optional[str] = None,
    execution_plan: Optional[str] = None,
    session_id: Optional[str] = None,
) -> dict:
    """Main chat endpoint — handles natural language questions about SQL/databases."""
    client = _get_client()
    sid = session_id or str(uuid.uuid4())

    # Build context-aware user message
    user_content = f"[Database: {database_type}]\n\n{message}"
    if sql_query:
        user_content += f"\n\nSQL Query:\n```sql\n{sql_query}\n```"
    if execution_plan:
        user_content += f"\n\nExecution Plan:\n```\n{execution_plan}\n```"

    user_message = {"role": "user", "content": user_content}
    system_message = {"role": "system", "content": SYSTEM_PROMPT}
    # Keep conversation history bounded to avoid token blowup
    past = _sessions.get(sid, [])[-18:]

    try:
        response = await client.chat.completions.create(
            model=settings.openai_model,
            messages=[system_message, *past, user_message],
            temperature=0.3,  # Low temp for accurate technical responses
            max_tokens=2000,
        )
        reply = _reply_text(response)
        # Only completed exchanges are remembered, so a failed call cannot break the session
        latest = _sessions.get(sid, [])
        _remember(sid, [*latest, user_message, {"role": "assistant", "content": reply}][-18:])

        # Extract any SQL suggestions from the response
        suggested_sql = _extract_sql_block(reply)
        tips = _extract_tips(reply)

        return {
            "reply": reply,
            "suggested_sql": suggested_sql,
            "optimization_tips": tips if tips else None,
            "session_id": sid,
        }
    except Exception as e:
        logger.error(f"AI service error: {e}")
        raise


async def analyze_sql(
    sql_query: str,
    database_type: str = "generic",
    include_optimization: bool = True,
    include_explanation: bool = True,
) -> dict:
    """Deep SQL analysis — combines static analysis with AI insight.

    Without an API key, or if the provider fails, the static results are returned.
    """
    # Static analysis first (free, instant)
    formatted = format_sql(sql_query)
    issues = detect_issues(sql_query, database_type)
    indexes = suggest_indexes(sql_query, database_type)

    # AI-powered deep analysis
    prompt = SQL_ANALYSIS_PROMPT.format(
        db_type=database_type,
        sql_query=sql_query,
        static_issues="\n".join(f"- {i}" for i in issues) if issues else "None detected",
        index_suggestions="\n".join(f"- {s}" for s in indexes) if indexes else "None",
    )

    try:
        client = _get_client()
        response = await client.chat.completions.create(
            model=settings.openai_model,
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            temperature=0.2,
            max_tokens=3000,
        )
        ai_analysis = _reply_text(response)
        optimized = _extract_sql_block(ai_analysis)

        return {
            "original_sql": sql_query,
            "formatted_sql": formatted,
            "explanation": ai_analysis,
            "issues": issues,
            "optimized_sql": optimized,
            "optimization_notes": _extract_tips(ai_analysis),
            "index_suggestions": indexes,
        }
    except Exception as e:
        # Graceful degradation — return static analysis if AI fails
        if isinstance(e, AINotConfiguredError):
            explanation = "OPENAI_API_KEY not set — showing static analysis only."
        else:
            logger.error(f"SQL analysis error: {e}")
            explanation = "AI analysis unavailable — showing static analysis only."
        return {
            "original_sql": sql_query,
            "formatted_sql": formatted,
            "explanation": explanation,
            "issues": issues,
            "optimized_sql": None,
            "optimization_notes": [],
            "index_suggestions": indexes,
        }


def _extract_sql_block(text: str) -> Optional[str]:
    """Pull the first complete SQL code block; a cut-off one is not safe to suggest."""
    match = _SQL_BLOCK.search(text)
    return (match[1].strip() or None) if match else None


def _extract_tips(text: str) -> list[str]:
    """Pull bullet-pointed tips from AI response."""
    tips = []
    for line in text.split("\n"):
        stripped = line.strip()
        if stripped.startswith(("- ", "• ", "* ")) and len(stripped) > 10:
            tips.append(stripped[2:].strip())
    return tips[:10]  # Cap at 10 tips
