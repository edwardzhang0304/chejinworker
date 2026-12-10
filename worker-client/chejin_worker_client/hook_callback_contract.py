"""Pure shared bounds; importing diagnostics must not initialize the runtime."""

MAX_CALLBACK_ENTRIES = 200
# One capacity policy for raw intake, projection and delivery/acknowledgement.
# Production bounds each packet. Total retained work follows confirmed cleanup.
RETAINED_BYTES_LIMIT: int | None = None
INBOX_RETENTION_DAYS = 3
