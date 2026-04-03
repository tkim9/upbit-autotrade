"""
Trading entry point.

Run modes
─────────
  python main.py                           # one shot, legacy OpenAI path
  python main.py --loop --interval 1h      # continuous loop, legacy path
  python main.py --agent                   # one shot, LangGraph agent
  python main.py --agent --loop            # continuous loop, LangGraph agent

The --agent flag routes execution through src/agent.py (LangGraph StateGraph).
Without --agent the original ai_trading() function runs (direct OpenAI API).
"""

import os
import sys
import time
import argparse
from dotenv import load_dotenv
import ta
import base64
from datetime import datetime
from pydantic import BaseModel
from typing import Literal

# ---------------------------------------------------------------------------
# Path setup
# ---------------------------------------------------------------------------
project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
sys.path.insert(0, project_root)

# src/ itself must be on the path so agent.py / reflection_chain.py can import
# from each other without a package prefix
_SRC_DIR = os.path.dirname(os.path.abspath(__file__))
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from functions.fg_index import get_fear_greed_index
from functions.news import get_news_sentiment_summary
from functions.chart_img import take_full_page_screenshot
from functions.sql_db import insert_decision

load_dotenv()
TRADE_ON = False


# ---------------------------------------------------------------------------
# Technical indicators helper (used by the legacy ai_trading() path)
# ---------------------------------------------------------------------------

def add_indicators(df):
    """Add Bollinger Bands, RSI, MACD, SMA20, EMA12 to a pyupbit OHLCV DataFrame."""
    indicator_bb = ta.volatility.BollingerBands(df['close'], window=20, window_dev=2)
    df['bb_bbm'] = indicator_bb.bollinger_mavg()
    df['bb_bbhi'] = indicator_bb.bollinger_hband()
    df['bb_bbli'] = indicator_bb.bollinger_lband()

    df['rsi'] = ta.momentum.RSIIndicator(df['close'], window=14).rsi()

    df['macd'] = ta.trend.MACD(df['close']).macd()
    df['macd_signal'] = ta.trend.MACD(df['close']).macd_signal()
    df['macd_diff'] = ta.trend.MACD(df['close']).macd_diff()

    df['sma20'] = ta.trend.SMAIndicator(df['close'], window=20).sma_indicator()
    df['ema12'] = ta.trend.EMAIndicator(df['close'], window=12).ema_indicator()

    return df


# ---------------------------------------------------------------------------
# Pydantic model for structured output (legacy path)
# ---------------------------------------------------------------------------

class TradingDecision(BaseModel):
    """Structured output for trading decision — used by the legacy ai_trading() path."""
    reason: str
    decision: Literal["buy", "sell", "hold"]
    confidence_score: int  # 0 if hold, 0-100 if buy or sell


# ---------------------------------------------------------------------------
# Legacy trading function — direct OpenAI API calls (no LangChain)
# ---------------------------------------------------------------------------

