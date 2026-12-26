"""
Tests de l'intégration MTN MoMo (Collection / RequestToPay).

L'API MTN est simulée au niveau HTTP (httpx.MockTransport) et la base est une
vraie base SQLite temporaire : les requêtes envoyées à MTN et le SQL du crédit
sont donc réellement exercés. Aucun appel réseau, aucun paiement réel.
"""
import asyncio
import base64
import json
import os
import sys
import uuid
from datetime import datetime, timedelta

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.database import get_db  # noqa: E402
from dependencies.auth import get_current_user  # noqa: E402
from models.mtn_momo_payments import Mtn_momo_payments  # noqa: E402
from models.passengers import Passengers  # noqa: E402
from models.wallet_transactions import Wallet_transactions  # noqa: E402
from routers import mtn_momo_payment as router_module  # noqa: E402
from routers import payment_config  # noqa: E402
from services import mtn_momo  # noqa: E402

BASE = "/api/v1/payments/mtn-momo"
RealAsyncClient = httpx.AsyncClient


class FakeMtn:
    """Serveur MTN simulé : enregistre les requêtes, répond selon ses attributs."""

    def __init__(self):
        self.requests = []
        self.payments = {}
        self.pay_response = httpx.Response(202)
        self.pay_error = None
        self.status = "PENDING"
        self.reason = None
        self.override = {}
        self.reject_tokens = 0

    def paths(self, method):
        return [r.url.path for r in self.requests if r.method == method]

    def __call__(self, request):
        self.requests.append(request)
        path = request.url.path
        if path == mtn_momo.TOKEN_PATH:
            return httpx.Response(200, json={"access_token": "jeton", "token_type": "access_token", "expires_in": 3600})
        if self.reject_tokens:
            self.reject_tokens -= 1
            return httpx.Response(401)
        if request.method == "POST":
            if self.pay_response.status_code == 202:
                self.payments[request.headers["X-Reference-Id"]] = json.loads(request.content)
            if self.pay_error:
                raise self.pay_error
            return self.pay_response
        payment = self.payments.get(path.rsplit("/", 1)[1])
        if payment is None:
            return httpx.Response(404, json={"code": "RESOURCE_NOT_FOUND"})
        body = {**payment, "status": self.status, "financialTransactionId": "23503452", **self.override}
        if self.reason:
            body["reason"] = self.reason
        return httpx.Response(200, json=body)


@pytest.fixture(autouse=True)
def reset_token_cache():
    mtn_momo._token_cache.update(access_token=None, expires_at=0.0)
    yield
    mtn_momo._token_cache.update(access_token=None, expires_at=0.0)


@pytest.fixture
def mtn_env(monkeypatch):
    monkeypatch.setenv("PAYMENT_LIVE_MODE", "true")
    monkeypatch.setenv("MTN_MOMO_SUBSCRIPTION_KEY", "cle-abonnement")
    monkeypatch.setenv("MTN_MOMO_API_USER", "utilisateur")
    monkeypatch.setenv("MTN_MOMO_API_KEY", "cle-api")
    monkeypatch.setenv("MTN_MOMO_TARGET_ENVIRONMENT", "mtncameroon")
    monkeypatch.delenv("MTN_MOMO_BASE_URL", raising=False)
    monkeypatch.delenv("MTN_MOMO_CALLBACK_URL", raising=False)


@pytest.fixture
def mtn(monkeypatch, mtn_env):
    fake = FakeMtn()
    monkeypatch.setattr(
        router_module.httpx, "AsyncClient",
        lambda **kwargs: RealAsyncClient(transport=httpx.MockTransport(fake), **kwargs),
    )
    return fake


