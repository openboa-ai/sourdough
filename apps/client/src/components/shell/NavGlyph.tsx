export type NavGlyphKind =
  | "sidebar"
  | "desk"
  | "decisions"
  | "work"
  | "finance"
  | "repo"
  | "app"
  | "plus"
  | "system"
  | "moon"
  | "sun";

/** Crisp 16px 1.5px-stroke monochrome geometric navigation glyphs. */
export function NavGlyph({ kind }: { kind: NavGlyphKind }) {
  const common = {
    width: 16,
    height: 16,
    viewBox: "0 0 16 16",
    fill: "none",
    stroke: "currentColor",
    strokeWidth: 1.5,
    strokeLinecap: "round" as const,
    strokeLinejoin: "round" as const,
    "aria-hidden": true as const,
  };

  switch (kind) {
    case "sidebar":
      return (
        <svg {...common}>
          <rect x="2" y="2.5" width="12" height="11" rx="2" />
          <line x1="6" y1="2.5" x2="6" y2="13.5" />
        </svg>
      );
    case "desk":
      return (
        <svg {...common}>
          <rect x="2.2" y="2.2" width="4.6" height="4.6" rx="1.1" />
          <rect x="9.2" y="2.2" width="4.6" height="4.6" rx="1.1" />
          <rect x="2.2" y="9.2" width="4.6" height="4.6" rx="1.1" />
          <rect x="9.2" y="9.2" width="4.6" height="4.6" rx="1.1" />
        </svg>
      );
    case "decisions":
      return (
        <svg {...common}>
          <path d="M2.5 8.5 L4.1 3.5 C4.3 2.9 4.8 2.5 5.4 2.5 H10.6 C11.2 2.5 11.7 2.9 11.9 3.5 L13.5 8.5" />
          <path d="M2.5 8.5 H5.6 L6.5 10.2 H9.5 L10.4 8.5 H13.5 V12 C13.5 12.8 12.8 13.5 12 13.5 H4 C3.2 13.5 2.5 12.8 2.5 12 Z" />
        </svg>
      );
    case "work":
      return (
        <svg {...common}>
          <path d="M8 2.2 L13.6 5.4 L8 8.6 L2.4 5.4 Z" />
          <path d="M2.4 8.4 L8 11.6 L13.6 8.4" />
          <path d="M2.4 11.2 L8 14.2 L13.6 11.2" />
        </svg>
      );
    case "finance":
      return (
        <svg {...common}>
          <line x1="2.5" y1="13" x2="13.5" y2="13" />
          <line x1="4.5" y1="10" x2="4.5" y2="7.5" />
          <line x1="8" y1="10" x2="8" y2="3.5" />
          <line x1="11.5" y1="10" x2="11.5" y2="5.8" />
        </svg>
      );
    case "repo":
      return (
        <svg {...common}>
          <circle cx="4.5" cy="3.5" r="1.5" />
          <circle cx="11.5" cy="5.5" r="1.5" />
          <circle cx="4.5" cy="12.5" r="1.5" />
          <path d="M4.5 5 V11 M11.5 7 C11.5 9.6 4.5 9.2 4.5 11" />
        </svg>
      );
    case "app":
      return (
        <svg {...common}>
          <path d="M8 2.2 L13.5 8 L8 13.8 L2.5 8 Z" />
          <circle cx="8" cy="8" r="1.4" fill="currentColor" stroke="none" />
        </svg>
      );
    case "plus":
      return (
        <svg {...common}>
          <line x1="8" y1="3.5" x2="8" y2="12.5" />
          <line x1="3.5" y1="8" x2="12.5" y2="8" />
        </svg>
      );
    case "system":
      return (
        <svg {...common}>
          <line x1="2.5" y1="5" x2="13.5" y2="5" />
          <circle cx="6" cy="5" r="1.6" fill="var(--yg-z-ground)" />
          <line x1="2.5" y1="11" x2="13.5" y2="11" />
          <circle cx="10.2" cy="11" r="1.6" fill="var(--yg-z-ground)" />
        </svg>
      );
    case "moon":
      return (
        <svg {...common}>
          <path d="M12.6 9.8 A5.2 5.2 0 0 1 6.2 3.4 A5.2 5.2 0 1 0 12.6 9.8 Z" />
        </svg>
      );
    case "sun":
      return (
        <svg {...common}>
          <circle cx="8" cy="8" r="2.6" />
          <path d="M8 2 V3.3 M8 12.7 V14 M2 8 H3.3 M12.7 8 H14 M3.8 3.8 L4.7 4.7 M11.3 11.3 L12.2 12.2 M12.2 3.8 L11.3 4.7 M4.7 11.3 L3.8 12.2" />
        </svg>
      );
  }
}
