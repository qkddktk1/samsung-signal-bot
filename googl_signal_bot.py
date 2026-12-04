"""
미국 알파벳 Class A (GOOGL) 기관 수급 추적 자동 시그널 알림 봇
- 미국 시장 공식 일별 수급 부재를 보완하는 4대 기관 프록시 적용:
  1) CMF(20일 자금흐름지수)  2) QQQ 대비 20일 상대강도
  3) 기관성 매도일/매집일(거래량 1.2배+)  4) 20일·50일 이동평균선 & RSI(14)
"""

import os
import sys
import smtplib
from datetime import datetime
from zoneinfo import ZoneInfo
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

import requests
import pandas as pd

# ==========================================
# 1. 사용자 전략 파라미터 (필요 시 자유롭게 수정)
# ==========================================
TICKER = "GOOGL"
BENCHMARK_TICKER = "QQQ"
STOCK_NAME = "알파벳 Class A (GOOGL)"

# 보유 포지션 설정 (코어 70% + 대응 30%)
HOLDING_SHARES = int(os.getenv("GOOGL_HOLDING_SHARES", "179"))
AVG_PRICE = float(os.getenv("GOOGL_AVG_PRICE", "340.5"))
CORE_RATIO = float(os.getenv("GOOGL_CORE_RATIO", "0.70"))

# 시그널 기준 가격 및 기관 수급 필터
BUY_FLOOR_PRICE = float(os.getenv("GOOGL_BUY_FLOOR", "300.0"))
TRIM_TRIGGER_PRICE = float(os.getenv("GOOGL_TRIM_TRIGGER", "410.0"))
RSI_OVERSOLD = float(os.getenv("GOOGL_RSI_OVERSOLD", "32.0"))
CMF_SELL_THRESHOLD = float(os.getenv("GOOGL_CMF_SELL", "-0.05"))
CMF_BUY_THRESHOLD = float(os.getenv("GOOGL_CMF_BUY", "0.10"))
DIST_VOL_MULTIPLIER = float(os.getenv("GOOGL_DIST_VOL_MULT", "1.2"))
DIST_DAYS_5D_THRESHOLD = int(os.getenv("GOOGL_DIST_DAYS_5D", "2"))
HIGH_LOOKBACK_DAYS = int(os.getenv("GOOGL_HIGH_LOOKBACK", "20"))

SEND_ONLY_ON_SIGNAL = os.getenv("SEND_ONLY_ON_SIGNAL", "false").lower() == "true"
FORCE_SEND = os.getenv("FORCE_SEND", "false").lower() == "true"

US_EASTERN = ZoneInfo("America/New_York")
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    )
}


def _fetch_yahoo_daily(ticker: str, range_str: str = "1y") -> pd.DataFrame:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?range={range_str}&interval=1d"
    resp = requests.get(url, headers=HEADERS, timeout=15)
    resp.raise_for_status()
    result = resp.json().get("chart", {}).get("result")
    if not result:
        raise RuntimeError(f"Yahoo Finance에서 {ticker} 데이터를 불러오지 못했습니다.")

    r0 = result[0]
    timestamps = r0.get("timestamp", [])
    quote = r0.get("indicators", {}).get("quote", [{}])[0]

    records = []
    for ts, o, h, l, c, v in zip(
        timestamps,
        quote.get("open", []),
        quote.get("high", []),
        quote.get("low", []),
        quote.get("close", []),
        quote.get("volume", []),
    ):
        if c is None:
            continue
        dt_us = datetime.fromtimestamp(ts, tz=US_EASTERN).strftime("%Y-%m-%d")
        records.append({
            "날짜": pd.to_datetime(dt_us),
            "시가": float(o) if o is not None else float(c),
            "고가": float(h) if h is not None else float(c),
            "저가": float(l) if l is not None else float(c),
            "종가": float(c),
            "거래량": int(v) if v is not None else 0,
        })

    if not records:
        raise RuntimeError(f"{ticker} 유효 시세 데이터가 비어 있습니다.")

    return (
        pd.DataFrame(records)
        .drop_duplicates(subset=["날짜"], keep="last")
        .set_index("날짜")
        .sort_index()
    )


