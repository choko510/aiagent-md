DROP POLICY IF EXISTS intel_radar_plans_ops ON agent.intel_radar_plans;
DROP POLICY IF EXISTS intel_assessments_ops ON agent.intel_assessments;
DROP POLICY IF EXISTS intel_reliability_receipts_ops ON agent.intel_reliability_receipts;
DROP POLICY IF EXISTS intel_entity_mappings_ops ON agent.intel_entity_mappings;
DROP POLICY IF EXISTS intel_source_records_ops ON agent.intel_source_records;

DROP POLICY IF EXISTS intel_radar_plans_tenant ON agent.intel_radar_plans;
DROP POLICY IF EXISTS intel_assessments_tenant ON agent.intel_assessments;
DROP POLICY IF EXISTS intel_reliability_receipts_tenant ON agent.intel_reliability_receipts;
DROP POLICY IF EXISTS intel_entity_mappings_tenant ON agent.intel_entity_mappings;
DROP POLICY IF EXISTS intel_source_records_tenant ON agent.intel_source_records;

DROP TABLE IF EXISTS agent.intel_radar_plans;
DROP TABLE IF EXISTS agent.intel_assessments;
DROP TABLE IF EXISTS agent.intel_reliability_receipts;
DROP TABLE IF EXISTS agent.intel_entity_mappings;
DROP TABLE IF EXISTS agent.intel_source_records;
