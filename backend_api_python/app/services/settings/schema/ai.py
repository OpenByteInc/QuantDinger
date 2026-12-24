"""Declarative ai settings exposed by the administrator API."""


SCHEMA = {
    'ai': {
        'title': 'AI / LLM',
        'icon': 'robot',
        'order': 2,
        'items': [
            {
                'key': 'JEV_ENABLED',
                'label': 'settings.field.JEV_ENABLED',
                'type': 'boolean',
                'default': 'True',
                'description': 'settings.desc.JEV_ENABLED'
            },
            {
                'key': 'JEV_API_KEY',
                'label': 'settings.field.JEV_API_KEY',
                'type': 'password',
                'required': False,
                'link': 'https://console.typesafe.ai/',
                'link_text': 'settings.link.getApiKey',
                'description': 'settings.desc.JEV_API_KEY'
            },
            {
                'key': 'JEV_BASE_URL',
                'label': 'settings.field.JEV_BASE_URL',
                'type': 'text',
                'default': 'https://api.typesafe.ai/v1',
                'description': 'settings.desc.JEV_BASE_URL'
            },
            {
                'key': 'JEV_MODEL',
                'label': 'settings.field.JEV_MODEL',
                'type': 'text',
                'default': 'jev-latest',
                'description': 'settings.desc.JEV_MODEL'
            },
            {
                'key': 'JEV_TIMEOUT_SECONDS',
                'label': 'settings.field.JEV_TIMEOUT_SECONDS',
                'type': 'number',
                'default': 8,
                'description': 'settings.desc.JEV_TIMEOUT_SECONDS'
            },
            {
                'key': 'AI_DECISION_TIMEOUT_SECONDS',
                'label': 'settings.field.AI_DECISION_TIMEOUT_SECONDS',
                'type': 'number',
                'default': 10,
                'description': 'settings.desc.AI_DECISION_TIMEOUT_SECONDS'
            },
            {
                'key': 'JEV_MIN_CONFIDENCE',
                'label': 'settings.field.JEV_MIN_CONFIDENCE',
                'type': 'number',
                'default': 0.55,
                'description': 'settings.desc.JEV_MIN_CONFIDENCE'
            },
            {
                'key': 'LLM_PROVIDER',
                'label': 'LLM Provider',
                'type': 'select',
                'default': 'openrouter',
                'options': [
                    {'value': 'openrouter', 'label': 'OpenRouter (Multi-model gateway)'},
                    {'value': 'openai', 'label': 'OpenAI Direct'},
                    {'value': 'google', 'label': 'Google Gemini'},
                    {'value': 'deepseek', 'label': 'DeepSeek'},
                    {'value': 'grok', 'label': 'xAI Grok'},
                    {'value': 'atlascloud', 'label': 'AtlasCloud'},
                    {'value': 'martllm', 'label': 'MartLLM (Multi-model gateway)'},
                    {'value': 'custom', 'label': 'Custom API (OpenAI-compatible)'},
                    {'value': 'minimax', 'label': 'MiniMax'},
                    {'value': 'litellm', 'label': 'LiteLLM (100+ providers)'},
                ],
                'description': 'Select your preferred LLM provider'
            },
            {
                'key': 'AI_CODE_GEN_MODEL',
                'label': 'Code Generation Model',
                'type': 'text',
                'default': '',
                'required': False,
                'description': 'Optional model override for AI code generation. If empty, uses provider default model'
            },
            # OpenRouter
            {
                'key': 'OPENROUTER_API_KEY',
                'label': 'OpenRouter API Key',
                'type': 'password',
                'required': False,
                'link': 'https://openrouter.ai/keys',
                'link_text': 'settings.link.getApiKey',
                'description': 'OpenRouter API key. Supports 100+ models via single API',
                'group': 'openrouter'
            },
            {
                'key': 'OPENROUTER_MODEL',
                'label': 'OpenRouter Model',
                'type': 'text',
                'default': 'openai/gpt-5.4',
                'link': 'https://openrouter.ai/models',
                'link_text': 'settings.link.viewModels',
                'description': 'OpenRouter model ID in provider/model format, e.g. openai/gpt-5.4, anthropic/claude-sonnet-4.5',
                'group': 'openrouter'
            },
            # OpenAI Direct
            {
                'key': 'OPENAI_API_KEY',
                'label': 'OpenAI API Key',
                'type': 'password',
                'required': False,
                'link': 'https://platform.openai.com/api-keys',
                'link_text': 'settings.link.getApiKey',
                'description': 'OpenAI official API key',
                'group': 'openai'
            },
            {
                'key': 'OPENAI_MODEL',
                'label': 'OpenAI Model',
                'type': 'text',
                'default': 'gpt-5.4',
                'link': 'https://platform.openai.com/docs/models',
                'link_text': 'settings.link.viewModels',
                'description': 'OpenAI direct model name without provider prefix, e.g. gpt-5.4, gpt-4o-mini',
                'group': 'openai'
            },
            {
                'key': 'OPENAI_BASE_URL',
                'label': 'OpenAI Base URL',
                'type': 'text',
                'default': 'https://api.openai.com/v1',
                'description': 'Custom API endpoint (for proxies or Azure)',
                'group': 'openai'
            },
            # Google Gemini
            {
                'key': 'GOOGLE_API_KEY',
                'label': 'Google API Key',
                'type': 'password',
                'required': False,
                'link': 'https://aistudio.google.com/apikey',
                'link_text': 'settings.link.getApiKey',
                'description': 'Google AI Studio API key for Gemini',
                'group': 'google'
            },
            {
                'key': 'GOOGLE_MODEL',
                'label': 'Gemini Model',
                'type': 'text',
                'default': 'gemini-3.5-flash-lite',
                'link': 'https://ai.google.dev/gemini-api/docs/models',
                'link_text': 'settings.link.viewModels',
                'description': 'Model: gemini-3.5-flash-lite',
                'group': 'google'
            },
            # DeepSeek
            {
                'key': 'DEEPSEEK_API_KEY',
                'label': 'DeepSeek API Key',
                'type': 'password',
                'required': False,
                'link': 'https://platform.deepseek.com/api_keys',
                'link_text': 'settings.link.getApiKey',
                'description': 'DeepSeek API key',
                'group': 'deepseek'
            },
            {
                'key': 'DEEPSEEK_MODEL',
                'label': 'DeepSeek Model',
                'type': 'text',
                'default': 'deepseek-flash',
                'link': 'https://api-docs.deepseek.com/quick_start/pricing',
                'link_text': 'settings.link.viewModels',
                'description': 'Model: deepseek-flash, deepseek-v4-pro',
                'group': 'deepseek'
            },
            {
                'key': 'DEEPSEEK_BASE_URL',
                'label': 'DeepSeek Base URL',
                'type': 'text',
                'default': 'https://api.deepseek.com/v1',
                'description': 'DeepSeek API endpoint',
                'group': 'deepseek'
            },
            # xAI Grok
            {
                'key': 'GROK_API_KEY',
                'label': 'Grok API Key',
                'type': 'password',
                'required': False,
                'link': 'https://console.x.ai/',
                'link_text': 'settings.link.getApiKey',
                'description': 'xAI Grok API key',
                'group': 'grok'
            },
            {
                'key': 'GROK_MODEL',
                'label': 'Grok Model',
                'type': 'text',
                'default': 'grok-4.7',
                'link': 'https://docs.grok.com/developers/models',
                'link_text': 'settings.link.viewModels',
                'description': 'Model: grok-4.7',
                'group': 'grok'
            },
            {
                'key': 'GROK_BASE_URL',
                'label': 'Grok Base URL',
                'type': 'text',
                'default': 'https://api.x.ai/v1',
                'description': 'xAI Grok API endpoint',
                'group': 'grok'
            },
            # AtlasCloud
            {
                'key': 'ATLASCLOUD_API_KEY',
                'label': 'AtlasCloud API Key',
                'type': 'password',
                'required': False,
                'link': 'https://www.atlascloud.ai/docs/api-keys',
                'link_text': 'settings.link.getApiKey',
                'description': 'AtlasCloud API key. Uses the official OpenAI-compatible LLM endpoint.',
                'group': 'atlascloud'
            },
            {
                'key': 'ATLASCLOUD_MODEL',
                'label': 'AtlasCloud Model',
                'type': 'text',
                'default': 'openai/gpt-5.4',
                'link': 'https://www.atlascloud.ai/docs/models/llm',
                'link_text': 'settings.link.viewModels',
                'description': 'AtlasCloud model ID. Use the exact ID listed by AtlasCloud, e.g. openai/gpt-5.4 or deepseek-v3.',
                'group': 'atlascloud'
            },
            {
                'key': 'ATLASCLOUD_BASE_URL',
                'label': 'AtlasCloud Base URL',
                'type': 'text',
                'default': 'https://api.atlascloud.ai/v1',
                'description': 'AtlasCloud OpenAI-compatible API endpoint. Must include /v1.',
                'group': 'atlascloud'
            },
            # MartLLM
            {
                'key': 'MARTLLM_API_KEY',
                'label': 'MartLLM API Key',
                'type': 'password',
                'required': False,
                'link': 'https://martllm.com/signup',
                'link_text': 'settings.link.getApiKey',
                'description': 'MartLLM API key. One OpenAI-compatible key for GPT, Claude, Gemini, DeepSeek, Qwen and other models.',
                'group': 'martllm'
            },
            {
                'key': 'MARTLLM_MODEL',
                'label': 'MartLLM Model',
                'type': 'text',
                'default': 'openai/gpt-5.4',
                'link': 'https://martllm.com/models',
                'link_text': 'settings.link.viewModels',
                'description': 'MartLLM model ID in vendor/model form, e.g. openai/gpt-5.4, anthropic/claude-sonnet-4.6 or deepseek/deepseek-v4-flash.',
                'group': 'martllm'
            },
            {
                'key': 'MARTLLM_BASE_URL',
                'label': 'MartLLM Base URL',
                'type': 'text',
                'default': 'https://api.martllm.com/v1',
                'description': 'MartLLM OpenAI-compatible API endpoint. Must include /v1.',
                'group': 'martllm'
            },
            # Custom API (OpenAI-compatible)
            {
                'key': 'CUSTOM_API_URL',
                'label': 'Custom API URL',
                'type': 'text',
                'default': '',
                'description': 'Your custom API endpoint (OpenAI-compatible, e.g. https://api.example.com/v1)',
                'group': 'custom'
            },
            {
                'key': 'CUSTOM_API_KEY',
                'label': 'Custom API Key',
                'type': 'password',
                'required': False,
                'description': 'API key for your custom endpoint. Leave empty for local OpenAI-compatible servers without auth (e.g. Ollama on localhost)',
                'group': 'custom'
            },
            {
                'key': 'CUSTOM_MODEL',
                'label': 'Custom Model',
                'type': 'text',
                'default': '',
                'description': 'Model name to use (e.g. gpt-4o, claude-3-opus)',
                'group': 'custom'
            },
            # MiniMax
            {
                'key': 'MINIMAX_API_KEY',
                'label': 'MiniMax API Key',
                'type': 'password',
                'required': False,
                'link': 'https://platform.minimax.io',
                'link_text': 'settings.link.getApiKey',
                'description': 'MiniMax API key',
                'group': 'minimax'
            },
            {
                'key': 'MINIMAX_MODEL',
                'label': 'MiniMax Model',
                'type': 'text',
                'default': 'MiniMax-M3.1-Flash',
                'link': 'https://platform.minimax.io/docs',
                'link_text': 'settings.link.viewModels',
                'description': 'Model: MiniMax-M3.1-Flash, MiniMax-M3, MiniMax-M4',
                'group': 'minimax'
            },
            {
                'key': 'MINIMAX_BASE_URL',
                'label': 'MiniMax Base URL',
                'type': 'text',
                'default': 'https://api.minimax.io/v1',
                'description': 'MiniMax API endpoint',
                'group': 'minimax'
            },
            # LiteLLM
            {
                'key': 'LITELLM_API_KEY',
                'label': 'LiteLLM API Key',
                'type': 'password',
                'required': False,
                'link': 'https://docs.litellm.ai/docs/providers',
                'link_text': 'settings.link.viewProviders',
                'description': 'Optional. LiteLLM reads provider-specific env vars (OPENAI_API_KEY, ANTHROPIC_API_KEY, etc.) automatically',
                'group': 'litellm'
            },
            {
                'key': 'LITELLM_MODEL',
                'label': 'LiteLLM Model',
                'type': 'text',
                'default': 'openai/gpt-5.4',
                'link': 'https://docs.litellm.ai/docs/providers',
                'link_text': 'settings.link.viewProviders',
                'description': 'LiteLLM model ID, usually provider/model format, e.g. openai/gpt-5.4, anthropic/claude-sonnet-4-20250514, gemini/gemini-2.5-flash',
                'group': 'litellm'
            },
            {
                'key': 'LITELLM_BASE_URL',
                'label': 'LiteLLM Base URL',
                'type': 'text',
                'default': '',
                'description': 'Optional. Override provider base URL (e.g. Azure endpoint)',
                'group': 'litellm'
            },
            {
                'key': 'ENABLE_AI_ENSEMBLE',
                'label': 'settings.field.ENABLE_AI_ENSEMBLE',
                'type': 'boolean',
                'default': 'False',
                'description': 'settings.desc.ENABLE_AI_ENSEMBLE'
            },
            {
                'key': 'AI_ENSEMBLE_MODELS',
                'label': 'settings.field.AI_ENSEMBLE_MODELS',
                'type': 'text',
                'default': '',
                'required': False,
                'description': 'settings.desc.AI_ENSEMBLE_MODELS'
            },
            # Common settings
            {
                'key': 'LLM_MAX_TOKENS',
                'label': 'settings.field.LLM_MAX_TOKENS',
                'type': 'number',
                'default': 16384,
                'description': 'settings.desc.LLM_MAX_TOKENS'
            },
            {
                'key': 'AI_ANALYSIS_CONSENSUS_TIMEFRAMES',
                'label': 'Consensus Timeframes',
                'type': 'text',
                'default': '1D,4H',
                'required': False,
                'description': 'Multi-timeframe consensus for fast AI analysis. Comma-separated, e.g. "1D,4H"'
            },
        ]
    },
}
