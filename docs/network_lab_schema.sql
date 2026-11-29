-- ==============================================================================
-- F.R.I.D.A.Y. Network Security Lab — Database Schema & Migration Specification
-- Target Compatibility: PostgreSQL 14+ / Supabase (Cloud Sync) & SQLite 3 (Local)
--
-- NOTE: In SQLite local mode, TIMESTAMPTZ columns are stored as ISO-8601 TEXT strings,
--       and JSON fields are stored as serialized JSON TEXT strings.
-- ==============================================================================

-- ------------------------------------------------------------------------------
-- 1. AGENTS TABLE (Registered Mobile & Edge Assessment Agents)
-- ------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS network_lab_agents (
    agent_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    salt_hex TEXT NOT NULL,
    key_hex TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE', -- 'ACTIVE', 'REVOKED', 'OFFLINE'
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_heartbeat TIMESTAMPTZ,
    ip_address TEXT,
    battery_pct REAL,
    wifi_ssid TEXT,
    metadata_json TEXT DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_network_lab_agents_status ON network_lab_agents (status);
CREATE INDEX IF NOT EXISTS idx_network_lab_agents_last_heartbeat ON network_lab_agents (last_heartbeat);

-- ------------------------------------------------------------------------------
-- 2. TASKS TABLE (State Machine: QUEUED -> ASSIGNED -> RUNNING -> COMPLETED/FAILED/CANCELLED/EXPIRED)
-- ------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS network_lab_tasks (
    task_id TEXT PRIMARY KEY,
    agent_id TEXT REFERENCES network_lab_agents(agent_id) ON DELETE SET NULL,
    task_type TEXT NOT NULL, -- 'DISCOVERY', 'PORT_CHECK', 'SERVICE_INSPECT'
    target_scope_json TEXT NOT NULL,
    description TEXT DEFAULT '',
    status TEXT NOT NULL DEFAULT 'QUEUED', -- 'QUEUED', 'ASSIGNED', 'RUNNING', 'COMPLETED', 'FAILED', 'CANCELLED', 'EXPIRED'
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    expires_at TIMESTAMPTZ NOT NULL,
    assigned_at TIMESTAMPTZ,
    completed_at TIMESTAMPTZ,
    error_message TEXT
);

CREATE INDEX IF NOT EXISTS idx_network_lab_tasks_status ON network_lab_tasks (status);
CREATE INDEX IF NOT EXISTS idx_network_lab_tasks_agent ON network_lab_tasks (agent_id);
CREATE INDEX IF NOT EXISTS idx_network_lab_tasks_expires_at ON network_lab_tasks (expires_at);
CREATE INDEX IF NOT EXISTS idx_network_lab_tasks_created_at ON network_lab_tasks (created_at DESC);

-- ------------------------------------------------------------------------------
-- 3. DISCOVERED DEVICES TABLE
-- ------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS network_lab_devices (
    device_ip TEXT PRIMARY KEY,
    first_seen TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_seen TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    open_ports_json TEXT DEFAULT '[]',
    services_json TEXT DEFAULT '[]'
);

CREATE INDEX IF NOT EXISTS idx_network_lab_devices_last_seen ON network_lab_devices (last_seen DESC);

-- ------------------------------------------------------------------------------
-- 4. FINDINGS & VULNERABILITIES TABLE (Defensive Profiles & Hardening Guidance)
-- ------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS network_lab_findings (
    finding_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES network_lab_tasks(task_id) ON DELETE CASCADE,
    agent_id TEXT NOT NULL,
    device_ip TEXT NOT NULL,
    port INTEGER,
    protocol TEXT DEFAULT 'tcp',
    service_name TEXT,
    service_version TEXT,
    confidence REAL DEFAULT 1.0,
    evidence TEXT,
    cve_id TEXT,
    severity TEXT, -- 'CRITICAL', 'HIGH', 'MEDIUM', 'LOW', 'INFO'
    attack_path_summary TEXT,
    remediation_guide TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_network_lab_findings_device_ip ON network_lab_findings (device_ip);
CREATE INDEX IF NOT EXISTS idx_network_lab_findings_task_id ON network_lab_findings (task_id);
CREATE INDEX IF NOT EXISTS idx_network_lab_findings_severity ON network_lab_findings (severity);

-- ==============================================================================
-- Supabase Row Level Security (RLS) Policies (PostgreSQL Only)
-- ==============================================================================

-- Enable RLS across all tables (Default Deny for public, anon, and authenticated roles)
ALTER TABLE network_lab_agents ENABLE ROW LEVEL SECURITY;
ALTER TABLE network_lab_tasks ENABLE ROW LEVEL SECURITY;
ALTER TABLE network_lab_devices ENABLE ROW LEVEL SECURITY;
ALTER TABLE network_lab_findings ENABLE ROW LEVEL SECURITY;

-- Service Role Key Full Access Policies (Backend service exclusive access)
CREATE POLICY service_role_all_agents ON network_lab_agents
    FOR ALL TO service_role USING (true) WITH CHECK (true);

CREATE POLICY service_role_all_tasks ON network_lab_tasks
    FOR ALL TO service_role USING (true) WITH CHECK (true);

CREATE POLICY service_role_all_devices ON network_lab_devices
    FOR ALL TO service_role USING (true) WITH CHECK (true);

CREATE POLICY service_role_all_findings ON network_lab_findings
    FOR ALL TO service_role USING (true) WITH CHECK (true);
