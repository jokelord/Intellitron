'use client';

import {useRef, useState, useSyncExternalStore} from 'react';
import {getAccessSnapshot, getServerAccessSnapshot, logoutAccess, subscribeAccess} from '@/lib/access-security';

/** Account actions use the shared admission store, never conversation settings. */
export function ConversationAccountPanel() {
  const access = useSyncExternalStore(subscribeAccess, getAccessSnapshot, getServerAccessSnapshot);
  const [pending, setPending] = useState(false);
  const inFlight = useRef(false);
  const status = access.status;
  const allowlistLabel = status?.allowlist_reason === 'local' ? '本机免登录'
    : status?.allowlist_reason === 'ingress' ? '本机免登录（网关）'
      : status?.allowlist_reason === 'bypass' ? 'IP 白名单访问' : '免登录访问';
  const credentialLogin = status?.authenticated && status.method === 'token';
  const logout = async () => {
    if (inFlight.current) return;
    inFlight.current = true;
    setPending(true);
    try {await logoutAccess();} catch {} finally {inFlight.current=false;setPending(false);}
  };
  return <div className="space-y-4 text-sm text-gray-700 dark:text-gray-200">
    <dl className="space-y-3">
      {credentialLogin && status.account_id && <div><dt className="text-gray-500 dark:text-gray-400">帐号</dt><dd className="whitespace-pre-wrap break-all">{status.account_id}</dd></div>}
      <div><dt className="text-gray-500 dark:text-gray-400">来源 IP</dt><dd className="break-all">{status?.client_ip || '尚未确认'}</dd></div>
      <div><dt className="text-gray-500 dark:text-gray-400">访问状态</dt><dd>{status?.authenticated ? status.method === 'allowlist' ? allowlistLabel : '已登录' : '未登录'}</dd></div>
      {credentialLogin && status.expires_at !== null && <div><dt className="text-gray-500 dark:text-gray-400">登录有效期至</dt><dd>{new Date(status.expires_at * 1000).toLocaleString()}</dd></div>}
    </dl>
    {access.error && <p role="alert" className="text-red-600 dark:text-red-400">{access.error}</p>}
    {credentialLogin && <button type="button" disabled={pending} onClick={() => {void logout();}} className="min-h-[44px] rounded-lg border border-gray-300 px-4 py-2 hover:bg-gray-100 disabled:opacity-50 dark:border-gray-600 dark:hover:bg-gray-700">退出登录</button>}
  </div>;
}
