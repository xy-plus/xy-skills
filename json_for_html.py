import json


def json_for_html(value):
    """Return compact JSON that cannot close its containing script element."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).replace("<", r"\u003c")