def get_us_market_data(ticker: str) -> pd.DataFrame:
    df = _fetch_yahoo_daily(ticker, "1y")

    # 1) 기본 추세 및 거래량 지표
    df["전일대비율"] = df["종가"].pct_change() * 100.0
    df["MA20"] = df["종가"].rolling(window=20).mean()
    df["MA50"] = df["종가"].rolling(window=50).mean()
    df["VOL_MA20"] = df["거래량"].rolling(window=20).mean()
    df["거래량비율"] = df["거래량"] / df["VOL_MA20"]

    # 2) CMF(20일 Chaikin Money Flow) - 기관 자금 유입/이탈 프록시
    hl_range = (df["고가"] - df["저가"]).replace(0, pd.NA)
    mfm = (((df["종가"] - df["저가"]) - (df["고가"] - df["종가"])) / hl_range).fillna(0.0)
    mfv = mfm * df["거래량"]
    df["CMF20"] = (mfv.rolling(window=20).sum() / df["거래량"].rolling(window=20).sum()).fillna(0.0)

    # 3) RSI(14)
    delta = df["종가"].diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    avg_gain = gain.ewm(alpha=1 / 14, min_periods=14, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / 14, min_periods=14, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, pd.NA)
    df["RSI14"] = (100.0 - (100.0 / (1.0 + rs))).fillna(100.0)

    # 4) 기관성 매도일 / 매집일 (최근 5거래일)
    df["기관성매도일"] = (df["전일대비율"] < 0) & (df["거래량비율"] >= DIST_VOL_MULTIPLIER)
    df["기관성매도_5일"] = df["기관성매도일"].rolling(window=5).sum().fillna(0).astype(int)
    df["기관성매집일"] = (df["전일대비율"] > 0) & (df["거래량비율"] >= DIST_VOL_MULTIPLIER)
    df["기관성매집_5일"] = df["기관성매집일"].rolling(window=5).sum().fillna(0).astype(int)

    # 5) 나스닥100(QQQ) 대비 20일 상대강도 (RS)
    df["RS_QQQ_20D"] = 0.0
    try:
        qqq = _fetch_yahoo_daily(BENCHMARK_TICKER, "3mo")
        googl_ret20 = (df["종가"] / df["종가"].shift(20) - 1.0) * 100.0
        qqq_ret20 = (qqq["종가"] / qqq["종가"].shift(20) - 1.0) * 100.0
        df["RS_QQQ_20D"] = (googl_ret20 - qqq_ret20.reindex(df.index).ffill()).fillna(0.0)
    except Exception as e:
        print(f"[안내] QQQ 상대강도 계산 생략({e})")

    return df


def get_usdkrw_rate() -> float:
    try:
        df_fx = _fetch_yahoo_daily("KRW=X", "5d")
        return float(df_fx["종가"].iloc[-1])
    except Exception as e:
        print(f"[안내] 환율 조회 실패({e}), 기본값 1400원을 사용합니다.")
        return 1400.0


