import { useEffect, useState } from "react";
import { Link, useNavigate, useOutletContext, useSearchParams } from "react-router-dom";
import type { User } from "@supabase/supabase-js";

import { supabase } from "@/integrations/supabase/client";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { Button } from "@/components/ui/button";
import { LanguageToggle } from "@/components/language";
import {
  cancelSubscription,
  FlightApiError,
  listSubscriptions,
  MAX_TARGET_PRICE,
  saveSubscription,
  type RouteKey,
  type Subscription,
} from "@/lib/flight-api";
import { useLanguage } from "@/lib/language";

const routes: Array<{
  route: RouteKey;
  city: string;
  english: string;
}> = [
  { route: "TPE-TYO", city: "台北 → 東京", english: "Taipei to Tokyo" },
  { route: "TPE-SEL", city: "台北 → 首爾", english: "Taipei to Seoul" },
  { route: "TPE-LON", city: "台北 → 倫敦", english: "Taipei to London" },
];

// ECPay normally confirms within seconds of the browser returning.
const CONFIRM_INTERVAL_MS = 4000;
const CONFIRM_ATTEMPTS = 15;

const messages = {
  "zh-TW": {
    unauthorized: "登入已過期，請登出後重新登入。",
    network: "無法連線到伺服器，請檢查網路後再試一次。",
    not_configured: "航線服務尚未設定完成，請稍後再試。",
    conflict: "訂閱狀態剛剛有變動，請重新整理頁面後再試。",
    cancel_failed: "綠界目前無法取消這筆訂閱，你的訂閱沒有變更，請稍後再試。",
    unsupported_email: "這個 Email 含有付款系統不支援的字元，請改用其他 Email 註冊。",
    unknown: "系統暫時無法處理，請稍後再試。",
    invalidTarget: `請輸入 1 到 ${MAX_TARGET_PRICE.toLocaleString()} 之間的整數金額。`,
    updated: "目標價已更新。",
    cancelled: "訂閱已取消，降價通知會持續到有效期結束。",
    cancelledNow: "訂閱已取消，降價通知已停止，之後不會再扣款。",
    confirming: "正在等待綠界確認付款，通常只需幾秒鐘，請勿重複付款。",
    confirmed: "付款成功，已開始追蹤。票價達標時會寄 Email 通知你。",
    confirmLate: "綠界尚未回傳付款結果。若你已完成付款，請稍後重新整理頁面，不要重複付款。",
    paymentFailed: "付款沒有完成，訂閱尚未開始。你可以重新付款。",
  },
  en: {
    unauthorized: "Your session has expired. Sign out, then sign in again.",
    network: "Could not reach the server. Check your connection and try again.",
    not_configured: "Route tracking is not set up yet. Please try again later.",
    conflict: "This subscription just changed. Reload the page and try again.",
    cancel_failed:
      "ECPay could not cancel this subscription. Nothing has changed; please try again later.",
    unsupported_email:
      "Your email contains characters the payment system does not support. Please sign up with another address.",
    unknown: "Something went wrong. Please try again later.",
    invalidTarget: `Enter a whole amount from 1 to ${MAX_TARGET_PRICE.toLocaleString()}.`,
    updated: "Target fare updated.",
    cancelled: "Subscription cancelled. Alerts continue until the paid period ends.",
    cancelledNow: "Subscription cancelled. Alerts have stopped and you won’t be charged again.",
    confirming:
      "Waiting for ECPay to confirm your payment. This usually takes a few seconds; please don’t pay again.",
    confirmed: "Payment confirmed. We’ll email you when a fare meets your target.",
    confirmLate:
      "ECPay has not confirmed the payment yet. If you have paid, reload this page later instead of paying again.",
    paymentFailed: "The payment was not completed, so tracking has not started. You can try again.",
  },
};

type MessageKey = keyof (typeof messages)["en"];
// Keys, not text, so a visible notice follows the language switch.
type Notice = { key: MessageKey; route?: RouteKey | undefined; isError?: boolean };

function errorKey(error: unknown): MessageKey {
  if (error instanceof FlightApiError && error.code in messages.en) {
    return error.code as MessageKey;
  }
  return "unknown";
}

function isPast(value?: string) {
  return new Date(value ?? "").getTime() < Date.now();
}

