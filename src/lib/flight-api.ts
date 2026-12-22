import { supabase } from "@/integrations/supabase/client";

export type RouteKey = "TPE-TYO" | "TPE-SEL" | "TPE-LON";

export type Subscription = {
  route: RouteKey;
  target_price: number;
  currency: "TWD";
  subscription_status?: "active" | "pending_payment" | "cancelled" | "expired";
  current_period_end?: string;
  /** Active only: when alerts stop if the renewal stays unpaid. */
  grace_period_end?: string;
};

/** Mirrors MAX_TARGET_PRICE in aws/subscriptions/save/index.py. */
export const MAX_TARGET_PRICE = 1_000_000;

/** `code` is stable and gets translated by the UI; the message is for logs only. */
export class FlightApiError extends Error {
  constructor(readonly code: string) {
    super(`Flight API request failed: ${code}`);
  }
}

async function request(path: string, body?: unknown) {
  const baseUrl = import.meta.env.VITE_FLIGHT_API_URL?.replace(/\/$/, "");
  if (!baseUrl) throw new FlightApiError("not_configured");

  // The API identifies the user from this token, never from an email we send.
  const { data } = await supabase.auth.getSession();
  if (!data.session) throw new FlightApiError("unauthorized");

  let response: Response;
  try {
    response = await fetch(`${baseUrl}${path}`, {
      method: body === undefined ? "GET" : "POST",
      headers: {
        authorization: `Bearer ${data.session.access_token}`,
        ...(body === undefined ? {} : { "content-type": "application/json" }),
      },
      ...(body === undefined ? {} : { body: JSON.stringify(body) }),
    });
  } catch {
    throw new FlightApiError("network");
  }

  if (!response.ok) {
    const payload = (await response.json().catch(() => null)) as { code?: string } | null;
    throw new FlightApiError(
      payload?.code ?? (response.status === 401 ? "unauthorized" : "unknown"),
    );
  }
  return response;
}

async function json<T>(response: Response) {
  try {
    return (await response.json()) as T;
  } catch {
    throw new FlightApiError("unknown");
  }
}

export async function listSubscriptions() {
  const { items } = await json<{ items?: Subscription[] }>(await request("/subscriptions"));
  if (!Array.isArray(items)) throw new FlightApiError("unknown");
  return items;
}

/** Resolves to the updated subscription, or to the ECPay checkout page to show. */
export async function saveSubscription(route: RouteKey, targetPrice: number) {
  const response = await request("/subscribe", { route, target_price: targetPrice });
  if ((response.headers.get("content-type") ?? "").includes("text/html")) {
    return { checkoutDocument: await response.text() };
  }
  return { subscription: await json<Subscription>(response) };
}

export async function cancelSubscription(route: RouteKey) {
  return json<Subscription>(await request("/cancel", { route }));
}
