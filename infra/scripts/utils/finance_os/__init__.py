"""Finance, accounting and administration rules for a small business, with a profile for each country.

Pure functions over plain data: no network, no clock, no real records. The data (chart, business types, country
profiles, document templates, simulated companies) is in ``infra/templates/finance-os``. ``connect.py`` turns what
other systems hold (the ERP backup, the finance books, the finance cells) into the same shapes; it only ever reads.
"""
