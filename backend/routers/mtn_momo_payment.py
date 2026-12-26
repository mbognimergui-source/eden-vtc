# @File: backend/routers/mtn_momo_payment.py
# @Desc: Rechargement de portefeuille via MTN MoMo (Collection / RequestToPay)
"""
Paiement réel du portefeuille passager via MTN MoMo.

Le portefeuille n'est crédité que sur la réponse de MTN à NOTRE requête de
statut, authentifiée par nos clés. Ni le client, ni le callback public ne
sont crus sur parole : le callback déclenche seulement une vérification.

Tant que `PAYMENT_LIVE_MODE` n'est pas activé et MTN MoMo configuré, ces
endpoints refusent la requête (503).
"""

import json
import logging
import os
import uuid
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import and_, case, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from dependencies.auth import get_current_user
from models.mtn_momo_payments import Mtn_momo_payments
from models.passengers import Passengers
from models.wallet_transactions import Wallet_transactions
from schemas.auth import UserResponse
from services import mtn_momo

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/payments/mtn-momo", tags=["mtn-momo-payment"])

MIN_TOPUP_AMOUNT = 500
MAX_TOPUP_AMOUNT = 500_000
HTTP_TIMEOUT_SECONDS = 20.0
RECONCILE_LIMIT = 5

# Le client a 5 minutes pour valider. Au-delà de ce délai (avec marge), une
# référence toujours inconnue de MTN correspond à une demande jamais arrivée.
UNKNOWN_REFERENCE_GRACE = timedelta(minutes=10)


class TopupRequest(BaseModel):
    amount: int = Field(..., gt=0)


class TopupResponse(BaseModel):
    order_id: str
    status: str
    message: str


class PaymentStatusResponse(BaseModel):
    order_id: str
    status: str
    amount: int
    credited: bool
    new_balance: Optional[int] = None
    failure_reason: Optional[str] = None


class ReconcileResponse(BaseModel):
    credited_count: int
    credited_amount: int


def _ensure_live_and_configured() -> None:
    live_requested = os.environ.get("PAYMENT_LIVE_MODE", "").strip().lower() in {"1", "true", "yes", "on"}
    if not live_requested:
        raise HTTPException(
            status_code=503,
            detail="Le paiement réel n'est pas activé (PAYMENT_LIVE_MODE). Utilisez le rechargement simulé.",
        )
    if not mtn_momo.is_configured():
        missing = ", ".join(mtn_momo.missing_config_keys())
        raise HTTPException(
            status_code=503,
            detail=f"MTN MoMo n'est pas complètement configuré (variables manquantes : {missing}).",
        )


async def _get_passenger(db: AsyncSession, current_user: UserResponse) -> Passengers:
    result = await db.execute(select(Passengers).where(Passengers.user_id == current_user.id))
    passenger = result.scalar_one_or_none()
    if not passenger:
        raise HTTPException(status_code=404, detail="Profil passager introuvable.")
    return passenger


async def _mark_failed(db: AsyncSession, payment: Mtn_momo_payments, reason: str) -> None:
    """Passe un paiement en échec, sauf s'il a été confirmé entre-temps."""
    await db.execute(
        update(Mtn_momo_payments)
        .where(
            Mtn_momo_payments.id == payment.id,
            Mtn_momo_payments.status == "pending",
            Mtn_momo_payments.credited.is_(False),
        )
        .values(status="failed", failure_reason=reason)
        .execution_options(synchronize_session=False)
    )
    await db.commit()
    await db.refresh(payment)


