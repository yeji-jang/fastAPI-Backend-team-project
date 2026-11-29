"""토스페이먼츠 결제 승인·취소 호출 (PaymentProcess 구현)

- 인증: Basic base64("<시크릿 키>:")
- 멱등키: POST 요청에만 의미가 있고 15일간 유효. 같은 키로 다시 보내면 첫 응답을 그대로 돌려준다.
    승인: confirm-<paymentKey>  (같은 orderId로 결제창을 다시 열면 paymentKey가 달라 새 요청으로 처리)
    취소: cancel-<paymentKey>   (전액 환불 1회)

<호출하는 토스 API>
    1) 결제 승인 : POST https://api.tosspayments.com/v1/payments/confirm
    2) 결제 취소 : POST https://api.tosspayments.com/v1/payments/{paymentKey}/cancel

<재시도> (tenacity, _send 한 곳에만 적용)
    - 다시 하는 실패 : 연결 실패·시간 초과(httpx.TransportError), 토스 5xx
    - 다시 안 하는 실패 : 토스 4xx(다시 보내도 같은 결과), 시크릿 키 없음, 금액 형식 오류
    - 최대 3번(첫 시도 포함) 또는 15초 중 먼저 오는 쪽에서 포기
    - 같은 멱등키로 다시 보내므로 토스가 이미 처리한 요청이 두 번 처리되지 않는다
    - 응용 서비스(PaymentService)에는 붙이지 않는다. 통째로 다시 돌면 결제 상태 변경·예매 확정이 두 번 실행된다

<실패 처리> (PaymentGatewayException, 재시도를 다 쓴 뒤의 결과)
    - 시크릿 키 없음        → 호출하지 않고 502 (TOSS_SECRET_KEY_MISSING)
    - 연결 실패·시간 초과   → 502 (TOSS_UNREACHABLE). 토스에서 처리됐는지 알 수 없어 대조가 필요하다
    - 토스가 4xx로 거절     → 400 + 토스 코드 (예: TOSS_REJECT_CARD_PAYMENT)
    - 토스 5xx              → 502

<환경 변수>
    - TOSS_SECRET_KEY : 토스 개별 연동 시크릿 키 (test_sk_...). 코드·커밋에 넣지 않고 .env에만 둔다
"""

# <표준 라이브러리>
import base64
import logging
import os
from decimal import Decimal
from typing import Any

# <외부 라이브러리>
import httpx
from dotenv import load_dotenv
from fastapi import status
from tenacity import (
    before_sleep_log,           # 재시도 직전 로그
    retry,                      # 재시도 데코레이터
    retry_if_exception_type,    # 이 예외일 때만 재시도
    stop_after_attempt,         # 횟수로 포기
    stop_after_delay,           # 시간으로 포기
    wait_exponential_jitter,    # 점점 길게 + 무작위로 쉬기
)

# <Domain - 결제>
from asyncticket.payment.domain.exceptions import PaymentGatewayException # 토스 호출 실패
from asyncticket.payment.domain.payment_log import PaymentLog # 토스 응답 1건
from asyncticket.payment.domain.service import PaymentProcess # (추상)토스 호출 약속

# <Shared>
from asyncticket.shared.core.logger import get_logger

load_dotenv()
logger = get_logger(__name__)

# 1. 토스 결제 API 기본 주소
TOSS_PAYMENTS_URL = "https://api.tosspayments.com/v1/payments"

# 2. 재시도 규칙 (값은 제안값, 측정 근거 없음)
#   - 토스 호출 동안 DB 트랜잭션·커넥션이 열려 있으므로 전체 시간을 짧게 묶는다
#   - stop_after_delay는 진행 중인 시도를 끊지 못하므로 시도당 타임아웃도 함께 줄인다
RETRY_MAX_ATTEMPTS = 3          # 첫 시도 포함 최대 횟수
RETRY_MAX_SECONDS = 15          # 첫 시도부터 이 시간이 지나면 더 시도하지 않음
DEFAULT_TIMEOUT = httpx.Timeout(5.0, connect=3.0)   # 시도 1번당: 연결 3초, 읽기·쓰기 5초


# 3. 토스 5xx 응답 (재시도 대상으로 올리기 위한 내부 예외, 이 파일 밖으로 나가지 않는다)
class _TossServerError(Exception):
    def __init__(self, response: httpx.Response):
        super().__init__(f"토스 5xx 응답 status={response.status_code}")
        self.response = response    # 재시도를 다 쓰면 이 응답으로 실패 처리를 한다


