import secrets
import string

_ALPHABET = string.digits + string.ascii_uppercase + string.ascii_lowercase


def new_id(prefix: str, length: int = 20) -> str:
    """Stripe-style prefixed IDs (pi_..., re_..., evt_...). The prefix makes logs
    and support tickets readable: you know what an ID is just by looking at it."""
    return f"{prefix}_{''.join(secrets.choice(_ALPHABET) for _ in range(length))}"
