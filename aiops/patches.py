"""Builders for kubectl strategic-merge patches on a Deployment's pod template."""
from __future__ import annotations

from typing import Any


def container_patch(container_name: str, body: dict[str, Any], field: str = "containers") -> dict[str, Any]:
    """`field` is "initContainers" for an init container (kube.container_field)."""
    return {"spec": {"template": {"spec": {field: [{"name": container_name, **body}]}}}}


def memory_limit_patch(container_name: str, memory: str, field: str = "containers") -> dict[str, Any]:
    body = {"resources": {"limits": {"memory": memory}, "requests": {"memory": memory}}}
    return container_patch(container_name, body, field)


def image_patch(container_name: str, image: str, field: str = "containers") -> dict[str, Any]:
    return container_patch(container_name, {"image": image}, field)


def env_patch(container_name: str, name: str, value: str, field: str = "containers") -> dict[str, Any]:
    # Strategic merge keys env entries by name, so this upserts DB_HOST etc.
    return container_patch(container_name, {"env": [{"name": name, "value": value}]}, field)