def ai_trading():
    """
    Original trading function using the OpenAI SDK directly.

    Kept intact so existing deployments continue to work without --agent.
    For the modernised LangGraph version see src/agent.py and use --agent.
    """
    # Get project root for file paths
    project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))

    # 1. get upbit chart data - both daily and hourly
    import pyupbit

    access = os.getenv("UPBIT_OPEN_API_ACCESS_KEY")
    secret = os.getenv("UPBIT_OPEN_API_SECRET_KEY")
    upbit = pyupbit.Upbit(access, secret)
    coin = "ADA"
    trading_fee = 0.0005

    # get balances
    all_balances = upbit.get_balances()
    coin_to_watch = ["ADA", "KRW"]
    filtered_balances = [balance for balance in all_balances if balance["currency"] in coin_to_watch]
    print(f"balances: {filtered_balances}")

    # orderbook price
    orderbook = pyupbit.get_orderbook(f"KRW-{coin}")
    print(f"orderbook: {orderbook}")

    # Get 30 days of daily data
    df_daily = pyupbit.get_ohlcv(f"KRW-{coin}", interval="day", count=30)
    df_daily = add_indicators(df_daily)
    print(f"Daily data shape: {df_daily.shape}")

    # Get 24 hours of hourly data (24 * 1 = 24 hours)
    df_hourly = pyupbit.get_ohlcv(f"KRW-{coin}", interval="minute60", count=24)
    df_hourly = add_indicators(df_hourly)
    print(f"Hourly data shape: {df_hourly.shape}")

    # Convert to JSON format for AI analysis
    daily_data = df_daily.to_json(orient="records")
    hourly_data = df_hourly.to_json(orient="records")
    fg_index_data = get_fear_greed_index(limit=30, date_format='us')

    # get news sentiment summary
    news_summary = get_news_sentiment_summary(query="ADA cryptocurrency news", time_period="qdr:d", num=10)
    print(f"News summary: {news_summary}")

    # Read trading strategy (from project root)
    strategy_path = os.path.join(project_root, "strategy", "strategy_20260125.md")
    try:
        with open(strategy_path, "r", encoding="utf-8") as f:
            trading_strategy = f.read()
        print(f"Trading strategy loaded from {strategy_path}")
    except Exception as e:
        print(f"Warning: Could not load trading strategy: {e}")
        trading_strategy = ""

    # Capture chart image
    print("Capturing chart image...")
    chart_url = f"https://upbit.com/full_chart?code=CRIX.UPBIT.KRW-{coin}"
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    charts_dir = os.path.join(project_root, "charts")
    os.makedirs(charts_dir, exist_ok=True)
    chart_image_path = os.path.join(charts_dir, f"upbit_chart_{coin}_{timestamp}.png")
    try:
        chart_image_path = take_full_page_screenshot(
            url=chart_url,
            output_filename=chart_image_path
        )
        print(f"Chart image captured: {chart_image_path}")

        with open(chart_image_path, "rb") as image_file:
            chart_image_base64 = base64.b64encode(image_file.read()).decode('utf-8')
    except Exception as e:
        print(f"Warning: Could not capture chart image: {e}")
        chart_image_base64 = None

    # 2. give multi-timeframe data to ai and get suggestions
    from openai import OpenAI

    client = OpenAI()

    user_content = [
        {
            "type": "text",
            "text": f"""Current investment portfolio:\n{filtered_balances}

            Orderbook price:\n{orderbook}

            ### DATA
            Daily data:\n{daily_data}

            Hourly data:\n{hourly_data}

            Fear and Greed Index data:\n{fg_index_data}

            News summary:\n{news_summary}"""
        }
    ]

    if chart_image_base64:
        user_content.append({
            "type": "image_url",
            "image_url": {
                "url": f"data:image/png;base64,{chart_image_base64}"
            }
        })

    response = client.chat.completions.parse(
        model="gpt-4o-2024-08-06",
        messages=[
            {
                "role": "system",
                "content": f"""You are a ADA coin investing expert following a proven trading strategy. Tell the user whether to buy, sell or hold at the moment based on the input data provided by user and the trading strategy below.

            === TRADING STRATEGY ===
            {trading_strategy}

            === INPUT DATA EXPLANATION ===
            - Current investment portfolio: includes currency, balance, locked
            - Orderbook price: includes current price and bid/ask price
            - Daily data: includes ohlcv, bollinger bands, rsi, macd, macd_signal, macd_diff, sma20, ema12
            - Hourly data: includes ohlcv, bollinger bands, rsi, macd, macd_signal, macd_diff, sma20, ema12
            - Fear and Greed Index data: includes value, value_classification, timestamp, time_until_update
                * Fear and Greed Index data is just for reference for current market condition, and is not the primary decision maker
            - Chart image: visual representation of the price chart with technical indicators (Bollinger Bands) and 1-hour timeframe

            === ANALYSIS INSTRUCTIONS ===
            You MUST analyze the data according to the trading strategy principles above. Key points to follow:
            1. **Chart-Based Trading**: Prioritize technical chart analysis over news-driven trades. Focus on chart patterns, support/resistance levels, and market psychology visible in the chart image.
            2. **Risk Management**: Consider the strategy's risk management rules (20-30% of capital per trade, conservative approach).
            3. **Technical Analysis**: While the data includes complex indicators (MACD, RSI, Bollinger Bands), the strategy emphasizes basic chart analysis and market psychology. Use the chart image as the primary source for visual patterns, candlestick formations, and trend identification. Use the technical indicators as supplementary information, not as primary decision drivers.
            4. **Market Conditions**: Assess whether the market shows clear trends (bullish or bearish) as required by the strategy.
            5. **Entry/Exit Rules**: Apply the strategy's entry and exit rules based on chart patterns and support/resistance levels.

            You should consider the current investment portfolio, orderbook price, daily data, hourly data, fear and greed index data, and the chart image to make a decision. Analyze the chart image for visual patterns, support/resistance levels, and market psychology. Think about each data point and go through them in the reasoning process according to the trading strategy. Then make decision based on the data, the strategy principles, and the reasoning process.

            === OUTPUT FORMAT ===
            Provide your reasoning in the 'reason' field, your decision (buy, sell, or hold) in the 'decision' field, and a confidence_score (0-100 integer) in the 'confidence_score' field.

            In the 'reason' field, you MUST:
            - Explicitly reference which aspects of the trading strategy you are applying
            - Explain how the chart analysis aligns with the strategy's principles
            - Describe how you're using the data according to the strategy (e.g., focusing on chart patterns over complex indicators, considering risk management rules, etc.)
            - Justify your decision based on the strategy's entry/exit rules and market condition assessment

            Confidence score rules:
            - If decision is 'hold', confidence_score must be 0
            - If decision is 'buy' or 'sell', confidence_score should be an integer between 0 and 100 representing your confidence level (0 = no confidence, 100 = maximum confidence)
            - Consider the strategy's emphasis on conservative, disciplined trading when setting confidence scores"""
            },
            {
                "role": "user",
                "content": user_content
            }
        ],
        response_format=TradingDecision
    )
    result = response.choices[0].message.parsed
    print(f"Reason: {result.reason}")
    print(f"Decision: {result.decision}")
    print(f"Confidence Score: {result.confidence_score}")

    # 3. execute the decision
    current_cash = upbit.get_balance("KRW")
    current_ada = upbit.get_balance(coin)

    print(f'Current cash: {current_cash}')
    print(f'Current ADA: {current_ada}')

    current_price = pyupbit.get_current_price(f"KRW-{coin}")

    coin_avg_buy_price = None
    for balance in filtered_balances:
        if balance["currency"] == coin:
            avg_buy_price = balance.get("avg_buy_price")
            if avg_buy_price:
                coin_avg_buy_price = float(avg_buy_price)
            break

    trade_amount = None

    if TRADE_ON:
        confidence_decimal = result.confidence_score / 100.0

        if result.decision == "buy":
            print("Executing BUY order...")
            my_krw = current_cash
            trade_amount_krw = my_krw * confidence_decimal * (1 - trading_fee)
            if trade_amount_krw > 5000:
                try:
                    order_result = upbit.buy_market_order("KRW-ADA", trade_amount_krw)
                    print(f"Buy order result: {order_result}")
                    print(f"Traded {confidence_decimal * 100:.1f}% of available cash ({trade_amount_krw:.0f} KRW)")
                    trade_amount = trade_amount_krw
                except Exception as e:
                    print(f"Buy order failed: {e}")
            else:
                print(f"Not enough KRW after applying confidence score (minimum 5000 KRW required, got {trade_amount_krw:.0f} KRW)")

        elif result.decision == "sell":
            print("Executing SELL order...")
            my_ada = current_ada
            ada_to_sell = my_ada * confidence_decimal
            current_price = pyupbit.get_orderbook(ticker="KRW-ADA")["orderbook_units"][0]["ask_price"]

            if ada_to_sell and ada_to_sell * current_price * (1 - trading_fee) > 5000:
                try:
                    order_result = upbit.sell_market_order("KRW-ADA", ada_to_sell)
                    print(f"Sell order result: {order_result}")
                    print(f"Traded {confidence_decimal * 100:.1f}% of available ADA ({ada_to_sell:.6f} ADA)")
                    trade_amount = ada_to_sell
                except Exception as e:
                    print(f"Sell order failed: {e}")
            else:
                print("Not enough ADA after applying confidence score or order value too small (minimum 5000 KRW)")
        else:
            print("HOLDING - No action taken")
            trade_amount = 0

    final_cash = upbit.get_balance("KRW")
    final_ada = upbit.get_balance(coin)

    all_balances_after = upbit.get_balances()
    coin_avg_buy_price_after = None
    for balance in all_balances_after:
        if balance["currency"] == coin:
            avg_buy_price = balance.get("avg_buy_price")
            if avg_buy_price:
                coin_avg_buy_price_after = float(avg_buy_price)
            break

    final_price = pyupbit.get_current_price(f"KRW-{coin}")

    try:
        record_id = insert_decision(
            decision=result.decision,
            coin_name=coin,
            confidence_score=float(result.confidence_score),
            reason=result.reason,
            coin_balance=final_ada if final_ada else None,
            krw_balance=final_cash if final_cash else None,
            coin_avg_buy_price=coin_avg_buy_price_after if coin_avg_buy_price_after else coin_avg_buy_price,
            coin_krw_price=final_price if final_price else current_price,
            trade_amount=trade_amount,
            is_real_trade=TRADE_ON
        )
        print(f"Trading decision logged to database with ID: {record_id}")
    except Exception as e:
        print(f"Warning: Failed to log trading decision to database: {e}")


