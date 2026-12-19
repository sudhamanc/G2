/**
 * TanStack Query hooks for the documents / notes / required-document
 * surfaces (change add-project-documents-and-notes, tasks 6.2–6.6). One hook
 * per workspace operation; every list query carries the ≤30 s fallback poll
 * (`FALLBACK_POLL_MS`, never faster — O-1); commands carry a fresh
 * `Idempotency-Key` (AGENTS.md §8.2).
 *
 * Query keys (documented in `lib/events/invalidation.ts`):
 *   ['documents', projectId, typeFilter]      documents list (current versions)
 *   ['document', documentId]                  one document header
 *   ['documentVersions', documentId]          version history (oldest first)
 *   ['documentTypes']                         controlled vocabulary
 *   ['uploadPolicy']                          upload restrictions (pre-check)
 *   ['docRequirementStatus', projectId, site] required-document status
 *   ['notes', projectId, siteId, orderId]     notes for one target
 */
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import type { components } from '@galaxy/api-clients/generated/project-management';
import { useApi, idempotencyKey } from '@/lib/api/clients';
import { FALLBACK_POLL_MS } from '@/lib/events/invalidation';

type Document = components['schemas']['Document'];
type DocumentVersion = components['schemas']['DocumentVersion'];
type DocumentType = components['schemas']['DocumentType'];
type DocumentUploadPolicy = components['schemas']['DocumentUploadPolicy'];
type DocumentRequirementStatus = components['schemas']['DocumentRequirementStatus'];
type Note = components['schemas']['Note'];

const BASE = '/tmf-api/projectManagement/v5';

// ------------------------------------------------------------------ reads

export interface DocumentsFilters {
  /** Server-side `documentType` filter (controlled vocabulary). */
  documentType?: string;
  /** Server-side site filter (deep links; the view's scope filter is client-side). */
  siteId?: string;
  /** Server-side order filter. */
  orderId?: string;
}

export function useDocuments(projectId: string, filters: DocumentsFilters = {}) {
  const { pm } = useApi();
  return useQuery({
    queryKey: ['documents', projectId, filters.documentType ?? ''],
    queryFn: async () => {
      const { data, error } = await pm.GET(`${BASE}/document`, {
        params: {
          query: {
            customerProjectId: projectId,
            limit: 100,
            ...(filters.documentType ? { documentType: filters.documentType } : {}),
            ...(filters.siteId ? { siteId: filters.siteId } : {}),
            ...(filters.orderId ? { orderId: filters.orderId } : {}),
          },
        },
      });
      if (error) throw new Error('listDocument failed');
      return (data ?? []) as Document[];
    },
    refetchInterval: FALLBACK_POLL_MS,
    enabled: Boolean(projectId),
  });
}

export function useDocument(documentId: string) {
  const { pm } = useApi();
  return useQuery({
    queryKey: ['document', documentId],
    queryFn: async () => {
      const { data, error } = await pm.GET(`${BASE}/document/{id}`, {
        params: { path: { id: documentId } },
      });
      if (error) throw new Error('getDocument failed');
      return data as Document;
    },
    refetchInterval: FALLBACK_POLL_MS,
    enabled: Boolean(documentId),
  });
}

export function useDocumentVersions(documentId: string) {
  const { pm } = useApi();
  return useQuery({
    queryKey: ['documentVersions', documentId],
    queryFn: async () => {
      const { data, error } = await pm.GET(`${BASE}/document/{id}/versions`, {
        params: { path: { id: documentId }, query: { limit: 100 } },
      });
      if (error) throw new Error('listDocumentVersion failed');
      // The API returns versions oldest first (version ascending).
      return (data ?? []) as DocumentVersion[];
    },
    refetchInterval: FALLBACK_POLL_MS,
    enabled: Boolean(documentId),
  });
}

