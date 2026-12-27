// Auth is modeled as a React Query for /api/auth/me. No localStorage,
// no custom events — the query cache IS the source of truth, and
// window-focus refetches keep it fresh.

import {
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { ApiError, api } from "./http";
import type { User } from "./types";

const ME_KEY = ["auth", "me"] as const;

export function useCurrentUser() {
  const query = useQuery<User | null>({
    queryKey: ME_KEY,
    queryFn: async () => {
      try {
        return await api<User>("/auth/me");
      } catch (err) {
        if (err instanceof ApiError && err.status === 401) return null;
        throw err;
      }
    },
    staleTime: 60_000,
    // Without a network, fail and say so instead of pausing with no answer.
    networkMode: "always",
    refetchOnReconnect: true,
  });

  return {
    user: query.data ?? null,
    isLoggedIn: !!query.data,
    isAdmin: query.data?.role === "admin",
    isLoading: query.isLoading,
    // The request failed and no earlier answer is cached: neither signed in
    // nor signed out. A failed background refetch keeps the known user.
    isUnknown: query.data === undefined && query.isError,
    error: query.error,
    refetch: query.refetch,
  };
}

export function useLogout() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () => api<void>("/auth/logout", { method: "POST" }),
    onSuccess: () => {
      qc.setQueryData(ME_KEY, null);
      qc.invalidateQueries();
    },
  });
}

/**
 * Reduce a return address to a path and query on this site, or "/". The
 * server refuses other hosts as well. /login is refused because coming back
 * to it after signing in would start the sign-in again, endlessly.
 */
function localReturnPath(target: string): string {
  try {
    const url = new URL(target, window.location.origin);
    const isLocal =
      target.startsWith("/") &&
      url.origin === window.location.origin &&
      !url.pathname.startsWith("//");
    // Decoded and case-insensitive, as the router matches it.
    const isLogin = /^\/login\/*$/i.test(decodeURIComponent(url.pathname));
    return isLocal && !isLogin ? url.pathname + url.search : "/";
  } catch {
    return "/";
  }
}

export function loginRedirectUrl(returnTo?: string): string {
  const qs = returnTo
    ? `?redirect=${encodeURIComponent(localReturnPath(returnTo))}`
    : "";
  return `/api/auth/login${qs}`;
}
