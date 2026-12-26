"""
Mouvements d'argent sur le portefeuille et la dette d'un passager.

Source unique de vérité pour l'imputation d'un rechargement et pour le
règlement d'une dette, quel que soit le canal (Orange Money confirmé, espèces
validées par un agent, simulation du mode test).

Ces fonctions ne vérifient PAS qu'un paiement a eu lieu : c'est à l'appelant
de n'y recourir qu'une fois le paiement prouvé. Elles ne committent pas non
plus, pour que l'appelant garde l'ensemble dans une seule transaction.
"""

import logging
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.cash_register_transactions import Cash_register_transactions
from models.company_accounts import Company_accounts
from models.passengers import Passengers
from models.wallet_transactions import Wallet_transactions

logger = logging.getLogger(__name__)


async def get_or_create_account(db: AsyncSession, account_type: str) -> Company_accounts:
    """Retourne le compte entreprise demandé, verrouillé jusqu'à la fin de la
    transaction. Ne committe pas : un commit ici validerait à moitié
    l'opération en cours de l'appelant."""
    result = await db.execute(
        select(Company_accounts)
        .where(Company_accounts.account_type == account_type)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    account = result.scalar_one_or_none()
    if not account:
        account = Company_accounts(
            account_type=account_type,
            balance=0,
            label=f"Compte {'des Encours' if account_type == 'encours' else 'Caisse'}",
            last_updated_reason="Création automatique",
        )
        db.add(account)
        await db.flush()
    return account


async def record_transaction(
    db: AsyncSession,
    account_type: str,
    operation: str,
    amount: int,
    description: str,
    balance_after: int,
    ride_id: Optional[int] = None,
    passenger_id: Optional[int] = None,
):
    """Inscrit un mouvement au journal de caisse."""
    db.add(
        Cash_register_transactions(
            account_type=account_type,
            operation=operation,
            amount=amount,
            ride_id=ride_id,
            passenger_id=passenger_id,
            description=description,
            balance_after=balance_after,
        )
    )


async def lock_passenger(db: AsyncSession, *conditions) -> Optional[Passengers]:
    """Relit un passager en verrouillant sa ligne : deux paiements simultanés
    ne peuvent pas partir du même solde ou de la même dette."""
    result = await db.execute(
        select(Passengers).where(*conditions).with_for_update().execution_options(populate_existing=True)
    )
    return result.scalar_one_or_none()


async def _credit_caisse(
    db: AsyncSession,
    amount: int,
    reason: str,
    *,
    detail: str = "",
    ride_id: Optional[int] = None,
    passenger_id: Optional[int] = None,
) -> Company_accounts:
    """Fait entrer en caisse de l'argent réellement reçu et le trace au journal."""
    caisse = await get_or_create_account(db, "caisse")
    caisse.balance = (caisse.balance or 0) + amount
    caisse.last_updated_reason = reason
    await record_transaction(
        db,
        account_type="caisse",
        operation="credit",
        amount=amount,
        description=f"{reason}{detail}",
        balance_after=caisse.balance,
        ride_id=ride_id,
        passenger_id=passenger_id,
    )
    return caisse


async def charge_ride(
    db: AsyncSession,
    passenger: Optional[Passengers],
    ride_id: int,
    amount: int,
    *,
    max_debt: Optional[int] = None,
) -> dict:
    """Facture une course : débite le portefeuille et inscrit le manque en dette.

    La caisse ne reçoit que la somme débitée. La dette n'est pas encore de
    l'argent reçu : elle entrera en caisse une seule fois, à son règlement
    (apply_debt_payment ou apply_topup)."""
    debited = debt = 0
    if passenger:
        wallet_balance = passenger.wallet_balance or 0
        debited = min(amount, max(0, wallet_balance))
        debt = amount - debited
        if max_debt is not None:
            debt = min(debt, max_debt)
        passenger.wallet_balance = wallet_balance - debited
        if debt > 0:
            passenger.has_pending_debt = True
            passenger.debt_amount = (passenger.debt_amount or 0) + debt

    encours = await get_or_create_account(db, "encours")
    caisse = await get_or_create_account(db, "caisse")
    if debited > 0:
        encours.balance = max(0, (encours.balance or 0) - debited)
        encours.last_updated_reason = f"Paiement course #{ride_id}"
        db.add(
            Wallet_transactions(
                passenger_id=passenger.id,
                amount=debited,
                type="debit",
                reference=f"RIDE-{ride_id}",
                description=f"Paiement course #{ride_id} - {amount} FCFA",
            )
        )
        await record_transaction(
            db,
            account_type="encours",
            operation="debit",
            amount=debited,
            description=f"Débit wallet pour course #{ride_id}",
            balance_after=encours.balance,
            ride_id=ride_id,
            passenger_id=passenger.id,
        )
        await _credit_caisse(
            db,
            debited,
            f"Recette course #{ride_id}",
            detail=f" (reste dû : {debt} FCFA)" if debt > 0 else "",
            ride_id=ride_id,
            passenger_id=passenger.id,
        )

    return {
        "debited": debited,
        "debt": debt,
        "encours_balance": encours.balance or 0,
        "caisse_balance": caisse.balance or 0,
    }


async def apply_topup(db: AsyncSession, passenger: Passengers, amount: int, *, simulated: bool = False) -> int:
    """Impute un rechargement : la dette d'abord, le reste au solde.
    La part qui règle la dette entre en caisse. Retourne le nouveau solde."""
    debt = (passenger.debt_amount or 0) if passenger.has_pending_debt else 0
    paid_debt = min(amount, debt)
    if debt > 0:
        passenger.debt_amount = debt - paid_debt
    passenger.has_pending_debt = debt - paid_debt > 0
    passenger.wallet_balance = (passenger.wallet_balance or 0) + amount - paid_debt
    if paid_debt > 0:
        prefix = "[TEST] " if simulated else ""
        await _credit_caisse(
            db,
            paid_debt,
            f"{prefix}Dette réglée par rechargement, passager #{passenger.id}",
            passenger_id=passenger.id,
        )
    return passenger.wallet_balance


async def apply_debt_payment(
    db: AsyncSession,
    passenger: Passengers,
    amount: int,
    *,
    payment_method: str,
    reference: str,
    validated_by: Optional[str] = None,
    simulated: bool = False,
) -> dict:
    """Règle la dette d'un passager avec un paiement déjà prouvé (ou simulé en
    mode test), crédite la caisse et trace l'opération.

    Si la dette a baissé entre l'ouverture du paiement et sa confirmation, le
    trop-perçu va au portefeuille : l'argent réellement débité n'est jamais
    perdu pour le passager."""
    current_debt = passenger.debt_amount or 0
    paid = min(amount, current_debt)
    surplus = amount - paid
    remaining = current_debt - paid

    passenger.debt_amount = remaining
    passenger.has_pending_debt = remaining > 0
    prefix = "[TEST] " if simulated else ""

    if paid > 0:
        db.add(
            Wallet_transactions(
                passenger_id=passenger.id,
                amount=paid,
                type="debt_payment",
                payment_method=payment_method,
                reference=reference,
                description=f"{prefix}Régularisation dette {paid} FCFA via {payment_method}",
            )
        )
        validation = f", validé par {validated_by}" if validated_by else ""
        await _credit_caisse(
            db,
            paid,
            f"{prefix}Régularisation dette passager #{passenger.id}",
            detail=f" via {payment_method} (réf. {reference}{validation})",
            passenger_id=passenger.id,
        )

        if remaining == 0:
            from routers.cash_alerts import create_cash_alert

            await create_cash_alert(
                db,
                alert_type="debt_cleared",
                severity="info",
                title=f"{prefix}Dette régularisée",
                message=f"{prefix}Passager #{passenger.id} a régularisé sa dette ({paid} FCFA)",
                amount=paid,
                passenger_id=passenger.id,
                details={"payment_method": payment_method, "previous_debt": current_debt, "simulated": simulated},
            )

    if surplus > 0:
        passenger.wallet_balance = (passenger.wallet_balance or 0) + surplus
        db.add(
            Wallet_transactions(
                passenger_id=passenger.id,
                amount=surplus,
                type="topup",
                payment_method=payment_method,
                reference=reference,
                description=f"{prefix}Trop-perçu sur régularisation de dette, versé au portefeuille",
            )
        )

    return {"payment_amount": paid, "surplus": surplus, "remaining_debt": remaining, "debt_cleared": remaining == 0}
