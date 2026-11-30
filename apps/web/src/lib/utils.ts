import { clsx, type ClassValue } from "clsx";
import { twMerge } from "tailwind-merge";

export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs));
}

export function formatAddress(address: string, chars = 6): string {
  if (!address) return "";
  if (address.length <= chars * 2) return address;
  return `${address.slice(0, chars)}...${address.slice(-chars)}`;
}

export function formatNumber(num: number | string): string {
  const n = typeof num === "string" ? parseFloat(num) : num;
  if (isNaN(n)) return "0";
  if (n >= 1e9) return `${(n / 1e9).toFixed(2)}B`;
  if (n >= 1e6) return `${(n / 1e6).toFixed(2)}M`;
  if (n >= 1e3) return `${(n / 1e3).toFixed(2)}K`;
  return n.toLocaleString();
}

export function formatCurrency(value: number | string, currency = "USD"): string {
  const n = typeof value === "string" ? parseFloat(value) : value;
  if (isNaN(n)) return `$0.00`;
  return new Intl.NumberFormat("en-US", {
    style: "currency",
    currency,
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  }).format(n);
}

/**
 * An amount in whole units of its asset. The API converts base units using the
 * asset's own decimals, so no scaling happens in the browser.
 */
export function formatAssetAmount(amount?: number | null, symbol?: string | null): string {
  if (amount === undefined || amount === null || !Number.isFinite(amount)) return "-";
  const text = amount.toLocaleString("en-US", { maximumFractionDigits: 6 });
  return symbol ? `${text} ${symbol}` : text;
}

/**
 * Combine risk factors so that more evidence never lowers the result. Mirrors
 * `_calculate_overall_score` in the API's risk engine: one factor is taken at
 * face value, every other factor closes a share w * s / 100 of the remaining gap
 * to 100, and the largest such result is the score.
 */
export function aggregateRiskScore(factors: Array<{ score: number; weight: number }>): number {
  const active = factors.filter((f) => f.score > 0);
  const scores = active.map((f) => Math.min(f.score, 100));
  const keeps = active.map((f, i) => 1 - (Math.min(Math.max(f.weight, 0), 1) * scores[i]) / 100);

  return scores.reduce((best, score, lead) => {
    const remaining = keeps.reduce(
      (gap, keep, other) => (other === lead ? gap : gap * keep),
      100 - score
    );
    return Math.max(best, Math.min(100 - remaining, 100));
  }, 0);
}

export function formatDate(date: string | Date): string {
  const d = typeof date === "string" ? new Date(date) : date;
  return new Intl.DateTimeFormat("en-US", {
    year: "numeric",
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  }).format(d);
}

export function formatRelativeTime(date: string | Date): string {
  const d = typeof date === "string" ? new Date(date) : date;
  const now = new Date();
  const diffMs = now.getTime() - d.getTime();
  const diffSecs = Math.floor(diffMs / 1000);
  const diffMins = Math.floor(diffSecs / 60);
  const diffHours = Math.floor(diffMins / 60);
  const diffDays = Math.floor(diffHours / 24);

  if (diffSecs < 60) return "just now";
  if (diffMins < 60) return `${diffMins}m ago`;
  if (diffHours < 24) return `${diffHours}h ago`;
  if (diffDays < 7) return `${diffDays}d ago`;
  return formatDate(d);
}

export function getRiskColor(score: number): string {
  if (score >= 75) return "text-destructive";
  if (score >= 50) return "text-amber-400";
  if (score >= 25) return "text-yellow-400";
  return "text-green-400";
}

export function getRiskBg(score: number): string {
  if (score >= 75) return "bg-destructive/10 border-destructive/20";
  if (score >= 50) return "bg-amber-400/10 border-amber-400/20";
  if (score >= 25) return "bg-yellow-400/10 border-yellow-400/20";
  return "bg-green-400/10 border-green-400/20";
}

export function getConfidenceColor(confidence: string): string {
  switch (confidence) {
    case "CONFIRMED":
      return "text-green-400 bg-green-400/10 border-green-400/20";
    case "HIGH_CONFIDENCE":
      return "text-blue-400 bg-blue-400/10 border-blue-400/20";
    case "PROBABLE":
      return "text-amber-400 bg-amber-400/10 border-amber-400/20";
    default:
      return "text-muted-foreground bg-muted border-border";
  }
}

export function debounce<T extends (...args: unknown[]) => unknown>(
  fn: T,
  ms: number
): (...args: Parameters<T>) => void {
  let timeoutId: ReturnType<typeof setTimeout>;
  return (...args: Parameters<T>) => {
    clearTimeout(timeoutId);
    timeoutId = setTimeout(() => fn(...args), ms);
  };
}