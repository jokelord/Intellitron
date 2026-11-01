/** Explicit admission fixture for transport/controller tests that bypass root layout. */
import {beforeEach} from 'node:test';
import {fetchAccessStatus} from './access-security.ts';
export function withAuthenticatedAccess(): void {
  beforeEach(async () => {
    const previous = globalThis.fetch;
    globalThis.fetch = async () => Response.json({authenticated:true,client_ip:'192.168.1.30',method:'token',expires_at:2000000000});
    try {await fetchAccessStatus();} finally {globalThis.fetch=previous;}
  });
}
