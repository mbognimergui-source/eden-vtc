import { apiBaseUrl } from '@/lib/client';

// Client HTTP des endpoints MTN MoMo, sur le modèle de lib/orangeMoney.ts.
const TOKEN_STORAGE_KEY = 'token';
const MTN_MOMO_URL = `${apiBaseUrl === '/' ? '' : apiBaseUrl}/api/v1/payments/mtn-momo`;

export interface MtnMomoTopupResult {
  order_id: string;
  status: string;
  message: string;
}

export interface MtnMomoStatusResult {
  order_id: string;
  status: 'pending' | 'successful' | 'failed';
  amount: number;
  credited: boolean;
  new_balance: number | null;
  failure_reason: string | null;
}

export interface MtnMomoReconcileResult {
  credited_count: number;
  credited_amount: number;
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const token = localStorage.getItem(TOKEN_STORAGE_KEY);
  const response = await fetch(`${MTN_MOMO_URL}${path}`, {
    ...init,
    headers: {
      'Content-Type': 'application/json',
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
    },
  });
  const body = await response.json().catch(() => null);
  if (!response.ok) {
    const detail = typeof body?.detail === 'string' ? body.detail : null;
    throw new Error(detail || `Erreur MTN MoMo (HTTP ${response.status})`);
  }
  return body as T;
}

export function initiateMtnMomoTopup(amount: number): Promise<MtnMomoTopupResult> {
  return request('/topup', { method: 'POST', body: JSON.stringify({ amount }) });
}

export function checkMtnMomoStatus(orderId: string): Promise<MtnMomoStatusResult> {
  return request(`/status/${encodeURIComponent(orderId)}`);
}

export function reconcileMtnMomoTopups(): Promise<MtnMomoReconcileResult> {
  return request('/reconcile', { method: 'POST' });
}

/**
 * Sonde le statut jusqu'à confirmation, échec ou expiration. MTN laisse
 * 5 minutes au client pour valider, d'où un délai légèrement supérieur. Une
 * erreur passagère n'interrompt pas le suivi : le client a peut-être déjà payé.
 */
export async function pollMtnMomoStatus(
  orderId: string,
  { intervalMs = 5000, timeoutMs = 330_000 }: { intervalMs?: number; timeoutMs?: number } = {}
): Promise<MtnMomoStatusResult> {
  const deadline = Date.now() + timeoutMs;
  while (true) {
    let result: MtnMomoStatusResult | null = null;
    try {
      result = await checkMtnMomoStatus(orderId);
    } catch (e) {
      if (Date.now() >= deadline) throw e;
    }
    if (result && (result.status !== 'pending' || Date.now() >= deadline)) {
      return result;
    }
    await new Promise((resolve) => setTimeout(resolve, intervalMs));
  }
}
