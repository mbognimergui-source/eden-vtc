import { apiBaseUrl } from '@/lib/client';

// Client HTTP direct (fetch) pour les endpoints Orange Money : ce sont des
// routes FastAPI "classiques" (pas des entités CRUD génériques), donc en
// dehors du helper client.entities.* du SDK.
const TOKEN_STORAGE_KEY = 'token';

function authHeaders(): HeadersInit {
  const token = localStorage.getItem(TOKEN_STORAGE_KEY);
  return {
    'Content-Type': 'application/json',
    ...(token ? { Authorization: `Bearer ${token}` } : {}),
  };
}

async function parseJsonOrThrow(response: Response) {
  let body: any = null;
  try {
    body = await response.json();
  } catch {
    // réponse vide/non-JSON : on retombe sur le statut HTTP
  }
  if (!response.ok) {
    // FastAPI renvoie une liste (et non un texte) pour les erreurs de validation.
    throw new Error((typeof body?.detail === 'string' && body.detail) || `Erreur de paiement (HTTP ${response.status})`);
  }
  return body;
}

/** Requête JSON authentifiée : GET sans corps, POST avec. */
export async function paymentRequest(path: string, body?: unknown) {
  const response = await fetch(`${apiBaseUrl === '/' ? '' : apiBaseUrl}${path}`, {
    method: body === undefined ? 'GET' : 'POST',
    headers: authHeaders(),
    ...(body === undefined ? {} : { body: JSON.stringify(body) }),
  });
  return parseJsonOrThrow(response);
}

export interface OrangeMoneyTopupResult {
  order_id: string;
  pay_token: string;
  status: string;
  message: string;
}

export interface OrangeMoneyStatusResult {
  order_id: string;
  status: 'pending' | 'successful' | 'failed';
  amount: number;
  purpose: 'topup' | 'debt_payment';
  credited: boolean;
  new_balance: number | null;
  remaining_debt: number | null;
  failure_reason: string | null;
}

export async function initiateOrangeMoneyTopup(amount: number): Promise<OrangeMoneyTopupResult> {
  return paymentRequest('/api/v1/payments/orange-money/topup', { amount });
}

export async function checkOrangeMoneyStatus(orderId: string): Promise<OrangeMoneyStatusResult> {
  return paymentRequest(`/api/v1/payments/orange-money/status/${encodeURIComponent(orderId)}`);
}

/**
 * Sonde le statut d'un paiement Orange Money jusqu'à confirmation, échec, ou
 * expiration du délai imparti (le client doit valider sur son téléphone).
 */
export async function pollOrangeMoneyStatus(
  orderId: string,
  { intervalMs = 3000, timeoutMs = 90_000 }: { intervalMs?: number; timeoutMs?: number } = {}
): Promise<OrangeMoneyStatusResult> {
  const deadline = Date.now() + timeoutMs;
  // Premier essai immédiat, puis à intervalle régulier.
  while (true) {
    const result = await checkOrangeMoneyStatus(orderId);
    if (result.status !== 'pending') {
      return result;
    }
    if (Date.now() >= deadline) {
      return result; // toujours pending : le frontend affichera un message de délai dépassé
    }
    await new Promise((resolve) => setTimeout(resolve, intervalMs));
  }
}