export function useDocumentTypes() {
  const { pm } = useApi();
  return useQuery({
    queryKey: ['documentTypes'],
    queryFn: async () => {
      const { data, error } = await pm.GET(`${BASE}/documentType`);
      if (error) throw new Error('listDocumentType failed');
      return (data ?? []) as DocumentType[];
    },
    refetchInterval: FALLBACK_POLL_MS,
  });
}

export function useUploadPolicy() {
  const { pm } = useApi();
  return useQuery({
    queryKey: ['uploadPolicy'],
    queryFn: async () => {
      const { data, error } = await pm.GET(`${BASE}/documentUploadPolicy`);
      if (error) throw new Error('getDocumentUploadPolicy failed');
      return data as DocumentUploadPolicy;
    },
    refetchInterval: FALLBACK_POLL_MS,
  });
}

export function useDocumentRequirementStatus(projectId: string, siteId?: string) {
  const { pm } = useApi();
  return useQuery({
    queryKey: ['docRequirementStatus', projectId, siteId ?? ''],
    queryFn: async () => {
      const { data, error } = await pm.GET(`${BASE}/documentRequirementStatus`, {
        params: {
          query: {
            customerProjectId: projectId,
            ...(siteId ? { siteId } : {}),
          },
        },
      });
      if (error) throw new Error('getDocumentRequirementStatus failed');
      const status = data as DocumentRequirementStatus | undefined;
      if (!status || !Array.isArray(status.items)) {
        // Fail closed: a malformed status is an error state, never a
        // false-satisfied rendering (the gate is fail-closed by design).
        throw new Error('getDocumentRequirementStatus returned an invalid payload');
      }
      return status;
    },
    refetchInterval: FALLBACK_POLL_MS,
    enabled: Boolean(projectId),
  });
}

export interface NoteTarget {
  customerProjectId: string;
  siteId?: string;
  orderId?: string;
}

export function useNotes(target: NoteTarget) {
  const { pm } = useApi();
  return useQuery({
    queryKey: ['notes', target.customerProjectId, target.siteId ?? '', target.orderId ?? ''],
    queryFn: async () => {
      const { data, error } = await pm.GET(`${BASE}/note`, {
        params: {
          query: {
            customerProjectId: target.customerProjectId,
            limit: 100,
            ...(target.siteId ? { siteId: target.siteId } : {}),
            ...(target.orderId ? { orderId: target.orderId } : {}),
          },
        },
      });
      if (error) throw new Error('listNote failed');
      // The API returns notes newest first (created_at DESC, id DESC).
      return (data ?? []) as Note[];
    },
    refetchInterval: FALLBACK_POLL_MS,
    enabled: Boolean(target.customerProjectId),
  });
}

// ------------------------------------------------------------- mutations

/** Add a note (author = the authenticated caller; text stored verbatim). */
export function useCreateNote(target: NoteTarget) {
  const { pm } = useApi();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (text: string) => {
      const { data, error } = await pm.POST(`${BASE}/note`, {
        params: {
          header: { 'Idempotency-Key': idempotencyKey() },
        },
        body: {
          text,
          customerProjectId: target.customerProjectId,
          ...(target.siteId ? { siteId: target.siteId } : {}),
          ...(target.orderId ? { orderId: target.orderId } : {}),
        },
      });
      if (error) throw new Error('createNote failed');
      return data as Note;
    },
    onSuccess: (note) => {
      // The create event patches the panel live; reconcile via invalidation.
      queryClient.invalidateQueries({
        queryKey: ['notes', note.customerProjectId, note.siteId ?? '', note.orderId ?? ''],
      });
    },
  });
}

/** Delete a note (author-or-unrestricted-admin; the API enforces). */
export function useDeleteNote(target: NoteTarget) {
  const { pm } = useApi();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (noteId: string) => {
      const { error } = await pm.DELETE(`${BASE}/note/{id}`, {
        params: { path: { id: noteId } },
      });
      if (error) throw new Error('deleteNote failed');
      return noteId;
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['notes', target.customerProjectId] });
    },
  });
}

export type { Document, DocumentVersion, DocumentType, DocumentUploadPolicy, DocumentRequirementStatus, Note };
