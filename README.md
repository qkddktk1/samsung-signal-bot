# 삼성전자(005930) 외국인 수급 자동 알림 봇

매일 평일 장 마감 직후(15:40 KST) 한국거래소(`pykrx`) 데이터를 수집해 **장기 코어 70% + 수급 대응 30%** 원칙에 따른 시그널을 텔레그램과 이메일로 자동 발송합니다.

## 1. 파일 구성
- `samsung_signal_bot.py`: 수급 분석 및 텔레그램/이메일 발송 메인 스크립트
- `requirements.txt`: 파이썬 패키지 목록
- `.github/workflows/daily_signal.yml`: GitHub Actions 무료 자동 실행 설정

## 2. GitHub Actions 무료 자동화 설정 방법 (5분 완료)
1. GitHub에 새 **Private(비공개)** 저장소를 생성하고 이 폴더의 파일들을 그대로 업로드합니다.
2. 저장소 상단 **Settings → Secrets and variables → Actions → New repository secret**에서 필요한 항목만 등록합니다.
   - **텔레그램 사용 시:**
     - `TELEGRAM_BOT_TOKEN`: 텔레그램 `@BotFather`에서 `/newbot`으로 발급받은 토큰
     - `TELEGRAM_CHAT_ID`: `@userinfobot`에서 확인한 본인 숫자 ID
   - **이메일(Gmail) 사용 시:**
     - `EMAIL_SENDER`: 발송용 Gmail 주소
     - `EMAIL_PASSWORD`: Google 계정 → 보안 → 2단계 인증 → **앱 비밀번호** (16자리)
     - `EMAIL_RECEIVER`: 수신할 이메일 주소
   *(텔레그램만 쓰거나 이메일만 써도 됩니다. 입력하지 않은 채널은 자동 생략됩니다.)*
3. 저장소 상단 **Actions** 탭 → **Samsung Foreign Flow Signal Bot** → **Run workflow**를 눌러 테스트 발송을 확인합니다.

## 3. 커스터마이징
`samsung_signal_bot.py` 상단의 `HOLDING_SHARES`(보유 수량), `AVG_PRICE`(평단가), `BUY_FLOOR_PRICE`(170,000원), `TRIM_TRIGGER_PRICE`(250,000원) 값을 수정하면 본인 포지션 변화에 맞춰 즉시 반영됩니다.
