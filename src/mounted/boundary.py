"""Common validation for the JSON transports. Independent of scope activation."""

from dataclasses import fields, is_dataclass

from pydantic import TypeAdapter


def bearer_token(headers) -> str | None:
    values = headers.getlist("authorization")
    if len(values) != 1:
        return None
    scheme, _, token = values[0].partition(" ")
    if scheme.lower() != "bearer" or not token or any(char.isspace() for char in token):
        return None
    return token


def validate_result(codec: TypeAdapter, annotation, value):
    if is_dataclass(annotation) and not isinstance(value, dict):
        value = {field.name: getattr(value, field.name) for field in fields(annotation)}
    return codec.validate_python(value, from_attributes=True)