async def _credit_once(db: AsyncSession, payment: Mtn_momo_payments, *, provider_txn_id: Optional[str]) -> bool:
    """Crédite le portefeuille une seule fois. Retourne True si cet appel a
    effectué le crédit.

    Réclamation du paiement, nouveau solde et ligne d'historique sont dans la
    même transaction. Le solde est calculé par la base elle-même : ce crédit
    n'écrase pas un mouvement de solde enregistré juste avant lui."""
    claim = await db.execute(
        update(Mtn_momo_payments)
        .where(Mtn_momo_payments.id == payment.id, Mtn_momo_payments.credited.is_(False))
        .values(status="successful", credited=True, provider_txn_id=provider_txn_id, failure_reason=None)
        .execution_options(synchronize_session=False)
    )
    if claim.rowcount == 0:
        await db.rollback()
        await db.refresh(payment)
        return False

    amount = payment.amount
    balance = func.coalesce(Passengers.wallet_balance, 0)
    debt = func.coalesce(Passengers.debt_amount, 0)
    has_debt = and_(Passengers.has_pending_debt.is_(True), debt > 0)

    # La dette est épongée en premier, le reste va au solde.
    credited = await db.execute(
        update(Passengers)
        .where(Passengers.id == payment.passenger_id)
        .values(
            wallet_balance=case(
                (and_(has_debt, debt >= amount), balance),
                (has_debt, balance + amount - debt),
                else_=balance + amount,
            ),
            debt_amount=case(
                (and_(has_debt, debt > amount), debt - amount),
                (has_debt, 0),
                else_=debt,
            ),
            has_pending_debt=and_(has_debt, debt > amount),
        )
        .execution_options(synchronize_session=False)
    )
    if credited.rowcount == 0:
        # Ne pas marquer "crédité" un paiement qui ne l'a pas été.
        await db.rollback()
        await db.refresh(payment)
        logger.error("Passager %s introuvable : paiement %s non crédité", payment.passenger_id, payment.order_id)
        return False

    db.add(
        Wallet_transactions(
            passenger_id=payment.passenger_id,
            amount=amount,
            type="topup",
            payment_method="mtn_momo",
            reference=payment.reference_id,
            description=f"Rechargement MTN MoMo (order {payment.order_id})",
        )
    )
    await db.commit()
    await db.refresh(payment)
    return True


def _matches_payment(data: dict[str, Any], payment: Mtn_momo_payments) -> bool:
    """Vérifie que MTN confirme bien CE montant, dans CETTE devise."""
    try:
        same_amount = Decimal(str(data.get("amount"))) == payment.amount
    except InvalidOperation:
        return False
    return same_amount and data.get("currency") == payment.currency


def _is_older_than_grace(payment: Mtn_momo_payments) -> bool:
    created_at = payment.created_at
    return datetime.now(created_at.tzinfo) - created_at > UNKNOWN_REFERENCE_GRACE


async def _refresh_from_mtn(db: AsyncSession, payment: Mtn_momo_payments) -> bool:
    """Demande à MTN le statut d'un paiement en attente et l'applique.
    Retourne True si cet appel a crédité le portefeuille."""
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS) as client:
        try:
            data = await mtn_momo.get_payment_status(client, payment.reference_id)
        except mtn_momo.MtnMomoError as exc:
            if exc.mtn_status == 404:
                if _is_older_than_grace(payment):
                    await _mark_failed(db, payment, "La demande n'est pas parvenue à MTN MoMo.")
                return False
            raise

    provider_status = data.get("status")
    if provider_status == mtn_momo.STATUS_SUCCESSFUL:
        if not _matches_payment(data, payment):
            logger.error(
                "Paiement MTN MoMo %s confirmé avec un montant inattendu (%s %s au lieu de %s %s) : non crédité",
                payment.order_id, data.get("amount"), data.get("currency"), payment.amount, payment.currency,
            )
            return False
        return await _credit_once(db, payment, provider_txn_id=data.get("financialTransactionId"))
    if provider_status == mtn_momo.STATUS_FAILED:
        await _mark_failed(db, payment, mtn_momo.failure_message(data.get("reason")))
    return False


@router.post("/topup", response_model=TopupResponse)
async def initiate_topup(
    data: TopupRequest,
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_current_user),
):
    """Démarre un rechargement : le client reçoit une invite sur son téléphone."""
    _ensure_live_and_configured()

    if data.amount < MIN_TOPUP_AMOUNT or data.amount > MAX_TOPUP_AMOUNT:
        raise HTTPException(
            status_code=422,
            detail=f"Montant invalide. Doit être compris entre {MIN_TOPUP_AMOUNT} et {MAX_TOPUP_AMOUNT} FCFA.",
        )

    passenger = await _get_passenger(db, current_user)
    msisdn = mtn_momo.to_msisdn(passenger.phone)
    if len(msisdn) != 12 or not msisdn.startswith("2376"):
        raise HTTPException(
            status_code=422,
            detail="Numéro de téléphone invalide pour un paiement MTN MoMo (format attendu : +237 6XX XX XX XX).",
        )

    payment = Mtn_momo_payments(
        passenger_id=passenger.id,
        order_id=f"EDENVTC-{uuid.uuid4().hex[:16].upper()}",
        reference_id=str(uuid.uuid4()),
        msisdn=msisdn,
        amount=data.amount,
        currency=mtn_momo.currency(),
        status="pending",
        credited=False,
    )
    db.add(payment)
    await db.commit()

    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS) as client:
        try:
            await mtn_momo.request_to_pay(
                client,
                reference_id=payment.reference_id,
                msisdn=msisdn,
                amount=payment.amount,
                order_id=payment.order_id,
            )
        except mtn_momo.MtnMomoError as exc:
            logger.error("Rechargement MTN MoMo %s : %s", payment.order_id, exc.message)
            if not exc.uncertain:
                await _mark_failed(db, payment, exc.message)
                raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
            # Sort inconnu : le paiement reste "pending", le suivi de statut
            # tranchera. Le déclarer échoué inciterait à payer deux fois.

    return TopupResponse(
        order_id=payment.order_id,
        status="pending",
        message="Confirmez le paiement sur votre téléphone MTN MoMo.",
    )


