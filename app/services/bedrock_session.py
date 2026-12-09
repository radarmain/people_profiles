import os
from typing import Any

import boto3

from app.config import Settings


def in_managed_aws_runtime(settings: Settings) -> bool:
    """True on Lambda or ECS, where the task role must be used instead of a local profile."""
    return bool(
        os.getenv("AWS_LAMBDA_FUNCTION_NAME")
        or os.getenv("AWS_EXECUTION_ENV")
        or settings.environment.lower() in {"production", "prod"}
    )


def boto3_session(settings: Settings, *, region_name: str) -> boto3.Session:
    kwargs: dict[str, Any] = {"region_name": region_name}
    if settings.aws_profile and not in_managed_aws_runtime(settings):
        kwargs["profile_name"] = settings.aws_profile
    else:
        # A named profile in the environment would hide the task role.
        os.environ.pop("AWS_PROFILE", None)
    return boto3.Session(**kwargs)


def bedrock_runtime_client(settings: Settings):
    return boto3_session(settings, region_name=settings.aws_region).client("bedrock-runtime")


def bedrock_agent_runtime_client(settings: Settings):
    return boto3_session(settings, region_name=settings.bedrock_kb_region).client(
        "bedrock-agent-runtime"
    )
