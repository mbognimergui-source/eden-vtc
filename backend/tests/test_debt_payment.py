"""
Tests du règlement de dette et du rechargement, sur une vraie base SQLite et
via les routes HTTP.

Avant ce correctif, un passager pouvait effacer sa dette sans rien payer :
par POST /cash-register/pay-debt, par PUT direct sur sa fiche, par un faux
appel au webhook Orange Money, ou en s'attribuant un rôle. Règle vérifiée
ici : en mode réel, solde et dette ne changent que sur confirmation d'Orange
ou validation d'espèces par un administrateur ou un agent.
"""
import os
import sys

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import models.cash_alerts  # noqa: E402,F401
from core.database import Base, get_db  # noqa: E402
from dependencies.auth import get_current_user  # noqa: E402
from models.cash_register_transactions import Cash_register_transactions  # noqa: E402
from models.company_accounts import Company_accounts  # noqa: E402
from models.orange_money_payments import Orange_money_payments  # noqa: E402
from models.passengers import Passengers  # noqa: E402
from models.user_roles import User_roles  # noqa: E402
from models.wallet_transactions import Wallet_transactions  # noqa: E402
from routers import (  # noqa: E402
    access_management,
    cash_register,
    orange_money_payment,
    passengers,
    payment_config,
    user_roles,
    wallet_transactions,
)
from schemas.auth import UserResponse  # noqa: E402
from services import orange_money  # noqa: E402

PAY = "/api/v1/cash-register/pay-debt"
CASH = "/api/v1/cash-register/pay-debt/cash"
TOPUP = "/api/v1/cash-register/simulate-topup"
ORANGE = "/api/v1/payments/orange-money"
ME = "/api/v1/entities/passengers"


class Env:
    def __init__(self, client, sessions, monkeypatch):
        self.client = client
        self.sessions = sessions
        self.monkeypatch = monkeypatch
        self.user = UserResponse(id="u1", email="", role="user")
        self.provider = {"status": "PENDING"}

    def live(self, configured=True):
        self.monkeypatch.setenv("PAYMENT_LIVE_MODE", "true")
        if configured:
            for key in orange_money.REQUIRED_ENV_KEYS:
                self.monkeypatch.setenv(key, "x")

    def login(self, user_id, role="user"):
        self.user = UserResponse(id=user_id, email="", role=role)

    async def add(self, *rows):
        async with self.sessions() as s:
            s.add_all(rows)
            await s.commit()

    async def all(self, model):
        async with self.sessions() as s:
            return (await s.execute(select(model).order_by(model.id))).scalars().all()

    async def state(self):
        """(solde, dette, bloqué, caisse)"""
        p = (await self.all(Passengers))[0]
        caisse = [a.balance for a in await self.all(Company_accounts) if a.account_type == "caisse"]
        return p.wallet_balance, p.debt_amount, p.has_pending_debt, sum(caisse)


@pytest_asyncio.fixture
async def env(tmp_path, monkeypatch):
    monkeypatch.delenv("PAYMENT_LIVE_MODE", raising=False)
    for key in orange_money.REQUIRED_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/test.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    app = FastAPI()
    for module in (
        access_management, cash_register, orange_money_payment, passengers, payment_config, user_roles, wallet_transactions
    ):
        app.include_router(module.router)

    async def _db():
        async with sessions() as session:
            yield session

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        e = Env(client, sessions, monkeypatch)
        app.dependency_overrides[get_db] = _db
        app.dependency_overrides[get_current_user] = lambda: e.user

        tokens = iter(f"MP{i}" for i in range(100))

        async def init(_client):
            return next(tokens)

        async def execute(_client, **_kwargs):
            return {"txnid": "T0"}

        async def status(_client, _pay_token):
            if isinstance(e.provider, Exception):
                raise e.provider
            return e.provider

        monkeypatch.setattr(orange_money, "init_transaction", init)
        monkeypatch.setattr(orange_money, "execute_payment", execute)
        monkeypatch.setattr(orange_money, "get_payment_status", status)

        await e.add(
            Passengers(
                user_id="u1", first_name="Awa", phone="+237690123456",
                wallet_balance=0, has_pending_debt=True, debt_amount=3000,
            )
        )
        yield e
    await engine.dispose()


UNCHANGED = (0, 3000, True, 0)


# === Mode réel : demander n'est pas payer ===

@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["mtn_momo", "cash"])
async def test_live_refuses_unproven_methods(env, method):
    env.live()
    r = await env.client.post(PAY, json={"amount": 3000, "payment_method": method})
    assert r.status_code == 400
    assert await env.state() == UNCHANGED


