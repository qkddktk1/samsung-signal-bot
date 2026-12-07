"""
삼성전자(005930) 외국인 수급 기반 자동 매수/매도 시그널 알림 봇
- 리포트 최상단에 최근 1개월(20거래일) 외국인·기관·개인 추정 평단가 비교표 및 내 평단가 위치 자동 삽입
- 네이버 증권 모바일 JSON API 우선 조회 (실패 시 PC 웹페이지 보조)
- Gmail HTML 표 이메일 + 텔레그램 동시/선택 발송 지원
"""

import os
import re
import sys
import html
import smtplib
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from datetime import datetime, timedelta, timezone
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

import requests
import pandas as pd

# ==========================================
# 1. 사용자 전략 파라미터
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
AVG_COST_LOOKBACK_DAYS = int(os.getenv("AVG_COST_LOOKBACK_DAYS", "20"))  # 최근 1개월(20거래일)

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
    df["대표가"] = (df["고가"] + df["저가"] + df["종가"]) / 3.0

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


def analyze_monthly_avg_prices(df: pd.DataFrame, lookback: int = AVG_COST_LOOKBACK_DAYS) -> dict:
    """최근 1개월(20거래일) 외국인·기관·개인 추정 매수 평단가 및 내 평단가 위치 분석"""
    recent = df.tail(lookback)
    start_date = recent.index[0].strftime("%Y-%m-%d")
    end_date = recent.index[-1].strftime("%Y-%m-%d")

    groups = []
    valid_avgs = {}

    for label in ("외국인", "기관", "개인"):
        net_sum = int(recent[label].sum())
        buy_days = recent[recent[label] > 0]
        total_buy_qty = int(buy_days[label].sum()) if not buy_days.empty else 0

        if total_buy_qty > 0:
            est_avg = int(round((buy_days["대표가"] * buy_days[label]).sum() / total_buy_qty))
            diff_krw = AVG_PRICE - est_avg
            diff_pct = (diff_krw / est_avg) * 100.0
            valid_avgs[label] = est_avg
        else:
            est_avg = None
            diff_krw = None
            diff_pct = None

        groups.append({
            "label": label,
            "net_sum": net_sum,
            "est_avg": est_avg,
            "diff_krw": diff_krw,
            "diff_pct": diff_pct,
        })

    # 내 평단가 상대 위치 및 순위 계산 (평단가가 낮을수록 유리 = 1위)
    ranking_items = [(k, v) for k, v in valid_avgs.items()] + [("나", AVG_PRICE)]
    ranking_items.sort(key=lambda x: x[1])
    my_rank = [idx + 1 for idx, (name, _) in enumerate(ranking_items) if name == "나"][0]
    total_cnt = len(ranking_items)

    if valid_avgs:
        min_label = min(valid_avgs, key=valid_avgs.get)
        max_label = max(valid_avgs, key=valid_avgs.get)
        min_val = valid_avgs[min_label]
        max_val = valid_avgs[max_label]

        if AVG_PRICE < min_val:
            pos_pct = 0.0
            pos_desc = f"모든 수급 주체 1개월 평단가보다 하단 (최저 {min_label} 대비 {AVG_PRICE - min_val:+,}원, 가장 유리)"
        elif AVG_PRICE > max_val:
            pos_pct = 100.0
            pos_desc = f"모든 수급 주체 1개월 평단가보다 상단 (최고 {max_label} 대비 {AVG_PRICE - max_val:+,}원, 가장 높음)"
        elif max_val > min_val:
            pos_pct = ((AVG_PRICE - min_val) / (max_val - min_val)) * 100.0
            pos_desc = f"{min_label}({min_val:,}원)~{max_label}({max_val:,}원) 구간의 하위 {pos_pct:.1f}% 지점"
        else:
            pos_pct = 50.0
            pos_desc = f"수급 주체 1개월 평단가({min_val:,}원)와 동일 수준"
    else:
        min_label, max_label, min_val, max_val, pos_pct = "-", "-", AVG_PRICE, AVG_PRICE, 50.0
        pos_desc = "최근 1개월 순매수 표본 부족으로 비교 불가"

    # 텍스트 게이지 바 생성
    bar_len = 12
    marker_idx = min(bar_len - 1, max(0, int(round((pos_pct / 100.0) * (bar_len - 1)))))
    gauge = "".join("●" if i == marker_idx else "─" for i in range(bar_len))

    return {
        "start_date": start_date,
        "end_date": end_date,
        "lookback": len(recent),
        "groups": groups,
        "my_rank": my_rank,
        "total_cnt": total_cnt,
        "min_label": min_label,
        "max_label": max_label,
        "min_val": min_val,
        "max_val": max_val,
        "pos_pct": pos_pct,
        "pos_desc": pos_desc,
        "gauge": gauge,
        "ranking_text": " < ".join(f"{n}({p:,}원)" for n, p in ranking_items),
    }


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
        action_guide = f"예산 범위 내 분할 매수 개시. {sub}"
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

    monthly_avg = analyze_monthly_avg_prices(df, AVG_COST_LOOKBACK_DAYS)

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
        "monthly_avg": monthly_avg,
    }


