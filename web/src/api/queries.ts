import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { setToken } from './auth';
import { api } from './client';
import { unwrap } from './errors';
import type { components } from './schema';

export type Message = components['schemas']['Message'];
export type ChatDetail = components['schemas']['ChatDetail'];
export type Chunk = components['schemas']['Chunk'];
export type Citation = components['schemas']['Citation'];
export type Document = components['schemas']['Document'];
export type Job = components['schemas']['Job'];
export type TraceDetail = components['schemas']['TraceDetail'];
export type Versions = components['schemas']['Versions'];

export function useMe() {
  return useQuery({
    queryKey: ['me'],
    queryFn: async () => {
      const { data, error } = await api.GET('/v1/me');
      if (!data) throw new Error(error ? 'Could not load the current user' : 'Empty response');
      return data;
    },
    retry: false,
  });
}

export function useConfig() {
  return useQuery({
    queryKey: ['config'],
    queryFn: async () => {
      const { data, error } = await api.GET('/v1/config');
      if (!data) throw new Error(error ? 'Could not load config' : 'Empty response');
      return data;
    },
    retry: false,
  });
}

export function isAdmin(roles: readonly string[] | undefined): boolean {
  return !!roles?.includes('admin');
}

/** Roles allowed to upload (analyst and admin). */
export function canUpload(roles: readonly string[] | undefined): boolean {
  return !!roles?.some((r) => r === 'admin' || r === 'analyst');
}

export function useLogin() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: { username: string; password: string }) => unwrap(api.POST('/v1/auth/login', { body })),
    onSuccess: (res) => {
      qc.clear();
      setToken(res.access_token);
      // Anonymous config is trimmed in prod; refetch it now that the caller has a token.
      void qc.invalidateQueries({ queryKey: ['config'] });
    },
  });
}

/* chats */

export function useChats() {
  return useQuery({
    queryKey: ['chats'],
    queryFn: () => unwrap(api.GET('/v1/chats')),
    retry: false,
  });
}

export function useChat(id: string | null) {
  return useQuery({
    queryKey: ['chat', id],
    enabled: !!id,
    queryFn: () => unwrap(api.GET('/v1/chats/{id}', { params: { path: { id: id! } } })),
    // a just-sent answer is written to this cache; do not replace it with an immediate refetch
    staleTime: 30_000,
    retry: false,
  });
}

export function useSendMessage() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async ({ chatId, content, onCreated }: { chatId: string | null; content: string; onCreated?: (id: string) => void }) => {
      let id = chatId;
      let created: components['schemas']['Chat'] | null = null;
      if (!id) {
        created = await unwrap(api.POST('/v1/chats', { body: {} }));
        id = created.id;
        // remember the new chat even if the message then fails, so a retry reuses it
        onCreated?.(id);
      }
      const message = await unwrap(api.POST('/v1/chats/{id}/messages', { params: { path: { id } }, body: { content } }));
      return { chatId: id, created, message };
    },
    onSuccess: ({ chatId, created, message }) => {
      qc.setQueryData<ChatDetail>(['chat', chatId], (old) => {
        const base = old ?? { id: chatId, title: created?.title ?? '', created_at: message.created_at, updated_at: message.created_at, messages: [] };
        return { ...base, messages: [...base.messages, message] };
      });
      void qc.invalidateQueries({ queryKey: ['chats'] });
    },
  });
}

export function useChunk(documentId: string | null, chunkId: string | null) {
  return useQuery({
    queryKey: ['chunk', documentId, chunkId],
    enabled: !!documentId && !!chunkId,
    queryFn: () =>
      unwrap(api.GET('/v1/documents/{id}/chunks/{chunk_id}', { params: { path: { id: documentId!, chunk_id: chunkId! } } })),
    retry: false,
  });
}

export function useMessageTrace(chatId: string | null, messageId: string | null) {
  return useQuery({
    queryKey: ['trace', chatId, messageId],
    enabled: !!chatId && !!messageId,
    queryFn: () =>
      unwrap(api.GET('/v1/chats/{id}/messages/{mid}/trace', { params: { path: { id: chatId!, mid: messageId! } } })),
    retry: false,
  });
}

/* documents */

export function useDocuments() {
  return useQuery({
    queryKey: ['documents'],
    queryFn: () => unwrap(api.GET('/v1/documents', { params: { query: { limit: 200 } } })),
    retry: false,
  });
}

export interface UploadInput {
  filename: string;
  contentType: string;
  contentBase64: string;
  aclLabels: string[];
}

export function useUploadDocument() {
  return useMutation({
    mutationFn: (u: UploadInput) =>
      unwrap(
        api.POST('/v1/documents', {
          body: {
            filename: u.filename,
            title: u.filename,
            content_type: u.contentType,
            content_base64: u.contentBase64,
            acl_labels: u.aclLabels,
          },
        }),
      ),
  });
}

