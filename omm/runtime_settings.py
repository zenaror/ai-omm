"""Live, bounded, non-secret settings shared by the OMM and backup worker."""
from __future__ import annotations

import json
import os
from pathlib import Path
from zoneinfo import ZoneInfo

FILE = "memory/admin-settings.json"
KEYS = {"artifact_quota_mib", "image_quota_mib", "backup_schedule", "backup_timezone", "backup_paused"}


def settings_path(root):
    path = Path(root) / FILE
    if path.parent.is_symlink() or path.is_symlink():
        raise ValueError("Configuração não pode usar link simbólico.")
    return path


def validate(value):
    if not isinstance(value, dict) or set(value) - KEYS:
        raise ValueError("Configuração inválida ou campo não permitido.")
    for key in ("artifact_quota_mib", "image_quota_mib"):
        if key in value and (type(value[key]) is not int or not 0 <= value[key] <= 2**31-1):
            raise ValueError("Cota deve ser um inteiro em MiB; zero significa sem cota.")
    if "backup_paused" in value and type(value["backup_paused"]) is not bool:
        raise ValueError("backup_paused precisa ser verdadeiro ou falso.")
    if "backup_timezone" in value:
        name = value["backup_timezone"]
        if not isinstance(name, str) or len(name) > 120:
            raise ValueError("Fuso horário inválido.")
        ZoneInfo(name)
    if "backup_schedule" in value:
        from croniter import croniter
        expr = value["backup_schedule"]
        if not isinstance(expr, str) or len(expr) > 120 or len(expr.split()) != 5 or not croniter.is_valid(expr):
            raise ValueError("Agenda inválida: use cinco campos cron.")
    return value


def read_overrides(root):
    path = settings_path(root)
    try:
        with path.open("rb") as stream:
            raw = stream.read(16385)
    except FileNotFoundError:
        return {}, None
    if len(raw) > 16384:
        raise ValueError("Configuração grande demais.")
    return validate(json.loads(raw)), raw


def quota(root, key, env):
    overrides, _ = read_overrides(root)
    value = overrides[key] if key in overrides else int(os.getenv(env, "0"))
    if value < 0:
        raise ValueError("Cota não pode ser negativa.")
    return value


def backup_policy(root):
    value, _ = read_overrides(root)
    return (value.get("backup_schedule", os.getenv("OMM_GIT_BACKUP_SCHEDULE", "0 3 * * *")),
            value.get("backup_timezone", os.getenv("OMM_GIT_BACKUP_TIMEZONE", "America/Sao_Paulo")),
            value.get("backup_paused", False))


def effective(root):
    schedule, timezone, paused = backup_policy(root)
    return {"artifact_quota_mib": quota(root, "artifact_quota_mib", "OMM_ARTIFACT_SCOPE_QUOTA_MIB"),
            "image_quota_mib": quota(root, "image_quota_mib", "OMM_IMAGE_SCOPE_QUOTA_MIB"),
            "backup_schedule": schedule, "backup_timezone": timezone, "backup_paused": paused,
            "backup_worker_requires_deployment_enable": True}
