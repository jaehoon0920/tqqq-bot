import os
import asyncio
import logging
from datetime import datetime, time
import pytz

import yfinance as yf
import pandas as pd
from telegram import Bot
from telegram.ext import Application, CommandHandler, ContextTypes
from telegram import Update

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

# ── 환경변수 ──────────────────────────────────────────────
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "YOUR_TOKEN_HERE")
CHAT_ID        = os.environ.get("CHAT_ID", "YOUR_CHAT_ID_HERE")

# ── 설정값 (필요하면 수정) ────────────────────────────────
CHECK_INTERVAL   = 60        # 체크 주기 (초)
QQQ_DROP_THRESH  = -0.5      # QQQ 하락 기준 (%)
BIGTECH_DROP_THRESH = -0.5   # 빅테크 하락 기준 (%)
VIX_HIGH_THRESH  = 25        # VIX 높음 기준
VIX_SPIKE_THRESH = 15        # VIX 급등 기준 (%)
BUY2_DROP        = -1.0      # 2차 추가 매수 기준 (%)
BUY3_DROP        = -2.0      # 3차 추가 매수 기준 (%)
SELL_PROFIT      = 5.0       # 매도 기준 수익률 (%)

BIGTECH_TICKERS = ["NVDA", "MSFT", "AAPL"]

# ── 상태 저장 ─────────────────────────────────────────────
state = {
    "buy1_alerted": False,
    "buy2_alerted": False,
    "buy3_alerted": False,
    "sell_alerted": False,
    "vix_spike_alerted": False,
    "entry_price": None,        # 1차 매수 진입가격 기록용
    "last_qqq_prices": [],      # V자 반등 감지용
    "last_alert_score": 0,
}

ET = pytz.timezone("America/New_York")

def is_market_open():
    now = datetime.now(ET)
    if now.weekday() >= 5:
        return False
    market_open  = time(9, 30)
    market_close = time(16, 0)
    return market_open <= now.time() <= market_close

def fetch_prices():
    """야후 파이낸스에서 현재 가격 및 변화율 가져오기"""
    tickers = ["QQQ", "TQQQ", "^VIX"] + BIGTECH_TICKERS
    data = {}
    try:
        raw = yf.download(tickers, period="2d", interval="1m", progress=False, auto_adjust=True)
        closes = raw["Close"]
        for t in tickers:
            if t in closes.columns:
                series = closes[t].dropna()
                if len(series) >= 2:
                    prev_close = series.iloc[-2]
                    curr_price = series.iloc[-1]
                    pct = (curr_price - prev_close) / prev_close * 100
                    data[t] = {"price": round(float(curr_price), 2), "pct": round(float(pct), 2)}
    except Exception as e:
        logger.error(f"가격 조회 오류: {e}")
    return data

def detect_v_rebound(qqq_prices: list) -> bool:
    """최근 가격 리스트로 V자 반등 감지"""
    if len(qqq_prices) < 6:
        return False
    half = len(qqq_prices) // 2
    first_half = qqq_prices[:half]
    second_half = qqq_prices[half:]
    going_down = all(first_half[i] >= first_half[i+1] for i in range(len(first_half)-1))
    going_up   = second_half[-1] > second_half[0] * 1.002  # 0.2% 이상 반등
    bottom_lower = min(first_half) > min(second_half[:2])   # 바닥 확인
    return going_down and going_up and bottom_lower

def calc_score(data: dict) -> tuple[int, list]:
    """신뢰도 점수 계산 (0~100)"""
    score = 0
    reasons = []

    qqq_pct = data.get("QQQ", {}).get("pct", 0)
    vix_pct  = data.get("^VIX", {}).get("pct", 0)
    vix_price= data.get("^VIX", {}).get("price", 0)

    # 1) QQQ 하락 (25점)
    if qqq_pct <= QQQ_DROP_THRESH:
        score += 25
        reasons.append(f"✅ QQQ 하락 {qqq_pct:.2f}%")
    else:
        reasons.append(f"❌ QQQ 변화 {qqq_pct:.2f}% (하락 미충족)")

    # 2) 빅테크 동조 하락 (25점)
    bt_drops = [t for t in BIGTECH_TICKERS if data.get(t, {}).get("pct", 0) <= BIGTECH_DROP_THRESH]
    if len(bt_drops) >= 2:
        score += 25
        bt_str = ", ".join([f"{t} {data[t]['pct']:.2f}%" for t in bt_drops])
        reasons.append(f"✅ 빅테크 동조 하락: {bt_str}")
    else:
        reasons.append(f"❌ 빅테크 동조 하락 부족 ({len(bt_drops)}/3)")

    # 3) VIX 수준 (25점)
    if vix_price >= VIX_HIGH_THRESH:
        score += 25
        reasons.append(f"✅ VIX 높음 {vix_price:.1f} (공포 구간)")
    else:
        reasons.append(f"❌ VIX {vix_price:.1f} (기준 {VIX_HIGH_THRESH} 미달)")

    # 4) V자 반등 감지 (25점)
    if detect_v_rebound(state["last_qqq_prices"]):
        score += 25
        reasons.append("✅ QQQ V자 반등 감지!")
    else:
        reasons.append("❌ V자 반등 미감지 (데이터 수집 중)")

    return score, reasons

