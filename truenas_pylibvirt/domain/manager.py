from __future__ import annotations

from contextlib import ExitStack
import logging
import threading
import time
from typing import Any
from xml.etree import ElementTree

import libvirt

from .. import runtime
from ..error import Error, DomainDoesNotExistError, is_no_domain_error, libvirt_errors_as_error
from ..libvirtd.connection import Connection, DomainEvent, DomainState, VirDomainEvent
from .base.domain import BaseDomain
from .start_validator import StartValidator, StartValidationContext

logger = logging.getLogger(__name__)

STOPPED_STATES = [DomainState.SHUTDOWN, DomainState.SHUTOFF, DomainState.CRASHED]
STOPPED_EVENTS = [VirDomainEvent.STOPPED, VirDomainEvent.UNDEFINED]


class StartedDomain:
    def __init__(self, domain: BaseDomain, connection: Connection):
        self.connection = connection
        self.domain = domain
        self.exit_stack = ExitStack()

        self.exit_stack.enter_context(self.domain.device_manager.start(connection))
        self.context = self.exit_stack.enter_context(self.domain.run())

    def cleanup(self) -> None:
        self.exit_stack.close()


class DomainManager:
    def __init__(self, connection: Connection):
        self.connection = connection
        self.started_domains: dict[str, StartedDomain] = {}
        self.started_domains_lock = threading.Lock()
        self.start_validator = StartValidator()

        self.connection.register_domain_event_callback(self._domain_event_callback)

    @libvirt_errors_as_error
    def start(self, domain: BaseDomain) -> None:
        with self.started_domains_lock:
            if started_domain := self.started_domains.get(domain.configuration.uuid):
                if (domain_state := self._current_domain_state(domain.configuration.uuid)) is not None:
                    if domain_state not in STOPPED_STATES:
                        # Still running: leave it tracked so its device staging is unwound
                        # by the eventual STOPPED event. Removing it here would drop the
                        # only reference to its ExitStack; GC then runs the device
                        # finalizers against a live domain -- terminating the display proxy
                        # and unmounting a running container's bind mounts. (The managed PCI
                        # reattach is refused by libvirt while the device is in use, so the
                        # passthrough device itself is not pulled from the guest.)
                        raise Error(f"Domain {domain.configuration.name!r} is already started ({domain_state!r}).")

                    logger.info(
                        f"Requested to start domain {domain.configuration.name!r}. It is present in "
                        f"`started_domains`, but its state is {domain_state!r}. This should not happen. "
                        "Performing clean-up routing."
                    )

                # Present in `started_domains` but not running (stopped out-of-band,
                # undefined, or a missed STOPPED event). Remove and unwind its staging
                # explicitly before re-staging below, rather than leaking it to GC.
                self.started_domains.pop(domain.configuration.uuid, None)
                started_domain.cleanup()

            validation_context = StartValidationContext(
                connection=self.connection,
                domain_uuid=domain.configuration.uuid
            )

            errors = self.start_validator.validate(domain.device_manager.devices, validation_context)
            if errors:
                error_msg = "\n".join([f"{field}: {error}" for field, error in errors])
                raise Error(f"Cannot start domain {domain.configuration.name!r}:\n{error_msg}")

            started_domain = StartedDomain(domain, self.connection)
            created = False
            try:
                xml = ElementTree.tostring(domain.xml_generator(started_domain.context).generate()).decode()

                self.connection.define_domain(xml)

                libvirtd_domain = self.connection.get_domain(domain.configuration.uuid)

                if libvirtd_domain.create() < 0:
                    raise Error(f"Failed to create domain {domain.configuration.name!r}")

                created = True

                try:
                    domain.post_start(libvirtd_domain)
                except Exception:
                    logger.warning(
                        "Post-start setup failed for domain %r", domain.configuration.name, exc_info=True
                    )
            finally:
                if created:
                    self.started_domains[domain.configuration.uuid] = started_domain
                else:
                    started_domain.cleanup()

    @libvirt_errors_as_error
    def shutdown(self, domain: BaseDomain, shutdown_timeout: int | None = None) -> None:
        libvirt_domain = self._libvirt_domain_for_stop(domain)

        shutdown_timeout = shutdown_timeout or domain.configuration.shutdown_timeout
        # We wait for timeout seconds before initiating post stop activities for the vm
        # This is done because the shutdown call above is non-blocking
        while shutdown_timeout > 0 and self.connection.domain_state(libvirt_domain) == DomainState.RUNNING:
            try:
                # Retry shutting down as sometimes LXC driver ignores this request
                libvirt_domain.shutdown()
            except Exception:
                pass

            shutdown_timeout -= 1
            time.sleep(1)

    @libvirt_errors_as_error
    def destroy(self, domain: BaseDomain) -> None:
        libvirt_domain = self._libvirt_domain_for_stop(domain)
        self._destroy(libvirt_domain)

    def _destroy(self, libvirt_domain: Any) -> None:
        retries = 5
        for attempt in range(1, retries + 1):
            try:
                libvirt_domain.destroy()
                return
            except Exception as e:
                if self.connection.domain_state(libvirt_domain) == DomainState.SHUTOFF:
                    # Sometimes `libvirt.libvirtError: Failed to read /sys/fs/cgroup/machine.slice/machine-lxc\x2d63139
                    # \x2dc39e9acf\x2d517a\x2d4105\x2d8c76\x2df2fcd666011d.scope/libvirt/cgroup.threads: No such
                    # device` occurs. The domain is really shutoff, so we don't care.
                    return

                # libvirt's virCgroupKillPainfully signals the domain's cgroup in up to 15 iterations, with a 200ms
                # sleep after each one. It sends SIGTERM in iteration 0 and SIGKILL in iteration 8, and only checks
                # that tasks exist in the others. If a task is still there after iteration 14, the LXC driver fails
                # with "Some processes refused to die".
                # A killed task can still be exiting, for example waiting for ZFS I/O. Each destroy gives it another
                # 15 iterations of 200ms (3s in total) to finish.
                # A task that joins the cgroup after iteration 8 (for example, an nsexec shell), gets SIGKILL only from
                # the next destroy. That's another reason to try multiple times.
                if (
                    attempt < retries
                    and isinstance(e, libvirt.libvirtError)
                    and e.get_error_code() == libvirt.VIR_ERR_INTERNAL_ERROR
                    and "refused to die" in str(e)
                ):
                    logger.warning(
                        "Domain %r is still running after destroy attempt %d: %s", libvirt_domain.name(), attempt, e,
                    )
                    continue

                raise

    @libvirt_errors_as_error
    def reset(self, domain: BaseDomain) -> None:
        libvirt_domain = self._libvirt_domain_for_stop(domain)
        libvirt_domain.reset(0)

    @libvirt_errors_as_error
    def suspend(self, domain: BaseDomain) -> None:
        libvirt_domain = self._libvirt_domain_for_stop(domain)
        libvirt_domain.suspend()

    @libvirt_errors_as_error
    def resume(self, domain: BaseDomain) -> None:
        libvirt_domain = self._libvirt_domain(domain)

        if self.connection.domain_state(libvirt_domain) != DomainState.PAUSED:
            raise Error(f"Domain {domain.configuration.name!r} is not suspended")

        libvirt_domain.resume()

    @libvirt_errors_as_error
    def delete(self, domain: BaseDomain) -> None:
        libvirt_domain = self._libvirt_domain(domain)
        if self.connection.domain_state(libvirt_domain) in [DomainState.RUNNING, DomainState.PAUSED]:
            self._destroy(libvirt_domain)
            # We would like to wait at least 7 seconds to have the vm complete its post vm actions which might require
            # interaction with its domain
            time.sleep(7)

        domain.undefine(libvirt_domain)

    def _libvirt_domain(self, domain: BaseDomain) -> Any:
        libvirt_domain = self.connection.get_domain(domain.configuration.uuid)
        if libvirt_domain is None:
            raise DomainDoesNotExistError(f"Domain {domain.configuration.name!r} does not exist")

        return libvirt_domain

    def _libvirt_domain_for_stop(self, domain: BaseDomain) -> Any:
        libvirt_domain = self._libvirt_domain(domain)

        if not libvirt_domain.isActive():
            raise Error(f"Domain {domain.configuration.name!r} is not active")

        return libvirt_domain

    def _current_domain_state(self, uuid: str) -> DomainState | None:
        """Live state of the domain, or None if it no longer exists.

        The domain can be undefined between the lookup and the state query,
        so VIR_ERR_NO_DOMAIN from the state query means gone, the same as a
        failed lookup.
        """
        libvirt_domain = self.connection.get_domain(uuid)
        if libvirt_domain is None:
            return None

        try:
            return self.connection.domain_state(libvirt_domain)
        except Exception as e:
            if is_no_domain_error(e):
                return None

            raise

    def _domain_event_callback(self, event: DomainEvent) -> None:
        if event.event not in STOPPED_EVENTS:
            return

        with self.started_domains_lock:
            # A restart (destroy + immediate start) can deliver this stop event
            # after start() has already re-created and re-tracked the domain.
            # Re-check the live state under the lock and only tear down when the
            # domain is really gone or stopped now, so a stale event cannot unwind
            # the staging (or unmount the runtime state) of the freshly started
            # instance. None means the domain no longer exists (undefined before
            # the lookup or while querying its state) -- itself a stop event -- so
            # "missing" means clean up, not skip.
            domain_state = self._current_domain_state(event.uuid)
            if domain_state is not None and domain_state not in STOPPED_STATES:
                return

            # Contextmanagers unwind first and undo their own per-device staging.
            # Wrapped because one device's cleanup failing must not block the
            # runtime sweep below.
            if started_domain := self.started_domains.pop(event.uuid, None):
                try:
                    started_domain.cleanup()
                except Exception:
                    logger.exception(
                        "StartedDomain cleanup failed for uuid %s; "
                        "runtime sweep will reconcile",
                        event.uuid,
                    )

            # Authoritative reconciliation of durable runtime state.
            # Independent of `started_domains`, which is empty after a
            # middleware restart even when libvirt-managed containers are
            # still running. Harmless for VMs: no `/run/truenas_containers/*`
            # entries match their UUIDs, so this is a no-op.
            try:
                runtime.cleanup_for_uuid(event.uuid)
            except Exception:
                logger.exception("Runtime state cleanup failed for uuid %s", event.uuid)
