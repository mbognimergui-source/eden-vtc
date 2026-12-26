import CashDebtPayment from '@/components/CashDebtPayment';

/** Guichet : seul écran nécessaire à un agent, qui n'a pas accès à l'administration. */
export default function AgentCash() {
  return (
    <main className="min-h-screen bg-background max-w-2xl mx-auto px-4 py-6 space-y-4">
      <h1 className="text-lg font-semibold">Guichet EDEN VTC</h1>
      <CashDebtPayment />
    </main>
  );
}