def get_invest_pct(score: int) -> int:
    if score >= 75: return 30
    if score >= 50: return 20
    if score >= 25: return 10
    return 0

async def send_alert(bot: Bot, message: str):
    try:
        await bot.send_message(chat_id=CHAT_ID, text=message, parse_mode="HTML")
        logger.info(f"알림 전송: {message[:50]}...")
    except Exception as e:
        logger.error(f"알림 전송 실패: {e}")

async def check_and_alert(bot: Bot):
    if not is_market_open():
        logger.info("장 마감 시간 - 체크 건너뜀")
        return

    data = fetch_prices()
    if not data:
        logger.warning("가격 데이터 없음")
        return

    qqq   = data.get("QQQ", {})
    tqqq  = data.get("TQQQ", {})
    vix   = data.get("^VIX", {})

    # V자 감지용 QQQ 가격 기록 (최근 10개)
    if qqq.get("price"):
        state["last_qqq_prices"].append(qqq["price"])
        if len(state["last_qqq_prices"]) > 10:
            state["last_qqq_prices"].pop(0)

    score, reasons = calc_score(data)
    invest_pct = get_invest_pct(score)
    state["last_alert_score"] = score

    now_str = datetime.now(ET).strftime("%H:%M")

    # ── 1차 매수 알림 ──────────────────────────────────────
    if score >= 50 and not state["buy1_alerted"]:
        state["buy1_alerted"] = True
        state["entry_price"] = tqqq.get("price")
        msg = (
            f"🟢 <b>[1차 매수 신호]</b> {now_str}\n\n"
            f"📊 신뢰도 점수: <b>{score}/100</b>\n"
            f"💰 TQQQ 현재가: <b>${tqqq.get('price', 'N/A')}</b>\n"
            f"📈 QQQ: {qqq.get('pct', 0):+.2f}%\n"
            f"😰 VIX: {vix.get('price', 0):.1f} ({vix.get('pct', 0):+.1f}%)\n\n"
            f"💡 투입 권장: <b>총 자금의 {invest_pct}%</b>\n\n"
            + "\n".join(reasons)
        )
        await send_alert(bot, msg)

    # ── 2차 매수 알림 (-1%) ────────────────────────────────
    if state["entry_price"] and tqqq.get("price"):
        drop_from_entry = (tqqq["price"] - state["entry_price"]) / state["entry_price"] * 100
        if drop_from_entry <= BUY2_DROP and not state["buy2_alerted"]:
            state["buy2_alerted"] = True
            msg = (
                f"🟡 <b>[2차 매수 신호]</b> {now_str}\n\n"
                f"📉 1차 진입 대비: <b>{drop_from_entry:+.2f}%</b>\n"
                f"💰 TQQQ 현재가: <b>${tqqq['price']}</b>\n"
                f"💡 추가 투입: <b>총 자금의 10%</b>\n"
                f"(분할매수 2차: -1% 추가 하락 도달)"
            )
            await send_alert(bot, msg)

        if drop_from_entry <= BUY3_DROP and not state["buy3_alerted"]:
            state["buy3_alerted"] = True
            msg = (
                f"🔴 <b>[3차 매수 신호]</b> {now_str}\n\n"
                f"📉 1차 진입 대비: <b>{drop_from_entry:+.2f}%</b>\n"
                f"💰 TQQQ 현재가: <b>${tqqq['price']}</b>\n"
                f"💡 추가 투입: <b>총 자금의 10%</b>\n"
                f"(분할매수 3차: -2% 추가 하락 도달)"
            )
            await send_alert(bot, msg)

    # ── 매도 알림: +5% 수익 ────────────────────────────────
    if state["entry_price"] and tqqq.get("price"):
        profit = (tqqq["price"] - state["entry_price"]) / state["entry_price"] * 100
        if profit >= SELL_PROFIT and not state["sell_alerted"]:
            state["sell_alerted"] = True
            msg = (
                f"💸 <b>[매도 신호 - 수익 실현]</b> {now_str}\n\n"
                f"🎯 수익률: <b>+{profit:.2f}%</b>\n"
                f"💰 TQQQ 현재가: <b>${tqqq['price']}</b>\n"
                f"✅ 목표 수익 +5% 도달! 매도 고려하세요."
            )
            await send_alert(bot, msg)

    # ── 매도 알림: VIX 급등 ────────────────────────────────
    if vix.get("pct", 0) >= VIX_SPIKE_THRESH and not state["vix_spike_alerted"]:
        state["vix_spike_alerted"] = True
        msg = (
            f"⚠️ <b>[매도 신호 - VIX 급등]</b> {now_str}\n\n"
            f"😱 VIX 급등: <b>+{vix['pct']:.1f}%</b> → {vix['price']:.1f}\n"
            f"📉 QQQ: {qqq.get('pct', 0):+.2f}%\n"
            f"🚨 공포지수 급등! 보유 포지션 매도 고려하세요."
        )
        await send_alert(bot, msg)

    logger.info(f"체크 완료 | QQQ {qqq.get('pct',0):+.2f}% | VIX {vix.get('price',0):.1f} | 점수 {score}/100")

