/**
 * TanStack Query hooks for the Users and groups screen over the generated
 * identity-access client (design › UI › Components/files, States; threat-model
 * I-3, I-9).
 *
 * Reads hit only the generated identity-access operations under the
 * same-origin `/tmf-api/identityAccessManagement/v1` base path. The authority
 * probe is uncached (`staleTime: 0`, `refetchOnMount: 'always'`, `gcTime: 0`)
 * so an appointment or removal takes effect on the next load. Commands carry a
 * fresh `Idempotency-Key` (an explicit key may be supplied to retry the same
 * body with the same key after a 503), PATCH bodies use
 * `application/merge-patch+json`, and saves invalidate the affected `groups`,
 * `users`, `userRoles` and `customerAssignments` query keys. Nothing polls.
 */
import {
  useMutation,
  useQuery,
  useQueryClient,
  type QueryClient,
  type UseQueryResult,
} from '@tanstack/react-query';
import type { components as IdentityComponents } from '@galaxy/api-clients/generated/identity-access';
import { idempotencyKey, useApi } from '@/lib/api/clients';
import { ApiError } from '@/lib/api/errors';

/* -------------------------------------------------------------------------- */
/* Generated types (never hand-written API shapes)                            */
/* -------------------------------------------------------------------------- */

export type UserGroup = IdentityComponents['schemas']['UserGroup'];
export type UserGroupCreate = IdentityComponents['schemas']['UserGroupCreate'];
export type UserGroupUpdate = IdentityComponents['schemas']['UserGroupUpdate'];
export type UserGroupMember = IdentityComponents['schemas']['UserGroupMember'];
export type UserGroupAuthority = IdentityComponents['schemas']['UserGroupAuthority'];
export type User = IdentityComponents['schemas']['User'];
export type Role = IdentityComponents['schemas']['Role'];
export type UserRole = IdentityComponents['schemas']['UserRole'];
export type CustomerAssignment = IdentityComponents['schemas']['CustomerAssignment'];
export type DemoCustomer = IdentityComponents['schemas']['DemoCustomer'];

/** The design's query keys (all under the `identity` prefix). */
export const identityQueryKeys = {
  authority: ['identity', 'authority'] as const,
  groups: ['identity', 'groups'] as const,
  users: ['identity', 'users'] as const,
  userSearch: (term: string) => ['identity', 'userSearch', term] as const,
  roles: ['identity', 'roles'] as const,
  userRoles: ['identity', 'userRoles'] as const,
  customerAssignments: ['identity', 'customerAssignments'] as const,
  customers: ['identity', 'customers'] as const,
};

export const IDENTITY_LIST_LIMIT = 200;
export const IDENTITY_SEARCH_LIMIT = 100;

const MERGE_PATCH_JSON = 'application/merge-patch+json';

/** Re-throw the ApiError so the UI renders the SERVER's TMF message verbatim. */
function throwIfError(error: unknown): void {
  if (error instanceof ApiError) throw error;
}

function invalidateIdentity(
  queryClient: QueryClient,
  ...queryKeys: readonly (readonly unknown[])[]
): void {
  for (const queryKey of queryKeys) {
    void queryClient.invalidateQueries({ queryKey });
  }
}

/* -------------------------------------------------------------------------- */
/* Reads                                                                      */
/* -------------------------------------------------------------------------- */

/**
 * Authority probe (`GET /userGroupAuthority`) — the screen's first and only
 * request for a caller without authority; returns two booleans and no group or
 * user data. Uncached so access changes apply on the next load.
 */
export function useUserGroupAuthority(): UseQueryResult<UserGroupAuthority> {
  const client = useApi().identityAccess;
  return useQuery({
    queryKey: identityQueryKeys.authority,
    queryFn: async (): Promise<UserGroupAuthority> => {
      const res = await client.GET('/userGroupAuthority');
      if (res.error) {
        throwIfError(res.error);
        throw new Error('getUserGroupAuthority failed');
      }
      return res.data as UserGroupAuthority;
    },
    staleTime: 0,
    refetchOnMount: 'always',
    gcTime: 0,
  });
}

/** Groups list (`GET /userGroup`, limit 200). Group admins get administered groups only. */
export function useUserGroups(): UseQueryResult<UserGroup[]> {
  const client = useApi().identityAccess;
  return useQuery({
    queryKey: identityQueryKeys.groups,
    queryFn: async (): Promise<UserGroup[]> => {
      const res = await client.GET('/userGroup', {
        params: { query: { limit: IDENTITY_LIST_LIMIT } },
      });
      if (res.error) {
        throwIfError(res.error);
        throw new Error('listUserGroup failed');
      }
      return (res.data ?? []) as UserGroup[];
    },
  });
}

