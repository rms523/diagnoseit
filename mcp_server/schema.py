"""Checks a tool's arguments against the subset of JSON Schema its input schema uses.

Covers type, required, properties, additionalProperties, enum, minimum, maximum, minLength, maxLength, items,
minItems, maxItems, and format "date". Anything else in a schema is documentation for the agent only.
"""

from datetime import date
from typing import Any


class ArgumentError(ValueError):
    pass


_TYPES = {
    'object': lambda value: isinstance(value, dict),
    'array': lambda value: isinstance(value, list),
    'string': lambda value: isinstance(value, str),
    'boolean': lambda value: isinstance(value, bool),
    'integer': lambda value: isinstance(value, int) and not isinstance(value, bool),
    'number': lambda value: isinstance(value, (int, float)) and not isinstance(value, bool),
    'null': lambda value: value is None,
}


def validate(value: Any, schema: dict, path: str = 'arguments') -> None:
    expected = schema.get('type')
    if expected is not None:
        types = expected if isinstance(expected, list) else [expected]
        if not any(_TYPES[name](value) for name in types):
            raise ArgumentError(f"{path} must be {' or '.join(types)}.")
    if value is None:
        return
    if 'enum' in schema and value not in schema['enum']:
        raise ArgumentError(f"{path} must be one of: {', '.join(map(str, schema['enum']))}.")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if 'minimum' in schema and value < schema['minimum']:
            raise ArgumentError(f"{path} must be at least {schema['minimum']}.")
        if 'maximum' in schema and value > schema['maximum']:
            raise ArgumentError(f"{path} must be at most {schema['maximum']}.")
    if isinstance(value, str):
        if 'minLength' in schema and len(value) < schema['minLength']:
            raise ArgumentError(f"{path} must be at least {schema['minLength']} characters.")
        if 'maxLength' in schema and len(value) > schema['maxLength']:
            raise ArgumentError(f"{path} must be at most {schema['maxLength']} characters.")
        if schema.get('format') == 'date':
            try:
                date.fromisoformat(value)
            except ValueError:
                raise ArgumentError(f"{path} must be a date as YYYY-MM-DD.") from None
    if isinstance(value, list):
        if 'minItems' in schema and len(value) < schema['minItems']:
            raise ArgumentError(f"{path} needs at least {schema['minItems']} items.")
        if 'maxItems' in schema and len(value) > schema['maxItems']:
            raise ArgumentError(f"{path} takes at most {schema['maxItems']} items.")
        for index, item in enumerate(value):
            validate(item, schema.get('items', {}), f'{path}[{index}]')
    if isinstance(value, dict):
        properties = schema.get('properties', {})
        for name in schema.get('required', []):
            if name not in value:
                raise ArgumentError(f"{path}.{name} is required.")
        if schema.get('additionalProperties') is False:
            unknown = sorted(set(value) - set(properties))
            if unknown:
                raise ArgumentError(f"{path} has unknown fields: {', '.join(unknown)}.")
        for name, item in value.items():
            if name in properties:
                validate(item, properties[name], f'{path}.{name}')
