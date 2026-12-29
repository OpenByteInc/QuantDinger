"""Durable strategy command processor and runtime lease owner."""

from __future__ import annotations

import os
import socket
import threading
import time
import uuid

from typing import Any

from app.services.strategy_command_repository import StrategyCommand, StrategyCommandRepository
from app.services.strategy_runtime.cooldown import exchange_cooldown_seconds
from app.services.strategy_v2.contract import StrategyV2ContractError
from app.utils.logger import get_logger
from app.utils.strategy_runtime_logs import append_strategy_log
from app.workers.lease_heartbeat import LeaseHeartbeat


logger = get_logger(__name__)


def build_worker_id() -> str:
    configured = os.getenv("QD_WORKER_ID", "").strip()
    if configured:
        return configured
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


class TradingWorker:
    def __init__(self, executor, repository: StrategyCommandRepository | None = None) -> None:
        self.executor = executor
        self.repository = repository or StrategyCommandRepository()
        self.worker_id = build_worker_id()
        self.command_lease_seconds = max(10, int(os.getenv("STRATEGY_COMMAND_LEASE_SEC", "30")))
        self.strategy_lease_seconds = max(10, int(os.getenv("STRATEGY_RUNTIME_LEASE_SEC", "30")))
        self.poll_seconds = max(0.1, float(os.getenv("STRATEGY_COMMAND_WORKER_POLL_SEC", "0.5")))
        self.max_attempts = max(1, int(os.getenv("STRATEGY_COMMAND_MAX_ATTEMPTS", "3")))
        self.startup_timeout_seconds = max(
            60.0, float(os.getenv("STRATEGY_RUNTIME_STARTUP_TIMEOUT_SECONDS", "900")),
        )
        self.restore_max_attempts = max(
            1,
            int(os.getenv("STRATEGY_RESTORE_MAX_ATTEMPTS", "5")),
        )
        self.restore_retry_backoff_seconds = max(
            0.0,
            float(os.getenv("STRATEGY_RESTORE_RETRY_BACKOFF_SEC", "5")),
        )
        self._restore_failure_counts: dict[int, int] = {}
        self._restore_retry_after: dict[int, float] = {}
        self._restore_epochs: dict[int, int] = {}
        self._pending_local_starts: dict[int, Any] = {}
        self._stop = threading.Event()
        self._last_heartbeat = 0.0
        self._global_lease_key = "trading-global-services"
        self._global_services_leader = False
        self._last_global_lease_check = 0.0
        self._last_restore_check = 0.0
        self._lease_losses = []
        self._distributed_strategy_ids: set[int] = set()
        self._distributed_runtime_epochs: dict[int, int] = {}
        self._remote_strategy_ids: set[int] = set()
        from app.services.grid.actor import GridActorMailbox

        self._grid_actor_mailbox = GridActorMailbox()
        self.distributed_bar_evaluation = str(
            os.getenv("STRATEGY_DISTRIBUTED_BAR_ENABLED", "true")
        ).strip().lower() in {"1", "true", "yes", "on"}
        self._lease_heartbeat = LeaseHeartbeat(self.worker_id, self.strategy_lease_seconds, self._lease_lost)
        self.executor.runtime_guard = self._lease_heartbeat.strategy_valid

    def run_forever(self) -> None:
        logger.info("Trading worker started: %s", self.worker_id)
        self._lease_heartbeat.start()
        try:
            self._ensure_global_services()
            self._heartbeat()
            self._restore_if_due(force=True)
            self._start_local_grid_poller()
            while not self._stop.is_set():
                self._heartbeat()
                self._ensure_global_services()
                self._renew_runtime_leases()
                self._restore_if_due()
                self._drain_grid_actor_events()
                if self._stop.is_set():
                    break
                command = self._claim_next_command()
                if command is None:
                    self._stop.wait(self.poll_seconds)
                    continue
                self._execute(command)
        finally:
            from app.startup import stop_trading_support_services
            from app.services.grid.poller import get_grid_fill_poller

            try:
                self._renew_runtime_leases()
                get_grid_fill_poller().stop()
                if self._global_services_leader:
                    stop_trading_support_services()
                self._shutdown_local_runtimes()
                close_executor = getattr(self.executor, "close", None)
                if callable(close_executor):
                    close_executor()
                if self._global_services_leader:
                    self._lease_heartbeat.forget_global()
                    self.repository.release_process_lease(lease_key=self._global_lease_key, owner_id=self.worker_id)
            finally:
                self._lease_heartbeat.close()
            self.repository.mark_worker_stopped(self.worker_id)
            logger.info("Trading worker stopped: %s", self.worker_id)

    def stop(self) -> None:
        self._stop.set()

    def _claim_next_command(self) -> StrategyCommand | None:
        try:
            return self.repository.claim_next(
                owner_id=self.worker_id,
                lease_seconds=self.command_lease_seconds,
                max_attempts=self.max_attempts,
            )
        except Exception:
            logger.warning(
                "Strategy command polling failed; retrying after backoff",
                exc_info=True,
            )
            return None

    def _lease_lost(self, kind, strategy_id):
        logger.error("Trading %s lease lost: strategy=%s owner=%s", kind, strategy_id, self.worker_id)
        if kind == "strategy":
            self._lease_losses.append(strategy_id)
        elif kind in {"global", "command"}:
            self._stop.set()

    def _clear_restore_retry_state(self, strategy_id: int) -> None:
        sid = int(strategy_id)
        self._restore_epochs.pop(sid, None)
        self._restore_failure_counts.pop(sid, None)
        self._restore_retry_after.pop(sid, None)
        self._pending_local_starts.pop(sid, None)

    def _restore_backoff_seconds(self, failures: int) -> float:
        if self.restore_retry_backoff_seconds <= 0:
            return 0.0
        return min(300.0, self.restore_retry_backoff_seconds * (2 ** max(0, int(failures) - 1)))

    def _local_runtime_handle(self, strategy_id: int) -> Any:
        sid = int(strategy_id)
        lock = getattr(self.executor, "lock", None)
        running = getattr(self.executor, "running_strategies", {})
        if lock is None:
            return running.get(sid)
        with lock:
            discard_dead = getattr(self.executor, "_discard_dead_runtimes", None)
            if callable(discard_dead):
                discard_dead()
            return running.get(sid)

    def _pop_last_started_handle(self, strategy_id: int) -> Any:
        sid = int(strategy_id)
        handles = getattr(self.executor, "_last_started_handles", None)
        if not isinstance(handles, dict):
            return None
        lock = getattr(self.executor, "lock", None)
        if lock is None:
            return handles.pop(sid, None)
        with lock:
            return handles.pop(sid, None)

    @staticmethod
    def _runtime_handle_ready(handle: Any) -> bool | None:
        has_been_ready = getattr(handle, "has_been_ready", None)
        if callable(has_been_ready) and has_been_ready():
            return True
        is_ready = getattr(handle, "is_ready", None)
        if callable(is_ready):
            return bool(is_ready())
        return None

    def _pop_local_exit_reason(self, strategy_id: int) -> str:
        reasons = getattr(self.executor, "_last_exit_reason", None)
        if not isinstance(reasons, dict):
            return ""
        lock = getattr(self.executor, "lock", None)
        if lock is None:
            return str(reasons.pop(int(strategy_id), "") or "")
        with lock:
            return str(reasons.pop(int(strategy_id), "") or "")

    def _release_exited_local_lease(self, strategy_id: int) -> bool:
        sid = int(strategy_id)
        if sid not in self._lease_heartbeat.strategy_ids():
            return False
        try:
            self.repository.release_strategy_lease(
                strategy_id=sid,
                owner_id=self.worker_id,
            )
        except Exception:
            logger.warning("Exited runtime lease cleanup will retry: strategy=%s", sid, exc_info=True)
            return False
        self._lease_heartbeat.forget_strategy(sid)
        clear_token = getattr(self.executor, "clear_runtime_fencing_token", None)
        if callable(clear_token):
            clear_token(sid)
        return True

    def _record_restore_failure(
        self,
        strategy_id: int,
        reason: Exception | str,
        *,
        apply_backoff: bool,
        failed_at: float | None = None,
        exc_info: bool = False,
    ) -> bool:
        from app.services.strategy_lifecycle import maybe_auto_stop_on_exchange_error

        sid = int(strategy_id)
        if exchange_cooldown_seconds(reason):
            self._clear_restore_retry_state(sid)
            return False
        reason_text = str(reason)
        failures = self._restore_failure_counts.get(sid, 0) + 1
        self._restore_failure_counts[sid] = failures
        stopped = maybe_auto_stop_on_exchange_error(
            sid,
            reason_text,
            source="strategy_restore",
            expected_epoch=self._restore_epochs[sid],
            consecutive_failures=failures,
            consecutive_threshold=self.restore_max_attempts,
        )
        if stopped:
            self._clear_restore_retry_state(sid)
            logger.error(
                "Strategy restore stopped after failure: strategy=%s attempts=%s reason=%s",
                sid,
                failures,
                reason_text,
                exc_info=exc_info,
            )
            return True
        backoff = self._restore_backoff_seconds(failures) if apply_backoff else 0.0
        if backoff > 0:
            now = time.monotonic()
            base_time = (
                failed_at
                if isinstance(failed_at, (int, float)) and 0.0 <= now - failed_at <= 3600.0
                else now
            )
            self._restore_retry_after[sid] = base_time + backoff
        logger.warning(
            "Strategy restore will retry: strategy=%s attempt=%s/%s reason=%s",
            sid,
            failures,
            self.restore_max_attempts,
            reason_text,
            exc_info=exc_info,
        )
        return False

    def _reconcile_pending_local_starts(self) -> set[int]:
        stopped_now: set[int] = set()
        for sid, handle in list(self._pending_local_starts.items()):
            current = self._local_runtime_handle(sid)
            if self._runtime_handle_ready(handle) or (current is not None and current is not handle):
                self._clear_restore_retry_state(sid)
                continue
            if current is handle:
                continue
            self._pending_local_starts.pop(sid, None)
            self._release_exited_local_lease(sid)
            if self._has_active_strategy_lease(sid):
                self._clear_restore_retry_state(sid)
                continue
            reason = self._pop_local_exit_reason(sid) or "strategyRuntime.startFailed"
            if self._record_restore_failure(
                sid,
                reason,
                apply_backoff=True,
                failed_at=getattr(handle, "finished_at", None),
            ):
                stopped_now.add(sid)
        return stopped_now

    def restore_desired_strategies(self) -> None:
        from app.services.strategy import StrategyService

        rows = StrategyService().get_running_strategies_with_type()
        desired_epochs = {
            int(row["id"]): int(row.get("desired_runtime_epoch") or 1)
            for row in (rows or [])
            if int(row.get("id") or 0) > 0
        }
        for sid, epoch in list(self._restore_epochs.items()):
            if desired_epochs.get(sid) != epoch:
                self._clear_restore_retry_state(sid)
        stopped_now = self._reconcile_pending_local_starts()
        restored = 0
        for row in rows or []:
            if self._stop.is_set():
                break
            strategy_id = int(row["id"])
            if strategy_id in stopped_now:
                continue
            if (
                strategy_id in self._distributed_strategy_ids
                or strategy_id in self._local_strategy_ids()
            ):
                continue
            if time.monotonic() < self._restore_retry_after.get(strategy_id, 0.0):
                continue
            if strategy_id in self._remote_strategy_ids:
                if self._has_active_strategy_lease(strategy_id):
                    continue
                self._remote_strategy_ids.discard(strategy_id)
            if (
                self._has_active_strategy_lease(strategy_id)
                and not self._global_services_leader
            ):
                continue
            self._restore_epochs[strategy_id] = desired_epochs[strategy_id]
            try:
                if self.repository.has_pending_stop(strategy_id):
                    continue
                result = self._start(strategy_id, wait_ready=False)
                owner = result.get("runtime_owner")
                if owner == "trading-worker-pool":
                    self._remote_strategy_ids.add(strategy_id)
                    self._clear_restore_retry_state(strategy_id)
                elif owner == "strategy-evaluator-group" or result.get("status") == "skipped":
                    self._clear_restore_retry_state(strategy_id)
                elif (
                    result.get("status") == "starting"
                    and float(result.get("retry_after_seconds") or 0) > 0
                ):
                    pass
                else:
                    handle = self._pop_last_started_handle(strategy_id) or self._local_runtime_handle(strategy_id)
                    if handle is not None:
                        if self._runtime_handle_ready(handle) is False:
                            self._pending_local_starts[strategy_id] = handle
                        else:
                            self._clear_restore_retry_state(strategy_id)
                    else:
                        reason = self._pop_local_exit_reason(strategy_id)
                        if reason:
                            self._release_exited_local_lease(strategy_id)
                            self._record_restore_failure(strategy_id, reason, apply_backoff=True)
                        else:
                            self._clear_restore_retry_state(strategy_id)
                restored += int(result.get("status") == "running")
            except Exception as exc:
                # Retry transient recovery failures, but stop deterministic or
                # repeatedly failing strategies so recovery cannot loop forever.
                is_compile_timeout = (
                    isinstance(exc, StrategyV2ContractError)
                    and "timed out" in str(exc).lower()
                )
                self._record_restore_failure(
                    strategy_id,
                    exc,
                    apply_backoff=is_compile_timeout,
                    exc_info=True,
                )
        if restored:
            logger.info("Trading runtime restore completed: %s/%s", restored, len(rows or []))

    def _restore_if_due(self, *, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last_restore_check < max(5.0, self.strategy_lease_seconds / 2):
            return
        self._last_restore_check = now
        try:
            self.restore_desired_strategies()
        except Exception:
            logger.warning("Desired strategy recovery check failed; retrying later", exc_info=True)

    def _execute(self, command: StrategyCommand) -> None:
        self._lease_heartbeat.watch_command(command.id, self.command_lease_seconds)
        try:
            expected_epoch = int(command.payload.get("runtime_epoch") or command.payload.get("requested_runtime_epoch") or 0)
            if expected_epoch:
                request = self.repository.runtime_request(command.strategy_id)
                if int(request.get("desired_runtime_epoch") or 0) != expected_epoch:
                    if self._lease_heartbeat.command_valid(command.id):
                        self.repository.complete(command.id, result={"status": "skipped", "reason": "desired_state_changed"})
                    return
            if command.command_type == "start":
                result = self._start(command.strategy_id)
            elif command.command_type == "stop":
                if "delete_snapshot" in command.payload:
                    from app.services.strategy import StrategyDeleteBlocked, StrategyService

                    try:
                        StrategyService().verify_deletion_close(
                            command.strategy_id, command.user_id, command.payload["delete_snapshot"],
                            executing_command=command.id,
                        )
                    except StrategyDeleteBlocked as exc:
                        if self._lease_heartbeat.command_valid(command.id):
                            self.repository.complete(command.id, result={
                                "status": "skipped", "success": False, "close_errors": [str(exc)],
                            })
                        return
                if command.payload.get("auto_stop"):
                    from app.services.strategy_lifecycle import complete_order_failure_stop

                    result = complete_order_failure_stop(command, self._stop_strategy)
                else:
                    result = self._stop_strategy(
                        command.strategy_id,
                        close_positions=bool(command.payload.get("close_positions")),
                    )
            elif command.command_type == "restart":
                expected_epoch = self.repository.begin_restart(command)
                if not command.payload.get("runtime_epoch") or command.strategy_id in self._local_strategy_ids():
                    self._stop_strategy(command.strategy_id, persist_status=False)
                result = self._start(command.strategy_id)
            elif command.payload.get('grid_order_audit'):
                from app.services.grid.audit_worker import run_grid_order_audit

                result = run_grid_order_audit(command.strategy_id, user_id=command.user_id,
                    command_valid=lambda: self._lease_heartbeat.command_valid(command.id))
            else:
                result = self._reconcile(command.strategy_id)
            if self._lease_heartbeat.command_valid(command.id):
                if result.get("status") == "starting":
                    recovery_deadline = float(result.get("startup_retry_at") or (command.result or {}).get("startup_retry_at") or 0)
                    result["startup_retry_at"] = recovery_deadline
                    cooldown_wait = float(result.get("retry_after_seconds") or 0) > 0
                    deadline_expired = command.elapsed_seconds >= self.startup_timeout_seconds and (
                        not recovery_deadline or time.time() >= recovery_deadline + self.startup_timeout_seconds
                    )
                    if not cooldown_wait and deadline_expired:
                        ready = False
                        if command.strategy_id in self._local_strategy_ids():
                            ready, _hint = self.executor.wait_strategy_running(command.strategy_id, timeout=0.5)
                        if not ready:
                            raise RuntimeError("strategyRuntime.startFailed")
                        result = {**result, "status": "running"}
                if result.get("status") == "starting":
                    # A deferred command is no longer renewable as processing.
                    self._lease_heartbeat.forget_command()
                    self.repository.defer_start(
                        command.id, owner_id=self.worker_id, result=result,
                    )
                    return
                self._lease_heartbeat.forget_command()
                self.repository.complete(command.id, result=result)
        except Exception as exc:
            if not self._lease_heartbeat.command_valid(command.id):
                logger.warning("Command completion could not be recorded: %s", command.id, exc_info=True)
                return
            self._lease_heartbeat.forget_command()
            if command.command_type in {"start", "restart"} and exchange_cooldown_seconds(exc):
                seconds = exchange_cooldown_seconds(exc)
                self.repository.defer_start(command.id, owner_id=self.worker_id, result={
                    "status": "starting", "reason": "marketData.rate_limited",
                    "runtime_epoch": expected_epoch, "retry_after_seconds": seconds,
                    "startup_retry_at": time.time() + seconds,
                })
                return
            append_strategy_log(command.strategy_id, "error", str(exc))
            logger.error(
                "Strategy command failed: command=%s strategy=%s type=%s",
                command.id,
                command.strategy_id,
                command.command_type,
                exc_info=True,
            )
            if command.attempts < self.max_attempts:
                delay = min(60, 2 ** max(0, command.attempts - 1))
                self.repository.fail(command.id, str(exc), retry_delay_seconds=delay)
            else:
                self.repository.fail(command.id, str(exc))
                if command.command_type in {"start", "restart"}:
                    from app.services.trading_executor import TradingExecutor

                    failed_epoch = expected_epoch or int((command.result or {}).get("runtime_epoch") or 0)
                    TradingExecutor._mark_stopped(command.strategy_id, expected_epoch=failed_epoch or None)
                    self._cleanup_failed_start(command.strategy_id, failed_epoch)
        finally:
            self._lease_heartbeat.forget_command()

    def _cleanup_failed_start(self, strategy_id: int, expected_epoch: int) -> None:
        if expected_epoch:
            request = self.repository.runtime_request(strategy_id)
            if int(request.get("desired_runtime_epoch") or 0) != expected_epoch:
                return
        local = strategy_id in self._local_strategy_ids()
        if not local and strategy_id not in self._lease_heartbeat.strategy_ids():
            return
        # Fence execution immediately, including a loader still inside blocking I/O.
        # Do not revoke another owner's lease or cancel broker-side protection.
        self._lease_heartbeat.forget_strategy(strategy_id)
        stopped = not local or self.executor.stop_strategy(
            strategy_id, persist_status=False, cancel_orders=False,
        )
        if stopped:
            self.repository.release_strategy_lease(strategy_id=strategy_id, owner_id=self.worker_id)
            clear_token = getattr(self.executor, "clear_runtime_fencing_token", None)
            if callable(clear_token):
                clear_token(strategy_id)
        else:
            logger.error("Failed startup runtime fenced; awaiting local exit: strategy=%s", strategy_id)

    def _start(self, strategy_id: int, *, wait_ready: bool = True) -> dict:
        from app.services.strategy import StrategyService

        strategy = StrategyService().get_strategy(strategy_id)
        if not strategy or str(strategy.get("status") or "").lower() != "running":
            return {"strategy_id": strategy_id, "status": "skipped", "reason": "desired_state_changed"}
        epoch = int(strategy.get("desired_runtime_epoch") or 1)
        if not wait_ready and self._restore_epochs.get(strategy_id, epoch) != epoch:
            return {"strategy_id": strategy_id, "status": "skipped", "reason": "desired_state_changed"}
        request = self.repository.runtime_request(strategy_id)
        retry_at = float(request.get("startup_retry_at") or 0)
        if float(request.get("retry_after_seconds") or 0) > 0:
            return {
                "strategy_id": strategy_id, "status": "starting",
                "reason": request.get("startup_reason") or "marketData.rate_limited",
                "runtime_epoch": int(strategy.get("desired_runtime_epoch") or 1),
                "retry_after_seconds": float(request["retry_after_seconds"]), "startup_retry_at": retry_at,
            }
        if self.distributed_bar_evaluation:
            from app.services.strategy_event_subscriptions import (
                StrategyEventSubscriptionPlanner,
            )

            registered = self._distributed_runtime_epochs.get(strategy_id) == epoch
            streams = set() if registered else StrategyEventSubscriptionPlanner().register(strategy_id)
            if streams or registered:
                if self._global_services_leader:
                    register_streams = getattr(self.executor, "register_market_streams", None)
                    if streams and callable(register_streams):
                        register_streams(strategy_id, streams)
                self._distributed_strategy_ids.add(strategy_id)
                self._distributed_runtime_epochs[strategy_id] = epoch
                request = self.repository.runtime_request(strategy_id)
                return {
                    "strategy_id": strategy_id,
                    "runtime_owner": "strategy-evaluator-group",
                    "status": "running" if request.get("ready") else "starting",
                    "runtime_epoch": int(strategy.get("desired_runtime_epoch") or 1),
                    "startup_retry_at": float(request.get("startup_retry_at") or 0),
                    "trigger": "distributed_bar",
                }
        if strategy_id in self._local_strategy_ids():
            ready, _hint = self.executor.wait_strategy_running(strategy_id, timeout=0.5)
            return {"strategy_id": strategy_id, "runtime_owner": self.worker_id,
                    "status": "running" if ready else "starting", "startup_retry_at": retry_at}
        if not self._acquire_runtime(strategy_id):
            if self._has_active_strategy_lease(strategy_id):
                return {
                    "strategy_id": strategy_id,
                    "runtime_owner": "trading-worker-pool",
                    "status": "running",
                }
            raise RuntimeError("Strategy runtime lease is owned by another trading worker.")
        if wait_ready:
            # A deferred command can replace a failed restore between two scans.
            self._clear_restore_retry_state(strategy_id)
        if not self.executor.start_strategy(strategy_id):
            self._lease_heartbeat.forget_strategy(strategy_id)
            self.repository.release_strategy_lease(strategy_id=strategy_id, owner_id=self.worker_id)
            clear_fencing_token = getattr(self.executor, "clear_runtime_fencing_token", None)
            if callable(clear_fencing_token):
                clear_fencing_token(strategy_id)
            detail = getattr(self.executor, "_last_start_failure", "") or "Executor rejected the strategy."
            raise RuntimeError(detail)
        if not wait_ready:
            return {
                "strategy_id": strategy_id,
                "runtime_owner": self.worker_id,
                "status": "running",
            }
        self._pop_last_started_handle(strategy_id)
        alive, hint = self.executor.wait_strategy_running(strategy_id, timeout=3.0)
        if not alive:
            if strategy_id in self._local_strategy_ids():
                return {"strategy_id": strategy_id, "runtime_owner": self.worker_id, "status": "starting", "startup_retry_at": retry_at}
            if not exchange_cooldown_seconds(hint):
                append_strategy_log(strategy_id, "error", "strategyRuntime.startFailed")
            stopped = self.executor.stop_strategy(strategy_id, persist_status=False, cancel_orders=False)
            if stopped:
                self._lease_heartbeat.forget_strategy(strategy_id)
                self.repository.release_strategy_lease(strategy_id=strategy_id, owner_id=self.worker_id)
            raise RuntimeError(hint or "Strategy exited during startup.")
        if not self._lease_heartbeat.strategy_valid(strategy_id):
            raise RuntimeError("strategyRuntime.leaseLost")
        return {"strategy_id": strategy_id, "runtime_owner": self.worker_id, "status": "running"}

    def _has_active_strategy_lease(self, strategy_id: int) -> bool:
        check = getattr(self.repository, "has_active_strategy_lease", None)
        return bool(callable(check) and check(int(strategy_id)))

    def _stop_strategy(
        self,
        strategy_id: int,
        *,
        close_positions: bool = False,
        persist_status: bool = True,
    ) -> dict:
        self._clear_restore_retry_state(strategy_id)
        append_strategy_log(strategy_id, "info", "strategyRuntime.stopCommand")
        if self.distributed_bar_evaluation:
            from app.services.strategy_event_subscriptions import (
                StrategyEventSubscriptionRepository,
            )

            StrategyEventSubscriptionRepository().remove_strategy(strategy_id)
            unregister_streams = getattr(self.executor, "unregister_market_streams", None)
            if callable(unregister_streams):
                unregister_streams(strategy_id)
            self._distributed_strategy_ids.discard(strategy_id)
            self._distributed_runtime_epochs.pop(strategy_id, None)
            self._remote_strategy_ids.discard(strategy_id)
        if close_positions:
            result = self.executor.stop_strategy_with_policy(
                strategy_id,
                close_positions=True,
            )
            if not bool(result.get("success")):
                raise RuntimeError(
                    str(result.get("message") or "Executor failed to stop the local strategy runtime.")
                )
            self._lease_heartbeat.forget_strategy(strategy_id)
            self.repository.release_strategy_lease(
                strategy_id=strategy_id,
                owner_id=self.worker_id,
            )
            self.repository.revoke_strategy_lease(strategy_id=strategy_id)
            return result
        if not self.executor.stop_strategy(strategy_id, persist_status=persist_status):
            raise RuntimeError("Executor failed to stop the local strategy runtime.")
        self._lease_heartbeat.forget_strategy(strategy_id)
        self.repository.release_strategy_lease(strategy_id=strategy_id, owner_id=self.worker_id)
        self.repository.revoke_strategy_lease(strategy_id=strategy_id)
        return {"strategy_id": strategy_id, "status": "stopped"}

    def _reconcile(self, strategy_id: int) -> dict:
        running = self._local_strategy_ids()
        return {
            "strategy_id": strategy_id,
            "runtime_owner": self.worker_id if strategy_id in running else "",
            "running": strategy_id in running,
        }

    def _acquire_runtime(self, strategy_id: int) -> bool:
        token = self.repository.acquire_strategy_lease(
            strategy_id=strategy_id,
            owner_id=self.worker_id,
            lease_seconds=self.strategy_lease_seconds,
        )
        if token is not None:
            set_fencing_token = getattr(self.executor, "set_runtime_fencing_token", None)
            if callable(set_fencing_token):
                set_fencing_token(strategy_id, token)
            self._lease_heartbeat.watch_strategy(strategy_id)
        return token is not None

    def _request_handoff(self, strategy_id: int) -> None:
        request = getattr(self.executor, "request_runtime_handoff", None)
        if callable(request):
            try:
                request(strategy_id)
            except Exception:
                logger.exception("Runtime wake failed during handoff: strategy=%s", strategy_id)

    def _renew_runtime_leases(self) -> None:
        # Clear pending startup tracking once a local runtime reaches readiness.
        for sid, handle in list(self._pending_local_starts.items()):
            if self._runtime_handle_ready(handle) is True:
                self._clear_restore_retry_state(sid)
        # The heartbeat runs independently of runtime tasks. A natural exit or
        # a timed-out stop must not keep a dead runtime's lease alive forever.
        local_ids = set(self._local_strategy_ids())
        for strategy_id in set(self._lease_heartbeat.strategy_ids()) - local_ids:
            try:
                self.repository.release_strategy_lease(
                    strategy_id=strategy_id, owner_id=self.worker_id,
                )
            except Exception:
                logger.warning("Exited runtime lease cleanup will retry: strategy=%s", strategy_id, exc_info=True)
                continue
            self._lease_heartbeat.forget_strategy(strategy_id)
            self.executor.clear_runtime_fencing_token(strategy_id)
            logger.info("Released exited runtime lease: strategy=%s owner=%s", strategy_id, self.worker_id)
        while self._lease_losses:
            strategy_id = self._lease_losses.pop(0)
            if strategy_id in local_ids and not self._lease_heartbeat.strategy_valid(strategy_id):
                self._request_handoff(strategy_id)
            append_strategy_log(strategy_id, "error", "strategyRuntime.leaseLost")

    def _start_local_grid_poller(self) -> None:
        try:
            from app.services.grid.poller import get_grid_fill_poller

            get_grid_fill_poller().start()
        except Exception:
            logger.warning("Local grid fill poller failed to start", exc_info=True)

    def _drain_grid_actor_events(self) -> None:
        strategy_ids = self._local_strategy_ids()
        if not strategy_ids:
            return
        try:
            completed = self._grid_actor_mailbox.drain_owned(
                owner_id=self.worker_id,
                strategy_ids=strategy_ids,
                limit=max(1, int(os.getenv("GRID_ACTOR_BATCH_SIZE", "100"))),
            )
            if completed:
                logger.debug(
                    "Grid actor events completed: owner=%s count=%s",
                    self.worker_id,
                    completed,
                )
        except Exception:
            logger.warning("Grid actor mailbox polling failed", exc_info=True)

    def _local_strategy_ids(self) -> list[int]:
        lock = getattr(self.executor, "lock", None)
        running = getattr(self.executor, "running_strategies", {})
        if lock is None:
            return [int(value) for value in running]
        with lock:
            discard_dead = getattr(self.executor, "_discard_dead_runtimes", None)
            if callable(discard_dead):
                discard_dead()
            return [int(value) for value in running]

    def _heartbeat(self) -> None:
        now = time.monotonic()
        if now - self._last_heartbeat < 10:
            return
        self._last_heartbeat = now
        try:
            self.repository.fail_exhausted_commands(self.max_attempts)
            capacity_snapshot = getattr(self.executor, "runtime_capacity_snapshot", None)
            metadata = (
                capacity_snapshot()
                if callable(capacity_snapshot)
                else {"running_strategies": len(self._local_strategy_ids())}
            )
            metadata.update(self._grid_actor_mailbox.snapshot())
            self.repository.record_worker_heartbeat(
                worker_id=self.worker_id,
                role="trading",
                metadata=metadata,
            )
        except Exception:
            logger.warning("Trading worker heartbeat failed", exc_info=True)

    def _shutdown_local_runtimes(self) -> None:
        local_strategy_ids = set(self._local_strategy_ids())
        watched_strategy_ids = set(self._lease_heartbeat.strategy_ids())
        # Wake all sleeping runtimes before the first join. Never release a lease on timeout.
        for strategy_id in sorted(local_strategy_ids):
            self._request_handoff(strategy_id)
        for strategy_id in sorted(local_strategy_ids | watched_strategy_ids):
            try:
                if strategy_id in local_strategy_ids:
                    append_strategy_log(strategy_id, "info", "strategyRuntime.workerShutdown")
                    stopped = self.executor.stop_strategy(
                        strategy_id,
                        persist_status=False,
                        preserve_run=True,
                    )
                    if not stopped:
                        logger.error(
                            "Strategy runtime did not stop during worker shutdown; retaining lease: %s",
                            strategy_id,
                        )
                        continue
                self._lease_heartbeat.forget_strategy(strategy_id)
                self.repository.release_strategy_lease(
                    strategy_id=strategy_id,
                    owner_id=self.worker_id,
                )
            except Exception:
                logger.exception(
                    "Strategy runtime shutdown failed; retaining lease: %s",
                    strategy_id,
                )

    def _ensure_global_services(self) -> None:
        now = time.monotonic()
        interval = max(2.0, self.strategy_lease_seconds / 3)
        if now - self._last_global_lease_check < interval:
            return
        self._last_global_lease_check = now
        try:
            if self._global_services_leader:
                if not self._lease_heartbeat.global_valid():
                    self._stop.set()
                    return
            else:
                acquired = self.repository.acquire_process_lease(
                    lease_key=self._global_lease_key,
                    owner_id=self.worker_id,
                    lease_seconds=self.strategy_lease_seconds,
                )
                if not acquired:
                    return
                self._lease_heartbeat.watch_global(self._global_lease_key)
                self._global_services_leader = True
                self._distributed_strategy_ids.clear()
                self._distributed_runtime_epochs.clear()
                self._remote_strategy_ids.clear()
                self._last_restore_check = 0.0
            from app.startup import _start_trading_support_services
            _start_trading_support_services(lease_guard=self._lease_heartbeat.global_valid)
        except Exception:
            logger.warning("Trading global service lease check failed", exc_info=True)