def evaluate_signal(df: pd.DataFrame, fx_rate: float) -> dict:
    latest = df.iloc[-1]
    latest_date = df.index[-1]

    close = float(latest["종가"])
    change_pct = float(latest["전일대비율"]) if pd.notna(latest["전일대비율"]) else 0.0
    ma20 = float(latest["MA20"]) if pd.notna(latest["MA20"]) else close
    ma50 = float(latest["MA50"]) if pd.notna(latest["MA50"]) else close
    ma20_gap_pct = ((close - ma20) / ma20) * 100.0 if ma20 > 0 else 0.0
    ma50_gap_pct = ((close - ma50) / ma50) * 100.0 if ma50 > 0 else 0.0

    cmf20 = float(latest["CMF20"])
    rs_qqq = float(latest["RS_QQQ_20D"])
    rsi14 = float(latest["RSI14"])
    vol_today = int(latest["거래량"])
    vol_ratio = float(latest["거래량비율"]) if pd.notna(latest["거래량비율"]) else 1.0
    dist_5d = int(latest["기관성매도_5일"])
    accum_5d = int(latest["기관성매집_5일"])

    recent_high = float(df["고가"].tail(HIGH_LOOKBACK_DAYS).max())
    high_52w = float(df["고가"].max())
    drawdown_52w = ((close - high_52w) / high_52w) * 100.0 if high_52w > 0 else 0.0
    reached_trim_zone = (close >= TRIM_TRIGGER_PRICE) or (recent_high >= TRIM_TRIGGER_PRICE)

    core_shares = int(round(HOLDING_SHARES * CORE_RATIO))
    tactical_shares = HOLDING_SHARES - core_shares

    # 기관 수급 상태 요약
    if cmf20 >= 0.05 and rs_qqq >= 0:
        inst_status = "기관 매집 우위 (자금 유입 + QQQ 아웃퍼폼)"
    elif cmf20 <= -0.05 and rs_qqq < 0:
        inst_status = "기관 이탈 경계 (자금 유출 + QQQ 언더퍼폼)"
    elif cmf20 >= 0.05:
        inst_status = "기관 저가 매집 흔적 (CMF 양호)"
    elif cmf20 <= -0.05:
        inst_status = "기관 차익실현 압력 (CMF 약세)"
    else:
        inst_status = "기관 수급 중립 (방향성 탐색)"

    signal_code = "HOLD"
    signal_title = "⚪ 관망 구간 (매도 봉인 / 100% 홀딩)"
    action_guide = (
        f"현재가(${close:,.2f})는 중립 구간이며 {inst_status} 상태입니다. "
        "단기 노이즈에 흔들리지 말고 기존 포지션을 유지하세요."
    )
    is_alert_trigger = False

    if (close <= BUY_FLOOR_PRICE) or (rsi14 <= RSI_OVERSOLD and close < ma50):
        signal_code = "BUY"
        signal_title = "🟢 매수 시그널 (저가 분할 적립 구간)"
        reason = (
            f"목표 매수가(${BUY_FLOOR_PRICE:,.0f}) 이하 진입"
            if close <= BUY_FLOOR_PRICE
            else f"RSI({rsi14:.1f}) 과매도 + 50일선 하회"
        )
        action_guide = f"{reason} 조건 충족. CMF({cmf20:+.2f}) 흐름을 보며 2~3회 분할 매수를 검토하세요."
        is_alert_trigger = True

    elif reached_trim_zone and (close < ma20) and (cmf20 <= CMF_SELL_THRESHOLD or dist_5d >= DIST_DAYS_5D_THRESHOLD):
        signal_code = "TRIM_30"
        signal_title = "🔴 30% 축소 시그널 (고점 20일선 이탈 + 기관 자금 유출)"
        action_guide = (
            f"${TRIM_TRIGGER_PRICE:,.0f}+ 도달 후 20일선(${ma20:,.2f}) 이탈과 기관 이탈 신호"
            f"(CMF {cmf20:+.2f} / 5일 기관성 매도일 {dist_5d}회)가 동시 발생했습니다. "
            f"대응 물량 {tactical_shares}주(30%) 분할 매도 검토 (코어 {core_shares}주 유지)."
        )
        is_alert_trigger = True

    elif reached_trim_zone:
        signal_code = "WATCH_HIGH"
        signal_title = "🟠 고점 감시 구간 (목표가 도달 / 기관 수급 추적 중)"
        action_guide = (
            f"고점 감시 구간(${TRIM_TRIGGER_PRICE:,.0f}+)입니다. 아직 20일선 이탈 및 기관 자금 유출 조건은 "
            "미충족이므로 추세를 즐기며 홀딩하세요."
        )

    elif cmf20 >= CMF_BUY_THRESHOLD and rs_qqq > 0:
        signal_code = "INST_ACCUM"
        signal_title = "🟡 기관 매집 강세 (기존 보유자는 홀딩 / 축소분 재진입 참고)"
        action_guide = (
            f"기관 자금 유입(CMF {cmf20:+.2f})과 QQQ 대비 강세({rs_qqq:+.2f}%p)가 동반되고 있습니다. "
            "기존 100% 보유 중이라면 홀딩, 이전에 30% 축소했다면 재진입을 검토할 구간입니다."
        )

    eval_usd = close * HOLDING_SHARES
    cost_usd = AVG_PRICE * HOLDING_SHARES
    profit_usd = eval_usd - cost_usd
    profit_pct = (profit_usd / cost_usd * 100.0) if cost_usd > 0 else 0.0

    return {
        "date": latest_date.strftime("%Y-%m-%d"),
        "close": close,
        "change_pct": change_pct,
        "ma20": ma20,
        "ma50": ma50,
        "ma20_gap_pct": ma20_gap_pct,
        "ma50_gap_pct": ma50_gap_pct,
        "cmf20": cmf20,
        "rs_qqq": rs_qqq,
        "rsi14": rsi14,
        "vol_today": vol_today,
        "vol_ratio": vol_ratio,
        "dist_5d": dist_5d,
        "accum_5d": accum_5d,
        "inst_status": inst_status,
        "high_52w": high_52w,
        "drawdown_52w": drawdown_52w,
        "signal_code": signal_code,
        "signal_title": signal_title,
        "action_guide": action_guide,
        "is_alert_trigger": is_alert_trigger,
        "eval_usd": eval_usd,
        "profit_usd": profit_usd,
        "profit_pct": profit_pct,
        "fx_rate": fx_rate,
        "eval_krw": int(round(eval_usd * fx_rate)),
        "profit_krw": int(round(profit_usd * fx_rate)),
        "core_shares": core_shares,
        "tactical_shares": tactical_shares,
    }


