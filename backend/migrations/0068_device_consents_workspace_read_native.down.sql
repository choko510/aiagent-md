REVOKE UPDATE (updated_at) ON agent.device_consents FROM aiagent_tool_gateway;

-- 0068 down: Roll back 'workspace_read_native' from agent.device_consents capability_kind CHECK (dev/test rollback).

DELETE FROM agent.device_consents
WHERE capability_kind = 'workspace_read_native';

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
        'android_adb'
    ));
