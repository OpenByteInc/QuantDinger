"""Declarative billing settings exposed by the administrator API."""


SCHEMA = {
    'billing': {
        'title': 'Billing & Credits',
        'icon': 'dollar',
        'order': 11,
        'items': [
            {
                'key': 'CREDITS_TOPUP_ENABLED',
                'label': 'settings.field.CREDITS_TOPUP_ENABLED',
                'type': 'boolean',
                'default': True,
                'description': 'settings.desc.CREDITS_TOPUP_ENABLED'
            },
            {
                'key': 'CREDITS_TOPUP_PER_USD',
                'label': 'settings.field.CREDITS_TOPUP_PER_USD',
                'type': 'number',
                'default': 500,
                'description': 'settings.desc.CREDITS_TOPUP_PER_USD'
            },
            {
                'key': 'CREDITS_TOPUP_MIN_USD',
                'label': 'settings.field.CREDITS_TOPUP_MIN_USD',
                'type': 'number',
                'default': 10,
                'min': 1,
                'precision': 0,
                'description': 'settings.desc.CREDITS_TOPUP_MIN_USD'
            },
            {
                'key': 'CREDITS_TOPUP_MAX_USD',
                'label': 'settings.field.CREDITS_TOPUP_MAX_USD',
                'type': 'number',
                'default': 1000,
                'min': 1,
                'precision': 0,
                'description': 'settings.desc.CREDITS_TOPUP_MAX_USD'
            },
            # ===== USDT Pay (v3.0.6+: one fixed address per chain + amount-suffix matching) =====
            # Model: each chain has a single receiving address. Orders are
            # disambiguated by a unique amount suffix in the low decimals
            # (e.g. 19.991234 USDT, where .001234 is the order tag), so funds
            # land directly in the operator wallet without per-order HD
            # derivation or batched consolidation.
            {
                'key': 'USDT_PAY_ENABLED',
                'label': 'Enable USDT Pay',
                'type': 'boolean',
                'default': 'False',
                'description': 'Master switch for USDT scan-to-pay checkout (multi-chain, single address + amount-suffix matching).'
            },
            {
                'key': 'USDT_PAY_ENABLED_CHAINS',
                'label': 'Enabled Chains',
                'type': 'text',
                'default': 'TRC20,BEP20,ERC20,SOL',
                'description': 'Comma-separated chain whitelist. Any code not in this list is rejected at order creation. Valid codes: TRC20 / BEP20 / ERC20 / SOL.'
            },
            {
                'key': 'USDT_TRC20_ADDRESS',
                'label': 'TRC20 Receiving Address',
                'type': 'text',
                'required': False,
                'description': 'Your TRON wallet address (starts with T...). Leave blank to hide TRC20 from the chain picker.'
            },
            {
                'key': 'USDT_BEP20_ADDRESS',
                'label': 'BEP20 Receiving Address',
                'type': 'text',
                'required': False,
                'description': 'Your BSC wallet address (0x...). Reconciliation uses public BSC RPC by default; for production, configure BSC_RPC_URLS with your own reliable RPC endpoint.'
            },
            {
                'key': 'USDT_ERC20_ADDRESS',
                'label': 'ERC20 Receiving Address',
                'type': 'text',
                'required': False,
                'description': 'Your Ethereum wallet address (0x...). Reconciliation prefers Etherscan V2 (free plan covers ETH), with public Ethereum RPC fallback.'
            },
            {
                'key': 'USDT_SOL_ADDRESS',
                'label': 'Solana Receiving Address',
                'type': 'text',
                'required': False,
                'description': 'Your Solana wallet address (base58). The SPL USDT mint ATA is derived on-chain by the sender wallet.'
            },
            {
                'key': 'USDT_TRC20_CONTRACT',
                'label': 'USDT TRC20 Contract',
                'type': 'text',
                'default': 'TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t',
                'required': False,
                'description': 'Advanced: USDT token contract on TRON. Keep the default unless the network changes.'
            },
            {
                'key': 'USDT_BEP20_CONTRACT',
                'label': 'USDT BEP20 Contract',
                'type': 'text',
                'default': '0x55d398326f99059fF775485246999027B3197955',
                'required': False,
                'description': 'Advanced: USDT token contract on BSC.'
            },
            {
                'key': 'USDT_ERC20_CONTRACT',
                'label': 'USDT ERC20 Contract',
                'type': 'text',
                'default': '0xdAC17F958D2ee523a2206206994597C13D831ec7',
                'required': False,
                'description': 'Advanced: USDT token contract on Ethereum.'
            },
            {
                'key': 'USDT_SOL_MINT',
                'label': 'USDT Solana Mint',
                'type': 'text',
                'default': 'Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB',
                'required': False,
                'description': 'Advanced: SPL USDT mint on Solana.'
            },
            {
                'key': 'USDC_PAY_ENABLED',
                'label': 'Enable USDC Pay',
                'type': 'boolean',
                'default': 'False',
                'description': 'Enable Circle-issued native USDC checkout on Ethereum and Solana.'
            },
            {
                'key': 'USDC_PAY_ENABLED_CHAINS',
                'label': 'USDC Enabled Chains',
                'type': 'text',
                'default': 'ERC20,SOL',
                'description': 'Comma-separated official USDC chain whitelist: ERC20 / SOL.'
            },
            {
                'key': 'USDC_ERC20_ADDRESS',
                'label': 'USDC ERC20 Receiving Address',
                'type': 'text',
                'required': False,
                'description': 'Optional dedicated USDC address. Leave blank to reuse the USDT ERC20 receiving address.'
            },
            {
                'key': 'USDC_SOL_ADDRESS',
                'label': 'USDC Solana Receiving Address',
                'type': 'text',
                'required': False,
                'description': 'Optional dedicated USDC address. Leave blank to reuse the USDT Solana receiving address.'
            },
            {
                'key': 'USDC_ERC20_CONTRACT',
                'label': 'USDC ERC20 Contract',
                'type': 'text',
                'default': '0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48',
                'required': False,
                'description': 'Advanced: USDC token contract on Ethereum.'
            },
            {
                'key': 'USDC_SOL_MINT',
                'label': 'USDC Solana Mint',
                'type': 'text',
                'default': 'EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v',
                'required': False,
                'description': 'Advanced: SPL USDC mint on Solana.'
            },
            {
                'key': 'STRIPE_PAY_ENABLED',
                'label': 'Enable Stripe Pay',
                'type': 'boolean',
                'default': 'False',
                'description': 'Enable card checkout through server-created Stripe Checkout Sessions.'
            },
            {
                'key': 'STRIPE_SECRET_KEY',
                'label': 'Stripe Secret Key',
                'type': 'password',
                'required': False,
                'description': 'Get the sk_live_... or sk_test_... key from Stripe Dashboard > Developers > API keys. The current server-side Checkout flow does not need the pk_ public key.'
            },
            {
                'key': 'STRIPE_WEBHOOK_SECRET',
                'label': 'Stripe Webhook Signing Secret',
                'type': 'password',
                'required': False,
                'description': 'Create a Stripe Webhook endpoint for POST /api/billing/stripe/webhook, then reveal and paste its whsec_... signing secret. This value is not shown on the API keys page.'
            },
            {
                'key': 'STRIPE_PRODUCT_TAX_CODE',
                'label': 'Stripe Product Tax Code',
                'type': 'text',
                'default': 'txcd_10103000',
                'required': False,
                'description': 'Stripe product tax category used for inline Checkout products. Defaults to SaaS for personal use (txcd_10103000).'
            },
            {
                'key': 'STRIPE_SUCCESS_URL',
                'label': 'Stripe Success URL',
                'type': 'text',
                'required': False,
                'description': 'Optional Checkout success URL. Leave blank to use FRONTEND_URL/billing automatically.'
            },
            {
                'key': 'STRIPE_CANCEL_URL',
                'label': 'Stripe Cancel URL',
                'type': 'text',
                'required': False,
                'description': 'Optional Checkout cancel URL. Leave blank to return to the billing page automatically.'
            },
            {
                'key': 'TRONGRID_API_KEY',
                'label': 'TronGrid API Key',
                'type': 'password',
                'required': False,
                'description': 'Optional. Higher TronGrid rate-limit / stability for TRC20 reconciliation. Get one at https://www.trongrid.io.'
            },
            {
                'key': 'TRONGRID_BASE_URL',
                'label': 'settings.field.TRONGRID_BASE_URL',
                'type': 'text',
                'default': 'https://api.trongrid.io',
                'description': 'settings.desc.TRONGRID_BASE_URL'
            },
            {
                'key': 'ETHERSCAN_API_KEY',
                'label': 'Etherscan API Key',
                'type': 'password',
                'required': False,
                'description': 'Optional. Used for ERC20 reconciliation via Etherscan V2 (free plan covers Ethereum mainnet). BEP20 uses BSC RPC unless you explicitly enable explorer mode. Get a key at https://etherscan.io/myapikey.'
            },
            {
                'key': 'ETHERSCAN_V2_BASE_URL',
                'label': 'settings.field.ETHERSCAN_V2_BASE_URL',
                'type': 'text',
                'default': 'https://api.etherscan.io/v2/api',
                'description': 'settings.desc.ETHERSCAN_V2_BASE_URL'
            },
            {
                'key': 'BSC_RPC_URLS',
                'label': 'BSC RPC URLs',
                'type': 'text',
                'required': False,
                'description': 'Optional comma-separated BSC JSON-RPC endpoints for BEP20 reconciliation. Use provider URLs with API keys here if public RPCs are unstable.'
            },
            {
                'key': 'ETH_RPC_URLS',
                'label': 'settings.field.ETH_RPC_URLS',
                'type': 'text',
                'required': False,
                'description': 'settings.desc.ETH_RPC_URLS'
            },
            {
                'key': 'SOLANA_RPC_URL',
                'label': 'settings.field.SOLANA_RPC_URL',
                'type': 'text',
                'default': 'https://api.mainnet-beta.solana.com',
                'description': 'settings.desc.SOLANA_RPC_URL'
            },
            {
                'key': 'BEP20_PREFER_EXPLORER',
                'label': 'settings.field.BEP20_PREFER_EXPLORER',
                'type': 'boolean',
                'default': 'False',
                'description': 'settings.desc.BEP20_PREFER_EXPLORER'
            },
            {
                'key': 'ERC20_PREFER_EXPLORER',
                'label': 'settings.field.ERC20_PREFER_EXPLORER',
                'type': 'boolean',
                'default': 'True',
                'description': 'settings.desc.ERC20_PREFER_EXPLORER'
            },
            {
                'key': 'USDT_AMOUNT_SUFFIX_DECIMALS',
                'label': 'settings.field.USDT_AMOUNT_SUFFIX_DECIMALS',
                'type': 'number',
                'default': 6,
                'description': 'settings.desc.USDT_AMOUNT_SUFFIX_DECIMALS'
            },
            {
                'key': 'USDT_PAY_CONFIRM_SECONDS',
                'label': 'Confirm Delay (sec)',
                'type': 'number',
                'default': '30',
                'description': 'Seconds to wait after detecting a transfer before marking the order confirmed and activating the membership.'
            },
            {
                'key': 'USDT_PAY_EXPIRE_MINUTES',
                'label': 'Order Expire (min)',
                'type': 'number',
                'default': '30',
                'description': 'Minutes a pending USDT order stays open before expiring. Users can re-open the modal to generate a fresh amount suffix.'
            },
            {
                'key': 'USDT_WORKER_POLL_INTERVAL',
                'label': 'Worker Poll Interval (sec)',
                'type': 'number',
                'default': '30',
                'description': 'How often the background worker re-scans pending/paid orders against on-chain data.'
            },
            {
                'key': 'BILLING_COST_BACKTEST',
                'label': 'Backtest Cost',
                'type': 'number',
                'default': '30',
                'description': 'Credits charged for each strategy backtest run'
            },
            {
                'key': 'MARKETPLACE_PLATFORM_FEE_RATE',
                'label': 'Marketplace Platform Fee Rate',
                'type': 'text',
                'default': '0',
                'description': 'Platform commission deducted from paid market purchases before crediting the seller. Accepts ratio values like 0.1 or percent strings like 10%.'
            },
            {
                'key': 'CREDITS_REGISTER_BONUS',
                'label': 'Register Bonus',
                'type': 'number',
                'default': '100',
                'description': 'Credits awarded to new users on registration'
            },
            {
                'key': 'CREDITS_REFERRAL_BONUS',
                'label': 'Referral Bonus',
                'type': 'number',
                'default': '50',
                'description': 'Credits awarded to referrer for each signup'
            },
            {
                'key': 'FREE_USER_STRATEGY_LIMIT',
                'label': 'settings.field.FREE_USER_STRATEGY_LIMIT',
                'type': 'number',
                'default': '5',
                'description': 'settings.desc.FREE_USER_STRATEGY_LIMIT'
            },
            {
                'key': 'REFERRAL_PROGRAM_ENABLED',
                'label': 'settings.field.REFERRAL_PROGRAM_ENABLED',
                'type': 'boolean',
                'default': False,
                'description': 'settings.desc.REFERRAL_PROGRAM_ENABLED'
            },
            {
                'key': 'REFERRAL_REWARD_RATES',
                'label': 'settings.field.REFERRAL_REWARD_RATES',
                'type': 'text',
                'default': '10,5,3',
                'description': 'settings.desc.REFERRAL_REWARD_RATES'
            },
            {
                'key': 'REFERRAL_REWARD_HOLD_DAYS',
                'label': 'settings.field.REFERRAL_REWARD_HOLD_DAYS',
                'type': 'number',
                'default': '7',
                'description': 'settings.desc.REFERRAL_REWARD_HOLD_DAYS'
            },
            {
                'key': 'REFERRAL_MIN_WITHDRAWAL_USD',
                'label': 'settings.field.REFERRAL_MIN_WITHDRAWAL_USD',
                'type': 'number',
                'default': '10',
                'description': 'settings.desc.REFERRAL_MIN_WITHDRAWAL_USD'
            },
        ]
    },
}
