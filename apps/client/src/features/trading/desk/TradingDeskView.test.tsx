import { render } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { TradingDeskView } from "./TradingDeskView";

vi.mock("../../../api/useProjection", () => ({
  useProjection: () => ({
    loading: false,
    error: null,
    refetch: vi.fn(),
    data: {
      projection: "extension:trading/book_summary",
      company_id: "co-1",
      domain_name: "trading",
      projection_id: "book_summary",
      as_of_ns: 1_700_000_000_000_000_000,
      data: {
        books: [
          {
            book_id: "book-sandbox-1",
            name: "Alpha Sandbox",
            environment: "sandbox",
            currency: "USD",
            cash_minor: 9_000_000,
            status: "open",
            created_at_ns: 1_700_000_000_000_000_000,
          },
        ],
        positions: [
          {
            book_id: "book-sandbox-1",
            instrument_id: "BTC-USDT",
            net_quantity: 2,
            avg_cost_minor: 5_000_000,
            updated_at_ns: 1_700_000_000_000_000_000,
          },
        ],
        fills: [
          {
            fill_id: "fill-sandbox-1",
            book_id: "book-sandbox-1",
            order_id: "ord-sandbox-1",
            instrument_id: "BTC-USDT",
            side: "buy",
            quantity: 2,
            fill_price_minor: 5_000_000,
            notional_minor: 10_000_000,
            fee_minor: 10_000,
            currency: "USD",
            filled_at_ns: 1_700_000_000_000_000_000,
          },
        ],
        orders: [],
        quotes: {},
      },
    },
  }),
}));

describe("TradingDeskView environment scoping", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("hides sandbox positions and fills on Live Trading when no live books exist", () => {
    const { container } = render(<TradingDeskView mode="live" />);
    const text = container.textContent ?? "";
    expect(text).toContain("Live Trading");
    expect(text).toContain("Open Positions (0)");
    expect(text).toContain("Recent Fills (0)");
    expect(text).not.toContain("book-sandbox-1");
    expect(text).not.toContain("Alpha Sandbox");
  });

  it("renders sandbox positions and fills on Sandbox Trading", () => {
    const { container } = render(<TradingDeskView mode="paper" />);
    const text = container.textContent ?? "";
    expect(text).toContain("Sandbox Trading");
    expect(text).toContain("Open Positions (1)");
    expect(text).toContain("Recent Fills (1)");
    expect(text).toContain("Alpha Sandbox");
    expect(text).toContain("BTC-USDT");
  });
});
