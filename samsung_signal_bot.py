"""
삼성전자(005930) 외국인 수급 기반 자동 매수/매도 시그널 알림 봇 (네이버 JSON API 버전)
- 네이버 증권 모바일 JSON API를 통해 종가, 20일 이평선, 외국인/기관 순매수 데이터를 안정적으로 수집
- 텔레그램(Telegram) 및 이메일(Gmail SMTP) 동시/선택 발송 지원
"""

import os
import re
import sys
import smtplib
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from datetime import datetime, timedelta, timezone
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

import requests
import pandas as pd

# ==========================================
# 1. 사용자 전략 파라미터 (필요 시 자유롭게 수정)
# ==========================================
TICKER = "005930"
STOCK_NAME = "삼성전자"

HOLDING_SHARES = int(os.getenv("HOLDING_SHARES", "200"))
AVG_PRICE = int(os.getenv("AVG_PRICE", "208447"))
CORE_RATIO = float(os.getenv("CORE_RATIO", "0.70"))

BUY_FLOOR_PRICE = int(os.getenv("BUY_FLOOR_PRICE", "170000"))
TRIM_TRIGGER_PRICE = int(os.getenv("TRIM_TRIGGER_PRICE", "250000"))
CONSEC_SELL_DAYS = int(os.getenv("CONSEC_SELL_DAYS", "3"))
CUM_SELL_5D_THRESHOLD = int(os.getenv("CUM_SELL_5D", "-10000000"))
REENTRY_BUY_DAYS = int(os.getenv("REENTRY_BUY_DAYS", "3"))
REENTRY_CUM_5D_THRESHOLD = int(os.getenv("REENTRY_CUM_5D", "5000000"))
HIGH_LOOKBACK_DAYS = int(os.getenv("HIGH_LOOKBACK_DAYS", "20"))

SEND_ONLY_ON_SIGNAL = os.getenv("SEND_ONLY_ON_SIGNAL", "false").lower() == "true"
FORCE_SEND = os.getenv("FORCE_SEND", "false").lower() == "true"

KST = timezone(timedelta(hours=9))
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Referer": f"https://m.stock.naver.com/domestic/stock/{TICKER}/total",
    "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
}


class _TableParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_td = False
        self.current_row = []
        self.rows = []
        self._buf = []

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.current_row = []
        elif tag == "td":
            self.in_td = True
            self._buf = []

    def handle_endtag(self, tag):
        if tag == "td" and self.in_td:
            self.in_td = False
            self.current_row.append("".join(self._buf).strip())
        elif tag == "tr" and self.current_row:
            self.rows.append(self.current_row)

    def handle_data(self, data):
        if self.in_td:
            self._buf.append(data)


def _to_int(val) -> int:
    if val is None:
        return 0
    if isinstance(val, (int, float)):
        return int(val)
    cleaned = str(val).replace(",", "").replace("+", "").strip()
    return int(cleaned) if cleaned and cleaned != "-" else 0


def _fetch_investor_flow_json(ticker: str) -> dict:
    """1차 시도: 네이버 증권 모바일 공식 JSON API로 외국인·기관 순매수 조회"""
    url = f"https://m.stock.naver.com/api/stock/{ticker}/trend?pageSize=40&page=1"
    resp = requests.get(url, headers=HEADERS, timeout=15)
    resp.raise_for_status()
    data = resp.json()

    items = data if isinstance(data, list) else data.get("datas", [])
    flow_records = {}
    for item in items:
        bizdate = str(item.get("bizdate", "")).strip()
        if len(bizdate) == 8 and bizdate.isdigit():
            dt = pd.to_datetime(bizdate, format="%Y%m%d")
            frgn = _to_int(item.get("foreignerPureBuyQuant"))
            inst = _to_int(item.get("organPureBuyQuant"))
            flow_records[dt] = (frgn, inst)
    return flow_records


