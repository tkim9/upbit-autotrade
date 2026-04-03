"""
LangGraph-based trading agent.

Wraps existing tool functions as LangChain tools and wires them into a
ReAct-style StateGraph agent with persistent conversation memory.
"""

import os
import sys
from typing import Annotated

from dotenv import load_dotenv
from langchain_core.messages import HumanMessage
from langchain_core.tools import tool
from langchain_openai import ChatOpenAI
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode
from typing_extensions import TypedDict

# Make sure project functions are importable when this file is run directly
project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, project_root)
src_root = os.path.dirname(__file__)
sys.path.insert(0, src_root)

load_dotenv()

# ---------------------------------------------------------------------------
# LangChain tool wrappers around existing functions
# ---------------------------------------------------------------------------

@tool
def news(query: str, time_period: str = "qdr:d", num: int = 10) -> str:
    """Fetch Google News articles and return a sentiment summary for the given query.

    Args:
        query: Search query string (e.g. 'ADA cryptocurrency news').
        time_period: SerpAPI time filter (default 'qdr:d' = last 24 hours).
        num: Number of articles to fetch (default 10).
    """
    from functions.news import get_news_sentiment_summary
    result = get_news_sentiment_summary(query=query, time_period=time_period, num=num)
    return str(result)


@tool
def fg_index(limit: int = 10, date_format: str = "us") -> str:
    """Fetch the Crypto Fear & Greed Index.

    Args:
        limit: Number of data points to return (default 10).
        date_format: Date format string ('us', 'cn', or '' for unix timestamp).
    """
    from functions.fg_index import get_fear_greed_index
    result = get_fear_greed_index(limit=limit, date_format=date_format)
    return str(result)


@tool
def chart_img(coin: str = "ADA", output_path: str = "/tmp/chart.png") -> str:
    """Capture a full-page screenshot of the Upbit trading chart for a coin.

    Args:
        coin: Coin ticker symbol (default 'ADA').
        output_path: File path where the screenshot will be saved.

    Returns:
        Path to the saved screenshot file.
    """
    from functions.chart_img import take_full_page_screenshot
    url = f"https://upbit.com/full_chart?code=CRIX.UPBIT.KRW-{coin}"
    path = take_full_page_screenshot(url=url, output_filename=output_path)
    return f"Chart saved to: {path}"


@tool
def sql_db(action: str = "recent", limit: int = 10) -> str:
    """Query the trading decisions database.

    Args:
        action: One of 'recent' (latest N decisions) or 'all' (all records).
        limit: Number of records to return when action='recent' (default 10).
    """
    from functions.sql_db import get_recent_decisions, get_all_decisions
    if action == "all":
        records = get_all_decisions()
    else:
        records = get_recent_decisions(limit=limit)
    return str(records)


@tool
def yt_transcript(video_url: str) -> str:
    """Fetch and return the transcript text of a YouTube video.

    Args:
        video_url: Full YouTube video URL or video ID.
    """
    from functions.yt_transcript import get_transcript_text
    text = get_transcript_text(video_url=video_url)
    return str(text) if text else "No transcript available for this video."


# ---------------------------------------------------------------------------
# LangGraph state definition
# ---------------------------------------------------------------------------

TOOLS = [news, fg_index, chart_img, sql_db, yt_transcript]


class AgentState(TypedDict):
    messages: Annotated[list, add_messages]


# ---------------------------------------------------------------------------
# Graph nodes
# ---------------------------------------------------------------------------

def build_graph(model_name: str = "gpt-4o") -> StateGraph:
    """Build and compile the LangGraph StateGraph agent."""

    llm = ChatOpenAI(model=model_name, temperature=0)
    llm_with_tools = llm.bind_tools(TOOLS)

    def call_model(state: AgentState) -> dict:
        """Node: call the LLM with the current message history."""
        response = llm_with_tools.invoke(state["messages"])
        return {"messages": [response]}

    def should_continue(state: AgentState) -> str:
        """Conditional edge: route to tools if the LLM issued tool calls, else END."""
        last = state["messages"][-1]
        if hasattr(last, "tool_calls") and last.tool_calls:
            return "tools"
        return END

    tool_node = ToolNode(TOOLS)

    graph = StateGraph(AgentState)
    graph.add_node("call_model", call_model)
    graph.add_node("tools", tool_node)

    graph.add_edge(START, "call_model")
    graph.add_conditional_edges("call_model", should_continue, {"tools": "tools", END: END})
    graph.add_edge("tools", "call_model")  # loop back after tool execution

    checkpointer = MemorySaver()
    return graph.compile(checkpointer=checkpointer)


# Singleton compiled graph (created lazily on first use)
_compiled_graph = None


def _get_graph() -> StateGraph:
    global _compiled_graph
    if _compiled_graph is None:
        _compiled_graph = build_graph()
    return _compiled_graph


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def run_agent(user_message: str, thread_id: str = "default") -> str:
    """Run the LangGraph agent for a single user message.

    Args:
        user_message: The user's input text.
        thread_id: Conversation thread ID for MemorySaver (default 'default').
                   Use different IDs to keep separate conversation histories.

    Returns:
        The agent's final text response.
    """
    graph = _get_graph()
    config = {"configurable": {"thread_id": thread_id}}
    result = graph.invoke(
        {"messages": [HumanMessage(content=user_message)]},
        config=config,
    )
    # Return the content of the last AI message
    return result["messages"][-1].content


# ---------------------------------------------------------------------------
# Quick smoke-test when run directly
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    response = run_agent(
        "What is the current Fear & Greed Index? Give me just the latest value.",
        thread_id="smoke-test",
    )
    print(response)
