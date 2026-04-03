"""
LangGraph-based trading agent for Upbit cryptocurrency trading.

Replaces the ad-hoc OpenAI API calls in main.py with a proper LangGraph
StateGraph that models the full trading pipeline as a series of nodes.

Architecture
------------
    START
      └─► gather_market_data   fetch OHLCV + portfolio from Upbit
            └─► gather_context  fetch news, Fear/Greed index, chart screenshot
                  └─► make_decision   ChatOpenAI structured output (TradingDecision)
                        └─► execute_trade   place buy/sell/hold via Upbit API
                              └─► log_result   persist decision to SQLite
                                    └─► END

All data-fetching functions are also exposed as LangChain @tool objects so
they can be wired into a ReAct agent for interactive/exploratory use if needed.

Key LangChain patterns used
---------------------------
• langchain_openai.ChatOpenAI            — modern OpenAI chat model
• ChatOpenAI.with_structured_output()    — replaces client.chat.completions.parse()
• @tool decorator                         — wraps functions for tool-calling agents
• langgraph.graph.StateGraph             — orchestrates the pipeline as a graph
• langgraph.checkpoint.memory.InMemorySaver — per-thread checkpointing / replay
"""

from __future__ import annotations

import base64
import os
import sys
from datetime import datetime
from typing import Any, Optional

import pyupbit
import ta
from dotenv import load_dotenv
from pydantic import BaseModel
from typing import Literal
from typing_extensions import TypedDict

from langchain_openai import ChatOpenAI
from langchain_core.tools import tool
from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.graph import StateGraph, START, END
from langgraph.checkpoint.memory import InMemorySaver

# ---------------------------------------------------------------------------
# Allow imports from the project src/ directory regardless of working dir
# ---------------------------------------------------------------------------
_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from functions.fg_index import get_fear_greed_index
from functions.news import get_news_sentiment_summary
from functions.chart_img import take_full_page_screenshot
from functions.sql_db import insert_decision

load_dotenv()


# ---------------------------------------------------------------------------
# 1. Pydantic model — structured output from the LLM decision node
# ---------------------------------------------------------------------------

class TradingDecision(BaseModel):
    """Structured output produced by the LLM for each trading cycle."""

    reason: str
    """Detailed reasoning that references chart patterns, strategy, and indicators."""

    decision: Literal["buy", "sell", "hold"]
    """The recommended action."""

    confidence_score: int
    """
    Integer 0–100 representing conviction.
    Must be 0 when decision is 'hold'.
    """


# ---------------------------------------------------------------------------
# 2. Graph state — all data flowing through the LangGraph pipeline
# ---------------------------------------------------------------------------

class TradingState(TypedDict):
    """Complete state threaded through every node in the trading graph."""

    # ── Config (set once at the start of each run) ──────────────────────────
    coin: str
    """Cryptocurrency ticker, e.g. 'ADA'."""

    trade_on: bool
    """Whether to execute live orders.  False = simulation / dry-run."""

    trading_fee: float
    """Upbit spot trading fee (default 0.0005 = 0.05 %)."""

    trading_strategy: str
    """Raw markdown text of the active trading strategy document."""

    # ── Market data (populated by gather_market_data) ───────────────────────
    daily_data: str
    """30-day daily OHLCV + indicators as a JSON string."""

    hourly_data: str
    """24-hour hourly OHLCV + indicators as a JSON string."""

    balances: list
    """Filtered portfolio balances [{currency, balance, locked, avg_buy_price}]."""

    orderbook: Any
    """Raw Upbit orderbook response for the coin."""

    current_price: float
    """Latest KRW price of the coin."""

    coin_avg_buy_price: Optional[float]
    """Average buy price of the held coin position (None if no position)."""

    # ── Supplementary context (populated by gather_context) ─────────────────
    fg_index_data: Any
    """Fear & Greed Index payload from alternative.me."""

    news_summary: str
    """Recent news headlines formatted as plain text."""

    chart_image_base64: Optional[str]
    """Base64-encoded PNG of the 1-hour Upbit chart (None on capture failure)."""

    # ── LLM decision (populated by make_decision) ───────────────────────────
    decision: str
    reason: str
    confidence_score: int

    # ── Trade execution output (populated by execute_trade) ─────────────────
    trade_amount: Optional[float]
    """KRW amount for buys, coin amount for sells, 0 for holds."""

    final_krw_balance: Optional[float]
    final_coin_balance: Optional[float]

    # ── Persistence (populated by log_result) ───────────────────────────────
    record_id: Optional[int]

    # ── Error tracking ───────────────────────────────────────────────────────
    error: Optional[str]


