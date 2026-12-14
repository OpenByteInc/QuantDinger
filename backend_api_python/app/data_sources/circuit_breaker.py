# -*- coding: utf-8 -*-
"""Track failures and recovery probes for each data source.

Adapted from the circuit breaker in daily_stock_analysis.
"""

import time
import logging
from typing import Dict, Any, Optional
from enum import Enum

logger = logging.getLogger(__name__)


class CircuitState(Enum):
    """Availability of a single provider."""
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"  # Allow a limited number of recovery probes.


class CircuitBreaker:
    """Skip a provider after consecutive failures.

    After the cooldown, admit a limited number of probes. A successful probe
    closes the circuit. A failed probe starts a new cooldown.
    """
    
    def __init__(
        self,
        failure_threshold: int = 3,
        cooldown_seconds: float = 300.0,  # Cooldown in seconds.
        half_open_max_calls: int = 1
    ):
        self.failure_threshold = failure_threshold
        self.cooldown_seconds = cooldown_seconds
        self.half_open_max_calls = half_open_max_calls
        
        self._states: Dict[str, Dict[str, Any]] = {}
    
    def _get_state(self, source: str) -> Dict[str, Any]:
        """Return the current state, initializing it on first use."""
        if source not in self._states:
            self._states[source] = {
                'state': CircuitState.CLOSED,
                'failures': 0,
                'last_failure_time': 0.0,
                'half_open_calls': 0,
                'last_error': None
            }
        return self._states[source]
    
    def is_available(self, source: str) -> bool:
        """Return whether a request to this source may proceed."""
        state = self._get_state(source)
        current_time = time.time()
        
        if state['state'] == CircuitState.CLOSED:
            return True
        
        if state['state'] == CircuitState.OPEN:
            time_since_failure = current_time - state['last_failure_time']
            if time_since_failure >= self.cooldown_seconds:
                state['state'] = CircuitState.HALF_OPEN
                state['half_open_calls'] = 0
                logger.info("Circuit for %s is half-open after cooldown", source)
                return True
            else:
                remaining = self.cooldown_seconds - time_since_failure
                logger.debug("Circuit for %s is open for another %.0fs", source, remaining)
                return False
        
        if state['state'] == CircuitState.HALF_OPEN:
            if state['half_open_calls'] < self.half_open_max_calls:
                return True
            return False
        
        return True
    
    def record_success(self, source: str) -> None:
        """Clear the failure count and close the circuit."""
        state = self._get_state(source)
        
        if state['state'] == CircuitState.HALF_OPEN:
            logger.info("Probe succeeded for %s, closing circuit", source)
        
        state['state'] = CircuitState.CLOSED
        state['failures'] = 0
        state['half_open_calls'] = 0
        state['last_error'] = None
    
    def record_failure(self, source: str, error: Optional[str] = None) -> None:
        """Count the failure and open the circuit when the threshold is reached."""
        state = self._get_state(source)
        current_time = time.time()
        
        state['failures'] += 1
        state['last_failure_time'] = current_time
        state['last_error'] = error
        
        if state['state'] == CircuitState.HALF_OPEN:
            state['state'] = CircuitState.OPEN
            state['half_open_calls'] = 0
            logger.warning("Probe failed for %s, reopening circuit for %ss", source, self.cooldown_seconds)
        elif state['failures'] >= self.failure_threshold:
            state['state'] = CircuitState.OPEN
            logger.warning("Opening circuit for %s after %s failures for %ss",
                           source, state["failures"], self.cooldown_seconds)
            if error:
                logger.warning("Last failure for %s: %s", source, error)
    
    def get_status(self) -> Dict[str, Dict[str, Any]]:
        """Return a status snapshot for every known source."""
        return {
            source: {
                'state': info['state'].value,
                'failures': info['failures'],
                'last_error': info['last_error']
            }
            for source, info in self._states.items()
        }
    
    def reset(self, source: Optional[str] = None) -> None:
        """Reset one source or all sources when no name is supplied."""
        if source:
            if source in self._states:
                del self._states[source]
                logger.info("Reset circuit for %s", source)
        else:
            self._states.clear()
            logger.info("Reset circuits for all data sources")


# ============================================
# ============================================

_realtime_circuit_breaker = CircuitBreaker(
    failure_threshold=2,
    cooldown_seconds=180.0,
    half_open_max_calls=1
)


def get_realtime_circuit_breaker() -> CircuitBreaker:
    """Return the shared circuit breaker for real-time quotes."""
    return _realtime_circuit_breaker
