"""Declarative research settings exposed by the administrator API."""


SCHEMA = {
    'data_source': {
        'title': 'Data Sources',
        'icon': 'database',
        'order': 4,
        'items': [
            {
                'key': 'PROFESSIONAL_REPORT_RISK_BUDGET_PCT',
                'label': 'Risk Budget per Trade (%)',
                'type': 'number',
                'default': '1.0',
                'description': 'Account risk budget used to calculate the report position-size ceiling. This is not the target position percentage.'
            },
            {
                'key': 'FAST_ANALYSIS_INCLUDE_GLOBAL_NEWS',
                'label': 'Include Broad Global Headlines',
                'type': 'boolean',
                'default': 'False',
                'description': 'Add broad global-event headlines to each asset report. Keep disabled unless this background context is explicitly needed.'
            },
            {
                'key': 'CRYPTO_PUBLIC_DEFAULT_EXCHANGE',
                'label': 'Default Crypto Exchange',
                'type': 'text',
                'default': 'binance',
                'description': 'Default crypto market-data exchange: binance, bitget, bybit, okx, gate, or htx'
            },
            {
                'key': 'FINNHUB_API_KEY',
                'label': 'Finnhub API Key',
                'type': 'password',
                'required': False,
                'link': 'https://finnhub.io/register',
                'link_text': 'settings.link.freeRegister',
                'description': 'Optional Finnhub API key for US stock quotes, company profile and news. Paid-only endpoints such as Economic Calendar are skipped by default.'
            },
            {
                'key': 'FINNHUB_FREE_ONLY',
                'label': 'Finnhub Free-only Mode',
                'type': 'boolean',
                'default': 'True',
                'description': 'Keep enabled for free Finnhub plans. When enabled, paid-only Finnhub endpoints such as Economic Calendar and Social Sentiment are not called.'
            },
            {
                'key': 'FINNHUB_TIMEOUT',
                'label': 'settings.field.FINNHUB_TIMEOUT',
                'type': 'number',
                'default': '10',
                'description': 'settings.desc.FINNHUB_TIMEOUT'
            },
            {
                'key': 'SEC_USER_AGENT',
                'label': 'settings.field.SEC_USER_AGENT',
                'type': 'text',
                'default': 'QuantDinger/5.0 open-source-research support@your-domain.com',
                'required': False,
                'description': 'settings.desc.SEC_USER_AGENT'
            },
            {
                'key': 'ALPHA_VANTAGE_API_KEY',
                'label': 'Alpha Vantage API Key',
                'type': 'password',
                'required': False,
                'link': 'https://www.alphavantage.co/support/#api-key',
                'link_text': 'settings.link.getApiKey',
                'description': 'settings.desc.ALPHA_VANTAGE_API_KEY'
            },
            {
                'key': 'ALPHA_VANTAGE_BASE_URL',
                'label': 'Alpha Vantage Base URL',
                'type': 'text',
                'default': 'https://www.alphavantage.co/query',
                'link': 'https://www.alphavantage.co/documentation/',
                'link_text': 'settings.link.viewDocs',
                'description': 'settings.desc.ALPHA_VANTAGE_BASE_URL'
            },
            {
                'key': 'ALPHA_VANTAGE_TIMEOUT',
                'label': 'Alpha Vantage Timeout (sec)',
                'type': 'number',
                'default': '12',
                'description': 'settings.desc.ALPHA_VANTAGE_TIMEOUT'
            },
            {
                'key': 'ALPHA_VANTAGE_NEWS_LIMIT',
                'label': 'Alpha Vantage News Limit',
                'type': 'number',
                'default': '20',
                'description': 'settings.desc.ALPHA_VANTAGE_NEWS_LIMIT'
            },
            {
                'key': 'FRED_API_KEY',
                'label': 'FRED API Key',
                'type': 'password',
                'default': '',
                'required': False,
                'link': 'https://fred.stlouisfed.org/docs/api/api_key.html',
                'link_text': 'settings.link.getApiKey',
                'description': 'FRED key for stable US macro time series such as rates, CPI, unemployment, payrolls and financial conditions.'
            },
            {
                'key': 'FRED_BASE_URL',
                'label': 'FRED Base URL',
                'type': 'text',
                'default': 'https://api.stlouisfed.org/fred',
                'link': 'https://fred.stlouisfed.org/docs/api/fred/',
                'link_text': 'settings.link.viewDocs',
                'description': 'FRED API endpoint. Change only when using a proxy.'
            },
            {
                'key': 'FRED_TIMEOUT',
                'label': 'FRED Timeout (sec)',
                'type': 'number',
                'default': '10',
                'description': 'Timeout for FRED macro time-series requests.'
            },
            {
                'key': 'COINGLASS_API_KEY',
                'label': 'Coinglass API Key',
                'type': 'password',
                'required': False,
                'link': 'https://docs.coinglass.com/reference/getting-started-with-your-api',
                'link_text': 'settings.link.getApiKey',
                'description': 'Coinglass API key for crypto derivatives, funding rate, long/short ratio, and exchange flow data. Open the official docs to view signup and key management instructions.'
            },
            {
                'key': 'CRYPTOQUANT_API_KEY',
                'label': 'CryptoQuant API Key',
                'type': 'password',
                'required': False,
                'link': 'https://cryptoquant.com/docs',
                'link_text': 'settings.link.getApiKey',
                'description': 'CryptoQuant API key for on-chain and stablecoin flow metrics used in crypto AI analysis. API access is tied to paid plans; see the official docs for activation details.'
            },
            {
                'key': 'TIINGO_API_KEY',
                'label': 'Tiingo API Key',
                'type': 'password',
                'required': False,
                'link': 'https://www.tiingo.com/account/api/token',
                'link_text': 'settings.link.getToken',
                'description': 'Tiingo API key for Forex/Metals data'
            },
            {
                'key': 'TIINGO_TIMEOUT',
                'label': 'settings.field.TIINGO_TIMEOUT',
                'type': 'number',
                'default': '10',
                'description': 'settings.desc.TIINGO_TIMEOUT'
            },
            {
                'key': 'TWELVE_DATA_API_KEY',
                'label': 'Twelve Data API Key',
                'type': 'password',
                'required': False,
                'link': 'https://twelvedata.com/apikey',
                'link_text': 'settings.link.getApiKey',
                'description': 'Twelve Data API key for CN/HK stock K-lines (free 800 credits/day)'
            },
            {
                'key': 'CRYPTO_PUBLIC_TIMEOUT',
                'label': 'settings.field.CRYPTO_PUBLIC_TIMEOUT',
                'type': 'number',
                'default': '10000',
                'description': 'settings.desc.CRYPTO_PUBLIC_TIMEOUT'
            },
            {
                'key': 'AKSHARE_TIMEOUT',
                'label': 'settings.field.AKSHARE_TIMEOUT',
                'type': 'number',
                'default': '30',
                'description': 'settings.desc.AKSHARE_TIMEOUT'
            },
        ]
    },

    'macro_tools': {
        'title': 'settings.group.macro_tools',
        'icon': 'global',
        'order': 4.1,
        'items': [
            {
                'key': 'TRADING_ECONOMICS_CLIENT',
                'label': 'Trading Economics Client',
                'type': 'text',
                'default': '',
                'required': False,
                'link': 'https://docs.tradingeconomics.com/',
                'link_text': 'settings.link.viewDocs',
                'description': 'Optional official international economic calendar provider. Leave empty to use the free AkShare/WallstreetCN fallback; enter your TE client name if you have a Trading Economics API key.'
            },
            {
                'key': 'TRADING_ECONOMICS_KEY',
                'label': 'Trading Economics Key',
                'type': 'password',
                'default': '',
                'required': False,
                'link': 'https://docs.tradingeconomics.com/',
                'link_text': 'settings.link.viewDocs',
                'description': 'Optional Trading Economics API key. The legacy guest account is discontinued; leave blank unless you have credentials.'
            },
            {
                'key': 'TRADING_ECONOMICS_BASE_URL',
                'label': 'Trading Economics Base URL',
                'type': 'text',
                'default': 'https://api.tradingeconomics.com',
                'description': 'Trading Economics API endpoint. Change only if you use a proxy or mirror.'
            },
            {
                'key': 'TRADING_ECONOMICS_TIMEOUT',
                'label': 'Trading Economics Timeout (sec)',
                'type': 'number',
                'default': '10',
                'description': 'Timeout for economic calendar requests.'
            },
            {
                'key': 'BLS_API_KEY',
                'label': 'BLS API Key',
                'type': 'password',
                'default': '',
                'required': False,
                'link': 'https://www.bls.gov/developers/',
                'link_text': 'settings.link.getApiKey',
                'description': 'Optional BLS registration key for higher official CPI, jobs, wages and labor data limits.'
            },
            {
                'key': 'BLS_BASE_URL',
                'label': 'BLS Base URL',
                'type': 'text',
                'default': 'https://api.bls.gov/publicAPI/v2',
                'link': 'https://www.bls.gov/developers/',
                'link_text': 'settings.link.viewDocs',
                'description': 'BLS public API endpoint. A key is optional but recommended.'
            },
            {
                'key': 'BLS_TIMEOUT',
                'label': 'BLS Timeout (sec)',
                'type': 'number',
                'default': '10',
                'description': 'Timeout for BLS official macro series requests.'
            },
        ]
    },

    'market_intelligence': {
        'title': 'settings.group.market_intelligence',
        'icon': 'radar-chart',
        'order': 4.2,
        'items': [
            {
                'key': 'ADANOS_API_KEY',
                'label': 'Adanos API Key',
                'type': 'password',
                'required': False,
                'link': 'https://adanos.org',
                'link_text': 'settings.link.getApiKey',
                'description': 'Adanos market sentiment API key. Leave empty to disable the US-stock sentiment widget.'
            },
            {
                'key': 'ADANOS_SENTIMENT_SOURCE',
                'label': 'Adanos Sentiment Source',
                'type': 'select',
                'options': [
                    {'value': 'reddit', 'label': 'Reddit'},
                    {'value': 'x', 'label': 'X (Twitter)'},
                    {'value': 'news', 'label': 'News'},
                    {'value': 'polymarket', 'label': 'Polymarket'},
                ],
                'default': 'reddit',
                'description': 'Select the Adanos sentiment channel used for US-stock sentiment snapshots.'
            },
            {
                'key': 'ADANOS_API_BASE_URL',
                'label': 'Adanos API Base URL',
                'type': 'text',
                'default': 'https://api.adanos.org',
                'description': 'Adanos API endpoint. Change only if you have a self-hosted or mirrored instance.'
            },
        ]
    },

    'search': {
        'title': 'Search & News Sources',
        'icon': 'search',
        'order': 4.5,
        'items': [
            {
                'key': 'SEARCH_PROVIDER',
                'label': 'Search Provider',
                'type': 'select',
                'options': ['tavily', 'searxng', 'gdelt', 'serpapi', 'searchapi', 'google', 'duckduckgo', 'none'],
                'default': 'tavily',
                'description': 'Primary news/web search provider used by AI analysis. QuantDinger falls back to configured providers, then GDELT and DuckDuckGo when available'
            },
            {
                'key': 'SEARCH_MAX_RESULTS',
                'label': 'Search Max Results',
                'type': 'number',
                'default': '10',
                'description': 'Maximum number of search/news results returned per AI analysis request'
            },
            {
                'key': 'TAVILY_API_KEYS',
                'label': 'Tavily API Keys',
                'type': 'password',
                'required': False,
                'link': 'https://tavily.com/',
                'link_text': 'settings.link.getApiKey',
                'description': 'Tavily search API keys (comma-separated). Recommended lightweight search source for AI analysis'
            },
            {
                'key': 'SEARCH_SEARXNG_BASE_URL',
                'label': 'SearXNG Base URL',
                'type': 'text',
                'required': False,
                'default': '',
                'link': 'https://docs.searxng.org/',
                'link_text': 'settings.link.viewDocs',
                'description': 'Base URL of a trusted or self-hosted SearXNG instance, for example https://search.example.com'
            },
            {
                'key': 'GDELT_BASE_URL',
                'label': 'GDELT DOC Base URL',
                'type': 'text',
                'default': 'https://api.gdeltproject.org/api/v2/doc/doc',
                'link': 'https://api.gdeltproject.org/api/v2/doc/doc',
                'link_text': 'settings.link.viewDocs',
                'description': 'Free global news fallback endpoint. GDELT requires no API key and is used when paid search sources are unavailable.'
            },
            {
                'key': 'SERPAPI_KEYS',
                'label': 'SerpAPI Keys',
                'type': 'password',
                'required': False,
                'link': 'https://serpapi.com/',
                'link_text': 'settings.link.getApiKey',
                'description': 'SerpAPI keys (comma-separated)'
            },
            {
                'key': 'SEARCHAPI_API_KEYS',
                'label': 'SearchApi API Keys',
                'type': 'password',
                'required': False,
                'link': 'https://www.searchapi.io/',
                'link_text': 'settings.link.getApiKey',
                'description': 'SearchApi keys for Google search results (comma-separated)'
            },
            {
                'key': 'SEARCH_GOOGLE_API_KEY',
                'label': 'Google Search API Key',
                'type': 'password',
                'required': False,
                'link': 'https://console.cloud.google.com/apis/credentials',
                'link_text': 'settings.link.getApiKey',
                'description': 'Google Custom Search JSON API key'
            },
            {
                'key': 'SEARCH_GOOGLE_CX',
                'label': 'Google Search Engine ID (CX)',
                'type': 'text',
                'required': False,
                'link': 'https://programmablesearchengine.google.com/',
                'link_text': 'settings.link.getApiKey',
                'description': 'Google Programmable Search Engine ID'
            },
            {
                'key': 'SEARCH_SEARXNG_ENGINES',
                'label': 'SearXNG Engines',
                'type': 'text',
                'required': False,
                'default': '',
                'description': 'Optional comma-separated SearXNG engines. Leave empty to use the instance defaults.'
            },
            {
                'key': 'SEARCH_SEARXNG_CATEGORIES',
                'label': 'SearXNG Categories',
                'type': 'text',
                'required': False,
                'default': 'general',
                'description': 'Comma-separated SearXNG categories used for AI research search.'
            },
            {
                'key': 'SEARCH_SEARXNG_LANGUAGE',
                'label': 'SearXNG Language',
                'type': 'text',
                'required': False,
                'default': 'auto',
                'description': 'SearXNG language code. Use auto to keep the instance default.'
            },
            {
                'key': 'SEARCH_SEARXNG_TIMEOUT',
                'label': 'SearXNG Timeout (sec)',
                'type': 'number',
                'default': '12',
                'description': 'Timeout for SearXNG search requests.'
            },
            {
                'key': 'GDELT_TIMEOUT',
                'label': 'GDELT Timeout (sec)',
                'type': 'number',
                'default': '12',
                'description': 'Timeout for GDELT DOC 2.0 global news queries.'
            },
            {
                'key': 'GDELT_MAX_RESULTS',
                'label': 'GDELT Max Results',
                'type': 'number',
                'default': '10',
                'description': 'Default maximum GDELT article count used by fallback news/event search.'
            },
        ]
    },
}
