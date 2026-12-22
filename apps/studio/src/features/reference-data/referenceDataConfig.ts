/**
 * Reference-data component scopes (design › UI, m-1582 (6)): ONE shared
 * screen, two component scopes — the segmented control switches the type
 * enum, the generated client and the API base. The two type sets are the
 * only difference; the type sets are fixed in code per the contracts
 * (product-catalog: vendor/accessProvider/reasonCode; service-catalog:
 * milestoneCode/jeopardyCode).
 *
 * Entry/resource types are NEVER hand-written here — they are derived from
 * the generated contracts in `useReferenceData.ts`.
 */
import type { components as PcComponents } from '@galaxy/api-clients/generated/product-catalog';
import type { components as ScComponents } from '@galaxy/api-clients/generated/service-catalog';

export type ReferenceDataComponent = 'product-catalog' | 'service-catalog';

export const REFERENCE_DATA_COMPONENTS: readonly ReferenceDataComponent[] = ['product-catalog', 'service-catalog'];

/** The fixed type set per component (mirrors the contracts' enums exactly). */
export type ProductReferenceDataType = PcComponents['schemas']['ReferenceDataCreate']['type'];
export type ServiceReferenceDataType = ScComponents['schemas']['ReferenceDataCreate']['type'];

export const PRODUCT_REFERENCE_DATA_TYPES: readonly ProductReferenceDataType[] = ['vendor', 'accessProvider', 'reasonCode'];
export const SERVICE_REFERENCE_DATA_TYPES: readonly ServiceReferenceDataType[] = ['milestoneCode', 'jeopardyCode'];

export function typesFor(component: ReferenceDataComponent): readonly string[] {
  return component === 'product-catalog' ? PRODUCT_REFERENCE_DATA_TYPES : SERVICE_REFERENCE_DATA_TYPES;
}

export type ReferenceDataStatus = 'active' | 'retired';

export interface ReferenceDataListFilters {
  /** Server-side `status` filter (exact match). Omitted → the unfiltered list. */
  status?: ReferenceDataStatus;
}