/** Users list (`GET /user`, limit 200) — admin view only. */
export function useUsers(): UseQueryResult<User[]> {
  const client = useApi().identityAccess;
  return useQuery({
    queryKey: identityQueryKeys.users,
    queryFn: async (): Promise<User[]> => {
      const res = await client.GET('/user', {
        params: { query: { limit: IDENTITY_LIST_LIMIT } },
      });
      if (res.error) {
        throwIfError(res.error);
        throw new Error('listUser failed');
      }
      return (res.data ?? []) as User[];
    },
  });
}

/**
 * Group-admin member search (`GET /user?search=`, server mode). The term is
 * trimmed; a blank term issues no request (the API rejects an empty search).
 */
export function useUserSearch(term: string): UseQueryResult<User[]> {
  const client = useApi().identityAccess;
  const search = term.trim();
  return useQuery({
    queryKey: identityQueryKeys.userSearch(search),
    queryFn: async (): Promise<User[]> => {
      const res = await client.GET('/user', {
        params: { query: { search, limit: IDENTITY_SEARCH_LIMIT } },
      });
      if (res.error) {
        throwIfError(res.error);
        throw new Error('searchUsers failed');
      }
      return (res.data ?? []) as User[];
    },
    enabled: search.length > 0,
  });
}

/** Roles registry (`GET /role`, limit 200) — role picker options. */
export function useRoles(): UseQueryResult<Role[]> {
  const client = useApi().identityAccess;
  return useQuery({
    queryKey: identityQueryKeys.roles,
    queryFn: async (): Promise<Role[]> => {
      const res = await client.GET('/role', {
        params: { query: { limit: IDENTITY_LIST_LIMIT } },
      });
      if (res.error) {
        throwIfError(res.error);
        throw new Error('listRole failed');
      }
      return (res.data ?? []) as Role[];
    },
  });
}

/** Role assignments (`GET /userRole`, limit 200). */
export function useUserRoles(): UseQueryResult<UserRole[]> {
  const client = useApi().identityAccess;
  return useQuery({
    queryKey: identityQueryKeys.userRoles,
    queryFn: async (): Promise<UserRole[]> => {
      const res = await client.GET('/userRole', {
        params: { query: { limit: IDENTITY_LIST_LIMIT } },
      });
      if (res.error) {
        throwIfError(res.error);
        throw new Error('listUserRole failed');
      }
      return (res.data ?? []) as UserRole[];
    },
  });
}

/** Direct customer assignments (`GET /customerAssignment`, limit 200). */
export function useCustomerAssignments(): UseQueryResult<CustomerAssignment[]> {
  const client = useApi().identityAccess;
  return useQuery({
    queryKey: identityQueryKeys.customerAssignments,
    queryFn: async (): Promise<CustomerAssignment[]> => {
      const res = await client.GET('/customerAssignment', {
        params: { query: { limit: IDENTITY_LIST_LIMIT } },
      });
      if (res.error) {
        throwIfError(res.error);
        throw new Error('listCustomerAssignment failed');
      }
      return (res.data ?? []) as CustomerAssignment[];
    },
  });
}

/** Covered-customer picker registry (`GET /demoCustomer`, limit 200), labelled by `name`. */
export function useCustomers(): UseQueryResult<DemoCustomer[]> {
  const client = useApi().identityAccess;
  return useQuery({
    queryKey: identityQueryKeys.customers,
    queryFn: async (): Promise<DemoCustomer[]> => {
      const res = await client.GET('/demoCustomer', {
        params: { query: { limit: IDENTITY_LIST_LIMIT } },
      });
      if (res.error) {
        throwIfError(res.error);
        throw new Error('listDemoCustomer failed');
      }
      return (res.data ?? []) as DemoCustomer[];
    },
  });
}

/* -------------------------------------------------------------------------- */
/* Commands                                                                   */
/* -------------------------------------------------------------------------- */

export interface CreateUserGroupInput {
  body: UserGroupCreate;
  /** Optional explicit key to retry the same body after a 503. */
  idempotencyKey?: string;
}

