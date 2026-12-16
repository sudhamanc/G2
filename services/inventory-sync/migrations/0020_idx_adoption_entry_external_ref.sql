-- 0020_idx_adoption_entry_external_ref.sql — the callback/poll confirmation
-- correlation lookup (external_ref → entry).
CREATE INDEX ASYNC idx_adoption_entry_external_ref ON adoption_entry (external_ref);
