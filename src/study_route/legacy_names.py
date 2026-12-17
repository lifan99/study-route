"""Names used only to recognize pre-rename data and keep durable identities stable."""

LEGACY_NAME = "zhibu"
LEGACY_DATABASE = f"{LEGACY_NAME}.sqlite3"
LEGACY_ENV_PREFIX = LEGACY_NAME.upper() + "_"

# Frozen input to UUIDv5 and route hashes. Changing it would orphan issued
# questions and make in-flight tool plans look like a different model route.
ID_NAMESPACE = LEGACY_NAME
