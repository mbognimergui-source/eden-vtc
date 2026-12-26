"""
Client MTN MoMo — produit "Collection", opération RequestToPay.

Documentation de référence (portail MTN MoMo Developer) :
  - authentification et méthodes : https://momodeveloper.mtn.com/api-documentation/api-description
  - callback : https://momodeveloper.mtn.com/api-documentation/callback
  - codes d'erreur et environnements : https://momodeveloper.mtn.com/api-documentation/common-error

Flux : token -> requesttopay (202, asynchrone) -> statut (GET) jusqu'à
SUCCESSFUL ou FAILED. L'identifiant de la transaction est le `X-Reference-Id`
(UUID v4) que NOUS générons : il est donc connu avant l'appel.

Comme `services/orange_money.py`, ce module ne touche jamais la base de
données : le crédit du portefeuille est géré par
`routers/mtn_momo_payment.py`.
"""

import asyncio
import base64
import logging
import os
import time
from typing import Any, Optional

import httpx

logger = logging.getLogger(__name__)

# Source unique de vérité, reprise par routers/payment_config.py.
# MTN_MOMO_TARGET_ENVIRONMENT est obligatoire et n'a volontairement pas de
# valeur par défaut : "sandbox" ne débite personne, "mtncameroon" débite
# réellement. Ce choix doit être explicite.
REQUIRED_ENV_KEYS = (
    "MTN_MOMO_SUBSCRIPTION_KEY",
    "MTN_MOMO_API_USER",
    "MTN_MOMO_API_KEY",
    "MTN_MOMO_TARGET_ENVIRONMENT",
)

SANDBOX_ENVIRONMENT = "sandbox"
SANDBOX_BASE_URL = "https://sandbox.momodeveloper.mtn.com"
# À confirmer avec l'hôte indiqué par MTN lors du passage en production ;
# remplaçable par MTN_MOMO_BASE_URL.
PRODUCTION_BASE_URL = "https://proxy.momoapi.mtn.com"

TOKEN_PATH = "/collection/token/"
REQUEST_TO_PAY_PATH = "/collection/v1_0/requesttopay"

TOKEN_EXPIRY_MARGIN_SECONDS = 30

STATUS_PENDING = "PENDING"
STATUS_SUCCESSFUL = "SUCCESSFUL"
STATUS_FAILED = "FAILED"

# Refus certains, bien que renvoyés en HTTP 500 par MTN : la demande n'a pas
# été prise en compte. Tout autre 5xx laisse un doute sur son sort.
DEFINITIVE_ERROR_CODES = {
    "NOT_ALLOWED",
    "NOT_ALLOWED_TARGET_ENVIRONMENT",
    "INVALID_CALLBACK_URL_HOST",
    "INVALID_CURRENCY",
    "PAYER_NOT_FOUND",
    "PAYEE_NOT_FOUND",
}

FAILURE_MESSAGES = {
    "PAYER_NOT_FOUND": "Ce numéro n'a pas de compte MTN MoMo.",
    "NOT_ENOUGH_FUNDS": "Solde MTN MoMo insuffisant.",
    "PAYER_LIMIT_REACHED": "Plafond MTN MoMo atteint.",
    "APPROVAL_REJECTED": "Paiement refusé sur le téléphone.",
    "PAYMENT_NOT_APPROVED": "Paiement non validé sur le téléphone.",
    "EXPIRED": "Délai de confirmation dépassé.",
    "COULD_NOT_PERFORM_TRANSACTION": "Délai de confirmation dépassé.",
    "INTERNAL_PROCESSING_ERROR": "Paiement refusé par MTN MoMo. Vérifiez votre solde puis réessayez.",
}
DEFAULT_FAILURE_MESSAGE = "Paiement refusé ou expiré."


class MtnMomoError(Exception):
    """Erreur lors d'un appel à l'API MTN MoMo.

    `uncertain` vaut True quand on ignore si MTN a pris la demande en compte
    (coupure réseau, 5xx) : le paiement ne doit alors PAS être marqué échoué,
    car le client peut encore être débité.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 502,
        mtn_status: Optional[int] = None,
        code: Optional[str] = None,
        uncertain: bool = False,
    ):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.mtn_status = mtn_status
        self.code = code
        self.uncertain = uncertain


def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def is_configured() -> bool:
    return all(_env(key) for key in REQUIRED_ENV_KEYS)


def missing_config_keys() -> list[str]:
    return [key for key in REQUIRED_ENV_KEYS if not _env(key)]


def _target_environment() -> str:
    return _env("MTN_MOMO_TARGET_ENVIRONMENT").lower()


def _base_url() -> str:
    default = SANDBOX_BASE_URL if _target_environment() == SANDBOX_ENVIRONMENT else PRODUCTION_BASE_URL
    return (_env("MTN_MOMO_BASE_URL") or default).rstrip("/")


def currency() -> str:
    """Le bac à sable MTN n'utilise que l'euro ; le Cameroun utilise le XAF."""
    return "EUR" if _target_environment() == SANDBOX_ENVIRONMENT else "XAF"


def to_msisdn(e164_phone: str) -> str:
    """Convertit un numéro au format MSISDN attendu par MTN : indicatif pays
    inclus, sans "+" (237670123456). C'est l'inverse d'Orange Money."""
    digits = "".join(ch for ch in e164_phone or "" if ch.isdigit())
    if len(digits) == 9:
        digits = "237" + digits
    return digits


