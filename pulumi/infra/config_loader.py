from __future__ import annotations

import copy
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, MutableMapping, Optional, Tuple
from uuid import uuid4

import pulumi
from pulumi import Config, Output
from pulumi_azure_native.authorization import get_client_config
from pydantic import BaseModel, ConfigDict, ValidationError, create_model

from .template_loader import load_template

PARAMETER_REFERENCE = re.compile(r"^\[parameters\('(?P<name>[^']+)'\)\]$")
EXPRESSION_PATTERN = re.compile(r"^\[.*\]$")


@dataclass(frozen=True)
class TemplateExpression:
    raw: str


@dataclass(frozen=True)
class ParameterDefinition:
    name: str
    python_name: str
    param_type: str
    default_value: Any
    has_default: bool
    allowed_values: Optional[List[Any]]
    description: Optional[str]
    secure: bool


@dataclass(frozen=True)
class ResolutionContext:
    subscription_id: str
    azure_location: str


@dataclass(frozen=True)
class ParameterResolution:
    parameters: Dict[str, Dict[str, Any]]
    location: str
    deployment_name: str


def _snake_case(value: str) -> str:
    segments = re.findall(r"[A-Za-z][^A-Z]*", value)
    return "_".join(segment.lower() for segment in segments) or value.lower()


def _normalize_type(type_name: str) -> str:
    return type_name.replace("secure", "")


def _python_type_name(param_type: str) -> Any:
    normalized = param_type.lower()
    if normalized == "string":
        return str
    if normalized == "int":
        return int
    if normalized == "bool":
        return bool
    if normalized == "array":
        return List[Any]
    if normalized == "object":
        return Dict[str, Any]
    raise ValueError(f"Unsupported parameter type '{param_type}'")


def _clone_value(value: Any) -> Any:
    if isinstance(value, TemplateExpression):
        return TemplateExpression(value.raw)
    if isinstance(value, (list, dict)):
        return copy.deepcopy(value)
    return value


def _convert_default(value: Any) -> Tuple[bool, Any]:
    if "defaultValue" not in value:
        return False, None
    default = value["defaultValue"]
    if isinstance(default, (list, dict)):
        return True, copy.deepcopy(default)
    if isinstance(default, str) and EXPRESSION_PATTERN.match(default):
        return True, TemplateExpression(default)
    return True, default


def _load_definitions() -> List[ParameterDefinition]:
    template = load_template()
    definitions: List[ParameterDefinition] = []
    for name, metadata in template.get("parameters", {}).items():
        has_default, default_value = _convert_default(metadata)
        description = metadata.get("metadata", {}).get("description")
        param_type = metadata.get("type", "string")
        secure = "secure" in param_type.lower()
        normalized_type = _normalize_type(param_type)
        definitions.append(
            ParameterDefinition(
                name=name,
                python_name=_snake_case(name),
                param_type=normalized_type,
                default_value=_clone_value(default_value),
                has_default=has_default,
                allowed_values=metadata.get("allowedValues"),
                description=description,
                secure=secure,
            )
        )
    return definitions


PARAMETER_DEFINITIONS = _load_definitions()
NON_SECURE_DEFINITIONS = [definition for definition in PARAMETER_DEFINITIONS if not definition.secure]
CONFIG_MODEL = create_model(  # type: ignore[call-arg]
    "MissionLandingZoneConfig",
    __config__=ConfigDict(arbitrary_types_allowed=True),
    **{
        definition.python_name: (
            _python_type_name(definition.param_type),
            (
                _clone_value(definition.default_value)
                if definition.has_default and not isinstance(definition.default_value, TemplateExpression)
                else ...
            ),
        )
        for definition in NON_SECURE_DEFINITIONS
    },
)


def _determine_location() -> str:
    azure_config = Config("azure-native")
    return azure_config.get("location") or os.getenv("AZURE_LOCATION") or "eastus"


def _read_config_value(config: Config, definition: ParameterDefinition) -> Any:
    key = definition.name
    if definition.secure:
        return config.get_secret(key)
    if definition.param_type == "int":
        return config.get_int(key)
    if definition.param_type == "bool":
        return config.get_bool(key)
    if definition.param_type in {"array", "object"}:
        return config.get_object(key)
    return config.get(key)


def _evaluate_expression(expression: str, values: Mapping[str, Any], context: ResolutionContext) -> Any:
    if expression == "[utcNow()]":
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if expression == "[subscription().subscriptionId]":
        return context.subscription_id
    if expression == "[deployment().location]":
        return context.azure_location
    if expression == "[if(parameters('deployLinuxVirtualMachine'), '', newGuid())]":
        deploy_linux = bool(values.get("deployLinuxVirtualMachine"))
        return "" if deploy_linux else str(uuid4())
    if expression == "[if(parameters('deployWindowsVirtualMachine'), '', newGuid())]":
        deploy_windows = bool(values.get("deployWindowsVirtualMachine"))
        return "" if deploy_windows else str(uuid4())
    raise ValueError(f"Unsupported expression '{expression}'")