# ---------------------------------------------------------------------------
# 3. Helper — add technical indicators to an OHLCV DataFrame
# ---------------------------------------------------------------------------

def _add_indicators(df):
    """Enrich a pyupbit OHLCV DataFrame with Bollinger Bands, RSI, MACD, SMA20, EMA12."""
    bb = ta.volatility.BollingerBands(df["close"], window=20, window_dev=2)
    df["bb_bbm"] = bb.bollinger_mavg()
    df["bb_bbhi"] = bb.bollinger_hband()
    df["bb_bbli"] = bb.bollinger_lband()

    df["rsi"] = ta.momentum.RSIIndicator(df["close"], window=14).rsi()

    macd = ta.trend.MACD(df["close"])
    df["macd"] = macd.macd()
    df["macd_signal"] = macd.macd_signal()
    df["macd_diff"] = macd.macd_diff()

    df["sma20"] = ta.trend.SMAIndicator(df["close"], window=20).sma_indicator()
    df["ema12"] = ta.trend.EMAIndicator(df["close"], window=12).ema_indicator()
    return df


# ---------------------------------------------------------------------------
# 4. LangChain @tool wrappers
#
#    Each function below is registered as a LangChain Tool so it can be bound
#    to a ChatOpenAI model via .bind_tools() or passed to create_react_agent().
#    The graph nodes call these same functions directly (via .invoke()).
# ---------------------------------------------------------------------------

@tool
def fetch_market_data(coin: str) -> dict:
    """
    Fetch OHLCV price data for a coin from the Upbit exchange.

    Returns a dict with:
      - 'daily':  30 days of daily OHLCV + indicators (JSON string)
      - 'hourly': 24 hours of hourly OHLCV + indicators (JSON string)
    """
    df_daily = pyupbit.get_ohlcv(f"KRW-{coin}", interval="day", count=30)
    df_daily = _add_indicators(df_daily)

    df_hourly = pyupbit.get_ohlcv(f"KRW-{coin}", interval="minute60", count=24)
    df_hourly = _add_indicators(df_hourly)

    return {
        "daily": df_daily.to_json(orient="records"),
        "hourly": df_hourly.to_json(orient="records"),
    }


@tool
def fetch_fear_greed(limit: int = 30) -> dict:
    """
    Fetch the Crypto Fear & Greed Index from alternative.me.

    Returns the most recent `limit` days of sentiment data.
    """
    return get_fear_greed_index(limit=limit, date_format="us")


@tool
def fetch_news(query: str, time_period: str = "qdr:d", num: int = 10) -> str:
    """
    Fetch recent news headlines and format them for AI analysis via SerpAPI.

    Args:
        query:       Search string, e.g. 'ADA cryptocurrency news'
        time_period: SerpAPI tbs value — 'qdr:h' (hour), 'qdr:d' (day), 'qdr:w' (week)
        num:         Number of articles to retrieve
    """
    return get_news_sentiment_summary(query=query, time_period=time_period, num=num)