def failure_message(reason: Any) -> str:
    """Message lisible à partir du champ `reason` d'un paiement FAILED, que
    MTN renvoie soit comme un code, soit comme un objet {code, message}."""
    code = reason.get("code") if isinstance(reason, dict) else reason
    return FAILURE_MESSAGES.get(str(code or ""), DEFAULT_FAILURE_MESSAGE)


# --- Cache de l'access_token (partagé par tout le process) ------------------
_token_cache: dict[str, Any] = {"access_token": None, "expires_at": 0.0}
_token_lock = asyncio.Lock()


def _common_headers() -> dict[str, str]:
    return {
        "Ocp-Apim-Subscription-Key": _env("MTN_MOMO_SUBSCRIPTION_KEY"),
        "User-Agent": "payment-client/1.0",
    }


def _json_object(response: httpx.Response) -> dict[str, Any]:
    try:
        payload = response.json()
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


async def _fetch_access_token(client: httpx.AsyncClient) -> str:
    credentials = f"{_env('MTN_MOMO_API_USER')}:{_env('MTN_MOMO_API_KEY')}"
    basic = base64.b64encode(credentials.encode("utf-8")).decode("ascii")
    try:
        response = await client.post(
            f"{_base_url()}{TOKEN_PATH}",
            headers={**_common_headers(), "Authorization": f"Basic {basic}"},
        )
    except httpx.HTTPError as exc:
        raise MtnMomoError("Impossible de contacter MTN MoMo.") from exc

    if response.status_code != 200:
        logger.error("MTN MoMo token a échoué (HTTP %s): %s", response.status_code, response.text[:500])
        raise MtnMomoError("Échec de l'authentification MTN MoMo.", mtn_status=response.status_code)

    payload = _json_object(response)
    access_token = payload.get("access_token")
    if not access_token:
        raise MtnMomoError("Réponse MTN MoMo invalide : access_token manquant.")

    _token_cache["access_token"] = access_token
    _token_cache["expires_at"] = (
        time.monotonic() + int(payload.get("expires_in") or 3600) - TOKEN_EXPIRY_MARGIN_SECONDS
    )
    return access_token


async def get_access_token(client: httpx.AsyncClient, *, force_refresh: bool = False) -> str:
    """Retourne un access_token valide, en le renouvelant si nécessaire."""
    async with _token_lock:
        if not force_refresh and _token_cache["access_token"] and time.monotonic() < _token_cache["expires_at"]:
            return _token_cache["access_token"]
        return await _fetch_access_token(client)


async def _request_with_retry(
    client: httpx.AsyncClient, method: str, url: str, *, headers: Optional[dict[str, str]] = None, **kwargs
) -> httpx.Response:
    """Exécute une requête authentifiée ; sur 401, renouvelle le token une
    fois puis rejoue la requête."""
    for attempt in range(2):
        access_token = await get_access_token(client, force_refresh=attempt > 0)
        try:
            response = await client.request(
                method,
                url,
                headers={
                    **_common_headers(),
                    "X-Target-Environment": _target_environment(),
                    **(headers or {}),
                    "Authorization": f"Bearer {access_token}",
                },
                **kwargs,
            )
        except httpx.HTTPError as exc:
            raise MtnMomoError("Impossible de contacter MTN MoMo.", uncertain=True) from exc
        if response.status_code != 401:
            break
    return response


async def request_to_pay(
    client: httpx.AsyncClient,
    *,
    reference_id: str,
    msisdn: str,
    amount: int,
    order_id: str,
) -> None:
    """Demande au client de valider un débit sur son téléphone. Un retour
    normal signifie "demande acceptée", jamais "paiement effectué"."""
    headers = {"X-Reference-Id": reference_id}
    callback_url = _env("MTN_MOMO_CALLBACK_URL")
    if callback_url:
        headers["X-Callback-Url"] = callback_url

    response = await _request_with_retry(
        client,
        "POST",
        f"{_base_url()}{REQUEST_TO_PAY_PATH}",
        headers=headers,
        json={
            "amount": str(amount),
            "currency": currency(),
            "externalId": order_id,
            "payer": {"partyIdType": "MSISDN", "partyId": msisdn},
            # Sans accent ni apostrophe et sous 160 caractères : MTN rejette
            # sinon la demande (400).
            "payerMessage": "Rechargement portefeuille EDEN VTC",
            "payeeNote": "Rechargement portefeuille EDEN VTC",
        },
    )

    # 409 : cette référence, que nous venons de générer, est déjà connue de
    # MTN. La demande est donc bien arrivée.
    if response.status_code in (202, 409):
        return

    code = _json_object(response).get("code")
    logger.error("MTN MoMo requesttopay a échoué (HTTP %s): %s", response.status_code, response.text[:500])
    raise MtnMomoError(
        FAILURE_MESSAGES.get(str(code), "Échec du déclenchement du paiement MTN MoMo."),
        status_code=422 if code == "PAYER_NOT_FOUND" else 502,
        mtn_status=response.status_code,
        code=code,
        uncertain=response.status_code >= 500 and code not in DEFINITIVE_ERROR_CODES,
    )


async def get_payment_status(client: httpx.AsyncClient, reference_id: str) -> dict[str, Any]:
    """Interroge le statut courant d'une demande de paiement."""
    response = await _request_with_retry(client, "GET", f"{_base_url()}{REQUEST_TO_PAY_PATH}/{reference_id}")
    if response.status_code != 200:
        logger.error("MTN MoMo statut a échoué (HTTP %s): %s", response.status_code, response.text[:500])
        raise MtnMomoError(
            "Échec de la vérification du statut MTN MoMo.",
            mtn_status=response.status_code,
            code=_json_object(response).get("code"),
        )
    return _json_object(response)