/** `POST /userGroup` (admin) — invalidates `groups` and `users` on settle. */
export function useCreateUserGroup() {
  const client = useApi().identityAccess;
  const queryClient = useQueryClient();
  return useMutation({
    mutationKey: ['identity', 'createUserGroup'],
    mutationFn: async (input: CreateUserGroupInput): Promise<UserGroup> => {
      const key = input.idempotencyKey ?? idempotencyKey();
      const res = await client.POST('/userGroup', {
        params: { header: { 'Idempotency-Key': key } },
        body: input.body,
      });
      if (res.error) {
        throwIfError(res.error);
        throw new Error('createUserGroup failed');
      }
      return res.data as UserGroup;
    },
    onSettled: () => {
      invalidateIdentity(queryClient, identityQueryKeys.groups, identityQueryKeys.users);
    },
  });
}

export interface UpdateUserGroupInput {
  id: string;
  patch: UserGroupUpdate;
  /** Optional explicit key to retry the same body after a 503. */
  idempotencyKey?: string;
}

/** `PATCH /userGroup/{id}` (admin) with `application/merge-patch+json`. */
export function useUpdateUserGroup() {
  const client = useApi().identityAccess;
  const queryClient = useQueryClient();
  return useMutation({
    mutationKey: ['identity', 'updateUserGroup'],
    mutationFn: async (input: UpdateUserGroupInput): Promise<UserGroup> => {
      const key = input.idempotencyKey ?? idempotencyKey();
      const res = await client.PATCH('/userGroup/{id}', {
        params: { path: { id: input.id }, header: { 'Idempotency-Key': key } },
        headers: { 'Content-Type': MERGE_PATCH_JSON },
        body: input.patch,
      });
      if (res.error) {
        throwIfError(res.error);
        throw new Error('patchUserGroup failed');
      }
      return res.data as UserGroup;
    },
    onSettled: () => {
      invalidateIdentity(queryClient, identityQueryKeys.groups, identityQueryKeys.users);
    },
  });
}

export interface DeleteUserGroupInput {
  id: string;
  idempotencyKey?: string;
}

/** `DELETE /userGroup/{id}` (admin) — 204 with no body. */
export function useDeleteUserGroup() {
  const client = useApi().identityAccess;
  const queryClient = useQueryClient();
  return useMutation({
    mutationKey: ['identity', 'deleteUserGroup'],
    mutationFn: async (input: DeleteUserGroupInput): Promise<void> => {
      const key = input.idempotencyKey ?? idempotencyKey();
      const res = await client.DELETE('/userGroup/{id}', {
        params: { path: { id: input.id }, header: { 'Idempotency-Key': key } },
      });
      if (res.error) {
        throwIfError(res.error);
        throw new Error('deleteUserGroup failed');
      }
    },
    onSettled: () => {
      invalidateIdentity(queryClient, identityQueryKeys.groups, identityQueryKeys.users);
    },
  });
}

export interface CreateUserGroupMemberInput {
  groupId: string;
  userId: string;
  /** Optional explicit key to retry the same body after a 503. */
  idempotencyKey?: string;
}

/** `POST /userGroupMember` (admin or group admin of the target group). */
export function useCreateUserGroupMember() {
  const client = useApi().identityAccess;
  const queryClient = useQueryClient();
  return useMutation({
    mutationKey: ['identity', 'createUserGroupMember'],
    mutationFn: async (input: CreateUserGroupMemberInput): Promise<UserGroupMember> => {
      const key = input.idempotencyKey ?? idempotencyKey();
      const res = await client.POST('/userGroupMember', {
        params: { header: { 'Idempotency-Key': key } },
        body: { group: { id: input.groupId }, user: { id: input.userId } },
      });
      if (res.error) {
        throwIfError(res.error);
        throw new Error('createUserGroupMember failed');
      }
      return res.data as UserGroupMember;
    },
    onSettled: () => {
      invalidateIdentity(queryClient, identityQueryKeys.groups, identityQueryKeys.users);
    },
  });
}

export interface DeleteUserGroupMemberInput {
  memberId: string;
  idempotencyKey?: string;
}

/** `DELETE /userGroupMember/{id}` (admin or group admin of the group). */
export function useDeleteUserGroupMember() {
  const client = useApi().identityAccess;
  const queryClient = useQueryClient();
  return useMutation({
    mutationKey: ['identity', 'deleteUserGroupMember'],
    mutationFn: async (input: DeleteUserGroupMemberInput): Promise<void> => {
      const key = input.idempotencyKey ?? idempotencyKey();
      const res = await client.DELETE('/userGroupMember/{id}', {
        params: { path: { id: input.memberId }, header: { 'Idempotency-Key': key } },
      });
      if (res.error) {
        throwIfError(res.error);
        throw new Error('deleteUserGroupMember failed');
      }
    },
    onSettled: () => {
      invalidateIdentity(queryClient, identityQueryKeys.groups, identityQueryKeys.users);
    },
  });
}

