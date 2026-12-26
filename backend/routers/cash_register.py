# @File: backend/routers/cash_register.py
# @Desc: Gestion de la caisse centralisée EDEN VTC
# Deux comptes : "encours" (soldes wallets clients) et "caisse" (recettes validées)
# Reversement automatique à chaque validation de commande
import logging
import uuid
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from dependencies.auth import get_current_user, get_admin_user
from models.cash_register_transactions import Cash_register_transactions
from models.passengers import Passengers
from models.wallet_transactions import Wallet_transactions
from models.rides import Rides
from models.user_roles import User_roles
from routers.orange_money_payment import MAX_TOPUP_AMOUNT, MIN_TOPUP_AMOUNT, start_payment
from routers.payment_config import payment_live_requested
from schemas.auth import UserResponse
from services.orange_money import to_local_msisdn
from services.wallet import apply_debt_payment, apply_topup, get_or_create_account, lock_passenger, record_transaction

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/cash-register", tags=["cash_register"])


# === Schemas ===

class TopupRequest(BaseModel):
    """Rechargement wallet passager → crédite le compte encours"""
    passenger_id: int
    amount: int
    payment_method: str = "orange_money"
    reference: Optional[str] = None


class RidePaymentRequest(BaseModel):
    """Validation d'une course → débite encours, crédite caisse"""
    ride_id: int
    amount: int
    passenger_id: int


class ManualCashEntry(BaseModel):
    """Entrée manuelle en caisse (paiement cash direct)"""
    amount: int
    description: str
    ride_id: Optional[int] = None
    passenger_id: Optional[int] = None


# === Endpoints ===

@router.get("/accounts")
async def get_accounts(
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_admin_user),
):
    """
    Retourne les soldes des deux comptes : encours et caisse.
    Calcule aussi le total encours réel (somme des wallets clients).
    """
    try:
        # Get both accounts
        encours = await get_or_create_account(db, "encours")
        caisse = await get_or_create_account(db, "caisse")

        # Calculate real encours from passenger wallets
        wallet_sum_result = await db.execute(
            select(func.coalesce(func.sum(Passengers.wallet_balance), 0))
        )
        real_encours = wallet_sum_result.scalar() or 0

        # Sync encours account with real wallet sum
        if encours.balance != real_encours:
            encours.balance = real_encours
            encours.last_updated_reason = "Synchronisation avec soldes wallets"
        await db.commit()

        return {
            "accounts": [
                {
                    "id": encours.id,
                    "type": "encours",
                    "label": encours.label,
                    "balance": encours.balance,
                    "description": "Somme des soldes des portefeuilles clients",
                    "last_updated_reason": encours.last_updated_reason,
                    "updated_at": str(encours.updated_at) if encours.updated_at else None,
                },
                {
                    "id": caisse.id,
                    "type": "caisse",
                    "label": caisse.label,
                    "balance": caisse.balance,
                    "description": "Recettes reversées après validation des commandes",
                    "last_updated_reason": caisse.last_updated_reason,
                    "updated_at": str(caisse.updated_at) if caisse.updated_at else None,
                },
            ],
            "total": encours.balance + caisse.balance,
            "real_encours_wallets": real_encours,
        }
    except Exception as e:
        logger.error(f"Error getting accounts: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/topup")
