const COGNITO_DOMAIN = (import.meta.env.VITE_COGNITO_DOMAIN ?? "").replace(
  /\/$/,
  "",
);
const COGNITO_CLIENT_ID = (import.meta.env.VITE_COGNITO_CLIENT_ID ?? "").trim();

const TOKEN_KEY = "andaaz_auth_token";
const EXPIRY_KEY = "andaaz_auth_expires";
const VERIFIER_KEY = "andaaz_pkce_verifier";
const STATE_KEY = "andaaz_pkce_state";

export function isAuthEnabled(): boolean {
  return Boolean(COGNITO_DOMAIN && COGNITO_CLIENT_ID);
}

export function getToken(): string | null {
  if (!isAuthEnabled()) return null;
  const token = sessionStorage.getItem(TOKEN_KEY);
  const expires = Number(sessionStorage.getItem(EXPIRY_KEY) ?? "0");
  if (!token || !expires || Date.now() >= expires - 15_000) {
    sessionStorage.removeItem(TOKEN_KEY);
    sessionStorage.removeItem(EXPIRY_KEY);
    return null;
  }
  return token;
}

export function isSignedIn(): boolean {
  return !isAuthEnabled() || Boolean(getToken());
}

export function getAuthHeaders(): Record<string, string> {
  const token = getToken();
  return token ? { Authorization: `Bearer ${token}` } : {};
}

function base64Url(bytes: Uint8Array): string {
  let binary = "";
  for (const b of bytes) binary += String.fromCharCode(b);
  return btoa(binary)
    .replace(/\+/g, "-")
    .replace(/\//g, "_")
    .replace(/=+$/, "");
}

async function pkceChallenge(verifier: string): Promise<string> {
  const data = new TextEncoder().encode(verifier);
  const digest = await crypto.subtle.digest("SHA-256", data);
  return base64Url(new Uint8Array(digest));
}

export async function beginSignIn(): Promise<void> {
  if (!isAuthEnabled()) return;
  const verifier = base64Url(crypto.getRandomValues(new Uint8Array(32)));
  const state = base64Url(crypto.getRandomValues(new Uint8Array(16)));
  const challenge = await pkceChallenge(verifier);
  sessionStorage.setItem(VERIFIER_KEY, verifier);
  sessionStorage.setItem(STATE_KEY, state);
  const params = new URLSearchParams({
    client_id: COGNITO_CLIENT_ID,
    response_type: "code",
    scope: "openid email profile",
    redirect_uri: `${window.location.origin}/oauth2/callback`,
    state,
    code_challenge_method: "S256",
    code_challenge: challenge,
  });
  window.location.assign(`${COGNITO_DOMAIN}/oauth2/authorize?${params}`);
}

export async function completeAuthCallback(): Promise<boolean> {
  if (!isAuthEnabled()) return true;
  const url = new URL(window.location.href);
  const code = url.searchParams.get("code");
  const state = url.searchParams.get("state");
  if (!code) return isSignedIn();

  const expectedState = sessionStorage.getItem(STATE_KEY);
  const verifier = sessionStorage.getItem(VERIFIER_KEY);
  sessionStorage.removeItem(STATE_KEY);
  sessionStorage.removeItem(VERIFIER_KEY);

  url.searchParams.delete("code");
  url.searchParams.delete("state");
  const cleanPath =
    url.pathname === "/oauth2/callback" ? "/" : url.pathname + url.search;
  window.history.replaceState(null, "", cleanPath || "/");

  if (!expectedState || state !== expectedState || !verifier) {
    throw new Error("Sign-in state could not be verified. Please try again.");
  }

  const body = new URLSearchParams({
    grant_type: "authorization_code",
    client_id: COGNITO_CLIENT_ID,
    code,
    redirect_uri: `${window.location.origin}/oauth2/callback`,
    code_verifier: verifier,
  });
  const response = await fetch(`${COGNITO_DOMAIN}/oauth2/token`, {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body,
  });
  if (!response.ok) {
    throw new Error("Sign-in token exchange failed. Please try again.");
  }
  const tokens = (await response.json()) as {
    id_token?: string;
    access_token?: string;
    expires_in?: number;
  };
  const token = tokens.id_token ?? tokens.access_token;
  if (!token) throw new Error("Missing authentication token.");
  const ttlMs = Math.max(60, tokens.expires_in ?? 3600) * 1000;
  sessionStorage.setItem(TOKEN_KEY, token);
  sessionStorage.setItem(EXPIRY_KEY, String(Date.now() + ttlMs));
  return true;
}

export function signOut(): void {
  sessionStorage.removeItem(TOKEN_KEY);
  sessionStorage.removeItem(EXPIRY_KEY);
  if (!isAuthEnabled()) return;
  const params = new URLSearchParams({
    client_id: COGNITO_CLIENT_ID,
    logout_uri: `${window.location.origin}/`,
  });
  window.location.assign(`${COGNITO_DOMAIN}/logout?${params}`);
}