def _fetch_investor_flow_html(ticker: str) -> dict:
    """2차 보조 시도: 네이버 금융 PC 웹페이지 HTML 파싱"""
    pc_headers = dict(HEADERS)
    pc_headers["Referer"] = f"https://finance.naver.com/item/main.naver?code={ticker}"
    flow_records = {}

    for page in (1, 2):
        url = f"https://finance.naver.com/item/frgn.naver?code={ticker}&page={page}"
        resp = requests.get(url, headers=pc_headers, timeout=15)
        resp.raise_for_status()
        resp.encoding = "euc-kr"

        parser = _TableParser()
        parser.feed(resp.text)

        for row in parser.rows:
            if len(row) >= 7:
                m = re.search(r"(\d{4}\.\d{2}\.\d{2})", row[0])
                if m:
                    dt = pd.to_datetime(m.group(1), format="%Y.%m.%d")
                    inst_net = _to_int(row[5])
                    frgn_net = _to_int(row[6])
                    flow_records[dt] = (frgn_net, inst_net)
    return flow_records


def get_market_data(ticker: str) -> pd.DataFrame:
    # 1) 일별 시세 (OHLCV) 수집
    ohlcv_url = f"https://fchart.stock.naver.com/sise.nhn?symbol={ticker}&timeframe=day&count=60&requestType=0"
    resp = requests.get(ohlcv_url, headers=HEADERS, timeout=15)
    resp.raise_for_status()

    root = ET.fromstring(resp.text)
    ohlcv_records = []
    for item in root.findall(".//item"):
        parts = item.attrib.get("data", "").split("|")
        if len(parts) >= 6:
            dt = pd.to_datetime(parts[0], format="%Y%m%d")
            ohlcv_records.append({
                "날짜": dt,
                "시가": int(parts[1]),
                "고가": int(parts[2]),
                "저가": int(parts[3]),
                "종가": int(parts[4]),
                "거래량": int(parts[5]),
            })

    if not ohlcv_records:
        raise RuntimeError("네이버 금융 일별 시세 데이터를 불러오지 못했습니다.")

    df = pd.DataFrame(ohlcv_records).set_index("날짜").sort_index()

    # 2) 외국인·기관 순매수량 수집 (JSON API 우선 -> 실패 시 HTML 보조)
    flow_records = {}
    try:
        flow_records = _fetch_investor_flow_json(ticker)
    except Exception as e:
        print(f"[안내] 모바일 JSON API 조회 실패({e}), PC 웹페이지로 재시도합니다.")

    if not flow_records:
        try:
            flow_records = _fetch_investor_flow_html(ticker)
        except Exception as e:
            print(f"[안내] PC 웹페이지 조회 실패({e})")

    if not flow_records:
        raise RuntimeError("네이버 금융 투자자별 수급 데이터를 불러오지 못했습니다.")

    df["외국인"] = [flow_records.get(dt, (0, 0))[0] for dt in df.index]
    df["기관"] = [flow_records.get(dt, (0, 0))[1] for dt in df.index]
    df["개인"] = -(df["외국인"] + df["기관"])

    df["MA20"] = df["종가"].rolling(window=20).mean()
    df["외국인_5일누적"] = df["외국인"].rolling(window=5).sum()
    df["전일대비율"] = df["종가"].pct_change() * 100.0
    return df


def count_consecutive_days(series: pd.Series, positive: bool) -> int:
    count = 0
    for val in reversed(series.tolist()):
        if positive and val > 0:
            count += 1
        elif (not positive) and val < 0:
            count += 1
        else:
            break
    return count


