"""토스 호출 재시도(tenacity) 테스트

실행: uv run python -B -m unittest discover -s tests/payment -v

- 실제 토스를 부르지 않고 httpx.MockTransport로 응답을 꾸민다
- 재시도 사이 대기는 wait_none()으로 없애 테스트를 빠르게 돈다
"""

import unittest
from decimal import Decimal

import httpx
from tenacity import wait_none

from asyncticket.payment.domain.exceptions import PaymentGatewayException
from asyncticket.payment.infrastructure.toss import RETRY_MAX_ATTEMPTS, TossPaymentProcess

BASE_URL = "https://toss.test/v1/payments"


class TossRetryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # 재시도 대기 없애기 (테스트가 끝나면 원래 값으로 되돌린다)
        self._original_wait = TossPaymentProcess._send.retry.wait
        TossPaymentProcess._send.retry.wait = wait_none()
        self.requests: list[httpx.Request] = []

    def tearDown(self):
        TossPaymentProcess._send.retry.wait = self._original_wait

    # 응답 순서를 받아 MockTransport를 만든다. 항목이 예외면 던지고, 숫자면 그 상태 코드로 응답한다
    def _process(self, *outcomes, secret_key: str = "test_sk_dummy") -> TossPaymentProcess:
        queue = list(outcomes)

        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            outcome = queue.pop(0) if len(queue) > 1 else queue[0]  # 마지막 항목은 계속 반복
            if isinstance(outcome, type) and issubclass(outcome, Exception):
                raise outcome("모의 실패", request=request)
            if outcome >= 400:
                return httpx.Response(outcome, json={"code": "MOCK_ERROR", "message": "모의 거절"})
            return httpx.Response(outcome, json={"paymentKey": "pk_1", "status": "DONE"})

        return TossPaymentProcess(secret_key, base_url=BASE_URL, transport=httpx.MockTransport(handler))

    async def _approve(self, process: TossPaymentProcess):
        return await process.approve(payment_key="pk_1", order_id="ATK-1", amount=Decimal("10000"))

    # 1. 연결 실패 2번 뒤 성공 → 3번 보내고 성공, 세 번 모두 같은 멱등키
    async def test_connect_error_then_success(self):
        log = await self._approve(self._process(httpx.ConnectError, httpx.ConnectError, 200))

        self.assertEqual(log.value["status"], "DONE")
        self.assertEqual(len(self.requests), 3)
        keys = {r.headers["Idempotency-Key"] for r in self.requests}
        self.assertEqual(keys, {"confirm-pk_1"})

    # 2. 토스 5xx 1번 뒤 성공 → 2번 보내고 성공
    async def test_server_error_then_success(self):
        log = await self._approve(self._process(503, 200))

        self.assertEqual(log.value["status"], "DONE")
        self.assertEqual(len(self.requests), 2)

    # 3. 토스 4xx → 다시 보내지 않고 400
    async def test_client_error_not_retried(self):
        with self.assertRaises(PaymentGatewayException) as ctx:
            await self._approve(self._process(400))

        self.assertEqual(len(self.requests), 1)
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(ctx.exception.error_code, "TOSS_MOCK_ERROR")

    # 4. 토스 5xx가 계속 → 최대 횟수만큼 보내고 502
    async def test_server_error_gives_up(self):
        with self.assertRaises(PaymentGatewayException) as ctx:
            await self._approve(self._process(500))

        self.assertEqual(len(self.requests), RETRY_MAX_ATTEMPTS)
        self.assertEqual(ctx.exception.status_code, 502)
        self.assertEqual(ctx.exception.error_code, "TOSS_MOCK_ERROR")

    # 5. 시간 초과가 계속 → 최대 횟수만큼 보내고 TOSS_UNREACHABLE
    async def test_timeout_gives_up(self):
        with self.assertRaises(PaymentGatewayException) as ctx:
            await self._approve(self._process(httpx.ReadTimeout))

        self.assertEqual(len(self.requests), RETRY_MAX_ATTEMPTS)
        self.assertEqual(ctx.exception.status_code, 502)
        self.assertEqual(ctx.exception.error_code, "TOSS_UNREACHABLE")

    # 6. 시크릿 키 없음 → 한 번도 보내지 않음
    async def test_missing_secret_key_not_sent(self):
        with self.assertRaises(PaymentGatewayException) as ctx:
            await self._approve(self._process(200, secret_key=""))

        self.assertEqual(len(self.requests), 0)
        self.assertEqual(ctx.exception.error_code, "TOSS_SECRET_KEY_MISSING")

    # 7. 환불(취소)도 같은 규칙 + 취소 멱등키 유지
    async def test_cancel_retried_with_same_key(self):
        await self._process(httpx.ConnectError, 200).cancel(payment_key="pk_1", reason="테스트")

        self.assertEqual(len(self.requests), 2)
        keys = {r.headers["Idempotency-Key"] for r in self.requests}
        self.assertEqual(keys, {"cancel-pk_1"})


if __name__ == "__main__":
    unittest.main()