def format_report(res: dict) -> tuple[str, str, str]:
    subject = f"[{STOCK_NAME} 시그널] {res['date']} {res['close']:,}원 ({res['change_pct']:+.2f}%) - {res['signal_code']}"
    m = res["monthly_avg"]
    streak_text = (
        f"순매수 {res['consec_buy']}일 연속"
        if res["consec_buy"] > 0
        else f"순매도 {res['consec_sell']}일 연속"
    )

    # 1) 텍스트 표 구성 (텔레그램 / 콘솔 / 일반 텍스트 이메일)
    table_lines = [
        f"📌 최근 1개월({m['lookback']}거래일: {m['start_date']}~{m['end_date']}) 주체별 추정 평단가 비교",
        "┌──────┬──────────────┬────────────┬─────────────────────┐",
        "│ 주체 │ 1개월 누적수급 │ 추정 평단가 │ 내 평단가 대비 격차   │",
        "├──────┼──────────────┼────────────┼─────────────────────┤",
    ]
    for g in m["groups"]:
        avg_str = f"{g['est_avg']:,}원" if g["est_avg"] is not None else "순매수없음"
        diff_str = (
            f"{g['diff_krw']:+,}원 ({g['diff_pct']:+.2f}%)"
            if g["diff_krw"] is not None
            else "-"
        )
        table_lines.append(
            f"│ {g['label']:<3} │ {g['net_sum']:>+11,}주 │ {avg_str:>9} │ {diff_str:<19} │"
        )
    table_lines.extend([
        "├──────┼──────────────┼────────────┼─────────────────────┤",
        f"│ 나   │ {HOLDING_SHARES:>11,}주 │ {AVG_PRICE:>8,}원 │ 기준 (유리 순위 {m['my_rank']}/{m['total_cnt']}위) │",
        "└──────┴──────────────┴────────────┴─────────────────────┘",
        f"📍 내 평단가 위치: {m['pos_desc']}",
        f"   [{m['min_label']} {m['min_val']:,}원] {m['gauge']} [{m['max_label']} {m['max_val']:,}원]",
        f"   낮은 순(유리): {m['ranking_text']}",
    ])
    top_table_text = "\n".join(table_lines)

    body = (
        f"📊 {STOCK_NAME}({TICKER}) 장 마감 수급 리포트 ({res['date']})\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"{top_table_text}\n"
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

    # 2) Gmail용 HTML 표 리포트
    html_rows = ""
    for g in m["groups"]:
        avg_str = f"{g['est_avg']:,}원" if g["est_avg"] is not None else "순매수 없음"
        if g["diff_krw"] is not None:
            color = "#d93025" if g["diff_krw"] > 0 else "#188038"
            diff_str = f"<span style='color:{color};font-weight:bold;'>{g['diff_krw']:+,}원 ({g['diff_pct']:+.2f}%)</span>"
        else:
            diff_str = "-"
        html_rows += (
            f"<tr>"
            f"<td style='padding:8px;border:1px solid #ddd;font-weight:bold;'>{g['label']}</td>"
            f"<td style='padding:8px;border:1px solid #ddd;text-align:right;'>{g['net_sum']:+,}주</td>"
            f"<td style='padding:8px;border:1px solid #ddd;text-align:right;'>{avg_str}</td>"
            f"<td style='padding:8px;border:1px solid #ddd;text-align:right;'>{diff_str}</td>"
            f"</tr>"
        )

    html_rows += (
        f"<tr style='background:#eef4ff;font-weight:bold;'>"
        f"<td style='padding:8px;border:1px solid #ddd;'>나 (보유)</td>"
        f"<td style='padding:8px;border:1px solid #ddd;text-align:right;'>{HOLDING_SHARES:,}주</td>"
        f"<td style='padding:8px;border:1px solid #ddd;text-align:right;'>{AVG_PRICE:,}원</td>"
        f"<td style='padding:8px;border:1px solid #ddd;text-align:right;'>유리 순위 {m['my_rank']} / {m['total_cnt']}위</td>"
        f"</tr>"
    )

    detail_body_html = html.escape(body.split("━━━━━━━━━━━━━━━━━━━━━━\n", 2)[-1]).replace("\n", "<br>")
    html_body = f"""
    <html>
      <body style="font-family: 'Malgun Gothic', Arial, sans-serif; color:#222; line-height:1.6;">
        <h2 style="margin-bottom:4px;">📊 {STOCK_NAME}({TICKER}) 장 마감 수급 리포트 ({res['date']})</h2>
        <p style="margin-top:0;color:#555;font-size:13px;">
          최근 1개월({m['lookback']}거래일: {m['start_date']} ~ {m['end_date']}) 주체별 추정 매수 평단가 대비 내 평단가 위치
        </p>
        <table style="border-collapse:collapse;width:100%;max-width:620px;font-size:14px;margin-bottom:10px;">
          <thead>
            <tr style="background:#f4f6f8;">
              <th style="padding:8px;border:1px solid #ddd;text-align:left;">수급 주체</th>
              <th style="padding:8px;border:1px solid #ddd;text-align:right;">1개월 누적 수급</th>
              <th style="padding:8px;border:1px solid #ddd;text-align:right;">1개월 추정 평단가</th>
              <th style="padding:8px;border:1px solid #ddd;text-align:right;">내 평단가 대비 격차</th>
            </tr>
          </thead>
          <tbody>
            {html_rows}
          </tbody>
        </table>
        <div style="background:#f8f9fa;border-left:4px solid #1a73e8;padding:10px 12px;max-width:596px;margin-bottom:16px;font-size:13px;">
          <strong>📍 내 평단가 위치:</strong> {html.escape(m['pos_desc'])}<br>
          <span style="color:#555;">• 평단가 낮은 순(유리): {html.escape(m['ranking_text'])}</span>
        </div>
        <div style="font-size:14px;max-width:620px;">
          {detail_body_html}
        </div>
      </body>
    </html>
    """
    return subject, body, html_body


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


def send_email(subject: str, body: str, html_body: str = "") -> None:
    sender = os.getenv("EMAIL_SENDER", "").strip()
    password = os.getenv("EMAIL_PASSWORD", "").strip()
    receiver = os.getenv("EMAIL_RECEIVER", "").strip()
    smtp_server = os.getenv("SMTP_SERVER", "smtp.gmail.com").strip()
    smtp_port = int(os.getenv("SMTP_PORT", "587"))

    if not sender or not password or not receiver:
        print("[Email] 환경변수 미설정으로 발송을 건너뜁니다.")
        return

    msg = MIMEMultipart("alternative")
    msg["From"] = sender
    msg["To"] = receiver
    msg["Subject"] = subject
    msg.attach(MIMEText(body, "plain", "utf-8"))
    if html_body:
        msg.attach(MIMEText(html_body, "html", "utf-8"))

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
    subject, body, html_body = format_report(res)
    print(body)

    if SEND_ONLY_ON_SIGNAL and (not res["is_alert_trigger"]) and (not FORCE_SEND):
        print("SEND_ONLY_ON_SIGNAL=true이며 특이 시그널이 없어 알림을 생략합니다.")
        return

    send_telegram(body)
    send_email(subject, body, html_body)


if __name__ == "__main__":
    main()
