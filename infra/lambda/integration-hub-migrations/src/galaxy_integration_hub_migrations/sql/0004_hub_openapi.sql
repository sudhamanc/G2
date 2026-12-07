-- 0004_hub_openapi.sql — upload metadata; the document itself lives in the
-- hub's S3 bucket (galaxy-dev-integration-hub-openapi, design §2.3). The
-- per-system version is assigned in the same transaction as the insert
-- (max+1); UNIQUE (system_id, version) makes a re-upload of the same version
-- key impossible. checksum is sha256:<hex> of the stored bytes.
CREATE TABLE hub_openapi (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  system_id   text NOT NULL REFERENCES hub_system (id),
  version     integer NOT NULL,                    -- per-system upload sequence
  format      text NOT NULL CHECK (format IN ('json','yaml')),
  s3_key      text NOT NULL,
  checksum    text NOT NULL,                       -- sha256:<hex> of the stored bytes
  size_bytes  integer NOT NULL,
  uploaded_by text NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now(),
  UNIQUE (system_id, version)
);