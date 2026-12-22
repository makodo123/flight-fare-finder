import { useEffect, useState } from "react";
import { Navigate, Outlet, useLocation } from "react-router-dom";
import { isAuthRetryableFetchError, type User } from "@supabase/supabase-js";

import { useLanguage } from "@/lib/language";
import { supabase } from "@/integrations/supabase/client";

export default function ProtectedRoute() {
  const location = useLocation();
  const { locale } = useLanguage();
  const [user, setUser] = useState<User | null>(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    let mounted = true;

    void supabase.auth.getUser().then(({ data, error }) => {
      if (!mounted) return;
      // An unreachable auth server says nothing about the session. Dropping the
      // user here would bounce between /app and /sign-in, which still sees it.
      if (error && isAuthRetryableFetchError(error)) return;
      setUser(error ? null : data.user);
      setLoading(false);
    });

    const {
      data: { subscription },
    } = supabase.auth.onAuthStateChange((_event, session) => {
      if (!mounted) return;
      setUser(session?.user ?? null);
      setLoading(false);
    });

    return () => {
      mounted = false;
      subscription.unsubscribe();
    };
  }, []);

  if (loading) {
    return (
      <div className="grid min-h-screen place-items-center bg-background" aria-busy="true">
        <p className="text-sm text-muted-foreground" role="status">
          {locale === "zh-TW" ? "載入中…" : "Loading…"}
        </p>
      </div>
    );
  }

  if (!user) {
    return <Navigate to="/sign-in" replace state={{ from: location.pathname }} />;
  }

  // A new account must never start with the previous one's data on screen.
  return <Outlet key={user.id} context={{ user }} />;
}
