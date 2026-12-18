"""Body subscriptions: which exchanges a capture consumer needs bodies for.

Stdlib-only and import-free within tap_core: capture.py is loaded by mitmproxy
by absolute path and reads this file the same way. A rule uses only what is
known before the response body: origin, path prefix, method and query values.
"""
import re
from urllib.parse import parse_qs, urlsplit

MAX_RULES = 64
MAX_PROFILE_RULES = 64
ENCODINGS = ("text", "base64")
STATE_FILE = "capture-subscriptions.json"
STATE_VERSION = 1
_ORIGIN = re.compile(r"https?://[a-z0-9]+(?:[.-][a-z0-9]+)*(?::[1-9][0-9]{0,4})?\Z")
_METHOD = re.compile(r"[A-Z]{1,16}\Z")
_CONSUMER = re.compile(r"[a-z][a-z0-9]*(?:[.-][a-z0-9]+)*\Z")


class SubscriptionError(ValueError):
    pass


def _require(condition, message):
    if not condition:
        raise SubscriptionError("capture.subscribe: " + message)


def _names(value, label):
    _require(isinstance(value, (list, tuple)) and 1 <= len(value) <= 16
             and all(type(item) is str for item in value) and len(set(value)) == len(value),
             f"{label} must be 1..16 distinct strings")


def validate_rules(value, *, origins=None, consumer=False):
    """Validate and return normalized rules.

    `origins`: exact origins a pack may subscribe to (None for the profile).
    `consumer`: profile rules must name who reads the bodies.
    """
    _require(isinstance(value, (list, tuple)) and len(value) <= MAX_RULES,
             f"expected a list of at most {MAX_RULES} rules")
    required = {"origin", "path"} | ({"consumer"} if consumer else set())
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
        if consumer:
            _require(type(rule["consumer"]) is str and len(rule["consumer"]) <= 80
                     and _CONSUMER.match(rule["consumer"]) is not None,
                     "consumer must be a lowercase identifier")
            clean["consumer"] = rule["consumer"]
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


def rule_matches(rule, method, url):
    """Does this exchange fall under the rule? `query`: every named parameter has a listed value."""
    parts = urlsplit(url)
    if f"{parts.scheme}://{parts.netloc}".lower() != rule["origin"] \
            or not (parts.path or "/").startswith(rule["path"]):
        return False
    if "methods" in rule and (method or "").upper() not in rule["methods"]:
        return False
    if "query" in rule:
        actual = parse_qs(parts.query)
        return all(set(values) & set(actual.get(name, ())) for name, values in rule["query"].items())
    return True


def binary_patterns(rules):
    """URL patterns capture.py must keep bufferable as raw bytes."""
    return [rule["origin"] + rule["path"] for rule in rules if rule.get("encoding") == "base64"]
