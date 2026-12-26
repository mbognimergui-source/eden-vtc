"""
Tests de la caisse : qui peut lire ou écrire les comptes, et ce qui y entre.

Règle vérifiée : la caisse ne contient que l'argent réellement reçu. Une dette
n'y entre pas en fin de course, mais une seule fois, quand elle est réglée,
quel que soit le canal (règlement direct ou rechargement).
"""
import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import models.cash_alerts  # noqa: F401
import models.drivers  # noqa: F401
from core.database import Base, get_db
from dependencies.auth import get_current_user
from models.cash_register_transactions import Cash_register_transactions
from models.company_accounts import Company_accounts
from models.passengers import Passengers
from models.rides import Rides
from models.wallet_transactions import Wallet_transactions
from routers import cash_alerts, cash_register, cash_register_transactions, company_accounts, wallet_transactions
from schemas.auth import UserResponse
from services import orange_money, pricing
from services.ride_completion import complete_ride_and_transfer

REGISTER = "/api/v1/cash-register"
HISTORY = "/api/v1/entities/wallet_transactions"
RIDE_PRICE = 4000


class Env:
    def __init__(self, client, sessions):
        self.client = client
        self.sessions = sessions
        self.user = UserResponse(id="u1", email="", role="user")

    def login(self, user_id, role="user"):
        self.user = UserResponse(id=user_id, email="", role=role)

    async def add(self, *rows):
        async with self.sessions() as s:
            s.add_all(rows)
            await s.commit()

    async def all(self, model):
        async with self.sessions() as s:
            return (await s.execute(select(model).order_by(model.id))).scalars().all()

    async def ride(self, ride_id=1):
        await self.add(Rides(id=ride_id, passenger_id=1, status="in_progress", pickup_address="A", destination_address="B"))
        async with self.sessions() as s:
            result = await complete_ride_and_transfer(s, ride_id)
            await s.commit()
        return result

    async def state(self):
        """(solde, dette, caisse)"""
        p = (await self.all(Passengers))[0]
        caisse = sum(a.balance for a in await self.all(Company_accounts) if a.account_type == "caisse")
        journal = sum(
            t.amount for t in await self.all(Cash_register_transactions)
            if t.account_type == "caisse" and t.operation == "credit"
        )
        assert journal == caisse, "le journal doit expliquer le solde de la caisse"
        return p.wallet_balance, p.debt_amount, caisse


@pytest_asyncio.fixture
async def env(tmp_path, monkeypatch):
    monkeypatch.delenv("PAYMENT_LIVE_MODE", raising=False)
    for key in orange_money.REQUIRED_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)

    async def quote(_db, _ride):
        return {"amount": RIDE_PRICE, "breakdown": {}}

    monkeypatch.setattr(pricing, "quote_price_for_ride", quote)

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/test.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    app = FastAPI()
    for module in (cash_alerts, cash_register, cash_register_transactions, company_accounts, wallet_transactions):
        app.include_router(module.router)

    async def _db():
        async with sessions() as session:
            yield session

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        e = Env(client, sessions)
        app.dependency_overrides[get_db] = _db
        app.dependency_overrides[get_current_user] = lambda: e.user
        await e.add(
            Passengers(user_id="u1", first_name="Awa", phone="+237690000001", wallet_balance=1000, has_pending_debt=False, debt_amount=0),
            Passengers(user_id="u2", first_name="Ben", phone="+237690000002", wallet_balance=0, has_pending_debt=False, debt_amount=0),
        )
        yield e
    await engine.dispose()


# === Accès ===

ACCOUNT = {"account_type": "caisse", "balance": 1, "label": "x", "last_updated_reason": "x"}
ENTRY = {
    "account_type": "caisse", "operation": "credit", "amount": 1,
    "ride_id": 1, "passenger_id": 1, "description": "x", "balance_after": 1,
}


@pytest.mark.asyncio
@pytest.mark.parametrize("entity,payload", [("company_accounts", ACCOUNT), ("cash_register_transactions", ENTRY)])
async def test_cash_tables_are_admin_only(env, entity, payload):
    base = f"/api/v1/entities/{entity}"
    calls = [
        ("GET", base, None),
        ("GET", f"{base}/all", None),
        ("GET", f"{base}/1", None),
        ("POST", base, payload),
        ("POST", f"{base}/batch", {"items": [payload]}),
        ("PUT", f"{base}/batch", {"items": [{"id": 1, "updates": payload}]}),
        ("PUT", f"{base}/1", payload),
        ("DELETE", f"{base}/batch", {"ids": [1]}),
        ("DELETE", f"{base}/1", None),
    ]
    for method, url, body in calls:
        r = await env.client.request(method, url, json=body)
        assert r.status_code == 403, f"{method} {url} -> {r.status_code}"

    env.login("root", role="admin")
    assert (await env.client.post(base, json=payload)).status_code == 201
    assert (await env.client.get(base)).json()["total"] == 1


