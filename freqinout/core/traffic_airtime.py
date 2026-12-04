"""Pure body-only planning estimate; framing, signing and retries are additional."""

def estimate_airtime_counts(word_count: int, utf8_bytes: int) -> float:
    return 20.0 + max(word_count / 2.0, utf8_bytes / 12.0)

def estimate_airtime_seconds(text: str) -> float:
    return estimate_airtime_counts(len(text.split()),len(text.encode('utf-8')))
