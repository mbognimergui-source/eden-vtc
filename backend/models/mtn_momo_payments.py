from core.database import Base
from datetime import datetime
from sqlalchemy import Boolean, Column, DateTime, Integer, String


class Mtn_momo_payments(Base):
    """Suivi des demandes de paiement MTN MoMo (Collection / RequestToPay).

    Même rôle que `orange_money_payments`. La ligne est enregistrée AVANT
    l'appel à MTN : si la réponse se perd, `reference_id` permet toujours de
    retrouver le paiement. `credited` garantit un crédit unique.
    """

    __tablename__ = "mtn_momo_payments"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    passenger_id = Column(Integer, index=True, nullable=False)
    order_id = Column(String, unique=True, index=True, nullable=False)
    reference_id = Column(String, unique=True, index=True, nullable=False)  # X-Reference-Id (UUID v4)
    msisdn = Column(String, nullable=False)
    amount = Column(Integer, nullable=False)
    currency = Column(String, nullable=False)
    status = Column(String, nullable=False, default="pending")  # pending | successful | failed
    provider_txn_id = Column(String, nullable=True)  # financialTransactionId
    failure_reason = Column(String, nullable=True)
    credited = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime(timezone=True), default=datetime.now)
    updated_at = Column(DateTime(timezone=True), default=datetime.now, onupdate=datetime.now)
