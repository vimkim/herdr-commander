"""OpenAPI 3.1 specification builder for the `hcmd auto` status website."""

from __future__ import annotations

from typing import Any

PUBLIC_API_ROUTES: tuple[str, ...] = (
    "/healthz",
    "/api/status",
    "/api/decisions",
    "/api/spaces",
    "/api/audit",
    "/api/events",
)


def _limit_param(default: int) -> dict[str, Any]:
    return {
        "name": "limit",
        "in": "query",
        "required": False,
        "schema": {
            "type": "integer",
            "minimum": 1,
            "maximum": 500,
            "default": default,
        },
    }


def _scope_param() -> dict[str, Any]:
    return {
        "name": "scope",
        "in": "query",
        "required": False,
        "schema": {
            "type": "string",
            "enum": ["live", "all"],
            "default": "live",
        },
        "description": "Include only live Spaces (`live`) or all recorded bindings (`all`).",
    }


def build_openapi_spec(server_url: str | None = None) -> dict[str, Any]:
    """Build the OpenAPI 3.1.0 specification covering all public HTTP API endpoints."""
    servers = [{"url": server_url}] if server_url else [{"url": "/"}]
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "hcmd auto Status API",
            "version": "1.0.0",
            "description": (
                "Read-only HTTP API exposing `hcmd auto` daemon health, configuration, "
                "open sticky decisions, Space circuit breakers, PR sync counters, "
                "audit log entries, and activity events from SQLite WAL (`auto.db`)."
            ),
        },
        "servers": servers,
        "paths": {
            "/healthz": {
                "get": {
                    "summary": "Liveness probe",
                    "operationId": "getHealthz",
                    "responses": {
                        "200": {
                            "description": "Server is ready to serve requests.",
                            "content": {"text/plain": {"schema": {"type": "string"}}},
                        }
                    },
                }
            },
            "/api/status": {
                "get": {
                    "summary": "Full read-only auto-mode snapshot",
                    "operationId": "getAutoStatus",
                    "parameters": [
                        _scope_param(),
                        {
                            "name": "decision_status",
                            "in": "query",
                            "required": False,
                            "schema": {
                                "type": "string",
                                "enum": ["open", "resolved", "all"],
                                "default": "open",
                            },
                            "description": "Filter sticky decisions included in the snapshot.",
                        },
                        {
                            "name": "decision_scope",
                            "in": "query",
                            "required": False,
                            "schema": {
                                "type": "string",
                                "enum": ["live", "all"],
                                "default": "live",
                            },
                            "description": (
                                "Include decisions for live Spaces (`live`) or all (`all`)."
                            ),
                        },
                        {
                            "name": "audit_limit",
                            "in": "query",
                            "required": False,
                            "schema": {
                                "type": "integer",
                                "minimum": 1,
                                "maximum": 500,
                                "default": 40,
                            },
                        },
                        {
                            "name": "events_limit",
                            "in": "query",
                            "required": False,
                            "schema": {
                                "type": "integer",
                                "minimum": 1,
                                "maximum": 500,
                                "default": 40,
                            },
                        },
                    ],
                    "responses": {
                        "200": {
                            "description": "Read-only `hcmd auto` snapshot.",
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/AutoStatusSnapshot"}
                                }
                            },
                        }
                    },
                }
            },
            "/api/decisions": {
                "get": {
                    "summary": "Sticky decisions waiting for or resolved by the operator",
                    "operationId": "getDecisions",
                    "parameters": [
                        {
                            "name": "status",
                            "in": "query",
                            "required": False,
                            "schema": {
                                "type": "string",
                                "enum": ["open", "resolved", "all"],
                                "default": "open",
                            },
                        },
                        {
                            "name": "category",
                            "in": "query",
                            "required": False,
                            "schema": {
                                "type": "string",
                                "enum": ["all", "blocked", "approval", "decision", "escalation"],
                                "default": "all",
                            },
                        },
                        {
                            "name": "workspace",
                            "in": "query",
                            "required": False,
                            "schema": {"type": "string"},
                        },
                        _scope_param(),
                        _limit_param(100),
                    ],
                    "responses": {
                        "200": {
                            "description": "Filtered sticky decision records and summary counts.",
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/DecisionsResponse"}
                                }
                            },
                        }
                    },
                }
            },
            "/api/spaces": {
                "get": {
                    "summary": "Space bindings merged with circuit-breaker and PR sync state",
                    "operationId": "getSpaces",
                    "parameters": [_scope_param()],
                    "responses": {
                        "200": {
                            "description": "Space and PR circuit-breaker state.",
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/SpacesResponse"}
                                }
                            },
                        }
                    },
                }
            },
            "/api/audit": {
                "get": {
                    "summary": "Recent auto-decider and circuit-breaker audit log entries",
                    "operationId": "getAuditLog",
                    "parameters": [
                        {
                            "name": "workspace",
                            "in": "query",
                            "required": False,
                            "schema": {"type": "string"},
                        },
                        {
                            "name": "action",
                            "in": "query",
                            "required": False,
                            "schema": {"type": "string"},
                        },
                        _limit_param(50),
                    ],
                    "responses": {
                        "200": {
                            "description": "Audit log rows ordered newest first.",
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/AuditResponse"}
                                }
                            },
                        }
                    },
                }
            },
            "/api/events": {
                "get": {
                    "summary": "Recent Space attention and daemon activity events",
                    "operationId": "getActivityEvents",
                    "parameters": [
                        {
                            "name": "workspace",
                            "in": "query",
                            "required": False,
                            "schema": {"type": "string"},
                        },
                        _limit_param(50),
                    ],
                    "responses": {
                        "200": {
                            "description": "Activity event rows ordered newest first.",
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/EventsResponse"}
                                }
                            },
                        }
                    },
                }
            },
        },
        "components": {
            "schemas": {
                "AutoStatusSnapshot": {
                    "type": "object",
                    "required": [
                        "generated_at",
                        "db_exists",
                        "effective_mode",
                        "auto_decide",
                        "daemon_running",
                        "daemon",
                        "config",
                        "summary",
                        "decisions",
                        "spaces",
                        "prs",
                        "recent_audit",
                        "recent_events",
                    ],
                    "properties": {
                        "generated_at": {"type": "number"},
                        "db_exists": {"type": "boolean"},
                        "effective_mode": {
                            "type": "string",
                            "enum": [
                                "full",
                                "watch_only",
                                "configured_daemon_stopped",
                                "daemon_running_disabled",
                                "off",
                            ],
                        },
                        "auto_decide": {"type": "boolean"},
                        "daemon_running": {"type": "boolean"},
                        "daemon": {"type": "object"},
                        "config": {"type": "object"},
                        "config_path": {"type": ["string", "null"]},
                        "decider_launcher": {"type": ["string", "null"]},
                        "decider_launcher_source": {"type": ["string", "null"]},
                        "effective_decide_model": {"type": ["string", "null"]},
                        "rotate_launcher": {"type": ["string", "null"]},
                        "limits": {"type": "object"},
                        "summary": {"type": "object"},
                        "decisions": {"type": "array", "items": {"type": "object"}},
                        "spaces": {"type": "array", "items": {"type": "object"}},
                        "prs": {"type": "array", "items": {"type": "object"}},
                        "recent_audit": {"type": "array", "items": {"type": "object"}},
                        "recent_events": {"type": "array", "items": {"type": "object"}},
                    },
                },
                "DecisionsResponse": {
                    "type": "object",
                    "required": ["db_exists", "decisions", "open_total", "resolved_total"],
                    "properties": {
                        "db_exists": {"type": "boolean"},
                        "decisions": {"type": "array", "items": {"type": "object"}},
                        "open_total": {"type": "integer"},
                        "open_live_total": {"type": "integer"},
                        "open_offline_total": {"type": "integer"},
                        "resolved_total": {"type": "integer"},
                        "open_by_category": {"type": "object"},
                        "open_live_by_category": {"type": "object"},
                    },
                },
                "SpacesResponse": {
                    "type": "object",
                    "required": ["db_exists", "spaces", "prs", "summary"],
                    "properties": {
                        "db_exists": {"type": "boolean"},
                        "spaces": {"type": "array", "items": {"type": "object"}},
                        "prs": {"type": "array", "items": {"type": "object"}},
                        "summary": {"type": "object"},
                    },
                },
                "AuditResponse": {
                    "type": "object",
                    "required": ["db_exists", "audit"],
                    "properties": {
                        "db_exists": {"type": "boolean"},
                        "audit": {"type": "array", "items": {"type": "object"}},
                    },
                },
                "EventsResponse": {
                    "type": "object",
                    "required": ["db_exists", "events"],
                    "properties": {
                        "db_exists": {"type": "boolean"},
                        "events": {"type": "array", "items": {"type": "object"}},
                    },
                },
            }
        },
    }
