"""Web search provider: ``web_search`` / ``web_fetch_page`` over a pool of API tokens.

Tavily, Firecrawl, Exa and Linkup each hold any number of tokens. Calls rotate across a
provider's working tokens, fail over to its next token when one is rate-limited, out of
quota or invalid, then to the next provider. See ``router.py`` for the flow and the README
("Web search tokens") for operating it.
"""
