"""Declarative operations settings exposed by the administrator API."""


SCHEMA = {
    'email': {
        'title': 'Email (SMTP)',
        'icon': 'mail',
        'order': 5,
        'items': [
            {
                'key': 'SMTP_HOST',
                'label': 'SMTP Server',
                'type': 'text',
                'required': False,
                'description': 'SMTP server hostname (e.g. smtp.gmail.com)'
            },
            {
                'key': 'SMTP_PORT',
                'label': 'SMTP Port',
                'type': 'number',
                'default': '587',
                'description': 'SMTP port (587 for TLS, 465 for SSL)'
            },
            {
                'key': 'SMTP_USER',
                'label': 'SMTP Username',
                'type': 'text',
                'required': False,
                'description': 'SMTP authentication username (usually email address)'
            },
            {
                'key': 'SMTP_PASSWORD',
                'label': 'SMTP Password',
                'type': 'password',
                'required': False,
                'description': 'SMTP authentication password or app-specific password'
            },
            {
                'key': 'SMTP_FROM',
                'label': 'Sender Address',
                'type': 'text',
                'required': False,
                'description': 'Email sender address (From header)'
            },
            {
                'key': 'SMTP_USE_TLS',
                'label': 'Use TLS',
                'type': 'boolean',
                'default': 'True',
                'description': 'Enable STARTTLS encryption (recommended for port 587)'
            },
            {
                'key': 'SMTP_USE_SSL',
                'label': 'Use SSL',
                'type': 'boolean',
                'default': 'False',
                'description': 'Enable SSL encryption (for port 465)'
            },
        ]
    },

    'sms': {
        'title': 'SMS (Twilio)',
        'icon': 'phone',
        'order': 6,
        'items': [
            {
                'key': 'TWILIO_ACCOUNT_SID',
                'label': 'Account SID',
                'type': 'password',
                'required': False,
                'link': 'https://console.twilio.com/',
                'link_text': 'settings.link.getApi',
                'description': 'Twilio Account SID from console dashboard'
            },
            {
                'key': 'TWILIO_AUTH_TOKEN',
                'label': 'Auth Token',
                'type': 'password',
                'required': False,
                'description': 'Twilio Auth Token from console dashboard'
            },
            {
                'key': 'TWILIO_FROM_NUMBER',
                'label': 'Sender Number',
                'type': 'text',
                'required': False,
                'description': 'Twilio phone number for sending SMS (e.g. +1234567890)'
            },
        ]
    },

    'agent': {
        'title': 'settings.group.agent',
        'icon': 'experiment',
        'order': 7,
        'items': [
            {
                'key': 'ENABLE_REFLECTION_WORKER',
                'label': 'Enable Auto Reflection',
                'type': 'boolean',
                'default': 'False',
                'description': 'Enable background worker for automatic trade reflection and calibration'
            },
            {
                'key': 'REFLECTION_WORKER_INTERVAL_SEC',
                'label': 'Reflection Interval (sec)',
                'type': 'number',
                'default': '86400',
                'description': 'Reflection worker run interval in seconds (86400 = 1 day)'
            },
            {
                'key': 'REFLECTION_MIN_AGE_DAYS',
                'label': 'Min Age for Validation (days)',
                'type': 'number',
                'default': '7',
                'description': 'Only validate analyses older than N days'
            },
            {
                'key': 'REFLECTION_VALIDATE_LIMIT',
                'label': 'Validation Batch Limit',
                'type': 'number',
                'default': '200',
                'description': 'Max records to validate per reflection cycle'
            },
            {
                'key': 'ENABLE_CONFIDENCE_CALIBRATION',
                'label': 'Enable Confidence Calibration',
                'type': 'boolean',
                'default': 'False',
                'description': 'Adjust confidence by historical accuracy in each bucket'
            },
            {
                'key': 'AI_CALIBRATION_MARKETS',
                'label': 'Calibration Markets',
                'type': 'text',
                'default': 'Crypto',
                'description': 'Comma-separated markets to run threshold calibration'
            },
            {
                'key': 'AI_CALIBRATION_LOOKBACK_DAYS',
                'label': 'Calibration Lookback (days)',
                'type': 'number',
                'default': '30',
                'description': 'Days of validated data for calibration'
            },
            {
                'key': 'AI_CALIBRATION_MIN_SAMPLES',
                'label': 'Calibration Min Samples',
                'type': 'number',
                'default': '80',
                'description': 'Minimum validated samples required for calibration'
            },
        ]
    },

    'network': {
        'title': 'Network & Proxy',
        'icon': 'global',
        'order': 8,
        'items': [
            {
                'key': 'PROXY_URL',
                'label': 'Proxy URL',
                'type': 'text',
                'required': False,
                'description': 'Proxy URL for market data, exchange and broker APIs. LLM provider calls are direct by default; use LLM Proxy URL only when an LLM provider must go through a proxy.'
            },
            {
                'key': 'LLM_PROXY_URL',
                'label': 'settings.field.LLM_PROXY_URL',
                'type': 'text',
                'default': '',
                'required': False,
                'description': 'settings.desc.LLM_PROXY_URL'
            },
            {
                'key': 'LLM_USE_SYSTEM_PROXY',
                'label': 'settings.field.LLM_USE_SYSTEM_PROXY',
                'type': 'boolean',
                'default': 'False',
                'description': 'settings.desc.LLM_USE_SYSTEM_PROXY'
            },
        ]
    },

    'security': {
        'title': 'Registration & OAuth',
        'icon': 'safety',
        'order': 10,
        'items': [
            {
                'key': 'MFA_ENABLED',
                'label': 'Enable Authenticator App MFA',
                'type': 'boolean',
                'default': 'False',
                'description': 'Allow users to opt in to authenticator-app two-step verification. This does not force all users to bind MFA.'
            },
            {
                'key': 'MFA_RISK_LOGIN_ONLY',
                'label': 'MFA Only for Risky Login',
                'type': 'boolean',
                'default': 'True',
                'description': 'When enabled, users who bound MFA are challenged only on new-location or new-device logins. Turn off to challenge every password login for MFA-enabled users.'
            },
            {
                'key': 'FRONTEND_URL',
                'label': 'Frontend URL',
                'type': 'text',
                'default': 'http://localhost:8080',
                'description': 'Frontend URL for OAuth redirects'
            },
            {
                'key': 'OAUTH_ALLOWED_REDIRECTS',
                'label': 'Extra OAuth Redirect Targets',
                'type': 'text',
                'required': False,
                'description': 'Comma-separated scheme+host (+ optional port) of additional frontends allowed as OAuth post-login redirect targets, e.g. https://m.quantdinger.com,https://app.quantdinger.com. FRONTEND_URL is always allowed implicitly.'
            },
            {
                'key': 'OAUTH_STATE_TTL_MINUTES',
                'label': 'OAuth State TTL (min)',
                'type': 'number',
                'default': '20',
                'description': 'OAuth CSRF state token lifetime in minutes. Clamped to [5,120].'
            },
            {
                'key': 'TURNSTILE_SITE_KEY',
                'label': 'Turnstile Site Key',
                'type': 'text',
                'required': False,
                'link': 'https://dash.cloudflare.com/?to=/:account/turnstile',
                'link_text': 'settings.link.getTurnstileKey',
                'description': 'Cloudflare Turnstile site key for CAPTCHA'
            },
            {
                'key': 'TURNSTILE_SECRET_KEY',
                'label': 'Turnstile Secret Key',
                'type': 'password',
                'required': False,
                'description': 'Cloudflare Turnstile secret key'
            },
            {
                'key': 'GOOGLE_CLIENT_ID',
                'label': 'Google OAuth Client ID',
                'type': 'text',
                'required': False,
                'link': 'https://console.cloud.google.com/apis/credentials',
                'link_text': 'settings.link.getGoogleCredentials',
                'description': 'Google OAuth Client ID for Google login'
            },
            {
                'key': 'GOOGLE_CLIENT_SECRET',
                'label': 'Google OAuth Secret',
                'type': 'password',
                'required': False,
                'description': 'Google OAuth Client Secret'
            },
            {
                'key': 'GOOGLE_REDIRECT_URI',
                'label': 'Google OAuth Redirect URI',
                'type': 'text',
                'required': False,
                'description': 'Must match the redirect URI registered in your Google Cloud Console. Typically <api-host>/api/auth/oauth/google/callback.'
            },
            {
                'key': 'GITHUB_CLIENT_ID',
                'label': 'GitHub OAuth Client ID',
                'type': 'text',
                'required': False,
                'link': 'https://github.com/settings/developers',
                'link_text': 'settings.link.getGithubCredentials',
                'description': 'GitHub OAuth Client ID for GitHub login'
            },
            {
                'key': 'GITHUB_CLIENT_SECRET',
                'label': 'GitHub OAuth Secret',
                'type': 'password',
                'required': False,
                'description': 'GitHub OAuth Client Secret'
            },
            {
                'key': 'GITHUB_REDIRECT_URI',
                'label': 'GitHub OAuth Redirect URI',
                'type': 'text',
                'required': False,
                'description': 'Must match the callback URL configured for your GitHub OAuth app. Typically <api-host>/api/auth/oauth/github/callback.'
            },

            # ===== Login / verification-code rate limiting (advanced) =====
            {
                'key': 'SECURITY_IP_MAX_ATTEMPTS',
                'label': 'IP Lockout: Max Attempts',
                'type': 'number',
                'default': '10',
                'description': 'How many failed login attempts from one IP before blocking. Advanced — tune only if you face credential-stuffing.'
            },
            {
                'key': 'SECURITY_IP_WINDOW_MINUTES',
                'label': 'IP Lockout: Window (min)',
                'type': 'number',
                'default': '5',
                'description': 'Time window used to count failed attempts from an IP.'
            },
            {
                'key': 'SECURITY_IP_BLOCK_MINUTES',
                'label': 'IP Lockout: Block (min)',
                'type': 'number',
                'default': '15',
                'description': 'How long to block an IP after the threshold is hit.'
            },
            {
                'key': 'SECURITY_ACCOUNT_MAX_ATTEMPTS',
                'label': 'Account Lockout: Max Attempts',
                'type': 'number',
                'default': '5',
                'description': 'How many failed logins for a single account before locking it.'
            },
            {
                'key': 'SECURITY_ACCOUNT_WINDOW_MINUTES',
                'label': 'Account Lockout: Window (min)',
                'type': 'number',
                'default': '60',
                'description': 'Time window for counting failed logins per account.'
            },
            {
                'key': 'SECURITY_ACCOUNT_BLOCK_MINUTES',
                'label': 'Account Lockout: Block (min)',
                'type': 'number',
                'default': '30',
                'description': 'How long an account stays locked after exceeding attempts.'
            },
            {
                'key': 'VERIFICATION_CODE_EXPIRE_MINUTES',
                'label': 'Verification Code Expiry (min)',
                'type': 'number',
                'default': '10',
                'description': 'How long an email / SMS verification code is valid.'
            },
            {
                'key': 'VERIFICATION_CODE_RATE_LIMIT',
                'label': 'Verification Code Rate Limit (sec)',
                'type': 'number',
                'default': '60',
                'description': 'Minimum seconds between two verification-code requests for the same target.'
            },
            {
                'key': 'VERIFICATION_CODE_IP_HOURLY_LIMIT',
                'label': 'settings.field.VERIFICATION_CODE_IP_HOURLY_LIMIT',
                'type': 'number',
                'default': '10',
                'description': 'settings.desc.VERIFICATION_CODE_IP_HOURLY_LIMIT'
            },
            {
                'key': 'VERIFICATION_CODE_MAX_ATTEMPTS',
                'label': 'Verification Code Max Attempts',
                'type': 'number',
                'default': '5',
                'description': 'Wrong verification-code attempts allowed before locking.'
            },
            {
                'key': 'VERIFICATION_CODE_LOCK_MINUTES',
                'label': 'Verification Code Lock (min)',
                'type': 'number',
                'default': '30',
                'description': 'How long to block code submissions after the attempt limit is hit.'
            },
            {
                'key': 'MFA_CHALLENGE_EXPIRE_MINUTES',
                'label': 'MFA Challenge Expiry (min)',
                'type': 'number',
                'default': '5',
                'description': 'How long a post-password MFA challenge is valid.'
            },
            {
                'key': 'MFA_MAX_ATTEMPTS',
                'label': 'MFA Max Attempts',
                'type': 'number',
                'default': '5',
                'description': 'Wrong authenticator-code attempts allowed before the login challenge must be restarted.'
            },
        ]
    },
}