@tool
def fetch_chart_screenshot(coin: str) -> Optional[str]:
    """
    Capture the Upbit 1-hour chart for the coin (with Bollinger Bands overlay)
    and return it as a base64-encoded PNG string.

    Returns None if the screenshot cannot be taken (e.g. no display / Selenium error).
    """
    url = f"https://upbit.com/full_chart?code=CRIX.UPBIT.KRW-{coin}"
    charts_dir = os.path.join(_PROJECT_ROOT, "charts")
    os.makedirs(charts_dir, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = os.path.join(charts_dir, f"upbit_chart_{coin}_{ts}.png")
    try:
        saved = take_full_page_screenshot(url=url, output_filename=path)
        with open(saved, "rb") as f:
            return base64.b64encode(f.read()).decode("utf-8")
    except Exception as exc:
        print(f"[fetch_chart_screenshot] Warning: {exc}")
        return None


@tool
def get_portfolio(coin: str) -> dict:
    """
    Retrieve the current Upbit portfolio balances and live orderbook for a coin.

    Returns a dict with keys: 'balances', 'orderbook', 'current_price'.
    Requires UPBIT_OPEN_API_ACCESS_KEY and UPBIT_OPEN_API_SECRET_KEY env vars.
    """
    access = os.getenv("UPBIT_OPEN_API_ACCESS_KEY")
    secret = os.getenv("UPBIT_OPEN_API_SECRET_KEY")
    upbit = pyupbit.Upbit(access, secret)

    all_balances = upbit.get_balances()
    filtered = [b for b in all_balances if b["currency"] in [coin, "KRW"]]
    orderbook = pyupbit.get_orderbook(f"KRW-{coin}")
    current_price = pyupbit.get_current_price(f"KRW-{coin}")

    return {
        "balances": filtered,
        "orderbook": orderbook,
        "current_price": current_price,
    }


@tool
def log_trade_decision(
    decision: str,
    coin_name: str,
    confidence_score: float,
    reason: str,
    coin_balance: Optional[float],
    krw_balance: Optional[float],
    coin_avg_buy_price: Optional[float],
    coin_krw_price: Optional[float],
    trade_amount: Optional[float],
    is_real_trade: bool,
) -> int:
    """
    Persist a completed trading decision to the SQLite database.

    Returns the auto-incremented integer record ID.
    """
    return insert_decision(
        decision=decision,
        coin_name=coin_name,
        confidence_score=confidence_score,
        reason=reason,
        coin_balance=coin_balance,
        krw_balance=krw_balance,
        coin_avg_buy_price=coin_avg_buy_price,
        coin_krw_price=coin_krw_price,
        trade_amount=trade_amount,
        is_real_trade=is_real_trade,
    )


# Expose all tools as a list for easy binding (e.g. llm.bind_tools(TRADING_TOOLS))
TRADING_TOOLS = [
    fetch_market_data,
    fetch_fear_greed,
    fetch_news,
    fetch_chart_screenshot,
    get_portfolio,
    log_trade_decision,
]


# ---------------------------------------------------------------------------
# 5. Graph node implementations
# ---------------------------------------------------------------------------

def node_gather_market_data(state: TradingState) -> dict:
    """
    Node 1 — fetch OHLCV data + portfolio from Upbit.

    Writes to state: daily_data, hourly_data, balances, orderbook,
                     current_price, coin_avg_buy_price
    """
    coin = state["coin"]
    print(f"[gather_market_data] Fetching OHLCV + portfolio for {coin}...")

    market = fetch_market_data.invoke({"coin": coin})
    portfolio = get_portfolio.invoke({"coin": coin})

    # Extract avg buy price from balance list
    coin_avg_buy_price: Optional[float] = None
    for b in portfolio["balances"]:
        if b["currency"] == coin and b.get("avg_buy_price"):
            coin_avg_buy_price = float(b["avg_buy_price"])
            break

    print(f"[gather_market_data] Done. Price: {portfolio['current_price']} KRW")
    return {
        "daily_data": market["daily"],
        "hourly_data": market["hourly"],
        "balances": portfolio["balances"],
        "orderbook": portfolio["orderbook"],
        "current_price": portfolio["current_price"],
        "coin_avg_buy_price": coin_avg_buy_price,
    }


def node_gather_context(state: TradingState) -> dict:
    """
    Node 2 — fetch news, Fear & Greed index, and chart screenshot.

    Writes to state: fg_index_data, news_summary, chart_image_base64
    """
    coin = state["coin"]
    print(f"[gather_context] Fetching news, F&G index, and chart for {coin}...")

    fg_data = fetch_fear_greed.invoke({"limit": 30})
    news = fetch_news.invoke({
        "query": f"{coin} cryptocurrency news",
        "time_period": "qdr:d",
        "num": 10,
    })
    chart_b64 = fetch_chart_screenshot.invoke({"coin": coin})

    print(f"[gather_context] Done. Chart captured: {chart_b64 is not None}")
    return {
        "fg_index_data": fg_data,
        "news_summary": news,
        "chart_image_base64": chart_b64,
    }


def node_make_decision(state: TradingState) -> dict:
    """
    Node 3 — ask the LLM for a trading decision.

    Uses ChatOpenAI.with_structured_output() (modern LCEL pattern) instead of
    the raw client.chat.completions.parse() call used in the original main.py.

    Writes to state: decision, reason, confidence_score
    """
    print("[make_decision] Requesting structured trading decision from LLM...")

    # ChatOpenAI + with_structured_output() is the LCEL replacement for
    # client.chat.completions.parse(response_format=TradingDecision)
    llm = ChatOpenAI(model="gpt-4o-2024-08-06", temperature=0)
    structured_llm = llm.with_structured_output(TradingDecision)

    system_msg = SystemMessage(content=f"""\
You are a {state['coin']} coin investing expert following a proven trading strategy.
Decide whether to buy, sell, or hold based on the data provided.

=== TRADING STRATEGY ===
{state['trading_strategy']}

=== INPUT DATA ===
• Portfolio: current balances and locked amounts
• Orderbook: live bid/ask prices
• Daily data: 30-day OHLCV + Bollinger Bands, RSI, MACD, SMA20, EMA12
• Hourly data: 24-hour OHLCV + same indicators
• Fear & Greed Index: market-wide sentiment (reference only, not primary signal)
• Chart image: 1-hour Upbit chart with Bollinger Bands overlay

=== ANALYSIS INSTRUCTIONS ===
1. Prioritise chart pattern analysis over news sentiment.
2. Apply the strategy's risk management rules (20–30% of capital per trade).
3. Use the chart image as the primary visual signal; indicators are supplementary.
4. Assess whether a clear trend (bullish/bearish) exists before acting.
5. Apply strategy entry/exit rules based on support/resistance levels.

=== CONFIDENCE SCORE RULES ===
• hold  → confidence_score MUST be 0
• buy/sell → integer 0–100 (0 = minimal conviction, 100 = maximum conviction)
""")

    # Build the human message — text block + optional base64 chart image
    user_content: list = [
        {
            "type": "text",
            "text": (
                f"Portfolio:\n{state['balances']}\n\n"
                f"Orderbook:\n{state['orderbook']}\n\n"
                f"Daily OHLCV + indicators:\n{state['daily_data']}\n\n"
                f"Hourly OHLCV + indicators:\n{state['hourly_data']}\n\n"
                f"Fear & Greed Index:\n{state['fg_index_data']}\n\n"
                f"Recent news:\n{state['news_summary']}"
            ),
        }
    ]
    if state.get("chart_image_base64"):
        user_content.append({
            "type": "image_url",
            "image_url": {
                "url": f"data:image/png;base64,{state['chart_image_base64']}"
            },
        })

    human_msg = HumanMessage(content=user_content)
    result: TradingDecision = structured_llm.invoke([system_msg, human_msg])

    print(f"[make_decision] {result.decision.upper()} | confidence={result.confidence_score}")
    print(f"[make_decision] Reason: {result.reason[:140]}...")
    return {
        "decision": result.decision,
        "reason": result.reason,
        "confidence_score": result.confidence_score,
    }


def node_execute_trade(state: TradingState) -> dict:
    """
    Node 4 — place buy/sell orders via the Upbit API (or simulate if trade_on=False).

    Confidence score scales the order size (e.g. 70% confidence → 70% of eligible balance).
    Minimum order value is 5 000 KRW as required by Upbit.

    Writes to state: trade_amount, final_krw_balance, final_coin_balance,
                     coin_avg_buy_price (updated post-trade), current_price
    """
    coin = state["coin"]
    decision = state["decision"]
    confidence_pct = state["confidence_score"]
    trade_on = state["trade_on"]
    fee = state["trading_fee"]

    access = os.getenv("UPBIT_OPEN_API_ACCESS_KEY")
    secret = os.getenv("UPBIT_OPEN_API_SECRET_KEY")
    upbit = pyupbit.Upbit(access, secret)

    confidence = confidence_pct / 100.0
    trade_amount: Optional[float] = None

    if trade_on:
        krw = upbit.get_balance("KRW")
        coins = upbit.get_balance(coin)

        if decision == "buy":
            print(f"[execute_trade] BUY at {confidence_pct}% confidence...")
            amount_krw = krw * confidence * (1 - fee)
            if amount_krw > 5000:
                try:
                    order = upbit.buy_market_order(f"KRW-{coin}", amount_krw)
                    print(f"[execute_trade] Order placed: {order}")
                    trade_amount = amount_krw
                except Exception as exc:
                    print(f"[execute_trade] Buy failed: {exc}")
            else:
                print(f"[execute_trade] Skipped: {amount_krw:.0f} KRW < 5 000 KRW minimum")

        elif decision == "sell":
            print(f"[execute_trade] SELL at {confidence_pct}% confidence...")
            coins_to_sell = coins * confidence
            ask = pyupbit.get_orderbook(ticker=f"KRW-{coin}")["orderbook_units"][0]["ask_price"]
            if coins_to_sell and coins_to_sell * ask * (1 - fee) > 5000:
                try:
                    order = upbit.sell_market_order(f"KRW-{coin}", coins_to_sell)
                    print(f"[execute_trade] Order placed: {order}")
                    trade_amount = coins_to_sell
                except Exception as exc:
                    print(f"[execute_trade] Sell failed: {exc}")
            else:
                print("[execute_trade] Skipped: value below 5 000 KRW minimum")

        else:  # hold
            print("[execute_trade] HOLD — no order placed")
            trade_amount = 0
    else:
        print("[execute_trade] trade_on=False — dry run, no order placed")
        trade_amount = 0

    # Refresh state after any trade
    final_krw = upbit.get_balance("KRW")
    final_coins = upbit.get_balance(coin)
    final_price = pyupbit.get_current_price(f"KRW-{coin}")

    # Refresh avg buy price post-trade
    avg_buy = state.get("coin_avg_buy_price")
    for b in upbit.get_balances():
        if b["currency"] == coin and b.get("avg_buy_price"):
            avg_buy = float(b["avg_buy_price"])
            break

    return {
        "trade_amount": trade_amount,
        "final_krw_balance": final_krw,
        "final_coin_balance": final_coins,
        "coin_avg_buy_price": avg_buy,
        "current_price": final_price,
    }


def node_log_result(state: TradingState) -> dict:
    """
    Node 5 — write the completed trading decision to the SQLite database.

    Writes to state: record_id, error
    """
    print("[log_result] Persisting decision to database...")
    try:
        record_id = log_trade_decision.invoke({
            "decision": state["decision"],
            "coin_name": state["coin"],
            "confidence_score": float(state["confidence_score"]),
            "reason": state["reason"],
            "coin_balance": state.get("final_coin_balance"),
            "krw_balance": state.get("final_krw_balance"),
            "coin_avg_buy_price": state.get("coin_avg_buy_price"),
            "coin_krw_price": state.get("current_price"),
            "trade_amount": state.get("trade_amount"),
            "is_real_trade": state["trade_on"],
        })
        print(f"[log_result] Saved with record_id={record_id}")
        return {"record_id": record_id, "error": None}
    except Exception as exc:
        print(f"[log_result] Warning: failed to save — {exc}")
        return {"record_id": None, "error": str(exc)}


# ---------------------------------------------------------------------------
# 6. Build the compiled LangGraph
# ---------------------------------------------------------------------------

def build_trading_graph():
    """
    Compile the LangGraph StateGraph trading pipeline.

    The InMemorySaver checkpointer stores the full state after each node so
    that any run can be replayed or inspected by its thread_id.

    Returns:
        A compiled LangGraph runnable (call .invoke(state, config) to run).
    """
    builder = StateGraph(TradingState)

    # Register nodes
    builder.add_node("gather_market_data", node_gather_market_data)
    builder.add_node("gather_context", node_gather_context)
    builder.add_node("make_decision", node_make_decision)
    builder.add_node("execute_trade", node_execute_trade)
    builder.add_node("log_result", node_log_result)

    # Linear pipeline edges
    builder.add_edge(START, "gather_market_data")
    builder.add_edge("gather_market_data", "gather_context")
    builder.add_edge("gather_context", "make_decision")
    builder.add_edge("make_decision", "execute_trade")
    builder.add_edge("execute_trade", "log_result")
    builder.add_edge("log_result", END)

    # Compile with in-memory checkpointing so every run is replayable
    checkpointer = InMemorySaver()
    return builder.compile(checkpointer=checkpointer)


# ---------------------------------------------------------------------------
# 7. Public entry point
# ---------------------------------------------------------------------------

def run_trading_agent(
    coin: str = "ADA",
    trade_on: bool = False,
    trading_fee: float = 0.0005,
    thread_id: Optional[str] = None,
) -> TradingState:
    """
    Execute one full trading cycle using the LangGraph pipeline.

    Args:
        coin:         Upbit coin ticker (e.g. 'ADA', 'BTC').
        trade_on:     True = execute live Upbit orders; False = dry-run.
        trading_fee:  Upbit fee fraction (default 0.0005).
        thread_id:    LangGraph checkpoint thread ID; auto-generated if None.

    Returns:
        The final TradingState dict after all nodes have run.
    """
    # Load trading strategy document
    strategy_path = os.path.join(_PROJECT_ROOT, "strategy", "strategy_20260125.md")
    try:
        with open(strategy_path, "r", encoding="utf-8") as f:
            trading_strategy = f.read()
        print(f"[agent] Strategy loaded from {strategy_path}")
    except Exception:
        trading_strategy = ""
        print("[agent] Warning: strategy file not found, proceeding without it")

    if thread_id is None:
        thread_id = datetime.now().strftime("trade-%Y%m%d-%H%M%S")

    # Build a fresh graph (or reuse a module-level singleton if preferred)
    graph = build_trading_graph()

    # Seed the initial state with config values; nodes fill the rest
    initial_state: TradingState = {
        # Config
        "coin": coin,
        "trade_on": trade_on,
        "trading_fee": trading_fee,
        "trading_strategy": trading_strategy,
        # Market data — filled by gather_market_data
        "daily_data": "",
        "hourly_data": "",
        "balances": [],
        "orderbook": {},
        "current_price": 0.0,
        "coin_avg_buy_price": None,
        # Context — filled by gather_context
        "fg_index_data": {},
        "news_summary": "",
        "chart_image_base64": None,
        # Decision — filled by make_decision
        "decision": "",
        "reason": "",
        "confidence_score": 0,
        # Execution — filled by execute_trade
        "trade_amount": None,
        "final_krw_balance": None,
        "final_coin_balance": None,
        # Persistence — filled by log_result
        "record_id": None,
        "error": None,
    }

    config = {"configurable": {"thread_id": thread_id}}
    print(f"[agent] Starting LangGraph run — thread_id={thread_id}, coin={coin}, trade_on={trade_on}")
    final_state = graph.invoke(initial_state, config=config)
    print(f"[agent] Run complete — decision={final_state['decision']}, record_id={final_state.get('record_id')}")
    return final_state
