-- 0067: Allow 'workspace_read_native' capability_kind in agent.device_consents (R11-05).
-- Additive forward-only constraint update aligning PostgreSQL schema with ALLOWED_CAPABILITY_KINDS.

ALTER TABLE agent.device_consents
    DROP CONSTRAINT IF EXISTS device_consents_capability_kind_check;

DO $$
DECLARE
    rec RECORD;
BEGIN
    FOR rec IN
        SELECT con.conname
        FROM pg_constraint con
        JOIN pg_class rel ON rel.oid = con.conrelid
        JOIN pg_namespace nsp ON nsp.oid = rel.relnamespace
        WHERE nsp.nspname = 'agent'
          AND rel.relname = 'device_consents'
          AND con.contype = 'c'
          AND pg_get_constraintdef(con.oid) LIKE '%capability_kind%'
    LOOP
        EXECUTE format('ALTER TABLE agent.device_consents DROP CONSTRAINT IF EXISTS %I', rec.conname);
    END LOOP;
END
$$;

ALTER TABLE agent.device_consents
    ADD CONSTRAINT device_consents_capability_kind_check
    CHECK (capability_kind IN (
        'desktop_enumerate',
        'desktop_capture_roi',
        'desktop_ocr',
        'desktop_save',
        'desktop_cloud_send',
        'desktop_input',
        'cua_action',
        'chrome_action',
        'build_recipe',
        'android_adb',
        'workspace_read_native'
    ));

-- Permit aiagent_tool_gateway to take SELECT ... FOR SHARE row locks on agent.device_consents
-- (PostgreSQL requires UPDATE privilege on at least one column for FOR SHARE).
GRANT UPDATE (updated_at) ON agent.device_consents TO aiagent_tool_gateway;