@pytest_asyncio.fixture
async def sessions(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/test.db")
    async with engine.begin() as conn:
        for model in (Passengers, Mtn_momo_payments, Wallet_transactions):
            await conn.run_sync(model.__table__.create)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as db:
        db.add(Passengers(id=1, user_id="u1", first_name="Awa", phone="+237670123456", wallet_balance=1000))
        db.add(Passengers(id=2, user_id="u2", first_name="Paul", phone="+237670999999", wallet_balance=0))
        await db.commit()
    yield maker
    await engine.dispose()


class User:
    id = "u1"


@pytest_asyncio.fixture
async def api(sessions):
    app = FastAPI()
    app.include_router(router_module.router)

    async def db_override():
        async with sessions() as db:
            yield db

    app.dependency_overrides[get_db] = db_override
    app.dependency_overrides[get_current_user] = lambda: User()
    async with RealAsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        client.app = app
        yield client


async def set_passenger(sessions, **values):
    async with sessions() as db:
        await db.execute(update(Passengers).where(Passengers.id == 1).values(**values))
        await db.commit()


async def get_passenger(sessions):
    async with sessions() as db:
        return (await db.execute(select(Passengers).where(Passengers.id == 1))).scalar_one()


async def get_payment(sessions):
    async with sessions() as db:
        return (await db.execute(select(Mtn_momo_payments))).scalar_one()


async def count_transactions(sessions):
    async with sessions() as db:
        return (await db.execute(select(func.count()).select_from(Wallet_transactions))).scalar_one()


async def topup(api, amount=5000):
    response = await api.post(f"{BASE}/topup", json={"amount": amount})
    assert response.status_code == 200, response.text
    return response.json()["order_id"]


# === Désactivation et configuration ===

@pytest.mark.asyncio
@pytest.mark.parametrize("key", ("PAYMENT_LIVE_MODE",) + mtn_momo.REQUIRED_ENV_KEYS)
async def test_disabled_while_any_setting_is_missing(api, mtn, monkeypatch, key):
    monkeypatch.delenv(key)
    response = await api.post(f"{BASE}/topup", json={"amount": 5000})
    assert response.status_code == 503
    assert mtn.requests == []


def test_payment_config_uses_the_service_key_list(mtn_env, monkeypatch):
    assert payment_config.PROVIDER_ENV_KEYS["mtn_momo"] is mtn_momo.REQUIRED_ENV_KEYS
    monkeypatch.delenv("MTN_MOMO_TARGET_ENVIRONMENT")
    status = payment_config._provider_status("mtn_momo", mtn_momo.REQUIRED_ENV_KEYS)
    assert status.configured is False
    assert status.missing_keys == ["MTN_MOMO_TARGET_ENVIRONMENT"]


def test_sandbox_and_production_settings(mtn_env, monkeypatch):
    assert (mtn_momo._base_url(), mtn_momo.currency()) == (mtn_momo.PRODUCTION_BASE_URL, "XAF")
    monkeypatch.setenv("MTN_MOMO_TARGET_ENVIRONMENT", "sandbox")
    assert (mtn_momo._base_url(), mtn_momo.currency()) == (mtn_momo.SANDBOX_BASE_URL, "EUR")
    monkeypatch.setenv("MTN_MOMO_BASE_URL", "https://exemple.test/")
    assert mtn_momo._base_url() == "https://exemple.test"


@pytest.mark.parametrize("raw", ["+237670123456", "237670123456", "670123456", "+237 670 12 34 56"])
def test_msisdn_keeps_country_code(raw):
    assert mtn_momo.to_msisdn(raw) == "237670123456"


# === Requêtes envoyées à MTN ===

@pytest.mark.asyncio
async def test_request_to_pay_matches_mtn_contract(api, mtn, monkeypatch):
    monkeypatch.setenv("MTN_MOMO_CALLBACK_URL", "https://exemple.test/callback")
    order_id = await topup(api)

    token_request, pay_request = mtn.requests
    expected = base64.b64encode(b"utilisateur:cle-api").decode()
    assert token_request.headers["Authorization"] == f"Basic {expected}"
    assert token_request.headers["Ocp-Apim-Subscription-Key"] == "cle-abonnement"

    assert pay_request.url.path == "/collection/v1_0/requesttopay"
    assert pay_request.headers["Authorization"] == "Bearer jeton"
    assert pay_request.headers["Ocp-Apim-Subscription-Key"] == "cle-abonnement"
    assert pay_request.headers["X-Target-Environment"] == "mtncameroon"
    assert pay_request.headers["X-Callback-Url"] == "https://exemple.test/callback"
    assert uuid.UUID(pay_request.headers["X-Reference-Id"]).version == 4
    body = json.loads(pay_request.content)
    assert body["amount"] == "5000"
    assert body["currency"] == "XAF"
    assert body["externalId"] == order_id
    assert body["payer"] == {"partyIdType": "MSISDN", "partyId": "237670123456"}
    for field in ("payerMessage", "payeeNote"):
        assert body[field].isascii() and "'" not in body[field] and len(body[field]) <= 160


@pytest.mark.asyncio
async def test_token_is_cached_and_renewed_once_on_401(api, mtn):
    await topup(api)
    await topup(api)
    assert mtn.paths("POST").count(mtn_momo.TOKEN_PATH) == 1
    mtn.reject_tokens = 1
    await topup(api)
    assert mtn.paths("POST").count(mtn_momo.TOKEN_PATH) == 2


# === Démarrage du paiement ===

@pytest.mark.asyncio
async def test_accepted_request_does_not_credit(api, mtn, sessions):
    order_id = await topup(api)
    body = (await api.get(f"{BASE}/status/{order_id}")).json()
    assert (body["status"], body["credited"], body["new_balance"]) == ("pending", False, None)
    assert (await get_passenger(sessions)).wallet_balance == 1000


@pytest.mark.asyncio
@pytest.mark.parametrize("amount", [0, -5, 499, 500_001])
async def test_invalid_amount_is_rejected(api, mtn, amount):
    assert (await api.post(f"{BASE}/topup", json={"amount": amount})).status_code == 422
    assert mtn.requests == []


@pytest.mark.asyncio
async def test_non_cameroonian_number_is_rejected(api, mtn, sessions):
    await set_passenger(sessions, phone="+33612345678")
    assert (await api.post(f"{BASE}/topup", json={"amount": 5000})).status_code == 422
    assert mtn.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("status,code", [(400, None), (500, "INVALID_CURRENCY"), (500, "PAYER_NOT_FOUND")])
async def test_definitive_refusal_marks_payment_failed(api, mtn, sessions, status, code):
    mtn.pay_response = httpx.Response(status, json={"code": code})
    assert (await api.post(f"{BASE}/topup", json={"amount": 5000})).status_code in (422, 502)
    assert (await get_payment(sessions)).status == "failed"


@pytest.mark.asyncio
async def test_lost_answer_keeps_payment_and_credits_later(api, mtn, sessions):
    """MTN reçoit la demande mais la réponse se perd : le client peut être
    débité, le paiement doit rester suivi puis être crédité."""
    mtn.pay_error = httpx.ReadTimeout("délai dépassé")
    order_id = await topup(api)
    assert (await get_payment(sessions)).status == "pending"
    mtn.status = "SUCCESSFUL"
    assert (await api.get(f"{BASE}/status/{order_id}")).json()["credited"] is True
    assert (await get_passenger(sessions)).wallet_balance == 6000


@pytest.mark.asyncio
async def test_server_error_leaves_payment_pending(api, mtn, sessions):
    mtn.pay_response = httpx.Response(503, json={"code": "SERVICE_UNAVAILABLE"})
    await topup(api)
    assert (await get_payment(sessions)).status == "pending"


@pytest.mark.asyncio
async def test_unknown_reference_fails_only_after_grace_period(api, mtn, sessions):
    mtn.pay_response = httpx.Response(503)
    order_id = await topup(api)
    assert (await api.get(f"{BASE}/status/{order_id}")).json()["status"] == "pending"
    async with sessions() as db:
        await db.execute(update(Mtn_momo_payments).values(created_at=datetime.now() - timedelta(minutes=11)))
        await db.commit()
    assert (await api.get(f"{BASE}/status/{order_id}")).json()["status"] == "failed"


# === Crédit ===

@pytest.mark.asyncio
async def test_confirmed_payment_is_credited_once(api, mtn, sessions):
    order_id = await topup(api)
    mtn.status = "SUCCESSFUL"
    for _ in range(3):
        body = (await api.get(f"{BASE}/status/{order_id}")).json()
        assert (body["status"], body["credited"], body["new_balance"]) == ("successful", True, 6000)
    assert await count_transactions(sessions) == 1
    assert (await get_payment(sessions)).provider_txn_id == "23503452"


@pytest.mark.asyncio
async def test_concurrent_confirmations_credit_once(api, mtn, sessions):
    order_id = await topup(api)
    mtn.status = "SUCCESSFUL"
    responses = await asyncio.gather(
        *[api.get(f"{BASE}/status/{order_id}") for _ in range(4)],
        *[api.post(f"{BASE}/callback", json={"externalId": order_id}) for _ in range(4)],
    )
    assert {r.status_code for r in responses} == {200}
    assert (await get_passenger(sessions)).wallet_balance == 6000
    assert await count_transactions(sessions) == 1


@pytest.mark.asyncio
async def test_stale_sessions_cannot_credit_twice(api, mtn, sessions):
    """Deux sessions ont lu `credited=False` avant que l'une ne crédite."""
    await topup(api)
    async with sessions() as first, sessions() as second:
        payment_1 = (await first.execute(select(Mtn_momo_payments))).scalar_one()
        payment_2 = (await second.execute(select(Mtn_momo_payments))).scalar_one()
        assert await router_module._credit_once(first, payment_1, provider_txn_id="A") is True
        assert await router_module._credit_once(second, payment_2, provider_txn_id="B") is False
    assert (await get_passenger(sessions)).wallet_balance == 6000
    assert (await get_payment(sessions)).provider_txn_id == "A"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "balance,has_debt,debt,expected",
    [
        (1000, False, 0, (6000, 0, False)),
        (None, None, None, (5000, 0, False)),
        (0, True, 2000, (3000, 0, False)),
        (100, True, 5000, (100, 0, False)),
        (0, True, 8000, (0, 3000, True)),
    ],
)
async def test_debt_is_paid_before_balance(api, mtn, sessions, balance, has_debt, debt, expected):
    await set_passenger(sessions, wallet_balance=balance, has_pending_debt=has_debt, debt_amount=debt)
    order_id = await topup(api)
    mtn.status = "SUCCESSFUL"
    await api.get(f"{BASE}/status/{order_id}")
    p = await get_passenger(sessions)
    assert (p.wallet_balance, p.debt_amount, p.has_pending_debt) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("override", [{"amount": "50"}, {"currency": "EUR"}, {"amount": None}])
