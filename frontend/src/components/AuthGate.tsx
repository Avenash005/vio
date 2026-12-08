import { useEffect, useState, type FormEvent, type ReactNode } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { KeyRound } from "lucide-react";
import { Button } from "./ui/Button";
import { Card } from "./ui/Card";
import { violetApi } from "../services/api";
import { useAppStore } from "../stores/appStore";

export function AuthGate({ children }: { children: ReactNode }) {
  const queryClient = useQueryClient();
  const state = useAppStore();
  const [token, setToken] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    let active = true;
    void violetApi.getAuthStatus().then((result) => {
      if (active) {
        state.setAuthState({
          authRequired: result.auth_required,
          authenticated: result.authenticated,
          csrfToken: result.csrf_token,
        });
      }
    }).catch(() => {
      if (active) {
        state.setAuthState({ authRequired: true, authenticated: false });
        setError("Unable to verify the backend session. Check the same-origin API connection.");
      }
    });
    return () => { active = false; };
  }, [state.apiBaseUrl]);

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    setBusy(true);
    setError("");
    const submittedToken = token;
    setToken("");
    try {
      const result = await violetApi.login(submittedToken);
      state.setAuthState({ authRequired: true, authenticated: true, csrfToken: result.csrf_token });
      await queryClient.invalidateQueries();
    } catch {
      setError("Sign-in failed. Check the operator credential and try again.");
    } finally {
      setBusy(false);
    }
  };

  if (!state.authInitialized) return <div className="min-h-screen bg-charcoal-950 p-8 text-slate-300">Checking backend session…</div>;
  if (state.authRequired && !state.authenticated) {
    return (
      <main className="flex min-h-screen items-center justify-center bg-charcoal-950 px-4 text-slate-100">
        <Card title="Violet Orchestrator" subtitle="Operator sign-in" className="w-full max-w-md">
          <form onSubmit={submit} className="space-y-4">
            <label className="block text-sm text-slate-300">
              Operator API credential
              <input autoComplete="current-password" type="password" required value={token}
                onChange={(event) => setToken(event.target.value)}
                className="mt-2 w-full rounded-lg border border-charcoal-700 bg-charcoal-950 px-3 py-2 font-mono text-slate-100" />
            </label>
            {error && <p role="alert" className="text-sm text-rose-300">{error}</p>}
            <Button type="submit" variant="primary" disabled={busy} className="w-full">
              <KeyRound className="h-4 w-4" /> {busy ? "Signing in…" : "Sign in"}
            </Button>
            <p className="text-xs text-slate-500">The credential is sent only to this backend and is not saved in browser storage.</p>
          </form>
        </Card>
      </main>
    );
  }
  return <>{children}</>;
}