def evaluate_signal(df: pd.DataFrame) -> dict:
    latest = df.iloc[-1]
    latest_date = df.index[-1]

    close = int(latest["종가"])
    change_pct = float(latest["전일대비율"]) if pd.notna(latest["전일대비율"]) else 0.0
    ma20 = float(latest["MA20"]) if pd.notna(latest["MA20"]) else float(close)
    ma20_gap_pct = ((close - ma20) / ma20) * 100.0 if ma20 > 0 else 0.0

    foreign_1d = int(latest["외국인"])
    inst_1d = int(latest["기관"])
    retail_1d = int(latest["개인"])
    foreign_5d = int(latest["외국인_5일누적"]) if pd.notna(latest["외국인_5일누적"]) else foreign_1d

    consec_sell = count_consecutive_days(df["외국인"], positive=False)
    consec_buy = count_consecutive_days(df["외국인"], positive=True)

    recent_high = int(df["고가"].tail(HIGH_LOOKBACK_DAYS).max())
    reached_trim_zone = (close >= TRIM_TRIGGER_PRICE) or (recent_high >= TRIM_TRIGGER_PRICE)

    signal_code = "HOLD"
    signal_title = "⚪ 관망 구간 (매도 봉인 / 100% 홀딩)"
    action_guide = (
        f"현재가({close:,}원)는 17만~25만 원 중립 구간입니다. "
        "일일 외국인 매도 노이즈에 흔들리지 말고 기존 포지션을 유지하세요."
    )
    is_alert_trigger = False

    if close <= BUY_FLOOR_PRICE:
        signal_code = "BUY"
        signal_title = "🟢 매수 시그널 (17만 원 이하 저가 적립)"
        if foreign_1d > 0:
            sub = "외국인이 순매수로 전환되어 단기 바닥 신호가 동반되었습니다."
        elif len(df) >= 2 and foreign_1d > int(df.iloc[-2]["외국인"]):
            sub = "외국인 매도 강도가 전일 대비 둔화되는 흐름입니다."
        else:
            sub = "외국인 매도세가 이어지고 있으므로 장 마감 부근 분할 집행을 권장합니다."
        action_guide = f"월 300만 원(또는 1월 3,000만 원) 예산 범위 내 분할 매수 개시. {sub}"
        is_alert_trigger = True

    elif reached_trim_zone and (consec_sell >= CONSEC_SELL_DAYS or foreign_5d <= CUM_SELL_5D_THRESHOLD) and (close < ma20):
        trim_shares = int(round(HOLDING_SHARES * (1.0 - CORE_RATIO)))
        core_shares = HOLDING_SHARES - trim_shares
        signal_code = "TRIM_30"
        signal_title = "🔴 30% 축소 시그널 (고점 수급 이탈 + 20일선 이탈)"
        action_guide = (
            f"25만 원 이상 도달 이후 외국인 이탈(연속 {consec_sell}일 매도 / 5일 누적 {foreign_5d:+,}주)과 "
            f"20일선({ma20:,.0f}원) 하향 돌파가 동시 충족되었습니다. "
            f"수급 대응 물량 {trim_shares}주(30%) 분할 매도 검토 (장기 코어 {core_shares}주는 유지)."
        )
        is_alert_trigger = True

    elif reached_trim_zone:
        signal_code = "WATCH_HIGH"
        signal_title = "🟠 고점 감시 구간 (25만 원 이상 도달 / 수급 추적 중)"
        action_guide = (
            f"고점 감시 구간에 진입했습니다. 아직 축소 조건(외국인 {CONSEC_SELL_DAYS}일 연속 매도 또는 "
            f"5일 누적 {CUM_SELL_5D_THRESHOLD:,}주 + 20일선 이탈)은 미충족이므로 추세를 즐기며 홀딩하세요."
        )

    elif consec_buy >= REENTRY_BUY_DAYS or foreign_5d >= REENTRY_CUM_5D_THRESHOLD:
        signal_code = "REENTRY_REF"
        signal_title = "🟡 수급 강세 / 재진입 참고 (기존 보유자는 홀딩)"
        action_guide = (
            f"외국인 수급이 강하게 유입 중입니다(연속 {consec_buy}일 매수 / 5일 누적 {foreign_5d:+,}주). "
            "기존 100% 보유 중이라면 그대로 홀딩, 이전에 30% 축소했다면 재진입을 검토할 구간입니다."
        )

    eval_amount = close * HOLDING_SHARES
    cost_amount = AVG_PRICE * HOLDING_SHARES
    profit_krw = eval_amount - cost_amount
    profit_pct = (profit_krw / cost_amount * 100.0) if cost_amount > 0 else 0.0
    core_shares = int(round(HOLDING_SHARES * CORE_RATIO))
    tactical_shares = HOLDING_SHARES - core_shares

    return {
        "date": latest_date.strftime("%Y-%m-%d"),
        "close": close,
        "change_pct": change_pct,
        "ma20": ma20,
        "ma20_gap_pct": ma20_gap_pct,
        "foreign_1d": foreign_1d,
        "inst_1d": inst_1d,
        "retail_1d": retail_1d,
        "foreign_5d": foreign_5d,
        "consec_sell": consec_sell,
        "consec_buy": consec_buy,
        "recent_high": recent_high,
        "signal_code": signal_code,
        "signal_title": signal_title,
        "action_guide": action_guide,
        "is_alert_trigger": is_alert_trigger,
        "eval_amount": eval_amount,
        "profit_krw": profit_krw,
        "profit_pct": profit_pct,
        "core_shares": core_shares,
        "tactical_shares": tactical_shares,
    }