async def process_topup(
    data: TopupRequest,
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_admin_user),
):
    """
    Rechargement wallet passager (opération caissier/admin : crédite un
    passenger_id arbitraire — jamais accessible aux passagers eux-mêmes,
    qui rechargent via le flux Orange Money ou le wallet simulé).
    → Crédite le wallet du passager
    → Crédite le compte encours (l'argent est dans le système)
    """
    try:
        if data.amount <= 0:
            raise HTTPException(status_code=400, detail="Le montant doit être positif")

        # Get passenger
        passenger_result = await db.execute(
            select(Passengers).where(Passengers.id == data.passenger_id)
        )
        passenger = passenger_result.scalar_one_or_none()
        if not passenger:
            raise HTTPException(status_code=404, detail="Passager introuvable")

        # Credit passenger wallet
        passenger.wallet_balance = (passenger.wallet_balance or 0) + data.amount

        # Credit encours account
        encours = await get_or_create_account(db, "encours")
        encours.balance = (encours.balance or 0) + data.amount
        encours.last_updated_reason = f"Rechargement wallet passager #{data.passenger_id}"

        # Record wallet transaction
        wallet_txn = Wallet_transactions(
            passenger_id=data.passenger_id,
            amount=data.amount,
            type="topup",
            payment_method=data.payment_method,
            reference=data.reference or f"TOPUP-{data.passenger_id}-{data.amount}",
            description=f"Rechargement {data.amount} FCFA via {data.payment_method}",
        )
        db.add(wallet_txn)

        # Record cash register transaction
        await record_transaction(
            db,
            account_type="encours",
            operation="credit",
            amount=data.amount,
            description=f"Rechargement wallet passager #{data.passenger_id} via {data.payment_method}",
            balance_after=encours.balance,
            passenger_id=data.passenger_id,
        )

        # Alerte pour rechargement important (> 100 000 FCFA)
        if data.amount >= 100000:
            try:
                from routers.cash_alerts import create_cash_alert
                await create_cash_alert(
                    db,
                    alert_type="large_transaction",
                    severity="info",
                    title="Rechargement important",
                    message=f"Rechargement de {data.amount} FCFA par passager #{data.passenger_id} via {data.payment_method}",
                    amount=data.amount,
                    passenger_id=data.passenger_id,
                    details={"payment_method": data.payment_method, "encours_balance": encours.balance},
                )
            except Exception as alert_err:
                logger.warning(f"Erreur alerte topup: {alert_err}")

        await db.commit()

        return {
            "success": True,
            "message": f"Rechargement de {data.amount} FCFA effectué",
            "wallet_balance": passenger.wallet_balance,
            "encours_balance": encours.balance,
        }
    except HTTPException:
        raise
    except Exception as e:
        await db.rollback()
        logger.error(f"Error processing topup: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/validate-ride-payment")
async def validate_ride_payment(
    data: RidePaymentRequest,
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_admin_user),
):
    """
    Validation d'une commande (course terminée) — opération caissier/admin :
    débite un passenger_id et un montant arbitraires, jamais accessible aux
    passagers eux-mêmes.
    → Débite le wallet du passager (compte encours diminue)
    → Crédite le compte caisse (recette validée)
    C'est le transfert encours → caisse.
    """
    try:
        if data.amount <= 0:
            raise HTTPException(status_code=400, detail="Le montant doit être positif")

        # Get passenger
        passenger_result = await db.execute(
            select(Passengers).where(Passengers.id == data.passenger_id)
        )
        passenger = passenger_result.scalar_one_or_none()
        if not passenger:
            raise HTTPException(status_code=404, detail="Passager introuvable")

        # Get ride
        ride_result = await db.execute(
            select(Rides).where(Rides.id == data.ride_id)
        )
        ride = ride_result.scalar_one_or_none()
        if not ride:
            raise HTTPException(status_code=404, detail="Course introuvable")

        # Debit passenger wallet
        wallet_balance = passenger.wallet_balance or 0
        actual_debit = min(data.amount, wallet_balance)
        debt_amount = data.amount - actual_debit

        passenger.wallet_balance = wallet_balance - actual_debit
        if debt_amount > 0:
            passenger.has_pending_debt = True
            passenger.debt_amount = (passenger.debt_amount or 0) + debt_amount

        # Update ride payment status
        ride.final_price = data.amount
        ride.payment_status = "paid" if debt_amount == 0 else "debt"

        # Debit encours account (money leaves client wallets)
        encours = await get_or_create_account(db, "encours")
        encours.balance = max(0, (encours.balance or 0) - actual_debit)
        encours.last_updated_reason = f"Paiement course #{data.ride_id}"

        # Credit caisse account (revenue validated)
        caisse = await get_or_create_account(db, "caisse")
        caisse.balance = (caisse.balance or 0) + data.amount
        caisse.last_updated_reason = f"Recette course #{data.ride_id}"

        # Record wallet debit transaction
        wallet_txn = Wallet_transactions(
            passenger_id=data.passenger_id,
            amount=actual_debit,
            type="debit",
            reference=f"RIDE-{data.ride_id}",
            description=f"Paiement course #{data.ride_id} - {data.amount} FCFA",
        )
        db.add(wallet_txn)

        # Record cash register transactions
        await record_transaction(
            db,
            account_type="encours",
            operation="debit",
            amount=actual_debit,
            description=f"Débit wallet pour course #{data.ride_id}",
            balance_after=encours.balance,
            ride_id=data.ride_id,
            passenger_id=data.passenger_id,
        )
        await record_transaction(
            db,
            account_type="caisse",
            operation="credit",
            amount=data.amount,
            description=f"Recette validée course #{data.ride_id}",
            balance_after=caisse.balance,
            ride_id=data.ride_id,
            passenger_id=data.passenger_id,
        )

        await db.commit()

        return {
            "success": True,
            "message": f"Paiement de {data.amount} FCFA validé pour la course #{data.ride_id}",
            "ride_id": data.ride_id,
            "amount_debited": actual_debit,
            "debt_created": debt_amount,
            "wallet_balance": passenger.wallet_balance,
            "encours_balance": encours.balance,
            "caisse_balance": caisse.balance,
        }
    except HTTPException:
        raise
    except Exception as e:
        await db.rollback()
        logger.error(f"Error validating ride payment: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/cash-entry")