const JOB_DONE = ['succeeded', 'failed'];

/** Poll an ingest job once a second until it succeeds or fails. */
export function useJob(jobId: string | null) {
  return useQuery({
    queryKey: ['job', jobId],
    enabled: !!jobId,
    queryFn: () => unwrap(api.GET('/v1/jobs/{id}', { params: { path: { id: jobId! } } })),
    refetchInterval: (q) => (q.state.data && JOB_DONE.includes(q.state.data.state) ? false : 1000),
    retry: false,
  });
}

export function useDeleteDocument() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => unwrap(api.DELETE('/v1/documents/{id}', { params: { path: { id } } })),
    onSuccess: () => void qc.invalidateQueries({ queryKey: ['documents'] }),
  });
}

/* admin quarantine queue */

export function useQuarantine(enabled: boolean) {
  return useQuery({
    queryKey: ['quarantine'],
    enabled,
    queryFn: () => unwrap(api.GET('/v1/admin/quarantine')),
    retry: false,
  });
}

export function useQuarantineAction() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ id, action }: { id: string; action: 'release' | 'delete' }) =>
      action === 'release'
        ? unwrap(api.POST('/v1/admin/quarantine/{id}:release', { params: { path: { id } } }))
        : unwrap(api.POST('/v1/admin/quarantine/{id}:delete', { params: { path: { id } } })),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ['quarantine'] });
      void qc.invalidateQueries({ queryKey: ['documents'] });
    },
  });
}

/* traces */

export type TraceSummary = components['schemas']['TraceSummary'];
export type IndexVersion = components['schemas']['IndexVersion'];
export type ServiceHealth = components['schemas']['ServiceHealth'];

export function useTraces() {
  return useQuery({
    queryKey: ['traces'],
    queryFn: () => unwrap(api.GET('/v1/traces', { params: { query: { limit: 50 } } })),
    retry: false,
  });
}

export function useTraceById(traceId: string | null) {
  return useQuery({
    queryKey: ['trace-by-id', traceId],
    enabled: !!traceId,
    queryFn: () => unwrap(api.GET('/v1/traces/{trace_id}', { params: { path: { trace_id: traceId! } } })),
    retry: false,
  });
}

/* admin: index versions */

export function useIndexVersions(enabled: boolean) {
  return useQuery({
    queryKey: ['index-versions'],
    enabled,
    queryFn: () => unwrap(api.GET('/v1/admin/index/versions')),
    retry: false,
  });
}

export type IndexAction = 'stage' | 'commit' | 'rollback';

export function useIndexAction() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ version, action }: { version: string; action: IndexAction }) => {
      const params = { params: { path: { version } } };
      if (action === 'stage') return unwrap(api.POST('/v1/admin/index/versions/{version}/stage', params));
      if (action === 'commit') return unwrap(api.POST('/v1/admin/index/versions/{version}/commit', params));
      return unwrap(api.POST('/v1/admin/index/versions/{version}/rollback', params));
    },
    onSettled: () => void qc.invalidateQueries({ queryKey: ['index-versions'] }),
  });
}

/* admin: system */

export function useSystemHealth(enabled: boolean) {
  return useQuery({
    queryKey: ['system-health'],
    enabled,
    queryFn: () => unwrap(api.GET('/v1/admin/system/health')),
    refetchInterval: 15_000,
    retry: false,
  });
}

export const KILL_SWITCH = 'generation_enabled';

export function useFlag(key: string, enabled: boolean) {
  return useQuery({
    queryKey: ['flag', key],
    enabled,
    queryFn: () => unwrap(api.GET('/v1/admin/flags/{key}', { params: { path: { key } } })),
    retry: false,
  });
}

export function usePutFlag(key: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (value: boolean) =>
      unwrap(api.PUT('/v1/admin/flags/{key}', { params: { path: { key } }, body: { value } })),
    onSuccess: (flag) => qc.setQueryData(['flag', key], flag),
  });
}

export function useRegistryPointers(enabled: boolean) {
  return useQuery({
    queryKey: ['registry-pointers'],
    enabled,
    queryFn: () => unwrap(api.GET('/v1/admin/registry/pointers')),
    retry: false,
  });
}

export function usePutRegistryPointers() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (pointers: components['schemas']['RegistryPointer'][]) =>
      unwrap(api.PUT('/v1/admin/registry/pointers', { body: { pointers } })),
    onSuccess: (res) => qc.setQueryData(['registry-pointers'], res),
  });
}

export function useAuditVerify() {
  return useMutation({ mutationFn: () => unwrap(api.POST('/v1/admin/audit:verify')) });
}
