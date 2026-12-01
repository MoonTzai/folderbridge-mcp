"""Private shared-host limits; provider-specific envelope limits still apply."""
from .transport_limits import MAX_MCP_MESSAGE_BYTES

MAX_SHARED_REQUEST_BYTES = MAX_MCP_MESSAGE_BYTES
MAX_SHARED_RESPONSE_BYTES = 64 * 1024 * 1024
SHARED_CREDENTIALS_SCHEMA = 1
