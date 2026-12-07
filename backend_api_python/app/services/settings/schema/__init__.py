"""Administrator setting definitions, grouped by functional ownership.

Keep group order stable for existing API consumers. HTTP authorization and
request-specific visibility remain in the settings route facade.
"""

from .product import SCHEMA as PRODUCT_SCHEMA
from .ai import SCHEMA as AI_SCHEMA
from .trading import SCHEMA as TRADING_SCHEMA
from .research import SCHEMA as RESEARCH_SCHEMA
from .operations import SCHEMA as OPERATIONS_SCHEMA
from .billing import SCHEMA as BILLING_SCHEMA


CONFIG_SCHEMA = {
    **PRODUCT_SCHEMA,
    **AI_SCHEMA,
    **TRADING_SCHEMA,
    **RESEARCH_SCHEMA,
    **OPERATIONS_SCHEMA,
    **BILLING_SCHEMA,
}