# 4. 토스 호출 구현
class TossPaymentProcess(PaymentProcess):
    def __init__(
        self,
        secret_key: str | None = None,
        *,
        base_url: str = TOSS_PAYMENTS_URL,
        timeout: httpx.Timeout | float = DEFAULT_TIMEOUT,
        transport: httpx.AsyncBaseTransport | None = None,  # 테스트에서 MockTransport 주입
    ):
        self._secret_key = secret_key if secret_key is not None else os.getenv("TOSS_SECRET_KEY")
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout             # 시도 1번당 시간 제한. 넘으면 재시도, 다 쓰면 TOSS_UNREACHABLE
        self._transport = transport

    # 1) 결제 승인
    async def approve(self, *, payment_key: str, order_id: str, amount: Decimal) -> PaymentLog:
        body = {"paymentKey": payment_key, "orderId": order_id, "amount": _won(amount)}
        return await self._post("/confirm", body, idempotency_key=f"confirm-{payment_key}")

    # 2) 결제 취소 (전액 환불)
    async def cancel(self, *, payment_key: str, reason: str) -> PaymentLog:
        body = {"cancelReason": reason}
        return await self._post(f"/{payment_key}/cancel", body, idempotency_key=f"cancel-{payment_key}")

    # 3) 공통 헤더 (인증 + 멱등키)
    def _headers(self, idempotency_key: str) -> dict[str, str]:
        if not self._secret_key:
            raise PaymentGatewayException(
                "토스 시크릿 키(TOSS_SECRET_KEY)가 설정되지 않았습니다.",
                error_code="TOSS_SECRET_KEY_MISSING",
            )
        token = base64.b64encode(f"{self._secret_key}:".encode("utf-8")).decode("ascii")
        return {
            "Authorization": f"Basic {token}",
            "Content-Type": "application/json",
            "Idempotency-Key": idempotency_key,
        }

    # 4) 요청 1번 보내기 (재시도는 여기에만 붙인다)
    #   - 헤더(멱등키)는 밖에서 만들어 넘기므로 몇 번을 다시 보내도 같은 멱등키다
    #   - 예외를 PaymentGatewayException으로 바꾸지 않는다. 바꾸면 tenacity가 어떤 실패인지 구분하지 못한다
    @retry(
        retry=retry_if_exception_type((httpx.TransportError, _TossServerError)),   # 어떤 실패를 다시 할지
        stop=stop_after_attempt(RETRY_MAX_ATTEMPTS) | stop_after_delay(RETRY_MAX_SECONDS),  # 언제 포기할지
        wait=wait_exponential_jitter(initial=0.5, max=4),   # 사이에 얼마나 쉴지 (0.5초부터 두 배씩, 최대 4초, 무작위로 조금씩 흔듦)
        reraise=True,                                       # 포기하면 원래 예외를 그대로 올림 (RetryError로 감싸지 않음)
        before_sleep=before_sleep_log(logger, logging.WARNING),  # 다시 하기 전에 로그 한 줄
    )
    async def _send(self, url: str, body: dict[str, Any], headers: dict[str, str]) -> httpx.Response:
        async with httpx.AsyncClient(timeout=self._timeout, transport=self._transport) as client:
            res = await client.post(url, json=body, headers=headers)
        # 5xx는 응답이 와도 재시도 대상이므로 예외로 바꿔 올린다 (4xx는 그대로 돌려준다)
        if res.status_code >= 500:
            raise _TossServerError(res)
        return res

    # 5) 공통 POST 요청 + 실패 처리 (재시도를 다 쓴 뒤의 결과를 결제 예외로 바꾼다)
    async def _post(self, path: str, body: dict[str, Any], *, idempotency_key: str) -> PaymentLog:
        headers = self._headers(idempotency_key)
        url = f"{self._base_url}{path}"
        # 5-1) 요청 보내기 (재시도 포함)
        try:
            res = await self._send(url, body, headers)
        except httpx.RequestError as e:
            # 시간 초과 포함: 토스에서 처리됐는지 알 수 없으므로 대조가 필요하다
            logger.error(f"[토스 연결 실패] {path} {type(e).__name__}: {e}")
            raise PaymentGatewayException("토스 결제 서버에 연결하지 못했습니다.", error_code="TOSS_UNREACHABLE") from e
        except _TossServerError as e:
            # 재시도를 다 써도 5xx → 마지막 응답으로 아래 거절 처리(502)를 탄다
            res = e.response

        # 5-2) 토스가 거절 (4xx → 400, 5xx → 502)
        if res.is_error:
            try:
                data = res.json()
                code = str(data.get("code", f"HTTP_{res.status_code}"))
                message = str(data.get("message", "토스 결제 요청이 거절되었습니다."))
            except ValueError:
                code, message = f"HTTP_{res.status_code}", "토스 결제 요청이 거절되었습니다."
            logger.error(f"[토스 요청 실패] {path} status={res.status_code} code={code} message={message}")
            http_status = status.HTTP_400_BAD_REQUEST if res.status_code < 500 else status.HTTP_502_BAD_GATEWAY
            raise PaymentGatewayException(message, error_code=f"TOSS_{code}", status_code=http_status)

        # 5-3) 성공 응답을 그대로 기록으로 돌려준다
        return PaymentLog(value=res.json())


# 5. 금액 변환 : Decimal → 원 단위 정수
def _won(amount: Decimal) -> int:
    """토스 금액은 원 단위 정수다. 소수점이 있으면 보내지 않는다."""
    value = Decimal(amount)
    if value != value.to_integral_value():
        raise PaymentGatewayException("결제 금액은 원 단위 정수여야 합니다.", error_code="INVALID_AMOUNT", status_code=status.HTTP_400_BAD_REQUEST)
    return int(value)