async def test_unexpected_amount_or_currency_is_not_credited(api, mtn, sessions, override):
    order_id = await topup(api)
    mtn.status, mtn.override = "SUCCESSFUL", override
    assert (await api.get(f"{BASE}/status/{order_id}")).json()["credited"] is False
    assert (await get_passenger(sessions)).wallet_balance == 1000


@pytest.mark.asyncio
async def test_missing_passenger_does_not_consume_the_payment(api, mtn, sessions):
    await topup(api)
    async with sessions() as db:
        payment = (await db.execute(select(Mtn_momo_payments))).scalar_one()
        payment.passenger_id = 999
        await db.commit()
        assert await router_module._credit_once(db, payment, provider_txn_id="A") is False
    assert (await get_payment(sessions)).credited is False


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["NOT_ENOUGH_FUNDS", {"code": "NOT_ENOUGH_FUNDS", "message": "x"}])
async def test_failed_payment_is_not_credited(api, mtn, sessions, reason):
    order_id = await topup(api)
    mtn.status, mtn.reason = "FAILED", reason
    body = (await api.get(f"{BASE}/status/{order_id}")).json()
    assert (body["status"], body["credited"]) == ("failed", False)
    assert body["failure_reason"] == "Solde MTN MoMo insuffisant."
    assert (await get_passenger(sessions)).wallet_balance == 1000


