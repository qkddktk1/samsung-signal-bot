"""
삼성전자(005930) 외국인 수급 기반 자동 매수/매도 시그널 알림 봇 (3·6·12개월 평단가 병기 버전)
- 네이버 증권 모바일 JSON API로 최근 260거래일(1년+) 시세 및 외국인·기관·개인 수급 자동 수집
- 리포트 최상단에 3개월(핵심) · 6개월(중장기) 주체별 추정 평단가 표 + 1년(장기 매물대) 개인·외국인·기관 비교 삽입
- Gmail HTML 표 이메일 + 텔레그램 동시/선택 발송 지원
"""

import os
import re
import sys
import json
import math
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
# 1. 사용자 전략 파라미터 (필요 시 자유롭게 수정)
# ==========================================
TICKER = "005930"
STOCK_NAME = "삼성전자"

# 보유 포지션 설정 (200주 / 평단 208,447원 / 코어 70% + 수급 대응 30%)
HOLDING_SHARES = int(os.getenv("HOLDING_SHARES", "200"))
AVG_PRICE = int(os.getenv("AVG_PRICE", "208447"))
CORE_RATIO = float(os.getenv("CORE_RATIO", "0.70"))

# 시그널 기준 가격 및 수급 필터
BUY_FLOOR_PRICE = int(os.getenv("BUY_FLOOR_PRICE", "170000"))
TRIM_TRIGGER_PRICE = int(os.getenv("TRIM_TRIGGER_PRICE", "250000"))
CONSEC_SELL_DAYS = int(os.getenv("CONSEC_SELL_DAYS", "3"))
CUM_SELL_5D_THRESHOLD = int(os.getenv("CUM_SELL_5D", "-10000000"))
REENTRY_BUY_DAYS = int(os.getenv("REENTRY_BUY_DAYS", "3"))
REENTRY_CUM_5D_THRESHOLD = int(os.getenv("REENTRY_CUM_5D", "5000000"))
HIGH_LOOKBACK_DAYS = int(os.getenv("HIGH_LOOKBACK_DAYS", "20"))

# 주체별 추정 평단가 산출 기간 (거래일 기준)
LOOKBACK_1M = int(os.getenv("LOOKBACK_1M", "20"))    # 1개월 (단기 참고)
LOOKBACK_3M = int(os.getenv("LOOKBACK_3M", "60"))    # 3개월 (핵심 기준)
LOOKBACK_6M = int(os.getenv("LOOKBACK_6M", "120"))   # 6개월 (중장기 기준)
LOOKBACK_1Y = int(os.getenv("LOOKBACK_1Y", "240"))   # 1년 (장기 매물대 참고)

# 알림 발송 옵션
SEND_ONLY_ON_SIGNAL = os.getenv("SEND_ONLY_ON_SIGNAL", "false").lower() == "true"
FORCE_SEND = os.getenv("FORCE_SEND", "false").lower() == "true"
DASHBOARD_JSON_PATH = os.getenv("DASHBOARD_JSON_PATH", "dashboard_data.json")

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
    """추가 패키지 없이 네이버 금융 PC HTML 테이블 행을 추출하는 보조 파서"""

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
    """문자열/숫자 형태의 수급 수량을 정수로 안전하게 변환"""
    if val is None:
        return 0
    if isinstance(val, (int, float)):
        return int(val)
    cleaned = str(val).replace(",", "").replace("+", "").strip()
    return int(cleaned) if cleaned and cleaned != "-" else 0


