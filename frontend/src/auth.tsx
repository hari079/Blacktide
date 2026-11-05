import { createContext, useContext, useEffect, useState, type ReactNode } from "react";
import { login as apiLogin, tokenStore, type Tokens } from "./api";

interface AuthCtx { user: Tokens | null; login: (u: string, p: string) => Promise<void>; logout: () => void }
const Ctx = createContext<AuthCtx>({ user: null, login: async () => {}, logout: () => {} });

export function AuthProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<Tokens | null>(() => tokenStore.get());
  useEffect(() => {
    const out = () => { tokenStore.set(null); setUser(null); };
    window.addEventListener("aquatrace:logout", out);
    return () => window.removeEventListener("aquatrace:logout", out);
  }, []);
  return (
    <Ctx.Provider value={{
      user,
      login: async (u, p) => setUser(await apiLogin(u, p)),
      logout: () => { tokenStore.set(null); setUser(null); },
    }}>{children}</Ctx.Provider>
  );
}

export const useAuth = () => useContext(Ctx);
