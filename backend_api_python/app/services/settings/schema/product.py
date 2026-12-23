"""Declarative product settings exposed by the administrator API."""


SCHEMA = {
    'features': {
        'title': 'settings.group.features',
        'icon': 'control',
        'order': -1,
        'items': [
            {
                'key': 'BILLING_ENABLED',
                'label': 'settings.field.BILLING_ENABLED',
                'type': 'boolean',
                'default': 'False',
                'description': 'settings.desc.BILLING_ENABLED'
            },
            {
                'key': 'MARKETPLACE_ENABLED',
                'label': 'settings.field.MARKETPLACE_ENABLED',
                'type': 'boolean',
                'default': 'False',
                'description': 'settings.desc.MARKETPLACE_ENABLED'
            },
            {
                'key': 'ENABLE_REGISTRATION',
                'label': 'settings.field.ENABLE_REGISTRATION',
                'type': 'boolean',
                'default': 'True',
                'description': 'settings.desc.ENABLE_REGISTRATION'
            },
            {
                'key': 'BROKER_ACCOUNTS_ENABLED',
                'label': 'settings.field.BROKER_ACCOUNTS_ENABLED',
                'type': 'boolean',
                'default': 'True',
                'description': 'settings.desc.BROKER_ACCOUNTS_ENABLED'
            },
            {
                'key': 'LIVE_TRADING_ENABLED',
                'label': 'settings.field.LIVE_TRADING_ENABLED',
                'type': 'boolean',
                'default': 'True',
                'description': 'settings.desc.LIVE_TRADING_ENABLED'
            },
            {
                'key': 'AGENT_GATEWAY_ENABLED',
                'label': 'settings.field.AGENT_GATEWAY_ENABLED',
                'type': 'boolean',
                'default': 'True',
                'description': 'settings.desc.AGENT_GATEWAY_ENABLED'
            },
        ]
    },

    'brand': {
        'title': 'Brand & Identity',
        'icon': 'crown',
        'order': 0,
        'items': [
            {
                'key': 'BRAND_APP_NAME',
                'label': 'App Name',
                'type': 'text',
                'default': 'QuantDinger',
                'description': 'Product name shown in the browser tab title and footer copyright.'
            },
            {
                'key': 'BRAND_COPYRIGHT',
                'label': 'Footer Copyright',
                'type': 'text',
                'default': '© 2025-2026 QuantDinger. All rights reserved.',
                'description': 'Plain-text copyright line shown at the bottom of every page.'
            },
            {
                'key': 'BRAND_LOGO_LIGHT_URL',
                'label': 'Logo URL (Light theme)',
                'type': 'text',
                'required': False,
                'description': 'Public URL to a wide logo for the light theme. Recommended size 240x60 px (PNG / SVG / WebP, ~4:1 aspect ratio, transparent background). Leave empty to use the bundled default (src/assets/logo.png).'
            },
            {
                'key': 'BRAND_LOGO_DARK_URL',
                'label': 'Logo URL (Dark theme)',
                'type': 'text',
                'required': False,
                'description': 'Public URL to a wide logo for the dark theme. Recommended size 240x60 px (PNG / SVG / WebP, ~4:1 aspect ratio, transparent background). Leave empty to use the bundled logo_w.png.'
            },
            {
                'key': 'BRAND_LOGO_COLLAPSED_URL',
                'label': 'Logo URL (Collapsed sidebar)',
                'type': 'text',
                'required': False,
                'description': 'Public URL to a square / mark-only logo shown when the sidebar is collapsed. Recommended size 64x64 px (PNG / SVG, 1:1 aspect ratio).'
            },
            {
                'key': 'BRAND_FAVICON_URL',
                'label': 'Favicon URL',
                'type': 'text',
                'required': False,
                'description': 'Public URL to the browser tab icon. Recommended size 32x32 px (PNG or ICO).'
            },
        ]
    },

    'contact': {
        'title': 'Contact & Support',
        'icon': 'customer-service',
        'order': 0,
        'items': [
            {
                'key': 'BRAND_CONTACT_EMAIL',
                'label': 'Support Email',
                'type': 'text',
                'default': 'support@quantdinger.com',
                'description': 'Public support email shown in the sidebar footer (mailto:).'
            },
            {
                'key': 'BRAND_CONTACT_SUPPORT_URL',
                'label': 'Support / Help URL',
                'type': 'text',
                'default': 'https://t.me/quantdinger',
                'description': 'Link target for the "Support" footer item (Telegram group, ticket portal, etc.).'
            },
            {
                'key': 'BRAND_CONTACT_LIVE_CHAT_URL',
                'label': 'Live Chat URL',
                'type': 'text',
                'default': 'https://t.me/quantdinger',
                'description': 'Link target for the "Live Chat" footer item.'
            },
            {
                'key': 'BRAND_CONTACT_FEATURE_REQUEST_URL',
                'label': 'Feature Request URL',
                'type': 'text',
                'default': 'https://github.com/OpenByteInc/QuantDinger/issues',
                'description': 'Where to send users who want to file an issue or feature request.'
            },
        ]
    },

    'social': {
        'title': 'Social Accounts',
        'icon': 'team',
        'order': 0,
        'items': [
            {
                'key': 'BRAND_SOCIAL_GITHUB',
                'label': 'GitHub URL',
                'type': 'text',
                'required': False,
                'description': 'Leave empty to hide this icon in the sidebar footer.'
            },
            {
                'key': 'BRAND_SOCIAL_X',
                'label': 'X (Twitter) URL',
                'type': 'text',
                'required': False,
                'description': 'Leave empty to hide this icon in the sidebar footer.'
            },
            {
                'key': 'BRAND_SOCIAL_DISCORD',
                'label': 'Discord URL',
                'type': 'text',
                'required': False,
                'description': 'Leave empty to hide this icon in the sidebar footer.'
            },
            {
                'key': 'BRAND_SOCIAL_TELEGRAM',
                'label': 'Telegram URL',
                'type': 'text',
                'required': False,
                'description': 'Leave empty to hide this icon in the sidebar footer.'
            },
            {
                'key': 'BRAND_SOCIAL_YOUTUBE',
                'label': 'YouTube URL',
                'type': 'text',
                'required': False,
                'description': 'Leave empty to hide this icon in the sidebar footer.'
            },
        ]
    },

    'legal': {
        'title': 'Legal & Mobile App',
        'icon': 'safety-certificate',
        'order': 0,
        'items': [
            {
                'key': 'BRAND_LEGAL_USER_AGREEMENT_URL',
                'label': 'User Agreement URL',
                'type': 'text',
                'required': False,
                'description': 'External Terms of Service URL. Takes priority — when set, the "User Agreement" link opens in a new tab. Leave empty to use inline text or the built-in default copy.'
            },
            {
                'key': 'BRAND_LEGAL_USER_AGREEMENT_TEXT',
                'label': 'User Agreement (inline text)',
                'type': 'text',
                'required': False,
                'description': 'Inline Terms of Service text shown in the modal. Used only when the URL above is empty.'
            },
            {
                'key': 'BRAND_LEGAL_PRIVACY_POLICY_URL',
                'label': 'Privacy Policy URL',
                'type': 'text',
                'required': False,
                'description': 'External privacy policy URL. URL takes priority over inline text.'
            },
            {
                'key': 'BRAND_LEGAL_PRIVACY_POLICY_TEXT',
                'label': 'Privacy Policy (inline text)',
                'type': 'text',
                'required': False,
                'description': 'Inline privacy policy text shown in the modal. Used only when the URL above is empty.'
            },
            {
                'key': 'MOBILE_APP_LATEST_VERSION',
                'label': 'Mobile App Latest Version',
                'type': 'text',
                'required': False,
                'description': 'Semver-like version string for the in-app upgrade prompt. Leave empty to disable the prompt.'
            },
            {
                'key': 'MOBILE_APP_DOWNLOAD_URL',
                'label': 'Mobile App Download URL',
                'type': 'text',
                'required': False,
                'description': 'APK / install page URL surfaced when the mobile app reports an old version.'
            },
        ]
    },

    'auth': {
        'title': 'settings.group.auth',
        'icon': 'user',
        'order': 1,
        'items': [
            {
                'key': 'ADMIN_USER',
                'label': 'Admin Username',
                'type': 'text',
                'default': 'quantdinger',
                'description': 'Administrator login username'
            },
            {
                'key': 'ADMIN_PASSWORD',
                'label': 'Admin Password',
                'type': 'password',
                'default': '123456',
                'description': 'Administrator login password. MUST change in production'
            },
            {
                'key': 'ADMIN_EMAIL',
                'label': 'Admin Email',
                'type': 'text',
                'default': 'admin@example.com',
                'description': 'Administrator email for password reset and notifications'
            },
        ]
    },
}