def format_report(res: dict) -> tuple[str, str]:
    subject = f"[{STOCK_NAME} 시그널] {res['date']} {res['close']:,}원 ({res['change_pct']:+.2f}%) - {res['signal_code']}"
    streak_text = (
        f"순매수 {res['consec_buy']}일 연속"
        if res["consec_buy"] > 0
        else f"순매도 {res['consec_sell']}일 연속"
    )

    body = (
        f"📊 {STOCK_NAME}({TICKER}) 장 마감 수급 리포트 ({res['date']})\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"{res['signal_title']}\n\n"
        f"💡 대응 가이드\n"
        f"{res['action_guide']}\n\n"
        f"📈 주가 및 기술적 지표\n"
        f"• 종가: {res['close']:,}원 ({res['change_pct']:+.2f}%)\n"
        f"• 20일 이평선: {res['ma20']:,.0f}원 (이격도 {res['ma20_gap_pct']:+.2f}%)\n"
        f"• 최근 {HIGH_LOOKBACK_DAYS}일 최고가: {res['recent_high']:,}원\n\n"
        f"🌍 수급 현황 (단위: 주)\n"
        f"• 외국인 당일: {res['foreign_1d']:+,}주\n"
        f"• 외국인 5일 누적: {res['foreign_5d']:+,}주\n"
        f"• 외국인 연속 흐름: {streak_text}\n"
        f"• 기관 당일: {res['inst_1d']:+,}주 / 개인(추정): {res['retail_1d']:+,}주\n\n"
        f"💼 내 포지션 ({HOLDING_SHARES}주 / 평단 {AVG_PRICE:,}원)\n"
        f"• 평가금액: {res['eval_amount']:,}원\n"
        f"• 평가손익: {res['profit_krw']:+,}원 ({res['profit_pct']:+.2f}%)\n"
        f"• 비중 분리: 코어 {res['core_shares']}주(70%) / 수급대응 {res['tactical_shares']}주(30%)\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"기준: 매수 ≤ {BUY_FLOOR_PRICE:,}원 | 축소감시 ≥ {TRIM_TRIGGER_PRICE:,}원"
    )
    return subject, body


def send_telegram(message: str) -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        print("[Telegram] 환경변수 미설정으로 발송을 건너뜁니다.")
        return

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {"chat_id": chat_id, "text": message}
    resp = requests.post(url, json=payload, timeout=15)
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
    now_kst = datetime.now(KST)
    today_str = now_kst.strftime("%Y-%m-%d")

    df = get_market_data(TICKER)
    latest_date_str = df.index[-1].strftime("%Y-%m-%d")

    if (latest_date_str != today_str) and (not FORCE_SEND):
        print(f"오늘은 휴장일이거나 데이터가 아직 갱신되지 않았습니다. (오늘: {today_str}, 최신: {latest_date_str})")
        sys.exit(0)

    res = evaluate_signal(df)
    subject, body = format_report(res)
    print(body)

    if SEND_ONLY_ON_SIGNAL and (not res["is_alert_trigger"]) and (not FORCE_SEND):
        print("SEND_ONLY_ON_SIGNAL=true이며 특이 시그널이 없어 알림을 생략합니다.")
        return

    send_telegram(body)
    send_email(subject, body)


if __name__ == "__main__":
    main()
