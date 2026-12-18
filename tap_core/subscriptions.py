"""Validation of the historical pack field `capture.subscribe`.

Installed packs carry it, so manifests with it stay valid; Core does nothing
with it. Which bodies are kept is declared by their consumers, one file each,
in state/tap-traffic/demand.d (tap-traffic docs/subscription-protocol.md).
"""
import re

MAX_RULES = 64
ENCODINGS = ("text", "base64")
_ORIGIN = re.compile(r"https?://[a-z0-9]+(?:[.-][a-z0-9]+)*(?::[1-9][0-9]{0,4})?\Z")
_METHOD = re.compile(r"[A-Z]{1,16}\Z")


class SubscriptionError(ValueError):
    pass


def _require(condition, message):
    if not condition:
        raise SubscriptionError("capture.subscribe: " + message)


def _names(value, label):
    _require(isinstance(value, (list, tuple)) and 1 <= len(value) <= 16
             and all(type(item) is str for item in value) and len(set(value)) == len(value),
             f"{label} must be 1..16 distinct strings")


def validate_rules(value, *, origins=None):
    """Validate and return normalized rules.

    `origins`: exact origins the pack may name.
    """
    _require(isinstance(value, (list, tuple)) and len(value) <= MAX_RULES,
             f"expected a list of at most {MAX_RULES} rules")
    required = {"origin", "path"}
    result = []
    for rule in value:
        _require(type(rule) is dict, "a rule must be an object")
        _require(required <= set(rule) <= required | {"methods", "query", "encoding"},
                 "a rule requires " + ", ".join(sorted(required))
                 + " (optional: encoding, methods, query)")
        origin, path = rule["origin"], rule["path"]
        _require(type(origin) is str and _ORIGIN.match(origin) is not None,
                 "origin must be an exact lowercase http(s) origin")
        _require(origins is None or origin in origins,
                 f"origin {origin} is not in access.origins")
        _require(type(path) is str and path.startswith("/") and len(path) <= 512
                 and path.isprintable() and not set(path) & set("?#* "),
                 "path must be a literal URL path prefix")
        clean = {"origin": origin, "path": path}
        if "methods" in rule:
            _names(rule["methods"], "methods")
            _require(all(_METHOD.match(item) for item in rule["methods"]),
                     "methods must be uppercase HTTP methods")
            clean["methods"] = list(rule["methods"])
        if "query" in rule:
            query = rule["query"]
            _require(type(query) is dict and 1 <= len(query) <= 8, "query must name 1..8 parameters")
            for name, values in query.items():
                _require(type(name) is str and 1 <= len(name) <= 128, "invalid query parameter name")
                _names(values, f"query.{name}")
                _require(all(1 <= len(item) <= 256 for item in values), f"invalid query.{name} value")
            clean["query"] = {name: list(values) for name, values in query.items()}
        encoding = rule.get("encoding", "text")
        _require(type(encoding) is str and encoding in ENCODINGS, "encoding must be text or base64")
        if encoding != "text":
            clean["encoding"] = encoding
        _require(clean not in result, "duplicate rule")
        result.append(clean)
    return result