@pytest.mark.asyncio
async def test_live_orange_request_leaves_debt_until_confirmed_then_applies_once(env):
    env.live()
    r = await env.client.post(PAY, json={"amount": 3000, "payment_method": "orange_money"})
    assert r.status_code == 200
    assert r.json()["status"] == "pending"
    assert await env.state() == UNCHANGED

    order = r.json()["order_id"]
    r = await env.client.get(f"{ORANGE}/status/{order}")
    assert r.json()["status"] == "pending"
    assert await env.state() == UNCHANGED

    env.provider = {"status": "SUCCESSFULL", "txnid": "T1"}
    token = (await env.all(Orange_money_payments))[0].pay_token
    for _ in range(2):
        r = await env.client.get(f"{ORANGE}/status/{order}")
        assert r.json()["status"] == "successful"
        assert r.json()["remaining_debt"] == 0
        await env.client.post(f"{ORANGE}/webhook", json={"payToken": token, "status": "SUCCESSFULL"})

    assert await env.state() == (0, 0, False, 3000)
    assert [t.type for t in await env.all(Wallet_transactions)] == ["debt_payment"]
    assert len(await env.all(Cash_register_transactions)) == 1


@pytest.mark.asyncio
async def test_live_orange_partial_payment(env):
    env.live()
    order = (await env.client.post(PAY, json={"amount": 1000})).json()["order_id"]
    env.provider = {"status": "SUCCESSFULL"}
    await env.client.get(f"{ORANGE}/status/{order}")
    assert await env.state() == (0, 2000, True, 1000)


@pytest.mark.asyncio
async def test_live_orange_failure_keeps_debt(env):
    env.live()
    order = (await env.client.post(PAY, json={"amount": 3000})).json()["order_id"]
    env.provider = {"status": "FAILED", "confirmtxnmessage": "Solde insuffisant"}
    r = await env.client.get(f"{ORANGE}/status/{order}")
    assert r.json()["failure_reason"] == "Solde insuffisant"
    assert await env.state() == UNCHANGED


@pytest.mark.asyncio
async def test_two_confirmed_payments_send_surplus_to_wallet(env):
    env.live()
    orders = [(await env.client.post(PAY, json={"amount": 3000})).json()["order_id"] for _ in range(2)]
    env.provider = {"status": "SUCCESSFULL"}
    for order in orders:
        await env.client.get(f"{ORANGE}/status/{order}")
    assert await env.state() == (3000, 0, False, 3000)


@pytest.mark.asyncio
async def test_live_without_provider_refuses_instead_of_simulating(env):
    env.live(configured=False)
    assert (await env.client.post(PAY, json={"amount": 3000})).status_code == 503
    assert (await env.client.post(TOPUP, json={"amount": 5000})).status_code == 403
    assert await env.state() == UNCHANGED


# === Webhook ===

@pytest.mark.asyncio
async def test_forged_webhook_is_not_believed(env):
    env.live()
    await env.client.post(PAY, json={"amount": 3000})
    token = (await env.all(Orange_money_payments))[0].pay_token
    r = await env.client.post(f"{ORANGE}/webhook", json={"payToken": token, "status": "SUCCESSFULL"})
    assert r.status_code == 200
    assert await env.state() == UNCHANGED


@pytest.mark.asyncio
async def test_webhook_applies_when_orange_confirms_and_survives_outage(env):
    env.live()
    await env.client.post(PAY, json={"amount": 3000})
    token = (await env.all(Orange_money_payments))[0].pay_token
    body = {"payToken": token, "status": "SUCCESSFULL"}

    env.provider = orange_money.OrangeMoneyError("indisponible")
    assert (await env.client.post(f"{ORANGE}/webhook", json=body)).status_code == 200
    assert await env.state() == UNCHANGED

    env.provider = {"status": "SUCCESSFULL"}
    await env.client.post(f"{ORANGE}/webhook", json=body)
    assert await env.state() == (0, 0, False, 3000)


# === Espèces ===

@pytest.mark.asyncio
async def test_passenger_cannot_validate_cash(env):
    env.live()
    r = await env.client.post(CASH, json={"passenger_id": 1, "amount": 3000, "receipt_number": "R1"})
    assert r.status_code == 403
    assert (await env.client.get("/api/v1/cash-register/debt?phone=690123456")).status_code == 403
    assert await env.state() == UNCHANGED


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["agent", "admin"])
async def test_staff_validates_cash_once_per_receipt(env, role):
    env.live()
    await env.add(User_roles(user_id="staff", role=role, is_active=True))
    env.login("staff")

    found = (await env.client.get("/api/v1/cash-register/debt?phone=690123456")).json()["passengers"]
    assert [(p["id"], p["debt_amount"]) for p in found] == [(1, 3000)]

    body = {"passenger_id": 1, "amount": 1000, "receipt_number": "r-1"}
    assert (await env.client.post(CASH, json=body)).status_code == 200
    assert (await env.client.post(CASH, json={**body, "receipt_number": " R-1 "})).status_code == 409
    assert await env.state() == (0, 2000, True, 1000)
    assert "staff" in (await env.all(Cash_register_transactions))[0].description