# ---------------------------------------------------------------------------
# LangGraph agent path — imported lazily so the module loads fast without --agent
# ---------------------------------------------------------------------------

def ai_trading_agent():
    """
    Run one trading cycle through the LangGraph StateGraph agent (src/agent.py).

    Key differences from ai_trading():
    • Uses ChatOpenAI + .with_structured_output() instead of raw client.chat.completions.parse()
    • Each data-gathering step is a named LangGraph node (traceable, replayable)
    • All data-fetching functions are exposed as @tool objects for ReAct use
    • InMemorySaver checkpointer records the full state after every node
    """
    from agent import run_trading_agent
    result = run_trading_agent(coin="ADA", trade_on=TRADE_ON)
    print(
        f"\n[main --agent] Finished — "
        f"decision={result['decision']}, "
        f"confidence={result['confidence_score']}, "
        f"record_id={result.get('record_id')}"
    )


# ---------------------------------------------------------------------------
# CLI argument parsing
# ---------------------------------------------------------------------------

def parse_args():
    parser = argparse.ArgumentParser(
        description="Run AI trading once or continuously at a fixed interval.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python main.py                           single run, legacy OpenAI path
  python main.py --loop --interval 1h      continuous loop, legacy path
  python main.py --agent                   single run, LangGraph agent
  python main.py --agent --loop            continuous loop, LangGraph agent
""",
    )
    parser.add_argument(
        "--loop",
        action="store_true",
        help="Run continuously in a while loop.",
    )
    parser.add_argument(
        "--interval",
        choices=["15m", "30m", "1h", "4h"],
        default="1h",
        help="Loop interval for continuous mode (default: 1h).",
    )
    parser.add_argument(
        "--agent",
        action="store_true",
        help=(
            "Use the LangGraph-based trading agent (src/agent.py) instead of "
            "the legacy direct-OpenAI path. "
            "Requires langchain, langchain-openai, and langgraph to be installed."
        ),
    )
    return parser.parse_args()


def interval_to_seconds(interval):
    return {"15m": 15 * 60, "30m": 30 * 60, "1h": 60 * 60, "4h": 4 * 60 * 60}[interval]


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------

def run_trading(loop: bool = False, interval: str = "1h", use_agent: bool = False):
    """
    Dispatch to either the legacy or LangGraph trading function.

    Args:
        loop:       Run indefinitely at `interval` cadence if True.
        interval:   Sleep duration between runs in loop mode.
        use_agent:  Route to ai_trading_agent() (LangGraph) if True,
                    otherwise ai_trading() (legacy OpenAI).
    """
    trade_fn = ai_trading_agent if use_agent else ai_trading
    mode_label = "LangGraph agent" if use_agent else "legacy OpenAI"

    if not loop:
        trade_fn()
        return

    wait_seconds = interval_to_seconds(interval)
    print(f"Continuous mode enabled — {mode_label}, interval: {interval}")
    try:
        while True:
            start_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            print(f"\n[{start_time}] Starting {mode_label} run...")
            trade_fn()
            print(f"Sleeping for {interval}...")
            time.sleep(wait_seconds)
    except KeyboardInterrupt:
        print("\nContinuous mode stopped by user.")


if __name__ == "__main__":
    args = parse_args()
    run_trading(loop=args.loop, interval=args.interval, use_agent=args.agent)