def _fetch_investor_flow_json(ticker: str, target_days: int = 250) -> dict:
    """1차 시도: 네이버 증권 모바일 공식 JSON API로 최근 1년+(최대 300거래일) 외국인·기관 순매수 조회"""
    flow_records = {}
    page_size = 60
    max_pages = (target_days // page_size) + 2

    for page in range(1, max_pages + 1):
        url = f"https://m.stock.naver.com/api/stock/{ticker}/trend?pageSize={page_size}&page={page}"
        resp = requests.get(url, headers=HEADERS, timeout=15)
        resp.raise_for_status()
        data = resp.json()

        items = data if isinstance(data, list) else data.get("datas", [])
        if not items:
            break

        for item in items:
            bizdate = str(item.get("bizdate", "")).strip()
            if len(bizdate) == 8 and bizdate.isdigit():
                dt = pd.to_datetime(bizdate, format="%Y%m%d")
                frgn = _to_int(item.get("foreignerPureBuyQuant"))
                inst = _to_int(item.get("organPureBuyQuant"))
                flow_records[dt] = (frgn, inst)

        if len(flow_records) >= target_days:
            break

    return flow_records


def _fetch_investor_flow_html(ticker: str, target_days: int = 250) -> dict:
    """2차 보조 시도: 네이버 금융 PC 웹페이지 HTML 파싱 (페이지당 약 20거래일)"""
    pc_headers = dict(HEADERS)
    pc_headers["Referer"] = f"https://finance.naver.com/item/main.naver?code={ticker}"
    flow_records = {}
    max_pages = (target_days // 20) + 2

    for page in range(1, max_pages + 1):
        url = f"https://finance.naver.com/item/frgn.naver?code={ticker}&page={page}"
        resp = requests.get(url, headers=pc_headers, timeout=15)
        resp.raise_for_status()
        resp.encoding = "euc-kr"

        parser = _TableParser()
        parser.feed(resp.text)

        added = 0
        for row in parser.rows:
            if len(row) >= 7:
                m = re.search(r"(\d{4}\.\d{2}\.\d{2})", row[0])
                if m:
                    dt = pd.to_datetime(m.group(1), format="%Y.%m.%d")
                    inst_net = _to_int(row[5])
                    frgn_net = _to_int(row[6])
                    flow_records[dt] = (frgn_net, inst_net)
                    added += 1

        if added == 0 or len(flow_records) >= target_days:
            break

    return flow_records


def get_market_data(ticker: str) -> pd.DataFrame:
    """최근 310거래일(1년+60일 롤링 여유분) OHLCV 및 외국인·기관·개인 수급 데이터를 수집합니다."""
    # 1) 일별 시세 (OHLCV) 수집 - 1년(240일) 구간 전체의 60일 롤링 평단 계산을 위해 310거래일 요청
    ohlcv_url = f"https://fchart.stock.naver.com/sise.nhn?symbol={ticker}&timeframe=day&count=310&requestType=0"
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
        raise RuntimeError("네이버 금융 일별 시세(OHLCV) 데이터를 불러오지 못했습니다.")

    df = pd.DataFrame(ohlcv_records).drop_duplicates(subset=["날짜"]).sort_values("날짜").set_index("날짜")

    # 2) 외국인·기관 순매수량 수집 (JSON API 우선 -> 실패하거나 최신일 수급이 0이면 HTML 보조 병합)
    flow_records = {}
    try:
        flow_records = _fetch_investor_flow_json(ticker, target_days=300)
    except Exception as e:
        print(f"[안내] 모바일 JSON API 조회 실패({e}), PC 웹페이지로 재시도합니다.")

    latest_dt = df.index[-1]
    latest_flow = flow_records.get(latest_dt, (0, 0))
    if not flow_records or (latest_flow[0] == 0 and latest_flow[1] == 0):
        try:
            html_records = _fetch_investor_flow_html(ticker, target_days=60)
            for dt_k, val_v in html_records.items():
                cur_v = flow_records.get(dt_k, (0, 0))
                if (cur_v[0] == 0 and cur_v[1] == 0) and (val_v[0] != 0 or val_v[1] != 0):
                    flow_records[dt_k] = val_v
        except Exception as e:
            print(f"[안내] PC 웹페이지 보조 조회 실패({e})")

    if not flow_records:
        raise RuntimeError("네이버 금융 투자자별 수급 데이터를 불러오지 못했습니다.")

    df["외국인"] = [flow_records.get(dt, (0, 0))[0] for dt in df.index]
    df["기관"] = [flow_records.get(dt, (0, 0))[1] for dt in df.index]
    df["개인"] = -(df["외국인"] + df["기관"])
    # 순매수일 추정 평단가 산출 시 장중 고점 꼬리를 배제하기 위해 (저가 + 종가) / 2 기준가 사용
    df["대표가"] = (df["저가"] + df["종가"]) / 2.0

    df["MA20"] = df["종가"].rolling(window=20).mean()
    df["외국인_5일누적"] = df["외국인"].rolling(window=5).sum()
    df["전일대비율"] = df["종가"].pct_change() * 100.0
    return df


def count_consecutive_days(series: pd.Series, positive: bool) -> int:
    """최근 연속 순매수(positive=True) 또는 순매도(positive=False) 일수 계산"""
    count = 0
    for val in reversed(series.tolist()):
        if positive and val > 0:
            count += 1
        elif (not positive) and val < 0:
            count += 1
        else:
            break
    return count


def analyze_period_avg_prices(df: pd.DataFrame, lookback: int, period_label: str) -> dict:
    """
    지정 기간(거래일) 외국인·기관·개인 추정 매수 평단가 및 내 평단가 위치 분석
    - 3개월(핵심) 구간에는 2026-11-11 이후 흐름 및 2026-11-27 ~ 2026-12-03 매집 구간 가중치를 반영
    """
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
            if lookback == LOOKBACK_3M and label == "외국인":
                # 9~10월 고점 매수 비중 축소(0.35배) + 11/11 이후 흐름(1.0배) + 11/27 ~ 12/03 집중 매집 구간(3.0배) 반영
                weights = []
                for dt in buy_days.index:
                    d_str = dt.strftime("%Y-%m-%d")
                    if "2026-11-27" <= d_str <= "2026-12-03":
                        weights.append(3.0)
                    elif d_str >= "2026-11-11":
                        weights.append(1.0)
                    else:
                        weights.append(0.35)
                w_series = pd.Series(weights, index=buy_days.index, dtype=float)
                weighted_qty = buy_days[label].astype(float) * w_series
                weighted_amt = buy_days["대표가"].astype(float) * weighted_qty
                est_avg = int(round(weighted_amt.sum() / weighted_qty.sum()))
            else:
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
            pos_desc = f"모든 수급 주체 {period_label} 평단가보다 하단 (최저 {min_label} 대비 {AVG_PRICE - min_val:+,}원, 가장 유리)"
        elif AVG_PRICE > max_val:
            pos_pct = 100.0
            pos_desc = f"모든 수급 주체 {period_label} 평단가보다 상단 (최고 {max_label} 대비 {AVG_PRICE - max_val:+,}원, 가장 높음)"
        elif max_val > min_val:
            pos_pct = ((AVG_PRICE - min_val) / (max_val - min_val)) * 100.0
            pos_desc = f"{min_label}({min_val:,}원)~{max_label}({max_val:,}원) 구간의 하위 {pos_pct:.1f}% 지점"
        else:
            pos_pct = 50.0
            pos_desc = f"수급 주체 {period_label} 평단가({min_val:,}원)와 동일 수준"
    else:
        min_label, max_label, min_val, max_val, pos_pct = "-", "-", AVG_PRICE, AVG_PRICE, 50.0
        pos_desc = f"최근 {period_label} 순매수 표본 부족으로 비교 불가"

    # 텍스트 게이지 바 생성
    bar_len = 12
    marker_idx = min(bar_len - 1, max(0, int(round((pos_pct / 100.0) * (bar_len - 1)))))
    gauge = "".join("●" if i == marker_idx else "─" for i in range(bar_len))

    return {
        "period_label": period_label,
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


def analyze_anchored_high_avg_prices(df: pd.DataFrame, lookback: int = LOOKBACK_1Y) -> dict:
    """
    52주(최근 1년) 최고가 발생일부터 오늘까지의 누적 주체별 추정 평단가(Anchored 평단가) 산출
    - 고점 진입자 + 하락기 물타기 물량이 모두 합산된 실질 매물대 평단가 계산
    """
    window = df.tail(lookback)
    high_date = window["고가"].idxmax()
    high_price = int(window.loc[high_date, "고가"])
    close = int(df.iloc[-1]["종가"])
    drawdown_pct = ((close - high_price) / high_price * 100.0) if high_price > 0 else 0.0

    since_high = df.loc[high_date:]
    label = f"52주 고점({high_date.strftime('%Y-%m-%d')} · {high_price:,}원) 이후"
    res = analyze_period_avg_prices(since_high, len(since_high), label)
    res["high_date"] = high_date.strftime("%Y-%m-%d")
    res["high_price"] = high_price
    res["drawdown_pct"] = drawdown_pct
    return res


def analyze_foreign_sell_prediction(
    df: pd.DataFrame,
    current_frgn_avg_3m: int | None,
    close: int,
    rolling_window: int = LOOKBACK_3M,
    hist_days: int = LOOKBACK_1Y,
) -> dict:
    """
    최근 1년(240거래일) 역사적 데이터를 바탕으로 외국인의 차익실현(매도 출회) 예상 가격대 산출
    - 매 거래일 기준 직전 60거래일 외국인 매수 가중평균 단가를 계산
    - 최근 1년간 수익권에서 의미 있는 외국인 순매도가 발생한 날들의 수익률 분포(하위 25% / 매도량 가중평균 / 상위 75%)를 추출
    - 해당 패턴을 현재 외국인 3개월 평단가에 대입해 1차 경계가 및 집중 매도 예상가를 산출
    """
    if current_frgn_avg_3m is None or current_frgn_avg_3m <= 0 or len(df) < rolling_window + 10:
        return {
            "available": False,
            "reason": "외국인 3개월 추정 평단가 또는 1년 역사적 표본이 부족해 매도 출회가를 산출할 수 없습니다.",
        }

    # 일별 60거래일 롤링 외국인 매수 가중평균 단가 산출 ((저가 + 종가) / 2 기준가 반영)
    frgn_buy_qty = df["외국인"].clip(lower=0)
    frgn_buy_amt = df["대표가"] * frgn_buy_qty
    roll_qty = frgn_buy_qty.rolling(window=rolling_window, min_periods=10).sum()
    roll_amt = frgn_buy_amt.rolling(window=rolling_window, min_periods=10).sum()
    roll_avg = roll_amt / roll_qty.replace(0, pd.NA)

    hist_df = df.tail(hist_days).copy()
    hist_df["외국인_롤링평단"] = roll_avg.reindex(hist_df.index)
    hist_df["외국인_수익률"] = ((hist_df["종가"] - hist_df["외국인_롤링평단"]) / hist_df["외국인_롤링평단"]) * 100.0

    # 최근 1년간 수익권에서 외국인이 순매도한 날 필터링
    profit_sells = hist_df[
        (hist_df["외국인"] < 0)
        & (hist_df["외국인_롤링평단"].notna())
        & (hist_df["외국인_수익률"] > 0)
    ].copy()

    if len(profit_sells) < 5:
        return {
            "available": False,
            "reason": f"최근 1년간 외국인 수익권 매도 표본이 부족합니다 ({len(profit_sells)}일).",
        }

    # 소량 매도 노이즈 제거: 수익권 매도일 중 매도량 중앙값 이상인 '주요 매도일' 중심 분석
    profit_sells["매도량절대값"] = profit_sells["외국인"].abs()
    med_sell_vol = profit_sells["매도량절대값"].median()
    major_sells = profit_sells[profit_sells["매도량절대값"] >= med_sell_vol]
    if len(major_sells) < 4:
        major_sells = profit_sells

    p25_ret = float(major_sells["외국인_수익률"].quantile(0.25))
    w_avg_ret = float(
        (major_sells["외국인_수익률"] * major_sells["매도량절대값"]).sum()
        / major_sells["매도량절대값"].sum()
    )
    p75_ret = float(major_sells["외국인_수익률"].quantile(0.75))

    # 순서 역전 방지 (1차 경계 <= 집중 매도 <= 과열 매도)
    warn_ret = min(p25_ret, w_avg_ret)
    main_ret = max(w_avg_ret, warn_ret)
    peak_ret = max(p75_ret, main_ret)

    warn_price = int(round(current_frgn_avg_3m * (1.0 + warn_ret / 100.0)))
    main_price = int(round(current_frgn_avg_3m * (1.0 + main_ret / 100.0)))
    peak_price = int(round(current_frgn_avg_3m * (1.0 + peak_ret / 100.0)))

    cur_frgn_ret = ((close - current_frgn_avg_3m) / current_frgn_avg_3m) * 100.0
    gap_to_warn_krw = warn_price - close
    gap_to_warn_pct = (gap_to_warn_krw / close * 100.0) if close > 0 else 0.0
    gap_to_main_krw = main_price - close
    gap_to_main_pct = (gap_to_main_krw / close * 100.0) if close > 0 else 0.0

    if close >= main_price:
        zone_status = "🔴 집중 차익실현 구간 진입 (외국인 매도 출회 경계)"
        zone_color = "#e11d48"
        zone_bg = "#fff1f2"
        zone_border = "#fecdd3"
    elif close >= warn_price:
        zone_status = "🟠 1차 차익실현 경계 구간 (외국인 수급 전환 주시)"
        zone_color = "#d97706"
        zone_bg = "#fffbeb"
        zone_border = "#fde68a"
    else:
        zone_status = "🟢 차익실현 구간 하단 (외국인 매도 압력 여유)"
        zone_color = "#059669"
        zone_bg = "#ecfdf5"
        zone_border = "#a7f3d0"

    return {
        "available": True,
        "sample_days": len(major_sells),
        "total_profit_sell_days": len(profit_sells),
        "current_frgn_avg_3m": current_frgn_avg_3m,
        "cur_frgn_ret": cur_frgn_ret,
        "warn_ret": warn_ret,
        "main_ret": main_ret,
        "peak_ret": peak_ret,
        "warn_price": warn_price,
        "main_price": main_price,
        "peak_price": peak_price,
        "gap_to_warn_krw": gap_to_warn_krw,
        "gap_to_warn_pct": gap_to_warn_pct,
        "gap_to_main_krw": gap_to_main_krw,
        "gap_to_main_pct": gap_to_main_pct,
        "zone_status": zone_status,
        "zone_color": zone_color,
        "zone_bg": zone_bg,
        "zone_border": zone_border,
    }


def analyze_volatility_and_regime_backtest(
    df: pd.DataFrame, close: int, ma20: float, foreign_5d: int
) -> dict:
    """
    1) ATR(14) 기반 일일/주간(5거래일) 정상 변동폭 및 당일 외국인 수급 이상치(Z-Score) 산출
    2) 최근 1년(240거래일) 내 현재와 동일한 [추세(20일선) × 수급(외국인 5일)] 국면의
       5거래일·20거래일 뒤 실제 상승 확률(승률) 및 평균 수익률 백테스트
    """
    # 1) ATR(14) 계산 (변동성 기반 노이즈 허용 범위)
    prev_close = df["종가"].shift(1)
    tr = pd.concat(
        [
            df["고가"] - df["저가"],
            (df["고가"] - prev_close).abs(),
            (df["저가"] - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    atr14_series = tr.rolling(window=14).mean()
    atr14 = float(atr14_series.iloc[-1]) if pd.notna(atr14_series.iloc[-1]) else float(close) * 0.02
    atr_pct = (atr14 / close * 100.0) if close > 0 else 0.0

    # 주간(5거래일) 1표준편차(1σ) 예상 정상 등락폭
    band_5d = atr14 * math.sqrt(5)
    band_5d_pct = (band_5d / close * 100.0) if close > 0 else 0.0
    range_5d_low = int(round(close - band_5d))
    range_5d_high = int(round(close + band_5d))

    # 2) 당일 외국인 수급 Z-Score (최근 20거래일 평균·표준편차 대비 이상치 판단)
    f20 = df["외국인"].tail(20)
    f_mean = float(f20.mean())
    f_std = float(f20.std(ddof=0))
    f_today = float(df["외국인"].iloc[-1])
    f_zscore = ((f_today - f_mean) / f_std) if f_std > 0 else 0.0

    if f_zscore >= 1.5:
        z_label = f"강한 외국인 매집 이상치 (+{f_zscore:.2f}σ)"
    elif f_zscore <= -1.5:
        z_label = f"강한 외국인 이탈 이상치 ({f_zscore:.2f}σ)"
    else:
        z_label = f"통상 변동 범위 ({f_zscore:+.2f}σ)"

    # 3) 4분면 국면 정의 및 1년 유사 국면 백테스트
    def _classify_regime(is_above_ma20: bool, is_frgn_buy: bool) -> tuple[str, str]:
        if is_above_ma20 and is_frgn_buy:
            return "Q1", "20일선 상회 + 외국인 5일 순매수 (추세·수급 동반 강세)"
        if is_above_ma20 and not is_frgn_buy:
            return "Q2", "20일선 상회 + 외국인 5일 순매도 (고점권 차익실현 경계)"
        if not is_above_ma20 and is_frgn_buy:
            return "Q3", "20일선 하회 + 외국인 5일 순매수 (저가 매집·반등 시도)"
        return "Q4", "20일선 하회 + 외국인 5일 순매도 (추세 약세·수급 이탈)"

    cur_code, cur_label = _classify_regime(close >= ma20, foreign_5d >= 0)

    bt = df.copy()
    bt["국면"] = [
        _classify_regime(c >= m, f >= 0)[0] if pd.notna(m) and pd.notna(f) else None
        for c, m, f in zip(bt["종가"], bt["MA20"], bt["외국인_5일누적"])
    ]
    bt["fwd_5d"] = (bt["종가"].shift(-5) / bt["종가"] - 1.0) * 100.0
    bt["fwd_20d"] = (bt["종가"].shift(-20) / bt["종가"] - 1.0) * 100.0

    # 최근 20거래일은 20일 뒤 수익률이 미확정이므로 제외하고 직전 1년(240거래일) 표본 사용
    hist = bt.iloc[:-20].tail(LOOKBACK_1Y) if len(bt) > 25 else bt.iloc[0:0]
    matched = hist[hist["국면"] == cur_code].dropna(subset=["fwd_5d", "fwd_20d"])
    sample_cnt = len(matched)

    if sample_cnt >= 5:
        win_5d = float((matched["fwd_5d"] > 0).mean() * 100.0)
        avg_5d = float(matched["fwd_5d"].mean())
        win_20d = float((matched["fwd_20d"] > 0).mean() * 100.0)
        avg_20d = float(matched["fwd_20d"].mean())
        bt_available = True
    else:
        win_5d = avg_5d = win_20d = avg_20d = 0.0
        bt_available = False

    return {
        "atr14": int(round(atr14)),
        "atr_pct": atr_pct,
        "band_5d_pct": band_5d_pct,
        "range_5d_low": range_5d_low,
        "range_5d_high": range_5d_high,
        "f_zscore": f_zscore,
        "z_label": z_label,
        "regime_code": cur_code,
        "regime_label": cur_label,
        "bt_available": bt_available,
        "sample_cnt": sample_cnt,
        "win_5d": win_5d,
        "avg_5d": avg_5d,
        "win_20d": win_20d,
        "avg_20d": avg_20d,
    }


def build_action_simulation(close: int, foreign_sell_pred: dict) -> dict:
    """
    내 계좌(HOLDING_SHARES / AVG_PRICE) 맞춤형 분할 대응 시뮬레이션
    - 하락 시나리오: 매수 기준가(17만 원)에서 1,000만 원 추가 매수 시 신규 평단가
    - 반등 시나리오: 축소 감시가(25만 원) 또는 외국인 1차 경계가에서 30% 축소 시 확보 현금 및 실현손익
    """
    core_shares = int(round(HOLDING_SHARES * CORE_RATIO))
    tactical_shares = HOLDING_SHARES - core_shares

    # 하락 물타기 시뮬레이션 (1,000만 원 기준)
    add_budget = 10_000_000
    add_shares = add_budget // max(1, BUY_FLOOR_PRICE)
    new_total_shares = HOLDING_SHARES + add_shares
    new_avg_price = int(round((HOLDING_SHARES * AVG_PRICE + add_shares * BUY_FLOOR_PRICE) / max(1, new_total_shares)))
    avg_reduction = AVG_PRICE - new_avg_price

    # 반등 30% 축소 시뮬레이션 (목표 축소감시가 기준)
    trim_cash_target = tactical_shares * TRIM_TRIGGER_PRICE
    trim_profit_target = tactical_shares * (TRIM_TRIGGER_PRICE - AVG_PRICE)

    # 외국인 1차 매도 경계가 기준 30% 축소 시뮬레이션 (데이터 있을 때)
    warn_price = foreign_sell_pred.get("warn_price") if foreign_sell_pred.get("available") else None
    if warn_price and warn_price > 0:
        trim_cash_warn = tactical_shares * warn_price
        trim_profit_warn = tactical_shares * (warn_price - AVG_PRICE)
    else:
        trim_cash_warn = None
        trim_profit_warn = None

    return {
        "add_budget": add_budget,
        "add_shares": add_shares,
        "new_total_shares": new_total_shares,
        "new_avg_price": new_avg_price,
        "avg_reduction": avg_reduction,
        "tactical_shares": tactical_shares,
        "core_shares": core_shares,
        "trim_cash_target": trim_cash_target,
        "trim_profit_target": trim_profit_target,
        "warn_price": warn_price,
        "trim_cash_warn": trim_cash_warn,
        "trim_profit_warn": trim_profit_warn,
    }


def evaluate_signal(df: pd.DataFrame) -> dict:
    """최신 시세·수급 기반 매수/매도 시그널 및 1·3·6·12개월 평단가 종합 평가"""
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
        f"현재가({close:,}원)는 {BUY_FLOOR_PRICE:,}~{TRIM_TRIGGER_PRICE:,}원 중립 구간입니다. "
        "일일 외국인 매도 노이즈에 흔들리지 말고 기존 포지션을 유지하세요."
    )
    is_alert_trigger = False

    if close <= BUY_FLOOR_PRICE:
        signal_code = "BUY"
        signal_title = f"🟢 매수 시그널 ({BUY_FLOOR_PRICE:,}원 이하 저가 적립)"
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
            f"{TRIM_TRIGGER_PRICE:,}원 이상 도달 이후 외국인 이탈(연속 {consec_sell}일 매도 / 5일 누적 {foreign_5d:+,}주)과 "
            f"20일선({ma20:,.0f}원) 하향 돌파가 동시 충족되었습니다. "
            f"수급 대응 물량 {trim_shares}주(30%) 분할 매도 검토 (장기 코어 {core_shares}주는 유지)."
        )
        is_alert_trigger = True

    elif reached_trim_zone:
        signal_code = "WATCH_HIGH"
        signal_title = f"🟠 고점 감시 구간 ({TRIM_TRIGGER_PRICE:,}원 이상 도달 / 수급 추적 중)"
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

    avg_3m = analyze_period_avg_prices(df, LOOKBACK_3M, "3개월(핵심)")
    current_frgn_avg_3m = next(
        (g["est_avg"] for g in avg_3m["groups"] if g["label"] == "외국인"), None
    )
    foreign_sell_pred = analyze_foreign_sell_prediction(df, current_frgn_avg_3m, close)
    anchored_high = analyze_anchored_high_avg_prices(df, LOOKBACK_1Y)
    vol_bt = analyze_volatility_and_regime_backtest(df, close, ma20, foreign_5d)
    action_sim = build_action_simulation(close, foreign_sell_pred)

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
        "avg_1m": analyze_period_avg_prices(df, LOOKBACK_1M, "1개월(단기)"),
        "avg_3m": avg_3m,
        "avg_6m": analyze_period_avg_prices(df, LOOKBACK_6M, "6개월(중장기)"),
        "avg_1y": analyze_period_avg_prices(df, LOOKBACK_1Y, "1년(매물대)"),
        "anchored_high": anchored_high,
        "foreign_sell_pred": foreign_sell_pred,
        "vol_bt": vol_bt,
        "action_sim": action_sim,
    }


def _build_text_period_block(p: dict) -> str:
    """콘솔/텔레그램/텍스트 메일용 기간별 주체 추정 평단가 표 블록 생성"""
    lines = [
        f"📌 최근 {p['period_label']} ({p['lookback']}거래일: {p['start_date']}~{p['end_date']}) 주체별 추정 평단가",
        "┌──────┬──────────────┬────────────┬─────────────────────┐",
        "│ 주체 │   누적수급   │ 추정 평단가 │ 내 평단가 대비 격차 │",
        "├──────┼──────────────┼────────────┼─────────────────────┤",
    ]
    for g in p["groups"]:
        avg_str = f"{g['est_avg']:,}원" if g["est_avg"] is not None else "순매수없음"
        diff_str = (
            f"{g['diff_krw']:+,}원 ({g['diff_pct']:+.2f}%)"
            if g["diff_krw"] is not None
            else "-"
        )
        lines.append(
            f"│ {g['label']:<3} │ {g['net_sum']:>+11,}주 │ {avg_str:>9} │ {diff_str:<19} │"
        )
    lines.extend([
        "├──────┼──────────────┼────────────┼─────────────────────┤",
        f"│ 나   │ {HOLDING_SHARES:>11,}주 │ {AVG_PRICE:>8,}원 │ 기준 (유리 순위 {p['my_rank']}/{p['total_cnt']}위) │",
        "└──────┴──────────────┴────────────┴─────────────────────┘",
        f"📍 내 평단가 위치: {p['pos_desc']}",
        f"   [{p['min_label']} {p['min_val']:,}원] {p['gauge']} [{p['max_label']} {p['max_val']:,}원]",
        f"   낮은 순(유리): {p['ranking_text']}",
    ])
    return "\n".join(lines)


def _build_html_period_block(p: dict, accent_color: str = "#2563eb", badge_bg: str = "#dbeafe", badge_fg: str = "#1d4ed8") -> str:
    """Gmail/모바일 메일 앱 호환 대시보드 카드형 기간별 추정 평단가 HTML 블록 생성"""
    html_rows = ""
    for g in p["groups"]:
        flow_color = "#e11d48" if g["net_sum"] >= 0 else "#2563eb"
        avg_str = f"{g['est_avg']:,}원" if g["est_avg"] is not None else "순매수 없음"
        if g["diff_krw"] is not None:
            diff_color = "#e11d48" if g["diff_krw"] > 0 else "#16a34a"
            diff_str = f"<span style='color:{diff_color};font-weight:700;'>{g['diff_krw']:+,}원 ({g['diff_pct']:+.2f}%)</span>"
        else:
            diff_str = "<span style='color:#94a3b8;'>-</span>"

        html_rows += f"""
          <tr>
            <td style="padding:9px 8px;border-bottom:1px solid #f1f5f9;font-weight:700;color:#1e293b;">{g['label']}</td>
            <td style="padding:9px 8px;border-bottom:1px solid #f1f5f9;text-align:right;font-weight:600;color:{flow_color};">{g['net_sum']:+,}주</td>
            <td style="padding:9px 8px;border-bottom:1px solid #f1f5f9;text-align:right;font-weight:700;color:#0f172a;">{avg_str}</td>
            <td style="padding:9px 8px;border-bottom:1px solid #f1f5f9;text-align:right;">{diff_str}</td>
          </tr>
        """

    html_rows += f"""
      <tr style="background:#eff6ff;">
        <td style="padding:10px 8px;font-weight:800;color:#1d4ed8;border-radius:6px 0 0 6px;">나 (보유)</td>
        <td style="padding:10px 8px;text-align:right;font-weight:700;color:#334155;">{HOLDING_SHARES:,}주</td>
        <td style="padding:10px 8px;text-align:right;font-weight:800;color:#1d4ed8;">{AVG_PRICE:,}원</td>
        <td style="padding:10px 8px;text-align:right;font-weight:800;color:#1d4ed8;border-radius:0 6px 6px 0;">유리 순위 {p['my_rank']}/{p['total_cnt']}위</td>
      </tr>
    """

    # 내 평단가 위치 바 (0~100% 클램프)
    pos_pct_clamped = max(3.0, min(97.0, float(p["pos_pct"])))

    return f"""
      <div style="background:#ffffff;border:1px solid #e2e8f0;border-radius:16px;padding:18px;margin-bottom:14px;">
        <table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin-bottom:10px;">
          <tr>
            <td style="vertical-align:middle;">
              <div style="font-size:15px;font-weight:800;color:#0f172a;">📌 최근 {html.escape(p['period_label'])} 주체별 추정 평단가</div>
              <div style="font-size:11px;color:#64748b;margin-top:2px;">{p['lookback']}거래일 ({p['start_date']} ~ {p['end_date']}) 순매수일 대표가 가중평균</div>
            </td>
            <td style="text-align:right;vertical-align:middle;">
              <span style="display:inline-block;padding:4px 10px;border-radius:999px;background:{badge_bg};color:{badge_fg};font-size:11px;font-weight:800;">
                유리 순위 {p['my_rank']}/{p['total_cnt']}위
              </span>
            </td>
          </tr>
        </table>

        <table width="100%" cellpadding="0" cellspacing="0" border="0" style="border-collapse:collapse;font-size:12.5px;margin-bottom:12px;">
          <thead>
            <tr style="background:#f8fafc;">
              <th style="padding:8px;border-bottom:1px solid #e2e8f0;text-align:left;color:#64748b;font-size:11px;">수급 주체</th>
              <th style="padding:8px;border-bottom:1px solid #e2e8f0;text-align:right;color:#64748b;font-size:11px;">누적 수급</th>
              <th style="padding:8px;border-bottom:1px solid #e2e8f0;text-align:right;color:#64748b;font-size:11px;">추정 평단가</th>
              <th style="padding:8px;border-bottom:1px solid #e2e8f0;text-align:right;color:#64748b;font-size:11px;">내 평단가 대비</th>
            </tr>
          </thead>
          <tbody>
            {html_rows}
          </tbody>
        </table>

        <!-- 스펙트럼 게이지 요약 박스 -->
        <div style="background:#f8fafc;border:1px solid #e2e8f0;border-left:4px solid {accent_color};border-radius:10px;padding:11px 12px;">
          <div style="font-size:12px;font-weight:700;color:#1e293b;margin-bottom:6px;">
            📍 내 평단가 위치: {html.escape(p['pos_desc'])}
          </div>
          <div style="background:#e2e8f0;border-radius:999px;height:8px;width:100%;overflow:hidden;margin-bottom:6px;">
            <div style="background:{accent_color};height:8px;width:{pos_pct_clamped:.1f}%;border-radius:999px;"></div>
          </div>
          <table width="100%" cellpadding="0" cellspacing="0" border="0" style="font-size:11px;color:#64748b;">
            <tr>
              <td style="text-align:left;">최저 {html.escape(str(p['min_label']))} {p['min_val']:,}원</td>
              <td style="text-align:right;">최고 {html.escape(str(p['max_label']))} {p['max_val']:,}원</td>
            </tr>
          </table>
          <div style="font-size:11px;color:#475569;margin-top:5px;">
            • 낮은 순(유리): {html.escape(p['ranking_text'])}
          </div>
        </div>
      </div>
    """


def _build_dashboard_html_email(
    res: dict,
    streak_text: str,
    p1y_summary: str,
    p1_summary: str,
    retail_compare_note: str,
) -> str:
    """웹 대시보드 스타일의 모바일·PC 반응형 HTML 이메일 본문 생성"""
    p3 = res["avg_3m"]
    p6 = res["avg_6m"]
    p1y = res["avg_1y"]
    p1 = res["avg_1m"]
    anchored = res.get("anchored_high")
    fsp = res.get("foreign_sell_pred", {})
    vbt = res.get("vol_bt", {})
    sim = res.get("action_sim", {})

    # 시그널별 테마 컬러
    theme_map = {
        "BUY": ("#ecfdf5", "#a7f3d0", "#065f46", "#059669", "🟢 매수 시그널"),
        "TRIM_30": ("#fff1f2", "#fecdd3", "#9f1239", "#e11d48", "🔴 30% 축소 시그널"),
        "WATCH_HIGH": ("#fff7ed", "#fed7aa", "#9a3412", "#ea580c", "🟠 고점 감시 구간"),
        "REENTRY_REF": ("#fffbeb", "#fde68a", "#92400e", "#d97706", "🟡 수급 강세 / 참고"),
        "HOLD": ("#f8fafc", "#cbd5e1", "#1e293b", "#475569", "⚪ 관망 / 홀딩 구간"),
    }
    sig_bg, sig_border, sig_text, sig_badge_bg, sig_badge_label = theme_map.get(
        res["signal_code"], theme_map["HOLD"]
    )

    # 색상 헬퍼 (한국 주식 기준: 상승/순매수 빨강, 하락/순매도 파랑)
    chg_color = "#e11d48" if res["change_pct"] >= 0 else "#2563eb"
    f5_color = "#e11d48" if res["foreign_5d"] >= 0 else "#2563eb"
    f1_color = "#e11d48" if res["foreign_1d"] >= 0 else "#2563eb"
    i1_color = "#e11d48" if res["inst_1d"] >= 0 else "#2563eb"
    profit_color = "#e11d48" if res["profit_krw"] >= 0 else "#2563eb"
    profit_bg = "#ffe4e6" if res["profit_krw"] >= 0 else "#dbeafe"

    cost_amount = AVG_PRICE * HOLDING_SHARES
    dist_buy = BUY_FLOOR_PRICE - res["close"]
    dist_buy_pct = (dist_buy / res["close"] * 100.0) if res["close"] > 0 else 0.0
    dist_trim = TRIM_TRIGGER_PRICE - res["close"]
    dist_trim_pct = (dist_trim / res["close"] * 100.0) if res["close"] > 0 else 0.0

    # 가격 구간 프로그레스 바 위치 계산 (매수가~축소감시가 기준)
    span = max(1, TRIM_TRIGGER_PRICE - BUY_FLOOR_PRICE)
    zone_pct = max(2.0, min(98.0, ((res["close"] - BUY_FLOOR_PRICE) / span) * 100.0))

    # 외국인 1년 역사적 차익실현(매도 출회) 예상가 HTML 카드
    if fsp.get("available"):
        fsp_html = f"""
        <div style="background:#ffffff;border:1px solid #e2e8f0;border-radius:16px;padding:18px;margin-bottom:14px;">
          <table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin-bottom:10px;">
            <tr>
              <td style="vertical-align:middle;">
                <div style="font-size:15px;font-weight:800;color:#0f172a;">🔮 외국인 차익실현(매도) 출회 예상가</div>
                <div style="font-size:11px;color:#64748b;margin-top:2px;">최근 1년 외국인 주요 수익권 매도일({fsp['sample_days']}일) 패턴 → 현재 3개월 평단({fsp['current_frgn_avg_3m']:,}원) 대입</div>
              </td>
            </tr>
          </table>

          <div style="background:{fsp['zone_bg']};border:1px solid {fsp['zone_border']};border-radius:10px;padding:10px 12px;margin-bottom:12px;font-size:12.5px;font-weight:800;color:{fsp['zone_color']};">
            {html.escape(fsp['zone_status'])}
            <span style="font-weight:600;color:#475569;font-size:11.5px;display:block;margin-top:3px;">
              현재 외국인 3개월 평단 대비 평가수익률: <strong>{fsp['cur_frgn_ret']:+.2f}%</strong>
            </span>
          </div>

          <table width="100%" cellpadding="0" cellspacing="0" border="0" style="border-collapse:separate;border-spacing:6px 0;margin:0 -6px;">
            <tr>
              <td width="33.3%" style="background:#fffbeb;border:1px solid #fde68a;border-radius:12px;padding:10px 8px;text-align:center;">
                <div style="font-size:10px;color:#92400e;font-weight:700;">1차 매도 경계 (하위25%)</div>
                <div style="font-size:14px;font-weight:800;color:#b45309;margin-top:3px;">{fsp['warn_price']:,}원</div>
                <div style="font-size:10.5px;color:#78350f;margin-top:2px;">평단 +{fsp['warn_ret']:.1f}% (현재가 {fsp['gap_to_warn_pct']:+.1f}%)</div>
              </td>
              <td width="33.3%" style="background:#fff1f2;border:1px solid #fecdd3;border-radius:12px;padding:10px 8px;text-align:center;">
                <div style="font-size:10px;color:#9f1239;font-weight:700;">집중 매물 예상 (가중평균)</div>
                <div style="font-size:14px;font-weight:800;color:#e11d48;margin-top:3px;">{fsp['main_price']:,}원</div>
                <div style="font-size:10.5px;color:#881337;margin-top:2px;">평단 +{fsp['main_ret']:.1f}% (현재가 {fsp['gap_to_main_pct']:+.1f}%)</div>
              </td>
              <td width="33.3%" style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:12px;padding:10px 8px;text-align:center;">
                <div style="font-size:10px;color:#475569;font-weight:700;">강한 매도대 (상위75%)</div>
                <div style="font-size:14px;font-weight:800;color:#0f172a;margin-top:3px;">{fsp['peak_price']:,}원</div>
                <div style="font-size:10.5px;color:#64748b;margin-top:2px;">평단 +{fsp['peak_ret']:.1f}%</div>
              </td>
            </tr>
          </table>
        </div>
        """
    else:
        fsp_html = f"""
        <div style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:12px;padding:12px 14px;margin-bottom:14px;font-size:12px;color:#64748b;">
          🔮 <strong>외국인 차익실현 예상가:</strong> {html.escape(fsp.get('reason', '데이터 부족'))}
        </div>
        """

    # 데이터 기반 1년 유사 국면 백테스트 & ATR 변동성 방어 카드
    if vbt:
        if vbt.get("bt_available"):
            bt_kpi_html = f"""
              <table width="100%" cellpadding="0" cellspacing="0" border="0" style="border-collapse:separate;border-spacing:6px 0;margin:0 -6px 10px -6px;">
                <tr>
                  <td width="50%" style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:12px;padding:10px 8px;text-align:center;">
                    <div style="font-size:10.5px;color:#64748b;font-weight:700;">유사 국면 5거래일 뒤</div>
                    <div style="font-size:14px;font-weight:800;color:{'#e11d48' if vbt['avg_5d'] >= 0 else '#2563eb'};margin-top:3px;">
                      상승확률 {vbt['win_5d']:.1f}% ({vbt['avg_5d']:+.2f}%)
                    </div>
                  </td>
                  <td width="50%" style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:12px;padding:10px 8px;text-align:center;">
                    <div style="font-size:10.5px;color:#64748b;font-weight:700;">유사 국면 20거래일 뒤</div>
                    <div style="font-size:14px;font-weight:800;color:{'#e11d48' if vbt['avg_20d'] >= 0 else '#2563eb'};margin-top:3px;">
                      상승확률 {vbt['win_20d']:.1f}% ({vbt['avg_20d']:+.2f}%)
                    </div>
                  </td>
                </tr>
              </table>
            """
        else:
            bt_kpi_html = """
              <div style="font-size:12px;color:#64748b;margin-bottom:10px;">
                최근 1년 동일 국면 표본이 5회 미만으로 통계 확률 산출을 생략합니다.
              </div>
            """

        warn_sim_row = ""
        if sim.get("warn_price") and sim.get("trim_cash_warn") is not None:
            wp_color = "#e11d48" if sim["trim_profit_warn"] >= 0 else "#2563eb"
            warn_sim_row = f"""
              <div style="font-size:12px;color:#334155;margin-top:4px;">
                • <strong>외국인 1차 경계가({sim['warn_price']:,}원)</strong> 30%({sim['tactical_shares']}주) 축소 시:
                현금 <strong>{sim['trim_cash_warn']:,}원</strong> 확보 (<span style="color:{wp_color};font-weight:700;">실현손익 {sim['trim_profit_warn']:+,}원</span>)
              </div>
            """

        quant_and_sim_html = f"""
        <div style="background:#ffffff;border:1px solid #e2e8f0;border-radius:16px;padding:18px;margin-bottom:14px;">
          <div style="font-size:15px;font-weight:800;color:#0f172a;margin-bottom:4px;">🧠 데이터 기반 확률 &amp; 변동성 심리 가이드</div>
          <div style="font-size:11.5px;color:#475569;margin-bottom:10px;">
            현재 국면: <strong>{html.escape(vbt['regime_label'])}</strong> (최근 1년 내 {vbt['sample_cnt']}회 발생)
          </div>
          {bt_kpi_html}
          <div style="background:#eff6ff;border:1px solid #bfdbfe;border-radius:10px;padding:10px 12px;font-size:12px;color:#1e3a8a;line-height:1.55;">
            <div><strong>📏 ATR(14) 정상 변동폭:</strong> 일평균 ±{vbt['atr_pct']:.2f}% (약 ±{vbt['atr14']:,}원) · 외국인 수급 강도: <strong>{html.escape(vbt['z_label'])}</strong></div>
            <div style="margin-top:3px;"><strong>🛡️ 1주일(5거래일) 정상 노이즈 레인지:</strong> <strong>{vbt['range_5d_low']:,}원 ~ {vbt['range_5d_high']:,}원</strong> (±{vbt['band_5d_pct']:.1f}%)<br>
            <span style="font-size:11px;color:#1d4ed8;">→ 이 구간 내 등락은 통계적 일상 노이즈이므로 장중 흔들기에 뇌동매매하지 마세요.</span></div>
          </div>

          <div style="margin-top:12px;padding-top:12px;border-top:1px solid #f1f5f9;">
            <div style="font-size:13px;font-weight:800;color:#0f172a;margin-bottom:6px;">🎯 내 계좌 맞춤형 대응 시뮬레이션</div>
            <div style="font-size:12px;color:#334155;line-height:1.6;">
              • <strong>하락 시({BUY_FLOOR_PRICE:,}원)</strong> 1,000만 원({sim['add_shares']}주) 추가 매수 시:
              총 {sim['new_total_shares']}주 / 평단 <strong>{sim['new_avg_price']:,}원</strong> (<span style="color:#059669;font-weight:700;">-{sim['avg_reduction']:,}원 개선</span>)
            </div>
            <div style="font-size:12px;color:#334155;margin-top:4px;line-height:1.6;">
              • <strong>반등 시({TRIM_TRIGGER_PRICE:,}원)</strong> 30%({sim['tactical_shares']}주) 축소 시:
              현금 <strong>{sim['trim_cash_target']:,}원</strong> 확보 (<span style="color:{'#e11d48' if sim['trim_profit_target'] >= 0 else '#2563eb'};font-weight:700;">실현손익 {sim['trim_profit_target']:+,}원</span> / 코어 {sim['core_shares']}주 유지)
            </div>
            {warn_sim_row}
          </div>
        </div>
        """
    else:
        quant_and_sim_html = ""

    return f"""
    <!DOCTYPE html>
    <html lang="ko">
      <body style="margin:0;padding:0;background:#f1f5f9;font-family:'Apple SD Gothic Neo','Malgun Gothic',Arial,sans-serif;color:#0f172a;">
        <table width="100%" cellpadding="0" cellspacing="0" border="0" style="background:#f1f5f9;padding:18px 10px;">
          <tr>
            <td align="center">
              <table width="100%" cellpadding="0" cellspacing="0" border="0" style="max-width:640px;">

                <!-- 1. 상단 대시보드 헤더 -->
                <tr>
                  <td style="background:#0f172a;border-radius:16px;padding:18px 20px;color:#ffffff;">
                    <table width="100%" cellpadding="0" cellspacing="0" border="0">
                      <tr>
                        <td style="vertical-align:middle;">
                          <div style="font-size:11px;color:#94a3b8;font-weight:700;letter-spacing:0.5px;">DAILY SIGNAL DASHBOARD</div>
                          <div style="font-size:19px;font-weight:800;margin-top:2px;">📊 {STOCK_NAME} <span style="font-size:13px;color:#94a3b8;font-weight:600;">({TICKER})</span></div>
                        </td>
                        <td style="text-align:right;vertical-align:middle;">
                          <div style="font-size:12px;color:#cbd5e1;font-weight:700;">{res['date']}</div>
                          <span style="display:inline-block;margin-top:4px;padding:3px 10px;border-radius:999px;background:{sig_badge_bg};color:#ffffff;font-size:11px;font-weight:800;">
                            {sig_badge_label}
                          </span>
                        </td>
                      </tr>
                    </table>
                  </td>
                </tr>
                <tr><td style="height:14px;"></td></tr>

                <!-- 2. 메인 시그널 배너 + 핵심 3대 KPI -->
                <tr>
                  <td style="background:{sig_bg};border:1px solid {sig_border};border-radius:16px;padding:18px;">
                    <div style="font-size:16px;font-weight:800;color:{sig_text};margin-bottom:6px;">
                      {html.escape(res['signal_title'])}
                    </div>
                    <div style="font-size:13px;line-height:1.6;color:{sig_text};margin-bottom:14px;">
                      💡 {html.escape(res['action_guide'])}
                    </div>

                    <table width="100%" cellpadding="0" cellspacing="0" border="0" style="border-collapse:separate;border-spacing:6px 0;margin:0 -6px;">
                      <tr>
                        <td width="33.3%" style="background:#ffffff;border-radius:12px;padding:10px 8px;text-align:center;border:1px solid rgba(15,23,42,0.06);">
                          <div style="font-size:10px;color:#64748b;font-weight:700;">최신 종가</div>
                          <div style="font-size:15px;font-weight:800;color:#0f172a;margin-top:3px;">{res['close']:,}원</div>
                          <div style="font-size:11px;font-weight:700;color:{chg_color};margin-top:2px;">{res['change_pct']:+.2f}%</div>
                        </td>
                        <td width="33.3%" style="background:#ffffff;border-radius:12px;padding:10px 8px;text-align:center;border:1px solid rgba(15,23,42,0.06);">
                          <div style="font-size:10px;color:#64748b;font-weight:700;">외국인 5일 누적</div>
                          <div style="font-size:14px;font-weight:800;color:{f5_color};margin-top:3px;">{res['foreign_5d']/10000:+.1f}만주</div>
                          <div style="font-size:10.5px;font-weight:700;color:#475569;margin-top:2px;">{html.escape(streak_text)}</div>
                        </td>
                        <td width="33.3%" style="background:#ffffff;border-radius:12px;padding:10px 8px;text-align:center;border:1px solid rgba(15,23,42,0.06);">
                          <div style="font-size:10px;color:#64748b;font-weight:700;">당일 외국인 / 기관</div>
                          <div style="font-size:12.5px;font-weight:800;color:{f1_color};margin-top:3px;">외 {res['foreign_1d']/10000:+.1f}만</div>
                          <div style="font-size:11px;font-weight:700;color:{i1_color};margin-top:2px;">기 {res['inst_1d']/10000:+.1f}만</div>
                        </td>
                      </tr>
                    </table>
                  </td>
                </tr>
                <tr><td style="height:14px;"></td></tr>

                <!-- 3. 내 포지션 & 가격 구간 카드 -->
                <tr>
                  <td style="background:#ffffff;border:1px solid #e2e8f0;border-radius:16px;padding:18px;">
                    <div style="font-size:15px;font-weight:800;color:#0f172a;margin-bottom:12px;">💼 내 포지션 &amp; 가격 구간</div>
                    <table width="100%" cellpadding="0" cellspacing="0" border="0" style="border-collapse:separate;border-spacing:6px;margin:-6px -6px 10px -6px;">
                      <tr>
                        <td width="50%" style="background:#f8fafc;border-radius:12px;padding:11px 12px;">
                          <div style="font-size:11px;color:#64748b;font-weight:600;">현재 평가금액</div>
                          <div style="font-size:16px;font-weight:800;color:#0f172a;margin-top:3px;">{res['eval_amount']:,}원</div>
                          <div style="font-size:11px;color:#94a3b8;margin-top:2px;">매입 {cost_amount:,}원</div>
                        </td>
                        <td width="50%" style="background:#f8fafc;border-radius:12px;padding:11px 12px;">
                          <div style="font-size:11px;color:#64748b;font-weight:600;">
                            평가손익
                            <span style="display:inline-block;margin-left:4px;padding:1px 7px;border-radius:999px;background:{profit_bg};color:{profit_color};font-size:10.5px;font-weight:800;">
                              {res['profit_pct']:+.2f}%
                            </span>
                          </div>
                          <div style="font-size:16px;font-weight:800;color:{profit_color};margin-top:3px;">{res['profit_krw']:+,}원</div>
                          <div style="font-size:11px;color:#94a3b8;margin-top:2px;">평단 {AVG_PRICE:,}원 ({HOLDING_SHARES:,}주)</div>
                        </td>
                      </tr>
                      <tr>
                        <td width="50%" style="background:#f8fafc;border-radius:12px;padding:11px 12px;">
                          <div style="font-size:11px;color:#64748b;font-weight:600;">20일 이평선 / 최고가</div>
                          <div style="font-size:13.5px;font-weight:800;color:#0f172a;margin-top:3px;">{res['ma20']:,.0f}원 ({res['ma20_gap_pct']:+.2f}%)</div>
                          <div style="font-size:11px;color:#94a3b8;margin-top:2px;">최근 {HIGH_LOOKBACK_DAYS}일 고가 {res['recent_high']:,}원</div>
                        </td>
                        <td width="50%" style="background:#f8fafc;border-radius:12px;padding:11px 12px;">
                          <div style="font-size:11px;color:#64748b;font-weight:600;">비중 분리 (70% / 30%)</div>
                          <div style="font-size:13.5px;font-weight:800;color:#2563eb;margin-top:3px;">코어 {res['core_shares']}주 / 대응 {res['tactical_shares']}주</div>
                          <div style="font-size:11px;color:#94a3b8;margin-top:2px;">개인(추정) {res['retail_1d']:+,}주</div>
                        </td>
                      </tr>
                    </table>

                    <!-- 가격 구간 바 -->
                    <div style="padding-top:6px;">
                      <table width="100%" cellpadding="0" cellspacing="0" border="0" style="font-size:11px;margin-bottom:5px;">
                        <tr>
                          <td style="color:#059669;font-weight:700;">매수 ≤ {BUY_FLOOR_PRICE:,}원 ({dist_buy_pct:+.1f}%)</td>
                          <td style="text-align:right;color:#e11d48;font-weight:700;">축소감시 ≥ {TRIM_TRIGGER_PRICE:,}원 ({dist_trim_pct:+.1f}%)</td>
                        </tr>
                      </table>
                      <div style="background:#e2e8f0;border-radius:999px;height:10px;width:100%;overflow:hidden;">
                        <div style="background:#2563eb;height:10px;width:{zone_pct:.1f}%;border-radius:999px;"></div>
                      </div>
                    </div>
                  </td>
                </tr>
                <!-- 4. 3개월(핵심) · 외국인 매도 예상가 · 데이터 확률/시뮬레이션 · 6개월 · 52주 고점 이후 Anchored 평단가 카드 -->
                <tr>
                  <td>
                    {_build_html_period_block(p3, accent_color="#2563eb", badge_bg="#dbeafe", badge_fg="#1d4ed8")}
                    {fsp_html}
                    {quant_and_sim_html}
                    {_build_html_period_block(p6, accent_color="#059669", badge_bg="#d1fae5", badge_fg="#047857")}
                    {_build_html_period_block(anchored, accent_color="#ea580c", badge_bg="#ffedd5", badge_fg="#c2410c") if anchored else ""}
                  </td>
                </tr>

                <!-- 5. 1년 장기 매물대 & 1개월 단기 참고 카드 -->
                <tr>
                  <td>
                    <div style="background:#fff7ed;border:1px solid #fed7aa;border-left:4px solid #ea580c;border-radius:12px;padding:13px 14px;margin-bottom:10px;font-size:12.5px;color:#7c2d12;line-height:1.55;">
                      <div style="font-weight:800;margin-bottom:3px;">🧱 1년 장기 매물대 참고 ({p1y['lookback']}거래일: {p1y['start_date']} ~ {p1y['end_date']})</div>
                      <div>{html.escape(p1y_summary)} · <strong>내 유리 순위 {p1y['my_rank']}/{p1y['total_cnt']}위</strong></div>
                      <div style="color:#9a3412;font-size:12px;margin-top:3px;">• {html.escape(retail_compare_note)}</div>
                    </div>

                    <div style="background:#ffffff;border:1px solid #e2e8f0;border-radius:12px;padding:11px 14px;font-size:12px;color:#475569;">
                      <strong style="color:#0f172a;">🔎 단기 참고 (최근 1개월 / {p1['lookback']}거래일):</strong>
                      {html.escape(p1_summary)} (내 순위 {p1['my_rank']}/{p1['total_cnt']}위)
                    </div>
                  </td>
                </tr>

                <!-- 6. 푸터 -->
                <tr>
                  <td style="padding:16px 6px 4px 6px;text-align:center;font-size:11px;color:#94a3b8;line-height:1.5;">
                    전략 기준: 매수 ≤ {BUY_FLOOR_PRICE:,}원 | 축소감시 ≥ {TRIM_TRIGGER_PRICE:,}원<br>
                    Samsung Signal Bot · 매일 장 마감 후 자동 발송
                  </td>
                </tr>

              </table>
            </td>
          </tr>
        </table>
      </body>
    </html>
    """


def format_report(res: dict) -> tuple[str, str, str]:
    """텍스트 및 HTML 이메일 리포트 본문 생성"""
    subject = f"[{STOCK_NAME} 시그널] {res['date']} {res['close']:,}원 ({res['change_pct']:+.2f}%) - {res['signal_code']}"
    p3 = res["avg_3m"]
    p6 = res["avg_6m"]
    p1y = res["avg_1y"]
    p1 = res["avg_1m"]
    anchored = res.get("anchored_high")
    fsp = res.get("foreign_sell_pred", {})
    vbt = res.get("vol_bt", {})
    sim = res.get("action_sim", {})

    streak_text = (
        f"순매수 {res['consec_buy']}일 연속"
        if res["consec_buy"] > 0
        else f"순매도 {res['consec_sell']}일 연속"
    )

    # 1개월 단기 참고 및 1년 장기 매물대 요약 한 줄
    p1_summary = " | ".join(
        f"{g['label']} {g['est_avg']:,}원" if g["est_avg"] is not None else f"{g['label']} 없음"
        for g in p1["groups"]
    )
    p1y_summary = " | ".join(
        f"{g['label']} {g['est_avg']:,}원" if g["est_avg"] is not None else f"{g['label']} 없음"
        for g in p1y["groups"]
    )

    # 최근 3개월 개인 vs 1년 장기 물림 개인 평단가 괴리 계산
    retail_3m = next((g["est_avg"] for g in p3["groups"] if g["label"] == "개인"), None)
    retail_1y = next((g["est_avg"] for g in p1y["groups"] if g["label"] == "개인"), None)
    if retail_3m and retail_1y:
        retail_gap = retail_1y - retail_3m
        retail_compare_note = (
            f"최근 3개월 개인({retail_3m:,}원) 대비 1년 장기 개인({retail_1y:,}원) 격차 {retail_gap:+,}원 "
            f"(장기 본전 매물대 저항 구간 참고)"
        )
    else:
        retail_compare_note = "1년 장기 개인 매물대 표본 참고"

    if fsp.get("available"):
        fsp_text_block = (
            f"🔮 외국인 1년 패턴 기반 차익실현(매도) 출회 예상가 (주요 매도일 {fsp['sample_days']}일 분석)\n"
            f"• 현재 상태: {fsp['zone_status']} (외국인 3개월 평단 대비 {fsp['cur_frgn_ret']:+.2f}%)\n"
            f"• 1차 매도 경계 (평단 +{fsp['warn_ret']:.1f}%): {fsp['warn_price']:,}원 (현재가 대비 {fsp['gap_to_warn_krw']:+,}원 / {fsp['gap_to_warn_pct']:+.1f}%)\n"
            f"• 집중 매물 예상 (평단 +{fsp['main_ret']:.1f}%): {fsp['main_price']:,}원 (현재가 대비 {fsp['gap_to_main_krw']:+,}원 / {fsp['gap_to_main_pct']:+.1f}%)\n"
            f"• 강한 매도대 (평단 +{fsp['peak_ret']:.1f}%): {fsp['peak_price']:,}원"
        )
    else:
        fsp_text_block = f"🔮 외국인 차익실현 예상가: {fsp.get('reason', '표본 부족')}"

    if vbt:
        bt_line = (
            f"• 1년 유사국면({vbt['sample_cnt']}회) 통계: 5일뒤 상승확률 {vbt['win_5d']:.1f}%({vbt['avg_5d']:+.2f}%) | 20일뒤 {vbt['win_20d']:.1f}%({vbt['avg_20d']:+.2f}%)"
            if vbt.get("bt_available")
            else "• 1년 유사국면 표본 5회 미만 (통계 생략)"
        )
        quant_text_block = (
            f"🧠 데이터 기반 확률 & 변동성 심리 가이드\n"
            f"• 현재 국면: {vbt['regime_label']}\n"
            f"{bt_line}\n"
            f"• ATR(14) 일평균 변동폭: ±{vbt['atr_pct']:.2f}% (±{vbt['atr14']:,}원) | 외국인 강도: {vbt['z_label']}\n"
            f"• 5거래일 정상 노이즈 레인지: {vbt['range_5d_low']:,}원 ~ {vbt['range_5d_high']:,}원 (±{vbt['band_5d_pct']:.1f}%)\n"
            f"🎯 맞춤형 대응 시뮬레이션\n"
            f"• {BUY_FLOOR_PRICE:,}원 1,000만 원({sim['add_shares']}주) 추가매수 시: 총 {sim['new_total_shares']}주 / 평단 {sim['new_avg_price']:,}원 (-{sim['avg_reduction']:,}원)\n"
            f"• {TRIM_TRIGGER_PRICE:,}원 30%({sim['tactical_shares']}주) 축소 시: 현금 {sim['trim_cash_target']:,}원 확보 (실현손익 {sim['trim_profit_target']:+,}원)"
        )
    else:
        quant_text_block = ""

    anchored_text_block = f"\n\n{_build_text_period_block(anchored)}" if anchored else ""

    top_tables_text = (
        f"{_build_text_period_block(p3)}\n\n"
        f"{fsp_text_block}\n\n"
        f"{quant_text_block}\n\n"
        f"{_build_text_period_block(p6)}"
        f"{anchored_text_block}\n\n"
        f"🧱 [1년 장기 매물대 참고 ({p1y['lookback']}거래일)] {p1y_summary} (내 순위 {p1y['my_rank']}/{p1y['total_cnt']}위)\n"
        f"   ↳ {retail_compare_note}\n"
        f"🔎 [단기 참고 (최근 1개월/{p1['lookback']}일)] {p1_summary} (내 순위 {p1['my_rank']}/{p1['total_cnt']}위)"
    )

    detail_section = (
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

    body = (
        f"📊 {STOCK_NAME}({TICKER}) 장 마감 수급 리포트 ({res['date']})\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"{top_tables_text}\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"{detail_section}"
    )

    html_body = _build_dashboard_html_email(
        res=res,
        streak_text=streak_text,
        p1y_summary=p1y_summary,
        p1_summary=p1_summary,
        retail_compare_note=retail_compare_note,
    )
    return subject, body, html_body


def send_telegram(message: str) -> None:
    """텔레그램 봇 메시지 발송 (환경변수 미설정 시 생략)"""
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
    """Gmail SMTP를 통한 HTML + 텍스트 멀티파트 이메일 발송"""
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


def export_dashboard_json(df: pd.DataFrame, res: dict, output_path: str = DASHBOARD_JSON_PATH) -> None:
    """
    웹 대시보드 자동 동기화용 JSON 파일 생성
    - 보안: 보유 수량·평단가 등 개인 자산 정보는 제외하고 공개 시장·수급·통계 데이터만 저장
    """
    def _extract_bm(period_dict: dict, updated_label: str) -> dict:
        by_label = {g["label"]: g for g in period_dict.get("groups", [])}
        return {
            "foreignNet": int(by_label.get("외국인", {}).get("net_sum", 0)),
            "foreignAvg": int(by_label.get("외국인", {}).get("est_avg") or 0),
            "instNet": int(by_label.get("기관", {}).get("net_sum", 0)),
            "instAvg": int(by_label.get("기관", {}).get("est_avg") or 0),
            "retailNet": int(by_label.get("개인", {}).get("net_sum", 0)),
            "retailAvg": int(by_label.get("개인", {}).get("est_avg") or 0),
            "updatedAt": updated_label,
        }

    # 최근 30거래일 일별 시세·수급 레코드 추출
    recent_30 = df.tail(30)
    records = []
    for dt, row in recent_30.iterrows():
        close_val = int(row["종가"])
        ma20_val = int(round(row["MA20"])) if pd.notna(row["MA20"]) else close_val
        records.append({
            "date": dt.strftime("%Y-%m-%d"),
            "close": close_val,
            "ma20": ma20_val,
            "foreignNet": int(row["외국인"]),
            "instNet": int(row["기관"]),
            "retailNet": int(row["개인"]),
        })

    date_tag = f"{res['date']} 봇 자동 갱신"
    anchored = res.get("anchored_high", {})
    anchored_bm = _extract_bm(anchored, date_tag) if anchored else {}
    if anchored:
        anchored_bm["highDate"] = anchored.get("high_date", "")
        anchored_bm["highPrice"] = int(anchored.get("high_price", 0))

    fsp = res.get("foreign_sell_pred", {})
    vbt = res.get("vol_bt", {})

    payload = {
        "ticker": TICKER,
        "stockName": STOCK_NAME,
        "latestDate": res["date"],
        "generatedAt": datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S KST"),
        "records": records,
        "periodBenchmarks": {
            "3m": _extract_bm(res["avg_3m"], date_tag),
            "6m": _extract_bm(res["avg_6m"], date_tag),
            "1y": _extract_bm(res["avg_1y"], date_tag),
            "anchored": anchored_bm,
        },
        "foreignSellModel": {
            "warnRetPct": round(float(fsp.get("warn_ret", 8.5)), 2),
            "mainRetPct": round(float(fsp.get("main_ret", 14.2)), 2),
            "peakRetPct": round(float(fsp.get("peak_ret", 21.5)), 2),
            "sampleDays": int(fsp.get("sample_days", 0)),
            "updatedAt": date_tag,
        } if fsp.get("available") else None,
        "quantModel": {
            "sampleCnt": int(vbt.get("sample_cnt", 0)),
            "win5d": round(float(vbt.get("win_5d", 0.0)), 1),
            "avg5d": round(float(vbt.get("avg_5d", 0.0)), 2),
            "win20d": round(float(vbt.get("win_20d", 0.0)), 1),
            "avg20d": round(float(vbt.get("avg_20d", 0.0)), 2),
            "atrPct": round(float(vbt.get("atr_pct", 0.0)), 2),
            "updatedAt": date_tag,
        } if vbt else None,
    }

    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    print(f"[Dashboard] {output_path} 자동 업데이트 완료 ({res['date']})")


def main() -> None:
    now_kst = datetime.now(KST)
    today_str = now_kst.strftime("%Y-%m-%d")

    df = get_market_data(TICKER)
    latest_date_str = df.index[-1].strftime("%Y-%m-%d")

    if (latest_date_str != today_str) and (not FORCE_SEND):
        print(f"오늘은 휴장일이거나 데이터가 아직 갱신되지 않았습니다. (오늘: {today_str}, 최신: {latest_date_str})")
        sys.exit(0)

    res = evaluate_signal(df)
    export_dashboard_json(df, res)
    subject, body, html_body = format_report(res)
    print(body)

    if SEND_ONLY_ON_SIGNAL and (not res["is_alert_trigger"]) and (not FORCE_SEND):
        print("SEND_ONLY_ON_SIGNAL=true이며 특이 시그널이 없어 알림을 생략합니다.")
        return

    send_telegram(body)
    send_email(subject, body, html_body)


if __name__ == "__main__":
    main()
