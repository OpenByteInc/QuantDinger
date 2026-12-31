"""Select public error messages from trusted application constants."""

STRATEGY_ERROR_CODES = frozenset({
    'strategyV2.deleteOpenPositions', 'strategyV2.deletePendingOrders', 'strategyV2.deleteStateChanged',
    'INLINE_STRATEGY_SECRETS_NOT_ALLOWED', 'change_is_not_pending', 'change_not_found',
    'runTools.accountInUse', 'runTools.rebindAccount',
    'invalid_change_status', 'strategy.invalidAssetType', 'strategy_source_not_found',
    'strategy_source_asset_type_mismatch', 'strategy_source_hidden',
    'strategyV2.backtestRequiredForAdaptedStrategy', 'strategyV2.codeRequired',
    'strategyV2.compileFailed', 'strategyV2.credentialRequired', 'strategyV2.cryptoCredentialRequired',
    'strategyV2.dataframeTruthAmbiguous', 'strategyV2.directionModeInvalid',
    'strategyV2.directionModeMismatch', 'strategyV2.directionModeRequired',
    'strategyV2.discoveryResultInvalid', 'strategyV2.discoverySnapshotMismatch',
    'strategyV2.equityProductUnsupported', 'strategyV2.equityRobotUnsupported',
    'strategyV2.functionAnnotationInvalid', 'strategyV2.functionDefaultMustBeLiteral',
    'strategyV2.handlerRequired', 'strategyV2.initializeParamsUnavailable',
    'strategyV2.initializeRequired', 'strategyV2.invalidEquityRiskLimit',
    'strategyV2.invalidExecutionMode', 'strategyV2.invalidInitialCapital', 'strategyV2.invalidStatus',
    'strategyV2.leverageCryptoSwapOnly', 'strategyV2.leverageExceedsStrategyLimit',
    'strategyV2.leverageNotAllowed', 'strategyV2.liveMarketUnsupported', 'strategyV2.liveTradingDisabled',
    'strategyV2.mixedMarketLiveUnsupported', 'strategyV2.mixedQuoteCurrencyLiveUnsupported',
    'strategyV2.nameRequired', 'strategyV2.runtimeConfigFieldUnsupported', 'strategyV2.runtimeConfigInvalid',
    'strategyV2.scheduleCallbackRequired', 'strategyV2.sourceNotFound', 'strategyV2.sourceVersionRequired',
    'strategyV2.stockCredentialRequired', 'strategyV2.stopBeforeDelete', 'strategyV2.strategyLimitExceeded',
    'strategyV2.strategyNotFound', 'strategyV2.tooManyFrequencies:8',
    'strategyV2.topLevelDecoratorNotAllowed', 'strategyV2.topLevelExecutableNotAllowed',
    'strategyV2.topLevelValueMustBeLiteral', 'strategyV2.tradingVenueDisabled',
    'strategyV2.universeRequired', 'strategyV2.unsupportedFields',
    'strategyV2.livePreflightFailed', 'strategyRuntime.leaseLost', 'strategyRuntime.startFailed',
})


DEPLOYMENT_ERROR_CODES = STRATEGY_ERROR_CODES | frozenset({
    'market.assetAmbiguous', 'market.assetNotFound', 'market.assetHasNoProducts',
    'strategyV2.instrumentVenueRequired', 'strategyV2.instrumentMarketTypeRequired',
    'strategyV2.instrumentUnavailableForAccount', 'strategyV2.instrumentResolutionAmbiguous',
    'strategyV2.universeNotFound', 'strategyV2.universeTooLarge', 'strategyV2.universeHistoryUnavailable',
    'strategyV2.gateStockTestnetUnsupported',
    'brokerAccounts.snapshotConnectionFailed', 'brokerAccounts.brokerAccountUnavailable',
    'brokerAccounts.credentialsRequired', 'brokerAccounts.noAuthorizedAccounts',
    'brokerAccounts.forthright.lotUnavailable', 'brokerAccounts.forthright.canonicalSymbolRequired',
    'brokerAccounts.forthright.unsupportedMarket', 'brokerAccounts.forthright.serviceUnavailable',
    'brokerAccounts.forthright.gatewayRequired', 'brokerAccounts.forthright.invalidAccountType',
    'brokerAccounts.forthright.invalidEnvironment', 'brokerAccounts.forthright.invalidPrivateKey',
    'brokerAccounts.forthright.secondAuthRequired', 'brokerAccounts.forthright.unlockRequired',
    'brokerAccounts.forthright.ipForbidden', 'brokerAccounts.forthright.queryDenied',
    'brokerAccounts.forthright.tradeDenied', 'brokerAccounts.forthright.quoteDenied',
    'brokerAccounts.forthright.passwordRejected', 'brokerAccounts.forthright.unlockLimited',
    'brokerAccounts.forthright.invalidSnapshot', 'brokerAccounts.forthright.smsRejected',
})


def public_error_message(error, allowed, fallback):
    message = str(error)
    return next((code for code in allowed if code == message), fallback)


def public_strategy_error(error, fallback='strategyV2.generationInvalid'):
    return public_error_message(error, STRATEGY_ERROR_CODES, fallback)


def public_deployment_error(error):
    return public_error_message(error, DEPLOYMENT_ERROR_CODES, 'strategyV2.saveFailed')