# ── 텔레그램 명령어 ───────────────────────────────────────
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🤖 TQQQ 트레이딩 봇 시작!\n\n"
        "사용 가능한 명령어:\n"
        "/status - 현재 시장 상황\n"
        "/reset - 알림 상태 초기화\n"
        "/help - 도움말"
    )

async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    data = fetch_prices()
    if not data:
        await update.message.reply_text("❌ 데이터를 가져올 수 없습니다.")
        return

    qqq  = data.get("QQQ", {})
    tqqq = data.get("TQQQ", {})
    vix  = data.get("^VIX", {})
    score, reasons = calc_score(data)

    nvda = data.get("NVDA", {})
    msft = data.get("MSFT", {})
    aapl = data.get("AAPL", {})

    market_status = "🟢 장 중" if is_market_open() else "🔴 장 마감"

    msg = (
        f"📊 <b>현재 시장 상황</b> ({market_status})\n\n"
        f"QQQ:  ${qqq.get('price','N/A')} ({qqq.get('pct',0):+.2f}%)\n"
        f"TQQQ: ${tqqq.get('price','N/A')} ({tqqq.get('pct',0):+.2f}%)\n"
        f"VIX:  {vix.get('price','N/A')} ({vix.get('pct',0):+.1f}%)\n\n"
        f"NVDA: {nvda.get('pct',0):+.2f}%  "
        f"MSFT: {msft.get('pct',0):+.2f}%  "
        f"AAPL: {aapl.get('pct',0):+.2f}%\n\n"
        f"🎯 신뢰도 점수: <b>{score}/100</b>\n"
        f"💡 권장 투입: <b>{get_invest_pct(score)}%</b>\n\n"
        + "\n".join(reasons)
    )
    await update.message.reply_text(msg, parse_mode="HTML")

async def cmd_reset(update: Update, context: ContextTypes.DEFAULT_TYPE):
    for key in ["buy1_alerted","buy2_alerted","buy3_alerted","sell_alerted","vix_spike_alerted"]:
        state[key] = False
    state["entry_price"] = None
    state["last_qqq_prices"] = []
    await update.message.reply_text("✅ 알림 상태 초기화 완료! 새 트레이딩 세션 시작.")

async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "📖 <b>TQQQ 봇 사용법</b>\n\n"
        "<b>자동 알림 조건:</b>\n"
        "• 1차 매수: 신뢰도 50점 이상\n"
        "• 2차 매수: 1차 진입 후 -1% 추가 하락\n"
        "• 3차 매수: 1차 진입 후 -2% 추가 하락\n"
        "• 매도①: +5% 수익 달성\n"
        "• 매도②: VIX 15% 급등\n\n"
        "<b>신뢰도 점수:</b>\n"
        "• QQQ 하락 25점 + 빅테크 동조 25점\n"
        "• VIX 높음 25점 + V자 반등 25점\n\n"
        "<b>명령어:</b>\n"
        "/status - 현재 상황 조회\n"
        "/reset  - 새 트레이딩 세션 시작\n",
        parse_mode="HTML"
    )

# ── 메인 ─────────────────────────────────────────────────
async def periodic_check(bot: Bot):
    while True:
        try:
            await check_and_alert(bot)
        except Exception as e:
            logger.error(f"체크 오류: {e}")
        await asyncio.sleep(CHECK_INTERVAL)

def main():
    app = Application.builder().token(TELEGRAM_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("reset", cmd_reset))
    app.add_handler(CommandHandler("help", cmd_help))

    loop = asyncio.get_event_loop()
    loop.create_task(periodic_check(app.bot))

    logger.info("🤖 TQQQ 봇 시작!")
    app.run_polling(allowed_updates=["message"])

if __name__ == "__main__":
    main()
