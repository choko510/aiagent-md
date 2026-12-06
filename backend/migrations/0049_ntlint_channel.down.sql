DROP FUNCTION agent.ntlint_consume_source_channel(uuid,uuid,uuid,uuid,uuid,bigint,bigint,text,bigint,uuid,text,uuid);
ALTER TABLE agent.execution_source_sessions DROP COLUMN ntlint_channel_consumed_at;
