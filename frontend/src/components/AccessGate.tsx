'use client';

import {useEffect, useRef, useState, useSyncExternalStore, type FormEvent, type ReactNode} from 'react';
import {fetchAccessStatus, getAccessSnapshot, getServerAccessSnapshot, loginAccess, isValidAccountId, subscribeAccess} from '../lib/access-security';

/** Keep admitted routes mounted when access expires: unmount is a lifecycle action. */
export default function AccessGate({children}: {children: ReactNode}) {
  const access = useSyncExternalStore(subscribeAccess, getAccessSnapshot, getServerAccessSnapshot);
  const [checked, setChecked] = useState(false);
  const [admitted, setAdmitted] = useState(false);
  const [accountId, setAccountId] = useState('');
  const [password, setPassword] = useState('');
  const [pending, setPending] = useState(false);
  const contentRef = useRef<HTMLDivElement>(null);
  const allowed = checked && access.status?.authenticated === true;
  useEffect(() => {let active = true; void fetchAccessStatus().catch(() => {}).finally(() => {if (active) setChecked(true);}); return () => {active = false;};}, []);
  useEffect(() => {if (allowed) {setAdmitted(true); setPassword('');}}, [allowed]);
  useEffect(() => {
    const element = contentRef.current;
    if (!element) return;
    if (allowed) element.removeAttribute('inert'); else element.setAttribute('inert', '');
    if (!allowed && element.contains(document.activeElement)) (document.activeElement as HTMLElement | null)?.blur();
  }, [allowed]);
  useEffect(() => {
    if (!allowed) return;
    let inFlight = false;
    const recheck = () => {
      if (inFlight) return;
      inFlight = true;
      void fetchAccessStatus().catch(() => {}).finally(() => {inFlight = false;});
    };
    const timer = window.setInterval(recheck, 15000);
    window.addEventListener('focus', recheck);
    return () => {window.clearInterval(timer); window.removeEventListener('focus', recheck);};
  }, [allowed]);
  const perform = async (action: () => Promise<unknown>) => {
    if (pending) return;
    setPending(true);
    try {await action();} catch {} finally {setPending(false); setPassword('');}
  };
  const hasAccountId = isValidAccountId(accountId);
  const login = (event: FormEvent) => {
    event.preventDefault();
    if (pending || !hasAccountId || !password) return;
    const submittedId = accountId, submittedPassword = password;
    setPassword('');
    void perform(() => loginAccess(submittedId, submittedPassword));
  };
  return <>
    {(admitted || allowed) && <div ref={contentRef} className="h-full" data-access-content="" aria-hidden={!allowed || undefined}>{children}</div>}
    {!allowed && <div className="fixed inset-0 z-[100] flex items-center justify-center bg-gray-100/95 p-6 dark:bg-gray-900/95" role="dialog" aria-modal="true" aria-label="访问验证">
      <form onSubmit={login} className="w-full max-w-sm space-y-4 rounded-xl border border-gray-200 bg-white p-6 shadow-lg dark:border-gray-700 dark:bg-gray-800">
        <h1 className="text-xl font-semibold text-gray-900 dark:text-gray-100">访问验证</h1>
        {!checked ? <p className="text-sm text-gray-500">正在检查访问权限…</p> : <>
          <label className="block text-sm text-gray-700 dark:text-gray-200">来源 IP<input name="access-ip" value={access.status?.client_ip ?? ''} readOnly className="mt-1 w-full rounded border bg-gray-100 p-2 text-gray-700" /></label>
          <label className="block text-sm text-gray-700 dark:text-gray-200">帐号<input name="access-id" value={accountId} maxLength={256} required autoComplete="off" autoCapitalize="none" spellCheck={false} onChange={event => setAccountId(event.target.value)} disabled={pending} placeholder="输入自定义帐号" className="mt-1 w-full rounded border bg-transparent p-2" /></label>
          <label className="block text-sm text-gray-700 dark:text-gray-200">密码<input name="access-token" type="password" value={password} required autoComplete="off" onChange={event => setPassword(event.target.value)} disabled={pending} className="mt-1 w-full rounded border bg-transparent p-2" /></label>
          {access.error && <p role="alert" className="text-sm text-red-600 dark:text-red-400">{access.error}</p>}
          <div className="flex gap-3"><button type="submit" disabled={pending || !password || !hasAccountId} className="rounded bg-blue-600 px-4 py-2 text-white disabled:opacity-50">登录</button><button type="button" disabled={pending} onClick={() => {void perform(fetchAccessStatus);}} className="rounded border px-3 py-2 text-sm dark:text-gray-200">重新检查</button></div>
        </>}
      </form>
    </div>}
  </>;
}