def _apply_expression_defaults(
    values: MutableMapping[str, Any],
    context: ResolutionContext,
) -> MutableMapping[str, Any]:
    for definition in PARAMETER_DEFINITIONS:
        current_value = values.get(definition.name)
        if isinstance(current_value, TemplateExpression):
            evaluated = _evaluate_expression(current_value.raw, values, context)
            values[definition.name] = evaluated
    return values


def _substitute_parameter_references(values: MutableMapping[str, Any]) -> MutableMapping[str, Any]:
    def substitute(candidate: Any) -> Any:
        if isinstance(candidate, str):
            match = PARAMETER_REFERENCE.match(candidate)
            return values.get(match.group("name")) if match else candidate
        if isinstance(candidate, list):
            return [substitute(item) for item in candidate]
        if isinstance(candidate, dict):
            return {key: substitute(item) for key, item in candidate.items()}
        return candidate

    for name, current_value in values.items():
        if isinstance(current_value, (dict, list, str)):
            values[name] = substitute(current_value)
    return values


def _validate_required(values: Mapping[str, Any]) -> None:
    missing = [
        definition.name
        for definition in PARAMETER_DEFINITIONS
        if not definition.has_default and values.get(definition.name) in {None, ""}
    ]
    if missing:
        raise ValueError(f"Missing required configuration values: {', '.join(missing)}")


def _validate_allowed(values: Mapping[str, Any]) -> None:
    for definition in PARAMETER_DEFINITIONS:
        allowed = definition.allowed_values
        if not allowed:
            continue
        current_value = values.get(definition.name)
        if isinstance(current_value, Output):
            continue
        if current_value not in allowed:
            raise ValueError(
                f"Value '{current_value}' is not valid for parameter '{definition.name}'. "
                f"Allowed values: {allowed}"
            )


def _enforce_password_guards(values: Mapping[str, Any]) -> None:
    if values.get("deployLinuxVirtualMachine"):
        linux_secret = values.get("linuxVmAdminPasswordOrKey")
        if not isinstance(linux_secret, Output) and not linux_secret:
            raise ValueError("linuxVmAdminPasswordOrKey must be provided when deployLinuxVirtualMachine is true.")
    if values.get("deployWindowsVirtualMachine"):
        windows_secret = values.get("windowsVmAdminPassword")
        if not isinstance(windows_secret, Output) and not windows_secret:
            raise ValueError("windowsVmAdminPassword must be provided when deployWindowsVirtualMachine is true.")


def _wrap_parameters(values: Mapping[str, Any]) -> Dict[str, Dict[str, Any]]:
    payload: Dict[str, Dict[str, Any]] = {}
    for definition in PARAMETER_DEFINITIONS:
        current_value = values.get(definition.name)
        if definition.secure and not isinstance(current_value, Output):
            current_value = pulumi.Output.secret(current_value)
        payload[definition.name] = {"value": current_value}
    return payload


def _build_deployment_name(identifier: str, environment: str, suffix: str) -> str:
    cleaned_identifier = re.sub(r"[^a-z0-9]", "", identifier.lower()) or "mlz"
    cleaned_suffix = re.sub(r"[^0-9a-z]", "", suffix.lower()) or datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    name = f"mlz-{cleaned_identifier}-{environment}-{cleaned_suffix}"
    return name[:64]


def resolve_parameters() -> ParameterResolution:
    config = Config("missionlz")
    client_config = get_client_config()
    base_values: Dict[str, Any] = {}
    for definition in PARAMETER_DEFINITIONS:
        config_value = _read_config_value(config, definition)
        if config_value is None:
            if definition.has_default:
                base_values[definition.name] = _clone_value(definition.default_value)
            else:
                base_values[definition.name] = None
        else:
            base_values[definition.name] = config_value

    context = ResolutionContext(
        subscription_id=client_config.subscription_id,
        azure_location=_determine_location(),
    )
    base_values = _apply_expression_defaults(base_values, context)
    base_values = _substitute_parameter_references(base_values)
    _validate_required(base_values)
    _validate_allowed(base_values)
    _enforce_password_guards(base_values)

    non_secure_payload = {definition.python_name: base_values[definition.name] for definition in NON_SECURE_DEFINITIONS}
    try:
        validated_config: BaseModel = CONFIG_MODEL(**non_secure_payload)
    except ValidationError as exc:
        raise ValueError("Invalid Mission Landing Zone configuration.") from exc

    location = getattr(validated_config, "location")
    deployment_suffix = base_values.get("deploymentNameSuffix") or datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    deployment_name = _build_deployment_name(
        identifier=getattr(validated_config, "identifier"),
        environment=getattr(validated_config, "environment_abbreviation"),
        suffix=deployment_suffix,
    )

    return ParameterResolution(
        parameters=_wrap_parameters(base_values),
        location=location,
        deployment_name=deployment_name,
    )
