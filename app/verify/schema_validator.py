"""외부 패키지 없이 동작하는 경량 JSON Schema 검증기."""
from __future__ import annotations

from typing import Any, Dict, List, Union

_MAX_DEPTH = 12


def _matches_type(value: Any, expected: str) -> bool:
    if expected == "null":
        return value is None
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "string":
        return isinstance(value, str)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, dict)
    return True


def _validate_node(value: Any, schema: Dict[str, Any], path: str, errors: List[str], depth: int = 0) -> None:
    if depth > _MAX_DEPTH:
        errors.append(f"{path}: schema nesting depth exceeded ({_MAX_DEPTH})")
        return
    if not isinstance(schema, dict):
        return

    schema_type: Union[str, List[str], None] = schema.get("type")
    if schema_type is not None:
        allowed_types = [schema_type] if isinstance(schema_type, str) else list(schema_type)
        if not any(_matches_type(value, t) for t in allowed_types):
            errors.append(f"{path}: expected type {allowed_types}, got {type(value).__name__}")
            return

    if "enum" in schema and isinstance(schema["enum"], list):
        if not any(value == allowed and type(value) is type(allowed) for allowed in schema["enum"]):
            errors.append(f"{path}: value {value!r} not in enum {schema['enum']!r}")
            return

    if value is None:
        return

    if isinstance(value, str):
        if "minLength" in schema and len(value) < int(schema["minLength"]):
            errors.append(f"{path}: string length {len(value)} < minLength {schema['minLength']}")
        if "maxLength" in schema and len(value) > int(schema["maxLength"]):
            errors.append(f"{path}: string length {len(value)} > maxLength {schema['maxLength']}")

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            errors.append(f"{path}: value {value} < minimum {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            errors.append(f"{path}: value {value} > maximum {schema['maximum']}")

    if isinstance(value, list) and "items" in schema and isinstance(schema["items"], dict):
        for idx, item in enumerate(value):
            _validate_node(item, schema["items"], f"{path}[{idx}]", errors, depth + 1)

    if isinstance(value, dict):
        required = schema.get("required") or []
        for req_key in required:
            # JSON Schema 규격: required는 키 존재 여부만 검사하고 null 허용 여부는 type에 위임한다.
            if req_key not in value:
                errors.append(f"{path}.{req_key}: missing required field")

        props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
        additional = schema.get("additionalProperties", True)
        for key, prop_val in value.items():
            if key in props:
                _validate_node(prop_val, props[key], f"{path}.{key}", errors, depth + 1)
            elif additional is False:
                errors.append(f"{path}.{key}: additional property not allowed")
            elif isinstance(additional, dict):
                _validate_node(prop_val, additional, f"{path}.{key}", errors, depth + 1)


def validate_against_schema(value: Any, schema: Dict[str, Any]) -> List[str]:
    """value가 JSON Schema(schema)에 부합하는지 검증하고 오류 문자열 목록을 반환한다."""
    if not isinstance(value, dict):
        return [f"$: expected object, got {type(value).__name__}"]
    errors: List[str] = []
    _validate_node(value, schema, "$", errors, 0)
    return errors
