import { useState } from 'react';
import { Banknote, Search } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { useToast } from '@/hooks/use-toast';
import { useCountryTariff } from '@/hooks/useCountryTariff';
import { findDebtors, validateCashDebtPayment, type DebtorMatch } from '@/lib/payments';

/** Encaissement au guichet : un agent confirme avoir reçu les espèces. */
export default function CashDebtPayment({ onPaid }: { onPaid?: () => void }) {
  const { toast } = useToast();
  const { formatPrice } = useCountryTariff();
  const [phone, setPhone] = useState('');
  const [matches, setMatches] = useState<DebtorMatch[] | null>(null);
  const [selected, setSelected] = useState<DebtorMatch | null>(null);
  const [amount, setAmount] = useState('');
  const [receipt, setReceipt] = useState('');
  const [busy, setBusy] = useState(false);

  const select = (passenger: DebtorMatch) => {
    setSelected(passenger);
    setAmount(String(passenger.debt_amount));
  };

  const run = async (action: () => Promise<void>) => {
    setBusy(true);
    try {
      await action();
    } catch (e: any) {
      toast({ title: e?.message || 'Erreur', variant: 'destructive' });
    } finally {
      setBusy(false);
    }
  };

  const handleSearch = () =>
    run(async () => {
      setSelected(null);
      const { passengers } = await findDebtors(phone);
      setMatches(passengers);
      if (passengers.length === 1 && passengers[0].debt_amount > 0) select(passengers[0]);
    });

  const handleValidate = () =>
    run(async () => {
      if (!selected) return;
      const result = await validateCashDebtPayment(selected.id, parseInt(amount), receipt);
      toast({ title: result.message });
      setPhone('');
      setMatches(null);
      setSelected(null);
      setAmount('');
      setReceipt('');
      onPaid?.();
    });

  return (
    <Card>
      <CardHeader className="pb-3">
        <CardTitle className="text-base flex items-center gap-2">
          <Banknote className="w-4 h-4" />
          Encaisser une dette en espèces
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-4">
        <form
          className="space-y-2"
          onSubmit={(e) => {
            e.preventDefault();
            handleSearch();
          }}
        >
          <Label htmlFor="debt-phone">Téléphone du passager</Label>
          <div className="flex gap-2">
            <Input id="debt-phone" type="tel" placeholder="6XXXXXXXX" value={phone} onChange={(e) => setPhone(e.target.value)} />
            <Button type="submit" variant="outline" disabled={busy || !phone.trim()} className="gap-1">
              <Search className="w-4 h-4" />
              Chercher
            </Button>
          </div>
        </form>

        {matches?.length === 0 && <p className="text-sm text-muted-foreground">Aucun passager avec ce numéro.</p>}
        {matches?.map((p) => (
          <button
            key={p.id}
            type="button"
            disabled={p.debt_amount <= 0}
            onClick={() => select(p)}
            className={`w-full flex justify-between p-3 rounded-lg border text-sm text-left ${
              selected?.id === p.id ? 'border-[hsl(45,65%,47%)] bg-[hsl(45,65%,47%)]/10' : 'border-border'
            }`}
          >
            <span className="font-medium">{p.name}</span>
            <span>{p.debt_amount > 0 ? `Dette : ${formatPrice(p.debt_amount)}` : 'Aucune dette'}</span>
          </button>
        ))}

        {selected && (
          <form
            className="space-y-3"
            onSubmit={(e) => {
              e.preventDefault();
              handleValidate();
            }}
          >
            <div className="space-y-2">
              <Label htmlFor="debt-amount">Montant reçu</Label>
              <Input
                id="debt-amount"
                type="number"
                min={1}
                max={selected.debt_amount}
                required
                value={amount}
                onChange={(e) => setAmount(e.target.value)}
              />
            </div>
            <div className="space-y-2">
              <Label htmlFor="debt-receipt">Numéro de reçu</Label>
              <Input id="debt-receipt" required maxLength={60} value={receipt} onChange={(e) => setReceipt(e.target.value)} />
            </div>
            <Button type="submit" disabled={busy || !amount || !receipt.trim()} className="w-full">
              J'ai reçu {formatPrice(parseInt(amount) || 0)} en espèces
            </Button>
          </form>
        )}
      </CardContent>
    </Card>
  );
}
