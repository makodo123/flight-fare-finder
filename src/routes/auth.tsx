import { useEffect, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { isAuthRetryableFetchError, type AuthError } from "@supabase/supabase-js";
import { supabase } from "@/integrations/supabase/client";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { LanguageToggle } from "@/components/language";
import { useLanguage } from "@/lib/language";

type AuthMode = "signin" | "signup";
type NoticeKey =
  | "confirm"
  | "invalid_credentials"
  | "email_not_confirmed"
  | "user_already_exists"
  | "weak_password"
  | "email_address_invalid"
  | "rate_limit"
  | "signup_disabled"
  | "network"
  | "unknown";

// Supabase messages are English only; its error codes are stable, so we
// translate those instead.
function noticeKey(error: AuthError): NoticeKey {
  if (isAuthRetryableFetchError(error)) return "network";
  switch (error.code) {
    case "invalid_credentials":
      return "invalid_credentials";
    case "email_not_confirmed":
      return "email_not_confirmed";
    case "weak_password":
      return "weak_password";
    case "email_address_invalid":
      return "email_address_invalid";
    case "signup_disabled":
      return "signup_disabled";
    case "user_already_exists":
    case "email_exists":
      return "user_already_exists";
    case "over_request_rate_limit":
    case "over_email_send_rate_limit":
      return "rate_limit";
    default:
      return "unknown";
  }
}

export default function AuthPage({ mode }: { mode: AuthMode }) {
  const { locale } = useLanguage();
  const navigate = useNavigate();
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [notice, setNotice] = useState<NoticeKey | null>(null);
  const [loading, setLoading] = useState(false);
  const isChinese = locale === "zh-TW";
  const copy = isChinese
    ? {
        back: "← 回到 Flight Price Notifier",
        eyebrow: "機票降價通知",
        signIn: "登入",
        signUp: "註冊",
        description: mode === "signin" ? "使用 Email 與密碼登入。" : "使用 Email 與密碼建立帳號。",
        password: "密碼",
        wait: "請稍候…",
        missingAccount: "還沒有帳號？前往註冊",
        existingAccount: "已經有帳號？前往登入",
        notices: {
          confirm: "請到信箱點選確認信中的連結，再回來登入。若你已註冊過，請直接登入。",
          invalid_credentials: "Email 或密碼不正確。",
          email_not_confirmed: "這個帳號還沒完成信箱確認，請先點選確認信中的連結。",
          user_already_exists: "這個 Email 已經註冊過，請直接登入。",
          weak_password: "密碼強度不足，請換一組更長或更複雜的密碼。",
          email_address_invalid: "請輸入有效的 Email。",
          rate_limit: "嘗試次數過多，請稍候幾分鐘再試。",
          signup_disabled: "目前暫停開放註冊。",
          network: "無法連線到伺服器，請檢查網路後再試一次。",
          unknown: "系統暫時無法處理，請稍後再試。",
        } satisfies Record<NoticeKey, string>,
      }
    : {
        back: "← Back to Flight Price Notifier",
        eyebrow: "Fare drop alerts",
        signIn: "Sign in",
        signUp: "Sign up",
        description:
          mode === "signin"
            ? "Sign in with your email and password."
            : "Create an account with your email and password.",
        password: "Password",
        wait: "Please wait…",
        missingAccount: "New here? Create an account",
        existingAccount: "Already have an account? Sign in",
        notices: {
          confirm:
            "Open the confirmation link in your inbox, then sign in. If you already have an account, just sign in.",
          invalid_credentials: "Incorrect email or password.",
          email_not_confirmed: "Confirm your email first using the link we sent you.",
          user_already_exists: "This email is already registered. Please sign in instead.",
          weak_password: "That password is too weak. Try a longer or more complex one.",
          email_address_invalid: "Enter a valid email address.",
          rate_limit: "Too many attempts. Wait a few minutes and try again.",
          signup_disabled: "Sign-ups are currently closed.",
          network: "Could not reach the server. Check your connection and try again.",
          unknown: "Something went wrong. Please try again later.",
        } satisfies Record<NoticeKey, string>,
      };

  useEffect(() => {
    supabase.auth.getSession().then(({ data }) => {
      if (data.session) navigate("/app", { replace: true });
    });
  }, [navigate]);

  // Both pages share this component, so the browser's back button keeps state.
  useEffect(() => setNotice(null), [mode]);

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    setNotice(null);
    setLoading(true);
    const { error } =
      mode === "signin"
        ? await supabase.auth.signInWithPassword({ email, password })
        : await supabase.auth.signUp({
            email,
            password,
            options: { emailRedirectTo: `${window.location.origin}/app` },
          });
    setLoading(false);
    if (error) {
      setNotice(noticeKey(error));
      return;
    }
    const { data } = await supabase.auth.getSession();
    if (data.session) navigate("/app", { replace: true });
    else setNotice("confirm");
  }

  return (
    <div className="auth-surface flex items-center justify-center px-5 py-16">
      <div className="auth-content w-full max-w-sm">
        <div className="mb-4 flex justify-end">
          <LanguageToggle />
        </div>
        <Link to="/" className="auth-back mb-7 block text-center">
          {copy.back}
        </Link>
        <div className="auth-card">
          <div className="eyebrow-chip mb-5">{copy.eyebrow}</div>
          <h1 className="text-2xl font-semibold tracking-tight">
            {mode === "signin" ? copy.signIn : copy.signUp}
          </h1>
          <p className="mt-2 text-sm text-muted-foreground">{copy.description}</p>
          <form className="mt-6 space-y-4" onSubmit={handleSubmit}>
            <div className="space-y-2">
              <Label className="auth-label" htmlFor="email">
                Email
              </Label>
              <Input
                className="auth-input"
                id="email"
                type="email"
                autoComplete="email"
                required
                value={email}
                onChange={(e) => setEmail(e.target.value)}
              />
            </div>
            <div className="space-y-2">
              <Label className="auth-label" htmlFor="password">
                {copy.password}
              </Label>
              <Input
                className="auth-input"
                id="password"
                type="password"
                autoComplete={mode === "signin" ? "current-password" : "new-password"}
                required
                minLength={6}
                value={password}
                onChange={(e) => setPassword(e.target.value)}
              />
            </div>
            {notice ? (
              <p
                className={
                  notice === "confirm" ? "text-sm text-primary" : "text-sm text-destructive"
                }
                role={notice === "confirm" ? "status" : "alert"}
              >
                {copy.notices[notice]}
              </p>
            ) : null}
            <Button type="submit" className="solar-button auth-submit" disabled={loading}>
              {loading ? copy.wait : mode === "signin" ? copy.signIn : copy.signUp}
            </Button>
          </form>
          <button
            type="button"
            className="auth-switch mt-5 w-full text-center"
            onClick={() => navigate(mode === "signin" ? "/sign-up" : "/sign-in")}
          >
            {mode === "signin" ? copy.missingAccount : copy.existingAccount}
          </button>
        </div>
      </div>
    </div>
  );
}
