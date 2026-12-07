"""Typed statement facts shared by collection, historical reads and factors."""
import math
from collections.abc import Mapping

# Values share the enclosing observation's financial period and currency.
STATEMENT_FIELDS = {
    'total_assets': ('balance_sheet', ('Total Assets',), ('total_assets',)),
    'total_liabilities': ('balance_sheet', ('Total Liabilities Net Minority Interest', 'Total Liab'), ('total_liabilities',)),
    'current_assets': ('balance_sheet', ('Current Assets', 'Total Current Assets'), ('current_assets',)),
    'current_liabilities': ('balance_sheet', ('Current Liabilities', 'Total Current Liabilities'), ('current_liabilities',)),
    'cash_and_equivalents': ('balance_sheet', ('Cash And Cash Equivalents', 'Cash'), ('cash_and_equivalents',)),
    'inventory': ('balance_sheet', ('Inventory',), ('inventory',)),
    'gross_profit': ('income_statement', ('Gross Profit',), ('gross_profit',)),
    'operating_income': ('income_statement', ('Operating Income',), ('operating_income',)),
    'operating_cash_flow': ('cash_flow', ('Operating Cash Flow', 'Cash Flow From Continuing Operating Activities', 'Cash Flowsfromusedin Operating Activities Direct'), ('operating_cash_flow',)),
    'capital_expenditure': ('cash_flow', ('Capital Expenditure',), ('capital_expenditure',)),
    'ebitda': ('income_statement', ('EBITDA',), ('ebitda',)),
    'earnings_per_share': ('income_statement', ('Diluted EPS', 'Basic EPS'), ('eps', 'diluted_eps')),
}


def statement_values(statements, *, native=False, fx=1.0):
    result = {}
    statements = statements if isinstance(statements, Mapping) else {}
    for field, (section, provider_names, collector_names) in STATEMENT_FIELDS.items():
        values = statements.get(section) or {}
        values = values if isinstance(values, Mapping) else {}
        value = next((values[name] for name in (provider_names if native else collector_names)
                      if values.get(name) is not None), None)
        try:
            value = None if isinstance(value, bool) or value is None else float(value)
            value = value * fx if value is not None and fx is not None else None
            result[field] = value if value is not None and math.isfinite(value) else None
        except (TypeError, ValueError, OverflowError):
            result[field] = None
    return result