def format_report(res: dict) -> tuple[str, str]:
    subject = f"[GOOGL 기관수급] {res['date']} ${res['close']:,.2f} ({res['change_pct']:+.2f}%) - {res['signal_code']}"

    body = (
        f"🇺🇸 {STOCK_NAME} 기관 수급 리포트 ({res['date']})\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"{res['signal_title']}\n\n"
        f"💡 대응 가이드\n"
        f"{res['action_guide']}\n\n"
        f"🏛️ 미국 기관 수급 프록시\n"
        f"• 종합 판정: {res['inst_status']}\n"
        f"• 20일 자금흐름(CMF): {res['cmf20']:+.3f} (기준: +0.05 매집 / -0.05 이탈)\n"
        f"• 나스닥(QQQ) 대비 20일 상대강도: {res['rs_qqq']:+.2f}%p\n"
        f"• 당일 거래량: {res['vol_today']:,}주 (20일 평균 대비 {res['vol_ratio']:.2f}배)\n"
        f"• 최근 5일 기관성 매도일: {res['dist_5d']}회 / 매집일: {res['accum_5d']}회\n\n"
        f"📈 주가 및 기술적 지표\n"
        f"• 종가: ${res['close']:,.2f} ({res['change_pct']:+.2f}%)\n"
        f"• 20일선: ${res['ma20']:,.2f} ({res['ma20_gap_pct']:+.2f}%) | 50일선: ${res['ma50']:,.2f} ({res['ma50_gap_pct']:+.2f}%)\n"
        f"• RSI(14): {res['rsi14']:.1f} | 52주 고점 대비: {res['drawdown_52w']:+.2f}%\n\n"
        f"💼 내 포지션 ({HOLDING_SHARES}주 / 평단 ${AVG_PRICE:,.2f})\n"
        f"• 평가금액: ${res['eval_usd']:,.2f} (약 {res['eval_krw']:,}원)\n"
        f"• 평가손익: ${res['profit_usd']:+,.2f} ({res['profit_pct']:+.2f}% / 약 {res['profit_krw']:+,}원)\n"
        f"• 적용 환율: {res['fx_rate']:,.1f}원/USD | 코어 {res['core_shares']}주 / 대응 {res['tactical_shares']}주\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"기준: 매수 ≤ ${BUY_FLOOR_PRICE:,.0f} | 축소감시 ≥ ${TRIM_TRIGGER_PRICE:,.0f}"
    )
    return subject, body


def send_telegram(message: str) -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        print("[Telegram] 환경변수 미설정으로 발송을 건너뜁니다.")
        return

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    resp = requests.post(url, json={"chat_id": chat_id, "text": message}, timeout=15)
    resp.raise_for_status()
    print("[Telegram] 알림 발송 완료")


def send_email(subject: str, body: str) -> None:
    sender = os.getenv("EMAIL_SENDER", "").strip()
    password = os.getenv("EMAIL_PASSWORD", "").strip()
    receiver = os.getenv("EMAIL_RECEIVER", "").strip()
    smtp_server = os.getenv("SMTP_SERVER", "smtp.gmail.com").strip()
    smtp_port = int(os.getenv("SMTP_PORT", "587"))

    if not sender or not password or not receiver:
        print("[Email] 환경변수 미설정으로 발송을 건너뜁니다.")
        return

    msg = MIMEMultipart()
    msg["From"] = sender
    msg["To"] = receiver
    msg["Subject"] = subject
    msg.attach(MIMEText(body, "plain", "utf-8"))

    with smtplib.SMTP(smtp_server, smtp_port, timeout=20) as server:
        server.starttls()
        server.login(sender, password)
        server.sendmail(sender, [receiver], msg.as_string())
    print("[Email] 이메일 발송 완료")


def main() -> None:
    today_us_str = datetime.now(US_EASTERN).strftime("%Y-%m-%d")

    df = get_us_market_data(TICKER)
    latest_date_str = df.index[-1].strftime("%Y-%m-%d")

    if (latest_date_str != today_us_str) and (not FORCE_SEND):
        print(f"미국 증시 휴장일이거나 데이터가 아직 갱신되지 않았습니다. (미국 오늘: {today_us_str}, 최신: {latest_date_str})")
        sys.exit(0)

    fx_rate = get_usdkrw_rate()
    res = evaluate_signal(df, fx_rate)
    subject, body = format_report(res)
    print(body)

    if SEND_ONLY_ON_SIGNAL and (not res["is_alert_trigger"]) and (not FORCE_SEND):
        print("SEND_ONLY_ON_SIGNAL=true이며 특이 시그널이 없어 알림을 생략합니다.")
        return

    send_telegram(body)
    send_email(subject, body)


if __name__ == "__main__":
    main()
