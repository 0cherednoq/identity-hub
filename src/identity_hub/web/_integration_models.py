"""Общие HTTP-модели команд интеграций."""

from uuid import UUID

from pydantic import BaseModel, ConfigDict

from identity_hub.web._section_models import SectionResponse


class IntegrationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class IntegrationCreatedResponse(SectionResponse):
    id: UUID


class EnabledRequest(IntegrationRequest):
    enabled: bool
