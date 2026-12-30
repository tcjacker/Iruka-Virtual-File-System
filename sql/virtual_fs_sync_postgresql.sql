-- Apply in one transaction in the same schema as the built-in VFS tables.
-- Stop writers first. The runtime never runs DDL on a request connection.
CREATE TABLE IF NOT EXISTS virtual_file_versions (
    id BIGSERIAL PRIMARY KEY,
    workspace_id INTEGER NOT NULL REFERENCES vfs_workspaces (id) ON DELETE CASCADE,
    tenant_id VARCHAR(128) NOT NULL,
    node_id INTEGER NOT NULL REFERENCES virtual_file_nodes (id) ON DELETE CASCADE,
    version_no INTEGER NOT NULL,
    content_text TEXT NOT NULL,
    char_count INTEGER NOT NULL,
    replaced_at VARCHAR(40) NOT NULL,
    CONSTRAINT uq_virtual_file_version UNIQUE (node_id, version_no)
);
CREATE INDEX IF NOT EXISTS idx_virtual_versions_workspace
    ON virtual_file_versions (workspace_id, tenant_id, id);

CREATE TABLE IF NOT EXISTS virtual_named_agents (
    workspace_id INTEGER NOT NULL REFERENCES vfs_workspaces (id) ON DELETE CASCADE,
    tenant_id VARCHAR(128) NOT NULL,
    name VARCHAR(64) NOT NULL,
    cwd_node_id INTEGER REFERENCES virtual_file_nodes (id) ON DELETE SET NULL,
    guidance_json JSON NOT NULL,
    PRIMARY KEY (workspace_id, tenant_id, name)
);
CREATE INDEX IF NOT EXISTS idx_virtual_agents_cwd ON virtual_named_agents (cwd_node_id);

CREATE TABLE IF NOT EXISTS virtual_change_events (
    workspace_id INTEGER NOT NULL REFERENCES vfs_workspaces (id) ON DELETE CASCADE,
    tenant_id VARCHAR(128) NOT NULL,
    sequence BIGINT NOT NULL,
    event_id VARCHAR(32) NOT NULL UNIQUE,
    payload JSON NOT NULL,
    created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    PRIMARY KEY (workspace_id, tenant_id, sequence)
);

CREATE TABLE IF NOT EXISTS virtual_change_cursors (
    workspace_id INTEGER NOT NULL REFERENCES vfs_workspaces (id) ON DELETE CASCADE,
    tenant_id VARCHAR(128) NOT NULL,
    consumer VARCHAR(128) NOT NULL,
    sequence BIGINT NOT NULL,
    updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    PRIMARY KEY (workspace_id, tenant_id, consumer)
);

-- This table backs the built-in SQL + Redis background profile.
CREATE TABLE IF NOT EXISTS virtual_background_writes (
    workspace_id INTEGER NOT NULL REFERENCES vfs_workspaces (id) ON DELETE CASCADE,
    tenant_id VARCHAR(128) NOT NULL,
    session_id INTEGER NOT NULL,
    generation VARCHAR(32) NOT NULL,
    payload JSON NOT NULL,
    PRIMARY KEY (workspace_id, tenant_id)
);

CREATE TABLE IF NOT EXISTS virtual_background_nodes (
    workspace_id INTEGER NOT NULL REFERENCES vfs_workspaces (id) ON DELETE CASCADE,
    tenant_id VARCHAR(128) NOT NULL,
    node_id INTEGER NOT NULL,
    payload JSON NOT NULL,
    PRIMARY KEY (workspace_id, tenant_id, node_id)
);
CREATE INDEX IF NOT EXISTS idx_virtual_commands_retention
    ON virtual_shell_commands (tenant_id, session_id, id);