@pytest.mark.asyncio
async def test_cash_rules(env):
    env.login("root", role="admin")
    base = {"passenger_id": 1, "amount": 3000, "receipt_number": "R1"}
    assert (await env.client.post(CASH, json={**base, "amount": 3001})).status_code == 400
    assert (await env.client.post(CASH, json={**base, "receipt_number": "  "})).status_code == 422
    assert (await env.client.post(CASH, json={**base, "passenger_id": 9})).status_code == 404

    await env.add(
        User_roles(user_id="u1", role="agent", is_active=True),
        User_roles(user_id="old", role="agent", is_active=False),
    )
    for user in ("u1", "old"):  # sa propre dette ; rôle révoqué
        env.login(user)
        assert (await env.client.post(CASH, json=base)).status_code == 403
    assert await env.state() == UNCHANGED


# === Contournements ===

@pytest.mark.asyncio
async def test_passenger_cannot_edit_balance_or_debt(env):
    for fields in ({"debt_amount": 0}, {"has_pending_debt": False}, {"wallet_balance": 999999}):
        assert (await env.client.put(f"{ME}/1", json=fields)).status_code == 403
        batch = {"items": [{"id": 1, "updates": fields}]}
        assert (await env.client.put(f"{ME}/batch", json=batch)).status_code == 403
    new = {"first_name": "B", "phone": "+237690000000", "wallet_balance": 5000}
    assert (await env.client.post(ME, json=new)).status_code == 403
    assert (await env.client.post(f"{ME}/batch", json={"items": [new]})).status_code == 403
    assert (await env.client.delete(f"{ME}/1")).status_code == 409
    assert (await env.client.request("DELETE", f"{ME}/batch", json={"ids": [1]})).status_code == 409
    assert await env.state() == UNCHANGED

    assert (await env.client.put(f"{ME}/1", json={"city": "Douala"})).status_code == 200


@pytest.mark.asyncio
async def test_passenger_cannot_grant_role_or_forge_history(env):
    role = {"role": "agent", "is_active": True, "granted_by": "x", "permissions": "{}"}
    assert (await env.client.post("/api/v1/entities/user_roles", json=role)).status_code == 403
    assert (await env.client.post("/api/v1/access/assign-single-role?role=agent")).status_code == 403
    tx = {"amount": 3000, "type": "debt_payment"}
    assert (await env.client.post("/api/v1/entities/wallet_transactions", json=tx)).status_code == 403


@pytest.mark.asyncio
async def test_admin_can_assign_agent_role(env):
    await env.add(User_roles(user_id="boss", role="admin", is_active=True, granted_by="x", permissions="{}"))
    env.login("boss")
    r = await env.client.post("/api/v1/access/assign-role", json={"target_user_id": "staff", "role": "agent"})
    assert r.status_code == 200


# === Mode test ===

@pytest.mark.asyncio
async def test_simulated_debt_payment_is_labelled(env):
    r = await env.client.post(PAY, json={"amount": 9000, "payment_method": "cash"})
    assert r.json()["simulated"] is True
    assert "Mode test" in r.json()["message"]
    assert await env.state() == (0, 0, False, 3000)
    assert (await env.all(Wallet_transactions))[0].description.startswith("[TEST]")
    assert (await env.all(Cash_register_transactions))[0].description.startswith("[TEST]")


@pytest.mark.asyncio
async def test_simulated_topup_pays_debt_first_and_is_blocked_live(env):
    r = await env.client.post(TOPUP, json={"amount": 5000})
    assert r.json()["simulated"] is True
    assert await env.state() == (2000, 0, False, 3000)  # la dette réglée entre en caisse
    assert (await env.all(Wallet_transactions))[0].description.startswith("[TEST]")

    env.live()
    assert (await env.client.post(TOPUP, json={"amount": 5000})).status_code == 403
    assert (await env.state())[0] == 2000


@pytest.mark.asyncio
async def test_admin_topup_and_accounts_work(env):
    """/topup échouait toujours (user_id inexistant sur Wallet_transactions)."""
    env.login("root", role="admin")
    r = await env.client.post(
        "/api/v1/cash-register/topup", json={"passenger_id": 1, "amount": 2000, "payment_method": "cash"}
    )
    assert r.status_code == 200, r.text
    r = await env.client.get("/api/v1/cash-register/accounts")
    assert r.json()["real_encours_wallets"] == 2000
    assert len(await env.all(Company_accounts)) == 2