async def manual_cash_entry(
    data: ManualCashEntry,
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_admin_user),
):
    """
    Entrée manuelle en caisse (paiement cash direct, sans wallet).
    → Crédite directement le compte caisse.
    → Déclenche une alerte si montant important.
    """
    try:
        if data.amount <= 0:
            raise HTTPException(status_code=400, detail="Le montant doit être positif")

        caisse = await get_or_create_account(db, "caisse")
        caisse.balance = (caisse.balance or 0) + data.amount
        caisse.last_updated_reason = data.description

        await record_transaction(
            db,
            account_type="caisse",
            operation="credit",
            amount=data.amount,
            description=data.description,
            balance_after=caisse.balance,
            ride_id=data.ride_id,
            passenger_id=data.passenger_id,
        )

        # Alerte pour entrée manuelle importante (> 100 000 FCFA)
        if data.amount >= 100000:
            try:
                from routers.cash_alerts import create_cash_alert
                await create_cash_alert(
                    db,
                    alert_type="manual_entry_large",
                    severity="warning",
                    title="Entrée manuelle importante",
                    message=f"Entrée manuelle de {data.amount} FCFA en caisse : {data.description}",
                    amount=data.amount,
                    ride_id=data.ride_id,
                    passenger_id=data.passenger_id,
                    details={"caisse_balance": caisse.balance, "description": data.description},
                )
            except Exception as alert_err:
                logger.warning(f"Erreur alerte cash-entry: {alert_err}")

        await db.commit()

        return {
            "success": True,
            "message": f"Entrée en caisse de {data.amount} FCFA enregistrée",
            "caisse_balance": caisse.balance,
        }
    except HTTPException:
        raise
    except Exception as e:
        await db.rollback()
        logger.error(f"Error recording cash entry: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# === Paiement de dette ===

class PayDebtRequest(BaseModel):
    """Paiement de dette demandé par le passager (régularisation)"""
    amount: int = Field(..., gt=0)
    payment_method: Literal["orange_money", "mtn_momo", "cash"] = "orange_money"


class CashDebtPaymentRequest(BaseModel):
    """Espèces reçues au guichet pour régler la dette d'un passager"""
    passenger_id: int
    amount: int = Field(..., gt=0)
    receipt_number: str = Field(..., min_length=1, max_length=60)


class SimulatedTopupRequest(BaseModel):
    """Rechargement simulé (mode test uniquement)"""
    amount: int = Field(..., ge=MIN_TOPUP_AMOUNT, le=MAX_TOPUP_AMOUNT)
    payment_method: Literal["orange_money", "mtn_momo", "cash"] = "orange_money"


async def get_cash_agent(
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_current_user),
) -> UserResponse:
    """Réserve l'encaissement d'espèces aux administrateurs et aux agents
    (rôle « agent » attribué par un administrateur, cf. /api/v1/access)."""
    if current_user.role == "admin":
        return current_user
    result = await db.execute(
        select(User_roles.id).where(
            User_roles.user_id == current_user.id,
            User_roles.role.in_(("admin", "agent")),
            User_roles.is_active.is_(True),
        ).limit(1)
    )
    if result.scalar_one_or_none() is None:
        raise HTTPException(status_code=403, detail="Seul un administrateur ou un agent peut valider des espèces.")
    return current_user


