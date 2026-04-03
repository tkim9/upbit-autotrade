"""
LCEL-based reflection chain and multi-turn trading advisor.

This module provides two complementary LangChain patterns:

1. One-shot reflection chain  (build_reflection_chain / generate_reflection_lcel)
   ─────────────────────────────────────────────────────────────────────────────
   Replaces the direct client.chat.completions.parse() call in
   src/functions/reflection.py with a modern LCEL pipeline:

       ChatPromptTemplate | ChatOpenAI.with_structured_output(ReflectionOutput)

   Usage:
       from reflection_chain import generate_reflection_lcel
       text = generate_reflection_lcel(trade_record, future_data, "gain", "...", 0.05)

2. Multi-turn trading advisor  (build_trading_advisor / ask_advisor)
   ─────────────────────────────────────────────────────────────────
   A conversational chain backed by RunnableWithMessageHistory so follow-up
   questions within the same session retain context:

       ChatPromptTemplate (with MessagesPlaceholder) | ChatOpenAI | StrOutputParser
       wrapped in RunnableWithMessageHistory

   Usage:
       from reflection_chain import ask_advisor
       resp = ask_advisor("Why did I lose on the last ADA trade?", session_id="alice")
       resp = ask_advisor("What should I do differently next time?",  session_id="alice")

Key LangChain patterns used
───────────────────────────
• ChatOpenAI + .with_structured_output()   — structured LLM output without raw API
• ChatPromptTemplate.from_messages()       — declarative prompt management
• MessagesPlaceholder                      — injects conversation history into prompt
• RunnableWithMessageHistory               — automatic message history per session
• InMemoryChatMessageHistory               — in-memory history store (swap for Redis in prod)
• StrOutputParser                          — extracts plain-string content from AIMessage
"""

from __future__ import annotations

import os
import sys
from typing import Dict, Any, Optional

from langchain_openai import ChatOpenAI
from langchain_core.prompts import ChatPromptTemplate, MessagesPlaceholder
from langchain_core.output_parsers import StrOutputParser
from langchain_core.chat_history import InMemoryChatMessageHistory
from langchain_core.runnables.history import RunnableWithMessageHistory
from pydantic import BaseModel
from dotenv import load_dotenv

load_dotenv()

_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)


# ---------------------------------------------------------------------------
# Pydantic model — structured output for reflection generation
# ---------------------------------------------------------------------------

class ReflectionOutput(BaseModel):
    """Single-field structured output for a trade reflection."""
    reflection: str
    """Analytical reflection text with lessons learned."""


# ---------------------------------------------------------------------------
# 1. One-shot reflection chain
# ---------------------------------------------------------------------------

def build_reflection_chain():
    """
    Build a one-shot LCEL chain for trade reflection.

    Chain topology:
        ChatPromptTemplate → ChatOpenAI.with_structured_output(ReflectionOutput)

    The chain accepts a dict with keys 'system' and 'prompt' and returns a
    ReflectionOutput Pydantic object.

    Returns:
        A LangChain Runnable (invoke with {"system": str, "prompt": str}).
    """
    llm = ChatOpenAI(model="gpt-4o-2024-08-06", temperature=0.3)

    prompt = ChatPromptTemplate.from_messages([
        ("system", "{system}"),
        ("human", "{prompt}"),
    ])

    # with_structured_output() is the modern LCEL replacement for
    # client.chat.completions.parse(response_format=ReflectionOutput)
    return prompt | llm.with_structured_output(ReflectionOutput)


# Module-level singleton — built once, reused for all reflection calls
_reflection_chain = None


def _get_reflection_chain():
    global _reflection_chain
    if _reflection_chain is None:
        _reflection_chain = build_reflection_chain()
    return _reflection_chain


