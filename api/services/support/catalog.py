"""What the contact form offers. The website shows the same lists, and the support service has one answer per issue."""

__all__ = ["AREAS", "KINDS", "OTHER", "PROJECT_TOPICS", "SOURCES", "TOPICS"]

KINDS = ("help", "feature_request")
OTHER = "Something else"

IMPORTS = "Importing data"
CHARTS = "Charts and AI answers"
BILLING = "Billing and refunds"

# topic -> its issues; every topic but OTHER also offers OTHER as an issue
TOPICS = {
    IMPORTS: ("File won't upload", "Can't connect my database", "Import stuck or failed", "Values look wrong after import"),
    CHARTS: ("Chart failed or is empty", "Numbers look wrong", "It misunderstood my question", "Map or labels look wrong"),
    "Dashboards and KPIs": ("Widget not loading", "Filter or refresh not working", "Changes not saved", "KPI missing or wrong"),
    "Transformations and blends": ("Apply failed", "Result looks wrong", "Need to undo a change"),
    "Credits and usage": ("Credits used unexpectedly", "Credits missing after a top-up", "How credits work"),
    BILLING: ("Charged twice or wrong amount", "Paid but plan not active", "Cancel or refund", "Need an invoice"),
    "Account": ("Change my details", "Sign-in problem", "Delete my account or data"),
    "Privacy or security": ("Report a security problem", "Data privacy question"),
    OTHER: (),
}

# topics that can name one project
PROJECT_TOPICS = tuple(TOPICS)[:4]

AREAS = (*PROJECT_TOPICS, "Plans, billing and account", OTHER)
SOURCES = ("CSV", "Excel", "PDF", "PostgreSQL", "MySQL", "MongoDB", "Other")