@router.post("/pay-debt")
async def pay_debt(
    data: PayDebtRequest,
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_current_user),
):
    """
    Régularisation de dette demandée par le passager.

    La demande du passager ne prouve aucun paiement. En mode réel
    (PAYMENT_LIVE_MODE), elle ne modifie donc jamais la dette :
    - Orange Money : ouvre un paiement ; la dette ne baisse qu'une fois le
      débit confirmé par Orange (cf. routers/orange_money_payment.py) ;
    - espèces : refusé ici, validation au guichet via /pay-debt/cash ;
    - MTN MoMo : refusé tant que l'intégration n'est pas branchée.

    En mode test, le règlement est simulé et signalé comme tel partout.
    """
    live = payment_live_requested()
    if live and data.payment_method == "mtn_momo":
        raise HTTPException(status_code=400, detail="MTN MoMo n'est pas encore disponible. Utilisez Orange Money.")
    if live and data.payment_method == "cash":
        raise HTTPException(
            status_code=400,
            detail="Le paiement en espèces se fait en agence : un agent l'enregistrera après réception de l'argent.",
        )

    try:
        passenger = await lock_passenger(db, Passengers.user_id == current_user.id)
        if not passenger:
            raise HTTPException(status_code=404, detail="Passager introuvable")
        current_debt = passenger.debt_amount or 0
        if current_debt <= 0:
            raise HTTPException(status_code=400, detail="Vous n'avez aucune dette à régulariser")
        amount = min(data.amount, current_debt)

        if live:
            # Libère le verrou avant les appels réseau vers Orange (rien à écrire ;
            # un rollback expirerait `passenger`, encore utilisé ensuite).
            await db.commit()
            payment = await start_payment(
                db,
                passenger,
                amount,
                purpose="debt_payment",
                description="Régularisation dette EDEN VTC",
            )
            return {
                "success": True,
                "simulated": False,
                "status": "pending",
                "order_id": payment.order_id,
                "payment_amount": amount,
                "remaining_debt": current_debt,
                "debt_cleared": False,
                "message": "Confirmez le paiement sur votre téléphone Orange Money. "
                           "Votre dette sera mise à jour après confirmation.",
            }

        outcome = await apply_debt_payment(
            db,
            passenger,
            amount,
            payment_method=data.payment_method,
            reference=f"TEST-{uuid.uuid4().hex[:12].upper()}",
            simulated=True,
        )
        await db.commit()
        return {
            "success": True,
            "simulated": True,
            "status": "successful",
            "message": f"Mode test : paiement de {amount} FCFA simulé, aucun argent débité.",
            **outcome,
        }
    except HTTPException:
        raise
    except Exception as e:
        await db.rollback()
        logger.error(f"Error paying debt: {e}")
        raise HTTPException(status_code=500, detail="Erreur lors du paiement de la dette.")


@router.get("/debt")
async def find_debt_by_phone(
    phone: str,
    db: AsyncSession = Depends(get_db),
    agent: UserResponse = Depends(get_cash_agent),
):
    """Retrouve la dette d'un passager par téléphone, pour l'encaissement au guichet."""
    local = to_local_msisdn(phone)
    if len(local) != 9:
        raise HTTPException(status_code=422, detail="Numéro invalide (format attendu : 6XXXXXXXX).")
    result = await db.execute(select(Passengers).where(Passengers.phone.in_((f"+237{local}", f"237{local}", local))))
    return {
        "passengers": [
            {
                "id": p.id,
                "name": " ".join(filter(None, (p.first_name, p.last_name))),
                "phone": p.phone,
                "debt_amount": p.debt_amount or 0,
            }
            for p in result.scalars().all()
        ]
    }


@router.post("/pay-debt/cash")
async def validate_cash_debt_payment(
    data: CashDebtPaymentRequest,
    db: AsyncSession = Depends(get_db),
    agent: UserResponse = Depends(get_cash_agent),
):
    """
    Un administrateur ou un agent confirme avoir reçu des espèces : la dette
    du passager baisse et la caisse est créditée. Le numéro de reçu est unique,
    ce qui empêche d'enregistrer deux fois le même encaissement.
    """
    try:
        passenger = await lock_passenger(db, Passengers.id == data.passenger_id)
        if not passenger:
            raise HTTPException(status_code=404, detail="Passager introuvable")
        if passenger.user_id == agent.id and agent.role != "admin":
            raise HTTPException(status_code=403, detail="Vous ne pouvez pas valider le paiement de votre propre dette.")

        reference = f"CASH-{data.receipt_number.strip().upper()}"
        if reference == "CASH-":
            raise HTTPException(status_code=422, detail="Numéro de reçu obligatoire.")
        duplicate = await db.execute(
            select(Wallet_transactions.id).where(Wallet_transactions.reference == reference).limit(1)
        )
        if duplicate.scalar_one_or_none() is not None:
            raise HTTPException(status_code=409, detail="Ce numéro de reçu a déjà été enregistré.")

        current_debt = passenger.debt_amount or 0
        if data.amount > current_debt:
            raise HTTPException(
                status_code=400,
                detail=f"Le montant dépasse la dette du passager ({current_debt} FCFA).",
            )

        outcome = await apply_debt_payment(
            db,
            passenger,
            data.amount,
            payment_method="cash",
            reference=reference,
            validated_by=agent.id,
        )
        await db.commit()
        return {
            "success": True,
            "message": f"{data.amount} FCFA encaissés. Dette restante : {outcome['remaining_debt']} FCFA.",
            **outcome,
        }
    except HTTPException:
        await db.rollback()
        raise
    except Exception as e:
        await db.rollback()
        logger.error(f"Error validating cash debt payment: {e}")
        raise HTTPException(status_code=500, detail="Erreur lors de l'encaissement.")