export interface CreateUserRoleInput {
  userId: string;
  roleId: string;
  /** Optional explicit key to retry the same body after a 503. */
  idempotencyKey?: string;
}

/** `POST /userRole` (admin) — assigns a role to a user. */
export function useCreateUserRole() {
  const client = useApi().identityAccess;
  const queryClient = useQueryClient();
  return useMutation({
    mutationKey: ['identity', 'createUserRole'],
    mutationFn: async (input: CreateUserRoleInput): Promise<UserRole> => {
      const key = input.idempotencyKey ?? idempotencyKey();
      const res = await client.POST('/userRole', {
        params: { header: { 'Idempotency-Key': key } },
        body: { user: { id: input.userId }, role: { id: input.roleId } },
      });
      if (res.error) {
        throwIfError(res.error);
        throw new Error('createUserRole failed');
      }
      return res.data as UserRole;
    },
    onSettled: () => {
      invalidateIdentity(queryClient, identityQueryKeys.userRoles, identityQueryKeys.users);
    },
  });
}

export interface DeleteUserRoleInput {
  id: string;
  idempotencyKey?: string;
}

/** `DELETE /userRole/{id}` (admin) — removes a role assignment. */
export function useDeleteUserRole() {
  const client = useApi().identityAccess;
  const queryClient = useQueryClient();
  return useMutation({
    mutationKey: ['identity', 'deleteUserRole'],
    mutationFn: async (input: DeleteUserRoleInput): Promise<void> => {
      const key = input.idempotencyKey ?? idempotencyKey();
      const res = await client.DELETE('/userRole/{id}', {
        params: { path: { id: input.id }, header: { 'Idempotency-Key': key } },
      });
      if (res.error) {
        throwIfError(res.error);
        throw new Error('deleteUserRole failed');
      }
    },
    onSettled: () => {
      invalidateIdentity(queryClient, identityQueryKeys.userRoles, identityQueryKeys.users);
    },
  });
}

export interface CreateCustomerAssignmentInput {
  userId: string;
  customerId: string;
  /** Optional explicit key to retry the same body after a 503. */
  idempotencyKey?: string;
}

/** `POST /customerAssignment` (admin) — assigns a direct customer to a user. */
export function useCreateCustomerAssignment() {
  const client = useApi().identityAccess;
  const queryClient = useQueryClient();
  return useMutation({
    mutationKey: ['identity', 'createCustomerAssignment'],
    mutationFn: async (input: CreateCustomerAssignmentInput): Promise<CustomerAssignment> => {
      const key = input.idempotencyKey ?? idempotencyKey();
      const res = await client.POST('/customerAssignment', {
        params: { header: { 'Idempotency-Key': key } },
        body: { user: { id: input.userId }, customer: { id: input.customerId } },
      });
      if (res.error) {
        throwIfError(res.error);
        throw new Error('createCustomerAssignment failed');
      }
      return res.data as CustomerAssignment;
    },
    onSettled: () => {
      invalidateIdentity(
        queryClient,
        identityQueryKeys.customerAssignments,
        identityQueryKeys.users,
      );
    },
  });
}

export interface DeleteCustomerAssignmentInput {
  id: string;
  idempotencyKey?: string;
}

/** `DELETE /customerAssignment/{id}` (admin) — removes a direct customer assignment. */
export function useDeleteCustomerAssignment() {
  const client = useApi().identityAccess;
  const queryClient = useQueryClient();
  return useMutation({
    mutationKey: ['identity', 'deleteCustomerAssignment'],
    mutationFn: async (input: DeleteCustomerAssignmentInput): Promise<void> => {
      const key = input.idempotencyKey ?? idempotencyKey();
      const res = await client.DELETE('/customerAssignment/{id}', {
        params: { path: { id: input.id }, header: { 'Idempotency-Key': key } },
      });
      if (res.error) {
        throwIfError(res.error);
        throw new Error('deleteCustomerAssignment failed');
      }
    },
    onSettled: () => {
      invalidateIdentity(
        queryClient,
        identityQueryKeys.customerAssignments,
        identityQueryKeys.users,
      );
    },
  });
}
