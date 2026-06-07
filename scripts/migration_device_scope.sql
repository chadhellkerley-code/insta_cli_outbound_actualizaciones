-- Migración de aislamiento por dispositivo (ejecutada automáticamente en init_db).
-- Referencia manual; el agente aplica estos pasos al arrancar.

-- 1) Añadir columna si falta (por tabla; repetir para cada tabla en DEVICE_SCOPED_TABLES)
-- ALTER TABLE local_accounts ADD COLUMN agent_device_id TEXT;
-- ALTER TABLE local_proxies ADD COLUMN agent_device_id TEXT;
-- ALTER TABLE leads ADD COLUMN agent_device_id TEXT;
-- ALTER TABLE messages ADD COLUMN agent_device_id TEXT;
-- ...

-- 2) Legacy sin scope previo: asignar filas NULL al dispositivo actual (solo si ninguna fila tiene device_id)
-- UPDATE local_accounts SET agent_device_id = :device_id
-- WHERE agent_device_id IS NULL OR TRIM(COALESCE(agent_device_id, '')) = '';

-- 3) Purga de otros dispositivos
-- DELETE FROM local_accounts WHERE agent_device_id IS NULL OR agent_device_id != :device_id;
-- DELETE FROM local_proxies WHERE agent_device_id IS NULL OR agent_device_id != :device_id;
-- DELETE FROM leads WHERE agent_device_id IS NULL OR agent_device_id != :device_id;
-- DELETE FROM messages WHERE agent_device_id IS NULL OR agent_device_id != :device_id;
-- ...

-- 4) Índice único de leads por dispositivo
-- DROP INDEX IF EXISTS idx_leads_normalized_username;
-- CREATE UNIQUE INDEX IF NOT EXISTS idx_leads_device_normalized_username
--   ON leads (agent_device_id, normalized_username)
--   WHERE normalized_username IS NOT NULL;
