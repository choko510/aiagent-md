-- 0040_next_wave_r2_hardening: atomic persistent GitHub body deduplication (M2 / R2-03).
CREATE UNIQUE INDEX IF NOT EXISTS event_ingress_github_body_uniq_idx
  ON agent.event_ingress_receipts (tenant_id, subscription_id, body_sha256)
  WHERE provider = 'github';