@router.get("/status/{order_id}", response_model=PaymentStatusResponse)
async def check_topup_status(
    order_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_current_user),
):
    """Retourne, après vérification auprès de MTN, le statut d'un rechargement."""
    passenger = await _get_passenger(db, current_user)
    result = await db.execute(
        select(Mtn_momo_payments).where(
            Mtn_momo_payments.order_id == order_id,
            Mtn_momo_payments.passenger_id == passenger.id,
        )
    )
    payment = result.scalar_one_or_none()
    if not payment:
        raise HTTPException(status_code=404, detail="Paiement introuvable.")

    if payment.status == "pending":
        _ensure_live_and_configured()
        try:
            await _refresh_from_mtn(db, payment)
        except mtn_momo.MtnMomoError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

    new_balance = None
    if payment.credited:
        balance_result = await db.execute(
            select(Passengers.wallet_balance).where(Passengers.id == payment.passenger_id)
        )
        new_balance = balance_result.scalar_one_or_none()

    return PaymentStatusResponse(
        order_id=payment.order_id,
        status=payment.status,
        amount=payment.amount,
        credited=payment.credited,
        new_balance=new_balance,
        failure_reason=payment.failure_reason,
    )


@router.post("/reconcile", response_model=ReconcileResponse)
async def reconcile_pending_topups(
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_current_user),
):
    """Reprend les rechargements restés en attente du passager connecté.

    MTN n'envoie son callback qu'une fois, sans relance. Sans cette reprise,
    un client qui valide après avoir fermé l'application serait débité sans
    jamais être crédité."""
    _ensure_live_and_configured()
    passenger = await _get_passenger(db, current_user)
    result = await db.execute(
        select(Mtn_momo_payments)
        .where(Mtn_momo_payments.passenger_id == passenger.id, Mtn_momo_payments.status == "pending")
        .order_by(Mtn_momo_payments.id.desc())
        .limit(RECONCILE_LIMIT)
    )

    credited_count = credited_amount = 0
    for payment in result.scalars().all():
        try:
            if await _refresh_from_mtn(db, payment):
                credited_count += 1
                credited_amount += payment.amount
        except mtn_momo.MtnMomoError as exc:
            logger.warning("Reprise MTN MoMo interrompue : %s", exc.message)
            break
    return ReconcileResponse(credited_count=credited_count, credited_amount=credited_amount)


@router.api_route("/callback", methods=["POST", "PUT"])
async def mtn_momo_callback(request: Request, db: AsyncSession = Depends(get_db)):
    """Callback `X-Callback-Url` (MTN utilise POST ou PUT).

    Endpoint public : son contenu n'est jamais cru. Il sert uniquement à
    retrouver le paiement via `externalId`, dont le statut est ensuite demandé
    à MTN. Répond toujours 200, MTN ne relançant pas."""
    try:
        body = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        body = None
    order_id = body.get("externalId") if isinstance(body, dict) else None
    if not isinstance(order_id, str) or not mtn_momo.is_configured():
        return {"received": True}

    result = await db.execute(select(Mtn_momo_payments).where(Mtn_momo_payments.order_id == order_id))
    payment = result.scalar_one_or_none()
    if payment and payment.status == "pending":
        try:
            await _refresh_from_mtn(db, payment)
        except mtn_momo.MtnMomoError as exc:
            logger.error("Vérification après callback MTN MoMo impossible pour %s : %s", order_id, exc.message)
    return {"received": True}