/** The stored status plus what the calendar says about it. */
function subscriptionState(subscription?: Subscription) {
  const state = subscription?.subscription_status ?? "expired";
  if (state === "active") {
    if (isPast(subscription?.grace_period_end)) return "lapsed";
    return isPast(subscription?.current_period_end) ? "past_due" : "active";
  }
  // The backend marks a cancelled route as expired only on its next fare check.
  if (state === "cancelled" && !(new Date(subscription?.current_period_end ?? "") >= new Date())) {
    return "expired";
  }
  return state;
}

/** ECPay may still charge these, so they can be cancelled. */
const cancellable = new Set(["active", "past_due", "lapsed"]);

function byRoute(items: Subscription[]): Partial<Record<RouteKey, Subscription>> {
  return Object.fromEntries(items.map((item) => [item.route, item]));
}

function NoticeText({ notice, text }: { notice: Notice; text: string }) {
  return (
    <p
      className={notice.isError ? "dashboard-message is-error" : "dashboard-message"}
      role={notice.isError ? "alert" : "status"}
    >
      {text}
    </p>
  );
}

export default function AppShell() {
  const { user } = useOutletContext<{ user: User }>();
  const { locale } = useLanguage();
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  // Where ECPay sent the browser back to; read once, then removed from the URL
  // so that a reload or bookmark does not repeat the message.
  const [purchase] = useState(() => ({
    result: searchParams.get("purchase"),
    route: routes.find((item) => item.route === searchParams.get("route"))?.route,
  }));
  const [subscriptions, setSubscriptions] = useState<Partial<Record<RouteKey, Subscription>>>({});
  const [targets, setTargets] = useState<Record<RouteKey, string>>({
    "TPE-TYO": "12000",
    "TPE-SEL": "10000",
    "TPE-LON": "30000",
  });
  const [loadState, setLoadState] = useState<"loading" | "ready" | "error">("loading");
  const [loadAttempt, setLoadAttempt] = useState(0);
  const [confirming, setConfirming] = useState(purchase.result === "success");
  const [busy, setBusy] = useState<{ route: RouteKey; action: "save" | "cancel" } | null>(null);
  const [cancelTarget, setCancelTarget] = useState<RouteKey | null>(null);
  const [notice, setNotice] = useState<Notice | null>(() => {
    if (purchase.result === "success") return { key: "confirming", route: purchase.route };
    if (purchase.result === "failed") {
      return { key: "paymentFailed", route: purchase.route, isError: true };
    }
    return null;
  });
  const isChinese = locale === "zh-TW";
  const text = messages[locale];
  const copy = isChinese
    ? {
        signOut: "登出",
        console: "我的航線",
        intro:
          "選擇航線並設定你願意支付的最高價格。我們每 30 分鐘檢查一次下個月的票價，達標時會寄 Email 通知你。",
        billing:
          "每條航線為獨立的月訂閱，透過綠界（ECPay）以信用卡每月自動扣款，可隨時取消；費用以付款頁顯示的金額為準。",
        loadError: "無法讀取你的訂閱狀態。",
        retry: "重新載入",
        activeBadge: "追蹤中",
        pendingBadge: "待付款",
        pastDueBadge: "待續扣",
        lapsedBadge: "已暫停",
        cancelledBadge: "已取消",
        expiredBadge: "已結束",
        target: "目標票價",
        syncing: "同步中…",
        unavailable: "無法取得狀態",
        tracking: (target: number) => `目前目標價：NT$${target.toLocaleString()}`,
        pending: "完成付款後才會開始通知",
        pastDue: (date: string) =>
          `尚未收到本期續扣款項，通知保留至 ${date}。請確認信用卡是否有效。`,
        lapsed: "未收到續扣款項，通知已暫停。重新訂閱即可恢復，舊的扣款約定會自動終止。",
        validUntil: (date: string) => `通知持續至 ${date}`,
        ended: "訂閱已結束，重新訂閱即可恢復通知",
        inactive: "尚未訂閱，付款後開始通知",
        saving: "處理中…",
        confirmingButton: "確認付款中…",
        update: "更新目標價",
        start: "開始追蹤",
        completePayment: "前往付款",
        resubscribe: "重新訂閱",
        cancel: "取消訂閱",
        cancelling: "取消中…",
        cancelTitle: (name: string) => `要取消「${name}」的訂閱嗎？`,
        cancelBody: (date: string | null) =>
          `取消後不會再扣款，降價通知會持續到${date ? ` ${date}` : "已付款的期間結束"}。之後若要恢復，需要重新付款訂閱。`,
        cancelBodyNow: "取消後不會再扣款，降價通知會立即停止。之後若要恢復，需要重新付款訂閱。",
        keep: "保留訂閱",
        confirmCancel: "確認取消",
        horizon: "持續追蹤更好的票價",
      }
    : {
        signOut: "Sign out",
        console: "My routes",
        intro:
          "Choose a route and the highest price you are willing to pay. We check next month’s fares every 30 minutes and email you when a fare meets your target.",
        billing:
          "Each route is a separate monthly subscription, charged automatically to your credit card through ECPay. Cancel anytime. The payment page shows the exact price.",
        loadError: "Could not load your subscriptions.",
        retry: "Reload",
        activeBadge: "Tracking",
        pendingBadge: "Payment pending",
        pastDueBadge: "Renewal due",
        lapsedBadge: "Paused",
        cancelledBadge: "Cancelled",
        expiredBadge: "Ended",
        target: "Target fare",
        syncing: "Loading…",
        unavailable: "Status unavailable",
        tracking: (target: number) => `Current target: NT$${target.toLocaleString()}`,
        pending: "Alerts start after payment is confirmed",
        pastDue: (date: string) =>
          `We haven’t received this renewal yet. Alerts continue until ${date}; please check your card.`,
        lapsed:
          "The renewal was not paid, so alerts are paused. Resubscribe to resume; the old payment agreement will be stopped.",
        validUntil: (date: string) => `Alerts continue until ${date}`,
        ended: "This subscription has ended. Resubscribe to resume alerts.",
        inactive: "Not subscribed. Alerts start after payment.",
        saving: "Working…",
        confirmingButton: "Confirming payment…",
        update: "Update target",
        start: "Start tracking",
        completePayment: "Go to payment",
        resubscribe: "Resubscribe",
        cancel: "Cancel subscription",
        cancelling: "Cancelling…",
        cancelTitle: (name: string) => `Cancel your ${name} subscription?`,
        cancelBody: (date: string | null) =>
          `You won’t be charged again, and alerts continue until ${date ?? "the paid period ends"}. To resume after that, you’ll need to subscribe and pay again.`,
        cancelBodyNow:
          "You won’t be charged again, and alerts stop immediately. To resume, you’ll need to subscribe and pay again.",
        keep: "Keep subscription",
        confirmCancel: "Yes, cancel",
        horizon: "Watching for a better fare",
      };

  function formatDate(value?: string) {
    const date = new Date(value ?? "");
    if (Number.isNaN(date.getTime())) return null;
    // Same calendar day as in our emails, wherever the browser is.
    return date.toLocaleDateString(locale, { timeZone: "Asia/Taipei" });
  }

  useEffect(() => {
    if (purchase.result) setSearchParams({}, { replace: true });
  }, [purchase, setSearchParams]);

  useEffect(() => {
    let current = true;
    setLoadState("loading");
    listSubscriptions().then(
      (items) => {
        if (!current) return;
        setSubscriptions(byRoute(items));
        setTargets((previous) => ({
          ...previous,
          ...Object.fromEntries(items.map((item) => [item.route, String(item.target_price)])),
        }));
        setLoadState("ready");
      },
      (error: unknown) => {
        if (!current) return;
        setLoadState("error");
        setNotice({ key: errorKey(error), isError: true });
      },
    );
    return () => {
      current = false;
    };
  }, [user.id, loadAttempt]);

  // After checkout, wait for the server-side callback instead of leaving a
  // "pay" button that invites a second charge.
  useEffect(() => {
    if (!confirming) return;
    let current = true;
    let attempts = 0;
    let timer: number;

    async function check() {
      attempts += 1;
      const items = await listSubscriptions().catch(() => null);
      if (!current) return;
      if (items) {
        const next = byRoute(items);
        setSubscriptions(next);
        const waiting = purchase.route
          ? next[purchase.route]?.subscription_status !== "active"
          : items.some((item) => item.subscription_status === "pending_payment");
        if (!waiting) {
          setConfirming(false);
          setNotice({ key: "confirmed", route: purchase.route });
          return;
        }
      }
      if (attempts >= CONFIRM_ATTEMPTS) {
        setConfirming(false);
        setNotice({ key: "confirmLate", route: purchase.route });
        return;
      }
      timer = window.setTimeout(check, CONFIRM_INTERVAL_MS);
    }

    timer = window.setTimeout(check, CONFIRM_INTERVAL_MS / 2);
    return () => {
      current = false;
      window.clearTimeout(timer);
    };
  }, [confirming, purchase]);

  async function signOut() {
    // Also clears this browser's session when the request itself fails.
    await supabase.auth.signOut();
    navigate("/", { replace: true });
  }

  async function save(route: RouteKey) {
    const targetPrice = Number(targets[route]);
    if (!Number.isInteger(targetPrice) || targetPrice < 1 || targetPrice > MAX_TARGET_PRICE) {
      setNotice({ key: "invalidTarget", route, isError: true });
      return;
    }

    setBusy({ route, action: "save" });
    setNotice(null);
    try {
      const result = await saveSubscription(route, targetPrice);
      if (result.checkoutDocument !== undefined) {
        document.open();
        document.write(result.checkoutDocument);
        document.close();
        return;
      }
      setSubscriptions((previous) => ({ ...previous, [route]: result.subscription }));
      setNotice({ key: "updated", route });
    } catch (error) {
      setNotice({ key: errorKey(error), route, isError: true });
    }
    setBusy(null);
  }

  async function cancel(route: RouteKey) {
    setBusy({ route, action: "cancel" });
    setNotice(null);
    try {
      const subscription = await cancelSubscription(route);
      setSubscriptions((previous) => ({ ...previous, [route]: subscription }));
      setNotice({
        key: isPast(subscription.current_period_end) ? "cancelledNow" : "cancelled",
        route,
      });
    } catch (error) {
      setNotice({ key: errorKey(error), route, isError: true });
    }
    setBusy(null);
  }

  const cancelItem = routes.find((item) => item.route === cancelTarget);

  return (
    <div className="dashboard-surface text-foreground">
      <header className="dashboard-header border-b">
        <div className="mx-auto flex max-w-5xl items-center justify-between px-5 py-4">
          <Link to="/" className="brand-lockup" aria-label="Flight Price Notifier home">
            <span className="brand-symbol" aria-hidden="true">
              ✦
            </span>
            <span>
              Flight Price
              <br />
              Notifier
            </span>
          </Link>
          <div className="flex items-center gap-2">
            <LanguageToggle />
            <Button variant="secondary" size="sm" className="solar-button" onClick={signOut}>
              {copy.signOut}
            </Button>
          </div>
        </div>
      </header>

      <main className="dashboard-content">
        <div className="mx-auto max-w-5xl px-5 py-16 sm:py-20">
          <div className="mb-5 user-signal">{copy.console}</div>
          <h1 className="text-3xl font-semibold tracking-tight wrap-anywhere sm:text-5xl">
            Hi {user.email}
          </h1>
          <p className="mt-4 max-w-2xl text-sm leading-relaxed text-muted-foreground sm:text-base">
            {copy.intro}
          </p>
          <p className="mt-2 max-w-2xl text-sm leading-relaxed text-muted-foreground">
            {copy.billing}
          </p>

          {notice && !notice.route ? (
            <div className="mt-6">
              <NoticeText
                notice={notice}
                text={
                  loadState === "error" ? `${copy.loadError} ${text[notice.key]}` : text[notice.key]
                }
              />
            </div>
          ) : null}
          {loadState === "error" ? (
            <Button
              className="solar-button mt-3"
              onClick={() => {
                setNotice(null);
                setLoadAttempt((attempt) => attempt + 1);
              }}
              size="sm"
              type="button"
            >
              {copy.retry}
            </Button>
          ) : null}

          <div className="subscription-grid mt-8">
            {routes.map((item) => {
              const subscription = subscriptions[item.route];
              const state = subscriptionState(subscription);
              const action = busy?.route === item.route ? busy.action : null;
              const isConfirming =
                confirming &&
                state !== "active" &&
                (purchase.route ? purchase.route === item.route : state === "pending_payment");
              const locked = busy !== null || loadState !== "ready";
              const statusLabel = {
                active: copy.activeBadge,
                past_due: copy.pastDueBadge,
                lapsed: copy.lapsedBadge,
                pending_payment: copy.pendingBadge,
                cancelled: copy.cancelledBadge,
                expired: copy.expiredBadge,
              }[state];
              const statusText = !subscription
                ? copy.inactive
                : {
                    active: copy.tracking(subscription.target_price),
                    past_due: copy.pastDue(formatDate(subscription.grace_period_end) ?? ""),
                    lapsed: copy.lapsed,
                    pending_payment: copy.pending,
                    cancelled: copy.validUntil(formatDate(subscription.current_period_end) ?? ""),
                    expired: copy.ended,
                  }[state];
              // Only a running agreement can be updated in place; every other
              // state leads to the payment page and must say so.
              const submitLabel = !subscription
                ? copy.start
                : {
                    active: copy.update,
                    past_due: copy.update,
                    lapsed: copy.resubscribe,
                    pending_payment: copy.completePayment,
                    cancelled: copy.resubscribe,
                    expired: copy.resubscribe,
                  }[state];
              return (
                <form
                  className="route-card"
                  key={item.route}
                  noValidate
                  onSubmit={(event) => {
                    event.preventDefault();
                    void save(item.route);
                  }}
                >
                  <div className="flex items-start justify-between gap-4">
                    <div>
                      <p className="route-code">{item.route}</p>
                      <h2 className="mt-3 text-2xl font-semibold tracking-tight">
                        {isChinese ? item.city : item.english}
                      </h2>
                      <p className="mt-1 text-sm text-muted-foreground">
                        {isChinese ? item.english : item.city}
                      </p>
                      {subscription ? (
                        <span className="subscription-badge">{statusLabel}</span>
                      ) : null}
                    </div>
                    <span className="route-orbit" aria-hidden="true">
                      ✦
                    </span>
                  </div>

                  <label
                    className="mt-8 block text-xs font-bold uppercase tracking-[0.16em] text-muted-foreground"
                    htmlFor={`target-${item.route}`}
                  >
                    {copy.target}
                  </label>
                  <div className="mt-2 flex items-center gap-2">
                    <span className="text-sm font-bold text-primary">NT$</span>
                    <input
                      aria-invalid={notice?.key === "invalidTarget" && notice.route === item.route}
                      className="route-target"
                      id={`target-${item.route}`}
                      inputMode="numeric"
                      max={MAX_TARGET_PRICE}
                      min="1"
                      onChange={(event) =>
                        setTargets((previous) => ({
                          ...previous,
                          [item.route]: event.target.value,
                        }))
                      }
                      required
                      type="number"
                      value={targets[item.route]}
                    />
                  </div>

                  <div className="signal-line mt-7" />
                  <div className="mt-4 flex flex-wrap items-center justify-between gap-3">
                    <p className="text-xs text-muted-foreground">
                      {loadState === "loading"
                        ? copy.syncing
                        : loadState === "error"
                          ? copy.unavailable
                          : statusText}
                    </p>
                    <div className="ml-auto flex flex-wrap items-center justify-end gap-2">
                      {cancellable.has(state) ? (
                        <Button
                          className="quiet-button"
                          disabled={locked}
                          onClick={() => setCancelTarget(item.route)}
                          size="sm"
                          type="button"
                          variant="ghost"
                        >
                          {action === "cancel" ? copy.cancelling : copy.cancel}
                        </Button>
                      ) : null}
                      <Button
                        className="solar-button"
                        disabled={locked || isConfirming}
                        size="sm"
                        type="submit"
                      >
                        {action === "save"
                          ? copy.saving
                          : isConfirming
                            ? copy.confirmingButton
                            : submitLabel}
                      </Button>
                    </div>
                  </div>
                  {notice?.route === item.route ? (
                    <div className="mt-4">
                      <NoticeText notice={notice} text={text[notice.key]} />
                    </div>
                  ) : null}
                </form>
              );
            })}
          </div>

          <p className="mt-8 text-xs font-semibold uppercase tracking-[0.18em] text-primary">
            {copy.horizon}
          </p>
        </div>
      </main>

      <AlertDialog
        open={cancelItem !== undefined}
        onOpenChange={(open) => {
          if (!open) setCancelTarget(null);
        }}
      >
        {cancelItem ? (
          <AlertDialogContent className="w-[calc(100%-2.5rem)] rounded-2xl">
            <AlertDialogHeader>
              <AlertDialogTitle>
                {copy.cancelTitle(isChinese ? cancelItem.city : cancelItem.english)}
              </AlertDialogTitle>
              <AlertDialogDescription>
                {isPast(subscriptions[cancelItem.route]?.current_period_end)
                  ? copy.cancelBodyNow
                  : copy.cancelBody(
                      formatDate(subscriptions[cancelItem.route]?.current_period_end),
                    )}
              </AlertDialogDescription>
            </AlertDialogHeader>
            <AlertDialogFooter>
              <AlertDialogCancel className="rounded-full">{copy.keep}</AlertDialogCancel>
              <AlertDialogAction
                className="solar-button"
                onClick={() => void cancel(cancelItem.route)}
              >
                {copy.confirmCancel}
              </AlertDialogAction>
            </AlertDialogFooter>
          </AlertDialogContent>
        ) : null}
      </AlertDialog>
    </div>
  );
}
