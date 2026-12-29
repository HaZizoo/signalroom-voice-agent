"""Single source of truth for the service catalog and its spoken forms."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from app.clock import parse_iso
from app.models import ServiceState


@dataclass(frozen=True)
class ServiceSeed:
    healthy_version: str
    bad_version: str
    healthy_latency_ms: int
    healthy_error_rate: float
    outage_latency_ms: int
    outage_error_rate: float
    degraded_latency_ms: int
    degraded_error_rate: float
    deployed_by: str
    commit: str
    deploy_age_minutes: int = 720


SERVICE_SEEDS: dict[str, ServiceSeed] = {
    "checkout-api": ServiceSeed(
        "v2.17.4", "v2.18.0", 214, 0.004, 1980, 0.734, 842, 0.064,
        "priya.nair", "9f3c2a1", 14,
    ),
    "payments-api": ServiceSeed(
        "v4.7.3", "v4.8.0", 128, 0.002, 2400, 0.712, 640, 0.052,
        "liam.chen", "c81d4e2", 2880,
    ),
    "auth-service": ServiceSeed(
        "v6.1.2", "v6.2.0", 73, 0.001, 2200, 0.655, 590, 0.041,
        "ana.silva", "4be7f10", 720,
    ),
    "notifications-worker": ServiceSeed(
        "v1.11.4", "v1.12.1", 54, 0.002, 1800, 0.702, 410, 0.031,
        "omar.haddad", "d2a55c9", 36,
    ),
    "search-api": ServiceSeed(
        "v3.4.0", "v3.5.0", 96, 0.003, 2100, 0.678, 520, 0.038,
        "mei.tanaka", "7af091c", 7200,
    ),
    "auth-api": ServiceSeed(
        "v3.8.0", "v3.8.1", 112, 0.003, 2300, 0.691, 615, 0.047,
        "maya.khan", "6c1e9a4", 22,
    ),
    "payments-worker": ServiceSeed(
        "v5.1.9", "v5.2.0", 128, 0.002, 3120, 0.812, 820, 0.061,
        "diego.rossi", "b7f4d20", 9,
    ),
    "postgres-primary": ServiceSeed(
        "16.3", "16.4", 18, 0.002, 950, 0.512, 220, 0.028,
        "platform.team", "pg16.3", 43200,
    ),
    "cdn-edge": ServiceSeed(
        "edge-2026.12.3", "edge-2026.12.4", 41, 0.004, 1400, 0.588, 310, 0.034,
        "nora.ibrahim", "a1b2c3d", 180,
    ),
    "auth-gateway": ServiceSeed(
        "v6.1.2", "v6.2.0", 68, 0.001, 2400, 0.688, 615, 0.047,
        "ana.silva", "5ad0c77", 300,
    ),
}

# Segments that TTS should read letter by letter. Everything else is spoken as-is,
# so spoken names stay derived from SERVICE_SEEDS and cannot drift out of sync.
_SPOKEN_SEGMENTS: dict[str, str] = {
    "api": "A P I",
    "cdn": "C D N",
}


def spoken_service_name(service_name: str, *, capitalize: bool = False) -> str:
    """Derive the spoken form of a service name from its canonical key."""

    spoken = " ".join(
        _SPOKEN_SEGMENTS.get(segment, segment) for segment in service_name.split("-")
    )
    if capitalize and spoken:
        return spoken[:1].upper() + spoken[1:]
    return spoken


SPOKEN_SERVICE_NAMES: dict[str, str] = {
    name: spoken_service_name(name) for name in SERVICE_SEEDS
}


@dataclass(frozen=True)
class FaultValues:
    status: str
    latency_ms: int
    error_rate: float
    version: str


@dataclass(frozen=True)
class HealthyValues:
    latency_ms: int
    error_rate: float
    version: str


def fault_values(service_name: str, fault_type: str = "outage") -> FaultValues | None:
    """Return the target state for one service fault, or None for an unknown service."""

    seed = SERVICE_SEEDS.get(service_name)
    if seed is None:
        return None
    if fault_type == "degraded":
        return FaultValues(
            status="degraded",
            latency_ms=seed.degraded_latency_ms,
            error_rate=seed.degraded_error_rate,
            version=seed.bad_version,
        )
    return FaultValues(
        status="outage",
        latency_ms=seed.outage_latency_ms,
        error_rate=seed.outage_error_rate,
        version=seed.bad_version,
    )


def healthy_values(service_name: str) -> HealthyValues | None:
    seed = SERVICE_SEEDS.get(service_name)
    if seed is None:
        return None
    return HealthyValues(
        latency_ms=seed.healthy_latency_ms,
        error_rate=seed.healthy_error_rate,
        version=seed.healthy_version,
    )


def service_from_row(row: sqlite3.Row) -> ServiceState:
    seed = SERVICE_SEEDS.get(row["service_name"])
    return ServiceState(
        service_name=row["service_name"],
        status=row["status"],
        latency_ms=int(row["latency_ms"]),
        error_rate=float(row["error_rate"]),
        version=row["version"],
        healthy_version=seed.healthy_version if seed is not None else row["version"],
        fault_type=row["fault_type"],
        updated_at=parse_iso(row["updated_at"]),
    )
