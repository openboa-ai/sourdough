import {
  Badge,
  Button,
  Card,
  DataTable,
  PageHeader,
  Result,
  Skeleton,
  Stack,
  Text,
  type DataColumn,
  type DataRow,
} from "@openboa/yogurt";
import { useProjection } from "../../../api/useProjection";
import {
  formatMinorCurrency,
  formatNsWithClock,
  formatScaledQuantity,
} from "../../../lib/format";

interface TradingBookRow {
  book_id: string;
  name: string;
  environment: string;
  currency: string;
  cash_minor: number;
  status: string;
}

interface TradingPositionRow {
  book_id: string;
  instrument_id: string;
  net_quantity: number;
  net_quantity_scaled?: number;
  quantity_scale?: number;
  avg_cost_minor: number;
  updated_at_ns: number;
}

interface TradingOrderRow {
  order_id: string;
  book_id: string;
  instrument_id: string;
  side: string;
  quantity: number;
  status: string;
  created_at_ns: number;
}

interface TradingFillRow {
  fill_id: string;
  book_id: string;
  instrument_id: string;
  side: string;
  quantity: number;
  quantity_scaled?: number;
  quantity_scale?: number;
  fill_price_minor: number;
  notional_minor: number;
  fee_minor: number;
  currency: string;
  filled_at_ns: number;
}

interface TradingExtensionProjection {
  projection: string;
  company_id: string;
  domain_name: string;
  projection_id: string;
  as_of_ns: number;
  data: {
    books: TradingBookRow[];
    positions: TradingPositionRow[];
    orders: TradingOrderRow[];
    fills: TradingFillRow[];
    quotes: Record<
      string,
      { price_minor_units: number; observed_at_ns: number; source: string }
    >;
  };
}