@router.post("/simulate-topup")
async def simulate_topup(
    data: SimulatedTopupRequest,
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_current_user),
):
    """Rechargement simulé du portefeuille. Refusé dès que PAYMENT_LIVE_MODE est
    activé, même si aucun fournisseur n'est encore configuré."""
    if payment_live_requested():
        raise HTTPException(status_code=403, detail="Le rechargement simulé est désactivé en mode réel.")

    passenger = await lock_passenger(db, Passengers.user_id == current_user.id)
    if not passenger:
        raise HTTPException(status_code=404, detail="Passager introuvable")

    new_balance = apply_topup(passenger, data.amount)
    db.add(
        Wallet_transactions(
            passenger_id=passenger.id,
            amount=data.amount,
            type="topup",
            payment_method=data.payment_method,
            reference=f"TEST-{uuid.uuid4().hex[:12].upper()}",
            description=f"[TEST] Rechargement simulé via {data.payment_method}",
        )
    )
    await db.commit()
    return {
        "success": True,
        "simulated": True,
        "message": f"Mode test : rechargement de {data.amount} FCFA simulé, aucun argent débité.",
        "new_balance": new_balance,
        "remaining_debt": passenger.debt_amount or 0,
    }


@router.get("/transactions")
async def get_transactions(
    account_type: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_admin_user),
):
    """
    Liste des mouvements de caisse (filtrable par type de compte).
    """
    try:
        query = select(Cash_register_transactions).order_by(
            Cash_register_transactions.created_at.desc()
        )
        if account_type:
            query = query.where(Cash_register_transactions.account_type == account_type)

        query = query.offset(offset).limit(limit)
        result = await db.execute(query)
        transactions = result.scalars().all()

        # Count total
        count_query = select(func.count(Cash_register_transactions.id))
        if account_type:
            count_query = count_query.where(Cash_register_transactions.account_type == account_type)
        count_result = await db.execute(count_query)
        total = count_result.scalar() or 0

        return {
            "transactions": [
                {
                    "id": t.id,
                    "account_type": t.account_type,
                    "operation": t.operation,
                    "amount": t.amount,
                    "ride_id": t.ride_id,
                    "passenger_id": t.passenger_id,
                    "description": t.description,
                    "balance_after": t.balance_after,
                    "created_at": str(t.created_at) if t.created_at else None,
                }
                for t in transactions
            ],
            "total": total,
            "limit": limit,
            "offset": offset,
        }
    except Exception as e:
        logger.error(f"Error getting transactions: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/summary")
async def get_summary(
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_admin_user),
):
    """
    Résumé financier : total encours, total caisse, nombre de transactions aujourd'hui.
    """
    try:
        encours = await get_or_create_account(db, "encours")
        caisse = await get_or_create_account(db, "caisse")

        # Sync encours with real wallet balances
        wallet_sum_result = await db.execute(
            select(func.coalesce(func.sum(Passengers.wallet_balance), 0))
        )
        real_encours = wallet_sum_result.scalar() or 0
        encours.balance = real_encours
        await db.commit()

        # Count today's transactions
        from datetime import date, datetime
        today_start = datetime.combine(date.today(), datetime.min.time())
        today_count_result = await db.execute(
            select(func.count(Cash_register_transactions.id)).where(
                Cash_register_transactions.created_at >= today_start
            )
        )
        today_count = today_count_result.scalar() or 0

        # Today's revenue (caisse credits today)
        today_revenue_result = await db.execute(
            select(func.coalesce(func.sum(Cash_register_transactions.amount), 0)).where(
                Cash_register_transactions.account_type == "caisse",
                Cash_register_transactions.operation == "credit",
                Cash_register_transactions.created_at >= today_start,
            )
        )
        today_revenue = today_revenue_result.scalar() or 0

        return {
            "encours": real_encours,
            "caisse": caisse.balance,
            "total_fonds": real_encours + caisse.balance,
            "today_transactions": today_count,
            "today_revenue": today_revenue,
        }
    except Exception as e:
        logger.error(f"Error getting summary: {e}")
        raise HTTPException(status_code=500, detail=str(e))