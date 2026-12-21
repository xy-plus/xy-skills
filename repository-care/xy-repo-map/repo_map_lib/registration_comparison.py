"""Normalize registered wording across historical feature-map formats."""


def why_text(why):
    """Return the user-facing reason from current and historical records."""
    if isinstance(why, dict):
        return why.get("text")
    return why


def item_texts(items):
    """Return item ids and wording, ignoring historical approval metadata."""
    if not isinstance(items, list):
        return items
    return [
        (item.get("id"), item.get("text")) if isinstance(item, dict) else item
        for item in items
    ]
