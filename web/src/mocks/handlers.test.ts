import { describe, expect, it } from 'vitest';
import snapshot from '../../../tests/contract/openapi.snapshot.json';
import { api } from '../api/client';
import { fixtureFor, handlers, toMswPath } from './handlers';

describe('MSW handlers from contract fixtures', () => {
  it('covers every operation in the snapshot', () => {
    let ops = 0;
    for (const item of Object.values(snapshot.paths)) ops += Object.keys(item).length;
    expect(handlers.length).toBe(ops);
  });

  it('escapes action colons and path params', () => {
    expect(toMswPath('/v1/admin/quarantine/{id}:release')).toBe('*/v1/admin/quarantine/:id\\:release');
    expect(toMswPath('/v1/admin/audit:verify')).toBe('*/v1/admin/audit\\:verify');
  });

  it('serves the get_me fixture through the typed client', async () => {
    const { data } = await api.GET('/v1/me');
    expect(data).toEqual(fixtureFor('get_me', '200'));
  });

  it('serves an action endpoint and a path-param endpoint', async () => {
    const q = await api.POST('/v1/admin/quarantine/{id}:release', { params: { path: { id: 'q1' } } });
    expect(q.response.status).toBe(200);
    const d = await api.GET('/v1/documents/{id}', { params: { path: { id: 'doc_01' } } });
    expect(d.data).toEqual(fixtureFor('get_document', '200'));
  });

  it('uses 201 and 202 for creating operations', async () => {
    const chat = await api.POST('/v1/chats', { body: { title: 'x' } });
    expect(chat.response.status).toBe(201);
  });
});
