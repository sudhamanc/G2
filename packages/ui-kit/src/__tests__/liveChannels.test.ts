import { describe, expect, it } from 'vitest';
import {
  OPS_FALLOUT_CHANNEL,
  orderChannel,
  projectChannel,
  userChannel,
} from '../live/channels';

const UUID = '3f0c9b1e-2b8a-4f6d-9c3e-1a2b3c4d5e6f';

/** Segments that must never become a channel path (no subscribe frame). */
const INVALID_SEGMENTS = [
  '-leading',
  'trailing-',
  '-',
  'a'.repeat(51),
  'po-1/evil',
  '../../etc',
  'po.1',
  '..',
  '',
  'has space',
  'under_score',
];

describe('OPS_FALLOUT_CHANNEL', () => {
  it('is exactly /ops/fallout', () => {
    expect(OPS_FALLOUT_CHANNEL).toBe('/ops/fallout');
  });
});

describe('orderChannel (threat-model T1, ADV-3)', () => {
  it('builds /orders/{orderId} for po-1 and UUID-style ids', () => {
    expect(orderChannel('po-1')).toBe('/orders/po-1');
    expect(orderChannel(UUID)).toBe(`/orders/${UUID}`);
  });

  it('accepts the 1- and 50-character segment boundaries', () => {
    expect(orderChannel('a')).toBe('/orders/a');
    expect(orderChannel('a'.repeat(50))).toBe(`/orders/${'a'.repeat(50)}`);
  });

  it('returns null for every invalid segment', () => {
    for (const segment of INVALID_SEGMENTS) {
      expect(orderChannel(segment), `segment ${JSON.stringify(segment)}`).toBeNull();
    }
  });
});

describe('projectChannel (threat-model T1, ADV-3)', () => {
  it('builds /projects/{projectId} for proj-1 and UUID-style ids', () => {
    expect(projectChannel('proj-1')).toBe('/projects/proj-1');
    expect(projectChannel(UUID)).toBe(`/projects/${UUID}`);
  });

  it('returns null for every invalid segment', () => {
    for (const segment of INVALID_SEGMENTS) {
      expect(projectChannel(segment), `segment ${JSON.stringify(segment)}`).toBeNull();
    }
  });
});

describe('userChannel (threat-model T1, ADV-3)', () => {
  it('builds /users/{userId}/followups when no suffix is given', () => {
    expect(userChannel('pm-1')).toBe('/users/pm-1/followups');
    expect(userChannel(UUID)).toBe(`/users/${UUID}/followups`);
  });

  it('validates the suffix as a channel segment', () => {
    expect(userChannel('pm-1', 'followups')).toBe('/users/pm-1/followups');
    expect(userChannel('pm-1', 'events')).toBe('/users/pm-1/events');
    expect(userChannel('pm-1', 'bad/suffix')).toBeNull();
    expect(userChannel('pm-1', 'bad.suffix')).toBeNull();
    expect(userChannel('pm-1', '-suffix')).toBeNull();
    expect(userChannel('pm-1', '')).toBeNull();
    expect(userChannel('pm-1', 'b'.repeat(51))).toBeNull();
  });

  it('returns null when the user segment is invalid', () => {
    for (const segment of INVALID_SEGMENTS) {
      expect(userChannel(segment), `segment ${JSON.stringify(segment)}`).toBeNull();
    }
  });
});