@pytest.mark.asyncio
async def test_other_passenger_cannot_read_a_payment(api, mtn):
    order_id = await topup(api)
    other = User()
    other.id = "u2"
    api.app.dependency_overrides[get_current_user] = lambda: other
    assert (await api.get(f"{BASE}/status/{order_id}")).status_code == 404


# === Callback et reprise ===

@pytest.mark.asyncio
async def test_forged_callback_does_not_credit(api, mtn, sessions):
    order_id = await topup(api)
    forged = {"externalId": order_id, "status": "SUCCESSFUL", "amount": "5000", "currency": "XAF"}
    assert (await api.post(f"{BASE}/callback", json=forged)).status_code == 200
    assert (await get_passenger(sessions)).wallet_balance == 1000


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["POST", "PUT"])
async def test_genuine_callback_credits(api, mtn, sessions, method):
    order_id = await topup(api)
    mtn.status = "SUCCESSFUL"
    assert (await api.request(method, f"{BASE}/callback", json={"externalId": order_id})).status_code == 200
    assert (await get_passenger(sessions)).wallet_balance == 6000


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [b"", b"pas du json", b"[]", b'{"externalId": 5}', b'{"externalId": "inconnu"}', b"\xff"])
async def test_unusable_callback_is_ignored(api, mtn, content):
    assert (await api.post(f"{BASE}/callback", content=content)).status_code == 200
    assert mtn.requests == []


@pytest.mark.asyncio
async def test_reconcile_credits_forgotten_payments_once(api, mtn, sessions):
    await topup(api)
    await topup(api, 2000)
    mtn.status = "SUCCESSFUL"
    assert (await api.post(f"{BASE}/reconcile")).json() == {"credited_count": 2, "credited_amount": 7000}
    assert (await api.post(f"{BASE}/reconcile")).json() == {"credited_count": 0, "credited_amount": 0}
    assert (await get_passenger(sessions)).wallet_balance == 8000
