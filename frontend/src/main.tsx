import "./index.css";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { lazy, StrictMode, Suspense, type ReactNode } from "react";
import { createRoot } from "react-dom/client";
import { BrowserRouter, Navigate, Route, Routes } from "react-router-dom";
import { AuthProvider, useAuth } from "./auth";
import Layout from "./Layout";
import Agents from "./pages/Agents";
import Anomalies from "./pages/Anomalies";
import Investigations from "./pages/Investigations";
import Landing from "./pages/Landing";
import Models from "./pages/Models";
import Overview from "./pages/Overview";
import Vessels from "./pages/Vessels";
import { Spinner } from "./ui";

// maplibre is ~800 kB; only load it on the routes that draw a map.
const LiveMap = lazy(() => import("./pages/LiveMap"));
const VesselDetail = lazy(() => import("./pages/VesselDetail"));

const qc = new QueryClient({ defaultOptions: { queries: { retry: 1, staleTime: 10_000, refetchOnWindowFocus: false } } });

function Protected({ children }: { children: ReactNode }) {
  const { user } = useAuth();
  return user ? <>{children}</> : <Navigate to="/login" replace />;
}

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <QueryClientProvider client={qc}>
      <AuthProvider>
        <BrowserRouter>
          <Routes>
            <Route path="/login" element={<Landing />} />
            <Route path="/welcome" element={<Landing />} />
            <Route element={<Protected><Layout /></Protected>}>
              <Route index element={<Overview />} />
              <Route path="map" element={<Suspense fallback={<Spinner />}><LiveMap /></Suspense>} />
              <Route path="vessels" element={<Vessels />} />
              <Route path="vessels/:mmsi" element={<Suspense fallback={<Spinner />}><VesselDetail /></Suspense>} />
              <Route path="anomalies" element={<Anomalies />} />
              <Route path="investigations" element={<Investigations />} />
              <Route path="investigations/:id" element={<Investigations />} />
              <Route path="agents" element={<Agents />} />
              <Route path="models" element={<Models />} />
            </Route>
          </Routes>
        </BrowserRouter>
      </AuthProvider>
    </QueryClientProvider>
  </StrictMode>,
);
