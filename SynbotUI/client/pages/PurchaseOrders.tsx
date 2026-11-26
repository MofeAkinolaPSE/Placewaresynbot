/**
 * Operations › Stock Orders & Purchases.
 *
 * Replaces the old "Purchase Orders" page, which listed Sage's vendor-invoice
 * history as if it were 1,180 purchase orders (72 "open" = invoices from the
 * last 180 days). Everything here reads ACE Books: what needs ordering, the
 * stock orders in progress (received automatically when the supplier bill is
 * posted), and every supplier invoice with click-through to its lines.
 */
import { useSearchParams } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import { Plus } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useAuth } from "@/components/AuthProvider";
import { BillForm } from "@/pages/books/BooksPurchases";
import { motion } from "framer-motion";
import { ShoppingCart } from "lucide-react";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { PageHeader } from "@/components/workspace/PageHeader";
import { motionTransitions } from "@/lib/motion";
import { DrillProvider } from "@/components/books/lineage";
import { useDrill } from "@/components/books/drill-context";
import { PlanBasis, ReorderPlan, StockOrderKpis, StockOrdersList, SupplierInvoices, useStockOrderData } from "@/components/operations/stock-orders";

// who records supplier bills (ACE Books permission payables.bill.create)
const BILL_ROLES = ["admin", "finance", "ops", "operations", "procurement"];

export default function PurchaseOrders() {
  return (
    <DrillProvider>
      <StockOrdersPage />
    </DrillProvider>
  );
}

function StockOrdersPage() {
  const [params, setParams] = useSearchParams();
  const tab = params.get("tab") ?? "plan";
  const filter = params.get("filter") ?? "needs";
  const { summary } = useStockOrderData();
  const s = summary.data;
  const pick = (t: string, f?: string) => setParams(f ? { tab: t, filter: f } : { tab: t }, { replace: true });
  // Record a supplier's invoice (a purchase) here, as in ACE Books -> Purchases & Payables: the same form and the
  // same bill, so it shows in this page's Supplier invoices, the supplier's invoices and ACE Books' Bills.
  const { roles } = useAuth();
  const canRecord = roles.some((r) => BILL_ROLES.includes(r));
  const qc = useQueryClient();
  const drill = useDrill();
  const newBill = params.get("new") === "bill";
  const setNewBill = (on: boolean) => { const p = new URLSearchParams(params); on ? p.set("new", "bill") : p.delete("new"); setParams(p, { replace: true }); };

  return (
    <motion.div initial={{ opacity: 0, y: 12 }} animate={{ opacity: 1, y: 0 }} transition={motionTransitions.standard} className="space-y-5">
      <PageHeader icon={ShoppingCart} title="Stock Orders & Purchases" subtitle="What to reorder · orders with suppliers · supplier invoices (ACE Books)"
                  actions={canRecord ? <Button size="sm" onClick={() => setNewBill(true)}><Plus className="mr-1 h-4 w-4" />Record supplier invoice</Button> : undefined} />
      <StockOrderKpis s={s} onPick={pick} />
      <PlanBasis s={s} />
      <Tabs value={tab} onValueChange={(t) => pick(t)}>
        <TabsList>
          <TabsTrigger value="plan">Reorder plan{s ? ` (${s.to_order_count})` : ""}</TabsTrigger>
          <TabsTrigger value="orders">Stock orders{s ? ` (${(s.requested ?? 0) + (s.approved ?? 0) + (s.ordered ?? 0)})` : ""}</TabsTrigger>
          <TabsTrigger value="invoices">Supplier invoices</TabsTrigger>
        </TabsList>
        <TabsContent value="plan" className="mt-4"><ReorderPlan key={filter} initialFilter={filter} /></TabsContent>
        <TabsContent value="orders" className="mt-4"><StockOrdersList /></TabsContent>
        <TabsContent value="invoices" className="mt-4"><SupplierInvoices /></TabsContent>
      </Tabs>
      <BillForm open={newBill} onClose={(id) => {
        setNewBill(false);
        if (!id) return;
        ["supplier-purchases", "stock-orders-summary", "stock-orders", "reorder-plan"].forEach((k) => qc.invalidateQueries({ queryKey: [k] }));
        pick("invoices");
        drill?.open({ type: "bill", id, label: "Supplier bill" });
      }} />
    </motion.div>
  );
}
