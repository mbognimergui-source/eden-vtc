import { paymentRequest } from '@/lib/orangeMoney';

export type PaymentMethod = 'orange_money' | 'mtn_momo' | 'cash';

export interface DebtPaymentResult {
  /** true en mode test : aucun argent n'a été débité. */
  simulated: boolean;
  /** « pending » : la dette n'a pas encore bougé, Orange doit confirmer. */
  status: 'pending' | 'successful';
  order_id?: string;
  remaining_debt: number;
  message: string;
}

export interface DebtorMatch {
  id: number;
  name: string;
  phone: string;
  debt_amount: number;
}

export const requestDebtPayment = (amount: number, paymentMethod: PaymentMethod): Promise<DebtPaymentResult> =>
  paymentRequest('/api/v1/cash-register/pay-debt', { amount, payment_method: paymentMethod });

export const simulateTopup = (amount: number, paymentMethod: PaymentMethod): Promise<{ message: string }> =>
  paymentRequest('/api/v1/cash-register/simulate-topup', { amount, payment_method: paymentMethod });

export const findDebtors = (phone: string): Promise<{ passengers: DebtorMatch[] }> =>
  paymentRequest(`/api/v1/cash-register/debt?phone=${encodeURIComponent(phone)}`);

export const validateCashDebtPayment = (
  passengerId: number,
  amount: number,
  receiptNumber: string
): Promise<{ message: string; remaining_debt: number }> =>
  paymentRequest('/api/v1/cash-register/pay-debt/cash', {
    passenger_id: passengerId,
    amount,
    receipt_number: receiptNumber,
  });