def generate_reflection_lcel(
    trade_record: Dict[str, Any],
    future_price_data: Dict[str, Any],
    result_type: str,
    result_description: str,
    profit_loss: float,
) -> str:
    """
    Generate an AI-powered reflection on a past trade using an LCEL chain.

    This is a drop-in replacement for functions/reflection.py::generate_reflection().
    The logic is identical; only the LLM call is modernised.

    Args:
        trade_record:       Original trade decision row from the database.
        future_price_data:  Price data fetched after the trade (from get_future_price_data).
        result_type:        'gain', 'loss', or 'neutral'.
        result_description: Human-readable description of the outcome.
        profit_loss:        Decimal profit/loss (e.g. 0.05 = +5 %).

    Returns:
        Reflection text string, or an error message on failure.
    """
    decision = trade_record["decision"]
    reason = trade_record["reason"]
    confidence_score = trade_record.get("confidence_score", 0)
    coin_name = trade_record["coin_name"]
    trade_price = trade_record["coin_krw_price"]
    timestamp = trade_record["timestamp"]

    # Build a concise OHLCV summary (first 5 hours)
    ohlcv_summary = ""
    if future_price_data.get("ohlcv_data"):
        ohlcv_list = future_price_data["ohlcv_data"]
        ohlcv_summary = f"\nPrice movement over {len(ohlcv_list)} hours:"
        for i, entry in enumerate(ohlcv_list[:5]):
            ohlcv_summary += f"\n  Hour {i + 1}: Close {entry['close']:.2f} KRW"
        if len(ohlcv_list) > 5:
            ohlcv_summary += f"\n  ... ({len(ohlcv_list) - 5} more hours)"

    prompt_text = f"""\
### Original Trade Decision
- Coin: {coin_name}
- Decision: {decision.upper()}
- Trade Price: {trade_price:.2f} KRW
- Confidence Score: {confidence_score}%
- Timestamp: {timestamp}
- Reasoning: {reason}

### What Actually Happened
- Result: {result_type.upper()}
- Profit / Loss: {profit_loss * 100:.2f}%
- Description: {result_description}
{ohlcv_summary}

### Your Task
Reflect on this trade decision. Address each of the following:
1. **Decision Quality** — Was the reasoning sound? Did it follow good trading principles?
2. **Outcome Analysis** — What factors drove this outcome? Were signals correctly read or missed?
3. **Confidence Calibration** — Was the confidence score appropriate for the market conditions?
4. **Key Lessons** — What concrete, actionable insight should inform future decisions?

Be specific and analytical. Avoid generic advice."""

    system_text = (
        "You are an expert cryptocurrency trading analyst. "
        "Provide thoughtful, specific reflections on trading decisions. "
        "Identify exactly what worked or didn't, and extract actionable lessons."
    )

    chain = _get_reflection_chain()
    try:
        result: ReflectionOutput = chain.invoke({"system": system_text, "prompt": prompt_text})
        return result.reflection
    except Exception as exc:
        return f"Error generating reflection: {exc}"


# ---------------------------------------------------------------------------
# 2. Multi-turn trading advisor with conversation memory
# ---------------------------------------------------------------------------

# Session store: maps session_id → InMemoryChatMessageHistory
# In a production app, swap this for a Redis- or DB-backed implementation.
_session_store: dict[str, InMemoryChatMessageHistory] = {}


def _get_session_history(session_id: str) -> InMemoryChatMessageHistory:
    """Factory used by RunnableWithMessageHistory to look up a session's history."""
    if session_id not in _session_store:
        _session_store[session_id] = InMemoryChatMessageHistory()
    return _session_store[session_id]


def build_trading_advisor() -> RunnableWithMessageHistory:
    """
    Build a multi-turn trading advisor chain backed by RunnableWithMessageHistory.

    Chain topology:
        ChatPromptTemplate (system + history placeholder + human) →
        ChatOpenAI →
        StrOutputParser

    Wrapped in RunnableWithMessageHistory so that each session_id accumulates
    its own conversation history across multiple .invoke() calls.

    Returns:
        A RunnableWithMessageHistory that accepts {"input": str} and returns str.

    Example:
        advisor = build_trading_advisor()
        config  = {"configurable": {"session_id": "trader-alice"}}
        print(advisor.invoke({"input": "Why did I lose on the last ADA trade?"}, config=config))
        print(advisor.invoke({"input": "What should I do differently next time?"}, config=config))
        # Second call remembers the context from the first
    """
    llm = ChatOpenAI(model="gpt-4o-mini", temperature=0.5)

    prompt = ChatPromptTemplate.from_messages([
        (
            "system",
            "You are an expert cryptocurrency trading advisor specialising in ADA/KRW spot trading. "
            "You have access to the user's trading history. "
            "Provide honest, data-driven, and constructive advice. "
            "Be concise but thorough.",
        ),
        # MessagesPlaceholder injects the full conversation history here
        MessagesPlaceholder(variable_name="history"),
        ("human", "{input}"),
    ])

    chain = prompt | llm | StrOutputParser()

    # RunnableWithMessageHistory automatically:
    #   1. Reads history from _get_session_history(session_id) before each call
    #   2. Appends the new HumanMessage and AIMessage after each call
    return RunnableWithMessageHistory(
        chain,
        _get_session_history,
        input_messages_key="input",
        history_messages_key="history",
    )


# Module-level singleton advisor
_trading_advisor: Optional[RunnableWithMessageHistory] = None


def get_trading_advisor() -> RunnableWithMessageHistory:
    """Return the module-level singleton trading advisor, creating it on first call."""
    global _trading_advisor
    if _trading_advisor is None:
        _trading_advisor = build_trading_advisor()
    return _trading_advisor


def ask_advisor(question: str, session_id: str = "default") -> str:
    """
    Ask the multi-turn trading advisor a question.

    Conversation history is automatically maintained per session_id so
    follow-up questions can reference prior answers.

    Args:
        question:   The question or request to send to the advisor.
        session_id: Identifier for the conversation session (default 'default').

    Returns:
        The advisor's response as a plain string.
    """
    advisor = get_trading_advisor()
    config = {"configurable": {"session_id": session_id}}
    return advisor.invoke({"input": question}, config=config)


def clear_session(session_id: str = "default") -> None:
    """Clear the conversation history for a given session."""
    _session_store.pop(session_id, None)
