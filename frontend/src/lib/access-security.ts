/** Shared browser admission state. Credentials stay in the HttpOnly cookie. */
export interface AccessStatus {
  authenticated: boolean;
  client_ip: string;
  method: 'allowlist' | 'token' | null;
  allowlist_reason: 'local' | 'ingress' | 'bypass' | null;
  expires_at: number | null;
  account_id: string | null;
}
export interface AccessSnapshot { status: AccessStatus | null; error: string | null }
const INITIAL: AccessSnapshot = {status: null, error: null};
let snapshot = INITIAL;
let revision = 0;
const listeners = new Set<() => void>();
export const getAccessSnapshot = (): AccessSnapshot => snapshot;
export const getServerAccessSnapshot = (): AccessSnapshot => INITIAL;
export function subscribeAccess(listener: () => void): () => void {
  listeners.add(listener);
  return () => {listeners.delete(listener);};
}
function publish(status: AccessStatus | null, error: string | null = null): void {
  snapshot = {status, error};
  listeners.forEach(listener => listener());
}
function deny(error: string | null = null): void {
  const current = snapshot.status;
  publish(current ? {...current, authenticated: false, method: null, allowlist_reason: null, expires_at: null, account_id: null} : null, error);
}
const forbiddenAccountCharacters = new RegExp('[\\p{Cc}\\p{Cs}\\p{Zl}\\p{Zp}]', 'u');
const nonWhitespaceAccountCharacter = new RegExp('[^\\p{White_Space}]', 'u');
/** Match the server's code-point bound without changing the account spelling. */
export function isValidAccountId(value: unknown): value is string {
  if (typeof value !== 'string') return false;
  const length = Array.from(value).length;
  return length >= 1 && length <= 128 && nonWhitespaceAccountCharacter.test(value) && !forbiddenAccountCharacters.test(value);
}
function parseStatus(value: unknown): AccessStatus {
  const status = value as Partial<AccessStatus> | null;
  const accountId = status?.account_id ?? null;
  const allowlistReason = status?.allowlist_reason ?? null;
  if (!status || typeof status.authenticated !== 'boolean' || typeof status.client_ip !== 'string'
      || !(status.method === 'allowlist' || status.method === 'token' || status.method === null)
      || !(status.expires_at === null || (typeof status.expires_at === 'number' && Number.isFinite(status.expires_at)))
      || !(allowlistReason === null || allowlistReason === 'local' || allowlistReason === 'ingress' || allowlistReason === 'bypass')
      || (allowlistReason !== null && (!status.authenticated || status.method !== 'allowlist'))
      || (status.authenticated && status.method === null)
      || (!status.authenticated && (status.method !== null || status.expires_at !== null))
      || (accountId !== null && (!isValidAccountId(accountId)
          || !status.authenticated || status.method !== 'token'))) {
    throw new Error('Invalid access status');
  }
  return {authenticated:status.authenticated,client_ip:status.client_ip,method:status.method,
    allowlist_reason:allowlistReason,expires_at:status.expires_at,account_id:accountId};
}
function isLocalHttpOrigin(): boolean {
  if (typeof window === 'undefined') return false;
  return window.location?.protocol === 'http:'
    && ['localhost', '127.0.0.1', '[::1]'].includes(window.location.hostname);
}
async function accessRequest(path: 'status' | 'login' | 'logout', body?: {id: string; password: string} | {id: string; token: string}): Promise<AccessStatus> {
  const requestRevision = ++revision;
  let failureMessage = '访问服务连接失败，请检查网络后重试。';
  try {
    const response = await fetch(`/api/backend/auth/${path}`, {
      method: path === 'status' ? 'GET' : 'POST', credentials: 'same-origin', cache: 'no-store',
      ...(body ? {headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)} : {}),
    });
    if (!response.ok) {
      failureMessage = response.status === 403 && isLocalHttpOrigin()
        ? '访问验证失败。如果管理员关闭了本机例外（local_admin_bypass），请使用管理员提供的 HTTPS 局域网入口。'
        : path === 'login' && response.status === 400
        ? '登录信息格式有误，请检查帐号格式并重新输入密码。'
        : path === 'login' && response.status === 401
          ? '登录失败，请检查帐号和密码后重试。'
        : response.status === 429
          ? '尝试过于频繁，请等待冷却后手动重试。'
          : response.status === 503
            ? '访问服务繁忙，请稍后手动重试。'
            : '访问验证失败，请重试。';
      throw new Error(failureMessage);
    }
    failureMessage = '访问服务返回异常，请重试。';
    const status = parseStatus(await response.json());
    if (requestRevision === revision) publish(status);
    return status;
  } catch {
    if (requestRevision === revision) deny(failureMessage);
    throw new Error(failureMessage);
  }
}
export const fetchAccessStatus = (): Promise<AccessStatus> => accessRequest('status');
export const loginAccess = (id: string, password: string): Promise<AccessStatus> => accessRequest('login', {id, password});
/** Compatibility for callers using the original explicit token request field. */
export const loginTokenAccess = (id: string, token: string): Promise<AccessStatus> => accessRequest('login', {id, token});
export const logoutAccess = (): Promise<AccessStatus> => accessRequest('logout');

/** Only the relative gateway namespace is accepted; no backend/external fallback. */
export function requireGatewayUrl(input: RequestInfo | URL): string {
  let raw = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
  if (/^https?:\/\//.test(raw)) {
    const target = new URL(raw);
    if (typeof window === 'undefined' || target.origin !== window.location.origin || target.username || target.password) {
      throw new Error('Business requests require the same-origin gateway');
    }
    raw = `${target.pathname}${target.search}`;
  }
  if (!raw.startsWith('/api/backend/') || raw.includes('\\') || /%(?:2e|5c)/i.test(raw.split('?')[0])) {
    throw new Error('Business requests require the same-origin gateway');
  }
  const path = raw.split(/[?#]/)[0];
  if (path.split('/').some(segment => segment === '.' || segment === '..')) throw new Error('Invalid gateway path');
  return raw;
}
export class AuthenticationRequiredError extends Error {
  constructor() {super('authentication_required'); this.name = 'AuthenticationRequiredError';}
}
export async function authenticatedFetch(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
  const url = requireGatewayUrl(input);
  if (!snapshot.status?.authenticated) throw new AuthenticationRequiredError();
  const response = await fetch(input instanceof Request ? input : url, {...init, credentials: 'same-origin'});
  if (response.status === 401) {revision++; deny();}
  return response;
}
