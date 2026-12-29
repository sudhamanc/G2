/**
 * Re-export shim for the shared live-update affordances (design D3 / LLD-D2;
 * task 3.1). `LiveIndicator` (aria-live="polite") and `StaleBanner`
 * (role="status") live once in `@galaxy/ui-kit` so both apps render the same
 * copy and `data-testid` hooks.
 */
export { LiveIndicator, StaleBanner } from '@galaxy/ui-kit';
