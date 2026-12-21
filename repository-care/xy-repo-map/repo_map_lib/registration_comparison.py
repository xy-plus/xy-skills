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


def removed_registrations(old_features, current_features):
    """List deleted feature IDs and item IDs between two feature-map snapshots."""
    removed_features = [
        feature_id for feature_id in old_features if feature_id not in current_features
    ]
    removed_items = []
    for feature_id, old in old_features.items():
        if feature_id not in current_features:
            continue
        old_ids = {item_id for item_id, _text in item_texts(old.get("items"))}
        current_ids = {
            item_id
            for item_id, _text in item_texts(current_features[feature_id].get("items"))
        }
        removed_items.extend(
            (feature_id, item_id)
            for item_id in old_ids - current_ids
            if isinstance(item_id, str)
        )
    return removed_features, removed_items
