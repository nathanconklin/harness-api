"""Bounded structured-output subset and model-specific output accounting."""

import re
from functools import lru_cache

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from ..common import Fault, encode, fields, parse, require


def schema_contract(schema):
    require(isinstance(schema, dict) and len(encode(schema)) <= 16384, param="schema")

    # No external references, regexes, executable format callbacks or recursive schemas.
    def walk(node, depth):
        require(
            isinstance(node, dict) and depth < 12,
            400,
            "unsupported_schema",
            "Expected a bounded JSON schema.",
        )
        fields(
            node,
            {
                "type",
                "title",
                "description",
                "properties",
                "required",
                "additionalProperties",
                "items",
                "enum",
                "const",
                "minimum",
                "maximum",
                "minLength",
                "maxLength",
                "minItems",
                "maxItems",
            },
        )
        props = node.get("properties", {})
        require(isinstance(props, dict) and type(node.get("additionalProperties", True)) is bool)
        for item in props.values():
            walk(item, depth + 1)
        if "items" in node:
            walk(node["items"], depth + 1)

    walk(schema, 0)
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError:
        raise Fault(400, "invalid_schema", "Invalid JSON schema.") from None
    return schema


def response_contract(data, endpoint):
    if endpoint == "chat":
        spec = data.get("response_format", {"type": "text"})
    else:
        text = data.get("text", {})
        fields(text, {"format"})
        spec = text.get("format", {"type": "text"})
    require(isinstance(spec, dict), param="response_format")
    if spec == {"type": "text"}:
        return None
    if spec == {"type": "json_object"}:
        return {"type": "object"}
    require(
        spec.get("type") == "json_schema",
        400,
        "unsupported_format",
        "Use text, json_object or json_schema.",
    )
    if endpoint == "chat":
        fields(spec, {"type", "json_schema"})
        spec = spec.get("json_schema")
        fields(spec, {"name", "description", "strict", "schema"})
    else:
        fields(spec, {"type", "name", "description", "strict", "schema"})
    require(
        isinstance(spec.get("name"), str)
        and re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", spec["name"])
        and type(spec.get("strict", False)) is bool,
        param="json_schema",
    )
    return schema_contract(spec.get("schema"))


def validate_result(schema, text):
    try:
        valid = Draft202012Validator(schema).is_valid(parse(text))
    except (Fault, ValueError, RecursionError):
        valid = False
    require(
        valid,
        502,
        "invalid_structured_output",
        "Codex did not return a valid response for the requested schema.",
    )


@lru_cache(maxsize=3)
def tokenizer(name):
    require(
        name in ("o200k_base", "cl100k_base"),
        400,
        "tokenizer_unqualified",
        "Qualify the model tokenizer before using a token limit.",
    )
    try:
        import tiktoken

        return tiktoken.get_encoding(name)
    except Exception:
        raise Fault(
            503, "tokenizer_unavailable", "Provision the selected tiktoken encoding during setup."
        ) from None


def limit_text(text, budget, name):
    if name == "fixture":
        spans = list(re.finditer(r"\S+\s*", text))
        return (text[: spans[budget - 1].end()], True) if len(spans) > budget else (text, False)
    codec = tokenizer(name)
    ids = codec.encode_ordinary(text)
    if len(ids) <= budget:
        return text, False
    # Round incomplete UTF-8 characters down at the boundary.
    return codec.decode_bytes(ids[:budget]).decode("utf-8", "ignore"), True