@pytest.mark.asyncio
async def test_cash_alerts_are_admin_only(env):
    base = "/api/v1/cash-alerts"
    calls = [
        ("GET", "/alerts"), ("GET", "/stats"), ("GET", "/thresholds"),
        ("POST", "/alerts/1/read"), ("POST", "/alerts/1/resolve"), ("POST", "/alerts/read-all"),
    ]
    for method, path in calls:
        r = await env.client.request(method, base + path, json={} if method == "POST" else None)
        assert r.status_code == 403, f"{method} {path} -> {r.status_code}"
    env.login("root", role="admin")
    assert (await env.client.get(f"{base}/alerts")).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["", "/all"])
async def test_wallet_history_is_private(env, path):
    await env.add(
        Wallet_transactions(passenger_id=1, amount=10, type="topup"),
        Wallet_transactions(passenger_id=2, amount=20, type="topup"),
    )
    for query in (None, '{"passenger_id": 2}', '{"passenger_id": {"$gte": 0}}'):
        r = await env.client.get(HISTORY + path, params={"query": query} if query else None)
        assert all(i["passenger_id"] == 1 for i in r.json()["items"]), query
        assert r.json()["total"] == len(r.json()["items"])
    assert (await env.client.get(HISTORY + path)).json()["total"] == 1

    env.login("inconnu")
    assert (await env.client.get(HISTORY + path)).json()["total"] == 0
    env.login("root", role="admin")
    assert (await env.client.get(HISTORY + path)).json()["total"] == 2


@pytest.mark.asyncio
async def test_single_wallet_transaction_is_private(env):
    await env.add(
        Wallet_transactions(passenger_id=1, amount=10, type="topup"),
        Wallet_transactions(passenger_id=2, amount=20, type="topup"),
    )
    assert (await env.client.get(f"{HISTORY}/1")).status_code == 200
    assert (await env.client.get(f"{HISTORY}/2")).status_code == 404
    env.login("root", role="admin")
    assert (await env.client.get(f"{HISTORY}/2")).status_code == 200


# === Une dette n'entre qu'une fois en caisse ===

@pytest.mark.asyncio
async def test_ride_credits_only_what_was_debited(env):
    result = await env.ride()
    assert result["payment"]["amount"] == RIDE_PRICE
    assert result["payment"]["debt_created"] == 3000
    assert await env.state() == (0, 3000, 1000)


@pytest.mark.asyncio
async def test_fully_paid_ride_is_unchanged(env):
    async with env.sessions() as s:
        (await s.get(Passengers, 1)).wallet_balance = 10000
        await s.commit()
    await env.ride()
    assert await env.state() == (6000, 0, 4000)


@pytest.mark.asyncio
async def test_ride_without_balance_credits_nothing(env):
    async with env.sessions() as s:
        (await s.get(Passengers, 1)).wallet_balance = 0
        await s.commit()
    await env.ride()
    assert await env.state() == (0, 4000, 0)
    assert await env.all(Cash_register_transactions) == []


@pytest.mark.asyncio
async def test_direct_settlement_counts_debt_once(env):
    await env.ride()
    r = await env.client.post(f"{REGISTER}/pay-debt", json={"amount": 3000})
    assert r.status_code == 200, r.text
    assert await env.state() == (0, 0, RIDE_PRICE)


@pytest.mark.asyncio
async def test_topup_settlement_counts_debt_once(env):
    await env.ride()
    r = await env.client.post(f"{REGISTER}/simulate-topup", json={"amount": 5000})
    assert r.status_code == 200, r.text
    assert await env.state() == (2000, 0, RIDE_PRICE)


@pytest.mark.asyncio
async def test_admin_validation_follows_the_same_rule_once(env):
    await env.add(Rides(id=7, passenger_id=1, status="completed", pickup_address="A", destination_address="B"))
    env.login("root", role="admin")
    body = {"ride_id": 7, "passenger_id": 1, "amount": 4000}
    r = await env.client.post(f"{REGISTER}/validate-ride-payment", json=body)
    assert r.status_code == 200, r.text
    assert await env.state() == (0, 3000, 1000)

    assert (await env.client.post(f"{REGISTER}/validate-ride-payment", json=body)).status_code == 409
    assert await env.state() == (0, 3000, 1000)


@pytest.mark.asyncio
async def test_summary_reports_old_entries_without_changing_them(env):
    """Une course enregistrée avec l'ancienne règle : 4 000 en caisse, 1 000 débités."""
    await env.add(
        Company_accounts(account_type="caisse", balance=4000, label="Compte Caisse"),
        Cash_register_transactions(
            account_type="encours", operation="debit", amount=1000, ride_id=9, description="x", balance_after=0
        ),
        Cash_register_transactions(
            account_type="caisse", operation="credit", amount=4000, ride_id=9,
            description="Recette validée course #9", balance_after=4000,
        ),
    )
    await env.ride()  # nouvelle règle : aucun écart supplémentaire
    env.login("root", role="admin")
    r = (await env.client.get(f"{REGISTER}/summary")).json()
    assert r["uncollected_ride_credits"] == 3000
    assert r["caisse"] == 5000