export function TradingDeskView({ mode }: { mode: "live" | "paper" }) {
  const { data, loading, error, refetch } =
    useProjection<TradingExtensionProjection>("extensions/trading/book_summary");
  const isLive = mode === "live";

  if (loading && !data) {
    return (
      <Stack gap={16}>
        <PageHeader
          title={isLive ? "Live Trading" : "Sandbox Trading"}
          detail="Loading Trading domain books, positions, orders, fills, and live quotes via Domain projection..."
        />
        <Skeleton label="Loading trading desk" lines={6} />
      </Stack>
    );
  }

  if (!data) {
    return (
      <Result
        title={isLive ? "Live Trading unavailable" : "Sandbox Trading unavailable"}
        action={
          <Button emphasis="soft" shape="pill" onClick={refetch}>
            Retry
          </Button>
        }
      >
        {error ?? "Waiting for Trading domain projection."}
      </Result>
    );
  }

  const targetEnv = isLive ? "live" : "sandbox";
  const books = data.data.books.filter(
    (b) => b.environment === targetEnv || (!isLive && b.environment === "external_test")
  );
  const bookIds = new Set(books.map((b) => b.book_id));
  const positions = data.data.positions.filter((p) => bookIds.has(p.book_id));
  const fills = data.data.fills.filter((f) => bookIds.has(f.book_id));
  const quotes = Object.entries(data.data.quotes ?? {});

  const quoteCols: DataColumn[] = [
    { id: "instrument", label: "Instrument", kind: "identity" },
    { id: "price", label: "Price", kind: "numeric", align: "end" },
    { id: "source", label: "Source", kind: "role" },
    { id: "observed", label: "Observed", kind: "numeric", align: "end" },
  ];
  const quoteRows: DataRow[] = quotes.map(([inst, q]) => ({
    id: inst,
    cells: {
      instrument: <Text className="sd-mono">{inst}</Text>,
      price: (
        <Text className="sd-tabular">
          {formatMinorCurrency(q.price_minor_units, "USD")}
        </Text>
      ),
      source: (
        <Badge tone="neutral" variant="soft" dot={false}>
          {q.source}
        </Badge>
      ),
      observed: (
        <Text className="sd-tabular">
          {formatNsWithClock(q.observed_at_ns, "Unavailable")}
        </Text>
      ),
    },
  }));

  const bookCols: DataColumn[] = [
    { id: "name", label: "Book", kind: "identity" },
    { id: "env", label: "Environment", kind: "role" },
    { id: "cash", label: "Cash Balance", kind: "numeric", align: "end" },
    { id: "status", label: "Status", kind: "role" },
  ];
  const bookRows: DataRow[] = books.map((b) => ({
    id: b.book_id,
    cells: {
      name: (
        <Stack gap={2}>
          <Text variant="body">{b.name}</Text>
          <Text variant="meta" className="sd-mono">
            {b.book_id}
          </Text>
        </Stack>
      ),
      env: (
        <Badge tone="neutral" variant="outline" dot={false}>
          {b.environment}
        </Badge>
      ),
      cash: (
        <Text className="sd-tabular">
          {formatMinorCurrency(b.cash_minor, b.currency)}
        </Text>
      ),
      status: (
        <Badge tone={b.status === "open" ? "success" : "neutral"} dot={false}>
          {b.status}
        </Badge>
      ),
    },
  }));

  const posCols: DataColumn[] = [
    { id: "instrument", label: "Instrument", kind: "identity" },
    { id: "book", label: "Book", kind: "text" },
    { id: "qty", label: "Net Quantity", kind: "numeric", align: "end" },
    { id: "avg", label: "Avg Cost", kind: "numeric", align: "end" },
  ];
  const posRows: DataRow[] = positions.map((p) => ({
    id: `${p.book_id}:${p.instrument_id}`,
    cells: {
      instrument: <Text className="sd-mono">{p.instrument_id}</Text>,
      book: <Text className="sd-mono">{p.book_id}</Text>,
      qty: (
        <Text className="sd-tabular">
          {formatScaledQuantity(p.net_quantity, p.net_quantity_scaled, p.quantity_scale)}
        </Text>
      ),
      avg: <Text className="sd-tabular">{formatMinorCurrency(p.avg_cost_minor, "USD")}</Text>,
    },
  }));

  const fillCols: DataColumn[] = [
    { id: "fill", label: "Fill", kind: "identity" },
    { id: "side", label: "Side", kind: "role" },
    { id: "qty", label: "Qty", kind: "numeric", align: "end" },
    { id: "price", label: "Fill Price", kind: "numeric", align: "end" },
    { id: "fee", label: "Fee", kind: "numeric", align: "end" },
    { id: "time", label: "Filled", kind: "numeric", align: "end" },
  ];
  const fillRows: DataRow[] = fills.map((f) => ({
    id: f.fill_id,
    cells: {
      fill: (
        <Stack gap={2}>
          <Text className="sd-mono">{f.instrument_id}</Text>
          <Text variant="meta" className="sd-mono">
            {f.fill_id}
          </Text>
        </Stack>
      ),
      side: (
        <Badge tone={f.side === "buy" ? "brand" : "warning"} variant="soft" dot={false}>
          {f.side.toUpperCase()}
        </Badge>
      ),
      qty: (
        <Text className="sd-tabular">
          {formatScaledQuantity(f.quantity, f.quantity_scaled, f.quantity_scale)}
        </Text>
      ),
      price: (
        <Text className="sd-tabular">
          {formatMinorCurrency(f.fill_price_minor, f.currency)}
        </Text>
      ),
      fee: (
        <Text className="sd-tabular">{formatMinorCurrency(f.fee_minor, f.currency)}</Text>
      ),
      time: (
        <Text className="sd-tabular">
          {formatNsWithClock(f.filled_at_ns, "Unavailable")}
        </Text>
      ),
    },
  }));

  return (
    <Stack gap={12}>
      <PageHeader
        title={isLive ? "Live Trading" : "Sandbox Trading"}
        detail="Read-only Domain projection via Gateway (extensions/trading/book_summary)"
      />

      <div className="sd-split-equal">
        <Card title={`Books (${bookRows.length})`} variant="raised" density="compact">
          {bookRows.length === 0 ? (
            <Text variant="help">No {targetEnv} trading books opened yet.</Text>
          ) : (
            <DataTable caption="Trading books" columns={bookCols} rows={bookRows} />
          )}
        </Card>

        <Card title={`Live Quotes (${quoteRows.length})`} variant="raised" density="compact">
          {quoteRows.length === 0 ? (
            <Text variant="help">No quotes observed yet.</Text>
          ) : (
            <DataTable caption="Market quotes" columns={quoteCols} rows={quoteRows} />
          )}
        </Card>
      </div>

      <Card title={`Open Positions (${posRows.length})`} variant="raised" density="compact">
        {posRows.length === 0 ? (
          <Text variant="help">No open positions in this environment.</Text>
        ) : (
          <DataTable caption="Open positions" columns={posCols} rows={posRows} />
        )}
      </Card>

      <Card title={`Recent Fills (${fillRows.length})`} variant="raised" density="compact">
        {fillRows.length === 0 ? (
          <Text variant="help">No settled fills recorded yet.</Text>
        ) : (
          <DataTable caption="Settled fills" columns={fillCols} rows={fillRows} />
        )}
      </Card>
    </Stack>
  );
}
